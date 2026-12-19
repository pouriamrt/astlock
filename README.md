# astlock

[![CI](https://github.com/pouriamrt/astlock/actions/workflows/ci.yml/badge.svg)](https://github.com/pouriamrt/astlock/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

astlock lets several AI coding agents work in one git checkout by locking functions and classes instead of files.

![agent-a and agent-b each edit their own method of one file. When agent-b tries to change the method agent-a holds, the edit is refused.](docs/overview.svg)

## Why

Running two agents on one codebase usually goes one of these ways:

- **No coordination.** Both edit the same function and one change overwrites the other. Or one agent runs `git add` and commits the other's half-finished work.
- **A branch or worktree per agent.** Nobody collides while working, but the conflicts are still there when you merge, and someone has to work out what each agent meant.
- **File locks.** Safe, but one agent in `parser.py` keeps everyone else out of it, even if they need a different method.

astlock keeps one checkout and makes the lock as small as the change. Agents can work side by side in a file, and find out about a real conflict before they write anything. This is what the second agent sees:

```
astlock: refused. This edit changes code another agent has locked.
  src/parser.py: Parser.parse_header is held by agent-a (expires in 598s unless refreshed)
Leave those symbols alone, or wait and retry. `astlock status` lists all locks.
```

## How it works

![On every edit and every commit, astlock compares the old and new code symbol by symbol. If another agent holds a changed symbol, the edit or commit is refused.](docs/flow.svg)

Two hooks do the enforcing. A Claude Code `PreToolUse` hook checks each edit before it is written, and a git pre-commit hook compares what is staged with `HEAD`.

An allowed edit locks the symbols it changes. A lock ends when the agent releases it, or after 10 minutes without an edit or astlock command from that agent.

Locks live in a SQLite database at `.git/astlock/locks.db`. They are keyed by file and qualified name, so they survive code moving up or down. Symbols come from Python's `ast` module. A class counts as changed only when something outside its methods changes, which is why two agents can work on different methods of one class.

## Requirements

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

Run `astlock install-hooks` again after every upgrade and replace the old JSON, because the hook commands can change. If the registered command stops working, for example because you removed or moved astlock, Claude Code refuses every Edit and Write in the repo, not only those to Python files. Repeat the same steps to fix it, or delete the JSON to turn the hook off.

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

## Development

```
uv sync
uv run pytest
uv run ruff check .
uv run ty check
```

```
src/astlock/
  cli.py      the astlock command
  core/       the Astlock API, the lock store, access to git
  analysis/   finds symbols and what an edit changes
  hooks/      Claude Code hook, git pre-commit hook
```

To support another language, implement `Resolver` in `src/astlock/analysis/symbols.py` and register it for the file extension.

## License

[MIT](LICENSE)
