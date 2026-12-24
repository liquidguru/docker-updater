"""Updating an OpenWrt router: the optional helper (contrib/dock-owrt) that a router's locked SSH key can
run instead of the one-line status command, and what the app lets you do with a router that has it."""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_openwrt import FAKE_APK, ROOT, SH, SIM_OK, router_text
from tests.test_sysupdate import SysBase

# SIM_OK without its "apk wants to upgrade itself first" warning, which stops an update.
SIM_NOW = "".join(SIM_OK.splitlines(keepends=True)[1:])
HELPER = ROOT / "contrib" / "dock-owrt"
SOURCE = HELPER.read_text(encoding="utf-8")


def fake(folder, name, body):
    f = Path(folder, name)
    f.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8", newline="\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


class Router:
    """The helper with its router paths moved into a temporary folder and fake commands first on PATH."""

    def __init__(self, sim):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = Path(self.tmp.name)
        for sub in ("bin", "etc/config", "etc/init.d", "run", "backups"):
            (d / sub).mkdir(parents=True)
        posix = d.as_posix()
        source = (SOURCE.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin\n", "")
                  .replace("RUN=/tmp/dock-owrt ", f"RUN={posix}/run ")
                  .replace("BACKUPS=/root/dock-owrt ", f"BACKUPS={posix}/backups ")
                  .replace("INITD=/etc/init.d\n", f"INITD={posix}/etc/init.d\n")
                  .replace("ETC=/etc\n", f"ETC={posix}/etc\n")
                  .replace("TEST_TRIES=32 ", "TEST_TRIES=2 ")
                  .replace("TEST_WAIT=15\n", "TEST_WAIT=0\n"))
        self.helper = d / "dock-owrt"
        self.helper.write_text(source, encoding="utf-8", newline="\n")
        (d / "sim.txt").write_text(sim, encoding="utf-8", newline="\n")
        self.bin = d / "bin"
        body = FAKE_APK.split("\n", 1)[1]
        fake(self.bin, "apk", body.replace(
            'case "$*" in', 'case "$*" in\n  *" upgrade") : >"$FAKE_DONE"; echo "OK: installed"; exit 0 ;;'))

    def run(self, command=None, args=(), env_extra=None):
        env = dict(os.environ, PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
                   FAKE_SIM=str(self.d / "sim.txt"), FAKE_LOG=str(self.d / "calls.log"),
                   FAKE_DONE=str(self.d / "installed"), FAKE_RC="0")
        env.pop("SSH_ORIGINAL_COMMAND", None)
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        env.update(env_extra or {})
        return subprocess.run([str(SH), str(self.helper), *args], capture_output=True, encoding="utf-8",
                              errors="replace", env=env, timeout=60)


