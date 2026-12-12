"""The page says when something fails, and does not undo another browser's language choice."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")


def _extract(pattern):
    m = re.search(pattern, INDEX, re.S)
    assert m, pattern
    return m.group(0)


def _fn(name):
    return _extract(r"  (?:async )?function %s\([^)]*\) \{.*?\n  \}\n" % name)


PRELUDE = """
const out = {alerts: [], posts: [], classes: []};
const t = (k, v) => k + (v && v.time ? ' ' + v.time : '');
const uiLocale = () => 'en-GB';
const showAlert = async m => { out.alerts.push(m); };
const els = {};
const el = id => els[id] || (els[id] = {textContent: '', on: false, classList: {
  add() { els[id].on = true; }, remove() { els[id].on = false; }}});
const document = {getElementById: el};
"""


def _run(body):
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(PRELUDE + body)
        path = f.name
    try:
        r = subprocess.run(["node", path], capture_output=True, text=True, encoding="utf-8", timeout=30)
    finally:
        Path(path).unlink(missing_ok=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class OfflineBannerTests(unittest.TestCase):
    def test_it_names_what_cannot_be_reached_and_goes_away_again(self):
        out = _run(_extract(r"// <offline>.*?// </offline>") + """
const seen = () => [el('offline-banner').on, el('offline-banner').textContent];
showOffline('app');    out.first = seen();
clearOffline();        out.cleared = seen()[0];
showOffline('docker'); out.later = seen();
console.log(JSON.stringify(out));
""")
        self.assertEqual(out["first"], [True, "⚠️ banner.offline_app"], "nothing loaded yet, so no time")
        self.assertFalse(out["cleared"])
        self.assertTrue(out["later"][0])
        self.assertRegex(out["later"][1], r"^⚠️ banner\.offline_docker banner\.offline_stale \d\d:\d\d$")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class FailedActionTests(unittest.TestCase):
    def test_a_refused_or_unsent_request_is_reported(self):
        out = _run(_extract(r"// <api-action>.*?// </api-action>") + """
let mode;
const fetch = async () => {
  if (mode === 'offline') throw new Error('offline');
  if (mode === 'ok') return {ok: true, status: 200, json: async () => ({ok: true})};
  return {ok: false, status: 409, json: async () => ({error: 'busy'})};
};
(async () => {
  out.results = [];
  for (mode of ['ok', 'refused', 'offline']) out.results.push(await apiAction('/x', {}));
  console.log(JSON.stringify(out));
})();
""")
        self.assertEqual(out["results"], [{"ok": True}, None, None])
        self.assertEqual(out["alerts"], ["alert.request_failed\n\nbusy", "alert.request_failed"])

    def test_a_failed_check_leaves_the_button_usable(self):
        out = _run(_extract(r"// <api-action>.*?// </api-action>") + "\n" + _fn("triggerCheck") + """
let currentTab = 'update', allSystem = null, checkRunning = false, sysCheckRunning = false;
const applyCheckBanners = () => {}, loadSettings = () => {}, fetchStatus = () => { out.fetched = true; };
const fetch = async () => { throw new Error('offline'); };
(async () => { await triggerCheck(); out.running = checkRunning; console.log(JSON.stringify(out)); })();
""")
        self.assertFalse(out["running"])
        self.assertEqual(len(out["alerts"]), 1)
        self.assertNotIn("fetched", out)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class LanguageOnLoadTests(unittest.TestCase):
    def posted(self, mode):
        out = _run(_fn("initApp") + """
let _settings = {};
const loadSettings = async () => {}, fetchStatus = () => {};
const I18N = {applyI18n() {}, getLangMode: () => '%s', setLanguage: m => m === 'auto' ? 'de' : m};
const fetch = async (url, o) => { out.posts.push(JSON.parse(o.body)); };
(async () => { await initApp(); console.log(JSON.stringify(out)); })();
""" % mode)
        return out["posts"]

    def test_auto_does_not_clear_a_language_chosen_elsewhere(self):
        self.assertEqual(self.posted("auto"), [{"client_lang": "de"}])

    def test_a_chosen_language_is_still_saved(self):
        self.assertEqual(self.posted("zh-CN"), [{"ui_language": "zh-CN"}])


if __name__ == "__main__":
    unittest.main()
