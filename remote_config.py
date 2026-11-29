"""Per-user broker and default client worker for ORCAS."""

import fcntl
import json
import os
import re
from pathlib import Path
import tempfile
from urllib.parse import urlsplit, urlunsplit


DEFAULT_SERVER = "nats://127.0.0.1:4222"
DEFAULT_WORKER = "orcas-dibbles"


class RemoteConfigError(ValueError):
    pass


def config_path():
    directory = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not directory.is_absolute():
        directory = Path.home() / ".config"
    return directory / "orcas" / "remote.json"


def checked_server(server, *, saving=False):
    if not isinstance(server, str) or not server or any(c.isspace() or ord(c) < 32 for c in server):
        raise RemoteConfigError("Specify a valid NATS broker URL.")
    url = server if "://" in server else "nats://" + server
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("nats", "tls", "ws", "wss") or not parts.hostname
                or parts.port == 0 or parts.netloc.endswith(":")):
            raise ValueError
    except ValueError:
        raise RemoteConfigError("Specify a valid NATS broker URL, for example nats://dibbles.local:4222.") from None
    if saving and (parts.username is not None or "?" in url or "#" in url):
        raise RemoteConfigError("Save a broker URL without credentials, query, or fragment. "
                                "Supply authentication through NATS_TOKEN or NATS_CREDS.")
    return url


def checked_worker(worker):
    if not isinstance(worker, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", worker):
        raise RemoteConfigError("Worker names may contain ASCII letters, numbers, underscores, and hyphens.")
    return worker


def display_server(server):
    try:
        parts = urlsplit(checked_server(server))
    except RemoteConfigError:
        return "(invalid broker URL)"
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate settings field")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("non-finite settings value")


def read_config():
    path = config_path()
    try:
        settings = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields,
                              parse_constant=_invalid_constant)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError) as error:
        raise RemoteConfigError(f"Cannot read ORCAS remote settings at {path}.") from error
    if not isinstance(settings, dict):
        raise RemoteConfigError(f"ORCAS remote settings at {path} must be a JSON object.")
    version = settings.get("version", 1)
    if type(version) is not int or version != 1:
        raise RemoteConfigError(f"Unsupported ORCAS remote settings version at {path}.")
    if "server" in settings:
        checked_server(settings["server"], saving=True)
    if "worker" in settings:
        checked_worker(settings["worker"])
    return settings


def resolve_remote(server=None, worker=None):
    settings = read_config()
    if server is None:
        server = os.environ.get("ORCAS_NATS_SERVER") or settings.get("server", DEFAULT_SERVER)
    if worker is None:
        worker = os.environ.get("ORCAS_WORKER") or settings.get("worker", DEFAULT_WORKER)
    return checked_server(server), checked_worker(worker)


def save_remote(server=None, worker=None):
    updates = {}
    if server is not None:
        updates["server"] = checked_server(server, saving=True)
    if worker is not None:
        updates["worker"] = checked_worker(worker)
    path = config_path()
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            # Lock the directory so replacing the settings file cannot change the lock.
            fcntl.flock(directory, fcntl.LOCK_EX)
            settings = read_config()
            settings.update(updates)
            settings["version"] = 1
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".remote-", delete=False) as output:
                temporary = Path(output.name)
                json.dump(settings, output, indent=2, ensure_ascii=True, allow_nan=False)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            os.fsync(directory)
        finally:
            os.close(directory)
    except (OSError, ValueError) as error:
        if isinstance(error, RemoteConfigError):
            raise
        raise RemoteConfigError(f"Cannot save ORCAS remote settings at {path}.") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
