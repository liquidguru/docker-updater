"""`--rm` containers: Docker deletes them on stop, so they are never stopped, and
a container that vanishes mid-update leaves an accurate message and no record."""
from unittest import mock

from tests.test_compose_backup import Stack
from tests.test_safety import FakeContainer, FakeDocker, SafetyTestBase


class RmContainer(FakeContainer):
    @property
    def attrs(self):
        attrs = super().attrs
        attrs["HostConfig"]["AutoRemove"] = True
        return attrs


class AutoRemoveTests(SafetyTestBase):
    def setUp(self):
        super().setUp()
        self.stack = Stack(self.mod, labels={})
        self.live = self.stack.original
        self.d = self.stack.d

    def text(self):
        return "\n".join(self._logs())

    def rm(self, name, **kw):
        c = RmContainer(self.d.registry, name, **kw)
        self.d.registry[name] = c
        return c

    def assert_refused(self, live):
        self.assertEqual(live.stop_calls, 0)
        self.assertIs(self.d.registry["web"], live)
        self.assertFalse(self.stack.creations)
        self.assertFalse(self.state.get("pending_operations"))
        self.assertIn("--rm", self.text())

    def test_update_never_stops_or_pulls_an_auto_remove_container(self):
        live = self.rm("web")
        self._run(self.mod.apply_update, self.d, "web")
        self.assert_refused(live)
        self.assertFalse(self.stack.pulled)
        self.assertIn("--rm", self.state["history"][0]["status"])

    def test_rollback_never_stops_an_auto_remove_container(self):
        live = self.rm("web")
        backup = self.d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": backup.id}
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assert_refused(live)
        self.assertEqual(backup.status, "exited")

    def vanish_on_stop(self):
        def stop(**_):
            self.d.registry.pop("web", None)

        def gone(*_a, **_k):
            raise self.mod.docker.errors.NotFound("no such container")

        self.live.stop = stop
        self.live.rename = gone
        self.live.start = gone

    def assert_reported_gone(self):
        self.assertIn("no longer exists", self.text())
        self.assertIn("sha256:old", self.text())
        self.assertNotIn("Check 'web_old'", self.text())
        self.assertNotIn("Manual intervention", self.text())
        self.assertFalse(self.state.get("pending_operations"))

    def test_container_deleted_during_the_update_is_reported_and_forgotten(self):
        self.vanish_on_stop()
        self._run(self.mod.apply_update, self.d, "web")
        self.assert_reported_gone()

    def test_earlier_backup_returns_to_its_name_when_the_container_vanishes(self):
        prior = self.d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": prior.id, "expires_at": "2999"}
        self.vanish_on_stop()
        self._run(self.mod.apply_update, self.d, "web")
        self.assert_reported_gone()
        self.assertIs(self.d.registry["web_old"], prior)

    def test_marked_for_removal_is_treated_as_gone(self):
        def refuse(*_a, **_k):
            raise RuntimeError("container is marked for removal and cannot be updated")

        self.d.api.update_container = refuse
        self.live.start = refuse
        self._run(self.mod.apply_update, self.d, "web")
        self.assert_reported_gone()

    def stale_record(self, **extra):
        self.state["pending_operations"] = {"web": {
            "id": "cid-deleted", "park": "web_old", "policy": {"Name": "no"},
            "running": True, "operation": "x", "prior": None, **extra}}

    def recover(self):
        with mock.patch.object(self.mod.docker, "from_env", return_value=self.d):
            self._run(self.mod.recover_interrupted_operations, self.d)

    def test_record_for_a_deleted_container_is_cleared_when_it_was_recreated(self):
        self.stale_record()
        self.recover()
        self.assertFalse(self.state["pending_operations"])
        self.assertIs(self.d.registry["web"], self.live)
        self.assertEqual(self.live.stop_calls, 0)

    def test_record_for_a_deleted_container_is_cleared_when_nothing_replaced_it(self):
        self.d.registry.pop("web")
        prior = self.d.new("web_0123456789abcdef_old", status="exited")
        self.stale_record(previous_id=prior.id, previous_name=prior.name)
        self.recover()
        self.assertFalse(self.state["pending_operations"])
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertEqual(prior.status, "exited")

    def test_scan_flags_auto_remove_containers(self):
        d = FakeDocker(self.mod)
        d.registry["web"] = RmContainer(d.registry, "web")
        d.new("kept")
        with mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "get_local_digest", return_value="sha256:x"), \
             mock.patch.object(self.mod, "get_remote_digest", return_value="sha256:x"):
            available = self.mod._scan_host(d, "local")
        self.assertTrue(available["web"]["auto_remove"])
        self.assertFalse(available["kept"]["auto_remove"])
