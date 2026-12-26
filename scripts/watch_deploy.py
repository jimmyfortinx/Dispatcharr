#!/usr/bin/env python3
"""Wait until a commit pushed to dev is live, then exit once with the result.

    scripts/watch_deploy.py [commit]     (default: HEAD)

Run it in the background: it prints a line only when the state changes.
The live URL comes from DISPATCHARR_URL, or from the untracked git setting:

    git config dispatcharr.url https://dispatcharr.example.com

Exit codes: 0 live, 1 pipeline failed, 2 not live, 3 bad usage or no pipeline.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

LIVE, FAILED, NOT_LIVE, USAGE = 0, 1, 2, 3

WORKFLOW = "ci.yml"
PUBLISH_JOB = "publish-app"
RUN_APPEARS_TIMEOUT = 2 * 60
PIPELINE_TIMEOUT = 30 * 60
ROLLOUT_TIMEOUT = 20 * 60
POLL_SECONDS = 15
REQUEST_TIMEOUT = 30


class Finished(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def say(message: str) -> None:
    now = datetime.now(ZoneInfo("America/Toronto"))
    print(f"[{now:%H:%M:%S %Z}] {message}", flush=True)


def git(*args: str) -> str:
    result = subprocess.run(["git", *args], check=False, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def gh(*args: str) -> str | None:
    """Return the output of gh, or None when it fails or takes too long."""
    try:
        result = subprocess.run(
            ["gh", *args], check=False, capture_output=True, timeout=REQUEST_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace")


def dev_runs(repo: str, commit: str | None = None) -> list[dict]:
    """Return the dev pipeline runs, newest first."""
    args = ["run", "list", "-R", repo, "--workflow", WORKFLOW, "--branch", "dev"]
    args += ["--limit", "30", "--json", "databaseId,headSha,createdAt,url"]
    if commit:
        args += ["--commit", commit]
    return json.loads(gh(*args) or "[]")


def contains(repo: str, head: str, commit: str) -> bool | None:
    """Tell whether head includes commit, or None when GitHub does not answer."""
    if head == commit:
        return True
    status = gh("api", f"repos/{repo}/compare/{commit}...{head}", "--jq", ".status")
    return None if status is None else status.strip() in ("ahead", "identical")


def build_time(run: dict) -> str:
    """Return the run creation time in the format of the app build timestamp."""
    return re.sub(r"\D", "", run["createdAt"])


def live_build(url: str) -> str:
    """Return the build timestamp of the live app, or "" when it does not answer."""
    try:
        with urllib.request.urlopen(f"{url}/api/core/version/", timeout=10) as response:
            timestamp = str(json.load(response).get("timestamp"))
    except (OSError, ValueError, AttributeError):
        return ""
    return timestamp if re.fullmatch(r"\d{14}", timestamp) else ""


def failed_tests(repo: str, job_id: int) -> list[str]:
    path = f"repos/{repo}/actions/jobs/{job_id}/logs"
    # Recent gh versions refuse to print colored logs without the flag, older
    # ones do not know it.
    log = gh("api", "--allow-escape-sequences", path) or gh("api", path) or ""
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    lines = (re.sub(r"^\S+Z ", "", line) for line in log.splitlines())
    pattern = re.compile(r"(FAIL|ERROR): |\s*FAIL ")
    return sorted({line.strip() for line in lines if pattern.match(line)})[:20]


def wait_for_run(repo: str, commit: str) -> dict:
    deadline = time.monotonic() + RUN_APPEARS_TIMEOUT
    while True:
        runs = dev_runs(repo, commit)
        if runs:
            return runs[0]
        if time.monotonic() >= deadline:
            raise Finished(
                USAGE,
                f"No dev pipeline for {commit[:12]}. Is it the pushed commit, and does "
                "`gh auth status` work? A push that only changes .md files has none.",
            )
        time.sleep(5)


def wait_for_image(repo: str, commit: str, run: dict) -> dict:
    """Return the run that published an image with the commit."""
    deadline = time.monotonic() + PIPELINE_TIMEOUT
    while True:
        # A request that failed is retried at the next poll.
        state = json.loads(
            gh("run", "view", "-R", repo, str(run["databaseId"]),
               "--json", "status,conclusion,jobs") or "{}"
        )
        jobs = state.get("jobs", [])
        if any(j["name"] == PUBLISH_JOB and j["conclusion"] == "success" for j in jobs):
            return run

        failed = [j for j in jobs if j["conclusion"] in ("failure", "timed_out")]
        if failed:
            for job in failed:
                say(f"Failed job: {job['name']}")
                for line in failed_tests(repo, job["databaseId"]):
                    print(f"  {line}", flush=True)
            raise Finished(FAILED, f"PIPELINE FAILED for {run['headSha'][:12]}: {run['url']}")

        if state.get("status") == "completed":
            newer = [r for r in dev_runs(repo) if r["databaseId"] > run["databaseId"]]
            included = contains(repo, newer[0]["headSha"], commit) if newer else None
            if included:
                run = newer[0]
                say(f"Replaced by a newer push, now following {run['headSha'][:12]}: {run['url']}")
                continue
            if included is False:
                raise Finished(
                    NOT_LIVE,
                    f"REPLACED: {newer[0]['headSha'][:12]} was pushed without {commit[:12]}",
                )
            if state.get("conclusion") != "cancelled":
                raise Finished(
                    FAILED, f"PIPELINE ENDED without an image ({state['conclusion']}): {run['url']}"
                )
            # A cancelled run is normally followed by a newer one: keep looking.

        if time.monotonic() >= deadline:
            raise Finished(NOT_LIVE, f"TIMEOUT: no image after {PIPELINE_TIMEOUT // 60} min: {run['url']}")
        time.sleep(POLL_SECONDS)


def wait_for_rollout(repo: str, commit: str, run: dict, url: str) -> None:
    deadline = time.monotonic() + ROLLOUT_TIMEOUT
    while True:
        # The app is down for about a minute while its pod is replaced.
        live = live_build(url)
        if live and live >= build_time(run):
            # The pipeline stamps the build just after its run is created, and a
            # newer run cancels the previous one. So the newest run created
            # before the build is the one that made it.
            made_by = next((r for r in dev_runs(repo) if build_time(r) <= live), None)
            included = contains(repo, made_by["headSha"], commit) if made_by else None
            if included:
                raise Finished(LIVE, f"LIVE: {made_by['headSha'][:12]} runs as build {live}")
            if included is False:
                raise Finished(
                    NOT_LIVE,
                    f"REPLACED: live build {live} is {made_by['headSha'][:12]}, "
                    f"which does not contain {commit[:12]}",
                )
        if time.monotonic() >= deadline:
            raise Finished(
                NOT_LIVE,
                f"NOT LIVE after {ROLLOUT_TIMEOUT // 60} min: live build is "
                f"'{live or 'no answer'}', expected {build_time(run)} or later. "
                "Check Argo CD and the pod.",
            )
        time.sleep(POLL_SECONDS)


def watch(repo: str, commit: str, url: str) -> None:
    say(f"Commit {commit[:12]}: waiting for its pipeline")
    run = wait_for_run(repo, commit)
    say(f"Pipeline: {run['url']}")
    run = wait_for_image(repo, commit, run)
    say("Image published, waiting for the rollout")
    wait_for_rollout(repo, commit, run, url)


def main(argv: list[str]) -> int:
    try:
        name = argv[0] if argv else "HEAD"
        commit = git("rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
        if len(argv) > 1 or not commit:
            raise Finished(USAGE, f"Usage: watch_deploy.py [commit]. Unknown commit: {name}")
        url = os.environ.get("DISPATCHARR_URL") or git("config", "--get", "dispatcharr.url")
        if not url:
            raise Finished(USAGE, "Set DISPATCHARR_URL or run: git config dispatcharr.url <url>")
        origin = git("remote", "get-url", "origin")
        repo = re.sub(r"^(git@|https://)github\.com[:/]|\.git$", "", origin)
        watch(repo, commit, url.rstrip("/"))
    except Finished as result:
        say(str(result))
        return result.code
    raise AssertionError("watch() always raises Finished")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
