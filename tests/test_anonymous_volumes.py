"""Volumes Docker named itself must follow a container through a recreate.

An image's VOLUME line, `-v /path` and a volume mount with no source are only
named in the top-level Mounts. Recreating from HostConfig alone started the new
container on empty volumes.
"""

import unittest
from unittest import mock

from tests.test_safety import FakeContainer, FakeDocker, SafetyTestBase


def volume(name, dest, rw=True):
    return {"Type": "volume", "Name": name, "Destination": dest, "RW": rw}


class KeepAnonymousVolumesTests(SafetyTestBase):
    def keep(self, hostconfig, mounts):
        return self.mod._keep_anonymous_volumes({"HostConfig": hostconfig, "Mounts": mounts})

    def test_image_volume_is_named(self):
        out = self.keep({"Binds": ["/srv:/srv"]},
                        [volume("f00d", "/data"), {"Type": "bind", "Destination": "/srv"}])
        self.assertEqual(out["Binds"], ["/srv:/srv", "f00d:/data"])

    def test_read_only_stays_read_only(self):
        self.assertEqual(self.keep({}, [volume("f00d", "/data", rw=False)])["Binds"],
                         ["f00d:/data:ro"])

    def test_named_volumes_are_not_listed_twice(self):
        out = self.keep({"Binds": ["cfg:/config/"], "Mounts": [
            {"Type": "volume", "Source": "db", "Target": "/db"}]},
            [volume("cfg", "/config"), volume("db", "/db")])
        self.assertEqual(out["Binds"], ["cfg:/config/"])
        self.assertEqual(out["Mounts"][0]["Source"], "db")

    def test_mount_without_a_source_gets_the_volume_it_was_given(self):
        hostconfig = {"Mounts": [{"Type": "volume", "Target": "/m"}]}
        out = self.keep(hostconfig, [volume("f00d", "/m")])
        self.assertEqual(out["Mounts"], [{"Type": "volume", "Target": "/m", "Source": "f00d"}])
        self.assertIsNone(out["Binds"])
        self.assertNotIn("Source", hostconfig["Mounts"][0])   # inspect output left alone

    def test_other_settings_are_untouched(self):
        out = self.keep({"Memory": 5, "Binds": None}, [])
        self.assertEqual(out, {"Memory": 5, "Binds": None, "Mounts": None})


class WithVolume(FakeContainer):
    @property
    def attrs(self):
        a = super().attrs
        a["Mounts"] = [volume("f00d", "/data")]
        return a


class UpdateKeepsVolumesTests(SafetyTestBase):
    def test_update_mounts_the_same_volume(self):
        d = FakeDocker(self.mod)
        d.registry["db"] = WithVolume(d.registry, "db", image_id="sha256:old")
        binds = []

        def host_config(**kw):
            binds.append(kw["binds"])
            return {}

        def create(**kw):
            d.new(kw["name"], status="created", image_id="sha256:new")
            return {"Id": "cid-" + kw["name"]}

        d.api.create_host_config.side_effect = host_config
        d.api.create_container.side_effect = create
        d.api.start = lambda cid: d.by_id(cid).start()
        d.api.pull.return_value = iter([{"status": "Status: Downloaded newer image"}])
        d.images.get = lambda ref: mock.Mock(id="sha256:new", attrs={"RootFS": {"Layers": ["x"]}})
        self._run(self.mod.apply_update, d, "db")
        self.assertEqual(binds, [["f00d:/data"]], "\n".join(self._logs()))


if __name__ == "__main__":
    unittest.main()
