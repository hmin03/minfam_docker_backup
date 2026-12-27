#!/usr/bin/env python3
"""Work out what needs backing up on a Docker host.

`discover` only sends GET requests to the Docker API and only reads file sizes.
It never prints the values of environment variables, since those often hold
passwords. Needs Python 3.8+ and nothing else.
"""

import argparse
import http.client
import json
import os
import re
import socket
import stat
import sys
from urllib.parse import quote

DEFAULT_SOCKET = "/var/run/docker.sock"

# Host paths that belong to the machine rather than to a container.
SYSTEM_TREES = ("/dev", "/proc", "/sys", "/run", "/var/run", "/tmp", "/lib/modules")
SYSTEM_FILES = {
    "/etc/localtime",
    "/etc/timezone",
    "/etc/machine-id",
    "/etc/hostname",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/passwd",
    "/etc/group",
}
NETWORK_FILESYSTEMS = {"nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "fuse.rclone"}

# Paths inside a container that change in normal running and hold nothing to keep.
SCRATCH_TREES = ("/tmp", "/run", "/var/run", "/var/log", "/var/cache", "/var/tmp", "/dev", "/proc", "/sys")
SCRATCH_PARTS = {"__pycache__", ".cache", ".npm"}

# Databases whose files are not safe to copy while running and which have a dump tool.
DATABASES = {
    "mariadb": {
        "images": {"mariadb", "mysql", "mysql-server", "percona", "percona-server"},
        "data": ("/var/lib/mysql", "/bitnami/mariadb", "/bitnami/mysql"),
        "login": (
            "MARIADB_ROOT_PASSWORD",
            "MYSQL_ROOT_PASSWORD",
            "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD",
            "MYSQL_ALLOW_EMPTY_PASSWORD",
        ),
    },
    "postgres": {
        "images": {"postgres", "postgresql", "postgis", "timescaledb", "timescaledb-ha", "pgvector"},
        "data": ("/var/lib/postgresql", "/bitnami/postgresql", "/home/postgres/pgdata"),
        # The official images allow local logins without a password.
        "login": None,
    },
    "mongodb": {
        "images": {"mongo", "mongodb", "mongodb-community-server"},
        "data": ("/data/db", "/bitnami/mongodb"),
        "login": None,
    },
}


class DockerError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class Docker:
    """Read-only client: there is deliberately no way to send anything but GET."""

    def __init__(self, socket_path=DEFAULT_SOCKET):
        self.socket_path = socket_path

    def get(self, path):
        conn = _UnixConnection(self.socket_path)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            body = response.read()
        except PermissionError:
            raise DockerError(f"No permission to use {self.socket_path}. Try running with sudo.")
        except (OSError, http.client.HTTPException) as exc:
            raise DockerError(f"Could not reach Docker at {self.socket_path}: {exc}")
        finally:
            conn.close()
        if response.status != 200:
            raise DockerError(f"Docker answered {response.status} for {path}", response.status)
        return json.loads(body)


def is_under(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def image_name(reference):
    """'ghcr.io:443/org/Name:tag@sha256:..' -> 'name'"""
    last = reference.split("@", 1)[0].rsplit("/", 1)[-1]
    return last.split(":", 1)[0].lower()


def database_kind(image, mounts):
    name = image_name(image)
    for kind, spec in DATABASES.items():
        if name in spec["images"]:
            return kind
    # A database under an unfamiliar image name still uses its usual data folder.
    for kind, spec in DATABASES.items():
        if any(m.get("Destination") in spec["data"] for m in mounts):
            return kind
    return None


def network_mounts():
    """Host mount points that are network shares."""
    found = []
    try:
        with open("/proc/self/mounts") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) > 2 and fields[2] in NETWORK_FILESYSTEMS:
                    found.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1]))
    except OSError:
        pass
    return found


def skip_reason(mount, docker_root):
    """Why a mount is not container data, or None if it is."""
    source = mount.get("Source") or ""
    if mount["Type"] == "tmpfs":
        return "kept in memory only"
    if mount["Type"] == "volume":
        return None
    if mount["Type"] != "bind":
        return f"{mount['Type']} mount"
    if source.endswith(".sock"):
        return "socket, not data"
    if source == "/":
        return "the whole host filesystem"
    if source in SYSTEM_FILES or any(is_under(source, tree) for tree in SYSTEM_TREES):
        return "part of the host system"
    if is_under(source, docker_root):
        return "Docker's own storage; volumes are backed up with the containers that use them"
    return None


def measure(path):
    """Return (bytes, complete). bytes is None if nothing could be read."""
    try:
        top = os.stat(path)
    except OSError:
        return None, False
    if not stat.S_ISDIR(top.st_mode):
        return top.st_size, True

    errors = []
    total = 0
    seen = set()
    for folder, _, files in os.walk(path, onerror=errors.append):
        for name in files:
            try:
                info = os.lstat(os.path.join(folder, name))
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(exc)
                continue
            if info.st_nlink > 1:
                if (info.st_dev, info.st_ino) in seen:
                    continue
                seen.add((info.st_dev, info.st_ino))
            total += info.st_size
    if errors and total == 0:
        return None, False
    return total, not errors


