# astlock

[![CI](https://github.com/pouriamrt/astlock/actions/workflows/ci.yml/badge.svg)](https://github.com/pouriamrt/astlock/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

astlock lets several AI coding agents work in one git checkout by locking functions and classes instead of files. If agent A holds `Parser.parse_header`, agent B can still edit `Parser.parse_body` in the same file. An edit by B to `parse_header` is refused before it is written, and so is a commit that contains one.

This is what agent B sees when it tries:

```
astlock: refused. This edit changes code another agent has locked.
  src/parser.py: Parser.parse_header is held by agent-a (expires in 598s unless refreshed)
Leave those symbols alone, or wait and retry. `astlock status` lists all locks.
```

It covers Python files only. It needs Python 3.11+ and git 2.31+, and has no other runtime dependencies.

## Install

```
uv tool install git+https://github.com/pouriamrt/astlock
```

Then, in the repo your agents share:

```
astlock install-hooks
```

This installs the git pre-commit hook and prints the settings for the Claude Code hook. Merge the printed JSON into `.claude/settings.local.json`. It contains the path of your Python interpreter, so don't commit it.

If that path stops working, for example because you removed or moved astlock, Claude Code refuses every Edit and Write in the repo, not only those to Python files. Run `astlock install-hooks` again and replace the old JSON, or delete it to turn the hook off.

If the repo already has a pre-commit hook, astlock leaves it alone and prints the line to add.

## Give each agent an ID

Set `ASTLOCK_AGENT_ID` to a different name in each terminal before you start the agent:

```
ASTLOCK_AGENT_ID=agent-a claude                   # macOS, Linux, Git Bash
$env:ASTLOCK_AGENT_ID = "agent-a"; claude         # PowerShell
```

Without an ID you can't claim anything. The hooks still run, and every lock counts as someone else's.

## Daily use

Agents normally don't need to claim anything: an allowed edit claims the symbols it changes. To commit, an agent runs:

```
astlock stage src/parser.py      # like git add, but only the symbols you hold
git commit -m "..."
astlock release --all
```

Use `astlock stage` instead of `git add` when others are editing the same file. `git add` would stage their unfinished work too, and the commit would be refused. Put these three commands in your agents' instructions (`CLAUDE.md` or similar), because they won't guess them.

| Command | What it does |
|---|---|
| `astlock claim <file> <symbol>` | Lock a symbol before editing it |
| `astlock release <file> <symbol>` | Give up one lock (`--all` for all of yours) |
| `astlock status [--json]` | List locks |
| `astlock check <file> --new-content <path>` | Test a change without claiming anything |
| `astlock stage <file>` | Stage only the symbols you hold |
| `astlock heartbeat` | Refresh your locks |
| `astlock gc` | Delete expired locks |

Symbols are written `helper`, `Parser` or `Parser.parse_header`. Quote `"<module>"`, which means everything outside functions and classes, such as imports. A lock on a class covers its methods.

Exit codes are 0 for done or allowed, 1 for refused and 2 for an error.

## Settings

```
git config astlock.ttl 1200          # seconds until an idle lock expires, default 600
git config astlock.autoclaim false   # don't claim on edit
```

Any astlock command or allowed edit by an agent refreshes all its locks.

## How it works

Locks live in a SQLite database at `.git/astlock/locks.db`, keyed by file and qualified name, so they survive code moving up or down. For each edit, astlock parses the old and the proposed content with Python's `ast` module and compares them symbol by symbol. A class counts as changed only when something outside its methods changes, which is why two agents can work on different methods of one class.

Two hooks enforce the locks. The Claude Code `PreToolUse` hook checks an edit before it is written, and the git pre-commit hook checks what is staged against `HEAD`.

## Known limits

- Only Claude Code's Edit, MultiEdit and Write tools are checked before writing. Changes made through a shell (`sed`, scripts, formatters) are caught at commit.
- `git commit --no-verify` skips the commit check. So do rebases, cherry-picks and merges that finish without a conflict.
- Locks expire by time. If an agent spends longer than the TTL on a test run, another agent can claim symbols it has changed but not committed.
- Agents share one staging area, so commit right after `astlock stage`. If two agents stage the same file, the second replaces the first, who has to stage again. If another agent has staged a different file, your commit is refused until they commit it or you unstage it; the message shows how.
- When two neighbouring definitions swap places, astlock can't tell which one was moved and counts the one that came second. So you can move your function up past a locked one, but moving it down past one is refused.
- `<module>` is one lock per file, so two agents can't both change the imports of a file at the same time.
- `astlock stage` can build a commit that nobody has run, because your symbols may depend on changes another agent still holds.
- Subagents inherit the ID of the session that started them and count as the same agent.
- While a file has syntax errors, changes are matched to symbols by line range, which is less precise. A large rewrite with syntax errors may be refused, or claim more symbols than it changes.
- Linked worktrees share one set of locks.
- Tested on Windows and Linux. macOS has not been tested.

## Development

```
uv sync
uv run pytest
uv run ruff check .
uv run ty check
```

To support another language, implement `Resolver` in `src/astlock/symbols.py` and register it for the file extension.

## License

[MIT](LICENSE)
