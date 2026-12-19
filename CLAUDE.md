# astlock

Run checks with `uv run pytest`, `uv run ruff check .` and `uv run ty check`.

## Working next to other agents

Other agents may be editing this checkout at the same time. astlock locks functions and classes, and an allowed edit locks what it changes.

- If an edit is refused, the message names the holder. Work on something else, or wait and retry. Don't make the same change through the shell.
- Commit in one command, and never use `git add` or `git commit -a` on Python files:
  `astlock stage <file> && git commit -m "<message>" && astlock release --all`
- If `git commit` is refused, follow its message and run the whole command again. Never use `--no-verify`.
