import os
import tempfile
import unittest

import docker_backup as db


class FakeDocker:
    """Answers the API paths `discover` uses from a list of container descriptions."""

    def __init__(self, containers, volumes=(), changes=None, images=None, driver_status=()):
        self.containers = {c["Id"]: c for c in containers}
        self.volumes = list(volumes)
        self.changes = changes or {}
        self.images = images or {}
        self.driver_status = list(driver_status)

    def get(self, path):
        if path == "/info":
            return {"Name": "testhost", "DockerRootDir": "/var/lib/docker", "DriverStatus": self.driver_status}
        if path == "/volumes":
            return {"Volumes": self.volumes}
        if path == "/containers/json?all=1":
            return [{"Id": i} for i in self.containers]
        _, group, key, _ = path.split("/")
        if group == "images":
            return self.images.get(key, {"RepoDigests": ["x@sha256:1"]})
        if path.endswith("/changes"):
            return self.changes.get(key)
        return self.containers[key]


def bind(source, destination):
    return {"Type": "bind", "Source": source, "Destination": destination}


def volume(name, destination):
    return {
        "Type": "volume",
        "Name": name,
        "Source": f"/var/lib/docker/volumes/{name}/_data",
        "Destination": destination,
    }


def container(name, image="app", mounts=(), env=(), running=True, auto_remove=False):
    return {
        "Id": name,
        "Name": "/" + name,
        "Image": "image-" + name,
        "Config": {"Image": image, "Env": list(env), "Labels": None},
        "State": {"Running": running},
        "HostConfig": {"AutoRemove": auto_remove},
        "Mounts": list(mounts),
    }


def plan_for(*containers, **kwargs):
    plan = db.discover(FakeDocker(containers, **kwargs), sizes=False)
    return {c["name"]: c for c in plan["containers"]}, plan


