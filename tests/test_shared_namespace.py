"""Containers that join another container's network must survive its replacement.

`network_mode: "service:x"` is stored as `container:<ID of x>`. Recreating x
left those containers cut off, and after a reboot unable to start at all.
"""

import unittest
from unittest import mock

from tests.test_safety import FakeContainer, FakeDocker, SafetyTestBase


class NsContainer(FakeContainer):
    """Refuses to start when the container it joins is gone, like the daemon."""

    def __init__(self, registry, name, joins=None, key="NetworkMode", cid=None, **kw):
        super().__init__(registry, name, **kw)
        self.id = cid or ("cid-" + name).ljust(16, "0")
        self.joins, self.key = joins, key
        self.restarts = 0

    @property
    def attrs(self):
        a = super().attrs
        a["Config"]["ExposedPorts"] = {"9167/tcp": {}}
        a["Config"]["Hostname"] = "user-chosen-name"
        a["HostConfig"]["NetworkMode"] = "bridge"
        if self.joins:
            a["HostConfig"][self.key] = f"container:{self.joins}"
        return a

    def start(self, **kw):
        if self.joins and not any(self.joins in (c.id, c.name) for c in self._reg.values()):
            raise RuntimeError("joining network namespace of container: No such container")
        super().start(**kw)

    def restart(self, **_):
        self.restarts += 1
        self.start()


OLD, NEW = "a" * 64, "b" * 64


