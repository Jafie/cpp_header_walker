"""Defences for analysing untrusted code bases.

Threat model
------------
The user explores code they did not write: a cloned repository, a customer's
sources, a ``compile_commands.json`` or a build command copied from elsewhere.
Nothing in that content may:

* **make the application touch the network.** On Windows, merely checking
  whether ``\\\\server\\share\\x.h`` exists makes the system authenticate to that
  server with the user's NTLM credentials ("forced authentication"). Network
  paths found in analysed content are therefore never accessed; only include
  directories the user configured may be network paths.
* **execute anything.** "Open file" only opens C/C++ sources and headers (or
  extension-less text files such as ``<vector>``), never programs or scripts.
* **freeze the application or exhaust its memory.** File sizes, response-file
  expansion and macro expansion are bounded, and the parsers run in linear time
  on hostile input.

The application never evaluates code, never deserialises anything but JSON,
never invokes a shell, and makes no network requests of its own.
"""
from __future__ import annotations

import os
import stat
import sys
from typing import Iterable

#: Larger files are not parsed (generated amalgamations stay well below).
MAX_SOURCE_BYTES = 32 * 1024 * 1024
#: Limits for ``@file`` response files in build commands.
MAX_RESPONSE_FILE_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_FILES = 64
MAX_COMMAND_TOKENS = 200_000
#: Largest compile_commands.json accepted.
MAX_COMPILE_DB_BYTES = 512 * 1024 * 1024
#: Tokens one macro expansion may produce (stops "macro bombs").
MAX_MACRO_TOKENS = 100_000


def is_network_path(path: str, windows: bool | None = None) -> bool:
    """``True`` for UNC / device paths (``\\\\host\\share``, ``//host/share``, ``\\\\?\\UNC``…) on Windows.

    On other systems such paths are not resolved over the network implicitly, so
    this returns ``False`` there.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return False
    p = str(path).strip().strip('"')
    return len(p) >= 2 and p[0] in "\\/" and p[1] in "\\/"


def is_regular_file(path: str) -> bool:
    """A regular file (not a directory, FIFO, socket or device) that is not on the network."""
    if is_network_path(path):
        return False
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (OSError, ValueError):
        return False


_EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"#!")


def check_openable(path: str, allowed_extensions: Iterable[str]) -> str | None:
    """Why ``path`` must not be handed to the OS "open" action, or ``None`` if it is safe.

    Allowed: regular local files with a C/C++ extension, or extension-less text
    files (standard headers such as ``vector``). Anything else could be a
    program or script that the desktop would execute.
    """
    if is_network_path(path):
        return "it is on a network share"
    if not is_regular_file(path):
        return "it is not a regular file"
    extension = os.path.splitext(path)[1].lower()
    if extension:
        return None if extension in set(allowed_extensions) else f"“{extension}” files are not C/C++ sources"
    try:
        with open(path, "rb") as fh:
            head = fh.read(8192)
    except OSError as exc:
        return str(exc)
    if head.startswith(_EXECUTABLE_MAGIC) or b"\0" in head:
        return "it looks like a program or a binary file"
    return None


def open_command(path: str) -> list[str] | None:
    """Command line revealing/opening ``path`` on macOS/Linux (``None`` on Windows: use ``os.startfile``).

    The path is made absolute so it can never be taken for a command-line option.
    """
    path = os.path.abspath(path)
    if sys.platform == "win32":
        return None
    if sys.platform == "darwin":
        # "open <folder>" would launch an application bundle; "-R" only reveals in Finder.
        return ["open", "-R", path] if os.path.isdir(path) else ["open", "-t", path]
    return ["xdg-open", path]