class DiscoverTest(unittest.TestCase):
    def test_binds_and_volumes_are_data_but_system_mounts_are_not(self):
        found, _ = plan_for(
            container(
                "ha",
                mounts=[
                    bind("/opt/ha", "/config"),
                    volume("media", "/media"),
                    bind("/dev", "/dev"),
                    bind("/etc/localtime", "/etc/localtime"),
                    bind("/var/run/docker.sock", "/var/run/docker.sock"),
                    bind("/var/lib/docker/volumes", "/var/lib/docker/volumes"),
                    bind("/device-data", "/x"),
                ],
            )
        )
        self.assertEqual(
            [d["source"] for d in found["ha"]["data"]],
            ["/opt/ha", "/var/lib/docker/volumes/media/_data", "/device-data"],
        )
        self.assertTrue(found["ha"]["stop_for_backup"])

    def test_container_without_data_is_never_stopped(self):
        found, _ = plan_for(container("agent", mounts=[bind("/var/run/docker.sock", "/var/run/docker.sock")]))
        self.assertFalse(found["agent"]["stop_for_backup"])

    def test_database_is_dumped_without_stopping(self):
        found, _ = plan_for(
            container(
                "sql",
                "registry.example:5000/library/mariadb:lts",
                [bind("/opt/sql", "/var/lib/mysql"), bind("/opt/conf", "/etc/mysql/conf.d")],
                env=["MARIADB_ROOT_PASSWORD=hunter2"],
            )
        )
        self.assertEqual([d["method"] for d in found["sql"]["data"]], ["dump", "copy"])
        self.assertFalse(found["sql"]["stop_for_backup"])
        self.assertEqual(found["sql"]["unsure"], [])

    def test_stopped_database_is_copied(self):
        found, _ = plan_for(container("sql", "postgres:16", [volume("pg", "/var/lib/postgresql/data")], running=False))
        self.assertEqual(found["sql"]["data"][0]["method"], "copy")

    def test_database_with_unfamiliar_data_folder_is_stopped_and_flagged(self):
        found, _ = plan_for(container("sql", "linuxserver/mariadb", [bind("/opt/sql", "/config")], env=["MYSQL_ROOT_PASSWORD=x"]))
        self.assertTrue(found["sql"]["stop_for_backup"])
        self.assertIn("none of its mounts", found["sql"]["unsure"][0])

    def test_tools_named_after_databases_are_not_databases(self):
        for image in ("prom/mysqld-exporter", "phpmyadmin", "mongo-express", "postgres-backup-local:16"):
            self.assertIsNone(db.database_kind(image, []), image)

    def test_auto_remove_container_is_not_stopped(self):
        found, _ = plan_for(container("tmp", mounts=[bind("/opt/t", "/data")], auto_remove=True))
        self.assertFalse(found["tmp"]["stop_for_backup"])
        self.assertIn("--rm", found["tmp"]["unsure"][0])

    def test_overlapping_folders_are_linked_both_ways(self):
        found, _ = plan_for(
            container("a", mounts=[bind("/opt/x", "/d")]),
            container("b", mounts=[bind("/opt/x/sub", "/d")]),
            container("c", mounts=[bind("/opt/xy", "/d")]),
        )
        shared = {n: c["data"][0]["shared_with"] for n, c in found.items()}
        self.assertEqual(shared, {"a": ["b"], "b": ["a"], "c": []})

    def test_data_inside_container_is_flagged_but_scratch_is_not(self):
        changes = [
            {"Path": p, "Kind": k}
            for p, k in [
                ("/etc", 0), ("/etc/app", 1), ("/etc/app/config.toml", 1),
                ("/tmp/junk", 1), ("/usr/lib/__pycache__/m.pyc", 1),
                ("/data", 1), ("/gone", 2),
            ]
        ]
        found, _ = plan_for(container("ups", mounts=[bind("/opt/d", "/data")]), changes={"ups": changes})
        self.assertEqual(
            found["ups"]["unsure"], ["1 changed file(s) exist only inside the container: /etc/app/config.toml"]
        )

    def test_unattached_and_network_volumes_are_reported(self):
        volumes = [
            {"Name": "orphan", "Driver": "local"},
            {"Name": "nas", "Driver": "local", "Options": {"type": "nfs"}},
        ]
        found, plan = plan_for(container("a", mounts=[volume("nas", "/d")]), volumes=volumes)
        self.assertEqual(plan["unattached_volumes"], ["orphan"])
        self.assertIn("network share", found["a"]["unsure"][0])

    def test_password_never_reaches_the_output(self):
        _, plan = plan_for(container("sql", "mysql", [bind("/o", "/var/lib/mysql")], env=["MYSQL_ROOT_PASSWORD=hunter2"]))
        plan["sizes_measured"] = True
        self.assertNotIn("hunter2", repr(plan) + db.render(plan))


class ImageTest(unittest.TestCase):
    def test_built_locally(self):
        pulled = {"RepoDigests": ["a@sha256:1"]}
        self.assertTrue(db.built_locally({"RepoDigests": []}, False))
        self.assertFalse(db.built_locally(pulled, False))
        self.assertIsNone(db.built_locally(pulled, True))
        self.assertTrue(db.built_locally({**pulled, "Identity": {"Build": [{}]}}, True))
        self.assertFalse(db.built_locally({**pulled, "Identity": {"Pull": [{}]}}, True))


class MeasureTest(unittest.TestCase):
    def test_counts_hard_links_once(self):
        with tempfile.TemporaryDirectory() as folder:
            first = os.path.join(folder, "a")
            with open(first, "wb") as handle:
                handle.write(b"x" * 1000)
            os.link(first, os.path.join(folder, "b"))
            self.assertEqual(db.measure(folder), (1000, True))

    def test_missing_folder_is_unknown(self):
        self.assertEqual(db.measure("/no/such/folder"), (None, False))


if __name__ == "__main__":
    unittest.main()
