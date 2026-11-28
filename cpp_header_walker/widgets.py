"""Reusable Tkinter widgets: tooltips, editable lists and a validated entry dialog."""
from __future__ import annotations

import os
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Iterable, Optional

ERROR_COLOR = "#b00020"
OK_COLOR = "#2b8a3e"
WARNING_COLOR = "#b35c00"
MUTED_COLOR = "#6b7280"

# Fonts are kept alive here: Tk deletes a named font when its Python object is
# garbage collected, which would silently reset the widgets using it.
_FONTS: dict[tuple, tkfont.Font] = {}


def ui_font(*, size_delta: int = 0, bold: bool = False, italic: bool = False, fixed: bool = False) -> tkfont.Font:
    """A font derived from the platform's named fonts (no hard-coded family)."""
    key = (size_delta, bold, italic, fixed)
    if key not in _FONTS:
        base = tkfont.nametofont("TkFixedFont" if fixed else "TkDefaultFont")
        font = base.copy()
        size = base.actual("size")
        if size_delta:
            font.configure(size=size + size_delta if size > 0 else size - size_delta)
        font.configure(weight="bold" if bold else "normal", slant="italic" if italic else "roman")
        _FONTS[key] = font
    return _FONTS[key]


def shorten_path(path: str, max_len: int = 46) -> str:
    """``C:\\a\\b\\c\\d\\file`` -> ``C:\\…\\c\\d\\file`` so the meaningful end stays visible."""
    if len(path) <= max_len:
        return path
    drive, rest = os.path.splitdrive(path)
    parts = rest.replace("\\", "/").split("/")
    sep = "\\" if "\\" in path else "/"
    tail: list[str] = []
    for part in reversed(parts):
        if tail and len(drive) + 2 + len(sep.join([part] + tail)) > max_len:
            break
        tail.insert(0, part)
    return f"{drive}{sep}…{sep}{sep.join(tail)}"


def center_on(window: tk.Toplevel, parent: tk.Misc) -> None:
    """Place ``window`` centred over ``parent``."""
    window.update_idletasks()
    w, h = window.winfo_width(), window.winfo_height()
    if w <= 1:
        w, h = window.winfo_reqwidth(), window.winfo_reqheight()
    px, py = parent.winfo_rootx(), parent.winfo_rooty()
    pw, ph = parent.winfo_width(), parent.winfo_height()
    window.geometry(f"+{max(0, px + (pw - w) // 2)}+{max(0, py + (ph - h) // 3)}")


class Tooltip:
    """Delayed tooltip for any widget.

    ``text`` is a string or a callable evaluated when the tooltip appears (it
    receives the triggering event and may return ``None`` for no tooltip).
    """

    DELAY_MS = 500

    def __init__(self, widget: tk.Misc, text: str | Callable[[tk.Event], Optional[str]]) -> None:
        self.widget, self.text = widget, text
        self._after: Optional[str] = None
        self._tip: Optional[tk.Toplevel] = None
        self._event: Optional[tk.Event] = None
        self._shown_text: Optional[str] = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Motion>", self._motion, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _resolve(self) -> Optional[str]:
        return self.text(self._event) if callable(self.text) else self.text

    def _motion(self, event: tk.Event) -> None:
        self._event = event
        if self._tip and callable(self.text) and self._resolve() != self._shown_text:
            self._hide()
            self._schedule(event)

    def _schedule(self, event: tk.Event) -> None:
        self._event = event
        self._cancel()
        self._after = self.widget.after(self.DELAY_MS, self._show)

    def _cancel(self) -> None:
        if self._after:
            self.widget.after_cancel(self._after)
            self._after = None

    def _show(self) -> None:
        self._after = None
        text = self._resolve()
        if not text:
            return
        x = self.widget.winfo_pointerx() + 14
        y = self.widget.winfo_pointery() + 18
        tip = self._tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.attributes("-topmost", True)
        tk.Label(tip, text=text, justify=tk.LEFT, background="#ffffe8", foreground="#1f2328",
                 relief=tk.SOLID, borderwidth=1, padx=6, pady=3, wraplength=520).pack()
        tip.wm_geometry(f"+{x}+{y}")
        self._shown_text = text

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._tip:
            self._tip.destroy()
            self._tip = None
            self._shown_text = None


