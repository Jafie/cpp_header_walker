import unittest

from cpp_header_walker.preprocessor import (UNDEFINED, UNKNOWN_MACRO, ConditionStack, Include, build_macro_table,
                                 computed_include, define_name, evaluate, expand, normalize_define,
                                 parse_define, parse_directives, parse_user_define, run_directives, tokenize)


def macros(*defines):
    return build_macro_table(defines)


def active_includes(text, defines=(), strict=True, has_include=None):
    table = macros(*defines)
    return [computed_include(d, table).name
            for d, _ in run_directives(parse_directives(text), table, strict=strict, has_include=has_include)
            if d.kind == "include" and computed_include(d, table)]


class DirectiveParsingTest(unittest.TestCase):
    def test_kinds_and_lines(self):
        fd = parse_directives('#ifndef G\n#define G 1\n  #  include "a.h"\n#pragma once\n#error x\n#endif\n')
        self.assertEqual([(d.kind, d.line) for d in fd.directives],
                         [("ifndef", 1), ("define", 2), ("include", 3), ("pragma_once", 4), ("endif", 6)])
        self.assertEqual(fd.includes, [Include("a.h", False, 3)])

    def test_continuation_lines_keep_start_line(self):
        fd = parse_directives('#if A && \\\n    B\n#endif\n#include "x.h"\n')
        self.assertEqual(fd.directives[0].arg, "A &&     B")
        self.assertEqual(fd.directives[2].line, 4)

    def test_comments_inside_directives(self):
        fd = parse_directives('#if A /* multi\nline */ || B\n#endif\n#include "y.h" // c\n')
        self.assertEqual(fd.includes, [Include("y.h", False, 4)])

    def test_computed_include_kept(self):
        fd = parse_directives("#include HEADER\n")
        self.assertEqual(fd.directives[0].kind, "include")
        self.assertIsNone(fd.directives[0].include)
        self.assertEqual(fd.includes, [])

    def test_include_guard_detection(self):
        self.assertEqual(parse_directives("#ifndef G\n#define G\n#include <a>\n#endif\n").guard, "G")
        self.assertEqual(parse_directives("#if !defined(G)\n#define G\n#endif\n").guard, "G")
        self.assertIsNone(parse_directives("#ifndef G\n#define G\n#endif\n#include <a>\n").guard)
        self.assertIsNone(parse_directives("#ifndef G\n#define H\n#endif\n").guard)
        self.assertIsNone(parse_directives("#ifdef G\n#define G\n#endif\n").guard)


class MacroTest(unittest.TestCase):
    def test_tokenize(self):
        self.assertEqual(tokenize("defined(A)&&B>=0x1F'u"), ("defined", "(", "A", ")", "&&", "B", ">=", "0x1F'u"))
        self.assertEqual(tokenize("L'a' \"s\" a##b"), ("L'a'", '"s"', "a", "##", "b"))

    def test_parse_define(self):
        self.assertEqual(parse_define("A 1 + 2")[1].body, ("1", "+", "2"))
        name, m = parse_define("F(x, y) x*y")
        self.assertEqual((name, m.params, m.body), ("F", ("x", "y"), ("x", "*", "y")))
        self.assertIsNone(parse_define("F (x) x")[1].params)  # space: object-like
        self.assertTrue(parse_define("V(a, ...) __VA_ARGS__")[1].variadic)
        self.assertIsNone(parse_define("1BAD"))

    def test_user_defines(self):
        self.assertEqual(parse_user_define("DEBUG")[1].body, ("1",))
        self.assertEqual(parse_user_define("V=")[1].body, ())
        self.assertEqual(parse_user_define("-DX=a=b")[1].body, ("a", "=", "b"))
        self.assertEqual(parse_user_define("F(x)=x+1")[1].params, ("x",))
        self.assertEqual(normalize_define(" /D NAME=1 "), "NAME=1")
        self.assertEqual(define_name("F(x)=1"), "F")
        for bad in ("", "1A", "A B", "=1", "A(=1"):
            with self.assertRaises(ValueError):
                normalize_define(bad)

    def test_later_define_wins(self):
        self.assertEqual(macros("A=1", "A=2")["A"].body, ("2",))

    def test_expand(self):
        table = macros("A=B+1", "B=2", "F(x)=x*A", "SELF=SELF", "V(...)=__VA_ARGS__", "CAT(a,b)=a##b",
                       "STR(x)=#x", "AB=7")
        self.assertEqual(expand(tokenize("A"), table), ["2", "+", "1"])
        self.assertEqual(expand(tokenize("F(3)"), table), ["3", "*", "2", "+", "1"])
        self.assertEqual(expand(tokenize("SELF"), table), ["SELF"])  # no infinite recursion
        self.assertEqual(expand(tokenize("V(1,2)"), table), ["1", ",", "2"])
        self.assertEqual(expand(tokenize("CAT(A,B)"), table), ["7"])  # pasted then rescanned
        self.assertEqual(expand(tokenize("STR(a b)"), table), ['"a b"'])
        self.assertEqual(expand(tokenize("defined(A) defined B"), table),
                         ["defined", "(", "A", ")", "defined", "B"])
        self.assertEqual(expand(tokenize("F"), table), ["F"])  # function-like without call


