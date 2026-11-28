import os
import tempfile
import threading
import unittest

from cpp_header_walker.command_parser import parse_command
from cpp_header_walker.scanner import (DEPENDENCIES, DEPENDERS, Cancelled, DependencyAnalyzer, GraphResult, Node,
                            find_cycle_edges)
from cpp_header_walker.widgets import shorten_path


def graph(mode, edges, depth):
    r = GraphResult(root="r", mode=mode)
    for nid in depth:
        r.nodes[nid] = Node(nid, nid, "/" + nid)
    r.edges, r.depth = list(edges), dict(depth)
    return r


class CycleTest(unittest.TestCase):
    def test_no_cycle(self):
        self.assertEqual(find_cycle_edges([("a", "b"), ("b", "c"), ("a", "c")]), set())

    def test_cycles_and_self_loop(self):
        edges = [("a", "b"), ("b", "c"), ("c", "a"), ("c", "d"), ("d", "d"), ("e", "f")]
        self.assertEqual(find_cycle_edges(edges), {("a", "b"), ("b", "c"), ("c", "a"), ("d", "d")})

    def test_back_edge_without_cycle_is_not_a_cycle(self):
        # diamond: r -> a -> c and r -> c; "a -> c" points to an earlier column but is no cycle
        self.assertEqual(find_cycle_edges([("r", "a"), ("r", "c"), ("a", "c")]), set())

    def test_large_chain_is_not_recursive(self):
        edges = [(str(i), str(i + 1)) for i in range(20000)] + [("20000", "0")]
        self.assertEqual(len(find_cycle_edges(edges)), 20001)


class IncludeChainTest(unittest.TestCase):
    def test_dependencies_chain(self):
        r = graph(DEPENDENCIES, [("r", "a"), ("a", "b"), ("r", "c"), ("c", "b")], {"r": 0, "a": 1, "c": 1, "b": 2})
        self.assertEqual(r.path_from_root("b"), ["r", "a", "b"])
        self.assertEqual(r.include_chain("b"), ["r", "a", "b"])
        self.assertEqual(r.include_chain("r"), ["r"])

    def test_dependers_chain_is_in_include_order(self):
        # main includes app, app includes r: the chain reads main › app › r
        r = graph(DEPENDERS, [("app", "r"), ("main", "app")], {"r": 0, "app": 1, "main": 2})
        self.assertEqual(r.path_from_root("main"), ["r", "app", "main"])
        self.assertEqual(r.include_chain("main"), ["main", "app", "r"])


class CancelTest(unittest.TestCase):
    def test_cancel_stops_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(5):
                with open(os.path.join(tmp, f"h{i}.h"), "w") as fh:
                    fh.write(f'#include "h{i + 1}.h"\n')
            analyzer = DependencyAnalyzer()
            analyzer.cancel()
            with self.assertRaises(Cancelled):
                analyzer.build_project_index(tmp)
            with self.assertRaises(Cancelled):
                analyzer.dependencies(os.path.join(tmp, "h0.h"))
            self.assertIsNone(analyzer.project)  # nothing half-built is kept
            analyzer.reset_cancel()
            self.assertEqual(len(analyzer.dependencies(os.path.join(tmp, "h0.h")).nodes), 6)

    def test_cancel_from_another_thread(self):
        analyzer = DependencyAnalyzer()
        threading.Thread(target=analyzer.cancel).start()
        threading.Event().wait(0.05)
        with self.assertRaises(Cancelled):
            analyzer.check_cancel()


class SyntaxDetectionTest(unittest.TestCase):
    def test_detected_syntax_is_reported(self):
        self.assertTrue(parse_command("cl /nologo /Ia").msvc)
        self.assertFalse(parse_command("g++ -Ia").msvc)
        self.assertTrue(parse_command("g++ -Ia", msvc=True).msvc)


class ShortenPathTest(unittest.TestCase):
    def test_short_paths_unchanged(self):
        self.assertEqual(shorten_path(r"C:\src\inc", 46), r"C:\src\inc")

    def test_long_paths_keep_the_end(self):
        short = shorten_path("/usr/local/very/long/path/to/some/include/dir", 25)
        self.assertTrue(short.startswith("/…/"))
        self.assertTrue(short.endswith("/include/dir"))
        self.assertLessEqual(len(short), 25)

    @unittest.skipUnless(os.name == "nt", "drive letters only exist on Windows")
    def test_long_windows_paths_keep_the_drive(self):
        path = r"C:\Users\someone\Documents\GitHub\project\examples\demo\include"
        short = shorten_path(path, 30)
        self.assertTrue(short.startswith("C:\…\\"))
        self.assertTrue(short.endswith(r"demo\include"))
        self.assertLessEqual(len(short), 30)


if __name__ == "__main__":
    unittest.main()
