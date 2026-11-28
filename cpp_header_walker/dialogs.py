"""Secondary windows: build-command import and compile_commands.json entry picker."""
from __future__ import annotations

import os
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from .command_parser import (CompileEntry, ParsedCommand, join_tokens, load_compile_commands, parse_command,
                             parse_tokens)
from .security import is_network_path
from .widgets import ERROR_COLOR, MUTED_COLOR, WARNING_COLOR, Tooltip, center_on, ui_font

AUTO_EXTRACT_DELAY_MS = 300


@dataclass
class CommandDialogResult:
    include_paths: list[str]
    defines: list[str]
    source_file: str | None   #: source detected in the command, if the user wants it
    replace_paths: bool       #: replace (True) or append to (False) the current include paths
    replace_defines: bool     #: replace (True) or merge into (False) the current defines


class EntryPicker(tk.Toplevel):
    """Modal list to pick one entry of a compile_commands.json database."""

    def __init__(self, master, entries: list[CompileEntry]) -> None:
        super().__init__(master)
        self.title("Choose a file from compile_commands.json")
        self.geometry("760x420")
        self.transient(master)
        self.entries = entries
        self.choice: CompileEntry | None = None

        self.filter_var = tk.StringVar()
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)
        ttk.Label(top, text=f"{len(entries)} files. Filter:").pack(side=tk.LEFT)
        entry = ttk.Entry(top, textvariable=self.filter_var)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        self.filter_var.trace_add("write", lambda *_: self._refresh())

        frame = ttk.Frame(self, padding=(8, 0))
        frame.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(frame, activestyle="dotbox")
        sb = ttk.Scrollbar(frame, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox.bind("<Double-Button-1>", lambda e: self._ok())

        buttons = ttk.Frame(self, padding=8)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="Select", command=self._ok, default="active").pack(side=tk.RIGHT, padx=6)
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())

        self._visible: list[CompileEntry] = []
        self._refresh()
        center_on(self, master)
        entry.focus_set()
        self.grab_set()

    def _refresh(self) -> None:
        text = self.filter_var.get().lower()
        self._visible = [e for e in self.entries if text in e.file.lower()]
        self.listbox.delete(0, tk.END)
        for e in self._visible:
            self.listbox.insert(tk.END, e.file)
        if self._visible:
            self.listbox.selection_set(0)

    def _ok(self) -> None:
        sel = self.listbox.curselection()
        if sel:
            self.choice = self._visible[sel[0]]
            self.destroy()


