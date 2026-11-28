"""Interactive Tkinter canvas displaying a :class:`~cpp_header_walker.scanner.GraphResult`.

Interactions
------------
* Click a node: select it (``on_select``). Its include chain from the root,
  what it includes (orange) and what includes it (blue) are highlighted and
  the rest of the graph is dimmed. Click the background to deselect.
* Double-click or Enter: ``on_activate`` (the app re-roots the graph on it).
  The double-click acts on the file under the *first* click, so it is
  reliable even if the layout around the canvas changes in between.
* Right-click, Shift+F10 or the Menu key: ``on_menu(node_id, x_root, y_root)``.
* Arrow keys: move the selection (←/→ along edges, ↑/↓ within a column).
* Drag: pan. Mouse wheel: zoom around the pointer.
* Hover: temporary highlight, reported through ``on_hover``.

Positions come from :mod:`cpp_header_walker.layout` in world coordinates; the canvas is
redrawn at the current zoom factor so text stays crisp. Canvas items carry
tags (``edge``, ``ef<i>``/``et<i>`` for edges from/to node ``i``, ``label``…)
so restyling for a highlight is a handful of ``itemconfigure`` calls.
"""
from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from collections import Counter, defaultdict
from typing import Callable, Optional

from .layout import Box, display_label, layout
from .scanner import DEPENDENCIES, GraphResult, Node, find_cycle_edges, is_source_file

MIN_SCALE, MAX_SCALE = 0.08, 3.0
PAN_THRESHOLD = 4

# name: (fill, outline, text). Outlines >= 3:1 and text >= 6.4:1 against their fill.
PALETTE = {
    "root": ("#1f5fa8", "#163f73", "#ffffff"),
    "source": ("#cfeedd", "#2b8a4e", "#123a22"),
    "project": ("#d6e6fb", "#3f74c4", "#10284a"),
    "external": ("#e6e7ea", "#6f7680", "#24292f"),
    "system": ("#f1f3f5", "#8a929c", "#5f6773"),      # <header> not found: usually a system header
    "unresolved": ("#fde9c4", "#b7791f", "#5c3d0a"),  # "header" not found: usually a setup problem
}
UNRESOLVED_STYLES = ("system", "unresolved")
BACKGROUND = "#fbfbfc"
EDGE_COLOR = "#7b8794"
EDGE_DIM = "#dfe3e8"
TEXT_DIM = "#9aa3ad"
OUTLINE_DIM = "#d5dae1"
CYCLE_COLOR = "#c2255c"
OUT_COLOR = "#d9480f"      # what the focused file includes
IN_COLOR = "#087f8c"       # what includes the focused file
CHAIN_COLOR = "#1971c2"    # include chain from the root (drawn thicker)
SELECT_COLOR = "#1971c2"
MATCH_COLOR = "#7048e8"
BACK_DASH = (6, 4)

EDGE_FORWARD, EDGE_BACK, EDGE_CYCLE = "e_forward", "e_back", "e_cycle"


def node_style(result: GraphResult, node: Node) -> str:
    """Palette key of a node."""
    if node.id == result.root:
        return "root"
    if not node.resolved:
        return "system" if node.label.startswith("<") else "unresolved"
    if is_source_file(node.path):
        return "source"
    if node.in_project is False:
        return "external"
    return "project"


def legend_entries(result: GraphResult) -> list[tuple[str, str, int]]:
    """(palette key, label, count) for the node categories present in ``result``."""
    counts = Counter(node_style(result, n) for n in result.nodes.values())
    indexed = any(n.in_project is not None for n in result.nodes.values())
    labels = {
        "root": "Current root", "source": "Source file",
        "project": "Project header" if indexed else "Header",
        "external": "Header outside project", "system": "System header (not searched)",
        "unresolved": "Not found",
    }
    return [(key, labels[key], counts[key]) for key in PALETTE if counts[key]]


def draw_node_swatch(canvas: tk.Canvas, key: str, unit: float = 1.0) -> None:
    fill, outline, _ = PALETTE[key]
    canvas.create_rectangle(2, 2, 24 * unit, 13 * unit, fill=fill, outline=outline, width=max(1, round(1.5 * unit)),
                            dash=(3, 2) if key in UNRESOLVED_STYLES else ())


