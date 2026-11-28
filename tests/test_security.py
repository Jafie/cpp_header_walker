"""Regression tests for the defences against hostile analysed content (see cpp_header_walker/security.py)."""
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import cpp_header_walker.scanner as scanner
from cpp_header_walker.command_parser import load_compile_commands, parse_command
from cpp_header_walker.preprocessor import Directive, build_macro_table, computed_include, evaluate, parse_directives
from cpp_header_walker.scanner import (SCAN_EXTENSIONS, DependencyAnalyzer, GraphResult, Include, IncludeParser,
                            IncludeResolver, Node, to_dot)
from cpp_header_walker.security import check_openable, is_network_path, open_command
from cpp_header_walker.settings import Settings

UNC = r"\\attacker\share\x.h"


def write(path, data, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as fh:
        fh.write(data)
    return path


class NetworkPathTest(unittest.TestCase):
    def test_detection(self):
        for path in (r"\\host\share\x", "//host/share/x", r"\\?\UNC\host\x", r"\\.\pipe\x", '"\\\\host\\s"', r"\/h/x"):
            self.assertTrue(is_network_path(path, windows=True), path)
        for path in (r"C:\x\y.h", "/usr/include", "rel/x.h", r"\x\y.h", ""):
            self.assertFalse(is_network_path(path, windows=True), path)
        self.assertFalse(is_network_path(r"\\host\share", windows=False))  # not resolved implicitly on POSIX

    @unittest.skipUnless(os.name == "nt", "UNC paths are a Windows concern")
    def test_include_of_network_path_is_never_touched(self):
        with mock.patch("os.stat", side_effect=AssertionError("network path touched")) as stat:
            self.assertIsNone(IncludeResolver([]).resolve(Include(UNC, False, 1), r"C:\src\a.cpp"))
            self.assertIsNone(IncludeResolver([]).resolve(Include("//attacker/share/x.h", True, 1), r"C:\a.cpp"))
            stat.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "UNC paths are a Windows concern")
    def test_build_command_never_touches_network(self):
        def guard(path, *args, **kwargs):
            if is_network_path(str(path)):
                raise AssertionError(f"network path touched: {path}")
            return False
        with mock.patch("os.stat", side_effect=guard), mock.patch("os.path.exists", side_effect=guard), \
                mock.patch("os.path.isfile", side_effect=guard), mock.patch("os.path.isdir", side_effect=guard):
            res = parse_command(r"cl /nologo @\\attacker\share\a.rsp /I\\attacker\inc \\attacker\share\b.cpp /c")
        self.assertEqual(res.include_paths, [r"\\attacker\inc"])  # listed, but not accessed

    def test_msvc_source_detection_does_not_touch_the_disk(self):
        with mock.patch("os.path.exists", side_effect=AssertionError("disk access")):
            res = parse_command(r"cl /nologo /c /Tpsrc\a.cxx C:\b.cpp /Fo:x.obj", cwd="C:\\")
        self.assertEqual(len(res.source_files), 2)


class OpenFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_sources_and_text_headers_are_openable(self):
        ok = [write(os.path.join(self.dir, "a.h"), "x"), write(os.path.join(self.dir, "vector"), "#pragma once\n")]
        bad = [write(os.path.join(self.dir, name), "x") for name in ("evil.bat", "evil.exe", "evil.lnk", "x.py")]
        bad += [write(os.path.join(self.dir, "mz"), b"MZ\x90\x00", "wb"),
                write(os.path.join(self.dir, "script"), "#!/bin/sh\nrm -rf ~\n"),
                write(os.path.join(self.dir, "bin"), b"abc\x00def", "wb"), self.dir]
        for path in ok:
            self.assertIsNone(check_openable(path, SCAN_EXTENSIONS), path)
        for path in bad:
            self.assertIsNotNone(check_openable(path, SCAN_EXTENSIONS), path)

    def test_app_refuses_to_launch_programs(self):
        from cpp_header_walker.app import App
        launched, messages = [], []
        stub = SimpleNamespace(_launch=launched.append, _status=lambda text, kind="info": messages.append(kind))
        App._open_file(stub, write(os.path.join(self.dir, "evil.bat"), "calc"))
        self.assertEqual(launched, [])
        self.assertEqual(messages, ["warning"])
        App._open_file(stub, write(os.path.join(self.dir, "ok.hpp"), ""))
        self.assertEqual(len(launched), 1)

    def test_open_command_never_takes_an_option(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(open_command("-rf")[1], os.path.abspath("-rf"))
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(open_command(self.dir)[:2], ["open", "-R"])  # reveal: never launch a bundle
            self.assertEqual(open_command(os.path.join(self.dir, "a.h"))[:2], ["open", "-t"])


class DenialOfServiceTest(unittest.TestCase):
    def assertFast(self, func, limit=2.0):
        start = time.perf_counter()
        result = func()
        self.assertLess(time.perf_counter() - start, limit)
        return result

    def test_unterminated_comments_and_quotes(self):
        self.assertFast(lambda: parse_directives("/* x " * 50000))
        self.assertFast(lambda: parse_directives("#if '" + "' '" * 50000 + "\n#endif\n"))
        self.assertFast(lambda: evaluate("'" * 30000, {}))
        self.assertEqual(parse_directives('#include "a.h"\n/* never closed\n#include "b.h"\n').includes,
                         [Include("a.h", False, 1)])

    def test_continuation_lines_are_linear(self):
        fd = self.assertFast(lambda: parse_directives("#define X \\\n" + "a \\\n" * 200000 + "b\n"))
        self.assertEqual(len(fd.directives), 1)

    def test_macro_bomb(self):
        defines = ["A0=1"] + [f"A{i}=A{i - 1}+A{i - 1}" for i in range(1, 40)]
        table = build_macro_table(defines)
        self.assertIsNone(self.assertFast(lambda: evaluate("A39", table)))
        self.assertEqual(evaluate("A3", table), 8)  # small expansions still work
        bomb = build_macro_table(defines + ["F(x)=x x", "H=F(F(F(F(F(F(F(F(F(F(F(F(F(F(F(F(F(F(A20))))))))))))))))))"])
        self.assertIsNone(self.assertFast(lambda: computed_include(Directive("include", "H", 1), bomb)))

    def test_response_file_bomb(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(os.path.join(tmp, "r.rsp"), "@r.rsp " * 20 + "-Ia")
            res = self.assertFast(lambda: parse_command("gcc @r.rsp", tmp))
        self.assertEqual(len(res.include_paths), 1)

    def test_large_and_special_files_are_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = write(os.path.join(tmp, "big.h"), '#include "a.h"\n' * 100)
            with mock.patch.object(scanner, "MAX_SOURCE_BYTES", 100):
                self.assertEqual(IncludeParser().includes(big), [])
            self.assertEqual(len(IncludeParser().includes(big)), 100)
            self.assertEqual(IncludeParser().includes(tmp), [])  # a directory

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs are POSIX only")
    def test_fifo_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "evil.h")
            os.mkfifo(fifo)
            write(os.path.join(tmp, "main.cpp"), '#include "evil.h"\n')
            analyzer = DependencyAnalyzer()
            self.assertFast(lambda: analyzer.build_project_index(tmp))
            self.assertEqual(IncludeParser().includes(fifo), [])


class InputFilesTest(unittest.TestCase):
    def test_malformed_compile_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "compile_commands.json")
            with open(db, "w") as fh:
                json.dump([1, "x", {"arguments": [1, 2]}, {"command": 3}, {"directory": 5, "file": 6,
                                                                          "command": "cc -Ia -c a.c"}], fh)
            entries = load_compile_commands(db)
            self.assertEqual(len(entries), 1)
            with open(db, "w") as fh:
                json.dump({"not": "a list"}, fh)
            with self.assertRaises(ValueError):
                load_compile_commands(db)
            with open(db, "w") as fh:
                fh.write("[" * 100000)
            with self.assertRaises(ValueError):
                load_compile_commands(db)

    def test_settings_with_wrong_types_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            with open(path, "w") as fh:
                json.dump({"include_paths": "C:\\x", "defines": [1], "depth": "deep", "preprocess": 1,
                           "geometry": "1x1; destroy .", "source_file": ["x"]}, fh)
            s = Settings.load(path)
            self.assertEqual((s.include_paths, s.defines, s.depth, s.preprocess, s.geometry, s.source_file),
                             ([], [], 2, True, Settings.geometry, ""))
            with open(path, "w") as fh:
                json.dump([1, 2], fh)
            self.assertEqual(Settings.load(path), Settings())

    def test_settings_saved_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            Settings(depth=7).save(path)
            self.assertEqual(os.listdir(tmp), ["s.json"])
            self.assertEqual(Settings.load(path).depth, 7)

    def test_dot_export_escapes_control_characters(self):
        r = GraphResult("r", "dependencies")
        r.nodes["r"] = Node("r", 'a"];\nevil [URL="javascript:alert(1)"', "/x")
        dot = to_dot(r)
        self.assertNotIn("\nevil", dot)
        self.assertIn('label="a\\"];\\x0aevil [URL=\\"javascript:alert(1)\\""', dot)


if __name__ == "__main__":
    unittest.main()
