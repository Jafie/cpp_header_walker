"""Widget tests; skipped when no display is available (e.g. headless CI)."""
import tkinter as tk
import unittest
from tkinter import ttk

from cpp_header_walker.widgets import FlowFrame, ListEditor


class WidgetTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tk.Tk()
        except tk.TclError as exc:  # no display
            raise unittest.SkipTest(f"Tk not available: {exc}")
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()


class FlowFrameTest(WidgetTestCase):
    def make(self, width, padding):
        frame = FlowFrame(self.root, padx=4, pady=2, padding=padding, width=width)
        frame.place(x=0, y=0, width=width)
        for _ in range(4):
            frame.add(tk.Frame(frame, width=50, height=20))
        self.root.update_idletasks()
        frame.reflow()
        return frame

    def test_height_includes_padding(self):
        frame = self.make(1000, (8, 6, 8, 2))
        self.assertEqual(int(str(frame.cget("height"))), 6 + 20 + 2)

    def test_wraps_within_padding(self):
        # 4 x 50 px + gaps = 212 px; with 16 px of horizontal padding a 220 px frame must wrap
        frame = self.make(220, (8, 0, 8, 0))
        self.assertEqual(int(str(frame.cget("height"))), 20 + 2 + 20)


class ListEditorTest(WidgetTestCase):
    def test_buttons_follow_selection_and_content(self):
        changes = []
        editor = ListEditor(self.root, on_change=lambda: changes.append(1))
        editor.add_standard_buttons(lambda: None, lambda: None, noun="item")
        buttons = {str(b.cget("text")): b for b in editor.buttons.winfo_children() if isinstance(b, ttk.Button)}
        self.assertTrue(buttons["Clear"].instate(["disabled"]))
        editor.set_items(["a", "b", "c"])
        self.assertFalse(buttons["Clear"].instate(["disabled"]))
        self.assertTrue(buttons["Remove"].instate(["disabled"]))
        editor.listbox.selection_set(2)
        editor.move_selected(-1)
        self.assertEqual(editor.items(), ["a", "c", "b"])
        self.assertEqual(editor.selection(), [1])
        self.assertFalse(buttons["Remove"].instate(["disabled"]))
        editor.remove_selected()
        self.assertEqual(editor.items(), ["a", "b"])
        self.assertTrue(changes)

    def test_display_keeps_real_values(self):
        editor = ListEditor(self.root, display=lambda v: v.upper())
        editor.set_items(["abc"])
        self.assertEqual(editor.listbox.get(0), "ABC")
        self.assertEqual(editor.items(), ["abc"])


if __name__ == "__main__":
    unittest.main()