class EvaluateTest(unittest.TestCase):
    def ev(self, expr, *defines, strict=True, has_include=None):
        return evaluate(expr, macros(*defines), strict=strict, has_include=has_include)

    def test_arithmetic_and_precedence(self):
        cases = {
            "1 + 2 * 3": 7, "(1 + 2) * 3": 9, "10 / 3": 3, "-7 / 2": -3, "-7 % 2": -1, "1 << 4 | 1": 17,
            "5 > 3 == 1": 1, "!0 && ~0": 1, "2 ? 3 : 4": 3, "0 ? 3 : 4": 4, "1, 2": 2, "6 & 3 ^ 1": 3,
            "0x10 + 010 + 0b11 + 1'000": 16 + 8 + 3 + 1000, "10UL + 2ll": 12, "'A' + '\\n'": 75,
            "true + false": 1,
        }
        for expr, value in cases.items():
            with self.subTest(expr=expr):
                self.assertEqual(self.ev(expr), value)

    def test_macros_and_defined(self):
        self.assertEqual(self.ev("VERSION >= 3 && defined(DEBUG)", "VERSION=3", "DEBUG"), 1)
        self.assertEqual(self.ev("defined DEBUG || UNKNOWN", ), 0)
        self.assertEqual(self.ev("F(2) == 4", "F(x)=x*x"), 1)
        self.assertEqual(self.ev("__cplusplus >= 201703L", "__cplusplus=201703L"), 1)

    def test_unknown_identifiers(self):
        self.assertEqual(self.ev("FOO"), 0)                      # strict: 0, like a compiler
        self.assertIsNone(self.ev("FOO", strict=False))           # conservative: unknown
        self.assertIsNone(self.ev("defined(FOO)", strict=False))
        self.assertEqual(self.ev("FOO || 1", strict=False), 1)    # short-circuit through unknown
        self.assertEqual(self.ev("FOO && 0", strict=False), 0)
        self.assertEqual(self.ev("defined(A)", "A", strict=False), 1)
        self.assertEqual(self.ev("__has_builtin(x)"), 0)

    def test_undefined_and_unknown_sentinels(self):
        table = {"U": UNDEFINED, "K": UNKNOWN_MACRO}
        self.assertEqual(evaluate("defined(U)", table, strict=False), 0)
        self.assertEqual(evaluate("U", table, strict=False), 0)
        self.assertIsNone(evaluate("defined(K)", table))
        self.assertIsNone(evaluate("K + 1", table))

    def test_has_include(self):
        present = {"a.h", "dir/b.h"}
        def check(inc):
            return inc.name in present
        self.assertEqual(self.ev('__has_include("a.h")', has_include=check), 1)
        self.assertEqual(self.ev("__has_include(<dir/b.h>) && !__has_include(<c.h>)", has_include=check), 1)
        self.assertEqual(self.ev("__has_include(H)", 'H="a.h"', has_include=check), 1)
        self.assertIsNone(self.ev('__has_include("a.h")'))  # no resolver: unknown
        self.assertEqual(self.ev("defined(__has_include)"), 1)

    def test_errors_are_unknown(self):
        for expr in ("", "1 +", "(1", "1 / 0", '"str"', "1.5", "defined", "1 2"):
            with self.subTest(expr=expr):
                self.assertIsNone(self.ev(expr))


