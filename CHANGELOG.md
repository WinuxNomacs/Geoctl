# Changelog

## 0.1.0

The first release, on PyPI as `geoctl-cli` (the command is `geoctl`).

- **Finds and adopts** the WebODM installs on a machine: Docker, and WebODM's native Windows and macOS apps.
- **Installs** WebODM with Docker, or its macOS app; starts, stops and restarts it, on the GPU when Docker can use one.
- **Backs up and restores** the database. A dump that does not load leaves the live database as it was.
- **Upgrades and rolls back**, with a backup before each and checks before anything is stopped.
- **Doctor, fix, status, check and logs:** what is wrong, what is newer and what is processing. Nothing is interrupted
  while WebODM processes, unless you say `--force`.
- **Plugins** from WebODM's index or a zip, and SplatMe's splat node.
- **Keeps a Mac awake** while WebODM processes, and gives Windows back the disk space WSL keeps.
- **For AI agents:** `--json` on every command, and an Agent Skill in `skills/geoctl`.

Known limits: installs with SSL, a settings file or worker limits are refused, not managed; Geoctl does not uninstall
WebODM; it backs up the database, not photos and results.
