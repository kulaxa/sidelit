"""A workspace's notes: what a card says of them, ticking a to-do, carrying a list on, what the
window styles (notes.py), and the daemon keeping them with the workspace."""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sidelit import notes  # noqa: E402
from sidelit.core.engine import Engine  # noqa: E402
from sidelit.core.model import Layout, Workspace  # noqa: E402

try:
    from sidelit import daemon, sidebar_common
except (ImportError, ValueError):  # no GLib bindings
    daemon = sidebar_common = None

TEXT = """# Release

- [x] bump VERSION
- [ ] **write** the changelog
  - [ ] ask Ana
- plain item
"""


class NotesText(unittest.TestCase):
    def test_todos_are_counted_indented_or_not(self):
        self.assertEqual(notes.todos(TEXT), (2, 1))
        self.assertEqual(notes.todos(""), (0, 0))

    def test_a_card_shows_the_title_and_the_next_todo_and_how_many_more(self):
        head, line, tip = notes.summary(TEXT)
        self.assertEqual((head, line), ("Release", "1 / 3 done"))
        self.assertEqual(notes.summary("TODO 30.11\n\n- [ ] a")[:2], ("TODO 30.11", "0 / 1 done"))  # (a plain first line too)
        self.assertEqual(notes.summary("- [ ] a\n- [ ] b")[:2], ("", "0 / 2 done"))  # (a list has no title)
        self.assertEqual(tip, "Notes: 2 to do, 1 done · click to open")

    def test_with_nothing_open_the_first_line(self):
        self.assertEqual(notes.summary("\n## Ideas\n- [x] one\nmore"), ("Ideas", "1 / 1 done", "Notes: all done · click to open"))
        self.assertEqual(notes.summary("just a title")[:2], ("just a title", ""))
        self.assertEqual(notes.summary("# Ideas\n- one\n- two")[:2], ("Ideas", "one"))  # (no to-dos: the next line)
        self.assertEqual(notes.summary("  \n\n"), ("", "", ""))

    def test_ticking_and_unticking(self):
        self.assertEqual(notes.toggle("- [ ] a"), "- [x] a")
        self.assertEqual(notes.toggle("  * [X] a"), "  * [ ] a")
        self.assertEqual(notes.toggle("- [ ]"), "- [x] ")
        self.assertIsNone(notes.toggle("- a"))
        self.assertEqual(notes.box_span("  - [ ] a"), (4, 7))
        self.assertIsNone(notes.box_span("# [ ]"))

    def test_enter_carries_a_list_on_and_an_empty_item_ends_it(self):
        self.assertEqual(notes.continuation("- [x] done"), ("- [ ] ", False))
        self.assertEqual(notes.continuation("  - [ ] "), ("  - [ ] ", True))
        self.assertEqual(notes.continuation("* item"), ("* ", False))
        self.assertEqual(notes.continuation("9. nine"), ("10. ", False))
        self.assertEqual(notes.continuation("- "), ("- ", True))
        self.assertEqual(notes.continuation("-"), ("", True))
        self.assertIsNone(notes.continuation("text"))

    def test_what_the_window_styles(self):
        self.assertEqual(notes.spans("## Plan"), [(0, 7, "h2")])
        self.assertEqual(notes.spans("- [x] shipped"), [(2, 5, "box"), (5, 13, "done")])
        self.assertIn((2, 10, "bold"), notes.spans("- **bold** and `code`"))
        self.assertIn((15, 21, "code"), notes.spans("- **bold** and `code`"))
        self.assertEqual(notes.spans("- item"), [(0, 1, "bullet")])
        self.assertEqual(notes.spans("snake_case_name"), [])  # (no italics inside a word)


