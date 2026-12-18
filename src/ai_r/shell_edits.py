"""Recover literal shell redirect targets from transcript data without execution."""

import json
import re


# Codex and Antigravity can write through shell tools. The target path
# lives inside the shell command string. These tool names trigger a
# conservative quote-aware redirection scan (see :func:`_shell_redirect_targets`).
_SHELL_EXEC_TOOLS: frozenset[str] = frozenset({"exec_command", "local_shell_call", "run_command"})


def _extract_shell_command(raw_input: object) -> str:
    """Best-effort recovery of the command string from a shell-exec tool input.

    Handles the dict shapes codex ``exec_command`` / ``local_shell_call`` use
    (``cmd`` / ``command`` / ``args`` / ``argv``; ``command``/``args`` may be
    an argv list joined into one line) and bare strings. Returns ``""`` when
    no command can be recovered.
    """
    payload: object = raw_input
    if isinstance(raw_input, str) and raw_input.strip():
        try:
            payload = json.loads(raw_input)
        except (ValueError, TypeError):
            return raw_input
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        # Antigravity transcripts may JSON-encode each argument separately.
        line = payload.get("CommandLine")
        if isinstance(line, str):
            if line.startswith('"'):
                try:
                    decoded = json.loads(line)
                except ValueError:
                    return line  # e.g. a quoted executable followed by arguments
                if isinstance(decoded, str):
                    return decoded
            return line
        for key in ("cmd", "command", "args", "argv"):
            val = payload.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, list) and val:
                return " ".join(str(v) for v in val)
    return ""


_SPECIAL_STREAMS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"})

# Literal here-document delimiters, including quoted and tab-stripping forms.
_HEREDOC = re.compile(r"""<<(-?)[ \t]*(['"]?)([\w.-]+)\2(?=[ \t\r\n;|&<>)]|$)""")


def _shell_redirect_targets(cmd: str) -> list[tuple[str, bool]]:
    """Return ``(path, is_append)`` for file-write redirections in a shell cmd.

    Quote-aware: ``>`` inside single/double quotes — e.g. regex or grep
    patterns like ``"<h[^>]*>"`` — is ignored. Only stdout redirections
    count (``>`` / ``>>`` / ``&>`` / ``&>>``); numeric fd redirects
    (``2>`` / ``1>``) and arrows inside words (``->`` / ``=>``) are skipped.

    Conservative by design: ``find_file_edits`` is an audit tool, so false
    negatives are preferred over false positives. Writes via ``tee`` /
    ``sed -i`` / ``cp`` / ``mv`` are NOT detected (documented limitation) —
    redirect-head writes like ``printf '...' > path`` and ``cat > path
    <<EOF`` are.
    """
    targets: list[tuple[str, bool]] = []
    i, n = 0, len(cmd)
    in_s = in_d = False
    heredocs: list[tuple[str, bool]] = []
    # A redirection is suppressed when the char before the '>' looks like a
    # fd marker (``2>``), a chained '>' (``>>`` handled separately), or an
    # in-word arrow (``->`` / ``=>`` / ``:>`` / path sep).
    skip_prev = set("0123456789>-=:/")
    separators = set(" \t\n;|&<>()")
    stops = separators | {"'", '"', "\\"}
    while i < n:
        c = cmd[i]
        if not in_s and c == "\\":
            i += 2
            continue
        if not in_s and not in_d:
            if c == "#" and (i == 0 or cmd[i - 1] in " \t\n;|&()"):
                end = cmd.find("\n", i)
                i = n if end < 0 else end
                continue
            if cmd.startswith("<<<", i):
                i += 3
                continue
            if cmd.startswith("<<", i):
                match = _HEREDOC.match(cmd, i)
                if not match:
                    break  # unknown delimiter, avoid treating data as commands
                heredocs.append((match[3], bool(match[1])))
                i = match.end()
                continue
            if heredocs and c == "\n":
                i += 1
                for delimiter, strip_tabs in heredocs:
                    while i < n:
                        end = cmd.find("\n", i)
                        if end < 0:
                            return targets
                        line = cmd[i:end].rstrip("\r")
                        i = end + 1
                        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                            break
                heredocs.clear()
                continue
        if not in_d and c == "'":
            in_s = not in_s
            i += 1
            continue
        if not in_s and c == '"':
            in_d = not in_d
            i += 1
            continue
        if in_s or in_d:
            i += 1
            continue
        is_amp = c == "&" and i + 1 < n and cmd[i + 1] == ">"
        if c == ">" or is_amp:
            op_start = i
            gt = i + 1 if is_amp else i  # index of the '>' itself
            prev = cmd[op_start - 1] if op_start > 0 else ""
            append = gt + 1 < n and cmd[gt + 1] == ">"
            last = gt + 1 if append else gt
            if prev in skip_prev:
                i = last + 1
                continue
            k = last + 1
            while k < n and cmd[k] in " \t":
                k += 1
            if k < n and cmd[k] in ("'", '"'):
                end = cmd.find(cmd[k], k + 1)
                if end < 0:
                    break
                path = cmd[k + 1 : end]
                if cmd[k] == '"' and path.endswith("\\"):
                    # Let the outer quote scanner handle escaped quotes and
                    # resume at the next command without emitting a prefix.
                    i = k
                    continue
                k = end + 1
            else:
                start = k
                while k < n and cmd[k] not in stops:
                    k += 1
                path = cmd[start:k].strip()
            # A quoted or escaped suffix continues the same shell word.
            # Never attribute a write to just its literal prefix.
            if k < n and cmd[k] not in separators:
                path = ""
            if path and not path.startswith("&") and path not in _SPECIAL_STREAMS:
                targets.append((path, append))
            i = k
            continue
        i += 1
    return targets