@unittest.skipUnless(SH, "needs a POSIX sh")
class HelperCommandTests(unittest.TestCase):
    def router(self, sim=SIM_NOW):
        r = Router(sim)
        self.addCleanup(r.tmp.cleanup)
        return r

    def test_anything_but_the_four_commands_is_refused(self):
        r = self.router()
        for command in ("id", "status; id", "upgrade", "upgrade zz", "upgrade " + "A" * 64, "upgrade a b",
                        "_worker x", "reboot now", "log /etc/shadow", "*", "$(id)"):
            with self.subTest(command=command):
                out = r.run(command)
                self.assertEqual(out.returncode, 2, out.stdout)
                self.assertTrue(out.stdout.startswith("refused:"), out.stdout)
        self.assertFalse((r.d / "calls.log").exists())              # apk was never reached

    def test_status_is_what_the_app_reads_and_changes_nothing(self):
        r = self.router()
        out = r.run("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("##helper\nversion=1\nhealthy=1\nreboot=0\n##end\n", out.stdout)
        calls = (r.d / "calls.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([c.split()[-1] for c in calls], ["update", "--simulate"])

    def test_the_command_file_uses_unix_line_endings(self):
        self.assertNotIn(b"\r", HELPER.read_bytes())


@unittest.skipUnless(SH and shutil.which("flock") and shutil.which("sha256sum"), "needs flock (Linux)")
class HelperUpdateTests(SysBase):
    """A whole update under a real sh, with the router's tools faked."""

    def router(self, sim=SIM_NOW, dns_dies=False):
        r = Router(sim)
        self.addCleanup(r.tmp.cleanup)
        fake(r.bin, "df", 'echo h; echo "x 1 1 999999 1% /"')
        fake(r.bin, "ip", 'echo "default via 10.0.0.1"')
        fake(r.bin, "ping", "exit 0")
        fake(r.bin, "iw", "exit 0")
        fake(r.bin, "nft", "exit 1")
        fake(r.bin, "nslookup", '[ -n "$FAKE_DNS_DIES" ] && [ -f "$FAKE_DONE" ] && exit 1; exit 0')
        fake(r.bin, "sysupgrade", 'd=$(mktemp -d); mkdir -p "$d/etc/config"; : >"$d/etc/config/system"; '
                                  'tar -czf "$2" -C "$d" etc; rm -rf "$d"')
        r.env = {"FAKE_DNS_DIES": "1"} if dns_dies else {}
        return r

    def digest(self):
        reply = router_text(ops=[ln for ln in SIM_NOW.splitlines() if ln.startswith("(")])
        reply = reply.replace("WARNING: This simulation might not reliable as a preupgrade is available.\n", "")
        reply = reply.replace("##end\n", "##helper\nversion=1\nreboot=0\n##end\n")
        return self.mod._owrt_parse(reply)["digest"]

    def test_the_router_and_the_app_agree_on_what_will_be_installed(self):
        r = self.router()
        out = r.run(args=("_worker", self.digest()), env_extra=r.env)
        self.assertIn("##result=ok", out.stdout, out.stdout + out.stderr)
        self.assertTrue((r.d / "installed").exists())
        self.assertEqual(len(list((r.d / "backups").glob("settings-*.tar.gz"))), 1)
        self.assertFalse((r.d / "backups" / "unfinished").exists())

    def test_a_different_list_installs_nothing(self):
        r = self.router()
        out = r.run(args=("_worker", "0" * 64), env_extra=r.env)
        self.assertIn("##result=fail", out.stdout)
        self.assertFalse((r.d / "installed").exists())

    def test_removing_a_package_is_refused(self):
        r = self.router("(1/1) Purging dnsmasq (2.93-r4)\nOK: 61.2 MiB in 211 packages\n")
        out = r.run(args=("_worker", "0" * 64), env_extra=r.env)
        self.assertIn("would remove", out.stdout)
        self.assertFalse((r.d / "installed").exists())

    def test_no_backup_means_no_install(self):
        r = self.router()
        fake(r.bin, "sysupgrade", "exit 1")
        out = r.run(args=("_worker", self.digest()), env_extra=r.env)
        self.assertIn("backup failed", out.stdout)
        self.assertFalse((r.d / "installed").exists())

    def test_the_note_of_what_worked_stays_until_it_all_works_again(self):
        r = self.router(dns_dies=True)
        note = r.d / "backups" / "unfinished"
        r.run(args=("_worker", self.digest()), env_extra=r.env)
        self.assertIn("dns", note.read_text(encoding="utf-8").split())
        self.assertIn("healthy=0", r.run("status", env_extra=r.env).stdout)
        self.assertTrue(note.exists())
        self.assertIn("healthy=1", r.run("status").stdout)             # DNS is back
        self.assertFalse(note.exists())

    def test_a_retry_still_wants_what_worked_before_the_first_attempt(self):
        r = self.router(dns_dies=True)
        r.run(args=("_worker", self.digest()), env_extra=r.env)
        out = r.run(args=("_worker", self.digest()), env_extra=r.env)   # DNS is still down before this one
        self.assertIn("do not now: dns", out.stdout)

    def test_something_that_stops_working_fails_the_update_and_names_the_backup(self):
        r = self.router(dns_dies=True)
        out = r.run(args=("_worker", self.digest()), env_extra=r.env)
        self.assertIn("do not now: dns", out.stdout)
        self.assertIn("settings-", out.stdout)
        self.assertIn("##result=fail", out.stdout)


def updatable_reply(upgrades=(("luci-base", "1", "2"),), reboot=0, healthy=None):
    text = router_text(upgrades=list(upgrades)).replace(          # without the "apk first" warning
        "WARNING: This simulation might not reliable as a preupgrade is available.\n", "")
    extra = "" if healthy is None else f"healthy={healthy}\n"
    return text.replace("##end\n", f"##helper\nversion=1\nreboot={reboot}\n{extra}##end\n")


class RouterUpdateTests(SysBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(self.mod, "_owrt_versions", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def router(self, name="spare", host="10.0.0.2", reply=None):
        r = self.client.post("/api/sysupdate/targets",
                             json={"name": name, "kind": "openwrt", "address": f"root@{host}"})
        target = [x for x in self.mod.load_sys_targets() if x["id"] == r.get_json()["id"]][0]
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, reply or updatable_reply(), "")):
            self.mod.check_system_target(target)
        return target

    def view(self, tid):
        return [t for t in self.client.get("/api/sysupdate/targets").get_json()["targets"] if t["id"] == tid][0]

    def upgrade(self, tid, **body):
        body.setdefault("packages", "all")
        body.setdefault("digest", self.view(tid)["info"]["digest"])
        with mock.patch.object(self.mod.threading, "Thread") as thread:
            r = self.client.post(f"/api/sysupdate/{tid}/upgrade", json=body)
        return r, thread

    def test_only_a_router_with_the_helper_can_be_updated(self):
        plain = self.router(reply=router_text(upgrades=[("luci-base", "1", "2")]))
        info = self.view(plain["id"])["info"]
        self.assertEqual((info["read_only"], info["digest"]), (True, ""))
        r, thread = self.upgrade(plain["id"])
        self.assertEqual(r.status_code, 400)
        thread.assert_not_called()

    def test_update_all_starts_with_the_list_the_page_showed(self):
        t = self.router()
        self.assertFalse(self.view(t["id"])["info"]["read_only"])
        r, thread = self.upgrade(t["id"])
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(thread.call_args.kwargs["args"][1], self.view(t["id"])["info"]["digest"])

    def test_single_packages_and_a_stale_list_are_refused(self):
        t = self.router()
        self.assertEqual(self.upgrade(t["id"], packages=["luci-base"])[0].status_code, 400)
        self.assertEqual(self.upgrade(t["id"], digest="0" * 64)[0].status_code, 409)

    def test_only_one_router_updates_at_a_time(self):
        a, b = self.router(), self.router("main", "10.0.0.1")
        self.assertEqual(self.upgrade(a["id"])[0].status_code, 200)
        self.assertEqual(self.upgrade(b["id"])[0].status_code, 409)

    def test_a_router_set_to_wait_waits_until_the_other_has_passed(self):
        spare, main = self.router(), self.router("main", "10.0.0.1")
        r = self.client.post(f"/api/sysupdate/{main['id']}/after", json={"after": spare["id"]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.view(main["id"])["blocked_by"], "spare")
        self.assertEqual(self.upgrade(main["id"])[0].status_code, 409)
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, updatable_reply(()), "")):
            self.mod.check_system_target(spare)
        self.assertEqual(self.view(main["id"])["blocked_by"], "")
        self.assertEqual(self.upgrade(main["id"])[0].status_code, 200)

    def test_routers_cannot_wait_for_each_other(self):
        a, b = self.router(), self.router("main", "10.0.0.1")
        self.assertEqual(self.client.post(f"/api/sysupdate/{a['id']}/after", json={"after": b["id"]}).status_code, 200)
        for tid, after in ((b["id"], a["id"]), (a["id"], a["id"]), (a["id"], "nope")):
            self.assertEqual(self.client.post(f"/api/sysupdate/{tid}/after", json={"after": after}).status_code, 400)

    def test_a_failed_last_update_keeps_the_next_router_waiting(self):
        spare, main = self.router(), self.router("main", "10.0.0.1", reply=updatable_reply())
        self.client.post(f"/api/sysupdate/{main['id']}/after", json={"after": spare["id"]})
        st = self.mod.load_sys_state(spare["id"])
        st["info"]["packages"], st["last_update"] = [], {"ok": False}
        self.mod.save_sys_state(spare["id"], st)
        self.assertEqual(self.view(main["id"])["blocked_by"], "spare")

    def test_a_failure_clears_only_when_nothing_is_left_and_the_router_says_it_is_healthy(self):
        t = self.router()
        for upgrades, healthy, cleared in (((), None, False), ((), 0, False),
                                           ((("luci-base", "1", "2"),), 1, False), ((), 1, True)):
            st = self.mod.load_sys_state(t["id"])
            st["last_update"] = {"ok": False, "log": []}
            self.mod.save_sys_state(t["id"], st)
            reply = updatable_reply(upgrades, healthy=healthy)
            with mock.patch.object(self.mod, "_sys_run", return_value=(0, reply, "")):
                self.mod.check_system_target(t)
            with self.subTest(upgrades=upgrades, healthy=healthy):
                self.assertEqual("last_update" not in self.mod.load_sys_state(t["id"]), cleared)

    def test_wifi_and_connection_packages_are_labelled(self):
        routine = self.router()
        risky = self.router("main", "10.0.0.1", reply=updatable_reply([("wpad-basic-mbedtls", "1", "2")]))
        self.assertFalse(self.view(routine["id"])["info"]["risk"])
        self.assertTrue(self.view(risky["id"])["info"]["risk"])

    def test_reboot_is_offered_only_with_the_helper_and_only_when_confirmed(self):
        t = self.router(reply=updatable_reply(reboot=1))
        self.assertTrue(self.view(t["id"])["info"]["reboot_required"])
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, "rebooting\n", "")) as run:
            self.assertEqual(self.client.post(f"/api/sysupdate/{t['id']}/reboot", json={}).status_code, 400)
            run.assert_not_called()
            r = self.client.post(f"/api/sysupdate/{t['id']}/reboot", json={"confirm": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(run.call_args.args[1], ["reboot"])

    def run_update(self, target, output, after=(0, "", "")):
        self.mod._sys_running.add(target["id"])
        proc = mock.Mock()
        proc.stdout = iter(output)
        with mock.patch.object(self.mod.subprocess, "Popen", return_value=proc) as popen, \
             mock.patch.object(self.mod, "_sys_run", side_effect=[after, (0, updatable_reply(()), "")]
                               if after[1] else [(0, updatable_reply(()), "")]), \
             mock.patch.object(self.mod, "send_notification") as notify, \
             mock.patch.object(self.mod.time, "sleep"):
            self.mod._run_owrt_upgrade(target, "a" * 64)
        self.assertNotIn(target["id"], self.mod._sys_running)
        self.assertEqual(popen.call_args.args[0][-1], "upgrade " + "a" * 64)
        return self.mod.load_sys_state(target["id"])["last_update"], notify

    def test_a_passed_update_is_recorded_quietly(self):
        t = self.router()
        last, notify = self.run_update(t, ["▶ Installing\n", "##result=ok\n"])
        self.assertTrue(last["ok"])
        notify.assert_not_called()

    def test_a_failed_update_is_recorded_and_announced(self):
        t = self.router()
        last, notify = self.run_update(t, ["✘ these worked before the update and do not now: dns\n",
                                           "##result=fail\n"])
        self.assertFalse(last["ok"])
        self.assertIn("dns", notify.call_args.kwargs["body"])

    def test_a_dropped_connection_asks_the_router_how_it_ended(self):
        t = self.router()
        last, _ = self.run_update(t, ["▶ Installing\n"],
                                  after=(0, "▶ Installing\n✔ updated\n##result=ok\n##running=0\n", ""))
        self.assertTrue(last["ok"])
        self.assertIn("✔ updated", last["log"])


if __name__ == "__main__":
    unittest.main()