class NotesKept(unittest.TestCase):
    def test_notes_go_to_layout_json_and_back(self):
        ws = Workspace(id="w1", notes="- [ ] a")
        self.assertEqual(Workspace.from_json(ws.to_json()).notes, "- [ ] a")
        self.assertNotIn("notes", Workspace(id="w2").to_json())

    def test_the_engine_marks_a_change(self):
        eng = SimpleNamespace(layout=Layout(workspaces=[Workspace(id="w1")]), dirty=False, changed=False)
        eng._mark = lambda: setattr(eng, "dirty", True)
        Engine.set_notes(eng, "w1", "hi")
        self.assertEqual((eng.layout.ws("w1").notes, eng.dirty), ("hi", True))
        eng.dirty = False
        Engine.set_notes(eng, "w1", "hi")
        self.assertFalse(eng.dirty)


@unittest.skipIf(daemon is None, "needs GLib")
class NotesCommand(unittest.TestCase):
    def daemon(self, kept: Workspace | None):
        d = object.__new__(daemon.Daemon)
        lay = Layout(workspaces=[kept] if kept else [])
        registered = []

        def register_space(index, now, why):
            lw = Workspace(id="new")
            lay.workspaces.append(lw)
            registered.append(index)
            return lw
        d.engine = SimpleNamespace(layout=lay, primary={}, owner={}, register_space=register_space,
                                   set_notes=lambda ws_id, text: setattr(lay.ws(ws_id), "notes", text))
        return d, lay, registered

    def test_a_kept_workspace_takes_its_notes(self):
        d, lay, _ = self.daemon(Workspace(id="w1"))
        self.assertEqual(d.cmd_notes({"ws": "w1", "text": "- [ ] a"}), "w1")
        self.assertEqual(lay.ws("w1").notes, "- [ ] a")
        self.assertEqual(d.cmd_notes({"ws": "w1", "text": " \n"}), "w1")  # (blank: none)
        self.assertEqual(lay.ws("w1").notes, "")

    def test_the_first_note_keeps_a_workspace_and_answers_its_id(self):
        d, lay, registered = self.daemon(None)
        self.assertIsNone(d.cmd_notes({"space": 2, "text": ""}))  # (nothing written: not kept for that)
        self.assertEqual(registered, [])
        self.assertEqual(d.cmd_notes({"space": 2, "text": "x"}), "new")
        self.assertEqual((registered, lay.ws("new").notes), ([2], "x"))


@unittest.skipIf(sidebar_common is None, "needs PyGObject")
class NotesOnTheCard(unittest.TestCase):
    def test_a_card_with_notes_has_a_line_for_them(self):
        info = sidebar_common.tab_info({"space": 1, "ws": "w1", "notes": TEXT})
        self.assertEqual((info["notes_title"], info["notes"], info["notes_mark"]), ("Release", "1 / 3 done", "☐"))
        self.assertEqual(sidebar_common.notes_mark("- [x] a"), "☑")
        self.assertEqual(sidebar_common.notes_mark("text"), "✎")
        self.assertEqual(sidebar_common.tab_info({"space": 1})["notes"], "")

    def test_a_change_in_the_notes_alone_redraws_the_card(self):
        tab = {"key": "w:w1", "space": 1, "ws": "w1", "notes": "- [ ] a"}
        rows = lambda t: [(t, sidebar_common.tab_info(t), False)]  # noqa: E731
        self.assertNotEqual(sidebar_common.tab_snapshot(rows(tab)),
                            sidebar_common.tab_snapshot(rows({**tab, "notes": "- [x] a"})))

    def test_the_menu_opens_them(self):
        class Fake(sidebar_common.SidebarLogic):
            def __init__(self):
                self.cfg, self.state, self.opened = {"web_apps": []}, {}, []

            def open_notes(self, tab):
                self.opened.append(tab)

        ui, tab = Fake(), {"space": 1, "ws": "w1"}
        dict(e for e in ui.tab_menu(tab) if e is not sidebar_common.SEPARATOR)["Notes…"]()
        self.assertEqual(ui.opened, [tab])


if __name__ == "__main__":
    unittest.main()
