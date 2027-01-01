# Back up and restore

## Back up

`geoctl backup` dumps the database, checks that the dump can be read, and prints where it is. WebODM must be running, and it may go on
processing. The files WebODM's credentials need are kept beside the dumps, readable by the user only: do not open, move or upload them.

- The newest five dumps are kept, and the one a rollback needs; older ones are deleted. To keep one for good, copy it under a name of
  your own: Geoctl deletes only files it named.
- **Photos, maps and models are not in it.** They are in the media folder: `media_dir` in Geoctl's settings file (`geoctl config path` says
  where that is). Tell the user, and ask what copies that folder. On a Mac, Time Machine can.
- A backup on the same disk does not survive that disk. Suggest a copy elsewhere, and let the user choose where.
- Geoctl has no schedule. If the user wants one, use the system's own (cron, launchd, Task Scheduler) to run `geoctl backup`, and
  agree on it first.

## Restore

`geoctl restore <dump>` replaces the whole database. Before you run it:

1. Find out what went wrong. A restore repairs a damaged database, or undoes changes to users, projects and settings. It does not
   repair a failed task or an app that does not start.

   **It does not bring back a deleted task or project.** WebODM deletes their photos and results from the disk at the same moment, and the
   backup never had them: only entries without files would return. What helps is a copy of the media folder (Time Machine, a
   snapshot, another backup) or the original photos, to upload and process again. Say this first, and ask about such a copy.
2. Name the dump and its date, and say that everything done in WebODM since then is lost from the database. Get a yes.
3. If WebODM still runs, make a `geoctl backup` first, so that the restore can be undone. That can delete the oldest dump: if it is the
   one to restore, copy it under another name before.
4. The dump's file name ends with the WebODM version it came from. A dump from a newer WebODM than the installed one may not work.

Then `geoctl restore <dump>` and `geoctl doctor`. The dump is loaded beside the live database, which is
replaced only once that worked. So if it fails, WebODM still has its data: report the message, and do not try other dumps on your own.

## Move to another machine

Geoctl has no command for this. In outline: a backup on the old machine; WebODM stopped there; the media folder and the dump
copied; the same WebODM version or a newer one installed on the new machine; then the restore. WebODM's secret key belongs with
its database. Agree on each step with the user, and keep the old machine as it is until the new one has been checked.
