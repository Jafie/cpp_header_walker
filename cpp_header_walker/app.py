"""Main window of cpp_header_walker.

The window is a thin layer over :class:`~cpp_header_walker.scanner.DependencyAnalyzer`:
it collects the configuration (file to analyze, include paths, defines,
project folder), runs the analysis in a background thread (cancellable) so
the UI never freezes on large code bases, and hands the resulting graph to
:class:`~cpp_header_walker.graph_view.GraphView`.

Layout
------
* Menu bar (File / View / Help) listing every keyboard shortcut.
* Left panel, in the order of use: 1 File to analyze, 2 Include resolution
  (build-command import, include paths and defines tabs), 3 Project; the
  primary actions are pinned at the bottom so they are always visible.
* Right: a wrapping toolbar (history, Includes / Included by, depth, system
  headers, refresh, zoom, find), the graph title with warnings and the
  include chain of the selection, the legend, the graph, and a resizable
  details panel.
* Status bar: messages on the left, hovered file on the right, progress and
  Cancel while busy.
"""
from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import threading
import traceback
import tkinter as tk
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional

from .dialogs import CommandDialog
from .graph_view import (BACKGROUND, EDGE_BACK, EDGE_CYCLE, GraphView, draw_edge_swatch, draw_focus_swatch,
                         draw_node_swatch, draw_truncated_swatch, legend_entries)
from .preprocessor import COMPILER_PRESETS, define_name, normalize_define
from .scanner import (DEPENDENCIES, DEPENDERS, SCAN_EXTENSIONS, Cancelled, DependencyAnalyzer, GraphResult,
                      file_id, to_dot)
from .security import check_openable, is_network_path, open_command
from .settings import DEFAULT_PATH, Settings
from .widgets import (ERROR_COLOR, MUTED_COLOR, OK_COLOR, WARNING_COLOR, FlowFrame, ListEditor, Tooltip,
                      ask_string, center_on, shorten_path, ui_font)

SOURCE_TYPES = [("C/C++ files", "*.c *.cc *.cpp *.cxx *.c++ *.h *.hh *.hpp *.hxx *.inl *.ixx"),
                ("All files", "*.*")]
MODE_NAMES = {DEPENDENCIES: "Includes", DEPENDERS: "Included by"}
DEPTH_VALUES = ("All",) + tuple(str(i) for i in range(1, 21))
REFRESH_DELAY_MS = 400
CHAIN_HINT = "Click a file to see why it is in the graph · double-click to explore from it"

SHORTCUTS = [
    ("Ctrl+O", "Choose the file to analyze"),
    ("Ctrl+I", "Import include paths and defines from a build command"),
    ("Ctrl+Enter", "Show includes of the file to analyze"),
    ("Ctrl+Shift+Enter", "Show what includes the file to analyze"),
    ("Ctrl+1 / Ctrl+2", "Switch the graph to Includes / Included by"),
    ("F5", "Refresh the graph"),
    ("Ctrl+0, Ctrl+=, Ctrl+-", "Fit, zoom in, zoom out"),
    ("Alt+← / Alt+→", "Back / forward in the history"),
    ("Ctrl+F, Enter / F3, Shift+F3, Esc", "Find a file, next, previous, clear"),
    ("Ctrl+E", "Export the graph as Graphviz DOT"),
    ("Ctrl+D", "Show / hide the details panel"),
    ("Graph: click", "Select a file (shows its include chain and details)"),
    ("Graph: double-click / Enter", "Explore from the selected file"),
    ("Graph: arrow keys", "Move the selection along edges / within a column"),
    ("Graph: right-click / Shift+F10", "Actions on the file"),
    ("Graph: Ctrl+C", "Copy the selected file's path"),
    ("Graph: wheel / drag", "Zoom / pan"),
    ("Lists: Insert, F2, Delete, Ctrl+↑/↓", "Add, edit, remove, move"),
]


@dataclass(frozen=True)
class View:
    """One entry of the navigation history."""

    mode: str
    path: str


def depth_to_text(depth: int) -> str:
    return "All" if depth <= 0 else str(depth)


def text_to_depth(text: str) -> int:
    return int(text) if text.isdigit() else 0


