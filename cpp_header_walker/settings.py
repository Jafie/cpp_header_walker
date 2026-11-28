"""Persistence of the user's last session (JSON file in the home directory)."""
from __future__ import annotations

import json
import os
import re
from dataclasses import MISSING, asdict, dataclass, field, fields

DEFAULT_PATH = os.path.join(os.path.expanduser("~"), ".cpp_header_walker.json")
_GEOMETRY_RE = re.compile(r"\d{2,5}x\d{2,5}([+-]-?\d{1,5}[+-]-?\d{1,5})?")


@dataclass
class Settings:
    source_file: str = ""
    include_paths: list[str] = field(default_factory=list)
    defines: list[str] = field(default_factory=list)
    preprocess: bool = True
    project_dir: str = ""
    depth: int = 2
    show_unresolved: bool = True
    fuzzy_match: bool = True
    geometry: str = "1400x850"
    left_width: int = 340          #: width of the left panel (pixels)
    details_height: int = 0        #: height of the details panel below the graph (0 = automatic)
    details_collapsed: bool = False

    @classmethod
    def load(cls, path: str = DEFAULT_PATH) -> "Settings":
        """Read settings; unknown keys, values of the wrong type and a missing or corrupt
        file all fall back to the defaults (a bad file can never prevent the app from starting)."""
        try:
            if os.path.getsize(path) > 4 * 1024 * 1024:
                return cls()
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError, RecursionError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        values = {}
        for f in fields(cls):
            default = f.default if f.default is not MISSING else f.default_factory()
            value = data.get(f.name, default)
            if isinstance(default, bool):
                ok = isinstance(value, bool)
            elif isinstance(default, int):
                ok = isinstance(value, int) and not isinstance(value, bool)
            elif isinstance(default, list):
                ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            else:
                ok = isinstance(value, str)
            values[f.name] = value if ok else default
        if not _GEOMETRY_RE.fullmatch(values["geometry"]):
            values["geometry"] = cls.geometry
        return cls(**values)

    def save(self, path: str = DEFAULT_PATH) -> None:
        """Write atomically (temporary file + rename), so a crash never leaves a truncated file."""
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(asdict(self), fh, indent=2)
            os.replace(tmp, path)
        except OSError:
            pass  # settings are a convenience; never fail the app for them
