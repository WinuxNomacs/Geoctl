# Install a new WebODM

First run `geoctl discover`: an install that is already there is adopted, not installed again.

## Which kind

| Machine | Usual choice |
|---|---|
| Linux, or inside WSL | Docker |
| Mac with Apple Silicon, macOS 14 or later | The native app (`--native`): it uses the Mac's GPU, which Docker on a Mac cannot |
| Other Macs | Docker, if Docker runs there |
| Windows | The native app, installed by the user with WebODM's own `WebODM_Setup.exe` (https://webodm.org/download), then adopted; or Docker |

Ask the user which kind, where its data should live and who should reach it, before installing. Photos and results grow large: tens
of gigabytes for a few projects is common, so choose a disk with room.

## Docker

Needs git and a running Docker. Only one standard WebODM can run on a Docker engine, because its container names are fixed: `install`
refuses when there is one already. Adopt that one, or ask the user which they want.

```
geoctl install <folder> --name <name> --data-dir <folder for data>
geoctl start
```

- `<folder>` gets WebODM's code. Without `--data-dir` its data goes to `<folder>-data`. `--port` changes the port (8000).
- `geoctl install` starts nothing. The first `geoctl start` downloads several gigabytes of images, then sets up the database.
- `start` uses an NVIDIA GPU when Docker can use one, and the CPU otherwise. `geoctl status` says which, and why.
- The user then opens the address `start` prints and creates the first administrator account. Do not choose or type that
  password. Tell them to do it soon: until then, whoever reaches the page first can create it.
- Docker publishes the port on every network address of the machine. If others share the network, say so.

## macOS app

```
geoctl install --native --name <name>
geoctl start
```

Geoctl checks the download and its signature before putting it in `/Applications`, and never replaces an app that is there. The app
serves this Mac only (http://127.0.0.1:29800) and has no login.

A Mac sleeps soon after its display turns off, also in the middle of a task. Offer `geoctl keep-awake install`: a small
background helper that keeps the Mac awake while WebODM processes, when it is plugged in. For this, Geoctl should be installed
as a command (`uv tool install geoctl-cli`), because `uvx` runs it from a cache that uv may empty.

## Windows app

Geoctl does not install it. After the user has run the installer and started WebODM once, run `geoctl discover` and `geoctl adopt <id>` on
Windows (not in WSL).

## Then

`geoctl doctor`, then offer a first `geoctl backup`, and say that photos and results need a backup of their own.
