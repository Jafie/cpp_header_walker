import os
import tempfile
import time
import unittest

from cpp_header_walker.scanner import (DEPENDENCIES, DEPENDERS, DependencyAnalyzer, Include, IncludeParser,
                            IncludeResolver, file_id, iter_project_files, parse_includes, to_dot,
                            unresolved_id)


def write(root, rel, text=""):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class ParseIncludesTest(unittest.TestCase):
    def test_forms(self):
        incs = parse_includes('#include "a.h"\n  #  include <b/c.hpp>\n#include_next <d.h>\n#import "e.h"\n')
        self.assertEqual(incs, [Include("a.h", False, 1), Include("b/c.hpp", True, 2),
                                Include("d.h", True, 3), Include("e.h", False, 4)])

    def test_comments_ignored_and_line_numbers_kept(self):
        text = '/* #include "no1.h"\n */\n// #include "no2.h"\n#include /* c */ "yes.h" // tail\n'
        self.assertEqual(parse_includes(text), [Include("yes.h", False, 4)])

    def test_comment_markers_inside_strings(self):
        text = 'const char* s = "/*";\n#include "kept.h"\nconst char* e = "*/";\n'
        self.assertEqual([i.name for i in parse_includes(text)], ["kept.h"])

    def test_non_directives(self):
        text = 'x = 1; // see #include <x>\nint include = 2;\n#define INC "m.h"\n#include INC\n'
        self.assertEqual(parse_includes(text), [])


class ParserCacheTest(unittest.TestCase):
    def test_cache_invalidated_on_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write(tmp, "a.h", '#include "b.h"\n')
            parser = IncludeParser()
            self.assertEqual([i.name for i in parser.includes(path)], ["b.h"])
            write(tmp, "a.h", '#include "b.h"\n#include "c.h"\n')
            st = os.stat(path)
            os.utime(path, (st.st_atime, st.st_mtime + 5))
            self.assertEqual([i.name for i in parser.includes(path)], ["b.h", "c.h"])

    def test_unreadable_file(self):
        self.assertEqual(IncludeParser().includes(os.path.join(tempfile.gettempdir(), "nope", "x.h")), [])


class ResolverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.tmp.name
        self.src = write(r, "src/main.cpp")
        self.local = write(r, "src/util.h")
        self.inc1 = write(r, "inc1/util.h")
        self.inc2 = write(r, "inc2/only2.h")
        self.resolver = IncludeResolver([os.path.join(r, "inc1"), os.path.join(r, "inc2")])

    def tearDown(self):
        self.tmp.cleanup()

    def test_quoted_prefers_local_directory(self):
        self.assertEqual(self.resolver.resolve(Include("util.h", False, 1), self.src), os.path.normpath(self.local))

    def test_angled_skips_local_directory(self):
        self.assertEqual(self.resolver.resolve(Include("util.h", True, 1), self.src), os.path.normpath(self.inc1))

    def test_search_order_and_missing(self):
        self.assertEqual(self.resolver.resolve(Include("only2.h", True, 1), self.src), os.path.normpath(self.inc2))
        self.assertIsNone(self.resolver.resolve(Include("vector", True, 1), self.src))

    def test_absolute_include(self):
        self.assertEqual(self.resolver.resolve(Include(self.inc2, True, 1), self.src), os.path.normpath(self.inc2))