class ConditionStackTest(unittest.TestCase):
    def test_elif_chain(self):
        s = ConditionStack()
        s.push(False)
        self.assertFalse(s.state)
        s.elif_(lambda: True)
        self.assertTrue(s.state)
        s.elif_(lambda: self.fail("not evaluated once a branch was taken"))
        self.assertFalse(s.state)
        s.else_()
        self.assertFalse(s.state)
        s.pop()
        self.assertTrue(s.state)

    def test_unknown_branches(self):
        s = ConditionStack()
        s.push(None)
        self.assertIsNone(s.state)
        s.elif_(lambda: True)
        self.assertIsNone(s.state)   # taken only if the first one was not
        s.else_()
        self.assertFalse(s.state)    # a previous branch is certainly taken
        s.pop()

    def test_nested_in_inactive(self):
        s = ConditionStack()
        s.push(False)
        s.push(True)
        self.assertFalse(s.state)
        s.else_()
        self.assertFalse(s.state)

    def test_unbalanced_directives_are_ignored(self):
        s = ConditionStack()
        s.pop()
        s.else_()
        s.elif_(lambda: True)
        self.assertTrue(s.state)


class RunDirectivesTest(unittest.TestCase):
    SOURCE = (
        "#ifdef _WIN32\n#include <windows.h>\n#elif defined(__linux__)\n#include <unistd.h>\n"
        "#else\n#include <other.h>\n#endif\n"
        "#if VERSION >= 2\n#include \"v2.h\"\n#endif\n"
        "#include \"always.h\"\n"
    )

    def test_strict(self):
        self.assertEqual(active_includes(self.SOURCE, ["_WIN32", "VERSION=2"]), ["windows.h", "v2.h", "always.h"])
        self.assertEqual(active_includes(self.SOURCE, ["__linux__"]), ["unistd.h", "always.h"])
        self.assertEqual(active_includes(self.SOURCE), ["other.h", "always.h"])

    def test_conservative_keeps_undecidable_branches(self):
        self.assertEqual(active_includes(self.SOURCE, strict=False),
                         ["windows.h", "unistd.h", "other.h", "v2.h", "always.h"])
        self.assertEqual(active_includes(self.SOURCE, ["_WIN32", "VERSION=1"], strict=False),
                         ["windows.h", "always.h"])

    def test_local_defines_and_undefs(self):
        text = "#define USE_A\n#ifdef USE_A\n#include \"a.h\"\n#endif\n#undef USE_A\n#ifdef USE_A\n#include \"b.h\"\n#endif\n"
        self.assertEqual(active_includes(text), ["a.h"])
        self.assertEqual(active_includes(text, strict=False), ["a.h"])  # #undef is decisive

    def test_define_in_unknown_block_is_unknown(self):
        text = "#ifdef X\n#define Y\n#endif\n#ifdef Y\n#include \"y.h\"\n#endif\n#ifndef Y\n#include \"n.h\"\n#endif\n"
        self.assertEqual(active_includes(text, strict=False), ["y.h", "n.h"])
        self.assertEqual(active_includes(text), ["n.h"])

    def test_computed_include(self):
        self.assertEqual(active_includes("#define H <cfg/x.h>\n#include H\n"), ["cfg/x.h"])
        self.assertEqual(active_includes('#include CFG\n', ['CFG="c.h"']), ["c.h"])
        self.assertEqual(active_includes("#include CFG\n"), [])  # cannot be determined

    def test_has_include_in_condition(self):
        text = '#if __has_include(<opt.h>)\n#include <opt.h>\n#else\n#include "fallback.h"\n#endif\n'
        self.assertEqual(active_includes(text, has_include=lambda inc: True), ["opt.h"])
        self.assertEqual(active_includes(text, has_include=lambda inc: False), ["fallback.h"])

    def test_elifdef(self):
        text = "#ifdef A\n#include \"a.h\"\n#elifdef B\n#include \"b.h\"\n#elifndef C\n#include \"c.h\"\n#endif\n"
        self.assertEqual(active_includes(text, ["B"]), ["b.h"])
        self.assertEqual(active_includes(text), ["c.h"])


if __name__ == "__main__":
    unittest.main()
