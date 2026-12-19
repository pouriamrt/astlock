import time

import pytest
from conftest import BASE

from astlock.analysis.changes import detect_changes
from astlock.analysis.symbols import MODULE, PythonResolver


def detect(old, new, last_parsed=None):
    return detect_changes(old, new, PythonResolver(), last_parsed)


def changes(old, new):
    result = detect(old, new)
    assert result.note is None
    return result.changes


def test_no_change():
    assert changes(BASE, BASE) == {}


def test_method_change_does_not_touch_the_class():
    assert changes(BASE, BASE.replace("return 1", "return 10")) == {
        "Parser.parse_header": "modified"
    }


def test_class_attribute_change_touches_only_the_class():
    assert changes(BASE, BASE.replace("limit = 1", "limit = 2")) == {"Parser": "modified"}


def test_import_change_is_module_level():
    assert changes(BASE, BASE.replace("import os", "import sys")) == {MODULE: "modified"}


def test_added_function_does_not_touch_the_module():
    assert changes(BASE, BASE + "\n\ndef extra():\n    pass\n") == {"extra": "added"}


def test_function_added_between_module_statements_does_not_touch_the_module():
    assert changes("a = 1\n\nb = 2\n", "a = 1\n\n\ndef f():\n    pass\n\n\nb = 2\n") == {
        "f": "added"
    }


def test_added_method_does_not_touch_the_class():
    new = BASE.replace(
        "    def parse_body", "    def extra(self):\n        pass\n\n    def parse_body"
    )
    assert changes(BASE, new) == {"Parser.extra": "added"}


def test_removed_and_renamed():
    assert changes(BASE, BASE.replace("def helper", "def assist")) == {
        "helper": "removed",
        "assist": "added",
    }


def test_removing_a_class_removes_its_methods():
    new = BASE[: BASE.index("class Parser")] + BASE[BASE.index("def helper") :]
    assert set(changes(BASE, new)) == {"Parser", "Parser.parse_header", "Parser.parse_body"}


def test_decorator_change_belongs_to_the_function():
    assert changes(BASE, BASE.replace("def helper", "@cache\ndef helper")) == {"helper": "modified"}


def test_line_shifts_blank_lines_and_newline_style_are_not_changes():
    assert changes(BASE, "\n\n\n" + BASE.replace("\n\n\n", "\n\n\n\n")) == {}
    assert changes(BASE, BASE.replace("\n", "\r\n")) == {}


def test_blank_line_inside_a_module_string_is_a_change():
    assert changes('T = """a\nb"""\n', 'T = """a\n\nb"""\n') == {MODULE: "modified"}


def test_new_file():
    assert changes("", "def f():\n    pass\n") == {"f": "added"}


def test_broken_new_content_falls_back_to_line_ranges():
    result = detect(BASE, BASE.replace("return 2", "return (2"))
    assert result.changes == {"Parser.parse_body": "modified"}
    assert result.note and "syntax errors" in result.note
    assert result.symbols["Parser.parse_body"].line_start == 10


def test_broken_insertion_at_the_end_of_a_function_belongs_to_it():
    result = detect(BASE, BASE.replace("return 1\n", "return 1\n        x = (\n"))
    assert result.changes == {"Parser.parse_header": "modified"}


def test_edit_to_an_already_broken_file_uses_the_last_version_that_parsed():
    # Someone broke parse_header and added lines, so every range below it moved.
    broken = BASE.replace("return 1\n", "x = (\n        y = 1\n        z = 2\n")
    result = detect(broken, broken.replace("return 3", "return 33"), last_parsed=BASE)
    assert result.changes == {"helper": "modified"}
    result = detect(broken, broken.replace("z = 2", "z = 3"), last_parsed=BASE)
    assert result.changes == {"Parser.parse_header": "modified"}


def test_fixing_a_broken_file_is_attributed_to_the_symbol_that_was_broken():
    broken = BASE.replace("return 3", "return (3")
    assert detect(broken, BASE, last_parsed=BASE).changes == {"helper": "modified"}


@pytest.mark.parametrize("last_parsed", [None, "def also(:"])
def test_broken_without_a_usable_earlier_version_is_unattributed(last_parsed):
    result = detect("def f(:\n", "def g(:\n", last_parsed)
    assert not result.attributed
    assert result.changes == {}


def test_broken_new_file_is_module_level():
    assert detect("", "def f(:\n").changes == {MODULE: "modified"}


def test_blank_line_edit_in_a_broken_file_touches_nothing():
    broken = BASE.replace("return 3", "return (3")
    assert (
        detect(broken, broken.replace("import os", "import os\n"), last_parsed=BASE).changes == {}
    )


def test_moving_a_symbol_past_others_is_a_change_to_it():
    start, end = BASE.index("class Parser"), BASE.index("def helper")
    three = BASE + "\n\ndef last():\n    pass\n"
    moved = three[:start] + three[end:] + "\n\n" + three[start:end].rstrip() + "\n"
    assert changes(three, moved) == {"Parser": "moved"}


def test_neighbour_swap_counts_the_later_one_as_moved():
    f, g = "def f():\n    pass\n", "def g():\n    pass\n"
    assert changes(f + g, g + f) == {"g": "moved"}


def test_moving_module_code_past_a_function_is_a_change_to_the_function():
    assert changes(
        "x = 1\n\ndef f():\n    pass\n\nf()\n", "x = 1\nf()\n\ndef f():\n    pass\n"
    ) == {"f": "moved"}


def test_moving_a_method_is_a_change_to_the_method():
    old = "class C:\n    def a(self): pass\n    x = 1\n    def b(self): pass\n"
    new = "class C:\n    x = 1\n    def a(self): pass\n    def b(self): pass\n"
    assert changes(old, new) == {"C.a": "moved"}


@pytest.mark.parametrize(
    ("body", "edited"),
    [('s = """a\n\nb"""', 's = """a\n\n\nb"""'), ("x = 1 + \\\n    2", "x = 1 + \\\n\n    2")],
)
def test_blank_line_inside_a_function_counts_when_the_file_is_broken(body, edited):
    old = f"def f():\n    pass\n\ndef g():\n    {body}\n"
    new = old.replace("def f()", "def f(").replace(body, edited)
    assert set(detect(old, new).changes) == {"f", "g"}


def test_large_broken_rewrite_is_fast():
    old = "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(1500))
    new = "".join(f"def g{i}():\n    return -{i}\n\n\n" for i in range(1500)) + "def broken(:\n"
    start = time.perf_counter()
    assert len(detect(old, new).changes) == 1500
    assert time.perf_counter() - start < 5
