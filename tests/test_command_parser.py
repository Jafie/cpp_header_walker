import json
import os
import tempfile
import unittest

from cpp_header_walker.command_parser import (join_tokens, load_compile_commands, parse_command, parse_tokens,
                                   split_command)


def norm(*parts):
    """Expected absolute path. On Windows a rooted path such as "/opt" takes the cwd's drive."""
    return os.path.normpath(os.path.join(*parts))


class SplitCommandTest(unittest.TestCase):
    def test_whitespace_and_quotes(self):
        self.assertEqual(split_command('g++  -I"C:/My Dir" -c a.cpp'), ["g++", "-IC:/My Dir", "-c", "a.cpp"])

    def test_backslashes_are_literal(self):
        self.assertEqual(split_command(r"cl /IC:\src\inc a.cpp"), ["cl", r"/IC:\src\inc", "a.cpp"])

    def test_escaped_quote(self):
        self.assertEqual(split_command(r'-DNAME=\"x\"'), ['-DNAME="x"'])

    def test_single_quotes(self):
        self.assertEqual(split_command("-I'/a b/c'"), ["-I/a b/c"])

    def test_line_continuations(self):
        self.assertEqual(split_command("gcc \\\n -Ia ^\r\n -Ib"), ["gcc", "-Ia", "-Ib"])

    def test_empty_quoted_argument(self):
        self.assertEqual(split_command('a "" b'), ["a", "", "b"])

    def test_join_round_trip(self):
        tokens = ["g++", "-IC:/My Dir", '-DX="1"', "a.cpp"]
        self.assertEqual(split_command(join_tokens(tokens)), tokens)


class ParseCommandTest(unittest.TestCase):
    def setUp(self):
        self.cwd = os.path.abspath(os.sep + "build")

    def test_gcc_flags_attached_and_separate(self):
        res = parse_command("/usr/bin/c++ -Iinc -I /opt/x -isystem /sys -iquote q -idirafter last "
                            "-o a.o -c ../src/a.cpp", self.cwd)
        self.assertEqual(res.include_paths, [
            norm(self.cwd, "q"), norm(self.cwd, "inc"), norm(self.cwd, "/opt/x"), norm(self.cwd, "/sys"), norm(self.cwd, "last")])
        self.assertEqual(res.source_files, [norm(self.cwd, "../src/a.cpp")])

    def test_msvc_flags(self):
        # "C:\inc" is absolute on Windows only; elsewhere it is a relative path, joined to the cwd.
        res = parse_command(r'cl.exe /nologo /TP /IC:\inc /I "C:\other dir" /external:I C:\ext '
                            r'-imsvc C:\sdk /FoCMakeFiles\a.obj /c C:\src\a.cpp', self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, r"C:\inc"), norm(self.cwd, r"C:\other dir"),
                                             norm(self.cwd, r"C:\ext"), norm(self.cwd, r"C:\sdk")])
        self.assertEqual(res.source_files, [norm(self.cwd, r"C:\src\a.cpp")])

    def test_slash_flags_ignored_for_gcc(self):
        res = parse_command("gcc -c /Images/a.c", self.cwd)
        self.assertEqual(res.include_paths, [])
        self.assertEqual(res.source_files, [norm(self.cwd, "/Images/a.c")])

    def test_forced_syntax(self):
        self.assertEqual(parse_command("cc /Ifoo", self.cwd, msvc=True).include_paths, [norm(self.cwd, "foo")])
        self.assertEqual(parse_command("cl /Ifoo", self.cwd, msvc=False).include_paths, [])

    def test_other_i_flags_not_confused(self):
        res = parse_command("gcc -include pre.h -imacros m.h -isysroot /root -Ia", self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, "a")])

    def test_long_option(self):
        res = parse_command("clang --include-directory=x --include-directory y", self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, "x"), norm(self.cwd, "y")])

    def test_duplicates_and_obsolete_separator_removed(self):
        res = parse_command("gcc -Ia -I- -Ia -I./a", self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, "a")])

    def test_cmake_cd_prefix(self):
        res = parse_command("cd /build/sub && /usr/bin/c++ -I/src/inc -c /src/a.cpp", self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, "/src/inc")])

    def test_response_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "args.rsp"), "w", encoding="utf-8") as fh:
                fh.write('-Ione\n-I "two dir"\n')
            res = parse_command("cl /nologo @args.rsp /Ithree", tmp)
        self.assertEqual(res.include_paths, [norm(tmp, "one"), norm(tmp, "two dir"), norm(tmp, "three")])

    def test_utf16_response_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "args.rsp"), "wb") as fh:
                fh.write("-Iwide".encode("utf-16"))
            res = parse_command("gcc @args.rsp", tmp)
        self.assertEqual(res.include_paths, [norm(tmp, "wide")])

    def test_missing_response_file_is_kept_as_token(self):
        res = parse_tokens(["gcc", "@missing.rsp", "-Ia"], self.cwd)
        self.assertEqual(res.include_paths, [norm(self.cwd, "a")])


class DefinesTest(unittest.TestCase):
    def test_gcc_defines(self):
        res = parse_command('g++ -DA -D B=2 -DSTR=\\"x\\" "-DF(x)=x" -Iinc -c a.cpp')
        self.assertEqual(res.defines, ["A", "B=2", 'STR="x"', "F(x)=x"])

    def test_undefine_and_redefinition(self):
        res = parse_command("gcc -DA=1 -DB -UA -DB=2 -U C")
        self.assertEqual(res.defines, ["B=2"])

    def test_msvc_defines(self):
        res = parse_command("cl /nologo /DWIN32 /D _DEBUG -DNDEBUG /DVER#3 /UNDEBUG /c a.cpp /link /DEBUG")
        self.assertEqual(res.defines, ["WIN32", "_DEBUG", "VER=3"])

    def test_redefinition_keeps_position(self):
        self.assertEqual(parse_command("cl /nologo -DA -DB /DA=2").defines, ["A=2", "B"])

    def test_slash_d_ignored_for_gcc(self):
        self.assertEqual(parse_command("gcc /Dev/a.c -DX").defines, ["X"])

class CompileCommandsTest(unittest.TestCase):
    def test_command_and_arguments_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "compile_commands.json")
            with open(db, "w", encoding="utf-8") as fh:
                json.dump([
                    {"directory": tmp, "command": "c++ -Iinc -DFOO=1 -c a.cpp", "file": "a.cpp"},
                    {"directory": tmp, "arguments": ["c++", "-I", "dir with space", "-c", "b.cpp"],
                     "file": os.path.join(tmp, "b.cpp")},
                ], fh)
            entries = load_compile_commands(db)
        self.assertEqual([e.file for e in entries], [norm(tmp, "a.cpp"), norm(tmp, "b.cpp")])
        self.assertEqual(parse_tokens(entries[0].tokens, entries[0].directory).include_paths, [norm(tmp, "inc")])
        self.assertEqual(parse_tokens(entries[0].tokens, entries[0].directory).defines, ["FOO=1"])
        self.assertEqual(parse_tokens(entries[1].tokens, entries[1].directory).include_paths,
                         [norm(tmp, "dir with space")])


if __name__ == "__main__":
    unittest.main()
