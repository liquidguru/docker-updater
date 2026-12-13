"""Exercise the dashboard navigation code under Node with a small history stack."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

INDEX = (Path(__file__).resolve().parents[1] / "templates/index.html").read_text(encoding="utf-8")


class DashboardTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_history_reload_forward_and_disabled_tabs(self):
        navigation = INDEX[INDEX.index("  let tabsReady"):INDEX.index("  function renderContainerList")]
        harness = """
const assert = require('node:assert/strict');
const tabs = ['update', 'settings', 'backups', 'system'].map(tab => ({
  dataset: {tab}, style: {display: ''}, classList: {add(){},remove(){}}
}));
const document = {
  querySelectorAll: () => tabs, getElementById: () => ({style:{}}),
  querySelector: selector => tabs.find(el => selector.includes('"' + el.dataset.tab + '"'))
};
let changed;
const window = {addEventListener(event, fn) {assert.equal(event,'hashchange'); changed = fn;}};
const urls = ['#backups'];
let i = 0, currentTab = 'update', allContainers = [];
const location = {get hash() {return urls[i];}};
const history = {
  pushState(_, title, hash){ urls.splice(++i, Infinity, hash); },
  replaceState(_, title, hash){ urls[i] = hash; }
};
function applyCheckBanners() {}
function renderBackupsPanel() {}
function renderSettingsPanel() {}
function renderSystemPanel() {}
function renderContainerList() {}
function updateSelectionUI() {}
"""
        checks = """
restoreTab();
assert.equal(currentTab, 'update');
tabsReady = true;
restoreTab();
assert.equal(currentTab, 'backups');
switchTab('settings');
switchTab('settings');
switchTab('system');
assert.deepEqual(urls, ['#backups','#settings','#system']);
i--; changed(); assert.equal(currentTab, 'settings');
i--; changed(); assert.equal(currentTab, 'backups');
i++; changed(); assert.equal(currentTab, 'settings');
tabs[3].style.display = 'none';
i++; changed(); assert.equal(currentTab, 'update');
assert.deepEqual(urls, ['#backups','#settings','#update']);
urls[i] = '#bad"]'; changed(); assert.equal(location.hash, '#update');
urls[i] = ''; changed(); assert.equal(currentTab, 'update');
"""
        subprocess.run(["node", "-"], input=(harness + navigation + checks).encode(), check=True)

    def test_neutral_badges_use_the_main_text_colour(self):
        for selector in (".tab .badge", ".badge-unknown", ".host-chip", ".release-tag"):
            rule = re.search(re.escape(selector) + r"\s*\{([^}]+)\}", INDEX)
            self.assertIsNotNone(rule)
            self.assertIn("color:var(--text)", rule[1])