class SharedNamespaceTests(SafetyTestBase):
    def setUp(self):
        super().setUp()
        self.mod._replaced_ids.clear()
        self.mod._update_running.clear()
        self.created = []

    def docker(self, *, joins=OLD, key="NetworkMode", dep_running=True, new_starts=True,
               dep_new_starts=True):
        d = FakeDocker(self.mod)

        def add(name, **kw):
            d.registry[name] = NsContainer(d.registry, name, **kw)
            return d.registry[name]

        self.web = add("web", cid=OLD, image_id="sha256:old")
        self.dep = add("sidecar", joins=joins, key=key,
                       status="running" if dep_running else "exited")

        def create(**kw):
            name = kw["name"]
            self.created.append(kw)
            ref = kw["host_config"].get(key, "") if name == "sidecar" else ""
            if name == "web":
                cid, fails = NEW, not new_starts
                joined = None
            else:
                cid, fails = "cid-sidecar-new0", not dep_new_starts
                joined = ref.removeprefix("container:") or None
            add(name, cid=cid, start_fails=fails, joins=joined, key=key, status="created",
                image_id="sha256:new")
            return {"Id": cid}

        def host_config(**kw):
            return {"NetworkMode": kw["network_mode"], "PidMode": kw["pid_mode"],
                    "IpcMode": kw["ipc_mode"]}

        d.api.create_container.side_effect = create
        d.api.create_host_config.side_effect = host_config
        d.api.start = lambda cid: d.by_id(cid).start()
        d.api.pull.return_value = iter([{"status": "Status: Downloaded newer image"}])
        d.images.get = lambda ref: mock.Mock(id="sha256:new", attrs={"RootFS": {"Layers": ["x"]}})
        return d

    def update(self, d):
        self._run(self.mod.apply_update, d, "web")

    def log(self):
        return "\n".join(self._logs())

    def test_dependent_is_recreated_against_the_new_container(self):
        d = self.docker()
        self.update(d)
        dep = d.registry["sidecar"]
        self.assertIsNot(dep, self.dep, self.log())
        self.assertEqual(dep.joins, NEW)
        self.assertEqual(dep.status, "running")
        self.assertTrue(self.dep.removed)
        self.assertNotIn("sidecar_rollingback", d.registry)
        self.assertEqual(self.state.get("pending_operations", {}), {})
        self.assertIn("share(s) this container's network", self.log())

    def test_dependent_is_created_without_hostname_or_ports(self):
        self.update(self.docker())
        kw = next(k for k in self.created if k["name"] == "sidecar")
        self.assertEqual(kw["hostname"], "")
        self.assertIsNone(kw["ports"])

    def test_pid_and_ipc_sharing_are_followed_too(self):
        for key in ("PidMode", "IpcMode"):
            with self.subTest(key):
                self.setUp()
                d = self.docker(key=key)
                self.update(d)
                self.assertEqual(d.registry["sidecar"].joins, NEW, self.log())

    def test_reference_by_name_only_needs_a_restart(self):
        d = self.docker(joins="web")
        self.update(d)
        self.assertIs(d.registry["sidecar"], self.dep)
        self.assertEqual(self.dep.restarts, 1, self.log())

    def test_stopped_dependent_is_recreated_but_left_stopped(self):
        d = self.docker(dep_running=False)
        self.update(d)
        dep = d.registry["sidecar"]
        self.assertEqual(dep.joins, NEW, self.log())
        self.assertEqual(dep.start_calls, 0)

    def test_failed_dependent_keeps_the_original_and_says_what_to_do(self):
        d = self.docker(dep_new_starts=False)
        self.update(d)
        self.assertIs(d.registry["sidecar"], self.dep)
        self.assertEqual(self.state.get("pending_operations", {}), {})
        self.assertIn("WARNING: 'sidecar'", self.log())
        self.assertIn("--force-recreate", self.log())
        self.assertIn("SUCCESS: web updated", self.log())

    def test_failed_update_restarts_the_dependent_it_left_stranded(self):
        d = self.docker(new_starts=False)
        self.update(d)
        self.assertIs(d.registry["web"], self.web)
        self.assertIs(d.registry["sidecar"], self.dep)
        self.assertEqual(self.dep.restarts, 1, self.log())

    def test_unrelated_containers_are_left_alone(self):
        d = self.docker(joins="c" * 64)
        self.update(d)
        self.assertIs(d.registry["sidecar"], self.dep)
        self.assertEqual((self.dep.restarts, self.dep.stop_calls), (0, 0))

    def test_waits_for_a_dependent_that_is_mid_update(self):
        d = self.docker()
        self.web.id = NEW      # already replaced
        self.mod._update_running.add("sidecar")
        waits = []

        def release(_):
            waits.append(1)
            self.mod._update_running.discard("sidecar")

        with mock.patch.object(self.mod, "_container_is_up", return_value=(True, True, "up")):
            with mock.patch.object(self.mod, "load_state", side_effect=lambda: self.state), \
                 mock.patch.object(self.mod, "save_state"), \
                 mock.patch.object(self.mod.time, "sleep", side_effect=release):
                self.mod._rejoin_dependents(d, "local", "web", {"sidecar": (True, {})},
                                            OLD, NEW, lambda line: None)
        self.assertTrue(waits)
        self.assertEqual(d.registry["sidecar"].joins, NEW)

    def test_an_update_in_flight_follows_the_replacement(self):
        self.mod._replaced_ids[OLD] = NEW
        out = self.mod._remap_namespaces({"NetworkMode": f"container:{OLD}", "PidMode": ""})
        self.assertEqual(out["NetworkMode"], f"container:{NEW}")


    def test_moved_tag_is_not_upgraded_as_a_side_effect(self):
        d = self.docker()
        d.images.get = lambda ref: mock.Mock(
            id="sha256:new", attrs={"RootFS": {"Layers": [ref]}})
        self.update(d)
        self.assertIs(d.registry["sidecar"], self.dep)
        self.assertIn("would also upgrade it", self.log())

    def test_a_chain_is_followed(self):
        d = self.docker()
        third = NsContainer(d.registry, "third", joins="sidecar", key="NetworkMode")
        d.registry["third"] = third
        self.update(d)
        self.assertEqual(third.restarts, 1, self.log())

    def test_a_chain_stopped_by_the_update_is_started_again(self):
        d = self.docker(key="PidMode")
        third = NsContainer(d.registry, "third", joins="sidecar", key="PidMode")
        d.registry["third"] = third
        stop = self.web.stop

        def stop_everything(**kw):   # a PID namespace dies with its first process
            self.dep.status = third.status = "exited"
            stop(**kw)

        self.web.stop = stop_everything
        self.update(d)
        self.assertEqual(third.status, "running", self.log())

    def test_docker_updater_itself_is_never_restarted(self):
        d = self.docker(joins="web")
        with mock.patch.object(self.mod, "_OWN_CONTAINER_ID", self.dep.id):
            self.update(d)
        self.assertEqual(self.dep.restarts, 0)
        self.assertIn("docker-updater itself", self.log())

    def test_replacement_is_remembered_with_no_dependents_found(self):
        self.mod._rejoin_dependents(None, "local", "web", {}, OLD, NEW, lambda line: None)
        self.assertEqual(self.mod._replaced_ids[OLD], NEW)

    def test_anonymous_volumes_are_carried_over(self):
        attrs = {"HostConfig": {"Binds": ["/srv:/srv"], "Mounts": [{"Target": "/named"}]},
                 "Mounts": [{"Type": "volume", "Name": "f00d", "Destination": "/data", "RW": True},
                            {"Type": "volume", "Name": "named", "Destination": "/named"},
                            {"Type": "bind", "Source": "/srv", "Destination": "/srv"}]}
        self.assertEqual(self.mod._anonymous_volume_binds(attrs), ["f00d:/data"])


class SharedNamespaceRollbackTests(SafetyTestBase):
    def setUp(self):
        super().setUp()
        self.mod._replaced_ids.clear()
        self.mod._update_running.clear()

    def test_rollback_refuses_a_backup_whose_shared_container_is_gone(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = NsContainer(d.registry, "web_old", joins="d" * 64, status="exited")
        d.registry["web_old"] = backup
        self.state["rollbacks"] = {"web": {"container_id": backup.id}}
        self._run(self.mod.apply_rollback, d, "web")
        self.assertEqual((live.status, live.stop_calls), ("running", 0))
        self.assertIn("shared container is gone", "\n".join(self._logs()))

    def test_rollback_repoints_dependents_at_the_restored_container(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = d.new("web_old", status="exited")
        self.state["rollbacks"] = {"web": {"container_id": backup.id}}
        with mock.patch.object(self.mod, "_namespace_dependents",
                               return_value={"sidecar": (True, {})}), \
             mock.patch.object(self.mod, "_rejoin_dependents") as rejoin:
            self._run(self.mod.apply_rollback, d, "web")
        self.assertEqual(rejoin.call_args.args[2:6],
                         ("web", {"sidecar": (True, {})}, live.id, backup.id))


if __name__ == "__main__":
    unittest.main()
