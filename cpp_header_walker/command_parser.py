"""Extract include directories and defines from a GCC / Clang / MSVC command line.

Typical inputs are the commands CMake generates (Ninja / Makefiles verbose
output, ``compile_commands.json`` entries, or MSVC ``cl.exe`` lines with
response files).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from .security import (MAX_COMMAND_TOKENS, MAX_COMPILE_DB_BYTES, MAX_RESPONSE_FILE_BYTES, MAX_RESPONSE_FILES,
                       is_network_path, is_regular_file)

SOURCE_EXTENSIONS = {".c", ".cc", ".cpp", ".cxx", ".c++", ".cp", ".m", ".mm", ".ixx", ".cppm"}

# Include-directory flags, grouped by search priority (GCC semantics: -iquote
# dirs first, then -I, then system dirs, then -idirafter). Within a group the
# command-line order is kept. Longer spellings must come before their prefixes.
_QUOTE, _NORMAL, _SYSTEM, _AFTER = range(4)
_GNU_FLAGS = [
    ("--include-directory=", _NORMAL),
    ("--include-directory", _NORMAL),
    ("-iquote", _QUOTE),
    ("-isystem", _SYSTEM),
    ("-idirafter", _AFTER),
    ("-imsvc", _SYSTEM),
    ("-external:I", _SYSTEM),
    ("-I", _NORMAL),
]
_MSVC_FLAGS = [
    ("/external:I", _SYSTEM),
    ("/imsvc", _SYSTEM),
    ("/I", _NORMAL),
]
# Define / undefine flags (value attached or in the next token).
_GNU_MACRO_FLAGS = [("-D", "D"), ("-U", "U")]
_MSVC_MACRO_FLAGS = [("/D", "D"), ("/U", "U")]


@dataclass
class ParsedCommand:
    include_paths: list[str] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)
    #: ``NAME`` or ``NAME=VALUE``, in command order; a later ``-D``/``-U`` of the
    #: same name replaces/removes the earlier one.
    defines: list[str] = field(default_factory=list)
    #: ``True`` when the command was parsed with MSVC syntax (detected or forced).
    msvc: bool = False


def split_command(command: str) -> list[str]:
    """Split a command line into arguments.

    Double quotes follow the Windows ``CommandLineToArgvW`` rules (backslashes
    are literal unless they precede a quote), so ``C:\\path\\to`` survives.
    Single quotes are honoured as POSIX-style literal quoting.
    """
    # Join continuation lines (POSIX "\" and cmd.exe "^").
    command = command.replace("\\\r\n", " ").replace("\\\n", " ")
    command = command.replace("^\r\n", " ").replace("^\n", " ")

    tokens: list[str] = []
    buf: list[str] = []
    have_token = False
    quote: str | None = None
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == "\\" and quote != "'":
            j = i
            while j < n and command[j] == "\\":
                j += 1
            count = j - i
            if j < n and command[j] == '"':
                buf.append("\\" * (count // 2))
                if count % 2:
                    buf.append('"')
                    j += 1
                i = j
            else:
                buf.append("\\" * count)
                i = j
            have_token = True
            continue
        if quote:
            if c == quote:
                quote = None
            else:
                buf.append(c)
        elif c in "\"'":
            quote = c
            have_token = True
        elif c.isspace():
            if have_token:
                tokens.append("".join(buf))
                buf, have_token = [], False
        else:
            buf.append(c)
            have_token = True
        i += 1
    if have_token:
        tokens.append("".join(buf))
    return tokens


def _read_response_file(path: str) -> str:
    if os.path.getsize(path) > MAX_RESPONSE_FILE_BYTES:
        raise ValueError(f"response file too large: {path}")
    with open(path, "rb") as fh:
        data = fh.read(MAX_RESPONSE_FILE_BYTES + 1)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


class _ExpansionBudget:
    """Bounds response-file expansion: a file including itself repeatedly grows exponentially."""

    def __init__(self) -> None:
        self.files_left = MAX_RESPONSE_FILES
        self.tokens_left = MAX_COMMAND_TOKENS


def _expand_response_files(tokens: list[str], cwd: str, depth: int = 0,
                           budget: _ExpansionBudget | None = None) -> list[str]:
    """Replace ``@file`` tokens by the arguments they contain (bounded, local files only)."""
    budget = budget or _ExpansionBudget()
    out: list[str] = []
    for tok in tokens:
        if budget.tokens_left <= 0:
            break
        if tok.startswith("@") and len(tok) > 1 and depth < 8 and budget.files_left > 0:
            rsp = tok[1:]
            if not is_network_path(rsp):
                rsp = os.path.join(cwd, rsp)  # absolute: unchanged; rooted "/x" (Windows): cwd's drive
            if is_regular_file(rsp):  # never a network path (see cpp_header_walker.security)
                budget.files_left -= 1
                try:
                    content = _read_response_file(rsp)
                except (OSError, ValueError):
                    content = None
                if content is not None:
                    out.extend(_expand_response_files(split_command(content), cwd, depth + 1, budget))
                    continue
        out.append(tok)
        budget.tokens_left -= 1
    return out


def _looks_like_msvc(tokens: list[str]) -> bool:
    for tok in tokens:
        base = os.path.basename(tok).lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base in ("cl", "clang-cl"):
            return True
        if tok in ("/nologo", "/c", "/TP", "/TC", "/EHsc") or tok.startswith(("/Fo", "/Fd", "/std:", "/W")):
            return True
    return False


def parse_tokens(tokens: list[str], cwd: str | None = None, msvc: bool | None = None) -> ParsedCommand:
    """Extract include paths (absolute, de-duplicated), defines and source files from argv tokens."""
    cwd = os.path.abspath(cwd or os.getcwd())
    tokens = _expand_response_files(tokens, cwd)
    if msvc is None:
        msvc = _looks_like_msvc(tokens)
    flags = _GNU_FLAGS + (_MSVC_FLAGS if msvc else [])

    macro_flags = _GNU_MACRO_FLAGS + (_MSVC_MACRO_FLAGS if msvc else [])

    groups: list[list[str]] = [[], [], [], []]
    sources: list[str] = []
    defines: dict[str, str] = {}  # name -> entry; dict keeps first-definition order

    def absolute(p: str) -> str:
        # Not ``os.path.isabs``: before Python 3.13 it accepts a drive-less "/opt" on Windows,
        # which would then resolve against the app's drive instead of the build directory's.
        return os.path.normpath(os.path.join(cwd, p))

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if msvc and tok.lower() in ("/link", "-link"):
            break  # the rest goes to the linker (/DEBUG is not a define)
        matched = False
        for flag, kind in macro_flags:
            if tok.startswith(flag):
                value = tok[len(flag):]
                if not value and i + 1 < len(tokens):
                    i += 1
                    value = tokens[i]
                if msvc and "#" in value and "=" not in value:
                    value = value.replace("#", "=", 1)  # MSVC accepts /DNAME#VALUE
                name = value.split("=", 1)[0].split("(", 1)[0].strip()
                if name and kind == "D":
                    defines[name] = value  # a redefinition keeps its first position
                elif name:
                    defines.pop(name, None)
                matched = True
                break
        for flag, group in (() if matched else flags):
            if tok.startswith(flag):
                value = tok[len(flag):]
                if not value and i + 1 < len(tokens):
                    i += 1
                    value = tokens[i]
                if value and value != "-":  # "-I-" is an obsolete GCC separator
                    groups[group].append(absolute(value))
                matched = True
                break
        if not matched and msvc and tok[:3] in ("/Tp", "/Tc", "-Tp", "-Tc") and len(tok) > 3:
            tok = tok[3:]  # /Tp<file>: compile <file> as C++ (/Tc: as C)
        elif not matched and msvc and tok.startswith("/") and tok.count("/") == 1:
            matched = True  # an MSVC option such as /c or /Fofile.obj (decided without touching the disk)
        if not matched and not tok.startswith("-"):
            if os.path.splitext(tok)[1].lower() in SOURCE_EXTENSIONS:
                sources.append(absolute(tok))
        i += 1

    seen: set[str] = set()
    paths: list[str] = []
    for group in groups:
        for p in group:
            key = os.path.normcase(p)
            if key not in seen:
                seen.add(key)
                paths.append(p)
    return ParsedCommand(paths, sources, list(defines.values()), msvc)


def parse_command(command: str, cwd: str | None = None, msvc: bool | None = None) -> ParsedCommand:
    return parse_tokens(split_command(command), cwd, msvc)


@dataclass
class CompileEntry:
    file: str
    directory: str
    tokens: list[str]


def load_compile_commands(path: str) -> list[CompileEntry]:
    """Read a CMake ``compile_commands.json`` database.

    Malformed entries (wrong types) are skipped.

    :raises ValueError: if the file is too large or is not a JSON list.
    :raises OSError: if it cannot be read.
    """
    if os.path.getsize(path) > MAX_COMPILE_DB_BYTES:
        raise ValueError("compile_commands.json is too large")
    with open(path, "r", encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except RecursionError:
            raise ValueError("compile_commands.json is too deeply nested") from None
    if not isinstance(data, list):
        raise ValueError("compile_commands.json must contain a JSON list")
    base = os.path.dirname(os.path.abspath(path))
    entries = []
    for item in data:
        if not isinstance(item, dict):
            continue
        directory = item.get("directory") if isinstance(item.get("directory"), str) else base
        arguments, command = item.get("arguments"), item.get("command")
        if isinstance(arguments, list) and all(isinstance(a, str) for a in arguments):
            tokens = list(arguments)
        elif isinstance(command, str):
            tokens = split_command(command)
        else:
            continue
        file = item.get("file") if isinstance(item.get("file"), str) else ""
        if file:
            file = os.path.join(directory, file)  # see parse_tokens.absolute
        entries.append(CompileEntry(os.path.normpath(file) if file else "", directory, tokens))
    return entries


def join_tokens(tokens: list[str]) -> str:
    """Re-join tokens into a displayable command line."""
    out = []
    for tok in tokens:
        if not tok or any(c.isspace() for c in tok) or '"' in tok:
            out.append('"' + tok.replace('"', '\\"') + '"')
        else:
            out.append(tok)
    return " ".join(out)
