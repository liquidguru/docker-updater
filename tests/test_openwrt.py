"""OpenWrt routers in the System tab: the one-line command a router's locked SSH key runs
(contrib/dock-owrtstatus.command), how the app turns its output into "what is out of date", and the rule that
nothing here may install. Also the "already updated"
wording when a Linux machine's own automatic updates got there first."""

import glob
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_sysupdate import SysBase

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which("sh")

COMMAND_FILE = ROOT / "contrib" / "dock-owrtstatus.command"
COMMAND = COMMAND_FILE.read_text(encoding="utf-8").strip()
FIXED_PATH = "PATH=/usr/sbin:/usr/bin:/sbin:/bin; "
# The command pins PATH to the router's real directories; a test needs its fake apk found first.
TESTABLE = COMMAND.replace(FIXED_PATH, "")

# What `apk upgrade --simulate` prints on a router (apk-tools 3), plus lines that must never get through.
SIM = """\
WARNING: This simulation might not reliable as a preupgrade is available.
( 1/5) Upgrading dnsmasq (2.93-r4 -> 2.93-r5)
( 2/5) Upgrading libiwinfo-data (2026.11.28~c67b30a5-r1 -> 2026.12.16~fddb8642-r1)
( 3/5) Upgrading kmod-8021q (6.12.112-r1 -> 6.12.113-r1)
( 4/5) Upgrading evil";rm (1 -> 2)
( 5/5) Upgrading ok-pkg (1.0 -> 2.0"x)
OK: 61.2 MiB in 211 packages
"""

# The same, with only well-formed steps: what a router normally prints.
SIM_OK = """\
WARNING: This simulation might not reliable as a preupgrade is available.
(1/3) Upgrading dnsmasq (2.93-r4 -> 2.93-r5)
(2/3) Upgrading libiwinfo-data (2026.11.28~c67b30a5-r1 -> 2026.12.16~fddb8642-r1)
(3/3) Upgrading kmod-8021q (6.12.112-r1 -> 6.12.113-r1)
OK: 61.2 MiB in 211 packages
"""

FAKE_APK = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *" update") [ -n "$FAKE_UPDATE_FAIL" ] && { echo "ERROR: DNS lookup error"; exit 1; }
              echo "OK: 11016 distinct packages available"; exit 0 ;;
  *"upgrade --simulate"*) cat "$FAKE_SIM"; exit "${FAKE_RC:-0}" ;;
