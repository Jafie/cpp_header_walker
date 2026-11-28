import os
import tempfile
import unittest

from cpp_header_walker.layout import COLUMN_GAP, NODE_HEIGHT, compute_columns, layout
from cpp_header_walker.scanner import DEPENDENCIES, DEPENDERS, GraphResult, Node
from cpp_header_walker.settings import Settings


def graph(mode, edges, depth, truncated=()):
    r = GraphResult(root="r", mode=mode)
    for nid in depth:
        r.nodes[nid] = Node(nid, nid + ".h", "/x/" + nid + ".h")
    r.edges, r.depth, r.truncated = list(edges), dict(depth), set(truncated)
    return r


class LayoutTest(unittest.TestCase):
    def test_columns_follow_depth(self):
        r = graph(DEPENDENCIES, [("r", "a"), ("r", "b"), ("a", "c")], {"r": 0, "a": 1, "b": 1, "c": 2})
        self.assertEqual(compute_columns(r), [["r"], ["a", "b"], ["c"]])

    def test_barycenter_reduces_crossings(self):
        # r -> a, b ; b -> x ; a -> y. Alphabetical order of column 2 would be [x, y],
        # which crosses; the barycenter puts y (child of a) first.
        r = graph(DEPENDENCIES, [("r", "a"), ("r", "b"), ("b", "x"), ("a", "y")],
                  {"r": 0, "a": 1, "b": 1, "x": 2, "y": 2})
        self.assertEqual(compute_columns(r)[2], ["y", "x"])

    def test_dependers_use_reversed_edges(self):
        # edges are includer -> included; in dependers mode the root is the included file
        r = graph(DEPENDERS, [("a", "r"), ("b", "a")], {"r": 0, "a": 1, "b": 2})
        self.assertEqual(r.tree_edges(), [("r", "a"), ("a", "b")])
        self.assertEqual(compute_columns(r), [["r"], ["a"], ["b"]])

    def test_boxes(self):
        r = graph(DEPENDENCIES, [("r", "a"), ("r", "bb")], {"r": 0, "a": 1, "bb": 1})
        boxes = layout(r, text_width=len)
        self.assertEqual(boxes["r"].x, 0)
        self.assertEqual(boxes["a"].x, boxes["r"].w + COLUMN_GAP)
        self.assertGreater(boxes["bb"].y, boxes["a"].y)
        self.assertEqual(boxes["a"].h, NODE_HEIGHT)
        self.assertAlmostEqual(boxes["a"].cy + boxes["bb"].cy, 0)  # columns centred on y = 0
        self.assertGreater(boxes["bb"].w, boxes["a"].w)

    def test_unit_scaling(self):
        r = graph(DEPENDENCIES, [("r", "a")], {"r": 0, "a": 1})
        small, big = layout(r, len), layout(r, len, unit=1.5)
        self.assertEqual(big["a"].h, small["a"].h * 1.5)
        self.assertGreater(big["a"].x, small["a"].x)

    def test_dependers_are_mirrored(self):
        # includers (deeper in dependers mode) are placed on the left of the root
        r = graph(DEPENDERS, [("a", "r"), ("b", "a")], {"r": 0, "a": 1, "b": 2})
        boxes = layout(r, len)
        self.assertLess(boxes["b"].x, boxes["a"].x)
        self.assertLess(boxes["a"].x + boxes["a"].w, boxes["r"].x)

    def test_empty_layout(self):
        r = graph(DEPENDENCIES, [], {"r": 0})
        self.assertEqual(list(layout(r, len)), ["r"])


class SettingsTest(unittest.TestCase):
    def test_round_trip_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            self.assertEqual(Settings.load(path), Settings())
            s = Settings(source_file="a.cpp", include_paths=["x", "y"], defines=["A", "B=2"], preprocess=False,
                         depth=5)
            s.save(path)
            self.assertEqual(Settings.load(path), s)

    def test_corrupt_or_unknown_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            with open(path, "w") as fh:
                fh.write("{not json")
            self.assertEqual(Settings.load(path), Settings())
            with open(path, "w") as fh:
                fh.write('{"depth": 4, "future_option": 1}')
            self.assertEqual(Settings.load(path).depth, 4)


if __name__ == "__main__":
    unittest.main()
