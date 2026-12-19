"""Work out which symbols differ between two versions of a file. Pure: no I/O."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from .symbols import MODULE, Resolver, Symbol, SymbolTable, UnparsableSource, parent_of, split_lines

# Above this, treat the differing region as one change. Precise diffs of large rewrites take longer
# than the hook timeout, and a timed-out hook lets the edit through.
_MAX_DIFF_CELLS = 250_000


@dataclass(frozen=True)
class ChangeSet:
    changes: dict[str, str] = field(default_factory=dict)
    """Symbol name to "added", "removed", "modified" or "moved"."""
    symbols: dict[str, Symbol] = field(default_factory=dict)
    """Details of each changed symbol, from the newest version that has it."""
    note: str | None = None
    """Set when syntax errors forced the less precise line-based comparison."""
    attributed: bool = True
    """False when the edit can't be tied to symbols at all, so it may touch any of them."""
    parsed_source: str | None = None
    """The newest of the two versions that parses."""


def detect_changes(
    old: str, new: str, resolver: Resolver, last_parsed: str | None = None
) -> ChangeSet:
    """Compare by qualified name, or by line ranges if either version has syntax errors.

    `last_parsed` is the most recent version that parsed. It is needed only when `old` doesn't.
    """
    old_table = _try_parse(old, resolver)
    new_table = _try_parse(new, resolver)
    if old_table and new_table:
        return _compare(old_table, new_table, new)

    parsed_source = new if new_table else old if old_table else None
    which = "the current file" if new_table else "the new content"
    table = old_table
    if table is None and last_parsed is not None:
        table = _try_parse(last_parsed, resolver)
    if table is None:
        return ChangeSet(
            note=f"{which} has syntax errors and no earlier version that parses is known",
            attributed=False,
            parsed_source=parsed_source,
        )
    names = _touched_by_lines(table, split_lines(old), split_lines(new))
    return ChangeSet(
        changes=dict.fromkeys(names, "modified"),
        symbols={name: table.symbols[name] for name in names},
        note=f"{which} has syntax errors, so symbols were matched by line range "
        "from the last version that parsed",
        parsed_source=parsed_source,
    )


def _try_parse(source: str, resolver: Resolver) -> SymbolTable | None:
    try:
        return resolver.parse(source)
    except UnparsableSource:
        return None


def _compare(old: SymbolTable, new: SymbolTable, new_source: str) -> ChangeSet:
    changes: dict[str, str] = {}
    for name in old.symbols | new.symbols:
        before, after = old.symbols.get(name), new.symbols.get(name)
        if before is None:
            changes[name] = "added"
        elif after is None:
            changes[name] = "removed"
        elif before.own_text != after.own_text:
            changes[name] = "modified"
    for name in _moved(old, new):
        changes.setdefault(name, "moved")
    return ChangeSet(
        changes,
        {name: new.symbols.get(name) or old.symbols[name] for name in changes},
        parsed_source=new_source,
    )


def _moved(old: SymbolTable, new: SymbolTable) -> Iterator[str]:
    """Symbols that changed place relative to their siblings or to their parent's own code.

    When two neighbours swap, either could be the one that moved; this picks the later one.
    """
    old_siblings: dict[str, list[str]] = {}
    new_siblings: dict[str, list[str]] = {}
    for ours, theirs, siblings in ((old, new, old_siblings), (new, old, new_siblings)):
        for name in ours.symbols:
            if name == MODULE or name not in theirs.symbols:
                continue
            parent = parent_of(name)
            same_parent_text = old.symbols[parent].own_text == new.symbols[parent].own_text
            if same_parent_text and old.symbols[name].positions != new.symbols[name].positions:
                yield name
            else:
                siblings.setdefault(parent, []).append(name)
    for parent, before in old_siblings.items():
        after = new_siblings[parent]
        for tag, start, end, _, _ in SequenceMatcher(None, before, after, False).get_opcodes():
            if tag in ("delete", "replace"):
                yield from before[start:end]


