# Geoctl

Geoctl installs, runs, backs up, upgrades and troubleshoots WebODM installs, from a terminal or from an AI agent. It works
with installs it did not make: it finds what is already on a machine, checks its health and manages it from there.

It works with WebODM. Geoctl is not officially associated with WebODM or its products.

**Status: early development.** For Docker installs Geoctl installs new ones, and finds, records, reports on, fixes,
starts, stops, backs up, restores, upgrades and rolls back existing ones. For WebODM's native Windows app, Geoctl run on
Windows shows its status and health, starts and stops it, backs up and restores its database, installs plugins, and
upgrades it to WebODM's latest release (and rolls it back). For WebODM's native macOS app, Geoctl
installs it, finds it, shows its status and health, starts and stops it, backs up and restores its database, installs
plugins, upgrades it and rolls it back.

## Install

Geoctl needs [uv](https://docs.astral.sh/uv/), which fetches a Python for it when the machine has none:

```
uvx geoctl-cli --help
```

Or install it as a command, `geoctl`:

```
uv tool install geoctl-cli
```

## For AI agents

[`skills/geoctl`](skills/geoctl/SKILL.md) is an [Agent Skill](https://agentskills.io): it teaches an agent when to use which
command, what to ask you first, and what never to do. It is text only: it brings no scripts and gives the agent no permissions.
The agent needs a shell.

- **Claude Code**, as a plugin:

  ```
  /plugin install geoctl --marketplace WinuxNomacs/Geoctl
  ```

- **Any agent that reads skills:** copy the folder `skills/geoctl` into the agent's skills folder, or let
  [skills](https://github.com/vercel-labs/skills) do it (it needs Node.js, and sends its makers anonymous usage data unless
  `DISABLE_TELEMETRY=1` is set):

  ```
  npx skills add WinuxNomacs/Geoctl
  ```

### As an MCP server, for apps without a shell

`geoctl mcp` serves the same commands as tools to an AI app on this computer, such as Claude Desktop, over the
[Model Context Protocol](https://modelcontextprotocol.io). The app starts it and talks to it through stdin and stdout: it opens no
network port.

- **Claude Desktop**, and other apps with a file of servers: add this to it (Claude Desktop: Settings > Developer > Edit Config), then
  restart the app. If it does not find `uvx`, give its full path (`which uvx`, or `where uvx` on Windows).

  ```json
  {
    "mcpServers": {
      "geoctl": { "command": "uvx", "args": ["geoctl-cli", "mcp"] }
    }
  }
  ```

- **Claude Code** has a shell, so the skill above is enough. To use the server instead:

  ```
  claude mcp add geoctl -- uvx geoctl-cli mcp
  ```

`uvx` keeps using the version it fetched first. The server came with 0.2.0: if you ran an older Geoctl with `uvx`, or want a newer one
later, run `uvx geoctl-cli@latest --version` once, then restart the app.

Apps may start the server with few of your environment variables. If you set `GEOCTL_CONFIG`, `XDG_CONFIG_HOME` or `DOCKER_HOST`, give
them in the server's `env` too, or the settings file with `"args": ["geoctl-cli", "mcp", "--config", "<full path>"]`. Otherwise the agent sees
other settings than your terminal, and the two do not wait for each other. `geoctl config path` says which file your terminal uses.

`--install <name>` after `mcp` names the install the tools use unless they are told another. The `guide` tool gives the agent the skill's pages.

An action that changes something runs as a job of its own. If it takes longer than 45 seconds the agent gets the job's id and asks after it. It
goes on when the app is closed; `job` finds it again later, and `job_stop` stops it in the middle.

### What an agent may do

Geoctl does not decide that: you do, with your instructions and your app's permission settings. Every command is there for an agent, those that lose
something too: `restore` and `rollback` replace the database, and `--force` interrupts running work. Geoctl tells the agent what each one
does and costs. By itself it refuses to interrupt a task without `--force`, and asks for nothing else. The server marks tools
that only look, and tools that can lose something, for apps that treat them differently.

## Commands

| Command | What it does |
|---|---|
| `geoctl discover` | Finds the WebODM installs on this machine, whoever made them, and says which Geoctl manages (read-only) |
| `geoctl adopt <id or folder> [--name N] [--backup-dir D] [--log-dir D]` | Manages an install `discover` found: writes Geoctl's settings for it from what was found, and changes nothing in the install. Refused for a stack run with options Geoctl would drop (below) |
| `geoctl install <folder> [--name N] [--data-dir D] [--port P]` | Installs a new Docker WebODM: clones WebODM into the folder (or reuses a checkout already there), makes its data folders (by default `<folder>-data/`: `media`, `db`, `backups`, `logs`) and writes Geoctl's settings; `geoctl start` then runs it. Needs git and a running Docker. Refused when Docker has a WebODM already |
| `geoctl install --native [--name N] [--app-dir D]` | On a Mac: installs WebODM's own macOS app from its latest release (see below) |
| `geoctl keep-awake install\|status\|uninstall` | On a Mac: keeps it awake while WebODM's macOS app processes (see below) |
| `geoctl installs` | Lists the installs Geoctl manages |
| `geoctl status [--install N]` | What runs, the WebODM version and commit, the processing node (GPU or CPU, and why), the splat node, what is being processed, the containers (read-only) |
| `geoctl start [--gpu\|--cpu] [--force]` | Starts WebODM: the GPU node when this host has an NVIDIA GPU that Docker can use (one retry, then the CPU node, with the reason recorded), then the splat node |
| `geoctl stop [--force]`, `geoctl restart [--gpu\|--cpu] [--force]` | Stops (or stops and starts) WebODM and the splat node |
| `geoctl down [--force]` | Removes WebODM's containers; its data stays |
| `geoctl backup` | Dumps the database (`pg_dump`, checked with `pg_restore --list`) into the install's backup folder, owner-only, with a copy of WebODM's `.secret_key`; keeps the newest `backup_keep` (5), and always the one a rollback needs; a file you named yourself is never deleted. Each install needs a backup folder of its own. WebODM must run |
| `geoctl restore <dump> [--force]` | Replaces the database with a dump: stops the server and worker, loads the dump beside the live database, swaps the two, starts them. If the dump does not load, the live database stays as it was. Refused while something is processing |
| `geoctl check` | What is newer: WebODM's commits on `master`, its images, the installed plugins (in WebODM's plugin index, and whether this WebODM can run them), the splat node's image |
| `geoctl upgrade [--force]` | Backs up, then upgrades WebODM (`git pull` and new images, as upstream's `webodm.sh update`), then its plugins (each copied first, next to the dump), then the splat node; a new version that does not start is rolled back. Refused while something is processing, and when WebODM's database image changes (a Postgres upgrade needs its own plan) |
| `geoctl rollback [--force]` | Goes back to before the last upgrade: the commit, the images, the database dump (restored with only the database running, before the old code starts) and the plugins the upgrade changed. It first checks that all of these are there, and dumps the database as it is now; it can be done once per upgrade. Edits you made to files in the checkout are kept, by an upgrade too |
| `geoctl plugin install <id or zip> [--sha256 H]` | Installs or updates a plugin from WebODM's plugin index or a release zip, as WebODM's Install Plugins page does, after a backup; then restarts once (a new plugin's pages answer only after a restart) |
| `geoctl splatnode install\|upgrade\|status\|connect\|uninstall [options]` | Runs SplatMe's own `splatnode.sh`, from the release of the installed SplatMe, for this install. It needs bash (on Windows: Git Bash or WSL). The node's token is masked in what it prints |
| `geoctl doctor [--install N]` | Checks an install's health and suggests fixes, applying none: Docker, the checkout, settings against the containers, WebODM's fixed container names, the port, why containers stopped, GPU or CPU node, disk space, backups, plugins too new for this WebODM, the splat node, what is processing. A finding with a safe remedy names its fix id |
| `geoctl fix <id> [--yes] [--force]` | The remedy for a doctor finding: without `--yes` it says what it would change and changes nothing; with `--yes` it applies it, then asks doctor again. `start`, `backup`, `readopt` (the settings take the containers' folders and port; the old file is kept as `.bak`), `splatnode-start`, `splatnode-connect`, `gpu-restart` (a restart after a CPU fallback). Refused while something is processing when the remedy would interrupt it, unless `--force` |
| `geoctl wsl compact [--yes] [--force] [--distro D] [--geoctl CMD] [--cd DIR]` | Windows only: gives Windows back the space WSL2's virtual disks keep. Backs up the running installs and stops them (through the Geoctl inside the distro, run as `--geoctl` says, `geoctl` by default), trims the free space, stops Docker Desktop and WSL, compacts the distro's disk (`wsl --manage <distro> --compact`, WSL 3.0 or later) and Docker Desktop's data disk (`diskpart`, through one administrator prompt), then starts Docker Desktop and those installs again. Other stacks on Docker stay stopped. Without `--yes` it only says what it would do; refused while something is processing |
| `geoctl logs [service] [--tail N] [--since T]` | Recent logs (read-only). Docker: `webapp` (default), `worker`, `db`, `broker`, `node-odx-1`. Native apps: `app` (default), `NodeODX`, `pgsql`, without `--since` |
| `geoctl mcp [--install N]` | Serves these commands to an AI app as an MCP server (above) |
| `geoctl config path` | Prints where the settings file is |

Every command takes `--json`, to print one JSON object for a program to read:

```
{"ok": true, "command": "...", "data": {...}, "warnings": [...]}
{"ok": false, "command": "...", "error": {"code": "...", "message": "..."}, "warnings": []}
```

An error of a refusal also has `"refused": true`.

Exit codes: 0 done, 1 failed, 2 wrong usage, 3 refused (such as a stop while a task is processing).

One command at a time changes an install: a second one is refused with `in_use`, and says what runs.

`stop`, `restart` and `down` refuse while WebODM processes a task or the splat node trains, and when they cannot tell;
`--force` goes on and interrupts the work. `start` refuses while another stack holds WebODM's fixed container names or
another program has the port. It starts WebODM with Docker Compose and upstream's Compose files, the way upstream's
`webodm.sh` does, so it needs no bash. Options of `webodm.sh` that Geoctl does not handle yet (SSL, a settings file,
worker limits, IPv6) are refused rather than dropped.

## WebODM's native Windows app

Managed by Geoctl run on Windows (a Geoctl in WSL lists it and leaves it alone), from the app's own files:

- `status`: whether `WebODM.exe` runs, in which mode and on which port, its version, what it is processing.
- `start`: the desktop app (`127.0.0.1:29800`, a window). Geoctl never starts the headless mode, which serves every
  address on the network.
- `stop`, `restart`: refused while something is processing; the database is stopped cleanly with the app's own
  `pg_ctl`, then the app and its children are ended by the app's PID (the app has no stop command of its own).
- `backup`: `pg_dump` with the app's own tools while it runs, with copies of its `.creds.json` and `secret_key.py`,
  owner-only. `restore`: the app stopped, the database alone started, the dump loaded beside the
  live database and swapped with it, then the app started again.
- `doctor`: read-only: whether it runs and answers, headless mode (a warning: it serves the whole network), what is
  processing, free disk, the backups, an uninstaller that would delete the database, and the app's leftover
  `db-backup-9.6` copy from its Postgres upgrade (Geoctl leaves it).
- `plugin install <id or zip>`: WebODM's own Install Plugins steps run by the app's Python (from the index, the
  prebuilt zip: the app cannot build plugins), after a backup, then a restart.
- `check`: the installed version against WebODM's latest release on GitHub.
- `upgrade`: refused while something is processing. Downloads the release's `WebODM_Setup.exe` (checked against the
  release's SHA-256; the last two are kept in the backup folder's `installers`), takes a backup, stops the app, copies
  its stopped database folder beside the dump (`<dump>.db`), runs the installer silently (Windows asks once for
  administrator rights), puts the database copy back if the installer changed it, and starts the app, which migrates
  the database. The installer's log is `<dump>.install.log`.
- `rollback`: the previous release's installer, then the database copy from before the upgrade, then a start.
  The database as it is now is dumped first. A database copy is pruned with its dump.

The app's credentials are read from its `data\.creds.json` and passed to its tools in their environment; Geoctl never
prints them. Never run the app's uninstaller without a copy of `resources\app\data`: an install made by an earlier
installer lists the database files as its own, and its uninstaller deletes them.

## WebODM's native macOS app

Managed by Geoctl run on that Mac. The app exists since WebODM 4.1.2, for Apple Silicon and macOS 14 or later.

- `install --native [--name N] [--app-dir D]`: the latest release's `WebODM.dmg`, into `/Applications` by default. It is
  checked against the release's SHA-256, for its developer's signature and for Apple's notarization before it is put
  in place, and it never replaces anything: an app that is there already is refused, and data from an earlier install
  is kept. It is not started.
- `start`: the desktop app (`127.0.0.1:29800`, a window), never the headless mode, which serves the whole network.
- `stop`, `restart`: refused while something is processing. The app is asked to quit, as its own Quit does; what has
  not ended in time is ended, the database cleanly first. Processes left by a crash are ended with `stop --force`.
- `backup`, `restore`, `plugin install`: as on Windows. Only `.creds.json` goes with the dumps: it holds WebODM's secret key.
- `discover`, `adopt`: the app in `/Applications` or `~/Applications`, whatever it was renamed to. Its data is always in
  `~/Library/Application Support/WebODM/data`, and its logs in `~/Library/Logs/WebODM`.
- `status`: whether it runs, in which mode and on which port, its version, what it is processing.
- `doctor`: read-only: the same checks as on Windows, the app's signature (whole, and its developer's), and whether Time
  Machine is set up, since Geoctl's backups hold the database and not the photos and results.
- `keep-awake install`: keeps the Mac awake while WebODM processes, however WebODM was started. macOS otherwise sleeps soon after
  the display turns off, in the middle of a task. It adds a LaunchAgent of yours (no administrator rights) that looks every minute
  and, while tasks are queued or running, holds macOS's own `caffeinate -s`. That works on AC power only: on battery
  the Mac sleeps as usual. The display may still turn off, and an open lid is assumed. `keep-awake status` and `doctor` say whether it
  works, `keep-awake uninstall` removes it. macOS may announce it as a background item named after Python.
- `check`: the installed version against WebODM's latest release on GitHub, and its build too: a release's download has been
  replaced under the same version. For an app Geoctl did not install, it says the build is not known; `upgrade` compares.
- `upgrade`: refused while something is processing. The new app is downloaded, checked as `install` does and copied
  beside the installed one while WebODM still runs. Then a backup, a stop, a copy of the stopped database (`<dump>.db`), the
  two apps exchanged, and a start, which migrates the database. The old app is kept, hidden, as
  `.geoctl-previous-WebODM.app` (1.5 GB) until the next upgrade. An app that cannot be replaced is started again as
  it was; macOS may ask to allow your terminal in System Settings > Privacy & Security > App Management.
- `rollback`: the kept app and the database copy put back, without a download. Work done in WebODM since the upgrade is
  not in that copy, so the database as it is now is dumped first. A rollback that was cut off is finished by running it again.

## What `discover` finds

- **Docker installs**, from the labels Docker Compose puts on each container. It finds them however they were started
  (upstream's `webodm.sh`, by hand, another tool), along with their folder, port, data folders and GPU node. A stack
  whose container names differ from upstream's is reported as changed, such as a development stack.
- **SplatMe's splat node**, and which WebODM stack it serves (the Docker network it joined).
- **WebODM's native Windows install**, from its entry in the Windows registry. This works on Windows, and from WSL
  through its Windows interop.
- **WebODM's native macOS app**, from the bundle identifier of the apps in the Applications folders.

Run on Windows, Geoctl also lists the Docker stacks started inside WSL (Windows' `docker` reaches the same engine), but
it does not manage them: their folders are Linux paths it cannot open. Run Geoctl inside that WSL distro for those.
Docker installs whose folder is on a Windows drive are managed from Windows.

## Settings

One TOML file per user, with one table per install:

| OS | File |
|---|---|
| Windows | `%APPDATA%\geoctl\config.toml` |
| macOS | `~/Library/Application Support/geoctl/config.toml` |
| Linux | `$XDG_CONFIG_HOME/geoctl/config.toml` (`~/.config/...` by default) |

`GEOCTL_CONFIG` or `--config` names another file. With several installs, `--install <name>` picks one.

## Development

```
uv sync
uv run pytest
uv run ruff check
uv run mypy
```

To release, set the version in `pyproject.toml` and `.claude-plugin/plugin.json`, describe it in `CHANGELOG.md`, and push the tag `v<version>`: the release workflow
runs the tests on the three systems, checks the tag against the version, and publishes to PyPI.

## Licence

MIT. See [LICENSE](LICENSE).