class AnalyzerTest(unittest.TestCase):
    """Project layout used by the tests::

        proj/src/main.cpp   -> app.h, <vector>
        proj/src/other.cpp  -> "base.h"     (only resolvable by suffix match)
        proj/src/app.h      -> core/base.h, core/log.h
        proj/inc/core/base.h-> log.h
        proj/inc/core/log.h -> base.h        (cycle)
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.root = os.path.join(self.tmp.name, "proj")
        self.main = write(r, "src/main.cpp", '#include "app.h"\n#include <vector>\n')
        self.other = write(r, "src/other.cpp", '#include "base.h"\n')
        self.app = write(r, "src/app.h", '#pragma once\n#include <core/base.h>\n#include <core/log.h>\n')
        self.base = write(r, "inc/core/base.h", '#include "log.h"\n')
        self.log = write(r, "inc/core/log.h", '#include "base.h"\n')
        write(r, ".git/ignored.h", '#include "app.h"\n')
        write(r, "src/readme.txt", '#include "app.h"\n')
        self.analyzer = DependencyAnalyzer([os.path.join(r, "inc")])

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self, *paths):
        return {file_id(p) for p in paths}

    def test_dependencies_full(self):
        res = self.analyzer.dependencies(self.main)
        self.assertEqual(res.mode, DEPENDENCIES)
        vector = unresolved_id(Include("vector", True, 0))
        self.assertEqual(set(res.nodes), self.ids(self.main, self.app, self.base, self.log) | {vector})
        self.assertEqual(res.depth[file_id(self.base)], 2)
        self.assertIn((file_id(self.log), file_id(self.base)), res.edges)  # cycle edge kept
        self.assertFalse(res.nodes[vector].resolved)
        self.assertEqual(res.truncated, set())

    def test_dependencies_depth_limit_and_hidden_unresolved(self):
        res = self.analyzer.dependencies(self.main, max_depth=1, show_unresolved=False)
        self.assertEqual(set(res.nodes), self.ids(self.main, self.app))
        self.assertEqual(res.truncated, self.ids(self.app))

    def test_node_limit(self):
        self.analyzer.max_nodes = 2
        res = self.analyzer.dependencies(self.main)
        self.assertEqual(len(res.nodes), 2)
        self.assertTrue(res.node_limit_reached)

    def test_set_include_paths_invalidates_project(self):
        self.analyzer.build_project_index(self.root)
        self.assertFalse(self.analyzer.set_include_paths([os.path.join(self.root, "inc")]))
        self.assertIsNotNone(self.analyzer.project)
        self.assertTrue(self.analyzer.set_include_paths([]))
        self.assertIsNone(self.analyzer.project)

    def test_project_files(self):
        files = set(map(file_id, iter_project_files(self.root)))
        self.assertEqual(files, self.ids(self.main, self.other, self.app, self.base, self.log))

    def test_dependers_with_fuzzy_matching(self):
        idx = self.analyzer.build_project_index(self.root, fuzzy=True)
        self.assertEqual(idx.dependers_of(file_id(self.base)), self.ids(self.other, self.app, self.log))
        res = self.analyzer.dependers(self.base)
        self.assertEqual(res.mode, DEPENDERS)
        self.assertEqual(set(res.nodes), self.ids(self.base, self.other, self.app, self.log, self.main))
        self.assertIn((file_id(self.main), file_id(self.app)), res.edges)  # includer -> included
        self.assertTrue(all(n.in_project for n in res.nodes.values()))
        self.assertEqual(res.tree_edges()[0][0], file_id(self.base))      # tree oriented from root

    def test_dependers_without_fuzzy_matching(self):
        idx = self.analyzer.build_project_index(self.root, fuzzy=False)
        self.assertEqual(idx.dependers_of(file_id(self.base)), self.ids(self.app, self.log))
        self.assertGreaterEqual(idx.unresolved, 2)  # <vector> and "base.h" from other.cpp

    def test_dependers_depth_limit(self):
        self.analyzer.build_project_index(self.root)
        res = self.analyzer.dependers(self.base, max_depth=1)
        self.assertNotIn(file_id(self.main), res.nodes)
        self.assertIn(file_id(self.app), res.truncated)

    def test_dependers_requires_index(self):
        with self.assertRaises(RuntimeError):
            self.analyzer.dependers(self.base)

    def test_progress_callback(self):
        messages = []
        self.analyzer.build_project_index(self.root, progress=messages.append)
        self.assertTrue(messages and messages[-1].endswith("5/5 files"))

    def test_dot_export(self):
        dot = to_dot(self.analyzer.dependencies(self.main))
        self.assertTrue(dot.startswith("digraph includes {"))
        self.assertIn('label="app.h"', dot)
        self.assertIn('label="<vector>"', dot)
        self.assertEqual(dot.count("->"), 6)


class PreprocessingTest(unittest.TestCase):
    """Project used by the tests::

        main.cpp     -> config.h, feature.h, "#ifdef USE_NET net.h"
        config.h     -> #define HAS_LOG 1        (macro flows to the next headers)
        feature.h    -> "#if HAS_LOG log.h", "#ifdef _WIN32 win.h #else posix.h"
        net.h        -> #pragma once, log.h
        log.h        -> guarded by LOG_H, includes "#if !defined(NO_FMT) fmt.h"
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.root = self.tmp.name
        self.main = write(r, "main.cpp", '#include "config.h"\n#include "feature.h"\n'
                                         '#ifdef USE_NET\n#include "net.h"\n#endif\n')
        self.config = write(r, "config.h", "#pragma once\n#define HAS_LOG 1\n")
        self.feature = write(r, "feature.h", '#pragma once\n#if HAS_LOG\n#include "log.h"\n#endif\n'
                                             '#ifdef _WIN32\n#include "win.h"\n#else\n#include "posix.h"\n#endif\n')
        self.net = write(r, "net.h", '#pragma once\n#include "log.h"\n')
        self.log = write(r, "log.h", '#ifndef LOG_H\n#define LOG_H\n#if !defined(NO_FMT)\n#include "fmt.h"\n'
                                     '#endif\n#endif\n')
        for name in ("win.h", "posix.h", "fmt.h"):
            write(r, name, "#pragma once\n")

    def tearDown(self):
        self.tmp.cleanup()

    def names(self, result):
        return sorted(os.path.basename(n.path) for n in result.nodes.values() if n.path)

    def test_macros_flow_through_translation_unit(self):
        res = DependencyAnalyzer().dependencies(self.main)
        self.assertEqual(self.names(res), ["config.h", "feature.h", "fmt.h", "log.h", "main.cpp", "posix.h"])

    def test_defines_select_includes(self):
        res = DependencyAnalyzer(defines=["_WIN32", "USE_NET", "NO_FMT"]).dependencies(self.main)
        self.assertEqual(self.names(res), ["config.h", "feature.h", "log.h", "main.cpp", "net.h", "win.h"])
        self.assertIn((file_id(self.net), file_id(self.log)), res.edges)  # guarded header still linked

    def test_preprocessing_disabled_keeps_everything(self):
        res = DependencyAnalyzer(defines=["NO_FMT"], preprocess=False).dependencies(self.main)
        self.assertEqual(len([n for n in res.nodes.values() if n.path]), 8)  # every file
        self.assertEqual(res.active_includes, {})

    def test_active_includes_recorded(self):
        analyzer = DependencyAnalyzer()
        res = analyzer.dependencies(self.main)
        active = res.active_includes[file_id(self.feature)]
        self.assertEqual([inc.name for inc, _ in active], ["log.h", "posix.h"])
        self.assertEqual([inc.name for inc in analyzer.inactive_includes(self.feature, active)], ["win.h"])

    def test_standalone_evaluation_is_conservative(self):
        analyzer = DependencyAnalyzer()
        # HAS_LOG comes from config.h, unknown when feature.h is analysed on its own: kept.
        self.assertEqual([i.name for i, _ in analyzer.direct_includes(self.feature)], ["log.h", "win.h", "posix.h"])
        analyzer.set_defines(["_WIN32"])
        self.assertEqual([i.name for i, _ in analyzer.direct_includes(self.feature)], ["log.h", "win.h"])

    def test_dependers_respect_defines(self):
        analyzer = DependencyAnalyzer(defines=["_WIN32"])
        analyzer.build_project_index(self.root)
        self.assertEqual(self.names(analyzer.dependers(self.feature)), ["feature.h", "main.cpp"])
        self.assertEqual(self.names(analyzer.dependers(self.root + os.sep + "posix.h")), ["posix.h"])
        self.assertEqual(self.names(analyzer.dependers(self.root + os.sep + "win.h")),
                         ["feature.h", "main.cpp", "win.h"])

    def test_set_defines(self):
        analyzer = DependencyAnalyzer(defines=["A"])
        analyzer.build_project_index(self.root)
        self.assertFalse(analyzer.set_defines([" A "]))
        self.assertIsNotNone(analyzer.project)
        self.assertTrue(analyzer.set_defines(["A"], preprocess=False))
        self.assertIsNone(analyzer.project)
        with self.assertRaises(ValueError):
            analyzer.set_defines(["1BAD"])
        self.assertEqual(analyzer.defines, ["A"])  # unchanged after an error

    def test_computed_include_and_has_include(self):
        write(self.root, "cfg/select.h", "#pragma once\n")
        src = write(self.root, "computed.cpp", '#define CFG "cfg/select.h"\n#include CFG\n'
                                               '#if __has_include("missing.h")\n#include "missing.h"\n#endif\n')
        res = DependencyAnalyzer().dependencies(src)
        self.assertEqual(self.names(res), ["computed.cpp", "select.h"])
        self.assertEqual(len(res.nodes), 2)  # missing.h excluded by __has_include

