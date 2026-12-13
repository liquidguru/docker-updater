"""End-to-end failure sequences with a stateful Docker stand-in."""
import base64
import copy
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from tests.test_compose_backup import Stack
from tests.test_safety import SafetyTestBase


class HelperExited(BaseException):
    """Simulate process loss, bypassing the worker's regular exception handler."""


class RecoverySequences(SafetyTestBase):
    def setUp(self):
        super().setUp()
        self.state.update(backup_enabled=True, deferred={})
        self.stack = Stack(self.mod)
        self.d = self.stack.d
        self.live = self.stack.original
        self.client = self.mod.app.test_client()
        for patch in [
            mock.patch.object(self.mod, "load_state", side_effect=lambda: copy.deepcopy(self.state)),
            mock.patch.object(self.mod, "save_state", side_effect=self.save),
            mock.patch.object(self.mod, "AUTH_ENABLED", False),
            mock.patch.object(self.mod, "load_hosts", return_value=[]),
            mock.patch.object(self.mod, "get_docker_client", return_value=self.d),
            mock.patch.object(self.mod.docker, "from_env", return_value=self.d),
            mock.patch.object(self.mod, "_persist_log"),
            mock.patch.object(self.mod.time, "sleep"),
            mock.patch.object(self.mod, "get_notify_info", return_value={}),
            mock.patch.object(self.mod, "_next_check_time", return_value=None),
            mock.patch.object(self.mod, "is_locally_built", return_value=False),
            mock.patch.object(self.mod, "get_local_image_size", return_value=1),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, state):
        self.state = copy.deepcopy(state)

    def test_create_response_lost_preserves_service_and_prior(self):
        prior = self.d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": prior.id, "expires_at": "2999"}
        create = self.d.api.create_container.side_effect

        def timeout(**kwargs):
            result = create(**kwargs)
            if kwargs["name"] == "web":
                raise TimeoutError("lost response")
            return result

        self.d.api.create_container.side_effect = timeout
        self.mod.apply_update("web")
        self.assertIs(self.d.registry["web"], self.live)
        self.assertEqual(self.live.status, "running")
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertFalse(self.state["pending_operations"])

    def interrupted(self, status="created", labels=True):
        op = self.mod._Cutover(self.d, "web", self.live, None, print, track=True)
        op.begin()
        replacement = self.d.new("web", status=status)
        if labels:
            replacement.labels = op.labels({})
        return replacement

    def test_restart_after_create_uses_operation_label(self):
        replacement = self.interrupted()
        self.mod.recover_interrupted_operations()
        self.assertTrue(replacement.removed)
        self.assertIs(self.d.registry["web"], self.live)
        self.assertEqual(self.live.status, "running")
        self.assertFalse(self.state["pending_operations"])

    def test_restart_does_not_claim_an_unrelated_created_container(self):
        other = self.interrupted(labels=False)
        self.mod.recover_interrupted_operations()
        self.assertIs(self.d.registry["web"], other)
        self.assertFalse(other.removed)
        self.assertIn("web", self.state["pending_operations"])

    def test_operator_can_keep_verified_running_service_without_deleting_anything(self):
        new = self.interrupted(status="running")
        self.mod.recover_interrupted_operations()
        url = "/api/recovery/web"
        info = self.client.get(url).get_json()
        self.assertEqual(info["current"], new.id)
        self.assertEqual(self.client.post(url, json={**info, "current": "different"}).status_code, 409)
        self.assertIn("web", self.state["pending_operations"])
        self.assertEqual(self.client.post(url, json=info).status_code, 200)
        self.assertFalse(self.state["pending_operations"])
        self.assertIs(self.d.registry["web"], new)
        self.assertIs(self.d.registry["web_old"], self.live)
        self.mod.sweep_local_backups()
        self.assertFalse(self.live.removed)
        self.assertEqual(self.client.post("/api/backup/web/review", json={"container_id": self.live.id}).status_code, 200)
        self.assertTrue(self.mod._verified_backup(self.live, "web", self.state["rollbacks"]["web"]))

    def test_manual_retry_restores_missing_name_only_after_confirmation(self):
        self.interrupted().remove()
        url = "/api/recovery/web"
        info = self.client.get(url).get_json()
        self.assertTrue(info["retry"])
        self.assertNotIn("web", self.d.registry)
        self.assertEqual(self.client.post(url, json=info).status_code, 200)
        self.assertIs(self.live, self.d.registry["web"])
        self.assertEqual(self.live.status, "running")

    def test_unhealthy_service_cannot_be_accepted(self):
        self.interrupted(status="running").health = "unhealthy"
        self.assertEqual(self.client.get("/api/recovery/web").status_code, 409)
        self.assertIn("web", self.state["pending_operations"])

    def test_compose_update_and_rollback_leave_only_unlabelled_backups(self):
        self.mod.apply_update("web")
        previous = self.d.registry["web_old"]
        outgoing = self.d.registry["web"]
        self.mod.apply_rollback("web")
        self.assertIs(self.d.registry["web"], previous)
        self.assertEqual(previous.status, "running")
        self.assertTrue(outgoing.removed)
        backup = self.d.registry["web_old"]
        self.assertEqual(backup.image.id, "sha256:new")
        self.assertFalse(any(k.startswith("com.docker.compose.") for k in backup.labels))
        self.assertEqual(self.state["rollbacks"]["web"]["container_id"], backup.id)
        self.assertEqual(self.state["rollbacks"]["web"]["reason"], "retention")

    def test_busy_temp_name_uses_an_independent_copy(self):
        occupied = self.d.new("web_oldtmp", status="created")
        occupied.labels[self.mod._BACKUP_OF_LABEL] = "web"
        self.mod.apply_update("web")
        self.assertIs(occupied, self.d.registry["web_oldtmp"])
        self.assertFalse(occupied.removed)
        self.assertNotIn("com.docker.compose.project", self.d.registry["web_old"].labels)
        self.assertTrue(self.live.removed)

    def test_failed_rollback_drops_only_temporary_compose_copy(self):
        self.mod.apply_update("web")
        serving = self.d.registry["web"]
        self.d.registry["web_old"].start_fails = True
        self.mod.apply_rollback("web")
        self.assertIs(serving, self.d.registry["web"])
        self.assertEqual(serving.status, "running")
        self.assertEqual(set(self.d.registry), {"web", "web_old"})

    def helper(self, supervised=False):
        spec = dict(name="web", image="img:latest", cfg={"Image": "img:latest"}, hcfg={},
                    full_nets={}, backup_enabled=True)
        env = {"DOCKER_UPDATER_SELF_UPDATE_SPEC_B64": base64.b64encode(json.dumps(spec).encode()).decode()}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.mod.os.path, "exists", return_value=True):
            self.mod._run_self_update_helper(supervised=supervised)

    def test_old_self_update_handoff_preserves_legacy_and_tracks_new_fallback(self):
        prior = self.d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"expires_at": "2999"}
        self.helper()
        self.assertEqual(self.state["history"][0]["status"], "success")
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertFalse(prior.removed)
        self.assertFalse(prior.rename_calls)
        entry = self.state["rollbacks"]["web"]
        self.assertIs(self.d.registry[entry["backup_name"]], self.live)
        self.assertFalse(self.state["pending_operations"])
        self.assertEqual(self.client.delete("/api/backup/web").status_code, 200)
        self.assertFalse(prior.removed)
        self.assertTrue(self.live.removed)

    def test_next_self_update_leaves_untracked_legacy_container_alone(self):
        legacy = self.d.new("web_old", status="exited")
        self.helper()
        self.assertEqual(self.state["history"][0]["status"], "success")
        self.assertIs(self.d.registry["web_old"], legacy)
        self.assertFalse(legacy.rename_calls)
        self.assertFalse(legacy.removed)

    def cut_short(self, original_id):
        # What a Docker restart mid-upgrade leaves after the updater is renamed back by hand.
        self.state["pending_operations"] = {"web": {
            "id": original_id, "park": "web_old", "policy": {"Name": "unless-stopped"},
            "running": True, "operation": "earlier", "prior": None,
            "self_update": True, "helper_id": "gone"}}

    def test_a_cut_short_handoff_does_not_block_the_next_upgrade(self):
        self.cut_short(self.live.id)
        self.helper()
        self.assertEqual(self.state["history"][0]["status"], "success")
        self.assertFalse(self.state["pending_operations"])

    def test_nor_does_it_when_the_updater_was_recreated_by_hand(self):
        self.cut_short("a-container-that-no-longer-exists")
        self.helper()
        self.assertEqual(self.state["history"][0]["status"], "success")
        self.assertFalse(self.state["pending_operations"])

    def test_watcher_without_shared_state_leaves_running_updater_alone(self):
        watch = {"shared": False, "name": "web", "marker": {"id": "other"}}
        with mock.patch.object(self.mod, "_recover_operation") as recover:
            self.mod._watch_helper(self.d, watch)
            recover.assert_not_called()

    def test_helper_death_before_create_recovers_on_next_start(self):
        self.d.api.create_container.side_effect = HelperExited()
        with self.assertRaises(HelperExited):
            self.helper()
        self.assertNotIn("web", self.d.registry)
        self.assertTrue(self.state["pending_operations"]["web"]["self_update"])
        self.mod.recover_interrupted_operations()
        self.assertEqual(self.live.status, "running")
        self.assertIs(self.d.registry["web"], self.live)
        self.assertFalse(self.state["pending_operations"])

    def test_watch_container_restores_only_when_the_helper_exits(self):
        helper = mock.Mock(id="helper", status="running", attrs={
            "Image": "sha256:new", "Mounts": [{"Destination": self.mod.DATA_DIR, "Source": "/sample"}]})
        self.d.registry["helper"] = helper
        self.d.api.create_container.side_effect = HelperExited()
        with mock.patch.object(self.mod.socket, "gethostname", return_value="helper"), self.assertRaises(HelperExited):
            self.helper(supervised=True)
        opts = self.d.containers.run.call_args.kwargs
        watch = json.loads(opts["environment"]["DOCKER_UPDATER_RECOVERY"])
        self.assertTrue(opts["remove"] and opts["detach"] and watch["shared"])
        self.assertEqual(opts["network_mode"], "none")
        self.mod.recover_interrupted_operations()
        self.assertNotIn("web", self.d.registry)
        self.d.registry.pop("helper")
        self.mod._watch_helper(self.d, watch)
        self.assertIs(self.d.registry["web"], self.live)
        self.assertFalse(self.state["pending_operations"])
        self.mod._watch_helper(self.d, watch)
        self.assertEqual(self.live.start_calls, 1)

    def test_legacy_confirmation_for_stopped_service_survives_next_status(self):
        prior = self.d.new("web_old", status="exited")
        self.live.stop()
        self.d.containers.list = lambda **_: []
        self.state["rollbacks"]["web"] = {"expires_at": "2999"}
        self.assertEqual(self.client.post("/api/backup/web/review", json={"container_id": prior.id}).status_code, 200)
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["containers"], [])
        self.assertEqual(status["hosts"][0]["offline_backups"][0]["name"], "web")
        self.assertEqual(self.live.start_calls, 0)

    def test_remote_scan_merges_with_confirmation_during_unused_image_scan(self):
        prior = self.d.new("web_old", status="exited")
        remote = {"rollbacks": {"web": {"expires_at": "2999"}}, "available": {}}
        self.state["check_unused_images"] = True
        responses = []

        def persist(host_id, snapshot):
            remote.update(copy.deepcopy(snapshot))

        def scan(client, host_id):
            if host_id == "remote":
                responses.append(self.client.post("/api/backup/web/review?host=remote",
                                                  json={"container_id": prior.id}).status_code)
            return {}

        with mock.patch.multiple(self.mod, load_hosts=lambda: [dict(id="remote", name="Sample", url="sample")],
                                 load_host_state=lambda h: copy.deepcopy(remote), save_host_state=persist,
                                 _scan_host=lambda *args: {}, _scan_unused_images=scan):
            self.mod.check_for_updates(notify=False, include_system=False)
            status = self.client.get("/api/status").get_json()
        self.assertEqual(responses, [200])
        self.assertEqual(remote["rollbacks"]["web"]["container_id"], prior.id)
        self.assertEqual(remote["status"], "online")
        self.assertEqual(status["hosts"][1]["offline_backups"][0]["name"], "web")

    def test_failed_state_write_preserves_last_complete_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self.mod._write_json(path, {"ok": True})
            with mock.patch.object(self.mod.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.mod._write_json(path, {"ok": False})
            self.assertEqual(json.loads(path.read_text()), {"ok": True})
            self.assertEqual(list(Path(tmp).iterdir()), [path])
