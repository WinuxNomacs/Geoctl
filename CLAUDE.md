# CLAUDE.md

Geoctl manages WebODM installs (install, run, back up, upgrade, troubleshoot), from a terminal or an AI agent, including
installs it did not make. This repo is public: nothing private or true only on one machine goes in it (paths, hosts, GPUs,
people's names). Keep this file short; edit in place.

## Commands

```
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
uv run mypy
uv run geoctl --help
```

## Rules

- **Runs on Linux, macOS and Windows (native and WSL) without bash.** Python >= 3.12, the standard library only at run
  time; a runtime dependency needs vetting and the maintainer's agreement. Anything OS-specific stays small and in one
  place. An exception: SplatMe's splat node is installed with its own `splatnode.sh` (it needs Docker, so bash is there).
- **Every program is started through `geoctl.runner.Runner`**, never `subprocess` or `os.system` directly, and never
  through a shell. Tests give backends `tests/fakes.FakeRunner`: a command no rule answers fails the test.
- **The CLI only calls backends; backends hold the logic and the safety checks.** The MCP server (planned) will call
  the same backends, never a copy of them.
- **Every command answers a `Result`** and works with `--json`; exit codes are in `geoctl/output.py` (3 = refused).
- **Production rules are the code's, not the agent's:** no stop or restart while something is processing unless
  `--force`; a backup before every upgrade; never touch a Docker stack Geoctl was not told to manage; never run
  `docker system/volume/image prune` (they act on every stack on the engine).
- **Match what upstream does at the install's own commit**, read from WebODM's code (`webodm.sh`, the Compose files),
  not from memory.
- **Tests check behaviour, named as sentences;** see each new test fail once by breaking the code it covers. Run the
  break with `PYTHONDONTWRITEBYTECODE=1`, or clear `__pycache__` after restoring: a restored file of the same size within
  the same second reuses the broken bytecode.
- **Name WebODM only as something Geoctl works with:** never in Geoctl's own name or branding (WebODM's
  `TRADEMARK.md`). The README says Geoctl is not officially associated with WebODM.
- **A push publishes the source; a pushed `v*` tag publishes to PyPI** (`.github/workflows/release.yml`, which runs the tests on
  Linux, Windows and macOS first; they otherwise run only by hand, `tests.yml`). Never add a push, pull-request or schedule
  trigger. Claude pushes `main` as needed, without asking (the maintainer's permission, 2026-12-23), after checking
  `.github/workflows` for what the push would start; tags and force-pushes only on the maintainer's request.
- **`skills/geoctl` is what agents are told to do:** a change to a command, its refusals or what it loses updates the skill on the
  same branch. It holds text only, no scripts and no `allowed-tools`. `tests/test_skill.py` checks its commands, codes and
  links; a change of its rules is also tried on a fresh agent with a stand-in `geoctl`. Its version, in
  `.claude-plugin/plugin.json`, is the package's.