esac
echo "unexpected apk call: $*" >&2
exit 9
"""


@unittest.skipUnless(SH, "needs a POSIX sh")
class RouterCommandTests(unittest.TestCase):
    """The command a router's locked SSH key runs (contrib/dock-owrtstatus.command), under a real sh."""

    def run_command(self, sim=SIM, rc=0, update_fail=False, env_extra=None):
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d, "bin")
            fake.mkdir()
            apk = fake / "apk"
            apk.write_text(FAKE_APK, encoding="utf-8", newline="\n")
            apk.chmod(apk.stat().st_mode | stat.S_IEXEC)
            Path(d, "sim.txt").write_text(sim, encoding="utf-8", newline="\n")
            env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_SIM=str(Path(d, "sim.txt")), FAKE_LOG=str(Path(d, "calls.log")), FAKE_RC=str(rc))
            if update_fail:
                env["FAKE_UPDATE_FAIL"] = "1"
            env.update(env_extra or {})
            before = set(glob.glob("/tmp/dock-owrt.*"))
            r = subprocess.run([str(SH), "-c", TESTABLE], capture_output=True, text=True, env=env, timeout=60)
            calls = Path(d, "calls.log").read_text(encoding="utf-8").splitlines() if Path(d, "calls.log").exists() else []
            leftovers = set(glob.glob("/tmp/dock-owrt.*")) - before
        return r, calls, leftovers

    def test_it_prints_the_marked_sections_apk_update_and_the_simulation(self):
        r, _, _ = self.run_command()
        self.assertEqual(r.returncode, 0, r.stderr)
        markers = [ln for ln in r.stdout.splitlines() if ln.startswith("##")]
        self.assertEqual(markers, ["##v1", "##release", "##model", "##host", "##update", "##updaterc=0",
                                   "##simulate", "##simrc=0", "##end"])
        self.assertIn("OK: 11016 distinct packages available", r.stdout)
        self.assertIn("Upgrading dnsmasq (2.93-r4 -> 2.93-r5)", r.stdout)

    def test_it_only_refreshes_a_private_cache_and_simulates(self):
        _, calls, leftovers = self.run_command()
        self.assertEqual(len(calls), 2, calls)
        for call in calls:
            self.assertIn("--cache-dir /tmp/dock-owrt.", call)
        self.assertTrue(calls[0].endswith(" update"), calls)
        self.assertTrue(calls[1].endswith(" upgrade --simulate"), calls)
        self.assertEqual(leftovers, set(), "the private cache is removed afterwards")

    def test_what_the_ssh_client_sends_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d, "pwned")
            _, calls, _ = self.run_command(env_extra={"SSH_ORIGINAL_COMMAND": f"touch {marker}; apk add evil"})
            self.assertFalse(marker.exists())
        self.assertEqual(len(calls), 2)

    def test_it_fits_inside_command_quotes_on_one_line_and_can_only_call_those_two_apk_commands(self):
        self.assertEqual(len(COMMAND_FILE.read_text(encoding="utf-8").splitlines()), 1, "one line")
        self.assertNotIn('"', COMMAND, "it is pasted inside command=\"...\" in the key file")
        self.assertLess(len(COMMAND), 1000)
        for forbidden in ("apk add", "apk del", "apk fix", "apk cache", "reboot", "sysupgrade", "opkg", "eval ",
                          "uci ", "SSH_ORIGINAL_COMMAND", "rm -rf /"):
            self.assertNotIn(forbidden, COMMAND, forbidden)
        self.assertEqual(COMMAND.count("apk "), 2)
        self.assertEqual(COMMAND.count("apk --cache-dir $C update"), 1)
        self.assertEqual(COMMAND.count("apk --cache-dir $C upgrade --simulate"), 1)

    def test_it_pins_a_trusted_path_sets_a_private_umask_and_cleans_up_without_carrying_on_after_a_signal(self):
        self.assertIn(FIXED_PATH, COMMAND)
        self.assertTrue(COMMAND.startswith("umask 077; "))
        self.assertIn("trap 'rm -rf $C' EXIT;", COMMAND)
        self.assertIn("trap 'exit 1' HUP INT TERM PIPE;", COMMAND)      # a signal or a vanished client ends the command, then EXIT cleans up
        self.assertNotIn("EXIT HUP", COMMAND, "a signal trap that only cleans up would let the command carry on")

    def test_a_client_that_has_gone_away_does_not_leave_the_private_cache_behind(self):
        # Regression: killed by SIGPIPE when it next wrote, the shell skipped its cleanup and left the cache in RAM.
        with tempfile.TemporaryDirectory() as d:
            fake = Path(d, "bin")
            fake.mkdir()
            apk = fake / "apk"
            apk.write_text(FAKE_APK, encoding="utf-8", newline="\n")
            apk.chmod(apk.stat().st_mode | stat.S_IEXEC)
            Path(d, "sim.txt").write_text(SIM_OK, encoding="utf-8", newline="\n")
            env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_SIM=str(Path(d, "sim.txt")), FAKE_LOG=str(Path(d, "calls.log")))
            before = set(glob.glob("/tmp/dock-owrt.*"))
            p = subprocess.Popen([str(SH), "-c", TESTABLE], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
            assert p.stdout is not None
            p.stdout.close()                       # the reader is gone before the command prints anything
            p.wait(timeout=60)
            self.assertEqual(set(glob.glob("/tmp/dock-owrt.*")) - before, set())

    def test_a_failed_refresh_skips_the_simulation_and_reports_its_exit_status(self):
        r, calls, leftovers = self.run_command(update_fail=True)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("##updaterc=1", r.stdout)
        self.assertNotIn("##simrc", r.stdout)
        self.assertEqual(leftovers, set())

    def test_a_failed_simulation_reports_its_exit_status(self):
        r, _, _ = self.run_command(sim="ERROR: unable to select packages\n", rc=1)
        self.assertIn("##simrc=1", r.stdout)

    def test_the_command_file_uses_unix_line_endings(self):
        self.assertNotIn(b"\r", COMMAND_FILE.read_bytes())


def router_text(upgrades=(), update="OK: 11016 distinct packages available", update_rc=0, simulate_ok=True,
                sim_rc=0, end=True, ops=None,
                release="DISTRIB_ID='OpenWrt'\nDISTRIB_RELEASE='25.12.6'\nDISTRIB_DESCRIPTION='OpenWrt 25.12.6 r33311-981c978eff'\n",
                model="GL.iNet GL-MT6000", host="liquidMod"):
    """What the command prints. `ops` replaces the numbered lines of the simulation (to try odd ones)."""
    sim = ["WARNING: This simulation might not reliable as a preupgrade is available."]
    if ops is None:
        ops = [f"({i:>2}/{len(upgrades)}) Upgrading {n} ({a} -> {b})" for i, (n, a, b) in enumerate(upgrades, 1)]
    sim += ops
    sim.append("OK: 61.2 MiB in 211 packages" if simulate_ok else "ERROR: unable to select packages:\n  foo (no such package)")
    out = (f"##v1\n##release\n{release}##model\n{model}\n##host\n{host}\n##update\n{update}\n##updaterc={update_rc}\n"
           "##simulate\n")
    if update_rc == 0:
        out += "\n".join(sim) + f"\n##simrc={sim_rc}\n"
    return out + ("##end\n" if end else "")


class RouterReplyTests(SysBase):
    def parse(self, **kw):
        return self.mod._sys_parse_status(router_text(**kw), "openwrt")

    def test_upgrades_become_packages_in_the_shape_the_tab_already_shows(self):
        info = self.parse(upgrades=[("dnsmasq", "2.93-r4", "2.93-r5"), ("procd", "1-r1", "1-r2")])
        self.assertEqual([(p["name"], p["from"], p["to"]) for p in info["packages"]],
                         [("dnsmasq", "2.93-r4", "2.93-r5"), ("procd", "1-r1", "1-r2")])
        self.assertTrue(all(p["security"] is False and p["held_back"] is False for p in info["packages"]))

    def test_a_package_whose_name_starts_with_a_digit_after_a_hyphen_keeps_its_name(self):
        info = self.parse(upgrades=[("kmod-8021q", "6.12.112-r1", "6.12.113-r1")])
        self.assertEqual(info["packages"][0]["name"], "kmod-8021q")

    def test_it_is_a_read_only_machine_with_nothing_to_reboot_from_here(self):
        info = self.parse()
        self.assertEqual((info["kind"], info["read_only"], info["reboot_required"], info["stale"]),
                         ("openwrt", True, False, False))
        self.assertEqual(info["os"], "OpenWrt 25.12.6 r33311-981c978eff · GL.iNet GL-MT6000")
        self.assertEqual(info["hostname"], "liquidMod")
        self.assertEqual(info["packages"], [])

    def test_missing_release_or_model_still_works(self):
        info = self.parse(release="", model="")
        self.assertEqual(info["os"], "OpenWrt")

    def test_the_command_s_real_output_is_understood(self):
        # Whatever the command prints with the repository's fake apk goes through the real parser.
        if not SH:
            self.skipTest("needs a POSIX sh")
        with tempfile.TemporaryDirectory() as d:
            apk = Path(d, "apk")
            apk.write_text(FAKE_APK, encoding="utf-8", newline="\n")
            apk.chmod(apk.stat().st_mode | stat.S_IEXEC)
            Path(d, "sim.txt").write_text(SIM_OK, encoding="utf-8", newline="\n")
            env = dict(os.environ, PATH=f"{d}{os.pathsep}{os.environ.get('PATH', '')}",
                       FAKE_SIM=str(Path(d, "sim.txt")), FAKE_LOG=str(Path(d, "calls.log")))
            out = subprocess.run([str(SH), "-c", TESTABLE], capture_output=True, text=True, env=env, timeout=60).stdout
        info = self.mod._sys_parse_status(out, "openwrt")
        self.assertEqual([p["name"] for p in info["packages"]], ["dnsmasq", "libiwinfo-data", "kmod-8021q"])

    def test_a_step_with_an_odd_name_or_version_is_an_error_not_a_silently_dropped_row(self):
        for bad in ('( 1/1) Upgrading evil";rm (1 -> 2)', "( 1/1) Upgrading <script> (1 -> 2)",
                    "( 1/1) Upgrading -rf (1 -> 2)", "( 1/1) Upgrading ok (1 -> 2 3)",
                    "( 1/1) Upgrading x 1 -> 2"):
            with self.assertRaisesRegex(ValueError, "could not be read completely", msg=bad):
                self.parse(ops=[bad])

    def test_every_numbered_step_must_be_accounted_for(self):
        good = ["( 1/3) Upgrading a (1-r1 -> 1-r2)", "( 2/3) Upgrading b (1-r1 -> 1-r2)", "( 3/3) Upgrading c (1-r1 -> 1-r2)"]
        self.assertEqual(len(self.parse(ops=good)["packages"]), 3)
        for bad in (good[:2], [good[0], good[2], good[1].replace("2/3", "2/4")], good + [good[0]]):
            with self.assertRaisesRegex(ValueError, "could not be read completely"):
                self.parse(ops=bad)

    def test_new_dependencies_and_other_steps_are_shown_never_hidden(self):
        info = self.parse(ops=["(1/3) Installing libnew (2.0-r1)", "(2/3) Upgrading dnsmasq (2.93-r4 -> 2.93-r5)",
                               "(3/3) Purging oldthing (1.0-r1)"])
        self.assertEqual([(p["name"], p["from"], p["to"]) for p in info["packages"]],
                         [("libnew", "", "2.0-r1"), ("dnsmasq", "2.93-r4", "2.93-r5"), ("oldthing", "", "purging")])

    def test_a_simulation_with_steps_but_none_it_recognises_is_never_up_to_date(self):
        with self.assertRaises(ValueError):
            self.parse(ops=["( 1/21) !!! something new (x)"])

    def test_text_for_the_page_is_reduced_to_plain_characters(self):
        info = self.parse(host="mod<img src=x onerror=alert(1)>", model="GL.iNet <b>X</b>")
        self.assertNotIn("<", info["hostname"] + info["os"])

    def test_an_error_or_a_cut_short_answer_is_an_error_not_a_pass(self):
        with self.assertRaisesRegex(ValueError, "refresh its package lists: ERROR: DNS lookup error"):
            self.parse(update="ERROR: DNS lookup error", update_rc=1)
        with self.assertRaisesRegex(ValueError, "package lists"):
            self.parse(update="2 errors; 11016 distinct packages available", update_rc=1)   # a repository did not answer
        with self.assertRaisesRegex(ValueError, "package lists"):
            self.parse(update_rc=1)                       # a bad exit status is enough, whatever the text says
        with self.assertRaisesRegex(ValueError, "work out its upgrades"):
            self.parse(simulate_ok=False, sim_rc=1)
        with self.assertRaisesRegex(ValueError, "work out its upgrades"):
            self.parse(sim_rc=1)                          # an OK: line with a bad exit status is still a failure
        with self.assertRaisesRegex(ValueError, "incomplete reply"):
            self.parse(end=False)
        with self.assertRaisesRegex(ValueError, "incomplete reply"):
            self.mod._sys_parse_status("", "openwrt")

    def test_sections_must_appear_exactly_once_and_in_order(self):
        good = router_text()
        with self.assertRaisesRegex(ValueError, "incomplete reply"):
            self.mod._sys_parse_status(good.replace("##end\n", "##end\n##end\n"), "openwrt")
        with self.assertRaisesRegex(ValueError, "incomplete reply"):
            self.mod._sys_parse_status(good.replace("##model\n", "##host\n##model\n", 1), "openwrt")

    def test_credentials_in_a_repository_url_never_reach_the_page(self):
        with self.assertRaises(ValueError) as cm:
            self.parse(update="ERROR: https://user:s3cret@example.com/x/packages.adb: DNS lookup error", update_rc=1)
        self.assertNotIn("s3cret", str(cm.exception))
        self.assertNotIn("user", str(cm.exception))

    def test_a_numbered_step_that_does_not_fit_the_grammar_is_an_error_not_ignored(self):
        # Codex's example: a formatting change must not turn into an empty, "clean" list.
        for odd in ("(1/ 1) Upgrading musl (1.2.6-r3 -> 1.2.6-r7)", "(1 of 1) Upgrading musl (1 -> 2)",
                    "(1/1)Upgrading musl (1 -> 2)", "( 1/1 ) Upgrading musl (1 -> 2)", "(x) Upgrading musl (1 -> 2)"):
            with self.assertRaisesRegex(ValueError, "could not be read completely", msg=odd):
                self.parse(ops=[odd])

    def test_a_huge_declared_total_cannot_exhaust_memory(self):
        import time
        started = time.time()
        with self.assertRaisesRegex(ValueError, "could not be read completely"):
            self.parse(ops=["(1/1000000000) Upgrading musl (1-r1 -> 1-r2)"])
        with self.assertRaisesRegex(ValueError, "could not be read completely"):
            self.parse(ops=["(1/" + "9" * 5000 + ") Upgrading musl (1-r1 -> 1-r2)"])
        self.assertLess(time.time() - started, 2)

    def test_the_framing_must_be_exactly_as_expected(self):
        good = router_text()
        cases = {
            "a repeated status": good.replace("##simrc=0\n", "##simrc=1\n##simrc=0\n"),
            "a status after the end": good + "##simrc=0\n",
            "content after the end": good + "Upgrading evil (1 -> 2)\n",
            "an unknown marker": good.replace("##host\n", "##hosts\n"),
            "a marker repeated": good.replace("##model\n", "##model\n##model\n"),
            "no version marker": good.replace("##v1\n", ""),
            "stray text before the first marker": "Welcome to the router\n" + good,
            "a status in the wrong place": good.replace("##updaterc=0\n", "").replace("##simulate\n", "##simulate\n##updaterc=0\n"),
            "the simulation status missing": good.replace("##simrc=0\n", ""),
        }
        for label, text in cases.items():
            with self.assertRaisesRegex(ValueError, "incomplete reply", msg=label):
                self.mod._sys_parse_status(text, "openwrt")

    def test_a_failed_refresh_is_framed_without_a_simulation_and_reads_as_that_error(self):
        with self.assertRaisesRegex(ValueError, "refresh its package lists"):
            self.parse(update="ERROR: DNS lookup error", update_rc=1)
        # ...but a refresh that worked must have been followed by a simulation
        with self.assertRaisesRegex(ValueError, "incomplete reply"):
            self.mod._sys_parse_status("##v1\n##release\n##model\n##host\n##update\nOK: 1 distinct packages available\n"
                                       "##updaterc=0\n##simulate\n##end\n", "openwrt")

    def test_a_cut_off_simulation_or_reply_is_never_read_as_complete(self):
        long_sim = [f"({i}/3000) Upgrading p{i} (1-r1 -> 1-r2)" for i in range(1, 2001)]
        with self.assertRaisesRegex(ValueError, "too long"):
            self.parse(ops=long_sim)
        with self.assertRaisesRegex(ValueError, "too large"):
            self.mod._sys_parse_status("x" * 500_000, "openwrt")

    def test_the_summary_lines_must_have_the_expected_shape(self):
        with self.assertRaisesRegex(ValueError, "package lists"):
            self.parse(update="OK: something else entirely")
        text = router_text().replace("OK: 61.2 MiB in 211 packages", "OK: fine")
        with self.assertRaisesRegex(ValueError, "work out its upgrades"):
            self.mod._sys_parse_status(text, "openwrt")

    def test_upgrading_and_installing_need_their_version_shapes(self):
        for bad in ("(1/1) Upgrading musl", "(1/1) Upgrading musl (1.2)", "(1/1) Installing musl",
                    "(1/1) Installing musl (1 -> 2)"):
            with self.assertRaisesRegex(ValueError, "could not be read completely", msg=bad):
                self.parse(ops=[bad])

    def test_a_url_in_an_error_is_cut_down_to_its_host(self):
        with self.assertRaises(ValueError) as cm:
            self.parse(update="ERROR: https://dl.example.org/a/b.adb?token=SECRET&x=1: DNS lookup error", update_rc=1)
        message = str(cm.exception)
        self.assertIn("dl.example.org", message)
        for hidden in ("SECRET", "token", "/a/b", "https"):
            self.assertNotIn(hidden, message)

    def test_a_pending_apk_self_upgrade_is_flagged(self):
        self.assertTrue(self.parse(upgrades=[("dnsmasq", "1-r1", "1-r2")])["preupgrade"])    # the builder includes the real warning
        text = router_text().replace("WARNING: This simulation might not reliable as a preupgrade is available.\n", "")
        self.assertFalse(self.mod._sys_parse_status(text, "openwrt")["preupgrade"])

    def test_a_new_set_of_upgrades_changes_the_fingerprint(self):
        a = self.mod._sys_fingerprint(self.parse(upgrades=[("dnsmasq", "1", "2")]))
        b = self.mod._sys_fingerprint(self.parse(upgrades=[("dnsmasq", "1", "3")]))
        self.assertNotEqual(a, b)
        self.assertEqual(self.mod._sys_fingerprint(self.parse()), "")

    def test_the_notification_names_the_packages(self):
        info = self.parse(upgrades=[("dnsmasq", "1", "2")])
        title, body = self.mod._sys_notification({"id": "r", "name": "liquidMod"}, info)
        self.assertIn("liquidMod", title)
        self.assertIn("dnsmasq", body)

    def test_an_apt_machines_reply_is_still_parsed_as_json(self):
        from tests.test_sysupdate import status_json
        self.assertEqual(self.mod._sys_parse_status(status_json([]))["hostname"], "myserver")


VERSIONS = {"stable": "25.12.6", "final": ["25.12.6", "25.12.5", "25.12.0", "24.10.8", "24.10.7", "23.05.6"]}


class FirmwareTests(SysBase):
    """A newer OpenWrt release than the router runs is announced, never installed."""

    def fw(self, release, versions=VERSIONS):
        return self.mod._owrt_firmware(release, versions)

    def test_current_is_quiet(self):
        self.assertIsNone(self.fw("25.12.6"))

    def test_a_newer_release_in_the_same_series_is_announced(self):
        v = dict(VERSIONS, final=["25.12.7"] + VERSIONS["final"], stable="25.12.7")
        self.assertEqual(self.fw("25.12.6", v), {"current": "25.12.6", "latest": "25.12.7", "new_series": False})

    def test_the_old_series_gets_its_own_latest_point_release_first(self):
        self.assertEqual(self.fw("24.10.7"), {"current": "24.10.7", "latest": "24.10.8", "new_series": False})

    def test_the_last_release_of_an_old_series_points_at_the_new_stable_series(self):
        self.assertEqual(self.fw("24.10.8"), {"current": "24.10.8", "latest": "25.12.6", "new_series": True})

    def test_a_release_candidate_moves_to_the_final_release(self):
        self.assertEqual(self.fw("25.12.0-rc1")["latest"], "25.12.6")

    def test_unknown_versions_and_a_missing_list_say_nothing(self):
        self.assertIsNone(self.fw("SNAPSHOT"))
        self.assertIsNone(self.fw(""))
        self.assertIsNone(self.fw("25.12.5", None))

    def test_the_release_is_read_from_the_routers_reply_and_odd_values_are_ignored(self):
        self.assertEqual(self.mod._sys_parse_status(router_text(), "openwrt")["release"], "25.12.6")
        odd = router_text(release="DISTRIB_RELEASE='SNAPSHOT'\nDISTRIB_DESCRIPTION='OpenWrt SNAPSHOT'\n")
        self.assertEqual(self.mod._sys_parse_status(odd, "openwrt")["release"], "")

    def test_the_list_is_fetched_validated_and_cached(self):
        class Resp:
            def __init__(self, body): self.raw = mock.Mock(read=lambda n, decode_content=True: body)
            def raise_for_status(self): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
        body = json.dumps({"stable_version": "25.12.6", "versions_list": ["25.12.6", "25.12.0-rc1", "x", 5]}).encode()
        self.mod._owrt_versions_cache.update(at=0.0, data=None)
        with mock.patch.object(self.mod.requests, "get", return_value=Resp(body)) as get:
            self.assertEqual(self.mod._owrt_versions(), {"stable": "25.12.6", "final": ["25.12.6"]})
            self.mod._owrt_versions()
        self.assertEqual(get.call_count, 1)

    def test_a_failed_fetch_never_breaks_the_check_and_is_not_retried_at_once(self):
        self.mod._owrt_versions_cache.update(at=0.0, data=None)
        with mock.patch.object(self.mod.requests, "get", side_effect=OSError("no route")) as get:
            self.assertIsNone(self.mod._owrt_versions())
            self.assertIsNone(self.mod._owrt_versions())
        self.assertEqual(get.call_count, 1)

    def test_a_check_stores_the_notice_and_it_is_announced_once(self):
        r = self.client.post("/api/sysupdate/targets", json={"name": "liquidMod", "kind": "openwrt",
                                                              "address": "root@192.168.1.254"})
        target = [x for x in self.mod.load_sys_targets() if x["id"] == r.get_json()["id"]][0]
        old = router_text(release="DISTRIB_RELEASE='24.10.8'\nDISTRIB_DESCRIPTION='OpenWrt 24.10.8'\n")
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, old, "")), \
             mock.patch.object(self.mod, "_owrt_versions", return_value=VERSIONS), \
             mock.patch.object(self.mod, "send_notification", return_value=True) as send:
            self.mod.check_system_updates(notify=True)
            self.mod.check_system_updates(notify=True)
        info = self.client.get("/api/sysupdate/targets").get_json()["targets"][0]["info"]
        self.assertEqual(info["firmware"]["latest"], "25.12.6")
        self.assertEqual(send.call_count, 1)
        self.assertIn("25.12.6", send.call_args.kwargs["title"])

    def test_the_banner_and_the_text_exist_in_all_languages(self):
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("info.firmware?.latest", html)
        messages = json.loads((ROOT / "static" / "i18n_messages.json").read_text(encoding="utf-8"))
        for lang in ("en", "zh-CN", "de"):
            for key in ("sys.owrt_firmware", "sys.owrt_firmware_series", "notify.sys_firmware_title",
                        "notify.sys_firmware"):
                self.assertTrue(messages[lang].get(key), f"{lang} {key}")


