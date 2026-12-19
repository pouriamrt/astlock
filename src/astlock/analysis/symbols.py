"""Symbol layer: which function or class owns each line of a source file.

A language plugs in by implementing `Resolver.parse`. Everything else in astlock works on the
`SymbolTable` it returns.
"""

import ast
import hashlib
import warnings
from dataclasses import dataclass
from functools import cached_property
from itertools import groupby
from pathlib import PurePath
from typing import Protocol

MODULE = "<module>"


class UnparsableSource(Exception):
    """The source has syntax errors, usually because an agent is mid-edit."""


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str
    line_start: int
    line_end: int
    source_hash: str
    own_text: str
    """The symbol's text without nested symbols."""
    positions: tuple[int, ...] = (0,)
    """For each definition of the symbol, how many lines of its parent's own text precede it."""


@dataclass(frozen=True)
class Segment:
    """A run of consecutive lines with one owner. `start` and `end` slice `SymbolTable.lines`."""

    owner: str
    start: int
    end: int


@dataclass(frozen=True)
class SymbolTable:
    lines: list[str]
    owners: list[str]
    """Owner of each line. Blank lines between symbols belong to whatever follows them."""
    symbols: dict[str, Symbol]

    @cached_property
    def segments(self) -> list[Segment]:
        runs = (list(run) for _, run in groupby(range(len(self.lines)), self.owners.__getitem__))
        return [Segment(self.owners[run[0]], run[0], run[-1] + 1) for run in runs]


class Resolver(Protocol):
    def parse(self, source: str) -> SymbolTable:
        """Raise UnparsableSource if `source` has syntax errors."""
        ...


def parent_of(name: str) -> str:
    return name.rpartition(".")[0] or MODULE


def normalize_newlines(source: str) -> str:
    return source.replace("\r\n", "\n").replace("\r", "\n")


def split_lines(source: str) -> list[str]:
    """Split on newlines only, as `ast` does. `str.splitlines` also splits on form feeds."""
    lines = normalize_newlines(source).split("\n")
    return lines[:-1] if lines[-1] == "" else lines


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


@dataclass(frozen=True)
class _Definition:
    name: str
    kind: str
    start: int  # 0-based, inclusive
    end: int  # exclusive


class PythonResolver:
    """Symbols are classes, functions and methods.

    A function defined inside another function is part of the outer one. Definitions that share a
    qualified name (property getter and setter, overloads, if/else variants) are one symbol.
    """

    def parse(self, source: str) -> SymbolTable:
        source = normalize_newlines(source)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
            raise UnparsableSource(str(exc)) from exc

        lines = split_lines(source)
        in_string = _lines_inside_strings(tree)
        definitions: list[_Definition] = []
        self._collect(tree, "", lines, in_string, definitions)
        containers = {MODULE} | {d.name for d in definitions if d.kind == "class"}
        owners = _assign_owners(lines, definitions, containers, in_string)

        # Adding a method next to a class attribute moves blank lines around but must not count
        # as changing the class, so a container's text skips blank lines outside strings.
        container_lines: dict[str, list[str]] = {name: [] for name in containers}
        parts_at: dict[int, list[_Definition]] = {}
        for definition in definitions:
            parts_at.setdefault(definition.start, []).append(definition)
        positions: dict[str, list[int]] = {}
        for i, line in enumerate(lines):
            for part in parts_at.get(i, ()):
                before = len(container_lines[parent_of(part.name)])
                positions.setdefault(part.name, []).append(before)
            if owners[i] in containers and (line.strip() or i in in_string):
                container_lines[owners[i]].append(line)

        def container_text(name: str) -> str:
            return "\n".join(container_lines[name])

        module_text = container_text(MODULE)
        symbols = {
            MODULE: Symbol(MODULE, "module", 1, max(len(lines), 1), _hash(module_text), module_text)
        }
        by_name: dict[str, list[_Definition]] = {}
        for definition in definitions:
            by_name.setdefault(definition.name, []).append(definition)
        for name, parts in by_name.items():
            full_text = "\n".join("\n".join(lines[p.start : p.end]) for p in parts)
            symbols[name] = Symbol(
                name=name,
                kind=parts[0].kind,
                line_start=min(p.start for p in parts) + 1,
                line_end=max(p.end for p in parts),
                source_hash=_hash(full_text),
                own_text=container_text(name) if name in containers else full_text,
                positions=tuple(positions[name]),
            )
        return SymbolTable(lines, owners, symbols)

    def _collect(
        self,
        parent: ast.AST,
        prefix: str,
        lines: list[str],
        in_string: set[int],
        out: list[_Definition],
    ) -> None:
        for node in ast.iter_child_nodes(parent):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{node.name}"
                is_async = isinstance(node, ast.AsyncFunctionDef)
                kind = "async function" if is_async else "function"
                if isinstance(node, ast.ClassDef):
                    kind = "class"
                start, end = _extent(node, lines, in_string)
                out.append(_Definition(name, kind, start, end))
                if isinstance(node, ast.ClassDef):
                    self._collect(node, f"{name}.", lines, in_string, out)
            elif isinstance(node, (ast.stmt, ast.excepthandler, ast.match_case)):
                self._collect(node, prefix, lines, in_string, out)


def _lines_inside_strings(tree: ast.AST) -> set[int]:
    """0-based lines that start inside a multi-line string, where blanks and '#' are content."""
    inside: set[int] = set()
    for node in ast.walk(tree):
        if type(node).__name__ in ("Constant", "JoinedStr", "TemplateStr"):
            assert isinstance(node, ast.expr) and node.end_lineno is not None
            inside.update(range(node.lineno, node.end_lineno))
    return inside


def _extent(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    in_string: set[int],
) -> tuple[int, int]:
    """Lines of a definition, with its decorators and the comments that belong to it."""
    assert node.end_lineno is not None
    start = min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1
    while (
        start > 0 and lines[start - 1].lstrip().startswith("#") and start - 1 not in in_string
        # A deeper comment trails the previous body instead of introducing this definition.
        and _indent(lines[start - 1]) <= node.col_offset
    ):  # fmt: skip
        start -= 1
    # `ast` ends a body at its last statement, so pick up indented comments after it.
    end = node.end_lineno
    for i in range(end, len(lines)):
        if not lines[i].strip():
            continue
        if not lines[i].lstrip().startswith("#") or _indent(lines[i]) <= node.col_offset:
            break
        end = i + 1
    return start, end


def _assign_owners(
    lines: list[str], definitions: list[_Definition], containers: set[str], in_string: set[int]
) -> list[str]:
    owners = [MODULE] * len(lines)
    # Outer definitions come before their members, so inner ones overwrite.
    for definition in definitions:
        owners[definition.start : definition.end] = [definition.name] * (
            definition.end - definition.start
        )

    def is_gap(i: int) -> bool:
        return not lines[i].strip() and i not in in_string and owners[i] in containers

    following: str | None = None
    for i in reversed(range(len(lines))):
        if not is_gap(i):
            following = owners[i]
        elif following is not None:
            owners[i] = following
    # Blank lines at the end of the file have nothing after them.
    last = len(lines)
    while last > 0 and is_gap(last - 1):
        last -= 1
    if last:
        owners[last:] = [owners[last - 1]] * (len(lines) - last)
    return owners


_RESOLVERS: dict[str, Resolver] = {".py": PythonResolver()}


def resolver_for(path: str) -> Resolver | None:
    """The resolver for a file's extension, or None if astlock doesn't cover the language."""
    return _RESOLVERS.get(PurePath(path).suffix.lower())