def draw_edge_swatch(canvas: tk.Canvas, kind: str, unit: float = 1.0) -> None:
    color = CYCLE_COLOR if kind == EDGE_CYCLE else EDGE_COLOR
    canvas.create_line(2, 8 * unit, 26 * unit, 8 * unit, fill=color, width=max(1, 1.5 * unit), arrow=tk.LAST,
                       arrowshape=(7 * unit, 8 * unit, 3 * unit), dash=BACK_DASH if kind == EDGE_BACK else ())


def draw_truncated_swatch(canvas: tk.Canvas, unit: float = 1.0) -> None:
    fill, outline, _ = PALETTE["project"]
    canvas.create_rectangle(2, 3 * unit, 16 * unit, 13 * unit, fill=fill, outline=outline, width=max(1, unit))
    canvas.create_polygon(18 * unit, 4 * unit, 25 * unit, 8 * unit, 18 * unit, 12 * unit, fill=outline, outline="")


def draw_focus_swatch(canvas: tk.Canvas, kind: str, unit: float = 1.0) -> None:
    """Legend swatch for the selection highlight: ``chain``, ``out`` (includes) or ``in`` (included by)."""
    color, width = {"chain": (CHAIN_COLOR, 3), "out": (OUT_COLOR, 2), "in": (IN_COLOR, 2)}[kind]
    canvas.create_line(2, 8 * unit, 26 * unit, 8 * unit, fill=color, width=width * unit, arrow=tk.LAST,
                       arrowshape=(7 * unit, 8 * unit, 3 * unit))