def unmounted_changes(changes, mounts):
    """Files changed inside a container, outside its mounts and scratch space.

    Docker also lists every parent folder of a change, so those are dropped.
    """
    paths = {c["Path"] for c in changes if c["Kind"] in (0, 1)}
    parents = set()
    for path in paths:
        parent = os.path.dirname(path)
        while parent not in parents and parent != "/":
            parents.add(parent)
            parent = os.path.dirname(parent)
    targets = [m["Destination"] for m in mounts]
    kept = []
    for path in sorted(paths - parents):
        # An empty folder that only exists as a mount point is not data.
        if any(is_under(path, t) or is_under(t, path) for t in targets):
            continue
        if any(is_under(path, t) for t in SCRATCH_TREES) or SCRATCH_PARTS & set(path.split("/")):
            continue
        kept.append(path)
    return kept


def built_locally(image, containerd_store):
    """True or False, or None if Docker's records don't settle it."""
    identity = image.get("Identity") or {}  # Docker 29 and later
    if identity.get("Build"):
        return True
    if identity.get("Pull"):
        return False
    if not image.get("RepoDigests"):
        return True
    # The containerd image store gives local builds a digest too.
    return None if containerd_store else False


def describe_container(docker, info, docker_root, shares, volumes, containerd_store):
    config = info["Config"]
    mounts = info.get("Mounts") or []
    labels = config.get("Labels") or {}
    running = bool(info["State"].get("Running"))
    env_names = {entry.split("=", 1)[0] for entry in config.get("Env") or []}
    kind = database_kind(config["Image"], mounts)
    unsure = []
    data, skipped = [], []

    for mount in mounts:
        reason = skip_reason(mount, docker_root)
        if reason:
            skipped.append({"path": mount.get("Source") or mount["Destination"], "reason": reason})
            continue
        source = mount.get("Source") or ""
        item = {
            "type": mount["Type"],
            "volume": mount.get("Name") if mount["Type"] == "volume" else None,
            "source": source,
            "destination": mount["Destination"],
            "shared_with": [],
            "method": "copy",
        }
        label = item["volume"] or source
        volume = volumes.get(item["volume"]) or {}
        options = volume.get("Options") or {}
        on_network = (
            any(is_under(source, s) for s in shares)
            or options.get("type") in NETWORK_FILESYSTEMS
            or volume.get("Driver", "local") != "local"
        )
        if on_network:
            unsure.append(f"{label} is on a network share or remote volume. Does it need backing up from here?")
        if kind and running and any(is_under(item["destination"], d) for d in DATABASES[kind]["data"]):
            item["method"] = "dump"
        data.append(item)

    if kind and running and not any(d["method"] == "dump" for d in data):
        unsure.append(f"Looks like a {kind} database, but none of its mounts is the usual data folder.")
    if kind and running:
        login = DATABASES[kind]["login"]
        if login and not env_names & (set(login) | {n + "_FILE" for n in login}):
            unsure.append("No database root password is set in its settings, so the dump will need a login.")

    # A database that is dumped keeps running, so its other mounts are copied live.
    needs_stop = running and bool(data) and not any(d["method"] == "dump" for d in data)
    if needs_stop and (info.get("HostConfig") or {}).get("AutoRemove"):
        needs_stop = False
        unsure.append("Started with --rm, so stopping it would delete it. It must not be stopped for a backup.")

    try:
        inside = unmounted_changes(docker.get(f"/containers/{info['Id']}/changes") or [], mounts)
    except DockerError:
        inside = []
        unsure.append("Could not check for data kept only inside the container.")
    if inside:
        shown = ", ".join(inside[:3]) + (", ..." if len(inside) > 3 else "")
        unsure.append(f"{len(inside)} changed file(s) exist only inside the container: {shown}")

    try:
        local_image = built_locally(docker.get(f"/images/{quote(info['Image'], safe=':')}/json"), containerd_store)
        if local_image is None:
            unsure.append("Can't tell whether its image was built on this host. If you built it, save the image too.")
    except DockerError:
        local_image = None
        unsure.append("Its image is no longer on this host, so check it can still be downloaded.")

    return {
        "name": info["Name"].lstrip("/"),
        "image": config["Image"],
        "running": running,
        "database": kind,
        "stop_for_backup": needs_stop,
        "save_image": bool(local_image),
        "stack": labels.get("com.docker.compose.project"),
        "stack_files": labels.get("com.docker.compose.project.config_files"),
        "data": data,
        "skipped": skipped,
        "unsure": unsure,
    }


