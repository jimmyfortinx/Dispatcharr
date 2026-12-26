import importlib.util
import json
import subprocess
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "watch_deploy.py"
WANTED, UNRELATED, NEWER = "a" * 40, "b" * 40, "c" * 40


def load_script():
    spec = importlib.util.spec_from_file_location("watch_deploy", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_run(run_id, sha, minute):
    return {
        "databaseId": run_id,
        "headSha": sha,
        "createdAt": f"2026-12-26T15:{minute:02d}:00Z",
        "url": f"https://example.com/{run_id}",
    }


def make_state(status="completed", conclusion="success", **jobs):
    return {
        "status": status,
        "conclusion": conclusion,
        "jobs": [
            {"name": name.replace("_", "-"), "databaseId": 9, "conclusion": result}
            for name, result in jobs.items()
        ],
    }


PUBLISHED = make_state(publish_app="success")


class WatchDeployTests(TestCase):
    """Run the watcher against a fake GitHub, a fake app and a fake clock."""

    def setUp(self):
        self.script = load_script()
        self.runs = [make_run(1, WANTED, 0)]
        self.states = {1: PUBLISHED}
        self.ancestry = {}
        self.live = ["20261226150005"]
        self.log = ""
        self.lines = []
        self.now = 0
        for name, fake in (
            ("gh", self.fake_gh),
            ("live_build", self.fake_live_build),
            ("say", self.lines.append),
        ):
            patcher = patch.object(self.script, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(self.script, "time")
        clock = patcher.start()
        self.addCleanup(patcher.stop)
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self.fake_sleep

    def fake_sleep(self, seconds):
        self.now += seconds

    def fake_live_build(self, url):
        return self.live.pop(0) if len(self.live) > 1 else self.live[0]

    def fake_gh(self, *args):
        if args[:2] == ("run", "list"):
            runs = sorted(self.runs, key=lambda run: -run["databaseId"])
            if "--commit" in args:
                commit = args[args.index("--commit") + 1]
                runs = [run for run in runs if run["headSha"] == commit]
            return json.dumps(runs)
        if args[:2] == ("run", "view"):
            return json.dumps(self.states[int(args[4])])
        if "/compare/" in args[1]:
            return self.ancestry[args[1].rsplit("...", 1)[1]] + "\n"
        return self.log

    def watch(self):
        with self.assertRaises(self.script.Finished) as caught:
            self.script.watch("owner/repo", WANTED, "https://example.com")
        return caught.exception.code, str(caught.exception)

    def test_waits_for_the_old_build_to_be_replaced(self):
        self.live = ["20261226140000", "", "20261226150005"]
        code, message = self.watch()
        self.assertEqual(code, self.script.LIVE)
        self.assertIn(WANTED[:12], message)
        self.assertEqual(self.live, ["20261226150005"])

    def test_newer_live_build_with_the_commit_is_live(self):
        self.runs.append(make_run(2, NEWER, 10))
        self.ancestry[NEWER] = "ahead"
        self.live = ["20261226151005"]
        self.assertEqual(self.watch()[0], self.script.LIVE)

    def test_newer_live_build_without_the_commit_is_not_live(self):
        self.runs.append(make_run(2, UNRELATED, 10))
        self.ancestry[UNRELATED] = "diverged"
        self.live = ["20261226151005"]
        code, message = self.watch()
        self.assertEqual(code, self.script.NOT_LIVE)
        self.assertIn("does not contain", message)

    def test_follows_a_replacement_that_contains_the_commit(self):
        self.runs.append(make_run(2, NEWER, 10))
        self.ancestry[NEWER] = "ahead"
        self.states = {1: make_state(conclusion="cancelled"), 2: PUBLISHED}
        self.live = ["20261226150005", "20261226151005"]
        code, message = self.watch()
        self.assertEqual(code, self.script.LIVE)
        self.assertIn(NEWER[:12], message)

    def test_does_not_follow_a_replacement_without_the_commit(self):
        self.runs.append(make_run(2, UNRELATED, 10))
        self.ancestry[UNRELATED] = "diverged"
        self.states = {1: make_state(conclusion="cancelled"), 2: PUBLISHED}
        self.live = ["20261226151005"]
        code, message = self.watch()
        self.assertEqual(code, self.script.NOT_LIVE)
        self.assertIn("REPLACED", message)

    def test_first_failed_job_ends_the_watch_with_its_tests(self):
        self.states = {1: make_state("in_progress", "", backend_tests="failure")}
        self.log = (
            "2026-12-26T15:01:00.1Z ok\n"
            "2026-12-26T15:01:00.2Z \x1b[31mFAIL: test_x (apps.m3u.tests.T.test_x)\x1b[0m\n"
        )
        with patch("builtins.print") as printed:
            code, _ = self.watch()
        self.assertEqual(code, self.script.FAILED)
        printed.assert_called_once_with(
            "  FAIL: test_x (apps.m3u.tests.T.test_x)", flush=True
        )

    def test_commit_without_pipeline_is_reported(self):
        self.runs = []
        self.assertEqual(self.watch()[0], self.script.USAGE)

    def test_every_wait_has_an_end(self):
        with self.subTest("pipeline never ends"):
            self.states = {1: make_state("in_progress", "")}
            self.assertEqual(self.watch()[0], self.script.NOT_LIVE)
        with self.subTest("cancelled without a newer run"):
            self.states = {1: make_state(conclusion="cancelled")}
            self.assertEqual(self.watch()[0], self.script.NOT_LIVE)
        with self.subTest("app never updates"):
            self.states = {1: PUBLISHED}
            self.live = ["20261226140000"]
            self.assertEqual(self.watch()[0], self.script.NOT_LIVE)


class GhRequestTests(TestCase):
    def test_stalled_request_returns_after_the_time_limit(self):
        script = load_script()
        expired = subprocess.TimeoutExpired("gh", script.REQUEST_TIMEOUT)
        with patch.object(script.subprocess, "run", side_effect=expired) as run:
            self.assertIsNone(script.gh("run", "list"))
        self.assertEqual(run.call_args.kwargs["timeout"], script.REQUEST_TIMEOUT)