class ListEditor(ttk.Frame):
    """An ordered, editable list of strings with a button bar.

    Used for both the include paths and the defines. The real values are kept
    separately from what is displayed (``display`` may shorten them); each
    item shows its full value in a tooltip.

    :param on_change: called after any modification of the items.
    :param on_activate: called with the index of a double-clicked item (F2).
    :param on_add: called by the Insert key.
    :param display: formats a value for display.
    :param item_color: optional foreground colour for a value (e.g. red if missing).
    :param placeholder: text shown when the list is empty.
    """

    def __init__(self, master, height: int = 8, on_change: Callable[[], None] | None = None,
                 on_activate: Callable[[int], None] | None = None, on_add: Callable[[], None] | None = None,
                 display: Callable[[str], str] = str, item_color: Callable[[str], Optional[str]] | None = None,
                 placeholder: str = "") -> None:
        super().__init__(master)
        self.on_change, self.on_activate, self.on_add = on_change, on_activate, on_add
        self.display, self.item_color = display, item_color
        self._values: list[str] = []
        box = ttk.Frame(self)
        box.pack(fill=tk.BOTH, expand=True)
        self.listbox = tk.Listbox(box, height=height, selectmode=tk.EXTENDED, activestyle="none",
                                  exportselection=False, borderwidth=1, relief=tk.SOLID,
                                  highlightthickness=1, highlightcolor="#3f74c4")
        ys = ttk.Scrollbar(box, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=ys.set)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self._placeholder = ttk.Label(box, text=placeholder, foreground=MUTED_COLOR, background="white",
                                      justify=tk.CENTER, wraplength=260)
        lb = self.listbox
        lb.bind("<<ListboxSelect>>", lambda e: self._update_buttons())
        lb.bind("<Delete>", lambda e: self.remove_selected())
        lb.bind("<Insert>", lambda e: self.on_add and self.on_add())
        lb.bind("<F2>", lambda e: self._activate())
        lb.bind("<Double-Button-1>", lambda e: self._activate())
        lb.bind("<Control-Up>", lambda e: (self.move_selected(-1), "break")[1])
        lb.bind("<Control-Down>", lambda e: (self.move_selected(1), "break")[1])
        Tooltip(lb, self._tooltip_text)
        self.buttons = ttk.Frame(self)
        self.buttons.pack(fill=tk.X, pady=(4, 0))
        self._selection_buttons: list[ttk.Button] = []
        self._clear_button: Optional[ttk.Button] = None
        self._refresh()

    # -- buttons -------------------------------------------------------------
    def add_button(self, text: str, command: Callable[[], None], tooltip: str = "",
                   needs_selection: bool = False, side: str = tk.LEFT) -> ttk.Button:
        button = ttk.Button(self.buttons, text=text, command=command,
                            width=3 if len(text) == 1 else len(text) + 1)
        button.pack(side=side, padx=(0, 3) if side == tk.LEFT else (3, 0))
        if tooltip:
            Tooltip(button, tooltip)
        if needs_selection:
            self._selection_buttons.append(button)
        self._update_buttons()
        return button

    def add_standard_buttons(self, add: Callable[[], None], edit: Callable[[], None], noun: str) -> None:
        """Add…, Edit…, Remove, ▲, ▼ on the left and Clear on the right."""
        self.on_add = add
        self.add_button("Add…", add, f"Add {noun} (Insert)")
        self.add_button("Edit…", edit, f"Edit the selected {noun} (F2 or double-click)", needs_selection=True)
        self.add_button("Remove", self.remove_selected, f"Remove the selected {noun}s (Delete)",
                        needs_selection=True)
        self.add_button("▲", lambda: self.move_selected(-1), "Move up (Ctrl+↑)", needs_selection=True)
        self.add_button("▼", lambda: self.move_selected(1), "Move down (Ctrl+↓)", needs_selection=True)
        self._clear_button = self.add_button("Clear", self.clear, f"Remove all {noun}s", side=tk.RIGHT)
        self._update_buttons()

    # -- content -------------------------------------------------------------
    def items(self) -> list[str]:
        return list(self._values)

    def set_items(self, items: Iterable[str], select: Iterable[int] = ()) -> None:
        self._values = list(items)
        self._refresh(select)
        self._changed()

    def append(self, item: str) -> None:
        self.set_items(self._values + [item], select=[len(self._values)])
        self.listbox.see(tk.END)

    def replace(self, index: int, item: str) -> None:
        values = self.items()
        values[index] = item
        self.set_items(values, select=[index])

    def selection(self) -> list[int]:
        return list(self.listbox.curselection())

    def remove_selected(self) -> None:
        sel = set(self.selection())
        if sel:
            self.set_items([v for i, v in enumerate(self._values) if i not in sel])

    def move_selected(self, delta: int) -> None:
        sel, items = self.selection(), self.items()
        if not sel or (delta < 0 and sel[0] == 0) or (delta > 0 and sel[-1] == len(items) - 1):
            return
        for i in (sel if delta < 0 else reversed(sel)):
            items[i], items[i + delta] = items[i + delta], items[i]
        self.set_items(items, select=[i + delta for i in sel])

    def clear(self) -> None:
        if self._values and messagebox.askyesno("Clear", f"Remove all {len(self._values)} entries?", parent=self):
            self.set_items([])

    def refresh(self) -> None:
        """Redraw the items (e.g. after something affecting ``display``/``item_color`` changed)."""
        self._refresh(self.selection())

    # -- internals -----------------------------------------------------------
    def _refresh(self, select: Iterable[int] = ()) -> None:
        lb = self.listbox
        lb.delete(0, tk.END)
        for value in self._values:
            lb.insert(tk.END, self.display(value))
            color = self.item_color(value) if self.item_color else None
            if color:
                lb.itemconfigure(tk.END, foreground=color)
        for i in select:
            if 0 <= i < len(self._values):
                lb.selection_set(i)
        if self._values:
            self._placeholder.place_forget()
        else:
            self._placeholder.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        self._update_buttons()

    def _update_buttons(self) -> None:
        state = ["!disabled"] if self.selection() else ["disabled"]
        for button in self._selection_buttons:
            button.state(state)
        if self._clear_button:
            self._clear_button.state(["!disabled"] if self._values else ["disabled"])

    def _tooltip_text(self, event: Optional[tk.Event]) -> Optional[str]:
        if not event or not self._values:
            return None
        index = self.listbox.nearest(event.y)
        bbox = self.listbox.bbox(index)
        if index < 0 or not bbox or not bbox[1] <= event.y <= bbox[1] + bbox[3]:
            return None
        value = self._values[index]
        return value if self.display(value) != value or len(value) > 40 else None

    def _activate(self) -> None:
        sel = self.selection()
        if sel and self.on_activate:
            self.on_activate(sel[0])

    def _changed(self) -> None:
        if self.on_change:
            self.on_change()


