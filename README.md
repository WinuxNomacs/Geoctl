# Geoctl

Geoctl installs, runs, backs up, upgrades and troubleshoots WebODM installs, from a terminal or from an AI agent. It works
with installs it did not make: it finds what is already on a machine, checks its health and manages it from there.

It works with WebODM. Geoctl is not officially associated with WebODM or its products.

**Status: early development.** Only the skeleton exists so far: the commands below. Nothing here manages an install yet.

## Install

Geoctl needs [uv](https://docs.astral.sh/uv/), which fetches a Python for it when the machine has none:

```
uvx --from geoctl-cli geoctl --help
```

Or install it as a command:

```
uv tool install geoctl-cli
```

(Not on PyPI yet: until the first release, run it from a checkout with `uv run geoctl`.)

## Commands

| Command | What it does |
|---|---|
| `geoctl installs` | Lists the installs Geoctl manages |
| `geoctl config path` | Prints where the settings file is |

Every command takes `--json`, to print one JSON object for a program to read:

```
{"ok": true, "command": "...", "data": {...}, "warnings": [...]}
{"ok": false, "command": "...", "error": {"code": "...", "message": "..."}, "warnings": []}
```

Exit codes: 0 done, 1 failed, 2 wrong usage, 3 refused (such as a stop while a task is processing).

## Settings

One TOML file per user, with one table per install:

| OS | File |
|---|---|
| Windows | `%APPDATA%\geoctl\config.toml` |
| macOS | `~/Library/Application Support/geoctl/config.toml` |
| Linux | `$XDG_CONFIG_HOME/geoctl/config.toml` (`~/.config/...` by default) |

`GEOCTL_CONFIG` or `--config` names another file.

## Development

```
uv sync
uv run pytest
uv run ruff check
uv run mypy
```

## Licence

MIT. See [LICENSE](LICENSE).
