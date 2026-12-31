# Troubleshoot

```
geoctl status
geoctl --json doctor
```

Doctor's findings have a `level` (`problem`, `warning`, `info`, `ok`), a `message`, a suggested `fix`, and sometimes a `fix_id`. Work on
problems first, one at a time, and run doctor again after each.

## Fixes (Docker installs)

`geoctl fix <id>` says what it would change and changes nothing. Show the user that, and add `--yes` once they agree.

| Fix id | What it does |
|---|---|
| `start` | Starts WebODM |
| `backup` | Makes a backup, with WebODM's secret key |
| `readopt` | Brings Geoctl's settings in line with the running containers (the old settings are kept) |
| `splatnode-start` | Starts the splat node |
| `splatnode-connect` | Joins the splat node to WebODM's network |
| `gpu-restart` | Restarts on the GPU after a start that fell back to the CPU |

A finding without a `fix_id` has no automatic fix: explain it and let the user decide. For the native apps there is no `geoctl fix`: use
the command doctor suggests.

## Common cases

- **Docker does not answer:** the user starts Docker Desktop, or the Docker service.
- **WebODM stopped by itself:** find out why before starting it again. Doctor names the container that stopped, and its last lines.
  Exit code 137 often means it ran out of memory.
- **It runs but the page does not answer:** just after a start or an upgrade it may still be setting up its database. Wait a few
  minutes, then read the logs.
- **The port or the container names are taken:** another program or another WebODM has them. Geoctl names it. Do not stop it: ask the
  user which of the two should run.
- **Refused with `options`:** this WebODM runs with settings Geoctl does not know (SSL, worker limits, the user's own Compose file) and
  would drop. It stays with `webodm.sh`: say so, and do not remove those settings to make Geoctl accept it.
- **Refused with `other_stack`:** the running containers belong to a WebODM in another folder, or with other data. Show the user both
  folders and ask which one they mean: Geoctl leaves the other alone, and so do you.
- **Refused with `in_use`:** another `geoctl` command is changing this install now, started by you, the user or another agent. The message says
  which. Wait for it. If it hangs, that is for the user to decide: ending an upgrade or a restore in the middle can leave WebODM stopped.
- **"Cannot tell whether WebODM is processing" (`busy_unknown`):** WebODM did not answer the question. Look at the logs, and ask the user
  whether a task is running, before you talk about `--force`.
- **CPU although there is an NVIDIA GPU:** `geoctl status` gives the reason. Once can be chance: `gpu-restart`. Twice: look at the
  driver, or Docker's GPU support.
- **A task failed:** the reason is in the task's own output in WebODM. Memory and disk are the usual limits of the machine. How to
  choose processing options is not Geoctl's subject.
- **A disk is nearly full:** measure first, changing nothing: `du -sh` on the folders in WebODM's media folder, and `docker system df`. Then
  let the user choose what goes. Old tasks are deleted in WebODM, not from its folders, and their photos and results are gone for
  good. Never use a `prune` command, and do not upgrade before there is room again. On Windows with WSL, see [wsl-disks](wsl-disks.md).
- **Processes left after a crash (native macOS app):** `geoctl stop --force` ends them. They may still be working: ask first.
- **The Mac sleeps in the middle of a task:** `geoctl keep-awake status`, then offer `geoctl keep-awake install`.

## Logs

Docker: `geoctl logs [service] --tail 200`, with the service `webapp` (the default), `worker`, `db`, `broker` or `node-odx-1`, and
`--since 30m` for recent lines only.

Native apps: `geoctl logs [service] --tail 200`, with the app's own log `app` (the default), `NodeODX` or `pgsql`. There is no `--since`.

Quote only the lines that matter. Logs can hold names, places and tokens: leave those out, above all in anything posted publicly.
