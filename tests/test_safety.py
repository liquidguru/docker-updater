"""Safety tests for the destructive paths.

The fake Docker client is deliberately *stateful*: it keeps a registry keyed by
container name that rename/remove actually mutate, and it refuses a rename onto
a name that is already taken (as real Docker does). A fake built from a fixed
dict lets a rollback test pass while asserting against a container that no
longer holds that name, which hides exactly the bugs these tests exist to catch.
"""

import threading
import unittest
from unittest import mock

from tests.app_loader import load_app_module


class FakeContainer:
    def __init__(self, registry, name, image="img:latest", image_id="sha256:aaa",
                 status="running", health=None, start_fails=False,
                 rename_fails=False, exit_code=0):
        self._reg = registry
        self.name = name
        self.id = "cid-" + name
        self.status = status
        self.image = mock.Mock(id=image_id)
        self._image_name = image
        self.health = health
        self.start_fails = start_fails
        self.rename_fails = rename_fails
        self.exit_code = exit_code
        self.restart_policy = {"Name": "unless-stopped"}
        self.labels = {}
        self.removed = False
        self.start_calls = 0
        self.stop_calls = 0
        self.rename_calls = []

    @property
    def attrs(self):
        state = {"Status": self.status, "ExitCode": self.exit_code}
        if self.health:
            state["Health"] = {"Status": self.health}
        return {
            "Config": {"Image": self._image_name, "Hostname": "abc123456789", "Env": []},
            "HostConfig": {"RestartPolicy": self.restart_policy, "Binds": []},
            "NetworkSettings": {"Networks": {}},
            "Image": self.image.id,
            "State": state,
        }

    def rename(self, new_name):
        self.rename_calls.append(new_name)
        if self.rename_fails:
            raise RuntimeError("simulated rename failure")
        if new_name in self._reg and self._reg[new_name] is not self:
            raise RuntimeError(f"conflict: name {new_name} already in use")
        self._reg.pop(self.name, None)
        self.name = new_name
        self._reg[new_name] = self

    def remove(self, **_):
        self.removed = True
        self._reg.pop(self.name, None)

    def stop(self, **_):
        self.stop_calls += 1
        self.status = "exited"

    def start(self, **_):
        self.start_calls += 1
        if self.start_fails:
            raise RuntimeError("simulated start failure")
        self.status = "running"


class FakeDocker:
    """Minimal stateful stand-in for a docker client."""

    def __init__(self, mod, missing_images=()):
        self.mod = mod
        self.registry = {}
        self.missing_images = set(missing_images)
        self.containers = mock.Mock()
        self.containers.get = self._get
        self.containers.list = self._list
        self.images = mock.Mock()
        self.images.get = self._image_get
        self.api = mock.Mock()
        self.api.update_container = self._update_container

    def new(self, name, **kw):
        c = FakeContainer(self.registry, name, **kw)
        self.registry[name] = c
        return c

    def by_id(self, cid):
        return next((c for c in self.registry.values() if c.id == cid), None)

    def ping(self):
        return True

    def _update_container(self, cid, restart_policy=None, **_):
        c = self.by_id(cid)
        if c is not None and restart_policy is not None:
            c.restart_policy = restart_policy
        return {}

    def _get(self, name):
        if name in self.registry:
            return self.registry[name]
        found = self.by_id(name)      # Docker accepts an ID as well as a name
        if found is not None:
            return found
        raise self.mod.docker.errors.NotFound(f"no such container: {name}")

    def _list(self, **_):
        return list(self.registry.values())

    def _image_get(self, ref):
        if ref in self.missing_images:
            raise self.mod.docker.errors.ImageNotFound(f"no such image: {ref}")
        return mock.Mock(id=ref)


class SafetyTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_app_module()

    def setUp(self):
        self.mod._update_running.discard("web")
        self.mod._update_logs.pop("web", None)
        self.state = {"rollbacks": {}, "history": [], "available": {},
                      "backup_hours": 24, "backup_enabled": False}

    def tearDown(self):
        self.mod._update_running.discard("web")

    def _run(self, fn, client, *args, **kwargs):
        mod = self.mod
        patches = [
            mock.patch.object(mod, "get_docker_client", return_value=client),
            mock.patch.object(mod, "load_state", side_effect=lambda: self.state),
            mock.patch.object(mod, "save_state",
                              side_effect=lambda s: setattr(self, "state", s)),
            mock.patch.object(mod, "_persist_log"),
            mock.patch.object(mod.time, "sleep"),
        ]
        for p in patches:
            p.start()
        try:
            fn(*args, **kwargs)
        finally:
            for p in reversed(patches):
                p.stop()

    def _logs(self):
        return self.mod._update_logs.get("web", [])


