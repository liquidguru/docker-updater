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



@unittest.skipUnless(shutil.which("node"), "node is not installed")
class BackupReviewTests(unittest.TestCase):
    def test_offline_backup_and_interruption_are_counted_and_reviewable(self):
        out = _run("\n".join(_fn(fn) for fn in (
            "sysArg", "esc", "renderBackupsPanel", "reviewRecovery", "updateTabCounts")) + """
const allContainers = [], allHosts = [{id:'local', name:'Local', pending_recovery:['web'],
  offline_backups:[{name:'parked',image:'image:latest',host_id:'local',host_name:'Local'}]}];
const multiHost = false, allImages = null, allSystem = null, currentTab = 'update';
const sysPendingCount = () => 0;
el('tab-images').style = {};
el('tab-system').style = {};
const fetchStatus = async () => {out.refreshed = true;};
const showConfirm = async () => true;
const fetch = async (url, opts) => {
  if (opts.method === 'POST') out.posts.push([url, JSON.parse(opts.body)]);
  return {ok:true,json:async () => ({current:'new',original:'old'})};
};
(async () => {
  renderBackupsPanel();
  updateTabCounts(allContainers, allHosts);
  out.html = el('backups-panel').innerHTML;
  out.count = el('tab-count-backups').textContent;
  await reviewRecovery('web');
  console.log(JSON.stringify(out));
})();
""")
        self.assertEqual(out["count"], 2)
        self.assertIn("parked", out["html"])
        self.assertNotIn("openCtrLogs", out["html"])
        self.assertIn("btn.recovery", out["html"])
        self.assertEqual(out["posts"], [["/api/recovery/web", {"current": "new", "original": "old"}]])
        self.assertTrue(out["refreshed"])

    def test_review_shows_no_destructive_controls_and_only_binds_on_confirmation(self):
        out = _run("\n".join(_fn(fn) for fn in ("sysArg", "esc", "renderBackupsPanel", "reviewBackup")) + """
const allHosts = [{id: 'storage', name: 'Storage & Media', backup_reviews: ['web']}];
const allContainers = [];
const fetchStatus = async () => {out.refresh = true;};
let accept = false;
const showConfirm = async () => accept;
const fetch = async (url, opts) => {
  if (opts.method === 'POST') out.posts.push([url, JSON.parse(opts.body)]);
  return {ok: true, json: async () => ({container_id: 'id-1', image: 'image:tag'})};
};
(async () => {
  renderBackupsPanel();
  out.panel = el('backups-panel').innerHTML;
  await reviewBackup('web', 'storage', 'Storage & Media');
  out.cancelled = out.posts.length;
  accept = true;
  await reviewBackup('web', 'storage', 'Storage & Media');
  console.log(JSON.stringify(out));
})();
""")
        self.assertIn("web_old · Storage &amp; Media", out["panel"])
        self.assertIn("btn.review_backup", out["panel"])
        self.assertNotIn("confirmDeleteBackup", out["panel"])
        self.assertNotIn("confirmRollback", out["panel"])
        self.assertEqual(out["cancelled"], 0)
        self.assertEqual(out["posts"], [["/api/backup/web/review?host=storage", {"container_id": "id-1"}]])
        self.assertTrue(out["refresh"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ChangelogMarkdownTests(unittest.TestCase):
    """Release notes come from whoever publishes the image, so they are untrusted."""

    def _render(self, payload):
        return _run(_fn("renderMarkdown") + """
out.html = renderMarkdown(%s);
console.log(JSON.stringify(out));
""" % json.dumps(payload))["html"]

    def test_link_url_cannot_break_out_of_the_href(self):
        for payload in (
            '[x](https://example.test/" onmouseover="document.title=1)',
            "[x](https://example.test/' onmouseover='document.title=1)",
        ):
            html = self._render(payload)
            # The whole tag must be href + the two fixed attributes, with no
            # raw quote inside the href value that could start a new attribute.
            self.assertRegex(html, r"""^<a href="[^"']*" target="_blank" rel="noopener">x</a>$""")

    def test_normal_links_and_markup_still_render(self):
        html = self._render("## Title\n**bold** [notes](https://github.com/o/r/releases/tag/v1)\n- item")
        self.assertIn("<strong>Title</strong>", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn('<a href="https://github.com/o/r/releases/tag/v1" target="_blank" rel="noopener">notes</a>', html)
        self.assertIn("• item", html)

    def test_html_tags_are_still_escaped(self):
        self.assertIn("&lt;img src=x onerror=1&gt;", self._render("<img src=x onerror=1>"))


if __name__ == "__main__":
    unittest.main()
