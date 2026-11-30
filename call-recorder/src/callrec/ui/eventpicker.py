"""Event picker of the classic window: a scrollable two-line list instead of a combobox drop-down.

A ttk.Combobox drop-down is as wide as the field and shows one line per entry, so long German
meeting titles with time, organiser and markers were cut off. :class:`EventList` shows every event of
the day (no cap), line one = time and title (wrapped, never clipped), line two = details; with many
events a filter field on top (type to filter), arrows/PageUp/PageDown/Home/End, Enter picks, Esc
closes. :func:`open_popup` shows it under the combobox of the main window; the "Termin zuordnen"
dialog embeds it.
"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Sequence
from tkinter import ttk
from typing import Any

from callrec.ui.viewmodel import event_lines, filter_indices

__all__ = ["EventList", "event_lines", "filter_indices", "open_popup"]

FILTER_MIN = 8


class EventList(ttk.Frame):
    """Scrollable two-line list with optional filter; ``on_pick(index)`` on click/Enter."""

    def __init__(self, parent: tk.Misc, items: Sequence[tuple[str, str]], current: int = -1,
                 on_pick: Callable[[int], None] = lambda i: None, width: int = 560, height: int = 360,
                 on_cancel: Callable[[], None] | None = None) -> None:
        super().__init__(parent)
        self.items = list(items)
        self.on_pick = on_pick
        self.on_cancel = on_cancel
        self.width = width
        self.active = current if 0 <= current < len(self.items) else 0
        self.selected = current
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        self.query = tk.StringVar(value="")
        self.entry: ttk.Entry | None = None
        if len(self.items) >= FILTER_MIN:
            self.entry = ttk.Entry(self, textvariable=self.query)
            self.entry.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 4))
            self.query.trace_add("write", lambda *_: self._render())
        self.canvas = tk.Canvas(self, width=width, height=height, highlightthickness=0, borderwidth=0,
                                background="white")
        self.canvas.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        sb.grid(row=1, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=sb.set)
        self.inner = tk.Frame(self.canvas, background="white")
        self._win = self.canvas.create_window(0, 0, anchor="nw", window=self.inner)
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._resize)
        self.rows: dict[int, tuple[tk.Frame, tk.Label, tk.Label]] = {}
        self.visible: list[int] = []
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.inner.bind("<MouseWheel>", self._wheel)
        self.focus_target: tk.Widget = self.entry if self.entry is not None else self.canvas
        targets: list[tk.Widget] = [self.focus_target, self.canvas]
        for tw in targets:
            for key, fn in (("<Down>", lambda e: self.move(1)), ("<Up>", lambda e: self.move(-1)),
                            ("<Next>", lambda e: self.move(6)), ("<Prior>", lambda e: self.move(-6)),
                            ("<Return>", lambda e: self.pick()), ("<Escape>", lambda e: self.cancel())):
                tw.bind(key, fn)
        self.canvas.bind("<Home>", lambda e: self.move(-len(self.items)))
        self.canvas.bind("<End>", lambda e: self.move(len(self.items)))
        self.canvas.configure(takefocus=1)
        self._render()

    # -- drawing ---------------------------------------------------------------
    def _resize(self, e: Any) -> None:
        self.canvas.itemconfigure(self._win, width=e.width)
        for _frame, l1, l2 in self.rows.values():
            l1.configure(wraplength=max(200, e.width - 24))
            l2.configure(wraplength=max(200, e.width - 24))

    def _row(self, i: int) -> tuple[tk.Frame, tk.Label, tk.Label]:
        if i not in self.rows:
            a, b = self.items[i]
            f = tk.Frame(self.inner, background="white", padx=8, pady=4, cursor="hand2")
            l1 = tk.Label(f, text=a, anchor="w", justify="left", background="white", font=("Segoe UI", 10, "bold"),
                          wraplength=self.width - 24)
            l1.pack(fill="x")
            l2 = tk.Label(f, text=b, anchor="w", justify="left", background="white", foreground="#555",
                          font=("Segoe UI", 9), wraplength=self.width - 24)
            if b:
                l2.pack(fill="x")
            def click(_e: Any, i: int = i) -> str:
                return self.pick(i)

            parts: list[tk.Widget] = [f, l1, l2]
            for w in parts:
                w.bind("<Button-1>", click)
                w.bind("<MouseWheel>", self._wheel)
            self.rows[i] = (f, l1, l2)
        return self.rows[i]

    def _render(self) -> None:
        self.visible = filter_indices(self.items, self.query.get())
        for f, _a, _b in self.rows.values():
            f.pack_forget()
        for i in self.visible:
            self._row(i)[0].pack(fill="x")
        if self.visible and self.active not in self.visible:
            self.active = self.visible[0]
        self._highlight()

    def _highlight(self) -> None:
        for i, (f, l1, l2) in self.rows.items():
            bg = "#cfe3fb" if i == self.active else ("#eef4fd" if i == self.selected else "white")
            for w in (f, l1, l2):
                w.configure(background=bg)

    def _wheel(self, e: Any) -> str:
        self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
        return "break"

    # -- keyboard / mouse ------------------------------------------------------
    def move(self, step: int) -> str:
        if not self.visible:
            return "break"
        pos = self.visible.index(self.active) if self.active in self.visible else 0
        self.active = self.visible[max(0, min(len(self.visible) - 1, pos + step))]
        self._highlight()
        self.see(self.active)
        return "break"

    def see(self, i: int) -> None:
        f = self.rows.get(i)
        if f is None:
            return
        self.update_idletasks()
        total = max(1, self.inner.winfo_height())
        top, bottom = f[0].winfo_y(), f[0].winfo_y() + f[0].winfo_height()
        view_top = self.canvas.canvasy(0)
        view_bottom = view_top + self.canvas.winfo_height()
        if top < view_top:
            self.canvas.yview_moveto(top / total)
        elif bottom > view_bottom:
            self.canvas.yview_moveto((bottom - self.canvas.winfo_height()) / total)

    def pick(self, i: int | None = None) -> str:
        i = self.active if i is None else i
        if 0 <= i < len(self.items) and (i in self.visible or not self.query.get()):
            self.selected = self.active = i
            self._highlight()
            self.on_pick(i)
        return "break"

    def cancel(self) -> str | None:
        if self.on_cancel is None:
            return None  # Esc reaches the dialog (closes it)
        self.on_cancel()
        return "break"


def open_popup(anchor: tk.Widget, items: Sequence[tuple[str, str]], current: int,
               on_pick: Callable[[int], None]) -> tk.Toplevel:
    """Show :class:`EventList` under ``anchor`` (at least 560 px wide, inside the screen)."""
    top = tk.Toplevel(anchor)
    top.overrideredirect(True)
    try:
        top.attributes("-topmost", True)
    except tk.TclError:
        pass
    anchor.update_idletasks()
    sw, sh = anchor.winfo_screenwidth(), anchor.winfo_screenheight()
    width = min(max(anchor.winfo_width(), 560), sw - 32)
    x = max(16, min(anchor.winfo_rootx() + anchor.winfo_width() - width, sw - width - 16))
    below = sh - (anchor.winfo_rooty() + anchor.winfo_height()) - 64
    above = anchor.winfo_rooty() - 32
    height = max(160, min(420, max(below, above) - 40))
    y = anchor.winfo_rooty() + anchor.winfo_height() + 2 if below >= min(420, height) or below >= above \
        else anchor.winfo_rooty() - height - 48

    def close() -> None:
        try:
            top.grab_release()
        except tk.TclError:
            pass
        top.destroy()
        try:
            anchor.focus_set()
        except tk.TclError:
            pass

    def picked(i: int) -> None:
        close()
        on_pick(i)

    border = tk.Frame(top, background="#888", padx=1, pady=1)
    border.pack(fill="both", expand=True)
    lst = EventList(border, items, current, picked, width=width - 24, height=height, on_cancel=close)
    lst.pack(fill="both", expand=True, padx=4, pady=4)
    top.geometry(f"+{x}+{max(0, y)}")
    top.bind("<FocusOut>", lambda e: top.after(50, lambda: _close_if_unfocused(top, close)))
    top.after(10, lst.focus_target.focus_set)
    if current >= 0:
        top.after(30, lambda: lst.see(current))
    return top


def _close_if_unfocused(top: tk.Toplevel, close: Callable[[], None]) -> None:
    try:
        f = top.focus_get()
    except (KeyError, tk.TclError):
        f = None
    if f is None or not str(f).startswith(str(top)):
        try:
            close()
        except tk.TclError:
            pass
