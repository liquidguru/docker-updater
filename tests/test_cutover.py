"""Failure injection around the stop/rename boundary, without a Docker daemon."""
import base64
import json
import os
from unittest import mock

from tests.test_compose_backup import Stack
from tests.test_safety import FakeDocker, SafetyTestBase


class CutoverTests(SafetyTestBase):
    def setUp(self):
        super().setUp()
        self.stack = Stack(self.mod, labels={})
        self.live = self.stack.original
        self.d = self.stack.d

    def update(self):
        self._run(self.mod.apply_update, self.d, "web")

    def prior(self):
        prior = self.d.new("web_old", status="exited")
        self.state["rollbacks"]["web"] = {"container_id": prior.id, "expires_at": "2999"}
        return prior

    def recover(self):
        with mock.patch.object(self.mod.docker, "from_env", return_value=self.d):
            self._run(self.mod.recover_interrupted_operations, self.d)

    def assert_restored(self):
        self.assertIs(self.d.registry["web"], self.live)
        self.assertEqual(self.live.status, "running")
        self.assertEqual(self.live.restart_policy, {"Name": "unless-stopped"})
        self.assertFalse(self.state.get("pending_operations"))
        self.assertFalse(self.live.removed)

    def blocked_log(self, record):
        self.d.new("web_old", status="exited")
        if record is not None:
            self.state["rollbacks"]["web"] = record
        self.update()
        self.assertEqual(self.live.stop_calls, 0)
        text = "\n".join(self._logs())
        self.assertIn("was not stopped or changed", text)
        self.assertNotIn("Rollback successful", text)
        self.assertNotIn("Rolling back", text)
        return text

    def test_blocked_by_an_older_backup_points_to_review_backup(self):
        text = self.blocked_log({"expires_at": "2999"})
        self.assertIn("Open Backups, choose Review backup", text)

    def test_blocked_by_an_unrecorded_container_points_to_docker(self):
        text = self.blocked_log(None)
        self.assertIn("Check it in Docker, then rename or remove it", text)
        self.assertNotIn("Review backup", text)

    def test_prepare_fails_before_shutdown(self):
        self.d.api.create_host_config.side_effect = RuntimeError("config")
        self.update()
        self.assertEqual(self.live.stop_calls, 0)
        self.assert_restored()

    def test_stop_timed_out_after_docker_stopped_the_service(self):
        stop = self.live.stop

        def timeout(**kw):
            stop(**kw)
            raise TimeoutError("response lost")

        self.live.stop = timeout
        self.update()
        self.assert_restored()
        self.assertEqual(self.live.start_calls, 1)

    def test_rename_fails_and_both_generations_survive(self):
        prior = self.prior()
        self.live.rename_fails = True
        self.update()
        self.assert_restored()
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertFalse(prior.removed)

    def test_bad_restart_policy_aborts_and_restores_the_original(self):
        real = self.d.api.update_container

        def fail_once(cid, restart_policy):
            if restart_policy["Name"] == "no":
                raise RuntimeError("policy rejected")
            real(cid, restart_policy=restart_policy)

        self.d.api.update_container = fail_once
        self.update()
        self.assert_restored()
        self.assertFalse(self.d.api.create_container.called)

    def test_failed_check_restores_both_generations(self):
        prior = self.prior()
        with mock.patch.object(self.mod, "_container_is_up", return_value=(False, False, "dead")):
            self.update()
        self.assert_restored()
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertEqual(self.state["rollbacks"]["web"]["container_id"], prior.id)

    def test_previous_backup_retires_only_after_verification(self):
        prior = self.prior()
        self.state["backup_enabled"] = True
        events = []

        def check(*_):
            events.append(prior.removed)
            return True, True, "ok"

        with mock.patch.object(self.mod, "_container_is_up", side_effect=check):
            self.update()
        self.assertEqual(events, [False])
        self.assertTrue(prior.removed)
        self.assertIs(self.d.registry["web_old"], self.live)
        self.assertEqual(self.state["rollbacks"]["web"]["container_id"], self.live.id)
        self.assertFalse(self.state.get("pending_operations"))

    def test_existing_untracked_container_blocks_update_before_stop(self):
        unrelated = self.d.new("web_old", status="exited")
        self.update()
        self.assertEqual(self.live.stop_calls, 0)
        self.assertFalse(unrelated.removed)
        self.assertEqual(unrelated.rename_calls, [])

    def test_compose_temp_name_collision_is_left_alone(self):
        stack = Stack(self.mod)
        unrelated = stack.d.new("web_oldtmp")
        self._run(self.mod.apply_update, stack.d, "web")
        self.assertIs(stack.d.registry["web_oldtmp"], unrelated)
        self.assertFalse(unrelated.removed)

    def test_replacement_name_taken_during_verification(self):
        def swap(*_):
            c = self.d.new("web")
            c.id = "different"
            return True, True, "ok"

        with mock.patch.object(self.mod, "_container_is_up", side_effect=swap):
            self.update()
        self.assertEqual(self.d.registry["web"].id, "different")
        self.assertEqual(self.d.registry["web"].stop_calls, 0)
        self.assertFalse(self.live.removed)

    def test_retained_backup_does_not_override_intentional_stop(self):
        prior = self.prior()
        self.live.stop()
        self.recover()
        self.assertIs(self.d.registry["web"], self.live)
        self.assertEqual(self.live.status, "exited")
        self.assertFalse(self.live.removed)
        self.assertIs(self.d.registry["web_old"], prior)

    def test_no_recovery_without_operation_marker(self):
        self.live.remove()
        prior = self.prior()
        parked = self.d.new("web_rollingback", status="exited")
        self.recover()
        self.assertNotIn("web", self.d.registry)
        self.assertEqual(prior.rename_calls + parked.rename_calls, [])

    def test_interruption_after_rename_restores_service_and_prior_backup(self):
        prior = self.prior()
        op = self.mod._Cutover(self.d, "web", self.live, self.state["rollbacks"]["web"],
                               print, track=True)
        self._run(op.begin, self.d)
        self.assertNotIn("web", self.d.registry)
        self.recover()
        self.assert_restored()
        self.assertIs(self.d.registry["web_old"], prior)
        self.recover()
        self.assertEqual(self.live.start_calls, 1)

    def test_wrong_id_blocks_recovery(self):
        self.live.remove()
        prior = self.prior()
        self.state["pending_operations"] = {"web": {"id": "other", "park": "web_old",
                                                    "running": True, "policy": {"Name": "no"}}}
        self.recover()
        self.assertEqual(prior.rename_calls, [])
        self.assertNotIn("web", self.d.registry)

    def test_wrong_id_blocks_sweep_delete_and_rollback_even_with_label(self):
        prior = self.prior()
        prior.labels[self.mod._BACKUP_OF_LABEL] = "web"
        prior.id = "unrelated"
        record = self.state["rollbacks"]["web"]
        record["expires_at"] = "2000"
        self.assertEqual(self.mod._sweep_backups(self.d, {"web": record}, "local", False), [])
        with self.mod.app.test_request_context("/api/backup/web", method="DELETE"), \
                mock.patch.object(self.mod, "load_state", return_value=self.state), \
                mock.patch.object(self.mod.docker, "from_env", return_value=self.d):
            self.assertEqual(self.mod.api_backup_delete("web")[1], 409)
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assertEqual(self.live.stop_calls, 0)
        self.assertFalse(prior.removed)
        self.assertFalse(prior.rename_calls)

    def test_legacy_compose_record_needs_matching_label(self):
        prior = self.prior()
        record = {"expires_at": "2999"}
        self.assertFalse(self.mod._verified_backup(prior, "web", record))
        prior.labels[self.mod._BACKUP_OF_LABEL] = "web"
        self.assertTrue(self.mod._verified_backup(prior, "web", record))
        prior.status = "running"
        self.assertFalse(self.mod._verified_backup(prior, "web", record))

    def test_rollback_rename_failure_restarts_original(self):
        prior = self.prior()
        self.live.rename_fails = True
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assert_restored()
        self.assertFalse(prior.rename_calls)

    def test_self_update_rename_failure_restarts_original_and_keeps_backup(self):
        prior = self.prior()
        self.live.rename_fails = True
        spec = dict(name="web", image="img:latest", cfg={}, hcfg={}, full_nets={},
                    previous_backup=self.state["rollbacks"]["web"], container_id=self.live.id)
        env = {"DOCKER_UPDATER_SELF_UPDATE_SPEC_B64": base64.b64encode(json.dumps(spec).encode()).decode()}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.mod, "_helper_write_state") as record:
            self._run(self.mod._run_self_update_helper, self.d)
        self.assert_restored()
        self.assertEqual(self.live.start_calls, 1)
        self.assertIs(self.d.registry["web_old"], prior)
        self.assertEqual(record.call_args.args[-1]["container_id"], prior.id)


    def _failed_update(self, action):
        def check(*_):
            action(self.d.registry["web"])
            return False, False, "unhealthy"
        with mock.patch.object(self.mod, "_container_is_up", side_effect=check):
            self.update()

    def test_failed_removal_parks_failed_copy_and_restores_service(self):
        prior = self.prior()
        def refuse(c):
            c.remove = mock.Mock(side_effect=RuntimeError("busy"))
        self._failed_update(refuse)
        self.assert_restored()
        self.assertIs(self.d.registry["web_old"], prior)
        failed, = [v for k, v in self.d.registry.items() if "_failed_" in k]
        self.assertEqual(failed.status, "exited")
        self.assertEqual(failed.restart_policy, {"Name": "no"})

    def test_timeout_after_stop_recovers_the_original(self):
        def configure(c):
            def lost(**kwargs):
                c.status = "exited"
                raise TimeoutError()
            c.stop = lost
        self._failed_update(configure)
        self.assert_restored()

    def test_timeout_after_remove_still_recovers_service(self):
        def configure(c):
            def lost():
                self.d.registry.pop("web")
                raise TimeoutError()
            c.remove = lost
        self._failed_update(configure)
        self.assert_restored()

    def test_unmovable_replacement_restarts_and_keeps_the_marker(self):
        def refuse(c):
            c.remove = mock.Mock(side_effect=RuntimeError("busy"))
            c.rename_fails = True
        self._failed_update(refuse)
        self.assertEqual(self.d.registry["web"].start_calls, 1)
        self.assertEqual(self.d.registry["web"].status, "running")
        self.assertIs(self.d.registry["web_old"], self.live)
        self.assertIn("web", self.state["pending_operations"])
        self.assertIn("Manual intervention", "\n".join(self._logs()))

    def test_cleanup_does_not_touch_a_new_name_owner(self):
        def configure(c):
            def takeover():
                stranger = self.d.new("web", status="exited")
                stranger.id = "unrelated"
                raise RuntimeError("name reassigned")
            c.remove = takeover
        self._failed_update(configure)
        stranger = self.d.registry["web"]
        self.assertEqual(stranger.id, "unrelated")
        self.assertEqual(stranger.start_calls, 0)
        self.assertFalse(stranger.rename_calls)
        self.assertIn("web", self.state["pending_operations"])

    def test_occupied_name_keeps_recovery_record_until_resolved(self):
        prior = self.prior()
        op = self.mod._Cutover(self.d, "web", self.live, self.state["rollbacks"]["web"],
                               print, track=True)
        self._run(op.begin, self.d)
        marker = dict(self.state["pending_operations"]["web"])
        occupant = self.d.new("web", status="exited")
        self.recover()
        self.update()
        self.assertFalse(self.stack.pulled)
        self.assertEqual(self.state["pending_operations"]["web"], marker)
        self.assertIs(self.d.registry[marker["previous_name"]], prior)
        self.assertFalse(occupant.removed)
        occupant.remove()
        self.recover()
        self.assert_restored()
        self.assertIs(self.d.registry["web_old"], prior)

    def test_unresolved_marker_protects_backup_from_sweep_and_deletion(self):
        prior = self.prior()
        self.state["rollbacks"]["web"]["expires_at"] = "2000"
        self.state["pending_operations"] = {"web": {"id": "original"}}
        with mock.patch.object(self.mod.docker, "from_env", return_value=self.d), \
                mock.patch.object(self.mod, "load_state", return_value=self.state), \
                self.mod.app.test_request_context("/api/backup/web", method="DELETE"):
            self.mod.sweep_local_backups()
            self.assertEqual(self.mod.api_backup_delete("web")[1], 409)
        self.assertFalse(prior.removed)
        self.assertIn("web", self.state["rollbacks"])

    def test_requested_retention_survives_health_confirmation(self):
        backup = self.prior()
        backup.health = "starting"
        self.state["backup_enabled"] = True
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assertEqual(self.state["rollbacks"]["web"]["reason"], "retention")
        backup.health = "healthy"
        self.assertEqual(self.mod._sweep_backups(self.d, self.state["rollbacks"], "local", False), [])
        self.assertIs(self.d.registry["web_old"], self.live)

    def test_remote_healthy_rollback_honours_global_window(self):
        import datetime
        self.prior()
        remote = {"rollbacks": self.state.pop("rollbacks"), "history": []}
        self.state.update(backup_enabled=True, backup_hours=72)
        with mock.patch.object(self.mod, "load_hosts", return_value=[{"id": "remote", "url": "sample"}]), \
                mock.patch.object(self.mod, "load_host_state", return_value=remote), \
                mock.patch.object(self.mod, "save_host_state"):
            self._run(self.mod.apply_rollback, self.d, "web", "remote")
        record = remote["rollbacks"]["web"]
        self.assertEqual(record["reason"], "retention")
        start, end = (datetime.datetime.fromisoformat(record[k].rstrip("Z"))
                      for k in ("backed_up_at", "expires_at"))
        self.assertAlmostEqual((end - start).total_seconds(), 72 * 3600, delta=1)
        self.assertIs(self.d.registry["web_old"], self.live)

    def test_health_only_hold_still_expires_early(self):
        backup = self.prior()
        backup.health = "starting"
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assertEqual(self.state["rollbacks"]["web"]["reason"], "health")
        backup.health = "healthy"
        self.assertEqual(self.mod._sweep_backups(self.d, self.state["rollbacks"], "local", False), ["web"])
        self.assertTrue(self.live.removed)

    def review(self, cid=None, host="local"):
        with mock.patch.object(self.mod, "_client_for_host", return_value=self.d), \
                mock.patch.object(self.mod, "load_state", return_value=self.state), \
                mock.patch.object(self.mod, "save_state"), \
                mock.patch.object(self.mod, "AUTH_ENABLED", False):
            client = self.mod.app.test_client()
            url = "/api/backup/web/review?host=" + host
            return client.get(url) if cid is None else client.post(url, json={"container_id": cid})

    def test_legacy_review_requires_confirmation_and_restores_access(self):
        prior = self.prior()
        record = {"expires_at": "2000", "reason": "health"}
        self.state["rollbacks"]["web"] = record
        self.assertEqual(self.mod._legacy_backups(self.state), {"web"})
        response = self.review()
        self.assertEqual(response.get_json()["container_id"], prior.id)
        self.assertNotIn("container_id", record)
        self.assertFalse(self.mod._verified_backup(prior, "web", record))
        self.assertEqual(self.review(prior.id).status_code, 200)
        linked = self.state["rollbacks"]["web"]
        self.assertTrue(self.mod._verified_backup(prior, "web", linked))
        self.assertFalse(self.mod._legacy_backups(self.state))
        self.assertEqual(linked["reason"], "retention")
        self.assertEqual(self.mod._sweep_backups(self.d, {"web": linked}, "local", False), [])
        self._run(self.mod.apply_rollback, self.d, "web")
        self.assertIs(self.d.registry["web"], prior)

    def test_legacy_review_refuses_mismatches_and_active_containers(self):
        prior = self.prior()
        self.assertEqual(self.review(prior.id).status_code, 409)
        self.state["rollbacks"]["web"] = {"expires_at": "2999"}
        seen = self.review().get_json()["container_id"]
        prior.id = "swapped"
        self.assertEqual(self.review(seen).status_code, 409)
        prior.status = "running"
        self.assertEqual(self.review(prior.id).status_code, 409)
        prior.status = "exited"
        prior.labels[self.mod._BACKUP_OF_LABEL] = "elsewhere"
        self.assertEqual(self.review(prior.id).status_code, 409)
        prior.labels.clear()
        self.state["pending_operations"] = {"web": {"id": "another"}}
        self.assertEqual(self.review(prior.id).status_code, 409)
        self.assertNotIn("container_id", self.state["rollbacks"]["web"])

    def test_remote_legacy_confirmation_updates_only_the_host_record(self):
        prior = self.prior()
        remote = {"rollbacks": {"web": {"expires_at": "2999"}}}
        with mock.patch.object(self.mod, "load_hosts", return_value=[{"id": "storage"}]), \
                mock.patch.object(self.mod, "load_host_state", return_value=remote), \
                mock.patch.object(self.mod, "save_host_state") as save:
            self.assertEqual(self.review(prior.id, "storage").status_code, 200)
            save.assert_called_once_with("storage", remote)
        self.assertEqual(remote["rollbacks"]["web"]["container_id"], prior.id)
        self.assertEqual(remote["rollbacks"]["web"]["expires_at"], "2999")

    def test_status_shows_unverified_backup_then_enables_rollback_after_review(self):
        prior = self.prior()
        self.state["rollbacks"]["web"] = {"expires_at": "2999"}
        self.state["deferred"] = {}
        m = self.mod
        with mock.patch.object(m, "AUTH_ENABLED", False), \
                mock.patch.object(m, "load_state", return_value=self.state), \
                mock.patch.object(m, "load_hosts", return_value=[]), \
                mock.patch.object(m.docker, "from_env", return_value=self.d), \
                mock.patch.object(m, "get_notify_info", return_value={}), \
                mock.patch.object(m, "_next_check_time", return_value=None), \
                mock.patch.object(m, "is_locally_built", return_value=False), \
                mock.patch.object(m, "get_local_image_size", return_value=1):
            client = m.app.test_client()
            before = client.get("/api/status").get_json()
            self.assertNotIn("error", before)
            self.assertEqual(before["hosts"][0]["backup_reviews"], ["web"])
            self.assertFalse(before["containers"][0]["has_rollback"])
            self.assertEqual(self.review(prior.id).status_code, 200)
            after = client.get("/api/status").get_json()
            self.assertEqual(after["hosts"][0]["backup_reviews"], [])
            self.assertTrue(after["containers"][0]["has_rollback"])