class EntryDialog(tk.Toplevel):
    """Modal single-line input with live validation and an optional folder browser.

    :param validate: returns an error message (OK disabled), ``"ok:<message>"``
        (shown in green), ``"warn:<message>"`` (shown in orange, OK allowed) or
        ``None``.
    :param browse: adds a "Browse…" button opening a folder picker.
    """

    def __init__(self, master, title: str, prompt: str, initial: str = "", *,
                 validate: Callable[[str], Optional[str]] | None = None, browse: bool = False,
                 width: int = 80) -> None:
        super().__init__(master)
        self.title(title)
        self.transient(master)
        self.resizable(True, False)
        self.result: Optional[str] = None
        self.validate = validate
        body = ttk.Frame(self, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text=prompt, justify=tk.LEFT).pack(anchor=tk.W)
        row = ttk.Frame(body)
        row.pack(fill=tk.X, pady=(6, 2))
        self.var = tk.StringVar(value=initial)
        self.entry = ttk.Entry(row, textvariable=self.var, width=width)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        if browse:
            ttk.Button(row, text="Browse…", command=self._browse).pack(side=tk.LEFT, padx=(6, 0))
        self.message = ttk.Label(body, text="", foreground=MUTED_COLOR)
        self.message.pack(anchor=tk.W)
        buttons = ttk.Frame(body)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        self.ok = ttk.Button(buttons, text="OK", command=self._ok, default="active")
        self.ok.pack(side=tk.RIGHT, padx=(0, 6))
        self.var.trace_add("write", lambda *_: self._check())
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self._check()
        center_on(self, master)
        self.entry.focus_set()
        self.entry.icursor(tk.END)
        self.entry.select_range(0, tk.END)
        self.grab_set()

    def _check(self) -> bool:
        error = self.validate(self.var.get()) if self.validate else None
        if error and error.startswith("ok:"):
            self.message.configure(text="✓ " + error[3:], foreground=OK_COLOR)
            error = None
        elif error and error.startswith("warn:"):
            self.message.configure(text="⚠ " + error[5:], foreground=WARNING_COLOR)
            error = None
        elif error:
            self.message.configure(text="✗ " + error, foreground=ERROR_COLOR)
        else:
            self.message.configure(text="")
        self.ok.state(["disabled"] if error or not self.var.get().strip() else ["!disabled"])
        return not error

    def _browse(self) -> None:
        current = self.var.get().split(";")[-1].strip()
        d = filedialog.askdirectory(parent=self, initialdir=current if os.path.isdir(current) else None)
        if d:
            self.var.set(os.path.normpath(d))

    def _ok(self) -> None:
        if self._check() and self.var.get().strip():
            self.result = self.var.get()
            self.destroy()