class RouterEndpointTests(SysBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(self.mod, "_owrt_versions", return_value=None)   # never touch the network
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_router(self):
        r = self.client.post("/api/sysupdate/targets", json={"name": "liquidMod", "kind": "openwrt",
                                                              "address": "root@192.168.1.254"})
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["id"]

    def test_kind_is_stored_and_listed(self):
        tid = self.add_router()
        target = [x for x in self.mod.load_sys_targets() if x["id"] == tid][0]
        self.assertEqual(target["kind"], "openwrt")
        self.assertEqual(self.client.get("/api/sysupdate/targets").get_json()["targets"][0]["kind"], "openwrt")

    def test_a_check_sends_status_never_refresh_and_never_a_package_name(self):
        tid = self.add_router()
        target = [x for x in self.mod.load_sys_targets() if x["id"] == tid][0]
        reply = router_text(upgrades=[("dnsmasq", "2.93-r4", "2.93-r5")])
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, reply, "")) as run:
            st = self.mod.check_system_target(target)
        self.assertEqual(run.call_args.args[1], ["status"])
        self.assertEqual(st["status"], "online")
        self.assertEqual([p["name"] for p in st["info"]["packages"]], ["dnsmasq"])
        self.assertTrue(self.client.get("/api/sysupdate/targets").get_json()["targets"][0]["info"]["read_only"])

    def test_a_router_that_cannot_reach_the_internet_shows_offline_with_the_reason(self):
        tid = self.add_router()
        target = [x for x in self.mod.load_sys_targets() if x["id"] == tid][0]
        reply = router_text(update="ERROR: DNS lookup error", update_rc=1)
        with mock.patch.object(self.mod, "_sys_run", return_value=(0, reply, "")):
            st = self.mod.check_system_target(target)
        self.assertEqual(st["status"], "offline")
        self.assertIn("DNS lookup error", st["last_error"])

    def test_nothing_can_be_installed_changelogged_or_rebooted_on_a_router(self):
        tid = self.add_router()
        with mock.patch.object(self.mod, "_sys_run") as run, mock.patch.object(self.mod.threading, "Thread") as th:
            self.assertEqual(self.client.post(f"/api/sysupdate/{tid}/upgrade",
                                              json={"packages": "all"}).status_code, 400)
            self.assertEqual(self.client.post(f"/api/sysupdate/{tid}/upgrade",
                                              json={"packages": ["dnsmasq"]}).status_code, 400)
            self.assertEqual(self.client.get(f"/api/sysupdate/{tid}/changelog/dnsmasq").status_code, 400)
            self.assertEqual(self.client.post(f"/api/sysupdate/{tid}/reboot",
                                              json={"confirm": True}).status_code, 400)
        run.assert_not_called()
        th.assert_not_called()

    def test_the_page_offers_the_router_kind_and_all_three_languages_have_its_text(self):
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="openwrt">', html)
        messages = json.loads((ROOT / "static" / "i18n_messages.json").read_text(encoding="utf-8"))
        for lang in ("en", "zh-CN", "de"):
            for key in ("sys.kind_owrt", "sys.owrt_readonly", "sys.update_in_openwrt"):
                self.assertTrue(messages[lang].get(key), f"{lang} {key}")


