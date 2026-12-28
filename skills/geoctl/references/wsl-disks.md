# Give Windows back the disk space of WSL and Docker

On Windows, the disks of WSL and Docker Desktop grow and do not shrink when files in them are deleted. `geoctl wsl compact` shrinks
them. Deleting what is not needed any more comes first, and is the user's choice: compacting only returns space that is already
free inside.

**It shuts WSL down, and Docker Desktop with everything on it.** An agent that runs inside WSL would be ended by it: then give the user the
command to run themselves in PowerShell.

1. Ask whether anything else runs in WSL or Docker. Other projects are stopped, and are not started again afterwards.
2. In PowerShell, run it without `--yes`. It lists what it would do and the size of each disk, and changes nothing:

   ```
   geoctl wsl compact
   ```

   It runs the Geoctl inside the WSL distro to back up and stop WebODM. If Geoctl is not a command there, say how to run it:
   `geoctl wsl compact --geoctl "uvx geoctl-cli"`. Add `--distro <name>` when WebODM is not in the default distro.
3. Show the user that list. Tell them that no copy of the disks is made: the backup holds the database, not the photos.
4. After their yes, run the same command with `--yes`. Windows asks for administrator rights once, so they must be at the screen. It can
   take a long time: never end it midway.
5. Report the sizes before and after, then run `geoctl status` inside WSL.

It needs WSL 3.0 or later for the distro's own disk. If a disk does not open afterwards, stop and tell the user. Do not try to repair it.