class RollbackPreflightTests(SafetyTestBase):
    """Never damage the live container before a usable backup is proven."""

    def test_missing_backup_leaves_live_container_running(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertEqual(live.status, "running")
        self.assertEqual(live.stop_calls, 0, "live container stopped with no backup")
        self.assertFalse(live.removed)
        self.assertIs(d.registry.get("web"), live, "live container lost its name")

    def test_backup_with_missing_image_leaves_live_container_running(self):
        d = FakeDocker(self.mod, missing_images={"sha256:bbb"})
        live = d.new("web")
        d.new("web_old", image_id="sha256:bbb", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertEqual(live.status, "running")
        self.assertEqual(live.stop_calls, 0)
        self.assertIs(d.registry.get("web"), live)


class RollbackCutoverTests(SafetyTestBase):
    """Compensation must leave something serving, and the outgoing container
    must survive until the replacement is actually proven."""

    def test_successful_rollback_promotes_backup_and_removes_outgoing(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertIs(d.registry.get("web"), backup, "backup was not promoted")
        self.assertEqual(backup.status, "running")
        self.assertTrue(live.removed, "outgoing container should be cleaned up once up")
        self.assertNotIn("web_rollingback", d.registry, "parked container left behind")

    def test_backup_that_will_not_start_restores_the_outgoing_container(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = d.new("web_old", status="exited", start_fails=True)
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertIs(d.registry.get("web"), live,
                      "outgoing container must be serving under its own name again")
        self.assertEqual(live.status, "running", "outgoing container left stopped")
        self.assertFalse(live.removed)
        self.assertIs(d.registry.get("web_old"), backup, "backup should be demoted back")

    def test_crash_looping_backup_is_rejected(self):
        """`restarting` used to read as success, which then destroyed the
        known-good container."""
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = d.new("web_old", status="exited")
        real_start = backup.start

        def start_then_flap(**kw):
            real_start(**kw)
            backup.status = "restarting"

        backup.start = start_then_flap
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertIs(d.registry.get("web"), live,
                      "a crash-looping backup must not keep the name")
        self.assertFalse(live.removed, "known-good container destroyed for a crash loop")
        self.assertEqual(live.status, "running")

    def test_failed_backup_is_stopped_before_being_demoted(self):
        """It still owns its published ports while running, so the container we
        restore would fail to bind if we only renamed it."""
        d = FakeDocker(self.mod)
        d.new("web")
        backup = d.new("web_old", status="exited")
        real_start = backup.start

        def start_then_flap(**kw):
            real_start(**kw)
            backup.status = "restarting"

        backup.start = start_then_flap
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertGreaterEqual(backup.stop_calls, 1,
                                "failed backup must be stopped before demotion")

    def test_demoted_backup_restart_policy_is_reset_to_no(self):
        """Otherwise a reboot could start it alongside the live container."""
        d = FakeDocker(self.mod)
        d.new("web")
        backup = d.new("web_old", status="exited", start_fails=True)
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertEqual(backup.restart_policy, {"Name": "no"})

    def test_failed_promotion_restarts_the_outgoing_container(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        d.new("web_old", status="exited", rename_fails=True)
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertIs(d.registry.get("web"), live)
        self.assertEqual(live.status, "running",
                         "outgoing container left stopped after a failed promotion")

    def test_unproven_health_keeps_outgoing_container_as_tracked_backup(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        backup = d.new("web_old", status="exited", health="starting")
        self.state["rollbacks"]["web"] = {"container_id": "cid-web_old"}
        self._run(self.mod.apply_rollback, d, "web", "local", reserved=True)
        self.assertIs(d.registry.get("web"), backup)
        self.assertFalse(live.removed, "fallback destroyed despite unproven health")
        self.assertIs(d.registry.get("web_old"), live, "fallback should be kept as _old")
        self.assertEqual(live.restart_policy, {"Name": "no"})
        self.assertIn("web", self.state.get("rollbacks", {}),
                      "kept backup must be tracked so it is shown and later expired")


class RollbackRecoveryTests(SafetyTestBase):
    """A crash mid-rollback leaves a parked container a '_old' scan can't see."""

    def _recover(self, d):
        with mock.patch.object(self.mod.docker, "from_env", return_value=d), \
             mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "save_state"), \
             mock.patch.object(self.mod.time, "sleep"):
            self.mod.recover_interrupted_operations()

    def test_parked_container_is_restored_when_nothing_serves_the_name(self):
        d = FakeDocker(self.mod)
        parked = d.new("web_rollingback", status="exited")
        self.state["pending_operations"] = {"web": {"id": parked.id, "park": parked.name,
                                                    "running": True, "policy": parked.restart_policy}}
        self._recover(d)
        self.assertIs(d.registry.get("web"), parked,
                      "nothing was restored to the service name")
        self.assertEqual(parked.status, "running")

    def test_parked_container_is_left_alone_when_the_name_is_taken(self):
        """Never fight a container that already holds the name. Asserting that
        no rename was even *attempted* proves the explicit guard ran, rather
        than just proving Docker rejects a collision."""
        d = FakeDocker(self.mod)
        serving = d.new("web", status="running")
        parked = d.new("web_rollingback", status="exited")
        self._recover(d)
        self.assertIs(d.registry.get("web"), serving)
        self.assertIs(d.registry.get("web_rollingback"), parked)
        self.assertEqual(parked.start_calls, 0)
        self.assertEqual(parked.rename_calls, [],
                         "recovery should not even attempt the rename when the "
                         "name is taken")


class PullErrorTests(SafetyTestBase):
    """A streamed pull error must abort before anything is touched."""

    def test_streamed_pull_error_aborts_before_container_change(self):
        d = FakeDocker(self.mod)
        live = d.new("web")
        d.api.pull.return_value = iter([
            {"status": "Pulling from library/web"},
            {"error": "unauthorized: authentication required"},
        ])
        self._run(self.mod.apply_update, d, "web", "local", reserved=True)
        self.assertEqual(live.stop_calls, 0, "container stopped after a failed pull")
        self.assertFalse(live.removed)
        self.assertIs(d.registry.get("web"), live)
        self.assertTrue(any("Pull failed" in l for l in self._logs()),
                        f"expected an explicit pull-failure message: {self._logs()}")


class UpdateHealthTests(SafetyTestBase):
    """The same weak check existed on the update path: a crash-looping
    replacement counted as success and the old container was removed."""

    def _prepare(self, new_status="running", new_health=None):
        d = FakeDocker(self.mod)
        old = d.new("web", image_id="sha256:old")
        d.images.get = lambda ref: mock.Mock(id="sha256:new")
        d.api.pull.return_value = iter([{"status": "Status: Downloaded newer image for web"}])
        d.api.create_host_config.return_value = {}
        d.api.create_container.return_value = {"Id": "cid-new"}
        d.api.create_networking_config.return_value = {}
        d.api.create_endpoint_config.return_value = {}

        def _start(_id):
            old.rename("web_old")
            d.new("web", image_id="sha256:new", status=new_status, health=new_health).id = _id

        d.api.start.side_effect = _start
        return d, old

    def test_crash_looping_replacement_is_replaced_by_the_old_container(self):
        """Not just 'the old one survived' — it must actually be serving again,
        and the crash-looping replacement must no longer hold the name."""
        d, old = self._prepare(new_status="restarting")
        self._run(self.mod.apply_update, d, "web", "local", reserved=True)
        self.assertFalse(old.removed,
                         "known-good container removed for a crash-looping replacement")
        self.assertIs(d.registry.get("web"), old,
                      "the old container should be back in service under its own name")
        self.assertEqual(old.status, "running", "the old container was left stopped")

    def test_unproven_health_keeps_the_old_container_as_a_tracked_backup(self):
        d, old = self._prepare(new_status="running", new_health="starting")
        self._run(self.mod.apply_update, d, "web", "local", reserved=True)
        self.assertFalse(old.removed, "fallback removed despite unproven health")
        self.assertIn("web", self.state.get("rollbacks", {}),
                      "kept backup must be tracked so it is shown and later expired")

    def test_healthy_replacement_removes_the_old_container_when_retention_is_off(self):
        d, old = self._prepare(new_status="running", new_health="healthy")
        self._run(self.mod.apply_update, d, "web", "local", reserved=True)
        self.assertTrue(old.removed,
                        "a proven-healthy update with retention off should clean up")


class ContainerIsUpTests(SafetyTestBase):
    def _check(self, **kw):
        d = FakeDocker(self.mod)
        d.new("web", **kw)
        with mock.patch.object(self.mod.time, "sleep"):
            return self.mod._container_is_up(d, "web", checks=2, interval=0)

    def test_restarting_is_a_failure(self):
        ok, health_ok, why = self._check(status="restarting")
        self.assertFalse(ok)
        self.assertIn("restarting", why)

    def test_exited_is_a_failure(self):
        ok, _, _ = self._check(status="exited", exit_code=1)
        self.assertFalse(ok)

    def test_unhealthy_is_a_failure(self):
        ok, _, why = self._check(status="running", health="unhealthy")
        self.assertFalse(ok)
        self.assertIn("unhealthy", why)

    def test_healthy_is_confirmed(self):
        ok, health_ok, _ = self._check(status="running", health="healthy")
        self.assertTrue(ok)
        self.assertTrue(health_ok)

    def test_running_without_a_healthcheck_is_confirmed(self):
        ok, health_ok, _ = self._check(status="running")
        self.assertTrue(ok)
        self.assertTrue(health_ok)

    def test_still_starting_is_up_but_unconfirmed(self):
        ok, health_ok, _ = self._check(status="running", health="starting")
        self.assertTrue(ok, "a container whose healthcheck is starting is serving")
        self.assertFalse(health_ok, "must not count as proven")

    def test_missing_container_is_a_failure(self):
        d = FakeDocker(self.mod)
        ok, _, _ = self.mod._container_is_up(d, "web", checks=1)
        self.assertFalse(ok)

    def test_a_container_that_dies_between_checks_is_caught(self):
        d = FakeDocker(self.mod)
        c = d.new("web", status="running")
        calls = {"n": 0}
        original = d._get

        def flaky(name):
            calls["n"] += 1
            if calls["n"] > 1:
                c.status = "exited"
            return original(name)

        d.containers.get = flaky
        with mock.patch.object(self.mod.time, "sleep"):
            ok, _, _ = self.mod._container_is_up(d, "web", checks=3, interval=0)
        self.assertFalse(ok, "a container that exits after the first check must fail")


class OperationReservationTests(SafetyTestBase):
    """The claim must be atomic with the check."""

    def test_second_reservation_is_refused(self):
        self.assertIsNotNone(self.mod._reserve_operation("web", "local"))
        self.assertIsNone(self.mod._reserve_operation("web", "local"))

    def test_concurrent_reservations_yield_exactly_one_winner(self):
        winners = []
        barrier = threading.Barrier(12)

        def contend():
            barrier.wait()
            if self.mod._reserve_operation("web", "local") is not None:
                winners.append(1)

        threads = [threading.Thread(target=contend) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(winners), 1, f"expected one winner, got {len(winners)}")

    def test_release_allows_a_later_operation(self):
        key = self.mod._reserve_operation("web", "local")
        self.mod._release_operation(key)
        self.assertIsNotNone(self.mod._reserve_operation("web", "local"))


class SelfUpdateBackupReservationTests(SafetyTestBase):
    """The replacement updater must see the fallback identity before verification."""

    def test_reservation_records_the_fallback_before_startup(self):
        d = FakeDocker(self.mod)
        d.new("web", status="running")          # the replacement, already up
        backup = d.new("web_old", status="exited")
        self.state["backup_enabled"] = False    # the dangerous configuration

        # What the helper now does before starting the replacement.
        with mock.patch.object(self.mod.os.path, "exists", return_value=True), \
             mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "save_state",
                               side_effect=lambda s: setattr(self, "state", s)):
            self.mod._helper_reserve_backup("web", 24, {"Name": "unless-stopped"}, backup.id)
        self.assertIn("web", self.state.get("rollbacks", {}),
                      "helper should reserve the backup before starting the replacement")

        self.assertEqual(self.state["rollbacks"]["web"]["container_id"], backup.id)
        # Now the replacement boots and runs recovery.
        with mock.patch.object(self.mod.docker, "from_env", return_value=d), \
             mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "save_state"), \
             mock.patch.object(self.mod.time, "sleep"):
            self.mod.recover_interrupted_operations()

        self.assertFalse(backup.removed,
                         "startup recovery deleted the fallback mid-verification")
        self.assertIn("web_old", d.registry)

    def test_unreserved_names_are_not_removed(self):

        d = FakeDocker(self.mod)
        d.new("web", status="running")
        backup = d.new("web_old", status="exited")
        self.state["backup_enabled"] = False
        self.state["rollbacks"] = {}            # no reservation
        with mock.patch.object(self.mod.docker, "from_env", return_value=d), \
             mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "save_state"), \
             mock.patch.object(self.mod.time, "sleep"):
            self.mod.recover_interrupted_operations()
        self.assertFalse(backup.removed)


class SshConfigSetupTests(SafetyTestBase):
    """`~/.ssh` is commonly bind-mounted to supply keys and Host entries.
    Writing to it unconditionally crashed startup on a read-only mount and
    destroyed the operator's config on a read-write one (issue #22)."""

    def _run(self, home, data_dir):
        mod = self.mod
        # USERPROFILE as well as HOME: ntpath.expanduser() checks USERPROFILE
        # first and ignores HOME entirely, so patching only HOME left these
        # tests pointing at the developer's real ~/.ssh on Windows — failing
        # there, and on a machine with no ~/.ssh/config actually writing one.
        env = {"HOME": home, "USERPROFILE": home}
        with mock.patch.object(mod, "DATA_DIR", data_dir), \
             mock.patch.dict(mod.os.environ, env):
            mod._setup_ssh_config()

    def test_read_only_ssh_dir_does_not_raise(self):
        """This crashed the container before it served anything."""
        import tempfile, os as _os
        with tempfile.TemporaryDirectory() as tmp:
            home, data = _os.path.join(tmp, "home"), _os.path.join(tmp, "data")
            _os.makedirs(_os.path.join(home, ".ssh"))
            _os.makedirs(data)
            _os.chmod(_os.path.join(home, ".ssh"), 0o500)  # read+execute only
            try:
                self._run(home, data)  # must not raise
            finally:
                _os.chmod(_os.path.join(home, ".ssh"), 0o700)

    def test_existing_config_is_never_overwritten(self):
        import tempfile, os as _os
        with tempfile.TemporaryDirectory() as tmp:
            home, data = _os.path.join(tmp, "home"), _os.path.join(tmp, "data")
            ssh = _os.path.join(home, ".ssh")
            _os.makedirs(ssh); _os.makedirs(data)
            original = "Host myserver\n    HostName 10.0.0.5\n    User admin\n"
            cfg = _os.path.join(ssh, "config")
            with open(cfg, "w") as f:
                f.write(original)
            self._run(home, data)
            with open(cfg) as f:
                self.assertEqual(f.read(), original,
                                 "the operator's SSH config was modified")

    def test_config_is_written_when_absent(self):
        """The default case — no mount — must still get persistent known_hosts."""
        import tempfile, os as _os
        with tempfile.TemporaryDirectory() as tmp:
            home, data = _os.path.join(tmp, "home"), _os.path.join(tmp, "data")
            _os.makedirs(data)
            self._run(home, data)
            with open(_os.path.join(home, ".ssh", "config")) as f:
                written = f.read()
            self.assertIn("UserKnownHostsFile", written)
            self.assertIn(data, written)

    def test_known_hosts_is_created_on_the_data_volume(self):
        import tempfile, os as _os
        with tempfile.TemporaryDirectory() as tmp:
            home, data = _os.path.join(tmp, "home"), _os.path.join(tmp, "data")
            _os.makedirs(data)
            self._run(home, data)
            self.assertTrue(_os.path.exists(_os.path.join(data, "known_hosts")))


class DeferredNotificationTests(SafetyTestBase):
    """Deferring a container must stop it being notified about, not just move
    it to another tab (issue #20)."""

    def _check(self, available, deferred, hosts=()):
        """Run check_for_updates and return the notification body it built."""
        mod = self.mod
        self.state = {"available": {}, "deferred": deferred, "history": [],
                      "rollbacks": {}, "backup_hours": 24}
        sent = {}

        def fake_notify(title, body, **kw):
            sent["title"], sent["body"] = title, body

        with mock.patch.object(mod.docker, "from_env", return_value=mock.Mock()), \
             mock.patch.object(mod, "_scan_host", return_value=available), \
             mock.patch.object(mod, "load_state", side_effect=lambda: self.state), \
             mock.patch.object(mod, "save_state",
                               side_effect=lambda s: setattr(self, "state", s)), \
             mock.patch.object(mod, "load_hosts", return_value=list(hosts)), \
             mock.patch.object(mod, "send_notification", side_effect=fake_notify), \
             mock.patch.object(mod, "_rate_limit_seen", {}):
            mod.check_for_updates(notify=True)
        return sent

    @staticmethod
    def _day(offset):
        import datetime as _dt
        return (_dt.date.today() + _dt.timedelta(days=offset)).isoformat()

    def test_actively_deferred_container_is_not_notified(self):
        sent = self._check(
            available={"web": {"has_update": True}, "db": {"has_update": True}},
            deferred={"web": {"until": self._day(7)}},
        )
        self.assertIn("db", sent.get("body", ""))
        self.assertNotIn("web", sent.get("body", ""),
                         "a deferred container was still reported")

    def test_expired_deferral_is_notified_again(self):
        sent = self._check(
            available={"web": {"has_update": True}},
            deferred={"web": {"until": self._day(-1)}},
        )
        self.assertIn("web", sent.get("body", ""),
                      "an expired deferral should stop suppressing the container")

    def test_deferral_expiring_today_is_notified(self):
        """The UI treats `until <= today` as expired; the notification path must
        use the same boundary or the two disagree for a day."""
        sent = self._check(
            available={"web": {"has_update": True}},
            deferred={"web": {"until": self._day(0)}},
        )
        self.assertIn("web", sent.get("body", ""))

    def test_notification_reports_how_many_are_deferred(self):
        """Otherwise a shorter notification looks like updates went missing, and
        something deferred long ago becomes invisible."""
        sent = self._check(
            available={"web": {"has_update": True}, "db": {"has_update": True},
                       "cache": {"has_update": True}},
            deferred={"web": {"until": self._day(7)}, "cache": {"until": self._day(90)}},
        )
        self.assertIn("db", sent.get("body", ""))
        self.assertIn("2", sent.get("body", ""),
                      f"should say how many are held back: {sent.get('body')!r}")

    def test_no_deferred_note_when_nothing_is_deferred(self):
        sent = self._check(available={"db": {"has_update": True}}, deferred={})
        self.assertNotIn("deferred", sent.get("body", "").lower(),
                         "shouldn't mention deferrals when there are none")

    def test_no_notification_when_every_update_is_deferred(self):
        sent = self._check(
            available={"web": {"has_update": True}},
            deferred={"web": {"until": self._day(30)}},
        )
        self.assertEqual(sent, {}, "should stay silent rather than send an empty list")

    def test_containers_without_updates_are_unaffected(self):
        sent = self._check(
            available={"web": {"has_update": False}, "db": {"has_update": True}},
            deferred={},
        )
        self.assertIn("db", sent.get("body", ""))
        self.assertNotIn("web", sent.get("body", ""))


class BackupSweepTests(SafetyTestBase):
    """Kept backups must be retired on every host, and a backup kept only
    because a healthcheck hadn't passed yet must not outlive that (issue #28)."""

    PAST, FUTURE = "2000-01-01T00:00:00Z", "2999-01-01T00:00:00Z"

    def _sweep(self, d, rollbacks, host_id="local"):
        return self.mod._sweep_backups(d, rollbacks, host_id, False, log=lambda *_: None)

    def test_expired_backup_is_removed(self):
        d = FakeDocker(self.mod)
        d.new("web")
        old = d.new("web_old", status="exited")
        drop = self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.PAST, "reason": "retention"}})
        self.assertEqual(drop, ["web"])
        self.assertTrue(old.removed)

    def test_entry_whose_backup_is_already_gone_is_purged(self):
        d = FakeDocker(self.mod)
        d.new("web")
        drop = self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE}})
        self.assertEqual(drop, ["web"])

    def test_health_hold_is_released_once_the_replacement_is_healthy(self):
        """The heart of #28: retention off, healthcheck merely slow to pass."""
        d = FakeDocker(self.mod)
        d.new("web", health="healthy")
        old = d.new("web_old", status="exited")
        drop = self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE, "reason": "health"}})
        self.assertEqual(drop, ["web"])
        self.assertTrue(old.removed, "backup kept although the replacement is healthy")

    def test_health_hold_survives_while_the_healthcheck_is_still_starting(self):
        d = FakeDocker(self.mod)
        d.new("web", health="starting")
        old = d.new("web_old", status="exited")
        self.assertEqual(self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE, "reason": "health"}}), [])
        self.assertFalse(old.removed)

    def test_health_hold_survives_an_unhealthy_replacement(self):
        """Exactly the case the backup exists for."""
        d = FakeDocker(self.mod)
        d.new("web", health="unhealthy")
        old = d.new("web_old", status="exited")
        self.assertEqual(self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE, "reason": "health"}}), [])
        self.assertFalse(old.removed)

    def test_retention_backup_is_never_released_early(self):
        """The user asked for backups — a healthy replacement doesn't cut the window short."""
        d = FakeDocker(self.mod)
        d.new("web", health="healthy")
        old = d.new("web_old", status="exited")
        self.assertEqual(self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE, "reason": "retention"}}), [])
        self.assertFalse(old.removed)

    def test_backup_with_an_operation_in_flight_is_left_alone(self):
        """A rollback may be promoting that very _old container."""
        d = FakeDocker(self.mod)
        d.new("web")
        old = d.new("web_old", status="exited")
        self.mod._update_running.add("web")
        drop = self._sweep(d, {"web": {"container_id": "cid-web_old", "expires_at": self.PAST}})
        self.assertEqual(drop, [])
        self.assertFalse(old.removed)

    def test_remote_hosts_are_swept(self):
        """Remote backups were never expired, shown, or cleaned (#28)."""
        mod = self.mod
        d = FakeDocker(mod)
        d.new("web")
        old = d.new("web_old", status="exited")
        host_state = {"rollbacks": {"web": {"container_id": "cid-web_old", "expires_at": self.PAST}}}
        saved = {}
        with mock.patch.object(mod, "load_hosts", return_value=[{"id": "site-b", "url": "ssh://x"}]), \
             mock.patch.object(mod, "load_host_state", side_effect=lambda _h: host_state), \
             mock.patch.object(mod, "save_host_state", side_effect=lambda h, s: saved.update({h: s})), \
             mock.patch.object(mod, "get_docker_client", return_value=d), \
             mock.patch.object(mod, "load_state", return_value={"cleanup_images": False}):
            mod.sweep_remote_backups()
        self.assertTrue(old.removed, "remote backup was not swept")
        self.assertNotIn("web", saved["site-b"]["rollbacks"])

    def test_timer_sweeps_the_local_host_without_the_dashboard_open(self):
        """/api/status only sweeps while someone is looking; the timer must too."""
        mod = self.mod
        d = FakeDocker(mod)
        d.new("web", health="healthy")
        old = d.new("web_old", status="exited")
        state = {"rollbacks": {"web": {"container_id": "cid-web_old", "expires_at": self.FUTURE, "reason": "health"}},
                 "cleanup_images": False}
        with mock.patch.object(mod.docker, "from_env", return_value=d, create=True), \
             mock.patch.object(mod, "load_state", side_effect=lambda: state), \
             mock.patch.object(mod, "save_state"), \
             mock.patch.object(mod, "load_hosts", return_value=[]):
            mod.sweep_all_backups()
        self.assertTrue(old.removed, "timer did not release the local health hold")
        self.assertNotIn("web", state["rollbacks"])

    def test_next_check_reports_the_update_check_not_the_sweep(self):
        """get_jobs()[0] is whichever job runs soonest — the 15-minute sweep —
        so the dashboard claimed the next check was 15 minutes away."""
        mod = self.mod
        sweep = mock.Mock(id="backup_sweep", next_run_time=mock.Mock(isoformat=lambda: "SOON"))
        check = mock.Mock(id="update_check", next_run_time=mock.Mock(isoformat=lambda: "3AM"))
        sched = mock.Mock()
        sched.get_jobs.return_value = [sweep, check]
        sched.get_job.side_effect = lambda jid: {"backup_sweep": sweep, "update_check": check}.get(jid)
        with mock.patch.object(mod, "_scheduler", sched):
            self.assertEqual(mod._next_check_time(), "3AM")

    def test_hosts_without_backups_are_not_contacted(self):
        """The sweep runs every 15 min; it must not SSH to every host each time."""
        mod = self.mod
        with mock.patch.object(mod, "load_hosts", return_value=[{"id": "site-b", "url": "ssh://x"}]), \
             mock.patch.object(mod, "load_host_state", return_value={"rollbacks": {}}), \
             mock.patch.object(mod, "get_docker_client") as connect, \
             mock.patch.object(mod, "load_state", return_value={}):
            mod.sweep_remote_backups()
        connect.assert_not_called()


