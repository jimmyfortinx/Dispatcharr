#!/usr/bin/env python3
"""Split the backend test packages into CI shards of similar duration.

    ci_test_shards.py            print every shard name as a JSON list
    ci_test_shards.py <shard>    print the test labels of one shard

A test package that no named shard lists runs in the ``other`` shard, so a new
package is always tested without editing this file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_backend_test_labels import labels_for_changed_paths  # noqa: E402

CATCH_ALL = "other"

# Grouped by measured duration, about one minute of tests each (2026-12).
NAMED_SHARDS: dict[str, tuple[str, ...]] = {
    "m3u-vod": ("apps.m3u.tests", "apps.vod.tests"),
    "epg-proxy": (
        "apps.epg.tests",
        "apps.proxy.tests",
        "apps.proxy.live_proxy.tests",
        "apps.proxy.vod_proxy.tests",
    ),
    "channels-output": (
        "apps.accounts.tests",
        "apps.backups.tests",
        "apps.channels.tests",
        "apps.output.tests",
        "apps.timeshift.tests",
    ),
}


def build_shards(labels: list[str]) -> dict[str, list[str]]:
    """Return the labels of each shard, without empty shards."""
    named = {label for group in NAMED_SHARDS.values() for label in group}
    shards = {
        name: [label for label in labels if label in group]
        for name, group in NAMED_SHARDS.items()
    }
    shards[CATCH_ALL] = [label for label in labels if label not in named]
    return {name: group for name, group in shards.items() if group}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    shards = build_shards(labels_for_changed_paths([], full_suite=True))
    if not argv:
        print(json.dumps(list(shards)))
        return 0
    if len(argv) != 1 or argv[0] not in shards:
        print(f"Usage: ci_test_shards.py [{'|'.join(shards)}]", file=sys.stderr)
        return 2
    print(" ".join(shards[argv[0]]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
