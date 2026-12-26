import importlib.util
from pathlib import Path
from unittest import TestCase

from dispatcharr.test_discovery import iter_test_package_labels

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ci_test_shards.py"


def load_shards_script():
    spec = importlib.util.spec_from_file_location("ci_test_shards", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CiTestShardsTests(TestCase):
    def setUp(self):
        self.script = load_shards_script()

    def test_every_package_runs_in_exactly_one_shard(self):
        labels = iter_test_package_labels()
        shards = self.script.build_shards(labels)
        assigned = [label for group in shards.values() for label in group]
        self.assertEqual(sorted(assigned), sorted(labels))

    def test_a_new_package_runs_in_the_catch_all_shard(self):
        shards = self.script.build_shards(["apps.m3u.tests", "apps.brand_new.tests"])
        self.assertEqual(shards["m3u-vod"], ["apps.m3u.tests"])
        self.assertEqual(shards["other"], ["apps.brand_new.tests"])

    def test_empty_shards_are_dropped(self):
        shards = self.script.build_shards(["apps.m3u.tests"])
        self.assertEqual(shards, {"m3u-vod": ["apps.m3u.tests"]})