class RollbackDataWarningTests(SafetyTestBase):
    """Rollback swaps the container back but leaves mounted data as the newer
    version left it. Homarr v1→v2 migrated its SQLite DB on first start, and the
    rolled-back v1 then crash-looped on it. The Rollback dialog names the
    mounts that won't be reverted."""

    MOUNTS = [
        {"Type": "bind", "Source": "/volume1/docker/homarr/db", "Destination": "/appdata/db", "RW": True},
        {"Type": "volume", "Name": "homarr_cache", "Source": "/var/lib/docker/volumes/homarr_cache/_data",
         "Destination": "/cache", "RW": True},
        {"Type": "bind", "Source": "/volume1/docker/homarr/config.yml", "Destination": "/config.yml", "RW": False},
        {"Type": "tmpfs", "Destination": "/tmp", "RW": True},
        {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/var/run/docker.sock", "RW": True},
    ]

    def test_only_writable_data_mounts_are_reported(self):
        got = self.mod._writable_data_mounts({"Mounts": self.MOUNTS})
        self.assertEqual(got, [
            {"type": "bind", "source": "/volume1/docker/homarr/db", "destination": "/appdata/db"},
            # a named volume is shown by name, not its /var/lib/docker path
            {"type": "volume", "source": "homarr_cache", "destination": "/cache"},
        ])

    def test_no_mounts_means_no_warning(self):
        self.assertEqual(self.mod._writable_data_mounts({}), [])
        self.assertEqual(self.mod._writable_data_mounts({"Mounts": None}), [])

    def test_endpoint_reads_the_backup_that_will_be_restored(self):
        mod = self.mod
        d = FakeDocker(mod)
        d.registry["homarr"] = mock.Mock(attrs={"Mounts": []})
        d.registry["homarr_old"] = mock.Mock(attrs={"Mounts": self.MOUNTS[:1]})
        with mock.patch.object(mod.docker, "from_env", return_value=d, create=True):
            r = mod.app.test_client().get("/api/backup/homarr/mounts")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([m["destination"] for m in r.get_json()["mounts"]], ["/appdata/db"])

    def test_endpoint_reports_failure_so_the_ui_can_warn_anyway(self):
        """The dialog falls back to a generic warning on any error — it must
        get an error, not an empty list that reads as 'nothing to worry about'."""
        mod = self.mod
        with mock.patch.object(mod.docker, "from_env", side_effect=RuntimeError("socket gone"), create=True):
            r = mod.app.test_client().get("/api/backup/homarr/mounts")
        self.assertEqual(r.status_code, 500)
        self.assertNotIn("mounts", r.get_json())


class StaleContainerDetectionTests(SafetyTestBase):
    """A container keeps running its original image after the tag moves on.
    The digest we compare must come from that image, not from the tag (#23)."""

    def _container(self, repo_digests, image_name="amir20/dozzle:latest"):
        mod = self.mod

        class Img:
            attrs = {"RepoDigests": list(repo_digests), "Id": "sha256:" + "f" * 64,
                     "Os": "linux", "Architecture": "amd64"}

        class C:
            name = "dozzle"
            labels = {}
            attrs = {"Config": {"Image": image_name}}
            image = Img()

        return mod, C()

    def test_digest_comes_from_the_running_image_not_the_tag(self):
        """The reporter's exact case: tag refreshed out-of-band, container stale."""
        old = "sha256:1124fe771e2d31e18db8064e93e7eb24d436f92634abdedeca47cb4eb2c9b991"
        mod, c = self._container([f"amir20/dozzle@{old}"])
        self.assertEqual(mod.get_local_digest(c, "amir20/dozzle:latest"), old)

    def test_uninspectable_image_is_not_treated_as_locally_built(self):
        class C:
            @property
            def image(self):
                raise RuntimeError("no such image")

        self.assertFalse(self.mod.is_locally_built(C()))

    def test_locally_built_image_is_recorded_without_registry_lookups(self):
        mod, c = self._container([])
        c.image.attrs["RepoTags"] = ["myapp:latest"]
        self.assertTrue(mod.is_locally_built(c))
        client = mock.Mock()
        client.containers.list.return_value = [c]
        with mock.patch.object(mod, "load_state", return_value={}), \
             mock.patch.object(mod, "CHECK_IMAGES_WITHOUT_DIGEST", False), \
             mock.patch.object(mod, "get_remote_image_id") as lookup, \
             mock.patch.object(mod, "get_remote_digest") as digest, \
             mock.patch.object(mod, "get_remote_download_analysis") as analysis:
            found = mod._scan_host(client, "local")
        self.assertEqual(found[c.name]["unchecked_reason"], "no_registry_digest")
        self.assertTrue(found[c.name]["locally_built"])
        self.assertFalse(found[c.name]["has_update"])
        self.assertIsNone(found[c.name]["checked_at"])
        lookup.assert_not_called()
        digest.assert_not_called()
        analysis.assert_not_called()
        client.images.pull.assert_not_called()
        client.api.pull.assert_not_called()

    def test_orphaned_pull_is_not_mistaken_for_a_local_build(self):
        mod, c = self._container([])
        c.image.attrs["RepoTags"] = []
        self.assertFalse(mod.is_locally_built(c))

    def test_images_without_repo_digests_are_checked_by_image_id(self):
        cases = [(enabled, tags, remote)
                 for enabled in (False, True)
                 for tags in (["amir20/dozzle:latest"], [])
                 for remote in ("sha256:" + "f" * 64, "sha256:new", None)]
        for enabled, tags, remote in cases:
            with self.subTest(enabled=enabled, tags=tags, remote=remote):
                mod, c = self._container([])
                c.image.attrs["RepoTags"] = tags
                client = mock.Mock()
                client.containers.list.return_value = [c]
                with mock.patch.object(mod, "load_state",
                                       return_value={"check_images_without_digest": enabled}), \
                     mock.patch.object(mod, "get_remote_image_id", return_value=remote) as lookup, \
                     mock.patch.object(mod, "get_remote_digest") as digest, \
                     mock.patch.object(mod, "_collect_local_diff_ids", return_value=set()), \
                     mock.patch.object(mod, "get_remote_download_analysis", return_value=None):
                    found = mod._scan_host(client, "local")
                client.images.pull.assert_not_called()
                client.api.pull.assert_not_called()
                digest.assert_not_called()
                if tags and not enabled:
                    self.assertEqual(found[c.name]["unchecked_reason"], "no_registry_digest")
                    self.assertFalse(found[c.name]["has_update"])
                    lookup.assert_not_called()
                    continue
                lookup.assert_called_once_with(
                    "amir20/dozzle:latest", {"os": "linux", "architecture": "amd64", "variant": None})
                if remote is None:
                    if tags:
                        self.assertEqual(found[c.name]["unchecked_reason"], "no_registry_digest")
                        self.assertFalse(found[c.name]["has_update"])
                    else:
                        # kept, or a remote dashboard would lose the container
                        self.assertEqual(found[c.name]["unchecked_reason"], "lookup_failed")
                        self.assertFalse(found[c.name]["has_update"])
                else:
                    self.assertEqual(found[c.name]["has_update"],
                                     remote != c.image.attrs["Id"])

    def test_imported_image_is_unchecked_even_with_stale_update_and_deferral(self):
        mod, c = self._container([])
        self.state["deferred"] = {}
        c.image.attrs["RepoTags"] = ["amir20/dozzle:latest"]
        self.state["available"][c.name] = {
            "image": "amir20/dozzle:latest", "has_update": True,
            "locally_built": True, "checked_at": "2026-11-18T00:00:00Z",
        }
        self.state["deferred"][c.name] = {"until": "2999-01-01"}
        client = mock.Mock()
        client.containers.list.return_value = [c]
        with mock.patch.object(mod.docker, "from_env", return_value=client), \
             mock.patch.object(mod, "AUTH_ENABLED", False), \
             mock.patch.object(mod, "load_state", return_value=self.state), \
             mock.patch.object(mod, "load_hosts", return_value=[]), \
             mock.patch.object(mod, "get_notify_info", return_value=None), \
             mock.patch.object(mod, "sweep_local_backups"), \
             mock.patch.object(mod, "get_remote_image_id") as lookup, \
             mock.patch.object(mod, "get_remote_digest") as digest:
            for enabled in (False, True, False):
                with self.subTest(enabled=enabled):
                    self.state["check_images_without_digest"] = enabled
                    response = mod.app.test_client().get("/api/status")
                    self.assertEqual(response.status_code, 200, response.get_json())
                    rows = response.get_json()["containers"]
                    self.assertEqual([(row["name"], row["status"]) for row in rows],
                                     [("dozzle", "deferred" if enabled else "unknown")])
                    self.assertEqual(rows[0]["unchecked_reason"],
                                     None if enabled else "no_registry_digest")
                    if not enabled:
                        self.assertIsNone(rows[0]["checked_at"])
                        self.assertIsNone(rows[0]["defer_until"])
        lookup.assert_not_called()
        digest.assert_not_called()

    def test_remote_scan_caches_unchecked_containers_without_notifying(self):
        mod, c = self._container([])
        c.image.attrs["RepoTags"] = ["amir20/dozzle:latest"]
        client = mock.Mock()
        client.containers.list.return_value = [c]
        host_state = {}
        self.state["check_images_without_digest"] = False
        self.state["deferred"] = {}
        with mock.patch.object(mod.docker, "from_env", return_value=client), \
             mock.patch.object(mod, "AUTH_ENABLED", False), \
             mock.patch.object(mod, "get_docker_client", return_value=client), \
             mock.patch.object(mod, "load_state", side_effect=lambda: self.state), \
             mock.patch.object(mod, "save_state"), \
             mock.patch.object(mod, "load_hosts",
                               return_value=[{"id": "nas", "name": "NAS", "url": "tcp://nas"}]), \
             mock.patch.object(mod, "load_host_state", return_value=host_state), \
             mock.patch.object(mod, "save_host_state"), \
             mock.patch.object(mod, "unused_images_enabled", return_value=False), \
             mock.patch.object(mod, "get_remote_image_id") as lookup, \
             mock.patch.object(mod, "get_remote_digest") as digest, \
             mock.patch.object(mod, "send_notification") as notify, \
             mock.patch.object(mod, "get_notify_info", return_value=None), \
             mock.patch.object(mod, "sweep_local_backups"):
            mod.check_for_updates(notify=True)
            response = mod.app.test_client().get("/api/status")
            self.assertEqual(response.status_code, 200, response.get_json())
            data = response.get_json()
        self.assertEqual(host_state["available"][c.name]["unchecked_reason"], "no_registry_digest")
        self.assertEqual([(row["host_id"], row["status"], row["unchecked_reason"])
                          for row in data["containers"]],
                         [("local", "unknown", "no_registry_digest"),
                          ("nas", "unknown", "no_registry_digest")])
        lookup.assert_not_called()
        digest.assert_not_called()
        notify.assert_not_called()


class ImageReferenceParsingTests(SafetyTestBase):
    """Docker Hub can be spelled several ways, but only registry-1.docker.io
    serves the v2 API. Getting this wrong made the digest check fail, and the
    container was then dropped from the update list entirely (issue #19)."""

    def test_dockerhub_aliases_normalise_to_the_api_host(self):
        for ref in ("searxng/searxng:latest",
                    "docker.io/searxng/searxng:latest",
                    "index.docker.io/searxng/searxng:latest",
                    "registry.hub.docker.com/searxng/searxng:latest",
                    "registry-1.docker.io/searxng/searxng:latest"):
            registry, repo, tag = self.mod.parse_image(ref)
            self.assertEqual(registry, "registry-1.docker.io", ref)
            self.assertEqual(repo, "searxng/searxng", ref)
            self.assertEqual(tag, "latest", ref)

    def test_official_images_get_the_library_namespace_for_every_spelling(self):
        for ref in ("nginx:latest", "docker.io/nginx:latest",
                    "index.docker.io/nginx:latest"):
            registry, repo, _ = self.mod.parse_image(ref)
            self.assertEqual(registry, "registry-1.docker.io", ref)
            self.assertEqual(repo, "library/nginx", ref)

    def test_library_namespace_is_not_doubled(self):
        _, repo, _ = self.mod.parse_image("docker.io/library/nginx:latest")
        self.assertEqual(repo, "library/nginx")

    def test_other_registries_are_left_alone(self):
        cases = {
            "ghcr.io/home-assistant/home-assistant:stable":
                ("ghcr.io", "home-assistant/home-assistant", "stable"),
            "lscr.io/linuxserver/calibre-web:latest":
                ("lscr.io", "linuxserver/calibre-web", "latest"),
            "localhost:5000/myapp:1.0": ("localhost:5000", "myapp", "1.0"),
            "registry.example.com/team/app:v2":
                ("registry.example.com", "team/app", "v2"),
        }
        for ref, expected in cases.items():
            self.assertEqual(self.mod.parse_image(ref), expected, ref)

    def test_no_library_namespace_added_for_other_registries(self):
        """`localhost:5000/myapp` must not become `library/myapp`."""
        _, repo, _ = self.mod.parse_image("localhost:5000/myapp:1.0")
        self.assertEqual(repo, "myapp")

    def test_tag_defaults_and_ports_do_not_confuse_the_split(self):
        self.assertEqual(self.mod.parse_image("nginx"),
                         ("registry-1.docker.io", "library/nginx", "latest"))
        self.assertEqual(self.mod.parse_image("localhost:5000/myapp"),
                         ("localhost:5000", "myapp", "latest"))

    def test_credentials_follow_every_dockerhub_spelling(self):
        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "tok"):
            for host in ("registry-1.docker.io", "docker.io", "index.docker.io",
                         "registry.hub.docker.com"):
                self.assertEqual(self.mod._registry_credentials(host),
                                 ("user", "tok"), host)


