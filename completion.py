#!/usr/bin/env python3
"""Internal, read-only Bash completion support; not an ORCAS command."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
QUERY_TIMEOUT = 0.75


def words(line, *, with_quote=False):
    """Read shell words, including an unfinished quote, without evaluating code."""
    result, value, start, quote = [], [], None, None
    index = 0
    while index < len(line):
        char = line[index]
        if start is None:
            if char.isspace():
                index += 1
                continue
            start = index
        if char == "\\" and quote != "'" and index + 1 < len(line):
            following = line[index + 1]
            if quote != '"' or following in '$`"\\\n':
                value.append(following)
                index += 2
                continue
        if char in "'\"" and (quote is None or quote == char):
            quote = char if quote is None else None
        elif char.isspace() and quote is None:
            result.append(("".join(value), start, index))
            value, start = [], None
        else:
            value.append(char)
        index += 1
    if start is not None:
        result.append(("".join(value), start, index))
    return (result, quote) if with_quote else result


def context(line, point):
    before = words(line[:point])
    current = ""
    active = None
    if before and before[-1][2] == point:
        current, active, _ = before.pop()
    whole = words(line)
    return [item[0] for item in before], current, whole, active


def option_map(parser):
    return {flag: action for action in parser._actions for flag in action.option_strings}


def option_action(options, flag):
    if flag in options:
        return options[flag]
    # argparse accepts unambiguous long-option abbreviations.
    matches = {action for key, action in options.items()
               if flag.startswith("--") and key.startswith(flag)}
    return matches.pop() if len(matches) == 1 else None


def scan(parser, tokens):
    """Track values and positionals without calling argparse on partial input."""
    options = option_map(parser)
    pending, remaining, positional, values = None, 0, [], {}
    end_options = False
    for token in tokens:
        if pending is not None:
            if remaining is None and token.startswith("-"):
                # A following option ends a variable-length value list.
                pending = None
            else:
                if remaining is None:
                    values.setdefault(pending.dest, []).append(token)
                else:
                    values[pending.dest] = token
                    remaining -= 1
                    if not remaining:
                        pending = None
                continue
        if token == "--":
            end_options = True
            continue
        flag, separator, value = token.partition("=")
        action = None if end_options else option_action(options, flag)
        if action is None and token.startswith("-") and not token.startswith("--"):
            action = options.get(token[:2])
            if action is not None and action.nargs != 0 and len(token) > 2:
                separator, value = "=", token[2:]
        if action is not None:
            if action.nargs != 0:
                if separator:
                    if action.nargs in {"+", "*"}:
                        values.setdefault(action.dest, []).append(value)
                        pending, remaining = action, None
                    else:
                        values[action.dest] = value
                else:
                    pending = action
                    remaining = (None if action.nargs in {"+", "*"} else
                                 action.nargs if isinstance(action.nargs, int) else 1)
        elif end_options or not token.startswith("-"):
            positional.append(token)
    return pending, positional, values, end_options


def native_parser(executable):
    """Derive current flags, choices and arity from the installed binary's help."""
    reply = subprocess.run([str(executable), "--help"], capture_output=True,
                           text=True, timeout=0.3)
    parser = argparse.ArgumentParser(add_help=False)
    for line in (reply.stdout + reply.stderr).splitlines():
        match = re.match(r"^\s{2,}(-\S.*?)(?:\s{2,}|$)", line)
        if not match:
            continue
        fields = match[1].replace(",", "").split()
        flags = [field for field in fields if field.startswith("-")]
        arguments = [field for field in fields if not field.startswith("-")]
        if not flags:
            continue
        options = {"nargs": len(arguments)} if arguments else {"action": "store_true"}
        if arguments and "|" in arguments[0]:
            options.update(nargs=None, choices=arguments[0].split("|"))
        elif arguments and all(field in {"FILE", "ORIGINAL", "CANDIDATE", "OUTPUT"}
                               for field in arguments):
            options["type"] = Path
        parser.add_argument(*flags, **options)
    parser.add_argument("input", type=Path)
    return parser


def filenames(prefix):
    if prefix == "~":
        return ["~/"]
    expanded = os.path.expanduser(prefix)
    directory, fragment = os.path.split(expanded)
    display_directory = prefix[:len(prefix) - len(fragment)] if fragment else prefix
    candidates = []
    try:
        with os.scandir(directory or ".") as entries:
            for entry in entries:
                if (entry.name.startswith(fragment)
                        and (not entry.name.startswith(".") or fragment.startswith("."))):
                    candidates.append(display_directory + entry.name + ("/" if entry.is_dir() else ""))
    except OSError:
        pass
    return sorted(candidates)


def query(kind, server, worker):
    """Only this subprocess imports and connects to optional messaging packages."""
    import remote

    args = argparse.Namespace(command="list", server=server, worker=worker,
                              request_timeout=0.2)
    with remote.connection(args) as (messenger, _transport):
        if kind == "workers":
            return remote.discovery_names(messenger, args)
        ready = remote.request(messenger, args, {"op": "ping"})
        reply = remote.request(messenger, args, {"op": "list", "instance": ready["instance"]})
        return [value for job in reply["jobs"] for value in (str(job["number"]), job["name"])]


