"""Recent Updates drops a failure once a later update of that container worked."""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(encoding="utf-8")


def row(n, status, container="web", day=1, **kw):
    return dict(n=n, container=container, status=status, image="img",
                updated_at=f"2026-01-{day:02d}T00:00:00.000000Z", **kw)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ResolvedFailureTests(unittest.TestCase):
    def kept(self, *history):
        block = re.search(r"// <history-filter>.*?// </history-filter>", PAGE, re.S).group(0)
        script = (block + "\nconsole.log(JSON.stringify(withoutResolvedFailures("
                  + json.dumps(history) + ").map(h => h.n)));")
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                             encoding="utf-8", timeout=30, check=True)
        return json.loads(out.stdout)

    def test_failure_followed_by_success_is_dropped(self):
        self.assertEqual(self.kept(row(1, "success", day=2), row(2, "error: rate limit")), [1])

    def test_failure_after_the_last_success_stays(self):
        self.assertEqual(self.kept(row(1, "error: x", day=2), row(2, "success")), [1, 2])

    def test_another_container_or_host_does_not_resolve_it(self):
        self.assertEqual(self.kept(row(1, "success", container="db", day=2),
                                   row(2, "success", day=2, host_id="vps"),
                                   row(3, "error: x")), [1, 2, 3])

    def test_a_rollback_or_recovery_is_not_an_update(self):
        rollback = dict(row(1, "success", day=3), image="↩ rollback")
        recovery = row(2, "success", day=2, recovery="kept")
        self.assertEqual(self.kept(rollback, recovery, row(3, "error: x")), [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