def ask_string(master, title: str, prompt: str, initial: str = "", **kwargs) -> Optional[str]:
    """Show an :class:`EntryDialog` and return the entered text (``None`` if cancelled)."""
    dialog = EntryDialog(master, title, prompt, initial, **kwargs)
    master.wait_window(dialog)
    return dialog.result


class FlowFrame(ttk.Frame):
    """Lays out its children left to right and wraps them onto new rows when out of width.

    Used for the toolbar and the legend so nothing is clipped in a narrow
    window. Add children (created with this frame as parent) with :meth:`add`.
    """

    def __init__(self, master, padx: int = 6, pady: int = 3, **kwargs) -> None:
        super().__init__(master, **kwargs)
        self._padx, self._pady = padx, pady
        self._items: list[tk.Widget] = []
        self.bind("<Configure>", lambda e: self.reflow())

    def add(self, widget: tk.Widget) -> tk.Widget:
        self._items.append(widget)
        self.reflow()
        return widget

    def clear(self) -> None:
        for widget in self._items:
            widget.destroy()
        self._items = []
        self.reflow()

    def _padding(self) -> tuple[int, int, int, int]:
        """The frame's ttk padding as (left, top, right, bottom)."""
        raw = self.cget("padding")
        parts = raw if isinstance(raw, (tuple, list)) else str(raw).split()
        values = [int(float(str(v))) for v in parts if str(v)]
        if not values:
            return 0, 0, 0, 0
        if len(values) == 1:
            return values[0], values[0], values[0], values[0]
        if len(values) == 2:
            return values[0], values[1], values[0], values[1]
        if len(values) == 3:
            return values[0], values[1], values[2], values[1]
        return values[0], values[1], values[2], values[3]

    def reflow(self) -> None:
        # place() coordinates start inside the padding; the height must include it.
        left, top, right, bottom = self._padding()
        width = self.winfo_width() - left - right
        if self.winfo_width() <= 1:
            width = 10 ** 6
        x = y = row_height = 0
        for widget in self._items:
            w, h = widget.winfo_reqwidth(), widget.winfo_reqheight()
            if x and x + w > width:
                x, y, row_height = 0, y + row_height + self._pady, 0
            widget.place(x=x, y=y)
            x += w + self._padx
            row_height = max(row_height, h)
        height = top + y + row_height + bottom if self._items else 1
        if int(str(self.cget("height") or 0)) != height:
            self.configure(height=height)
