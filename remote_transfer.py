"""Carry large ORCAS requests and replies over the broker's file service."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import dataclass
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import threading
import time
import uuid


MARKER = "_orcas_file"
# Our encoder puts this field first on every transfer control. A normal reply
# passes through without parsing a potentially large JSON document twice.
CONTROL_PREFIX = '{"_orcas_file":'
LEASE = 120
MAX_TRANSFERS = 32
# A subscriber on the pinned transport accepts up to 8 MiB of queued bytes.
INLINE_LIMIT = 8 * 1024 * 1024
FILE_SUBJECT = re.compile(r"orcas\.files\.[0-9a-f]{32}")


class TransferError(ValueError):
    pass


class UploadError(TransferError):
    """The original operation was never sent to the worker."""


def encode(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def decode(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON field: " + key)
            result[key] = value
        return result

    def constant(value):
        raise ValueError("non-finite JSON value: " + value)

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def fits(text, limit, sender, recipient):
    # ORCAS emits compact ASCII JSON. Messenger quotes that text again and adds
    # identities, type, request ID and (on requests) a floating-point timeout.
    available = min(INLINE_LIMIT, limit) - 192 - len(sender) - len(recipient)
    return len(text) <= available and len(text) + text.count('"') + text.count("\\") <= available


def checked_offer(offer):
    subject = offer.get("subject") if isinstance(offer, dict) else None
    if not isinstance(subject, str) or not FILE_SUBJECT.fullmatch(subject):
        raise TransferError("Invalid ORCAS file transfer subject")
    return offer


class Files:
    """Open a transfer subscription only when a document actually needs it."""

    def __init__(self, transport):
        self.transport = transport
        self._service = None
        self._lock = threading.Lock()

    def service(self):
        from nats_file_transfer import NatsFileTransfer

        with self._lock:
            if self._service is None:
                self._service = NatsFileTransfer(self.transport, "orcas.files." + uuid.uuid4().hex)
            return self._service

    def offer(self, folder, text):
        path = Path(folder) / "document.json"
        path.write_bytes(text.encode("ascii"))
        return self.service().offer_file(path)

    def receive(self, offer, folder, **options):
        path = Path(folder) / "document.json"
        self.service().receive_file(checked_offer(offer), path, **options)
        return path.read_text(encoding="ascii")

    def close(self):
        if self._service is not None:
            self._service.close()


class DocumentClient:
    def __init__(self, messenger, transport):
        self.messenger = messenger
        self.files = Files(transport)

    def request(self, worker, text, *, timeout):
        from nats_file_transfer import NatsFileTransferError

        def control(action, **fields):
            wait = min(timeout, 1) if action == "release" else timeout
            return self.messenger.request(worker, encode({MARKER: action, **fields}), timeout=wait)

        try:
            if fits(text, self.files.transport.max_payload, self.messenger.name, worker):
                reply = self.messenger.request(worker, text, timeout=timeout)
            else:
                reply = self._upload(text, control)
            return self._download(reply, control)
        except NatsFileTransferError as error:
            raise TransferError(f"ORCAS file transfer failed: {error}") from error

    @staticmethod
    def _ticket(message):
        ticket = message.get("ticket")
        if not isinstance(ticket, str) or re.fullmatch(r"[0-9a-f]{32}", ticket) is None:
            raise TransferError("Worker returned an invalid file transfer ticket")
        return ticket

    @staticmethod
    def _release(ticket, control):
        # Releasing only discards the transport copy. Lost releases expire.
        with suppress(Exception):
            control("release", ticket=ticket)

    def _upload(self, text, control):
        try:
            staging = TemporaryDirectory(prefix="orcas-send-")
        except OSError as error:
            raise UploadError(f"Could not create the upload directory: {error}") from error
        with ExitStack() as lifetime:
            folder = lifetime.enter_context(staging)
            try:
                offer = self.files.offer(folder, text)
                lifetime.callback(self.files.service().revoke_file, offer)
                reply = control("stage", offer=offer)
            except Exception as error:
                raise UploadError(f"Upload failed before submission: {error}") from error
            if not reply.startswith(CONTROL_PREFIX):
                return reply
            message = decode(reply)
            if message.get(MARKER) != "upload":
                raise UploadError("Worker did not accept the file transfer")
            ticket = self._ticket(message)
            interval = 0.1
            try:
                while True:
                    time.sleep(interval)
                    interval = min(1, interval * 2)
                    reply = control("use", ticket=ticket)
                    if not reply.startswith(CONTROL_PREFIX):
                        return reply
                    message = decode(reply)
                    if message.get(MARKER) != "upload":
                        return reply  # The response itself may also need transferring.
                    if self._ticket(message) != ticket:
                        raise TransferError("Worker changed the upload ticket")
            except BaseException:
                self._release(ticket, control)
                raise

    def _download(self, reply, control):
        if not reply.startswith(CONTROL_PREFIX):
            return reply
        ticket = None
        try:
            message = decode(reply)
            ticket = self._ticket(message)
            interval = 0.1
            while message.get(MARKER) == "preparing":
                time.sleep(interval)
                interval = min(1, interval * 2)
                reply = control("fetch", ticket=ticket)
                if not reply.startswith(CONTROL_PREFIX):
                    return reply  # Preparation may have returned a worker error.
                message = decode(reply)
                if self._ticket(message) != ticket:
                    raise TransferError("Worker changed the reply transfer ticket")
            if message.get(MARKER) != "download":
                raise TransferError("Worker returned an invalid reply transfer")
            renewed = time.monotonic()

            def keep_alive(progress):
                nonlocal renewed
                if progress.received < progress.total and time.monotonic() - renewed >= LEASE / 4:
                    response = decode(control("touch", ticket=ticket))
                    if response.get(MARKER) != "touched":
                        raise TransferError("Worker no longer holds this transfer; retrieve the result again")
                    renewed = time.monotonic()

            try:
                with TemporaryDirectory(prefix="orcas-receive-") as folder:
                    return self.files.receive(message.get("offer"), folder, progress=keep_alive)
            except OSError as error:
                raise TransferError(f"Could not store the transferred reply: {error}") from error
        finally:
            if ticket is not None:
                self._release(ticket, control)

    def discover(self, **options):
        return self.messenger.discover(**options)

    def close(self):
        try:
            self.files.close()
        finally:
            self.messenger.close()


@dataclass
class _Transfer:
    peer: str
    action: str
    folder: TemporaryDirectory
    stopped: threading.Event
    touched: float
    future: Future


class WorkerDocuments:
    """Only the worker event loop manages tickets. File I/O runs off that loop."""

    def __init__(self, transport, name, instance, describe_error=str):
        self.files = Files(transport)
        self.name = name
        self.instance = instance
        self.describe_error = describe_error
        self.entries = {}
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="orcas-transfer")
        self.next_expiry = 0

    def _start(self, peer, action, work):
        if len(self.entries) >= MAX_TRANSFERS:
            raise TransferError("Worker file transfers are busy; retry after an active transfer finishes")
        ticket = uuid.uuid4().hex
        folder = TemporaryDirectory(prefix="orcas-transfer-")
        stopped = threading.Event()
        try:
            future = self.pool.submit(work, folder.name, stopped)
        except BaseException:
            folder.cleanup()
            raise
        self.entries[ticket] = _Transfer(peer, action, folder, stopped, time.monotonic(), future)
        return {MARKER: action, "ticket": ticket}

    def _drop(self, ticket, entry):
        entry.stopped.set()
        if not entry.future.done() and not entry.future.cancel():
            return  # The receiver must close its files before we remove them.
        try:
            if entry.action == "preparing" and not entry.future.cancelled() and entry.future.exception() is None:
                self.files.service().revoke_file(entry.future.result())
        finally:
            entry.folder.cleanup()
            del self.entries[ticket]

    def expire(self):
        now = time.monotonic()
        if now >= self.next_expiry:
            for ticket, entry in list(self.entries.items()):
                if entry.stopped.is_set() or now - entry.touched >= LEASE:
                    self._drop(ticket, entry)
            self.next_expiry = now + 1

    def _control(self, peer, message, handle):
        action = message[MARKER]
        if action == "stage":
            offer = checked_offer(message.get("offer"))

            def receive(folder, stopped):
                return decode(self.files.receive(offer, folder, stopped=stopped))

            return self._start(peer, "upload", receive)
        ticket = message.get("ticket")
        entry = self.entries.get(ticket) if isinstance(ticket, str) else None
        if entry is None or entry.peer != peer or entry.stopped.is_set():
            raise TransferError("Unknown or expired ORCAS file transfer")
        entry.touched = time.monotonic()
        if action == "release":
            self._drop(ticket, entry)
            return {MARKER: "released"}
        if action == "touch" and entry.action == "preparing":
            return {MARKER: "touched"}
        if (action, entry.action) not in (("use", "upload"), ("fetch", "preparing")):
            raise TransferError("Invalid ORCAS file transfer operation")
        if not entry.future.done():
            return {MARKER: entry.action, "ticket": ticket}
        try:
            body = entry.future.result()
        except Exception:
            self._drop(ticket, entry)
            raise
        if action == "fetch":
            return {MARKER: "download", "ticket": ticket, "offer": body}
        self._drop(ticket, entry)
        return handle(body)

    def reply(self, peer, request, handle):
        action = request.get(MARKER) if isinstance(request, dict) else None
        code = "upload_failed" if action in ("stage", "use") else "reply_transfer_failed"
        try:
            value = self._control(peer, request, handle) if action is not None else handle(request)
            # A complete schedule can be far larger than the reply deadline
            # allows us to serialize or write. Hand that work to the pool too.
            limit = min(INLINE_LIMIT, self.files.transport.max_payload)
            text = None
            if len(value.get("problem_json", "")) <= limit:
                text = encode(value)
                if fits(text, limit, self.name, peer):
                    return text
            code = "reply_transfer_failed"

            def prepare(folder, _stopped):
                return self.files.offer(folder, text if text is not None else encode(value))

            return encode(self._start(peer, "preparing", prepare))
        except Exception as error:
            failure = {"ok": False, "instance": self.instance, "error": code,
                       "message": self.describe_error(error)[:400] or type(error).__name__}
            text = encode(failure)
            if not fits(text, self.files.transport.max_payload, self.name, peer):
                failure["message"] = "File transfer failed; check broker permissions and temporary storage."
                text = encode(failure)
            return text

    def close(self):
        for entry in self.entries.values():
            entry.stopped.set()
        self.pool.shutdown(wait=True, cancel_futures=True)
        try:
            for ticket, entry in list(self.entries.items()):
                self._drop(ticket, entry)
        finally:
            self.files.close()
