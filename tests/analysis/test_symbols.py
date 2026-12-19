from textwrap import dedent

import pytest

from astlock.analysis.symbols import MODULE, PythonResolver, UnparsableSource, resolver_for


def parse(source):
    return PythonResolver().parse(dedent(source).lstrip("\n"))


def spans(table):
    return {s.name: (s.line_start, s.line_end) for s in table.symbols.values() if s.name != MODULE}


def test_nested_classes_and_methods():
    table = parse("""
        class Outer:
            x = 1

            class Inner:
                def m(self):
                    pass

            def n(self):
                pass
        """)
    assert spans(table) == {
        "Outer": (1, 9),
        "Outer.Inner": (4, 6),
        "Outer.Inner.m": (5, 6),
        "Outer.n": (8, 9),
    }
    assert table.symbols["Outer"].own_text == "class Outer:\n    x = 1"


def test_decorators_belong_to_the_symbol():
    table = parse("""
        @cache
        @retry(
            times=3,
        )
        def f():
            pass
        """)
    assert spans(table) == {"f": (1, 6)}


def test_async_functions():
    table = parse("""
        async def f():
            pass

        class C:
            async def m(self):
                pass
        """)
    assert spans(table) == {"f": (1, 2), "C": (4, 6), "C.m": (5, 6)}
    assert table.symbols["f"].kind == "async function"


def test_module_level_code():
    table = parse("""
        import os

        LIMIT = 3

        def f():
            pass

        if __name__ == "__main__":
            f()
        """)
    assert table.symbols[MODULE].own_text.splitlines() == [
        "import os",
        "LIMIT = 3",
        'if __name__ == "__main__":',
        "    f()",
    ]


def test_inner_function_is_part_of_the_outer_one():
    table = parse("""
        def outer():
            def inner():
                pass
            class Local:
                pass
            return inner
        """)
    assert spans(table) == {"outer": (1, 6)}


def test_definitions_inside_if_try_with_and_match():
    table = parse("""
        if A:
            def f(): pass
        else:
            def g(): pass
        try:
            def h(): pass
        except E:
            def i(): pass
        match x:
            case 1:
                def j(): pass
        """)
    assert set(spans(table)) == {"f", "g", "h", "i", "j"}


def test_property_getter_and_setter_are_one_symbol():
    table = parse("""
        class C:
            @property
            def x(self):
                return 1

            def other(self):
                pass

            @x.setter
            def x(self, value):
                pass
        """)
    assert spans(table)["C.x"] == (2, 11)
    assert "return 1" in table.symbols["C.x"].own_text
    assert "x.setter" in table.symbols["C.x"].own_text
    assert "other" not in table.symbols["C.x"].own_text


def test_comments_above_and_trailing_inside_belong_to_the_symbol():
    table = parse("""
        def f():
            pass
            # trailing f

        # about g
        def g():
            pass
        """)
    assert spans(table) == {"f": (1, 3), "g": (5, 7)}


def test_hash_line_inside_a_string_is_not_a_comment():
    table = parse('''
        TEXT = """
        # not a comment"""
        def f():
            pass
        ''')
    assert spans(table) == {"f": (3, 4)}


def test_blank_lines_belong_to_what_follows():
    table = parse("""
        def f():
            pass


        def g():
            pass
        """)
    assert table.owners == ["f", "f", "g", "g", "g", "g"]
    assert [s.owner for s in table.segments] == ["f", "g"]


@pytest.mark.parametrize("source", ["", "\n\n", "x = 1", "def f(): pass\n\n\n"])
def test_every_line_has_an_owner(source):
    table = PythonResolver().parse(source)
    assert len(table.owners) == len(table.lines)
    assert MODULE in table.symbols


def test_crlf_and_form_feed_keep_line_numbers():
    table = PythonResolver().parse("x = 1\r\n\x0c\r\ndef f():\r\n    pass\r\n")
    assert spans(table) == {"f": (3, 4)}
    assert table.symbols["f"].own_text == "def f():\n    pass"


@pytest.mark.parametrize("source", ["def f(:\n", "x = '\0'"])
def test_unparsable(source):
    with pytest.raises(UnparsableSource):
        PythonResolver().parse(source)


def test_only_python_files_have_a_resolver():
    assert resolver_for("a/b.py")
    assert resolver_for("a/b.ts") is None