def merge_owned(old: SymbolTable, new: SymbolTable, is_mine: Callable[[str], bool]) -> list[str]:
    """Lines of `old` with only my symbols brought over from `new`."""
    matcher = SequenceMatcher(
        None, [s.owner for s in old.segments], [s.owner for s in new.segments], autojunk=False
    )
    merged: list[str] = []
    for tag, o1, o2, n1, n2 in matcher.get_opcodes():
        if tag == "equal":
            for before, after in zip(old.segments[o1:o2], new.segments[n1:n2], strict=True):
                table, segment = (new, after) if is_mine(before.owner) else (old, before)
                merged += table.lines[segment.start : segment.end]
            continue
        for segment in old.segments[o1:o2]:
            if not is_mine(segment.owner):
                merged += old.lines[segment.start : segment.end]
        for segment in new.segments[n1:n2]:
            if is_mine(segment.owner):
                merged += new.lines[segment.start : segment.end]
    return merged


def _touched_by_lines(parsed: SymbolTable, old: list[str], new: list[str]) -> list[str]:
    """Owners, in `parsed`, of the lines that change between `old` and `new`."""
    # owners_of[i] is who owns line i of `old`. `old` itself may not parse, so go via `parsed`.
    owners_of: list[set[str]] = [set() for _ in old]
    for tag, p1, p2, o1, o2 in _opcodes(parsed.lines, old):
        if tag == "equal":
            for offset in range(o2 - o1):
                owners_of[o1 + offset] = {parsed.owners[p1 + offset]}
        else:
            region = _owners_in(parsed.lines, [{o} for o in parsed.owners], p1, p2)
            for i in range(o1, o2):
                owners_of[i] = region

    touched: set[str] = set()
    for tag, o1, o2, n1, n2 in _opcodes(old, new):
        if tag == "equal":
            continue
        if not _has_text(old[o1:o2] + new[n1:n2]):
            # Blank lines matter inside a symbol (strings, continuation lines), not between two.
            touched |= _nearest(old, owners_of, reversed(range(o1))) & _nearest(
                old, owners_of, range(o2, len(old))
            )
        else:
            # An empty file has no owners yet, so what goes into it is module-level.
            touched |= _owners_in(old, owners_of, o1, o2) or {MODULE}
    return sorted(touched)


def _owners_in(lines: list[str], owners: list[set[str]], start: int, end: int) -> set[str]:
    """Owners of a line range. For a pure insertion, the owners of the lines it sits between."""
    inside = [i for i in range(start, end) if lines[i].strip()]
    if not inside:
        inside = [i for i in (start - 1, end) if 0 <= i < len(lines) and lines[i].strip()]
    if not inside:
        before = (i for i in reversed(range(start)) if lines[i].strip())
        after = (i for i in range(end, len(lines)) if lines[i].strip())
        nearest = next(before, next(after, None))
        inside = [] if nearest is None else [nearest]
    return set().union(*(owners[i] for i in inside))


def _nearest(lines: list[str], owners: list[set[str]], indexes: Iterable[int]) -> set[str]:
    """Owners of the first line among `indexes` that isn't blank."""
    return next((owners[i] for i in indexes if lines[i].strip()), set())


def _has_text(lines: Iterable[str]) -> bool:
    return any(line.strip() for line in lines)


def _opcodes(a: list[str], b: list[str]) -> Iterator[tuple[str, int, int, int, int]]:
    """Diff opcodes. SequenceMatcher is at least quadratic, so it only sees what differs."""
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    a_end, b_end = len(a) - tail, len(b) - tail
    yield "equal", 0, head, 0, head
    if (a_end - head) * (b_end - head) > _MAX_DIFF_CELLS:
        yield "replace", head, a_end, head, b_end
        yield "equal", a_end, len(a), b_end, len(b)
        return
    matcher = SequenceMatcher(None, a[head:a_end], b[head:b_end], autojunk=False)
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        yield tag, a1 + head, a2 + head, b1 + head, b2 + head
    yield "equal", a_end, len(a), b_end, len(b)