def live_candidates(kind, values):
    from remote_config import resolve_remote

    server, worker = resolve_remote(server=values.get("server"),
                                    worker=values.get("supervisor") or values.get("worker"))
    candidates = [worker] if kind == "workers" else []
    try:
        reply = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--query"],
                               input=json.dumps([kind, server, worker]), capture_output=True,
                               text=True, timeout=QUERY_TIMEOUT)
        if not reply.returncode:
            found = json.loads(reply.stdout)
            if isinstance(found, list) and all(isinstance(item, str) for item in found):
                candidates.extend(found)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return candidates


def action_candidates(action, prefix, values):
    if action.choices is not None:
        return "plain", list(map(str, action.choices))
    if action.type is Path:
        return "files", filenames(prefix)
    if action.dest in {"worker", "supervisor"}:
        return "plain", live_candidates("workers", values)
    if action.dest == "workers":
        used = set(values.get("workers", []))
        return "plain", [name for name in live_candidates("workers", values)
                         if name not in used and name.startswith(prefix)]
    if action.dest == "job":
        return "jobs", live_candidates("jobs", values)
    # Numeric arguments and broker URLs deliberately have no invented values.
    return "plain", []


def complete(line, point, command):
    before, current, whole, active = context(line, point)
    # Bash supplies the command being completed, including for command paths.
    command_index = next((index for index, token in enumerate(before) if token == command), 0)
    before = before[command_index + 1:]
    whole = whole[command_index + 1:]
    if Path(command).name == "orcas-remote":
        import remote

        parser = remote.parser()
        subparsers = next(action for action in parser._actions
                          if isinstance(action, argparse._SubParsersAction)).choices
        if not before:
            candidates = list(option_map(parser)) if current.startswith("-") else list(subparsers)
            return "plain", current, [item for item in candidates if item.startswith(current)]
        parser = subparsers.get(before[0])
        if parser is None:
            return "plain", current, []
        before, whole = before[1:], whole[1:]
    else:
        parser = native_parser(ROOT / "bin/orcas")
        if before and before[0] == "--export-incumbent" and len(before) >= 4:
            return "plain", current, []

    # Include destination flags on either side of the cursor. An incomplete
    # value at the cursor must not replace a valid configured destination.
    all_tokens = [value if start != active else "\0" for value, start, _ in whole]
    _, _, values, _ = scan(parser, all_tokens)
    values = {key: [item for item in value if item != "\0"] if isinstance(value, list) else value
              for key, value in values.items() if value != "\0"}
    pending, positional, _, end_options = scan(parser, before)
    options = option_map(parser)
    prefix, lead = current, ""
    if pending is not None and pending.nargs in {"+", "*"} and current.startswith("-"):
        pending = None
    if pending is None and not end_options:
        flag, separator, tail = current.partition("=")
        action = option_action(options, flag)
        if separator and action is not None and action.nargs != 0:
            pending, prefix, lead = action, tail, flag + "="
        elif current.startswith("-o") and "-o" in options and len(current) > 2:
            pending, prefix, lead = options["-o"], current[2:], "-o"
        elif current.startswith("-"):
            return "plain", current, sorted(flag for flag, action in options.items()
                                             if flag.startswith(current) and action.help != argparse.SUPPRESS)
    if pending is None:
        positions = [action for action in parser._actions if not action.option_strings]
        pending = positions[len(positional)] if len(positional) < len(positions) else None
    if pending is None:
        return "plain", current, sorted(flag for flag, action in options.items()
                                         if action.help != argparse.SUPPRESS) if not current and not end_options else []
    mode, candidates = action_candidates(pending, prefix, values)
    return mode, current, sorted({lead + item for item in candidates
                                 if item.startswith(prefix) and item.isprintable()})


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    try:
        if args == ["--query"]:
            # Never forward transport diagnostics, URLs or credentials to Bash.
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), \
                    contextlib.redirect_stderr(quiet):
                candidates = query(*json.load(sys.stdin))
            print(json.dumps(candidates))
            return 0
        line, point, command, bash_current = args
        # Bash reports a byte offset; Python slices Unicode characters.
        point = len(line.encode("utf-8")[:int(point)].decode("utf-8", errors="ignore"))
        mode, current, candidates = complete(line, point, command)
        # Readline replaces only the suffix after its word-break characters
        # (notably '=' and ':'); Python works with whole logical shell words.
        trim = ""
        if bash_current and current.endswith(bash_current):
            trim = current[:-len(bash_current)]
            if bash_current in {"=", ":"}:
                trim = current
        sys.stdout.write(mode + "\0")
        _, quote = words(line[:point], with_quote=True)
        for item in candidates:
            item = item[len(trim):] if trim and item.startswith(trim) else item
            if mode == "jobs":
                # Job names are shell words, never local files. Filename mode
                # would append '/' when a same-named local directory exists.
                if quote == '"':
                    item = re.sub(r'([\\"$`])', r'\\\1', item)
                elif quote == "'":
                    item = item.replace("'", "'\\''")
                else:
                    item = shlex.quote(item)
            sys.stdout.write(item + "\0")
        return 0
    except Exception:
        # Completion is optional, including while offline or during an upgrade.
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