class App(tk.Tk):
    def __init__(self, settings_path: str = DEFAULT_PATH) -> None:
        super().__init__()
        self.title("cpp_header_walker")
        self.settings_path = settings_path
        self.settings = Settings.load(settings_path)
        self._apply_geometry()
        #: Size multiplier for the screen DPI (1.0 at 96 dpi); applied to every pixel size.
        self.unit = max(1.0, self.winfo_fpixels("1i") / 96)
        self.minsize(self.px(900), self.px(560))

        self.analyzer = DependencyAnalyzer()
        self._index_config: tuple[str, bool] | None = None  # (project dir, fuzzy) of the current index
        self._graph_signature: Optional[tuple] = None       # configuration used for the current graph
        self.result: GraphResult | None = None
        self.history: list[View] = []
        self.history_pos = -1
        self._busy = False
        self._refresh_job: Optional[str] = None
        self._find_index = -1
        self._busy_widgets: list[ttk.Widget] = []
        self._graph_widgets: list[ttk.Widget] = []
        self._details_collapsed = False
        self._details_height = 0
        self._details_title = "Details"

        s = self.settings
        self.source_var = tk.StringVar(value=s.source_file)
        self.project_var = tk.StringVar(value=s.project_dir)
        self.depth_var = tk.StringVar(value=depth_to_text(s.depth))
        self.unresolved_var = tk.BooleanVar(value=s.show_unresolved)
        self.fuzzy_var = tk.BooleanVar(value=s.fuzzy_match)
        self.preprocess_var = tk.BooleanVar(value=s.preprocess)
        self.mode_var = tk.StringVar(value=DEPENDENCIES)
        self.find_var = tk.StringVar()
        self.status_var = tk.StringVar()
        self.hover_var = tk.StringVar()

        self._setup_style()
        self._build_menu()
        self._build_ui()
        self.paths_editor.set_items(s.include_paths)
        self.defines_editor.set_items(s.defines)
        for var in (self.project_var, self.fuzzy_var, self.preprocess_var):
            var.trace_add("write", lambda *_: self._config_changed())
        self.source_var.trace_add("write", lambda *_: self._validate_source(quiet=True))
        self.project_var.trace_add("write", lambda *_: self._validate_project(quiet=True))
        self._bind_shortcuts()
        self._refresh_index_label()
        self._update_controls()
        self._status("Choose a file to analyze, add its include paths, then press “Show includes”.")
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._restore_panes)

    def px(self, value: float) -> int:
        """``value`` pixels at 96 dpi, scaled to the screen."""
        return int(round(value * self.unit))

    # ================================================================== UI construction
    def _setup_style(self) -> None:
        style = ttk.Style(self)
        if sys.platform == "win32" and "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Primary.TButton", font=ui_font(bold=True), padding=(10, 4))
        style.configure("Secondary.TButton", padding=(10, 4))
        style.configure("Section.TLabelframe.Label", font=ui_font(bold=True))
        style.configure("Card.TFrame", background="white")
        style.configure("Card.TLabel", background="white")
        style.configure("CardTitle.TLabel", background="white", font=ui_font(size_delta=4, bold=True))
        style.configure("Title.TLabel", font=ui_font(size_delta=1, bold=True))
        style.configure("Toolbutton", padding=(self.px(8), self.px(2)))
        style.configure("Details.Toolbutton", font=ui_font(bold=True), padding=(self.px(2), 0))

    def _build_menu(self) -> None:
        menubar = tk.Menu(self)
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="Choose file to analyze…", accelerator="Ctrl+O", command=self._browse_source)
        file_menu.add_command(label="Import from build command…", accelerator="Ctrl+I",
                              command=self._open_command_dialog)
        file_menu.add_command(label="Import from compile_commands.json…",
                              command=lambda: self._open_command_dialog(load_database=True))
        file_menu.add_separator()
        file_menu.add_command(label="Export graph as DOT…", accelerator="Ctrl+E", command=self._export_dot)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        view_menu = tk.Menu(menubar, tearoff=False)
        view_menu.add_radiobutton(label="Includes", value=DEPENDENCIES, variable=self.mode_var,
                                  accelerator="Ctrl+1", command=self._mode_changed)
        view_menu.add_radiobutton(label="Included by", value=DEPENDERS, variable=self.mode_var,
                                  accelerator="Ctrl+2", command=self._mode_changed)
        view_menu.add_separator()
        view_menu.add_command(label="Refresh", accelerator="F5", command=self._refresh_current)
        view_menu.add_command(label="Fit graph", accelerator="Ctrl+0", command=lambda: self.view.fit())
        view_menu.add_command(label="Zoom in", accelerator="Ctrl+=", command=lambda: self.view.zoom(1.25))
        view_menu.add_command(label="Zoom out", accelerator="Ctrl+-", command=lambda: self.view.zoom(1 / 1.25))
        view_menu.add_separator()
        view_menu.add_command(label="Back", accelerator="Alt+←", command=self.go_back)
        view_menu.add_command(label="Forward", accelerator="Alt+→", command=self.go_forward)
        view_menu.add_separator()
        view_menu.add_command(label="Find…", accelerator="Ctrl+F", command=self._focus_find)
        menubar.add_cascade(label="View", menu=view_menu)

        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="Keyboard shortcuts", command=self._show_shortcuts)
        help_menu.add_command(label="About", command=self._show_about)
        menubar.add_cascade(label="Help", menu=help_menu)
        self.configure(menu=menubar)
        self.file_menu, self.view_menu = file_menu, view_menu

    def _build_ui(self) -> None:
        # Status bar first, so it keeps its space when the window is small.
        status = ttk.Frame(self, padding=(8, 3))
        status.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Separator(self, orient=tk.HORIZONTAL).pack(side=tk.BOTTOM, fill=tk.X)
        self.busy_frame = ttk.Frame(status)
        self.progress = ttk.Progressbar(self.busy_frame, mode="indeterminate", length=120)
        self.progress.pack(side=tk.LEFT)
        ttk.Button(self.busy_frame, text="Cancel", command=self._cancel, width=8).pack(side=tk.LEFT, padx=(6, 0))
        self.status_label = ttk.Label(status, textvariable=self.status_var, anchor=tk.W)
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(status, textvariable=self.hover_var, foreground=MUTED_COLOR, anchor=tk.E).pack(side=tk.RIGHT)

        self.main_paned = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        self.main_paned.pack(fill=tk.BOTH, expand=True)
        left = ttk.Frame(self.main_paned, padding=(10, 8, 6, 8))
        right = ttk.Frame(self.main_paned)
        self.main_paned.add(left, weight=0)
        self.main_paned.add(right, weight=1)
        self._build_controls(left)
        self._build_graph_area(right)

    def _path_entry(self, parent, var: tk.StringVar, browse: Callable[[], None], browse_tip: str) -> ttk.Entry:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X)
        entry = ttk.Entry(row, textvariable=var, width=28)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        button = ttk.Button(row, text="Browse…", command=browse)
        button.pack(side=tk.LEFT, padx=(4, 0))
        Tooltip(button, browse_tip)
        Tooltip(entry, lambda e: var.get() if len(var.get()) > 30 else None)

        def show_end(*_):
            if self.focus_get() is not entry:
                entry.icursor(tk.END)
                entry.xview_moveto(1.0)
        var.trace_add("write", lambda *_: self.after_idle(show_end))
        entry.bind("<FocusOut>", show_end, add="+")
        self.after_idle(show_end)
        return entry

    def _build_controls(self, parent: ttk.Frame) -> None:
        # --- footer with the primary actions (packed first: never squeezed)
        footer = ttk.Frame(parent)
        footer.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        ttk.Separator(footer).pack(fill=tk.X, pady=(0, 8))
        row = ttk.Frame(footer)
        row.pack(fill=tk.X)
        self.show_button = ttk.Button(row, text="Show includes", style="Primary.TButton", default="active",
                                      command=lambda: self.show_source(DEPENDENCIES))
        self.show_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(self.show_button, "Graph of the files included by the file to analyze (Ctrl+Enter)")
        self.show_by_button = ttk.Button(row, text="Show included by", style="Secondary.TButton",
                                         command=lambda: self.show_source(DEPENDERS))
        self.show_by_button.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
        Tooltip(self.show_by_button, "Graph of the project files that include the file to analyze "
                                     "(Ctrl+Shift+Enter)")
        self._busy_widgets += [self.show_button, self.show_by_button]

        # --- 1. file to analyze
        src = ttk.LabelFrame(parent, text="1  File to analyze", style="Section.TLabelframe", padding=8)
        src.pack(fill=tk.X)
        self.source_entry = self._path_entry(src, self.source_var, self._browse_source,
                                             "Choose a .cpp/.c file or a header (Ctrl+O)")
        self.source_entry.bind("<Return>", lambda e: None if e.state & 0x0005 else self.show_source(DEPENDENCIES))
        self.source_error = ttk.Label(src, foreground=ERROR_COLOR)

        # --- 2. include resolution
        inc = ttk.LabelFrame(parent, text="2  Include resolution", style="Section.TLabelframe", padding=8)
        inc.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        row = ttk.Frame(inc)
        row.pack(fill=tk.X, pady=(0, 6))
        import_button = ttk.Button(row, text="Import build command…", command=self._open_command_dialog)
        import_button.pack(side=tk.LEFT, fill=tk.X, expand=True)
        Tooltip(import_button, "Paste a GCC / Clang / MSVC command: -I, -isystem, /I, /external:I, -D, /D, -U, "
                               "@response files (Ctrl+I)")
        db_button = ttk.Button(row, text="compile_commands.json…",
                               command=lambda: self._open_command_dialog(load_database=True))
        db_button.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 0))
        Tooltip(db_button, "Import the include paths and defines of a file from a CMake compilation database")
        self._busy_widgets += [import_button, db_button]

        self.config_tabs = ttk.Notebook(inc)
        self.config_tabs.pack(fill=tk.BOTH, expand=True)
        tab = ttk.Frame(self.config_tabs, padding=6)
        self.config_tabs.add(tab, text="Include paths")
        self.paths_editor = ListEditor(
            tab, height=4, on_change=self._lists_changed, on_activate=self._edit_path,
            display=lambda p: shorten_path(p, 42) + self._path_note(p),
            item_color=lambda p: WARNING_COLOR if is_network_path(p) else None if os.path.isdir(p) else ERROR_COLOR,
            placeholder="No include paths yet.\nAdd a directory, or import a build command.")
        self.paths_editor.pack(fill=tk.BOTH, expand=True)
        self.paths_editor.add_standard_buttons(self._add_paths, lambda: self._edit_selected(self.paths_editor,
                                                                                           self._edit_path),
                                               noun="include path")

        tab = ttk.Frame(self.config_tabs, padding=6)
        self.config_tabs.add(tab, text="Defines")
        ttk.Checkbutton(tab, text="Evaluate #if / #ifdef with these defines", variable=self.preprocess_var
                        ).pack(side=tk.BOTTOM, anchor=tk.W, pady=(4, 0))
        top = ttk.Frame(tab)
        top.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(top, text="Like -D: NAME or NAME=VALUE", foreground=MUTED_COLOR).pack(side=tk.LEFT)
        presets_menu = tk.Menu(self, tearoff=False)
        for name, defines in COMPILER_PRESETS.items():
            presets_menu.add_command(label=name, command=lambda d=defines, n=name: self._merge_defines(d, n))
        presets = ttk.Button(top, text="Presets ▾", command=lambda: presets_menu.tk_popup(
            presets.winfo_rootx(), presets.winfo_rooty() + presets.winfo_height()))
        presets.pack(side=tk.RIGHT)
        Tooltip(presets, "Add the predefined macros of a compiler (_WIN32, __GNUC__, __cplusplus…)")
        self.defines_editor = ListEditor(
            tab, height=4, on_change=self._lists_changed, on_activate=self._edit_define,
            placeholder="No defines.\nAdd NAME or NAME=VALUE, or pick a compiler preset.")
        self.defines_editor.pack(fill=tk.BOTH, expand=True)
        self.defines_editor.add_standard_buttons(self._add_defines, lambda: self._edit_selected(
            self.defines_editor, self._edit_define), noun="define")

        # --- 3. project
        prj = ttk.LabelFrame(parent, text="3  Project (for “Included by”)", style="Section.TLabelframe", padding=8)
        prj.pack(fill=tk.X, pady=(8, 0))
        self.project_entry = self._path_entry(prj, self.project_var, self._browse_project,
                                              "Folder whose files are searched for includes of a file")
        self.project_error = ttk.Label(prj, foreground=ERROR_COLOR)
        self.fuzzy_check = ttk.Checkbutton(prj, text="Guess unresolved includes by path suffix",
                                           variable=self.fuzzy_var)
        self.fuzzy_check.pack(anchor=tk.W, pady=(6, 0))
        Tooltip(self.fuzzy_check, "Project files are often built with other include paths. When an include such "
                                  "as \"core/log.h\" cannot be resolved, use the project file whose path ends "
                                  "with core/log.h.")
        row = ttk.Frame(prj)
        row.pack(fill=tk.X, pady=(6, 0))
        index_button = ttk.Button(row, text="Index now", command=self.index_project)
        index_button.pack(side=tk.LEFT)
        Tooltip(index_button, "Scan the project folder now (otherwise done on the first “Included by”)")
        self._busy_widgets.append(index_button)
        self.index_label = ttk.Label(row, foreground=MUTED_COLOR, wraplength=self.px(220))
        self.index_label.pack(side=tk.LEFT, padx=(8, 0))

    def _build_graph_area(self, parent: ttk.Frame) -> None:
        # --- toolbar (wraps onto a second row when narrow)
        bar = FlowFrame(parent, padx=self.px(10), pady=self.px(4), padding=(self.px(8), self.px(6), self.px(8),
                                                                            self.px(2)))
        bar.pack(fill=tk.X)

        group = ttk.Frame(bar)
        self.back_btn = ttk.Button(group, text="◀", width=3, command=self.go_back)
        self.back_btn.pack(side=tk.LEFT)
        Tooltip(self.back_btn, "Back (Alt+←)")
        self.fwd_btn = ttk.Button(group, text="▶", width=3, command=self.go_forward)
        self.fwd_btn.pack(side=tk.LEFT, padx=(2, 0))
        Tooltip(self.fwd_btn, "Forward (Alt+→)")
        bar.add(group)

        group = ttk.Frame(bar)
        ttk.Label(group, text="View:").pack(side=tk.LEFT, padx=(0, 4))
        # A bordered segmented control: unselected toolbuttons have no border of their own.
        segment = tk.Frame(group, highlightthickness=1, highlightbackground="#aeb5bf", borderwidth=0)
        segment.pack(side=tk.LEFT)
        for mode, tip in ((DEPENDENCIES, "Files included by the current root (Ctrl+1)"),
                          (DEPENDERS, "Project files that include the current root (Ctrl+2)")):
            button = ttk.Radiobutton(segment, text=MODE_NAMES[mode], value=mode, variable=self.mode_var,
                                     style="Toolbutton", command=self._mode_changed)
            button.pack(side=tk.LEFT)
            Tooltip(button, tip)
            self._graph_widgets.append(button)
        bar.add(group)

        group = ttk.Frame(bar)
        ttk.Label(group, text="Depth:").pack(side=tk.LEFT)
        depth = ttk.Spinbox(group, values=DEPTH_VALUES, textvariable=self.depth_var, width=4, state="readonly",
                            wrap=False, command=self._schedule_refresh)
        depth.pack(side=tk.LEFT, padx=(4, 10))
        Tooltip(depth, "How many include levels to show (All = no limit). Files with hidden levels "
                       "have a small triangle next to them.")
        system = ttk.Checkbutton(group, text="Unresolved includes", variable=self.unresolved_var,
                                 command=self._schedule_refresh)
        system.pack(side=tk.LEFT)
        Tooltip(system, "Show includes not found in the include paths as dashed boxes: grey for <system> "
                        "headers, orange for \"project\" headers (usually a missing include path)")
        bar.add(group)

        group = ttk.Frame(bar)
        self.refresh_btn = ttk.Button(group, text="⟳ Refresh", command=self._refresh_current)
        self.refresh_btn.pack(side=tk.LEFT)
        Tooltip(self.refresh_btn, "Recompute the graph with the current settings (F5)")
        bar.add(group)
        self._graph_widgets.append(self.refresh_btn)
        self._busy_widgets.append(self.refresh_btn)

        group = ttk.Frame(bar)
        for text, tip, command in (("Fit", "Fit the graph in the window (Ctrl+0)", lambda: self.view.fit()),
                                   ("−", "Zoom out (Ctrl+-)", lambda: self.view.zoom(1 / 1.25)),
                                   ("+", "Zoom in (Ctrl+=)", lambda: self.view.zoom(1.25))):
            button = ttk.Button(group, text=text, width=4 if len(text) > 1 else 3, command=command)
            button.pack(side=tk.LEFT, padx=(0, 2))
            Tooltip(button, tip)
            self._graph_widgets.append(button)
        bar.add(group)

        group = ttk.Frame(bar)
        ttk.Label(group, text="Find:").pack(side=tk.LEFT)
        self.find_entry = ttk.Entry(group, textvariable=self.find_var, width=16)
        self.find_entry.pack(side=tk.LEFT, padx=(4, 2))
        Tooltip(self.find_entry, "Find a file by name (Ctrl+F). Enter/F3: next · Shift+F3: previous · Esc: clear")
        for text, tip, step in (("‹", "Previous match (Shift+F3)", -1), ("›", "Next match (F3)", 1)):
            button = ttk.Button(group, text=text, width=2, command=lambda step=step: self._find_step(step))
            button.pack(side=tk.LEFT)
            Tooltip(button, tip)
            self._graph_widgets.append(button)
        self.find_count = ttk.Label(group, text="", width=7, foreground=MUTED_COLOR)
        self.find_count.pack(side=tk.LEFT, padx=(4, 0))
        bar.add(group)
        self._graph_widgets.append(self.find_entry)
        self.find_var.trace_add("write", lambda *_: self._find_changed())
        self.find_entry.bind("<Return>", lambda e: self._find_step(1))
        self.find_entry.bind("<Shift-Return>", lambda e: self._find_step(-1))
        self.find_entry.bind("<Escape>", lambda e: self.find_var.set(""))

        # --- title, warnings and include chain
        # Shown once a graph exists. Its lines are always present, so selecting a file (which
        # changes the chain line) never moves the graph; warnings are a banner over the canvas.
        self.graph_header = ttk.Frame(parent)
        head = ttk.Frame(self.graph_header, padding=(self.px(10), self.px(2), self.px(10), 0))
        head.pack(fill=tk.X)
        self.title_label = ttk.Label(head, text=" ", style="Title.TLabel")
        self.title_label.pack(anchor=tk.W)
        self.chain_label = ttk.Label(head, text=CHAIN_HINT, foreground=MUTED_COLOR)
        self.chain_label.pack(anchor=tk.W)
        self.legend = FlowFrame(self.graph_header, padx=self.px(14), pady=self.px(2),
                                padding=(self.px(10), self.px(2), self.px(10), self.px(4)))
        self.legend.pack(fill=tk.X)

        # --- graph + details (vertical split)
        self.right_paned = ttk.PanedWindow(parent, orient=tk.VERTICAL)
        self.right_paned.pack(fill=tk.BOTH, expand=True)
        graph_frame = ttk.Frame(self.right_paned)
        self.view = GraphView(graph_frame, on_select=self._node_selected, on_activate=self._node_activated,
                              on_menu=self._node_menu, on_hover=self._node_hovered,
                              on_copy=lambda nid: self._copy(self.result.nodes[nid].path or
                                                             self.result.nodes[nid].label))
        self.view.pack(fill=tk.BOTH, expand=True, padx=(self.px(8), self.px(4)))
        self.view.set_placeholder(self._build_quick_start(self.view.canvas))
        self.warning_label = tk.Label(graph_frame, text="", background="#fff4e5", foreground=WARNING_COLOR,
                                      borderwidth=1, relief=tk.SOLID, padx=self.px(8), pady=self.px(3),
                                      justify=tk.LEFT, font=ui_font())
        self.right_paned.add(graph_frame, weight=1)

        self.details_toggle = ttk.Button(self.right_paned, text="▾ Details", style="Details.Toolbutton",
                                         command=lambda: self._set_details_collapsed(not self._details_collapsed))
        Tooltip(self.details_toggle, "Show / hide the details panel (Ctrl+D)")
        self.details_frame = ttk.LabelFrame(self.right_paned, labelwidget=self.details_toggle,
                                            padding=(self.px(8), self.px(4)))
        self.details_body = ttk.Frame(self.details_frame)
        self.details_body.pack(fill=tk.BOTH, expand=True)
        self.details = tk.Text(self.details_body, height=4, wrap=tk.WORD, font=ui_font(),
                               state=tk.DISABLED, background="#fafbfc", relief=tk.FLAT, cursor="arrow",
                               padx=4, pady=2)
        dys = ttk.Scrollbar(self.details_body, command=self.details.yview)
        self.details.configure(yscrollcommand=dys.set)
        self.details.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dys.pack(side=tk.RIGHT, fill=tk.Y)
        self.details.tag_configure("h", font=ui_font(bold=True))
        self.details.tag_configure("title", font=ui_font(size_delta=1, bold=True))
        self.details.tag_configure("missing", foreground=ERROR_COLOR)
        self.details.tag_configure("dim", foreground=MUTED_COLOR)
        self.details.tag_configure("link", foreground="#1971c2", underline=True)
        self.details.tag_bind("link", "<Enter>", lambda e: self.details.configure(cursor="hand2"))
        self.details.tag_bind("link", "<Leave>", lambda e: self.details.configure(cursor="arrow"))
        self.right_paned.add(self.details_frame, weight=0)
        self._set_details_text([("Select a file in the graph to see its includes, the includes excluded by "
                                 "#if/#ifdef and what includes it.", "dim")])

    def _build_quick_start(self, master) -> ttk.Frame:
        card = ttk.Frame(master, style="Card.TFrame", padding=24)
        ttk.Label(card, text="Explore C/C++ include dependencies", style="CardTitle.TLabel").pack(anchor=tk.W)
        ttk.Label(card, text="See what a file includes, why a header is pulled in, and who includes it.",
                  style="Card.TLabel", foreground=MUTED_COLOR).pack(anchor=tk.W, pady=(4, 14))
        steps = (
            ("1", "Choose the file to analyze", "Choose file…  (Ctrl+O)", self._browse_source),
            ("2", "Add its include paths and defines", "Import build command…  (Ctrl+I)",
             self._open_command_dialog),
            ("3", "Draw the graph", "Show includes  (Ctrl+Enter)", lambda: self.show_source(DEPENDENCIES)),
        )
        for number, text, button_text, command in steps:
            row = ttk.Frame(card, style="Card.TFrame")
            row.pack(fill=tk.X, pady=3)
            ttk.Label(row, text=number, style="Card.TLabel", font=ui_font(size_delta=3, bold=True),
                      foreground="#1f5fa8", width=2).pack(side=tk.LEFT)
            ttk.Label(row, text=text, style="Card.TLabel", width=34).pack(side=tk.LEFT)
            button = ttk.Button(row, text=button_text, command=command)
            button.pack(side=tk.LEFT)
            self._busy_widgets.append(button)
        return card

    def _bind_shortcuts(self) -> None:
        bindings = {
            "<Control-o>": self._browse_source, "<Control-i>": self._open_command_dialog,
            "<Control-e>": self._export_dot, "<Control-Return>": lambda: self.show_source(DEPENDENCIES),
            "<Control-Shift-Return>": lambda: self.show_source(DEPENDERS),
            "<Control-Key-1>": lambda: self._switch_mode(DEPENDENCIES),
            "<Control-Key-2>": lambda: self._switch_mode(DEPENDERS),
            "<F5>": self._refresh_current, "<Control-Key-0>": lambda: self.view.fit(),
            "<Control-equal>": lambda: self.view.zoom(1.25), "<Control-plus>": lambda: self.view.zoom(1.25),
            "<Control-minus>": lambda: self.view.zoom(1 / 1.25), "<Alt-Left>": self.go_back,
            "<Alt-Right>": self.go_forward, "<Control-f>": self._focus_find, "<F3>": lambda: self._find_step(1),
            "<Shift-F3>": lambda: self._find_step(-1),
            "<Control-d>": lambda: self._set_details_collapsed(not self._details_collapsed),
        }
        for sequence, command in bindings.items():
            self.bind(sequence, lambda e, command=command: (command(), "break")[1])
        self.bind("<Escape>", lambda e: self._cancel() if self._busy else None, add="+")

    def _apply_geometry(self) -> None:
        try:
            self.geometry(self.settings.geometry)
        except tk.TclError:  # never let a bad settings value prevent the start
            self.geometry(Settings.geometry)

    def _restore_panes(self) -> None:
        self.update_idletasks()
        try:
            self.main_paned.sashpos(0, max(self.px(300), self.settings.left_width))
            total = self.right_paned.winfo_height()
            automatic = min(max(int(total * 0.25), self.px(90)), self.px(220))
            wanted = self.settings.details_height or automatic
            self._details_height = min(max(wanted, self.px(90)), int(total * 0.45))
            self._set_details_collapsed(self.settings.details_collapsed or self.winfo_height() < self.px(700))
        except tk.TclError:
            pass

    def _set_details_collapsed(self, collapsed: bool) -> None:
        """Collapse the details panel to its header (more room for the graph) or expand it."""
        total = self.right_paned.winfo_height()
        try:
            if collapsed:
                if not self._details_collapsed:
                    self._details_height = max(self.px(90), total - self.right_paned.sashpos(0))
                self.details_body.pack_forget()
                header = self.details_toggle.winfo_reqheight() + self.px(10)
                self.right_paned.sashpos(0, total - header)
            else:
                self.details_body.pack(fill=tk.BOTH, expand=True)
                self.right_paned.sashpos(0, total - (self._details_height or self.px(160)))
        except tk.TclError:
            pass
        self._details_collapsed = collapsed
        self._update_details_title()

    def _update_details_title(self) -> None:
        arrow = "▸" if self._details_collapsed else "▾"
        self.details_toggle.configure(text=f"{arrow} {self._details_title}")

    # ================================================================== status & state
    def _status(self, text: str, kind: str = "info") -> None:
        color = {"error": ERROR_COLOR, "ok": OK_COLOR, "warning": WARNING_COLOR}.get(kind, "")
        self.status_label.configure(foreground=color)
        self.status_var.set(text)

    def _update_controls(self) -> None:
        """Enable/disable widgets according to the busy state and the presence of a graph."""
        has_graph = self.result is not None
        for widget in self._graph_widgets:
            widget.state(["!disabled"] if has_graph and not self._busy else ["disabled"])
        for widget in self._busy_widgets:
            if widget not in self._graph_widgets:
                widget.state(["disabled"] if self._busy else ["!disabled"])
        graph_state = tk.NORMAL if has_graph and not self._busy else tk.DISABLED
        self.file_menu.entryconfigure("Export graph as DOT…", state=graph_state)
        for label in ("Includes", "Included by", "Refresh", "Fit graph", "Zoom in", "Zoom out", "Find…"):
            self.view_menu.entryconfigure(label, state=graph_state)
        self.back_btn.state(["!disabled"] if self.history_pos > 0 and not self._busy else ["disabled"])
        self.fwd_btn.state(["!disabled"] if self.history_pos < len(self.history) - 1 and not self._busy
                           else ["disabled"])
        self.view_menu.entryconfigure("Back", state=tk.NORMAL if self.history_pos > 0 else tk.DISABLED)
        self.view_menu.entryconfigure("Forward", state=tk.NORMAL if self.history_pos < len(self.history) - 1
                                      else tk.DISABLED)
        if has_graph:
            self.graph_header.pack(fill=tk.X, before=self.right_paned)
        else:
            self.graph_header.pack_forget()

    def _config_signature(self) -> tuple:
        project = self.project_var.get().strip()
        return (tuple(self.include_paths()), tuple(self.defines()), self.preprocess_var.get(),
                file_id(project) if project else "", self.fuzzy_var.get())

    def _lists_changed(self) -> None:
        self.config_tabs.tab(0, text=f"Include paths ({len(self.paths_editor.items())})")
        self.config_tabs.tab(1, text=f"Defines ({len(self.defines_editor.items())})")
        self._config_changed()

    def _config_changed(self) -> None:
        self._refresh_index_label()
        self._update_title()

    # ================================================================== inputs
    def include_paths(self) -> list[str]:
        return self.paths_editor.items()

    def set_include_paths(self, paths: list[str]) -> None:
        self.paths_editor.set_items(paths)

    def defines(self) -> list[str]:
        return self.defines_editor.items()

    def set_defines(self, defines: list[str]) -> None:
        self.defines_editor.set_items(defines)

    def _validate_source(self, quiet: bool = False) -> bool:
        path = self.source_var.get().strip()
        if quiet and is_network_path(path):
            return True  # live checks never touch the network; checked when the user presses Show
        error = "" if path and os.path.isfile(path) else ("Choose the file to analyze." if not path
                                                          else "✗ File not found.")
        if error and not quiet:
            self.source_error.configure(text=error)
            self.source_error.pack(anchor=tk.W, pady=(4, 0))
            self.source_entry.focus_set()
            self._status(error.lstrip("✗ "), "error")
        elif not error:
            self.source_error.pack_forget()
        return not error

    def _validate_project(self, quiet: bool = False) -> bool:
        """Check the project folder; shows an inline error (not when ``quiet`` and empty)."""
        path = self.project_var.get().strip()
        if quiet and is_network_path(path):
            return True  # live checks never touch the network; checked when the user acts
        ok = bool(path) and os.path.isdir(path)
        if ok or (quiet and not path):
            self.project_error.pack_forget()
        else:
            self.project_error.configure(text="✗ Folder not found." if path else "Choose the project folder.")
            self.project_error.pack(anchor=tk.W, pady=(4, 0), after=self.project_entry.master)
        return ok

    def _browse_source(self) -> None:
        current = self.source_var.get()
        path = filedialog.askopenfilename(parent=self, title="Choose the file to analyze", filetypes=SOURCE_TYPES,
                                          initialdir=os.path.dirname(current) if current else None)
        if path:
            self.source_var.set(os.path.normpath(path))

    def _browse_project(self, reason: str = "") -> None:
        d = filedialog.askdirectory(parent=self, title=reason or "Choose the project folder",
                                    initialdir=self.project_var.get() or None)
        if d:
            self.project_var.set(os.path.normpath(d))

    @staticmethod
    def _edit_selected(editor: ListEditor, edit: Callable[[int], None]) -> None:
        sel = editor.selection()
        if sel:
            edit(sel[0])

    @staticmethod
    def _path_note(path: str) -> str:
        if is_network_path(path):
            return "  (network)"
        return "" if os.path.isdir(path) else "  (missing)"

    @staticmethod
    def _validate_paths(text: str) -> Optional[str]:
        """Live feedback for include directories (missing ones are allowed, with a warning)."""
        paths = [p.strip() for p in text.split(";") if p.strip()]
        missing = [p for p in paths if not os.path.isdir(p)]
        if not paths:
            return None
        if missing:
            more = f" (+{len(missing) - 1} more)" if len(missing) > 1 else ""
            return f"warn:not found: {missing[0]}{more}"
        return f"ok:{len(paths)} existing director{'y' if len(paths) == 1 else 'ies'}"

    def _add_paths(self) -> None:
        text = ask_string(self, "Add include paths", "Directory to search for includes "
                          "(several: separate them with ';'):", browse=True, validate=self._validate_paths)
        if not text:
            return
        known = set(map(os.path.normcase, self.include_paths()))
        new = [os.path.normpath(p.strip()) for p in text.split(";") if p.strip()]
        new = [p for p in new if os.path.normcase(p) not in known]
        if new:
            self.set_include_paths(self.include_paths() + new)
            self._status(f"{len(new)} include path(s) added.", "ok")

    def _edit_path(self, index: int) -> None:
        current = self.include_paths()[index]
        value = ask_string(self, "Edit include path", "Directory:", current, browse=True,
                           validate=self._validate_paths)
        if value and value.strip():
            self.paths_editor.replace(index, os.path.normpath(value.strip()))

    @staticmethod
    def _split_defines(text: str) -> list[str]:
        """Validate ``;``-separated defines; raises ValueError on the first invalid one."""
        return [normalize_define(part) for part in text.split(";") if part.strip()]

    def _validate_defines(self, text: str) -> Optional[str]:
        try:
            defines = self._split_defines(text)
        except ValueError as exc:
            return str(exc)
        return f"ok:{len(defines)} define(s)" if defines else None

    def _add_defines(self) -> None:
        text = ask_string(self, "Add defines", "NAME, NAME=VALUE or NAME(args)=VALUE — several separated by ';'\n"
                          "Example:  DEBUG;VERSION=3;USE_SSL", validate=self._validate_defines, width=60)
        if text:
            self._merge_defines(self._split_defines(text))

    def _edit_define(self, index: int) -> None:
        current = self.defines()[index]

        def validate(text: str) -> Optional[str]:
            try:
                normalize_define(text)
            except ValueError as exc:
                return str(exc)
            return None
        text = ask_string(self, "Edit define", "NAME, NAME=VALUE or NAME(args)=VALUE:", current,
                          validate=validate, width=60)
        if text:
            self.defines_editor.replace(index, normalize_define(text))

    def _merge_defines(self, defines: list[str], origin: str = "") -> None:
        """Add defines; one with the name of an existing define replaces it in place."""
        current = self.defines()
        position = {define_name(d): i for i, d in enumerate(current)}
        for d in defines:
            name = define_name(d)
            if name in position:
                current[position[name]] = d
            else:
                position[name] = len(current)
                current.append(d)
        self.set_defines(current)
        self.config_tabs.select(1)
        if origin:
            self._status(f"Preset added: {origin}.", "ok")

    def _open_command_dialog(self, load_database: bool = False) -> None:
        if self._busy:
            return
        dialog = CommandDialog(self, self.source_var.get(), len(self.include_paths()), len(self.defines()),
                               load_database=load_database)
        self.wait_window(dialog)
        res = dialog.result
        if not res:
            return
        if res.replace_paths:
            self.set_include_paths(res.include_paths)
        else:
            known = set(map(os.path.normcase, self.include_paths()))
            self.set_include_paths(self.include_paths()
                                   + [p for p in res.include_paths if os.path.normcase(p) not in known])
        if res.replace_defines:
            self.set_defines(res.defines)
        else:
            self._merge_defines(res.defines)
        if res.source_file:
            self.source_var.set(res.source_file)
        self._status(f"Imported {len(res.include_paths)} include path(s) and {len(res.defines)} define(s).", "ok")

    def _refresh_index_label(self) -> None:
        idx = self.analyzer.project
        if idx and self._index_is_current():
            edges = sum(len(v) for v in idx.forward.values())
            self.index_label.configure(text=f"✓ {len(idx.files)} files, {edges} includes indexed",
                                       foreground=OK_COLOR)
        elif idx and self._index_config:
            self.index_label.configure(text="Settings changed: re-indexed on next “Included by”",
                                       foreground=WARNING_COLOR)
        else:
            self.index_label.configure(text="Not indexed yet (done automatically on first “Included by”)",
                                       foreground=MUTED_COLOR)

    # ================================================================== background work
    def _run_async(self, description: str, work: Callable[[Callable[[str], None]], Any],
                   on_done: Callable[[Any], None]) -> None:
        """Run ``work(progress)`` in a thread, then ``on_done(result)`` in the UI thread."""
        if self._busy:
            return
        self._busy = True
        self.analyzer.reset_cancel()
        self._status(description)
        self.busy_frame.pack(side=tk.RIGHT, padx=(12, 0))
        self.progress.start(12)
        self.view.show_overlay(description + "\n\nEsc or Cancel to stop")
        self._update_controls()
        messages: queue.Queue = queue.Queue()

        def worker() -> None:
            try:
                messages.put(("done", work(lambda msg: messages.put(("progress", msg)))))
            except Cancelled:
                messages.put(("cancelled", None))
            except Exception as exc:  # reported in the UI
                messages.put(("error", (exc, traceback.format_exc())))

        def finish() -> None:
            self._busy = False
            self.progress.stop()
            self.busy_frame.pack_forget()
            self.view.hide_overlay()
            self._update_controls()

        def poll() -> None:
            try:
                while True:
                    kind, payload = messages.get_nowait()
                    if kind == "progress":
                        self._status(payload)
                        self.view.show_overlay(payload + "\n\nEsc or Cancel to stop")
                        continue
                    finish()
                    if kind == "done":
                        on_done(payload)
                    elif kind == "cancelled":
                        self._status("Cancelled.", "warning")
                    else:
                        exc, tb = payload
                        print(tb, file=sys.stderr)
                        self._status(f"Error: {exc}", "error")
                        messagebox.showerror("Unexpected error", str(exc), parent=self)
                    return
            except queue.Empty:
                self.after(50, poll)

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, poll)

    def _cancel(self) -> None:
        if self._busy:
            self.analyzer.cancel()
            self._status("Cancelling…", "warning")

    def _apply_config(self) -> bool:
        """Push include paths and defines to the analyzer; ``False`` if a define is invalid."""
        try:
            changed = self.analyzer.set_defines(self.defines(), self.preprocess_var.get())
        except ValueError as exc:
            self.config_tabs.select(1)
            bad = next((i for i, d in enumerate(self.defines()) if not self._is_valid_define(d)), None)
            if bad is not None:
                self.defines_editor.listbox.selection_clear(0, tk.END)
                self.defines_editor.listbox.selection_set(bad)
                self.defines_editor.listbox.see(bad)
                self.defines_editor.listbox.focus_set()
            self._status(f"{exc}. Fix or remove it in the Defines tab.", "error")
            return False
        changed = self.analyzer.set_include_paths(self.include_paths()) or changed
        if changed:
            self._index_config = None
            self._refresh_index_label()
        return True

    @staticmethod
    def _is_valid_define(text: str) -> bool:
        try:
            normalize_define(text)
            return True
        except ValueError:
            return False

    def _index_is_current(self) -> bool:
        project = self.project_var.get().strip()
        return bool(self.analyzer.project and project
                    and self._index_config == (file_id(project), self.fuzzy_var.get())
                    and self._graph_inputs_unchanged())

    def _graph_inputs_unchanged(self) -> bool:
        a = self.analyzer
        return a.defines == [d.strip() for d in self.defines() if d.strip()] \
            and a.preprocess == self.preprocess_var.get() \
            and a.resolver.include_paths == [os.path.abspath(p) for p in self.include_paths() if p]

    def _index_work(self, project: str, fuzzy: bool) -> Callable[[Callable[[str], None]], None]:
        def work(progress):
            self.analyzer.build_project_index(project, fuzzy, progress)
            self._index_config = (file_id(project), fuzzy)
        return work

    def index_project(self) -> None:
        if not self._validate_project():
            self._browse_project("Choose the project folder to index")
            if not self._validate_project():
                return
        if not self._apply_config():
            return
        project = self.project_var.get().strip()

        def done(_):
            self._refresh_index_label()
            idx = self.analyzer.project
            self._status(f"Project indexed: {len(idx.files)} files ({idx.unresolved} includes not resolved, "
                         "usually system headers).", "ok")
        self._run_async("Indexing project…", self._index_work(project, self.fuzzy_var.get()), done)

    # ================================================================== navigation
    def show_source(self, mode: str) -> None:
        if self._busy or not self._validate_source():
            return
        self.navigate(View(mode, os.path.normpath(self.source_var.get().strip())))

    def navigate(self, view: View, push: bool = True, keep_view: bool = False) -> None:
        """Compute and display ``view`` (a mode + root file)."""
        if self._busy or not self._apply_config():
            return
        depth = text_to_depth(self.depth_var.get())
        index_work = None
        if view.mode == DEPENDERS and not self._index_is_current():
            if not self._validate_project():
                self._browse_project(f"Choose the project folder to search for files that include "
                                     f"{os.path.basename(view.path)}")
                if not self._validate_project():
                    self.mode_var.set(self.result.mode if self.result else DEPENDENCIES)
                    self._status("Choose a project folder to see which files include a file.", "warning")
                    return
            index_work = self._index_work(self.project_var.get().strip(), self.fuzzy_var.get())
        show_unresolved = self.unresolved_var.get()
        name = os.path.basename(view.path)
        signature = self._config_signature()

        def work(progress):
            if index_work:
                index_work(progress)
            progress(f"Computing {'includes of' if view.mode == DEPENDENCIES else 'what includes'} {name}…")
            if view.mode == DEPENDERS:
                return self.analyzer.dependers(view.path, depth)
            return self.analyzer.dependencies(view.path, depth, show_unresolved)

        def done(result: GraphResult):
            self.result = result
            self._graph_signature = signature
            if push:
                del self.history[self.history_pos + 1:]
                self.history.append(view)
                self.history_pos = len(self.history) - 1
            self.mode_var.set(view.mode)
            self.view.show(result, keep_view=keep_view)
            self._find_changed()
            self._refresh_index_label()
            self._update_controls()
            self._build_legend()
            self._node_selected(None)  # details of the root + selection hint
            self._update_title()
            self._status(f"{MODE_NAMES[view.mode]}: {result.nodes[result.root].path}")

        what = "includes of" if view.mode == DEPENDENCIES else "what includes"
        self._run_async(f"Computing {what} {name}…", work, done)

    def current_view(self) -> View | None:
        return self.history[self.history_pos] if 0 <= self.history_pos < len(self.history) else None

    def _refresh_current(self, keep_view: bool = False) -> None:
        view = self.current_view()
        if view:
            self.navigate(view, push=False, keep_view=keep_view)

    def _schedule_refresh(self) -> None:
        """View options changed: refresh the graph shortly (debounced)."""
        if self._refresh_job:
            self.after_cancel(self._refresh_job)
        self._refresh_job = self.after(REFRESH_DELAY_MS, self._run_scheduled_refresh)

    def _run_scheduled_refresh(self) -> None:
        self._refresh_job = None
        if self._busy:
            self._schedule_refresh()
        else:
            self._refresh_current()

    def _mode_changed(self) -> None:
        view = self.current_view()
        if view and view.mode != self.mode_var.get():
            self.navigate(View(self.mode_var.get(), view.path))

    def _switch_mode(self, mode: str) -> None:
        if self.current_view():
            self.mode_var.set(mode)
            self._mode_changed()
        else:
            self.show_source(mode)

    def go_back(self) -> None:
        if self.history_pos > 0 and not self._busy:
            self.history_pos -= 1
            self.navigate(self.history[self.history_pos], push=False)

    def go_forward(self) -> None:
        if self.history_pos < len(self.history) - 1 and not self._busy:
            self.history_pos += 1
            self.navigate(self.history[self.history_pos], push=False)

    def _update_title(self) -> None:
        r = self.result
        if not r:
            return
        root = r.nodes[r.root]
        count = len(r.nodes) - 1
        verb = "includes" if r.mode == DEPENDENCIES else "is included by"
        self.title_label.configure(text=f"{root.label} {verb} {count} file{'s' if count != 1 else ''}  ·  "
                                        f"{len(r.edges)} include edges  ·  depth "
                                        f"{depth_to_text(text_to_depth(self.depth_var.get())).lower()}")
        warnings = []
        if self._graph_signature is not None and self._graph_signature != self._config_signature():
            warnings.append("⚠ Settings changed since this graph was computed: press F5 to refresh")
        if r.node_limit_reached:
            warnings.append("⚠ Node limit reached: graph truncated (reduce the depth)")
        if r.preprocess_truncated:
            warnings.append("⚠ Preprocessing stopped at the visit/nesting limit: graph incomplete")
        if warnings:  # a banner over the graph: no layout change
            self.warning_label.configure(text="\n".join(warnings))
            self.warning_label.place(in_=self.view.canvas, x=self.px(8), y=self.px(8))
            self.warning_label.lift()
        else:
            self.warning_label.place_forget()

    def _build_legend(self) -> None:
        r, unit = self.result, self.view.unit
        self.legend.clear()

        def item(draw: Callable[[tk.Canvas], None], text: str, tip: str = "") -> None:
            frame = ttk.Frame(self.legend)
            swatch = tk.Canvas(frame, width=28 * unit, height=16 * unit, highlightthickness=0,
                               background=BACKGROUND)
            draw(swatch)
            swatch.pack(side=tk.LEFT)
            label = ttk.Label(frame, text=text)
            label.pack(side=tk.LEFT, padx=(3, 0))
            if tip:
                Tooltip(frame, tip)
            self.legend.add(frame)

        tips = {"source": ".c / .cpp / .cc / .cxx files", "system": "<header> not found in the include paths: "
                "usually a standard or system header", "unresolved": "\"header\" not found in the include "
                "paths: usually a missing include path"}
        for key, text, count in legend_entries(r):
            item(lambda c, key=key: draw_node_swatch(c, key, unit), f"{text} · {count}" if key != "root" else text,
                 tips.get(key, ""))
        kinds = self.view.edge_kinds()
        if EDGE_CYCLE in kinds:
            item(lambda c: draw_edge_swatch(c, EDGE_CYCLE, unit), "Include cycle",
                 "These files include each other, directly or indirectly")
        if EDGE_BACK in kinds:
            item(lambda c: draw_edge_swatch(c, EDGE_BACK, unit), "Include of a file already shown",
                 "The included file is already shown at the same or an earlier level (reached through another path)")
        if r.truncated:
            item(lambda c: draw_truncated_swatch(c, unit), "More levels hidden",
                 "Increase the depth or double-click the file to explore further")
        selection = ttk.Label(self.legend, text="Selected file:", foreground=MUTED_COLOR)
        self.legend.add(selection)
        item(lambda c: draw_focus_swatch(c, "chain", unit), "chain from root",
             "The include path that pulls the selected file into the graph")
        item(lambda c: draw_focus_swatch(c, "out", unit), "includes", "Files the selected file includes")
        item(lambda c: draw_focus_swatch(c, "in", unit), "included by", "Files that include the selected file")

    # ================================================================== graph callbacks
    def _node_selected(self, nid: Optional[str]) -> None:
        if not self.result:
            return
        self._show_details(nid or self.result.root)
        if nid and nid != self.result.root:
            chain = self.result.include_chain(nid)
            text = " › ".join(self.result.nodes[n].label for n in chain)
            label = "Pulled in via" if self.result.mode == DEPENDENCIES else "Includes it via"
            self.chain_label.configure(text=f"{label}:  {text}", foreground="#1f2328")
        else:
            self.chain_label.configure(text=CHAIN_HINT, foreground=MUTED_COLOR)

    def _node_activated(self, nid: str) -> None:
        node = self.result.nodes[nid] if self.result else None
        if not node:
            return
        if not node.resolved:
            self._status(f"{node.label} was not found in the include paths: it cannot be explored.", "warning")
        elif nid != self.result.root:
            self.navigate(View(self.result.mode, node.path))

    def _node_hovered(self, nid: Optional[str]) -> None:
        if nid and self.result:
            node = self.result.nodes[nid]
            self.hover_var.set(node.path or f"{node.label}  (not found in the include paths)")
        else:
            self.hover_var.set("")

    def _node_menu(self, nid: str, x: int, y: int) -> None:
        node = self.result.nodes[nid]
        menu = tk.Menu(self, tearoff=False)
        state = tk.NORMAL if node.resolved else tk.DISABLED
        menu.add_command(label=f"Show what {node.label} includes", state=state,
                         command=lambda: self.navigate(View(DEPENDENCIES, node.path)))
        menu.add_command(label=f"Show what includes {node.label}", state=state,
                         command=lambda: self.navigate(View(DEPENDERS, node.path)))
        menu.add_separator()
        menu.add_command(label="Use as file to analyze", state=state, command=lambda: self.source_var.set(node.path))
        menu.add_command(label="Open file", state=state, command=lambda: self._open_file(node.path))
        menu.add_command(label="Open containing folder", state=state,
                         command=lambda: self._open_folder(node.path))
        menu.add_command(label="Copy path", accelerator="Ctrl+C", command=lambda: self._copy(node.path or node.label))
        menu.tk_popup(x, y)

    def _display_path(self, path: str) -> str:
        project = self.project_var.get().strip()
        if project:
            try:
                rel = os.path.relpath(path, project)
                if not rel.startswith(".."):
                    return rel
            except ValueError:  # different drives
                pass
        return path

    def _set_details_text(self, parts: list[tuple[str, Any]]) -> None:
        t = self.details
        t.configure(state=tk.NORMAL)
        t.delete("1.0", tk.END)
        for text, tags in parts:
            t.insert(tk.END, text, tags)
        t.configure(state=tk.DISABLED)

    def _show_details(self, nid: str) -> None:
        r = self.result
        node = r.nodes[nid]
        self._details_title = f"Details — {node.label}"
        self._update_details_title()
        parts: list[tuple[str, Any]] = [(node.label, "title"),
                                        (f"   {self._display_path(node.path) if node.path else 'not found in the include paths'}\n",
                                         "dim")]
        link_count = 0

        def link(target: Optional[str], text: str) -> tuple[str, Any]:
            nonlocal link_count
            if target and target in r.nodes and target != nid:
                link_count += 1
                tag = f"nav{link_count}"
                self.details.tag_bind(tag, "<Button-1>", lambda e, t=target: self.view.select(t))
                return text, ("link", tag)
            return text, ()

        if nid != r.root:
            chain = r.include_chain(nid)
            label = "Pulled in via" if r.mode == DEPENDENCIES else "Includes it via"
            parts.append((f"{label}: ", "h"))
            for k, n in enumerate(chain):
                parts.append(link(n, r.nodes[n].label))
                parts.append((" › " if k < len(chain) - 1 else "\n", "dim"))
        if node.resolved:
            in_unit = nid in r.active_includes
            incs = r.active_includes[nid] if in_unit else self.analyzer.direct_includes(node.path)
            parts.append((f"\nIncludes ({len(incs)})\n", "h"))
            for inc, path in incs:
                parts.append((f"  {inc.line:>4}  ", "dim"))
                parts.append(link(file_id(path) if path else None, inc.spelling()))
                parts.append((f"  {self._display_path(path)}\n", "dim") if path else ("  not found\n", "missing"))
            if self.analyzer.preprocess:
                inactive = self.analyzer.inactive_includes(node.path, incs)
                if inactive:
                    context = "in this translation unit" if in_unit else "file evaluated on its own"
                    parts.append((f"\nExcluded by #if/#ifdef ({len(inactive)}, {context})\n", "h"))
                    for inc in inactive:
                        parts.append((f"  {inc.line:>4}  {inc.spelling()}\n", "dim"))
            idx = self.analyzer.project
            if idx:
                users = sorted(idx.dependers_of(nid), key=lambda f: idx.paths.get(f, f).lower())
                parts.append((f"\nIncluded by ({len(users)} in the project)\n", "h"))
                for u in users:
                    parts.append(("  ", ()))
                    parts.append(link(u, os.path.basename(idx.paths[u])))
                    parts.append((f"  {self._display_path(idx.paths[u])}\n", "dim"))
            else:
                parts.append(("\nUse “Included by” (or Index now) to see which project files include it.\n", "dim"))
        self._set_details_text(parts)

    # ================================================================== find
    def _focus_find(self) -> None:
        if self.result:
            self.find_entry.focus_set()
            self.find_entry.select_range(0, tk.END)

    def _find_changed(self) -> None:
        matches = self.view.find(self.find_var.get())
        self._find_index = -1
        if not self.find_var.get().strip():
            self.find_count.configure(text="", foreground=MUTED_COLOR)
        else:
            self.find_count.configure(text=f"{len(matches)} found" if matches else "none",
                                      foreground=MUTED_COLOR if matches else ERROR_COLOR)

    def _find_step(self, step: int) -> None:
        matches = self.view.matches
        if not matches:
            return
        self._find_index = (self._find_index + step) % len(matches)
        self.view.select(matches[self._find_index])
        self.view.center_on(matches[self._find_index])
        self.find_count.configure(text=f"{self._find_index + 1} / {len(matches)}")

    # ================================================================== misc actions
    def _export_dot(self) -> None:
        if not self.result or self._busy:
            return
        root = self.result.nodes[self.result.root].label
        path = filedialog.asksaveasfilename(parent=self, title="Export graph as Graphviz DOT",
                                            initialfile=f"{os.path.splitext(root)[0]}_{self.result.mode}.dot",
                                            defaultextension=".dot",
                                            filetypes=[("Graphviz", "*.dot *.gv"), ("All files", "*.*")])
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(to_dot(self.result))
            self._status(f"Graph exported to {path}", "ok")

    def _open_file(self, path: str) -> None:
        """Open a C/C++ file with its associated editor.

        Graph nodes come from the analysed code, so an include could point to a
        program or a script: only sources/headers are opened (see :mod:`cpp_header_walker.security`).
        """
        reason = check_openable(path, SCAN_EXTENSIONS)
        if reason:
            self._status(f"Not opened: {os.path.basename(path)} — {reason}. "
                         "Use “Open containing folder” to inspect it.", "warning")
            return
        self._launch(path)

    def _open_folder(self, path: str) -> None:
        folder = os.path.dirname(os.path.abspath(path))
        if is_network_path(folder) or not os.path.isdir(folder):
            self._status(f"Not opened: {folder} is not a local folder.", "warning")
            return
        self._launch(folder)

    def _launch(self, path: str) -> None:
        """Hand a vetted local file or folder to the desktop (no shell is involved)."""
        try:
            command = open_command(path)
            if command is None:
                os.startfile(os.path.abspath(path))  # noqa: S606 - vetted by _open_file/_open_folder
            else:
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except OSError as exc:
            self._status(f"Cannot open {path}: {exc}", "error")

    def _copy(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self._status(f"Copied: {text}", "ok")

    def _show_shortcuts(self) -> None:
        window = tk.Toplevel(self)
        window.title("Keyboard shortcuts")
        window.transient(self)
        tree = ttk.Treeview(window, columns=("keys", "action"), show="headings", height=len(SHORTCUTS),
                            selectmode="none")
        tree.heading("keys", text="Shortcut", anchor=tk.W)
        tree.heading("action", text="Action", anchor=tk.W)
        tree.column("keys", width=self.px(250), anchor=tk.W)
        tree.column("action", width=self.px(390), anchor=tk.W)
        for keys, action in SHORTCUTS:
            tree.insert("", tk.END, values=(keys, action))
        tree.pack(fill=tk.BOTH, expand=True, padx=self.px(10), pady=(self.px(10), self.px(6)))
        close = ttk.Button(window, text="Close", command=window.destroy, default="active")
        close.pack(pady=(0, self.px(10)))
        window.bind("<Escape>", lambda e: window.destroy())
        window.bind("<Return>", lambda e: window.destroy())
        center_on(window, self)
        close.focus_set()

    def _show_about(self) -> None:
        from . import __version__
        messagebox.showinfo("About", f"cpp_header_walker {__version__}\n\n"
                                     "Interactive include-dependency graphs for C and C++.", parent=self)

    # ================================================================== shutdown
    def _on_close(self) -> None:
        s = self.settings
        s.source_file = self.source_var.get()
        s.include_paths = self.include_paths()
        s.defines = self.defines()
        s.preprocess = self.preprocess_var.get()
        s.project_dir = self.project_var.get()
        s.depth = text_to_depth(self.depth_var.get())
        s.show_unresolved = self.unresolved_var.get()
        s.fuzzy_match = self.fuzzy_var.get()
        s.geometry = self.geometry()
        try:
            s.left_width = self.main_paned.sashpos(0)
            s.details_collapsed = self._details_collapsed
            s.details_height = self._details_height if self._details_collapsed else \
                self.right_paned.winfo_height() - self.right_paned.sashpos(0)
        except tk.TclError:
            pass
        s.save(self.settings_path)
        self.destroy()


def enable_dpi_awareness() -> None:
    """Render crisply on high-DPI Windows displays (instead of bitmap stretching)."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def main() -> None:
    enable_dpi_awareness()
    App().mainloop()
