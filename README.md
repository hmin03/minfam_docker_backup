# Docker backup

Backs up the persistent data of the containers on a Docker host. The same tool runs on any
Linux host: it asks Docker what is there, so no container names or paths are hardcoded.

## Status

| Step | State |
|---|---|
| 1. Discover what needs backing up | Ready to try |
| 2. Back up and restore, to a local disk, NFS share or Samba share | Not built yet |
| 3. Run on a schedule on every host, with retention and failure alerts | Not built yet |

## Discover

Needs Python 3.8 or later, and nothing else.

```
sudo python3 docker_backup.py discover
```

This is read-only. It lists each container, the folders and volumes that hold its data, and how
each would be backed up. Lines marked `CHECK` need a person to decide something.

| Option | Effect |
|---|---|
| `--no-size` | Skip measuring folders, which can be slow on large ones |
| `--json` | Print the plan as JSON |
| `--socket PATH` | Use a Docker socket other than `/var/run/docker.sock` |

`sudo` is needed to measure folders that only root can read. The output never includes the values
of environment variables, but it does show container names and folder paths.

### How it decides

- **Databases** (MariaDB, MySQL, Percona, PostgreSQL, MongoDB) are dumped while they run.
- **Everything else** is stopped briefly, copied, and started again.
- **Skipped:** sockets, `/dev`, `/proc`, `/sys`, `/run`, `/tmp`, time zone files, and Docker's own storage folder.
- **Flagged for you:** data kept only inside a container, network shares, containers started with
  `--rm`, databases with no known login, and volumes no container uses.

## Tests

```
python3 -m unittest
```