class AlreadyUpdatedTests(SysBase):
    """A Linux machine with unattended upgrades may install a package between the last check and the click."""

    def run_worker(self, lines, rc, pkgs):
        class FakePopen:
            def __init__(self, cmd, **kw):
                self.stdout = iter(lines)

            def wait(self):
                return rc

            def kill(self):
                pass

        mod = self.mod
        with mock.patch.object(mod.subprocess, "Popen", FakePopen), \
                mock.patch.object(mod, "check_system_target") as recheck:
            mod._sys_running.add("myserver")
            mod._run_system_upgrade({"id": "myserver", "address": "u@h", "port": 22}, pkgs)
        return mod._sys_logs["myserver"], recheck

    def test_a_package_the_machine_already_updated_is_not_reported_as_a_failure(self):
        log, recheck = self.run_worker(["refused: not upgradable: sudo\n"], 2, ["sudo"])
        text = "\n".join(log)
        self.assertNotIn("failed", text)
        self.assertIn("sudo is already up to date", text)
        self.assertIn("nothing to do", text)
        recheck.assert_called_once()                       # the list is re-read, so the row disappears
        self.assertNotIn("myserver", self.mod._sys_running)

    def test_with_several_packages_it_says_nothing_was_installed_and_what_to_do(self):
        log, _ = self.run_worker(["refused: not upgradable: sudo\n"], 2, ["sudo", "tzdata"])
        text = "\n".join(log)
        self.assertNotIn("failed", text)
        self.assertIn("nothing was installed", text)
        self.assertIn("press Update again", text)

    def test_any_other_refusal_or_failure_is_still_a_failure(self):
        for lines, rc in ((["refused: invalid package name: 'x y'\n"], 2), (["E: Unable to locate package\n"], 100),
                          (["refused: not upgradable: sudo\n"], 1)):
            log, _ = self.run_worker(lines, rc, ["sudo"])
            self.assertTrue(any(f"failed (exit status {rc})" in ln for ln in log), (lines, rc))
            self.mod._sys_logs.clear()


if __name__ == "__main__":
    unittest.main()