class CommandDialog(tk.Toplevel):
    """Paste a compiler command line; its include directories and defines are extracted live.

    Supports GCC/Clang (``-I``, ``-isystem``, ``-iquote``, ``-idirafter``,
    ``-D``, ``-U``), MSVC/clang-cl (``/I``, ``/external:I``, ``-imsvc``, ``/D``,
    ``/U``), response files (``@file.rsp``) and loading an entry of
    ``compile_commands.json``.

    :param current_paths, current_defines: sizes of the current lists (shown
        next to the Replace/Append choices).
    :param load_database: open the compile_commands.json picker right away.
    """

    def __init__(self, master, current_source: str = "", current_paths: int = 0, current_defines: int = 0,
                 load_database: bool = False) -> None:
        super().__init__(master)
        self.title("Import from build command")
        self.geometry("940x640")
        self.minsize(720, 520)
        self.transient(master)
        self.result: CommandDialogResult | None = None
        self.current_source = current_source
        self._parsed: Optional[ParsedCommand] = None
        self._pending: Optional[str] = None

        body = ttk.Frame(self, padding=12)
        body.pack(fill=tk.BOTH, expand=True)

        # Bottom rows first, so they keep their space when the window is small.
        buttons = ttk.Frame(body)
        buttons.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        self.apply_button = ttk.Button(buttons, text="Apply", command=self._apply, default="active")
        self.apply_button.pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Label(buttons, text="Ctrl+Enter: Apply · Esc: Cancel", foreground=MUTED_COLOR).pack(side=tk.LEFT)

        self.use_source_var = tk.BooleanVar(value=False)
        self.use_source_cb = ttk.Checkbutton(body, text="Also use the source file found in the command",
                                             variable=self.use_source_var, state=tk.DISABLED)
        self.use_source_cb.pack(side=tk.BOTTOM, anchor=tk.W, pady=(6, 0))

        head = ttk.Frame(body)
        head.pack(fill=tk.X)
        ttk.Label(head, text="Paste a compiler command (GCC, Clang or MSVC cl.exe, e.g. from a CMake/Ninja "
                             "verbose build):").pack(side=tk.LEFT)
        db = ttk.Button(head, text="Load compile_commands.json…", command=self._load_db)
        db.pack(side=tk.RIGHT)
        Tooltip(db, "Generate it with cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON")

        text_frame = ttk.Frame(body)
        text_frame.pack(fill=tk.BOTH, expand=True, pady=(4, 6))
        self.text = tk.Text(text_frame, height=7, wrap=tk.CHAR, undo=True, font=ui_font(fixed=True),
                            borderwidth=1, relief=tk.SOLID)
        tsb = ttk.Scrollbar(text_frame, command=self.text.yview)
        self.text.configure(yscrollcommand=tsb.set)
        self.text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.text.bind("<<Modified>>", self._on_text_modified)

        cwd_row = ttk.Frame(body)
        cwd_row.pack(fill=tk.X)
        ttk.Label(cwd_row, text="Working directory (for relative paths):").pack(side=tk.LEFT)
        default_cwd = os.path.dirname(current_source) if current_source else os.getcwd()
        self.cwd_var = tk.StringVar(value=default_cwd)
        ttk.Entry(cwd_row, textvariable=self.cwd_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        ttk.Button(cwd_row, text="Browse…", command=self._browse_cwd).pack(side=tk.LEFT)

        style_row = ttk.Frame(body)
        style_row.pack(fill=tk.X, pady=6)
        ttk.Label(style_row, text="Syntax:").pack(side=tk.LEFT)
        self.style_var = tk.StringVar(value="Auto-detect")
        ttk.Combobox(style_row, textvariable=self.style_var, state="readonly", width=14,
                     values=("Auto-detect", "GCC / Clang", "MSVC")).pack(side=tk.LEFT, padx=6)
        self.summary = ttk.Label(style_row, text="Paste a command to see what will be imported.",
                                 foreground=MUTED_COLOR)
        self.summary.pack(side=tk.LEFT, padx=6)
        self.cwd_var.trace_add("write", lambda *_: self._schedule_extract())
        self.style_var.trace_add("write", lambda *_: self._schedule_extract())

        previews = ttk.Frame(body)
        previews.pack(fill=tk.BOTH, expand=True, pady=(2, 0))
        previews.columnconfigure(0, weight=3)
        previews.columnconfigure(1, weight=2)
        previews.rowconfigure(1, weight=1)
        self.replace_paths_var = tk.BooleanVar(value=True)
        self.replace_defines_var = tk.BooleanVar(value=True)
        self.preview = self._preview_list(previews, 0, "Include paths (search order)", self.replace_paths_var,
                                          "Append", current_paths)
        self.defines_preview = self._preview_list(previews, 1, "Defines (-U applied)", self.replace_defines_var,
                                                  "Merge", current_defines)

        self.bind("<Control-Return>", lambda e: self._apply())
        self.bind("<Escape>", lambda e: self.destroy())
        self._update_apply()
        center_on(self, master)
        self.text.focus_set()
        self.grab_set()
        if load_database:
            self.after(50, self._load_db)

    # ------------------------------------------------------------------
    @staticmethod
    def _preview_list(parent, column: int, title: str, replace_var: tk.BooleanVar, keep_label: str,
                      current: int) -> tk.Listbox:
        padx = (0, 0) if column == 0 else (10, 0)
        ttk.Label(parent, text=title, font=ui_font(bold=True)).grid(row=0, column=column, sticky="w", padx=padx)
        frame = ttk.Frame(parent)
        frame.grid(row=1, column=column, sticky="nsew", padx=padx)
        listbox = tk.Listbox(frame, height=7, borderwidth=1, relief=tk.SOLID, highlightthickness=0)
        sb = ttk.Scrollbar(frame, command=listbox.yview)
        listbox.configure(yscrollcommand=sb.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        mode = ttk.Frame(parent)
        mode.grid(row=2, column=column, sticky="w", padx=padx, pady=(4, 0))
        ttk.Radiobutton(mode, text=f"Replace current ({current})", value=True,
                        variable=replace_var).pack(side=tk.LEFT)
        ttk.Radiobutton(mode, text=keep_label, value=False, variable=replace_var).pack(side=tk.LEFT, padx=(10, 0))
        return listbox

    def _msvc(self) -> bool | None:
        return {"GCC / Clang": False, "MSVC": True}.get(self.style_var.get())

    def _browse_cwd(self) -> None:
        d = filedialog.askdirectory(parent=self, initialdir=self.cwd_var.get() or None)
        if d:
            self.cwd_var.set(os.path.normpath(d))

    def _on_text_modified(self, _event=None) -> None:
        if self.text.edit_modified():
            self.text.edit_modified(False)
            self._schedule_extract()

    def _schedule_extract(self) -> None:
        if self._pending:
            self.after_cancel(self._pending)
        self._pending = self.after(AUTO_EXTRACT_DELAY_MS, self._extract)

    def _load_db(self) -> None:
        path = filedialog.askopenfilename(parent=self, title="Open compile_commands.json",
                                          filetypes=[("Compilation database", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            entries = [e for e in load_compile_commands(path) if e.tokens]
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
            messagebox.showerror("compile_commands.json", f"Cannot read the database:\n{exc}", parent=self)
            return
        if not entries:
            messagebox.showwarning("compile_commands.json", "The database is empty.", parent=self)
            return
        wanted = os.path.normcase(os.path.normpath(self.current_source)) if self.current_source else None
        entry = next((e for e in entries if wanted and os.path.normcase(e.file) == wanted), None)
        if entry is None:
            if len(entries) == 1:
                entry = entries[0]
            else:
                picker = EntryPicker(self, entries)
                self.wait_window(picker)
                entry = picker.choice
        if entry is None:
            return
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", join_tokens(entry.tokens))
        self.cwd_var.set(entry.directory)
        if self._pending:
            self.after_cancel(self._pending)
            self._pending = None
        parsed = parse_tokens(entry.tokens, entry.directory, self._msvc())
        if entry.file and entry.file not in parsed.source_files:
            parsed.source_files.insert(0, entry.file)
        self._show(parsed)

    def _extract(self) -> None:
        self._pending = None
        command = self.text.get("1.0", tk.END).strip()
        if not command:
            self._parsed = None
            self._show(ParsedCommand())
            self.summary.configure(text="Paste a command to see what will be imported.", foreground=MUTED_COLOR)
            return
        self._show(parse_command(command, self.cwd_var.get() or None, self._msvc()))

    def _show(self, parsed: ParsedCommand) -> None:
        self._parsed = parsed
        self.preview.delete(0, tk.END)
        missing = 0
        for p in parsed.include_paths:
            if is_network_path(p):  # never touched automatically (see cpp_header_walker.security)
                self.preview.insert(tk.END, f"⚠ {p}  (network path, not checked)")
                self.preview.itemconfigure(tk.END, foreground=WARNING_COLOR)
            elif os.path.isdir(p):
                self.preview.insert(tk.END, p)
            else:
                missing += 1
                self.preview.insert(tk.END, f"✗ {p}  (not found)")
                self.preview.itemconfigure(tk.END, foreground=ERROR_COLOR)
        self.defines_preview.delete(0, tk.END)
        for d in parsed.defines:
            self.defines_preview.insert(tk.END, d)
        how = "Detected" if self.style_var.get() == "Auto-detect" else "Syntax"
        syntax = "MSVC" if parsed.msvc else "GCC / Clang"
        paths = f"{len(parsed.include_paths)} path(s)" + (f" ({missing} not found)" if missing else "")
        self.summary.configure(text=f"{how}: {syntax} — {paths}, {len(parsed.defines)} define(s)",
                               foreground="#1f2328")
        if parsed.source_files:
            self.use_source_cb.configure(state=tk.NORMAL,
                                         text=f"Also use the source file found in the command: "
                                              f"{parsed.source_files[0]}")
            self.use_source_var.set(not self.current_source)
        else:
            self.use_source_cb.configure(state=tk.DISABLED, text="Also use the source file found in the command")
            self.use_source_var.set(False)
        self._update_apply()

    def _has_content(self) -> bool:
        p = self._parsed
        return bool(p and (p.include_paths or p.defines or p.source_files))

    def _update_apply(self) -> None:
        self.apply_button.state(["!disabled"] if self._has_content() else ["disabled"])

    def _apply(self) -> None:
        if self._pending:  # typed just before applying: use the latest text
            self.after_cancel(self._pending)
            self._extract()
        if not self._has_content():
            return
        p = self._parsed
        source = p.source_files[0] if p.source_files and self.use_source_var.get() else None
        self.result = CommandDialogResult(list(p.include_paths), list(p.defines), source,
                                          self.replace_paths_var.get(), self.replace_defines_var.get())
        self.destroy()