class RegistryAuthTests(SafetyTestBase):
    """Docker Hub credentials for digest checks (issue #17)."""

    def test_credentials_are_used_for_docker_hub(self):
        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "tok"):
            self.assertEqual(
                self.mod._registry_credentials("registry-1.docker.io"), ("user", "tok"))
            self.assertEqual(
                self.mod._registry_credentials("index.docker.io"), ("user", "tok"))

    def test_credentials_are_not_sent_to_other_registries(self):
        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "tok"):
            self.assertIsNone(self.mod._registry_credentials("ghcr.io"))
            self.assertIsNone(self.mod._registry_credentials("lscr.io"))
            self.assertIsNone(self.mod._registry_credentials("registry.example.com"))

    def test_partial_credentials_are_ignored(self):
        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", ""):
            self.assertIsNone(self.mod._registry_credentials("registry-1.docker.io"))

    def test_token_request_presents_credentials(self):
        captured = {}

        def fake_get(url, params=None, timeout=None, auth=None, **kw):
            captured["auth"] = auth
            return mock.Mock(status_code=200, json=lambda: {"token": "abc"})

        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "tok"), \
             mock.patch.object(self.mod.requests, "get", side_effect=fake_get):
            token = self.mod._token_from_challenge(
                'Bearer realm="https://auth.docker.io/token",service="registry.docker.io"',
                "registry-1.docker.io")
        self.assertEqual(token, "abc")
        self.assertEqual(captured["auth"], ("user", "tok"))

    def test_rejected_credentials_fall_back_to_anonymous(self):
        """A bad token must not break update checks entirely."""
        calls = []

        def fake_get(url, params=None, timeout=None, auth=None, **kw):
            calls.append(auth)
            if auth is not None:
                return mock.Mock(status_code=401, json=lambda: {})
            return mock.Mock(status_code=200, json=lambda: {"token": "anon"})

        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "bad"), \
             mock.patch.object(self.mod.requests, "get", side_effect=fake_get):
            token = self.mod._token_from_challenge(
                'Bearer realm="https://auth.docker.io/token"', "registry-1.docker.io")
        self.assertEqual(token, "anon", "should retry anonymously after a 401")
        self.assertEqual(calls, [("user", "bad"), None])

    def test_secret_is_never_logged(self):
        import io as _io
        from contextlib import redirect_stdout

        def fake_get(url, params=None, timeout=None, auth=None, **kw):
            return mock.Mock(status_code=401, json=lambda: {})

        buf = _io.StringIO()
        with mock.patch.object(self.mod, "DOCKERHUB_USERNAME", "user"), \
             mock.patch.object(self.mod, "DOCKERHUB_TOKEN", "sup3rsecret"), \
             mock.patch.object(self.mod.requests, "get", side_effect=fake_get), \
             redirect_stdout(buf):
            self.mod._token_from_challenge(
                'Bearer realm="https://auth.docker.io/token"', "registry-1.docker.io")
        self.assertNotIn("sup3rsecret", buf.getvalue())

    def test_rate_limit_header_is_recorded(self):
        self.mod._rate_limit_seen.clear()
        resp = mock.Mock(headers={"RateLimit-Remaining": "76;w=21600",
                                  "RateLimit-Limit": "100;w=21600"})
        self.mod._note_rate_limit("registry-1.docker.io", resp)
        self.assertEqual(self.mod._rate_limit_seen["registry-1.docker.io"], "76/100")

    def test_missing_rate_limit_header_is_ignored(self):
        self.mod._rate_limit_seen.clear()
        self.mod._note_rate_limit("ghcr.io", mock.Mock(headers={}))
        self.assertEqual(self.mod._rate_limit_seen, {})


class HelperContainerFilterTests(SafetyTestBase):
    def test_helper_suffixes_are_recognised(self):
        self.assertTrue(self.mod._is_helper_container("web_old"))
        self.assertTrue(self.mod._is_helper_container("web_rollingback"))
        self.assertFalse(self.mod._is_helper_container("web"))
        self.assertFalse(self.mod._is_helper_container("oldschool"))

    def test_parked_container_is_excluded_from_update_scanning(self):
        """Proves the call site uses the filter, not just that the filter works."""
        d = FakeDocker(self.mod)
        d.new("web")
        d.new("web_rollingback", status="exited")
        d.new("web_old", status="exited")
        with mock.patch.object(self.mod, "load_state", return_value=self.state), \
             mock.patch.object(self.mod, "get_local_digest", return_value="sha256:x"), \
             mock.patch.object(self.mod, "get_remote_digest", return_value="sha256:x"):
            available = self.mod._scan_host(d, "local")
        self.assertIn("web", available)
        self.assertNotIn("web_rollingback", available,
                         "a parked container must not be treated as a managed service")
        self.assertNotIn("web_old", available)


if __name__ == "__main__":
    unittest.main()