class ScalabilityTest(unittest.TestCase):
    def test_large_project_indexes_quickly(self):
        """2,000 guarded headers in 20 layers, 10 includes each: index and walk in a few seconds."""
        layers, width = 20, 100
        with tempfile.TemporaryDirectory() as tmp:
            for layer in range(layers):
                for j in range(width):
                    body = "" if layer == layers - 1 else "".join(
                        f'#include "l{layer + 1}/h{(j * 7 + k) % width}.h"\n' for k in range(10))
                    if j % 2:  # realistic headers: half #pragma once, half include guards
                        body = f"#ifndef L{layer}_H{j}\n#define L{layer}_H{j}\n{body}#endif\n"
                    else:
                        body = "#pragma once\n" + body
                    write(tmp, f"l{layer}/h{j}.h", body)
            root = write(tmp, "main.cpp", "".join(f'#include "l0/h{j}.h"\n' for j in range(width)))
            analyzer = DependencyAnalyzer([tmp])
            start = time.perf_counter()
            idx = analyzer.build_project_index(tmp)
            res = analyzer.dependencies(root)
            elapsed = time.perf_counter() - start
        self.assertEqual(len(idx.files), layers * width + 1)
        self.assertEqual(len(res.nodes), layers * width + 1)
        self.assertFalse(res.preprocess_truncated)
        self.assertLess(elapsed, 30)

    def test_unguarded_include_explosion_is_capped(self):
        """Headers without guards are re-included (as by a compiler); the walk must stop and say so."""
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(30):
                write(tmp, f"h{i}.h", f'#include "h{i + 1}.h"\n#include "h{i + 1}.h"\n' if i < 29 else "")
            analyzer = DependencyAnalyzer(max_visits=500)
            res = analyzer.dependencies(os.path.join(tmp, "h0.h"))
        self.assertTrue(res.preprocess_truncated)
        self.assertLessEqual(len(res.nodes), 30)

    def test_nesting_limit_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(250):
                write(tmp, f"h{i}.h", f'#pragma once\n#include "h{i + 1}.h"\n' if i < 249 else "")
            res = DependencyAnalyzer().dependencies(os.path.join(tmp, "h0.h"))
        self.assertTrue(res.preprocess_truncated)

if __name__ == "__main__":
    unittest.main()
