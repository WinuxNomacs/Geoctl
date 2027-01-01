# Check, upgrade, roll back

## Check

`geoctl check` compares WebODM with its latest version, and for Docker also its images, plugins and the splat node. It changes nothing.
"Could not check" and "not known" mean just that: do not report them as up to date.

## Upgrade

When the user asked for it:

1. `geoctl doctor`: solve problems first. An upgrade is not a repair. WebODM must be running, since the backup needs it.
2. Tell the user that WebODM will be unavailable for a few minutes, and what `check` found.
3. `geoctl upgrade`. It refuses while something is processing. It makes a database backup first, and for Docker it then upgrades WebODM,
   its plugins and the splat node, in that order.
4. `geoctl doctor`, then ask the user to open WebODM and look at a project.

What to expect:

- **Docker:** it follows WebODM's `master` branch, as WebODM's own update does, so it can be newer than the last release. If the new version does
  not start, Geoctl puts the old one back by itself (`upgrade_failed`): report it and do not try again at once.
- **Edited files** in WebODM's folder are kept by an upgrade. If they stand in its way, the download fails and nothing changes: show the user
  which files doctor names.
- **Refused with `db_image_change`:** the new WebODM needs a newer Postgres, which Geoctl does not convert. Nothing was changed. Do not
  delete the database folder or pull images by hand: tell the user to follow WebODM's own notes for that upgrade.
- **Windows app:** Windows asks once for administrator rights, so the user must be at the screen. If the new version does not start,
  `geoctl rollback` puts the old one back.
- **macOS app:** the new app is downloaded and checked while WebODM still runs. If the app cannot be replaced (`no_access`), the user allows their
  terminal in System Settings > Privacy & Security > App Management. If the new version does not start, `geoctl rollback`
  puts the old one back.
- **Native apps' plugins** are not upgraded with it: see [plugins](plugins.md).

## Roll back

`geoctl rollback` goes back to before the last upgrade: the version, and the database as it was then. **Tasks and changes made since the
upgrade are lost from the database**, so ask first, with the date of the upgrade. It is for a new version that does not work, not for a
plugin problem or a failed task.

- It first checks that the old version and its dump are there, then dumps the database as it is now and prints where that dump is. Tell the
  user: the work since the upgrade is lost from WebODM, but not from the disk.
- If that dump cannot be made, it stops and offers `--force`, which loses that work for good: only with the user's yes to exactly that.
- An upgrade can be rolled back once. After that there is "no upgrade to roll back".
- If it was cut off, or stopped with an error, read the message: it says whether anything changed. Running it again finishes it.
- **Refused with `edited`:** the user changed files of WebODM's code that the old version has otherwise. The changes are theirs: show the
  names and let them decide.
