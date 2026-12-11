"""Updating Docker replaces its socket; docker-updater exits so it is restarted onto the new one."""
import os
import unittest
from unittest import mock

from tests.app_loader import load_app_module


class SocketWatchTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app_module()
        self.watch = self.app._SocketWatch("/var/run/docker.sock")

    def run_ticks(self, dead, count, policy="unless-stopped", busy=False):
        with mock.patch.object(self.app, "_socket_is_dead", return_value=dead), \
             mock.patch.object(self.app, "_own_restart_policy", return_value=policy), \
             mock.patch.object(self.app, "_job_in_progress", return_value=busy), \
             mock.patch("builtins.print"):
            return [self.watch.tick() for _ in range(count)]

    def test_restarts_after_about_a_minute_without_docker(self):
        self.run_ticks(False, 1)
        self.assertEqual(self.run_ticks(True, 4), [False, False, False, True])

    def test_every_restarting_policy_counts(self):
        for policy in ("always", "unless-stopped", "on-failure"):
            self.watch = self.app._SocketWatch("x")
            self.run_ticks(False, 1, policy=policy)
            self.assertTrue(self.run_ticks(True, 4)[-1], policy)

    def test_a_short_outage_starts_the_count_again(self):
        self.run_ticks(False, 1)
        self.run_ticks(True, 3)
        self.run_ticks(False, 1)
        self.assertEqual(self.run_ticks(True, 3), [False, False, False])

    def test_never_restarts_if_docker_never_answered(self):
        # Otherwise a wrong socket setup would restart for ever.
        self.assertNotIn(True, self.run_ticks(True, 20))

    def test_never_restarts_without_a_restart_policy(self):
        # Exiting would leave docker-updater stopped.
        self.run_ticks(False, 1, policy="no")
        self.assertNotIn(True, self.run_ticks(True, 20))

    def test_not_in_a_container_never_restarts(self):
        self.run_ticks(False, 1, policy=None)
        self.assertNotIn(True, self.run_ticks(True, 20))

    def test_waits_for_a_running_job(self):
        self.run_ticks(False, 1)
        self.assertNotIn(True, self.run_ticks(True, 20, busy=True))
        self.assertEqual(self.run_ticks(True, 1), [True])


class JobInProgressTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app_module()

    def test_idle(self):
        self.assertFalse(self.app._job_in_progress())

    def test_container_update(self):
        self.app._update_running.add("web")
        self.assertTrue(self.app._job_in_progress())

    def test_system_update(self):
        self.app._sys_running.add("server")
        self.assertTrue(self.app._job_in_progress())

    def test_image_cleanup(self):
        self.app._prune_jobs["a"] = {"status": "running"}
        self.assertTrue(self.app._job_in_progress())
        self.app._prune_jobs["a"] = {"status": "done"}
        self.assertFalse(self.app._job_in_progress())

    def test_update_check(self):
        self.app._check_running = True
        self.assertTrue(self.app._job_in_progress())


class SocketPathTests(unittest.TestCase):
    def setUp(self):
        self.app = load_app_module()

    def path_for(self, value):
        with mock.patch.dict(os.environ, {"DOCKER_HOST": value}):
            return self.app._local_socket_path()

    def test_paths(self):
        self.assertEqual(self.path_for(""), "/var/run/docker.sock")
        self.assertEqual(self.path_for("unix:///run/user/1000/docker.sock"),
                         "/run/user/1000/docker.sock")

    def test_a_tcp_docker_is_not_watched(self):
        self.assertIsNone(self.path_for("tcp://proxy:2375"))

    def dead_after(self, error):
        sock = mock.Mock()
        sock.connect.side_effect = error
        with mock.patch.object(self.app.socket, "AF_UNIX", 1, create=True), \
             mock.patch.object(self.app.socket, "socket", return_value=sock):
            return self.app._socket_is_dead("x")

    def test_only_a_refused_or_missing_socket_is_dead(self):
        self.assertTrue(self.dead_after(ConnectionRefusedError()))
        self.assertTrue(self.dead_after(FileNotFoundError()))
        self.assertFalse(self.dead_after(None))
        self.assertFalse(self.dead_after(TimeoutError()))
        self.assertFalse(self.dead_after(PermissionError()))


if __name__ == "__main__":
    unittest.main()
