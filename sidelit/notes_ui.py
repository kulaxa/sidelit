"""The notes window: a workspace's notes as Markdown text, styled as you type, a to-do's box
ticked by clicking it, saved as you go. For either sidebar: it uses whichever GTK the sidebar
loaded (sidebar4_ui.py GTK 4, sidebar.py GTK 3), and what it styles comes from notes.py.
"""
from __future__ import annotations

from gi.repository import GLib, Gtk, Pango

from sidelit import notes

GTK4 = Gtk.get_major_version() >= 4
SAVE_AFTER_MS = 600
HINT = "Markdown. Start a line with “- [ ] ” for a to-do and click its box to tick it. Saved as you type."
TAGS = {"h1": {"weight": Pango.Weight.BOLD, "scale": 1.45},
        "h2": {"weight": Pango.Weight.BOLD, "scale": 1.25},
        "h3": {"weight": Pango.Weight.BOLD, "scale": 1.1},
        "bullet": {"foreground": "#ff9f0a", "weight": Pango.Weight.BOLD},
        "box": {"family": "monospace", "foreground": "#ff9f0a", "weight": Pango.Weight.BOLD},
        "done": {"strikethrough": True, "foreground": "#8e8e93"},
        "bold": {"weight": Pango.Weight.BOLD},
        "italic": {"style": Pango.Style.ITALIC},
        "code": {"family": "monospace"},
        "link": {"underline": Pango.Underline.SINGLE, "foreground": "#0a84ff"}}


def _put(parent, child):
    if GTK4:
        parent.set_child(child)
    else:
        parent.add(child)


def _append(box, child, expand: bool = False):
    if GTK4:
        child.set_vexpand(expand)
        box.append(child)
    else:
        box.pack_start(child, expand, True, 0)


class NotesWindow:
    """Notes on one workspace. `save(text)` after each pause in typing and on closing;
    `closed()` once the window is gone."""

    def __init__(self, title: str, text: str, save, closed):
        self.save, self.closed = save, closed
        self._saved, self._timer, self._busy = text, 0, False
        self.win = Gtk.Window(title=f"Notes · {title}" if title else "Notes")
        self.win.set_default_size(480, 540)
        self.buf = Gtk.TextBuffer()
        for name, props in TAGS.items():
            self.buf.create_tag(name, **props)
        self.buf.set_text(text)
        self.buf.place_cursor(self.buf.get_end_iter())
        self.view = Gtk.TextView(buffer=self.buf, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        for side in ("left", "right", "top", "bottom"):
            getattr(self.view, f"set_{side}_margin")(14)
        self.view.set_pixels_below_lines(3)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        _put(scroller, self.view)
        hint = Gtk.Label(label=HINT, xalign=0)
        if GTK4:
            hint.set_wrap(True)
        else:
            hint.set_line_wrap(True)
        for side in ("start", "end", "top", "bottom"):
            getattr(hint, f"set_margin_{side}")(8 if side in ("top", "bottom") else 14)
        (hint.add_css_class if GTK4 else hint.get_style_context().add_class)("dim-label")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        _append(box, scroller, expand=True)
        _append(box, hint)
        _put(self.win, box)

        self._style()
        self.buf.connect("changed", self._changed)
        self.buf.connect_after("insert-text", self._inserted)
        if GTK4:
            self._click = Gtk.GestureClick()
            self.view.add_controller(self._click)
            self.win.connect("close-request", self._close)
        else:
            self._click = Gtk.GestureMultiPress.new(self.view)
            self.win.connect("delete-event", self._close)
        self._click.connect("released", self._clicked)

    def present(self):
        if not GTK4:
            self.win.show_all()
        self.win.present()
        self.view.grab_focus()

    def text(self) -> str:
        return self.buf.get_text(self.buf.get_start_iter(), self.buf.get_end_iter(), False)

    # ---- styling ---------------------------------------------------------------------------
    def _style(self):
        start, end = self.buf.get_bounds()
        self.buf.remove_all_tags(start, end)
        text = self.text()
        lines = text.split("\n")
        if notes.title(text):  # (a plain first line is the title the card shows: it looks like one)
            n = next(i for i, x in enumerate(lines) if x.strip())
            if not notes.HEADING.match(lines[n]):
                self.buf.apply_tag_by_name("h2", self._at(n, 0), self._at(n, len(lines[n])))
        for n, line in enumerate(lines):
            for a, b, tag in notes.spans(line):
                self.buf.apply_tag_by_name(tag, self._at(n, a), self._at(n, b))

    def _at(self, line: int, offset: int):
        it = self.buf.get_iter_at_line(line)
        it = it[1] if isinstance(it, tuple) else it  # (GTK 4 answers (found, iter))
        it.set_line_offset(min(offset, it.get_chars_in_line()))
        return it

    def _line(self, n: int) -> str:
        start = self._at(n, 0)
        end = start.copy()
        if not end.ends_line():
            end.forward_to_line_end()
        return self.buf.get_text(start, end, False)

    def _replace_line(self, n: int, text: str):
        start, end = self._at(n, 0), self._at(n, 0)
        if not end.ends_line():
            end.forward_to_line_end()
        self.buf.begin_user_action()
        self.buf.delete(start, end)
        self.buf.insert(self._at(n, 0), text)
        self.buf.end_user_action()

    # ---- editing ---------------------------------------------------------------------------
    def _changed(self, *_):
        self._style()
        if self._timer:
            GLib.source_remove(self._timer)
        self._timer = GLib.timeout_add(SAVE_AFTER_MS, self._flush)

    def _flush(self):
        self._timer = 0
        text = self.text()
        if text != self._saved:
            self._saved = text
            self.save(text)
        return False

    def _inserted(self, buf, it, text, length):
        """Enter in a list carries it on: "- [ ] " on the next line (an empty item ends it)."""
        if text == "\n" and not self._busy:
            line = it.get_line()
            GLib.idle_add(self._continue, line)

    def _continue(self, line: int):
        prev = self._line(line - 1) if line > 0 else ""
        how = notes.continuation(prev)
        if how is None:
            return False
        prefix, ends = how
        self._busy = True
        self.buf.begin_user_action()
        if ends:  # Enter on an empty item: the item goes, the cursor stays on that line
            self.buf.delete(self._at(line - 1, 0), self._at(line, 0))
            self.buf.place_cursor(self._at(line - 1, 0))
        else:
            self.buf.insert(self._at(line, 0), prefix)
            self.buf.place_cursor(self._at(line, len(prefix)))
        self.buf.end_user_action()
        self._busy = False
        return False

    def _clicked(self, gesture, n_press, x, y):
        """A click on a to-do's "[ ]" ticks it (or unticks it)."""
        if n_press != 1:
            return
        bx, by = self.view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        found = self.view.get_iter_at_location(bx, by)
        ok, it = found if isinstance(found, tuple) else (True, found)
        if not ok:
            return
        n, offset = it.get_line(), it.get_line_offset()
        line = self._line(n)
        span = notes.box_span(line)
        if span and span[0] <= offset < span[1]:
            self._replace_line(n, notes.toggle(line))
            self.buf.place_cursor(self._at(n, len(self._line(n))))

    def _close(self, *_):
        if self._timer:
            GLib.source_remove(self._timer)
        self._flush()
        self.closed()
        return False