def link_shared_folders(containers):
    """Record which containers use the same folder, or one inside the other."""
    for one in containers:
        for item in one["data"]:
            item["shared_with"] = sorted(
                {
                    other["name"]
                    for other in containers
                    if other is not one
                    for theirs in other["data"]
                    if item["source"]
                    and theirs["source"]
                    and (is_under(item["source"], theirs["source"]) or is_under(theirs["source"], item["source"]))
                }
            )


def discover(docker, sizes=True):
    host = docker.get("/info")
    docker_root = host.get("DockerRootDir") or "/var/lib/docker"
    shares = network_mounts()
    containerd_store = any("io.containerd.snapshotter" in str(pair) for pair in host.get("DriverStatus") or [])
    volumes = {v["Name"]: v for v in docker.get("/volumes").get("Volumes") or []}

    containers = []
    for entry in docker.get("/containers/json?all=1"):
        try:
            info = docker.get(f"/containers/{entry['Id']}/json")
        except DockerError as exc:
            if exc.status == 404:  # removed since it was listed
                continue
            raise
        containers.append(describe_container(docker, info, docker_root, shares, volumes, containerd_store))
    containers.sort(key=lambda c: c["name"].lower())
    link_shared_folders(containers)

    measured = {}
    for container in containers:
        for item in container["data"]:
            source = item["source"]
            if sizes and source not in measured:
                measured[source] = measure(source) if source else (None, False)
            item["bytes"], item["size_complete"] = measured.get(source, (None, False))

    used = {d["volume"] for c in containers for d in c["data"] if d["volume"]}
    return {
        "host": host.get("Name") or "unknown",
        "docker_version": host.get("ServerVersion"),
        "architecture": host.get("Architecture"),
        "sizes_measured": sizes,
        "containers": containers,
        "unattached_volumes": sorted(set(volumes) - used),
    }


def human(count):
    size = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def size_text(item):
    if item["bytes"] is None:
        return "size unknown"
    return ("" if item["size_complete"] else "at least ") + human(item["bytes"])


def method_text(container):
    if any(d["method"] == "dump" for d in container["data"]):
        return f"dump the {container['database']} database while it runs"
    if not container["data"]:
        return "save its settings only, no data folders"
    if container["stop_for_backup"]:
        return "stop briefly, copy, start again"
    if container["running"]:
        return "copy while running"
    return "copy (already stopped)"


def render(plan):
    lines = [
        f"Backup plan for host {plan['host']} "
        f"(Docker {plan['docker_version']}, {plan['architecture']}). Nothing was changed.",
    ]
    for c in plan["containers"]:
        lines += ["", f"{c['name']}  [{c['image']}]" + ("" if c["running"] else "  (stopped)")]
        lines.append(f"  How:   {method_text(c)}")
        for item in c["data"]:
            where = f"volume {item['volume']}" if item["volume"] else item["source"]
            size = f"  ({size_text(item)})" if plan["sizes_measured"] else ""
            lines.append(f"  Data:  {where}{size}")
            if item["shared_with"]:
                lines.append(f"         also used by {', '.join(item['shared_with'])}")
        if c["save_image"]:
            lines.append("  Image: built on this host, so save the image too")
        if c["stack"]:
            files = f" ({c['stack_files']})" if c["stack_files"] else ""
            lines.append(f"  Stack: {c['stack']}{files}")
        for item in c["skipped"]:
            lines.append(f"  Skip:  {item['path']} ({item['reason']})")
        for text in c["unsure"]:
            lines.append(f"  CHECK: {text}")

    if plan["unattached_volumes"]:
        lines += ["", "CHECK: volumes no container uses. Keep or ignore?"]
        lines += [f"  {name}" for name in plan["unattached_volumes"]]

    sources = {d["source"]: d for c in plan["containers"] for d in c["data"]}
    # A folder inside another listed folder is already counted in it.
    outer = [d for s, d in sources.items() if not any(o != s and is_under(s, o) for o in sources if o)]
    lines += ["", f"Total: {len(plan['containers'])} containers, {len(sources)} data folders"]
    if plan["sizes_measured"]:
        known = sum(d["bytes"] or 0 for d in outer)
        partial = any(d["bytes"] is None or not d["size_complete"] for d in outer)
        lines[-1] += f", {'at least ' if partial else ''}{human(known)}"
        if partial:
            lines.append("Some folders could not be read. Run with sudo for full sizes.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    find = commands.add_parser("discover", help="list what would be backed up and how (read-only)")
    find.add_argument("--socket", default=DEFAULT_SOCKET, help="Docker socket (default: %(default)s)")
    find.add_argument("--no-size", action="store_true", help="skip measuring folders, which can be slow")
    find.add_argument("--json", action="store_true", help="print the plan as JSON")
    args = parser.parse_args(argv)

    try:
        plan = discover(Docker(args.socket), sizes=not args.no_size)
    except DockerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(plan, indent=2) if args.json else render(plan))
    return 0


if __name__ == "__main__":
    sys.exit(main())