class GraphView(tk.Frame):
    """Scrollable, zoomable, keyboard-navigable graph canvas."""

    def __init__(self, master, on_select: Callable[[Optional[str]], None] | None = None,
                 on_activate: Callable[[str], None] | None = None,
                 on_menu: Callable[[str, int, int], None] | None = None,
                 on_hover: Callable[[Optional[str]], None] | None = None,
                 on_copy: Callable[[str], None] | None = None) -> None:
        super().__init__(master)
        self.on_select, self.on_activate, self.on_menu = on_select, on_activate, on_menu
        self.on_hover, self.on_copy = on_hover, on_copy

        self.canvas = tk.Canvas(self, background=BACKGROUND, highlightthickness=1,
                                highlightbackground="#d0d7de", highlightcolor="#3f74c4", takefocus=1)
        xs = tk.Scrollbar(self, orient=tk.HORIZONTAL, command=self.canvas.xview)
        ys = tk.Scrollbar(self, orient=tk.VERTICAL, command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=xs.set, yscrollcommand=ys.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)

        #: Size multiplier for the screen DPI (1.0 at 96 dpi).
        self.unit = max(1.0, self.winfo_fpixels("1i") / 96)
        base = tkfont.nametofont("TkDefaultFont")
        self.font_family = base.actual("family")
        self.font_size = abs(base.actual("size")) or 9
        self._measure_font = tkfont.Font(family=self.font_family, size=self.font_size)

        self.result: Optional[GraphResult] = None
        self.boxes: dict[str, Box] = {}
        self.scale = 1.0
        self.selected: Optional[str] = None
        self.matches: list[str] = []
        self._hovered: Optional[str] = None
        self._index: dict[str, int] = {}
        self._item_to_node: dict[int, str] = {}
        self._node_items: dict[str, tuple[int, int]] = {}
        self._edge_items: dict[tuple[str, str], int] = {}
        self._edge_kind: dict[tuple[str, str], str] = {}
        self._adjacent: dict[str, set[str]] = {}
        self._columns: dict[int, list[str]] = {}
        self._column_of: dict[str, int] = {}
        self._overlay_text: Optional[str] = None
        self._placeholder: Optional[tk.Widget] = None
        self._press: Optional[tuple[int, int, Optional[str]]] = None
        self._last_press_node: Optional[str] = None
        self._panning = False

        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_drag)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Double-Button-1>", self._on_double)
        c.bind("<Button-3>", self._on_right_click)
        c.bind("<Motion>", self._on_motion)
        c.bind("<Leave>", lambda e: self._set_hover(None))
        c.bind("<MouseWheel>", self._on_wheel)                          # Windows / macOS
        c.bind("<Button-4>", lambda e: self._zoom_at(1.15, e.x, e.y))  # X11
        c.bind("<Button-5>", lambda e: self._zoom_at(1 / 1.15, e.x, e.y))
        c.bind("<Configure>", self._on_configure)
        for key, (dx, dy) in {"Left": (-1, 0), "Right": (1, 0), "Up": (0, -1), "Down": (0, 1)}.items():
            c.bind(f"<{key}>", lambda e, dx=dx, dy=dy: self._move_selection(dx, dy))
        c.bind("<Return>", lambda e: self.selected and self.on_activate and self.on_activate(self.selected))
        c.bind("<Escape>", lambda e: self.select(None))
        c.bind("<Shift-F10>", lambda e: self._menu_for_selection())
        if self.tk.call("tk", "windowingsystem") == "win32":
            c.bind("<App>", lambda e: self._menu_for_selection())
        c.bind("<Control-c>", lambda e: self.selected and self.on_copy and self.on_copy(self.selected))

    # ------------------------------------------------------------------ public API
    def show(self, result: GraphResult, keep_view: bool = False) -> None:
        """Display a new graph (fitted and centred unless ``keep_view``)."""
        self.result = result
        self.matches = []
        self.selected = None
        self._hovered = None
        self.boxes = layout(result, self._measure_font.measure, self.unit)
        self._index = {nid: i for i, nid in enumerate(result.nodes)}
        self._classify_edges()
        self.canvas.delete("placeholder")
        if keep_view:
            self.redraw()
        else:
            self.fit()

    def clear(self) -> None:
        self.result, self.boxes, self.selected, self.matches = None, {}, None, []
        self._edge_kind = {}
        self.canvas.delete("all")
        self.canvas.configure(scrollregion=(0, 0, 0, 0))
        self._place_placeholder()

    def edge_kinds(self) -> set[str]:
        """Kinds of edges present (for the legend)."""
        return set(self._edge_kind.values())

    def set_placeholder(self, widget: tk.Widget) -> None:
        """Widget shown centred on the canvas while there is no graph (empty state)."""
        self._placeholder = widget
        self._place_placeholder()

    def show_overlay(self, text: str) -> None:
        """Busy message drawn over the graph until :meth:`hide_overlay`."""
        self._overlay_text = text
        self.canvas.itemconfigure("placeholder", state="hidden")  # embedded windows draw above items
        self._draw_overlay()

    def hide_overlay(self) -> None:
        self._overlay_text = None
        self.canvas.delete("overlay")
        self.canvas.itemconfigure("placeholder", state="normal")

    def fit(self) -> None:
        """Zoom so the whole graph fits (never above 100%), and centre on the root."""
        if not self.boxes:
            return
        self.update_idletasks()
        cw, ch = max(self.canvas.winfo_width(), 100), max(self.canvas.winfo_height(), 100)
        x0, y0, x1, y1 = self._world_bbox()
        self.scale = max(MIN_SCALE, min(1.0, (cw - 40) / max(x1 - x0, 1), (ch - 40) / max(y1 - y0, 1)))
        self.redraw()
        if self.scale <= MIN_SCALE:  # graph too big to fit: show the root
            self.center_on(self.result.root)
        else:
            self._scroll_to(((x0 + x1) / 2) * self.scale - cw / 2, ((y0 + y1) / 2) * self.scale - ch / 2)
        self._draw_overlay()

    def zoom(self, factor: float) -> None:
        self._zoom_at(factor, self.canvas.winfo_width() / 2, self.canvas.winfo_height() / 2)

    def center_on(self, nid: str) -> None:
        box = self.boxes.get(nid)
        if box:
            self._scroll_to(box.cx * self.scale - self.canvas.winfo_width() / 2,
                            box.cy * self.scale - self.canvas.winfo_height() / 2)

    def ensure_visible(self, nid: str) -> None:
        box = self.boxes.get(nid)
        if not box:
            return
        c, s = self.canvas, self.scale
        left, top = c.canvasx(0), c.canvasy(0)
        right, bottom = left + c.winfo_width(), top + c.winfo_height()
        if box.x * s < left or (box.x + box.w) * s > right or box.y * s < top or (box.y + box.h) * s > bottom:
            self.center_on(nid)

    def select(self, nid: Optional[str], notify: bool = True) -> None:
        """Select a node (``None`` to clear) and highlight its relations."""
        if nid is not None and nid not in self.boxes:
            return
        self.selected = nid
        self._apply_focus()
        if nid:
            self.ensure_visible(nid)
        if notify and self.on_select:
            self.on_select(nid)

    def find(self, text: str) -> list[str]:
        """Outline nodes whose label contains ``text``; return them, closest to the root first."""
        text = text.strip().lower()
        if not self.result or not text:
            self.matches = []
        else:
            self.matches = sorted((nid for nid, n in self.result.nodes.items() if text in n.label.lower()),
                                  key=lambda n: (self.result.depth.get(n, 0), self.result.nodes[n].label.lower()))
        self._draw_matches()
        return list(self.matches)

    # ------------------------------------------------------------------ geometry helpers
    def _world_bbox(self) -> tuple[float, float, float, float]:
        return (min(b.x for b in self.boxes.values()), min(b.y for b in self.boxes.values()),
                max(b.x + b.w for b in self.boxes.values()), max(b.y + b.h for b in self.boxes.values()))

    def _column(self, nid: str) -> int:
        d = self.result.depth.get(nid, 0)
        return d if self.result.mode == DEPENDENCIES else -d

    def _classify_edges(self) -> None:
        result = self.result
        cycles = find_cycle_edges(result.edges)
        self._edge_kind = {}
        self._adjacent = defaultdict(set)
        for src, dst in result.edges:
            if (src, dst) in cycles:
                kind = EDGE_CYCLE
            elif self._column(src) < self._column(dst):
                kind = EDGE_FORWARD
            else:
                kind = EDGE_BACK
            self._edge_kind[(src, dst)] = kind
            self._adjacent[src].add(dst)
            self._adjacent[dst].add(src)
        self._columns = defaultdict(list)
        self._column_of = {}
        for nid in self.boxes:
            col = self._column(nid)
            self._column_of[nid] = col
            self._columns[col].append(nid)
        for col in self._columns.values():
            col.sort(key=lambda n: self.boxes[n].y)

    # ------------------------------------------------------------------ drawing
    def redraw(self) -> None:
        c, s, u, result = self.canvas, self.scale, self.unit, self.result
        c.delete("all")
        self._item_to_node.clear()
        self._node_items.clear()
        self._edge_items.clear()
        if not result:
            self._place_placeholder()
            return
        boxes = self.boxes
        width = max(1.0, 1.5 * s * u)
        arrowshape = (9 * s * u, 11 * s * u, 4 * s * u)
        column_right: dict[int, float] = {}
        for nid, b in boxes.items():
            col = self._column_of[nid]
            column_right[col] = max(column_right.get(col, b.x + b.w), b.x + b.w)

        out_off, in_off = self._attachment_offsets()
        for (src, dst), kind in self._edge_kind.items():
            a, b = boxes.get(src), boxes.get(dst)
            if not a or not b:
                continue
            col_a, col_b = self._column_of[src], self._column_of[dst]
            if col_a < col_b:      # includer left of included: right side -> left side
                x1, y1 = (a.x + a.w) * s, a.cy * s + out_off.get((src, dst), 0)
                x2, y2 = b.x * s, b.cy * s + in_off.get((src, dst), 0)
                bend = max(40 * s * u, abs(x2 - x1) / 2)
                points = (x1, y1, x1 + bend, y1, x2 - bend, y2, x2, y2)
            elif col_a > col_b:    # back edge: curve below, from the left side to the right side
                x1, y1, x2, y2 = a.x * s, a.cy * s, (b.x + b.w) * s, b.cy * s
                dip, out = 28 * s * u, 40 * s * u
                points = (x1, y1, x1 - out, y1 + dip, x2 + out, y2 + dip, x2, y2)
            else:                  # same column: loop past the widest box of the column
                right = (column_right[col_a] + 30 * u) * s
                points = ((a.x + a.w) * s, a.cy * s, right, a.cy * s, right, b.cy * s, (b.x + b.w) * s, b.cy * s)
            item = c.create_line(*points, smooth=True, width=width, arrow=tk.LAST, arrowshape=arrowshape,
                                 fill=CYCLE_COLOR if kind == EDGE_CYCLE else EDGE_COLOR,
                                 dash=BACK_DASH if kind == EDGE_BACK else (),
                                 tags=("edge", kind, f"ef{self._index[src]}", f"et{self._index[dst]}"))
            self._edge_items[(src, dst)] = item

        font_size = round(self.font_size * s)
        font = (self.font_family, font_size) if font_size >= 4 else None
        italic = (self.font_family, font_size, "italic") if font else None
        tri = 6 * u * s
        for nid, box in boxes.items():
            node = result.nodes[nid]
            style = node_style(result, node)
            fill, outline, fg = PALETTE[style]
            tags = ("node", f"n{self._index[nid]}")
            x0, y0, x1, y1 = box.x * s, box.y * s, (box.x + box.w) * s, (box.y + box.h) * s
            rect = c.create_rectangle(x0, y0, x1, y1, fill=fill, outline=outline, width=max(1, round(1.5 * s * u)),
                                      dash=(4, 2) if not node.resolved else (), tags=tags + ("rect", f"rect_{style}"))
            text = c.create_text((x0 + x1) / 2, (y0 + y1) / 2, text=display_label(result, nid), fill=fg,
                                 font=italic if style in UNRESOLVED_STYLES else font,
                                 tags=tags + ("label", f"lbl_{style}")) if font else 0
            if nid in result.truncated:  # more neighbours hidden: triangle on the side they would appear
                cy, gap = (y0 + y1) / 2, 3 * s * u
                if result.mode == DEPENDENCIES:
                    pts = (x1 + gap, cy - tri, x1 + gap + tri * 1.3, cy, x1 + gap, cy + tri)
                else:
                    pts = (x0 - gap, cy - tri, x0 - gap - tri * 1.3, cy, x0 - gap, cy + tri)
                self._item_to_node[c.create_polygon(*pts, fill=outline, outline="", tags=tags + ("trunc",))] = nid
            self._item_to_node[rect] = nid
            if text:
                self._item_to_node[text] = nid
            self._node_items[nid] = (rect, text)
        self._update_scrollregion()
        self._apply_focus()
        self._draw_matches()
        self._draw_overlay()

    def _attachment_offsets(self) -> tuple[dict, dict]:
        """Vertical offsets spreading the forward edges along the sides of the boxes."""
        s, u = self.scale, self.unit
        outgoing: dict[str, list[str]] = defaultdict(list)
        incoming: dict[str, list[str]] = defaultdict(list)
        for src, dst in self._edge_kind:
            if self._column_of[src] < self._column_of[dst]:
                outgoing[src].append(dst)
                incoming[dst].append(src)

        def spread(node: str, others: list[str]) -> list[tuple[str, float]]:
            others.sort(key=lambda o: self.boxes[o].cy)
            n = len(others)
            step = min(3 * u * s, self.boxes[node].h * s * 0.7 / (n - 1)) if n > 1 else 0
            return [(o, (k - (n - 1) / 2) * step) for k, o in enumerate(others)]

        out_off = {(node, o): off for node, others in outgoing.items() for o, off in spread(node, others)}
        in_off = {(o, node): off for node, others in incoming.items() for o, off in spread(node, others)}
        return out_off, in_off

    def _reset_styles(self) -> None:
        c, width = self.canvas, max(1.0, 1.5 * self.scale * self.unit)
        c.itemconfigure(EDGE_FORWARD, fill=EDGE_COLOR, width=width)
        c.itemconfigure(EDGE_BACK, fill=EDGE_COLOR, width=width)
        c.itemconfigure(EDGE_CYCLE, fill=CYCLE_COLOR, width=width)
        for style, (_, outline, fg) in PALETTE.items():
            c.itemconfigure(f"lbl_{style}", fill=fg)
            c.itemconfigure(f"rect_{style}", outline=outline)

    def _apply_focus(self) -> None:
        """Highlight the hovered (or else the selected) node's relations."""
        c, result = self.canvas, self.result
        c.delete("selbox")
        if not result or not self.boxes:
            return
        self._reset_styles()
        focus = self._hovered or self.selected
        if focus and focus in self._index:
            width = max(1.0, 1.5 * self.scale * self.unit)
            i = self._index[focus]
            c.itemconfigure("edge", fill=EDGE_DIM)
            c.itemconfigure("label", fill=TEXT_DIM)
            c.itemconfigure("rect", outline=OUTLINE_DIM)
            c.itemconfigure(f"ef{i}", fill=OUT_COLOR, width=width * 1.6)
            c.itemconfigure(f"et{i}", fill=IN_COLOR, width=width * 1.6)
            c.tag_raise(f"ef{i}")
            c.tag_raise(f"et{i}")
            chain = result.path_from_root(focus)
            for p, ch in zip(chain, chain[1:]):
                item = self._edge_items.get((p, ch) if result.mode == DEPENDENCIES else (ch, p))
                if item:
                    c.itemconfigure(item, fill=CHAIN_COLOR, width=width * 3)
                    c.tag_raise(item)
            for nid in {focus} | self._adjacent.get(focus, set()) | set(chain):
                rect, text = self._node_items.get(nid, (0, 0))
                _, outline, fg = PALETTE[node_style(result, result.nodes[nid])]
                if rect:
                    c.itemconfigure(rect, outline=outline)
                if text:
                    c.itemconfigure(text, fill=fg)
            c.tag_raise("node")
        if self.selected and self.selected in self.boxes:
            b, s, u = self.boxes[self.selected], self.scale, self.unit
            pad = 3 * u * s
            c.create_rectangle(b.x * s - pad, b.y * s - pad, (b.x + b.w) * s + pad, (b.y + b.h) * s + pad,
                               outline=SELECT_COLOR, width=max(2, round(2.5 * s * u)), tags=("selbox",))
        c.tag_raise("matchbox")
        c.tag_raise("overlay")

    def _draw_matches(self) -> None:
        c, s, u = self.canvas, self.scale, self.unit
        c.delete("matchbox")
        pad = 5 * u * s
        for nid in self.matches:
            b = self.boxes.get(nid)
            if b:
                c.create_rectangle(b.x * s - pad, b.y * s - pad, (b.x + b.w) * s + pad, (b.y + b.h) * s + pad,
                                   outline=MATCH_COLOR, width=max(2, round(3 * s * u)), tags=("matchbox",))
        c.tag_raise("overlay")

    def _draw_overlay(self) -> None:
        c = self.canvas
        c.delete("overlay")
        if not self._overlay_text:
            return
        x, y = c.canvasx(c.winfo_width() / 2), c.canvasy(c.winfo_height() / 2)
        text = c.create_text(x, y, text=self._overlay_text, fill="#1f2328",
                             font=(self.font_family, self.font_size + 2), tags=("overlay",))
        x0, y0, x1, y1 = c.bbox(text)
        pad = 16 * self.unit
        rect = c.create_rectangle(x0 - pad, y0 - pad, x1 + pad, y1 + pad, fill="white", outline="#c9ced6",
                                  tags=("overlay",))
        c.tag_lower(rect, text)
        c.tag_raise("overlay")

    def _place_placeholder(self) -> None:
        c = self.canvas
        c.delete("placeholder")
        if self.result is None and self._placeholder is not None:
            c.xview_moveto(0)
            c.yview_moveto(0)
            c.create_window(c.winfo_width() / 2, c.winfo_height() / 2, window=self._placeholder,
                            tags=("placeholder",))

    def _update_scrollregion(self) -> None:
        if not self.boxes:
            return
        x0, y0, x1, y1 = (v * self.scale for v in self._world_bbox())
        pad_x, pad_y = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.canvas.configure(scrollregion=(x0 - pad_x, y0 - pad_y, x1 + pad_x, y1 + pad_y))

    def _scroll_to(self, left: float, top: float) -> None:
        """Scroll so canvas coordinate (left, top) is at the window's top-left corner."""
        region = self.canvas.cget("scrollregion").split()
        if len(region) != 4:
            return
        rx0, ry0, rx1, ry1 = map(float, region)
        self.canvas.xview_moveto((left - rx0) / max(rx1 - rx0, 1))
        self.canvas.yview_moveto((top - ry0) / max(ry1 - ry0, 1))

    # ------------------------------------------------------------------ interaction
    def _node_at(self, x: int, y: int) -> Optional[str]:
        cx, cy = self.canvas.canvasx(x), self.canvas.canvasy(y)
        for item in reversed(self.canvas.find_overlapping(cx - 1, cy - 1, cx + 1, cy + 1)):
            if item in self._item_to_node:
                return self._item_to_node[item]
        return None

    def _set_hover(self, nid: Optional[str]) -> None:
        if nid == self._hovered:
            return
        self._hovered = nid
        self._apply_focus()
        self.canvas.configure(cursor="hand2" if nid else "")
        if self.on_hover:
            self.on_hover(nid)

    def _on_configure(self, _event) -> None:
        self._update_scrollregion()
        self._place_placeholder()
        self._draw_overlay()

    def _on_motion(self, event) -> None:
        if not self._panning:
            self._set_hover(self._node_at(event.x, event.y))

    def _on_press(self, event) -> None:
        self.canvas.focus_set()
        self._press = (event.x, event.y, self._node_at(event.x, event.y))
        self._last_press_node = self._press[2]
        self._panning = False
        self.canvas.scan_mark(event.x, event.y)

    def _on_drag(self, event) -> None:
        if not self._press or not self.result:
            return
        if not self._panning and (abs(event.x - self._press[0]) + abs(event.y - self._press[1]) > PAN_THRESHOLD):
            self._panning = True
            self.canvas.configure(cursor="fleur")
        if self._panning:
            self.canvas.scan_dragto(event.x, event.y, gain=1)
            self._draw_overlay()

    def _on_release(self, event) -> None:
        press, panning = self._press, self._panning
        self._press, self._panning = None, False
        if panning:
            self.canvas.configure(cursor="")
        elif press and self.result:
            self.select(press[2])

    def _on_double(self, event) -> None:
        nid = self._last_press_node or self._node_at(event.x, event.y)
        if nid and self.on_activate:
            self.on_activate(nid)

    def _on_right_click(self, event) -> None:
        nid = self._node_at(event.x, event.y)
        if nid:
            self.select(nid)
            if self.on_menu:
                self.on_menu(nid, event.x_root, event.y_root)

    def _menu_for_selection(self) -> None:
        nid = self.selected
        if not nid or not self.on_menu:
            return
        b, s, c = self.boxes[nid], self.scale, self.canvas
        x = c.winfo_rootx() + int((b.x + b.w / 2) * s - c.canvasx(0))
        y = c.winfo_rooty() + int((b.y + b.h) * s - c.canvasy(0))
        self.on_menu(nid, x, y)

    def _move_selection(self, dx: int, dy: int) -> None:
        if not self.result:
            return
        if self.selected is None:
            self.select(self.result.root)
            return
        current = self.selected
        col = self._column_of[current]
        if dy:
            column = self._columns[col]
            k = column.index(current) + dy
            if 0 <= k < len(column):
                self.select(column[k])
            return
        cols = sorted(self._columns)
        k = cols.index(col) + dx
        if not 0 <= k < len(cols):
            return
        target_col = cols[k]
        candidates = [n for n in self._adjacent.get(current, ()) if self._column_of.get(n) == target_col]
        cy = self.boxes[current].cy
        self.select(min(candidates or self._columns[target_col], key=lambda n: abs(self.boxes[n].cy - cy)))

    def _on_wheel(self, event) -> None:
        self._zoom_at(1.15 if event.delta > 0 else 1 / 1.15, event.x, event.y)

    def _zoom_at(self, factor: float, x: float, y: float) -> None:
        if not self.boxes:
            return
        new_scale = max(MIN_SCALE, min(MAX_SCALE, self.scale * factor))
        if new_scale == self.scale:
            return
        wx, wy = self.canvas.canvasx(x) / self.scale, self.canvas.canvasy(y) / self.scale
        self.scale = new_scale
        self.redraw()
        self._scroll_to(wx * new_scale - x, wy * new_scale - y)
        self._draw_overlay()
