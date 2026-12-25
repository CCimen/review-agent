"""Check release promotion for Pages and optionally describe the upstream stable images."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

from validate_release_tag import is_release_tag


def gh(*args: str) -> str:
    return subprocess.check_output(["gh", *args], text=True, timeout=30).strip()


def qualified_revision(tag: str) -> str:
    if not is_release_tag(tag):
        raise ValueError("Invalid release tag")
    repo = "repos/" + os.environ["GH_REPO"]
    sha = gh("api", f"{repo}/commits/{tag}", "--jq", ".sha")
    # A previous success must not mask an unfinished or failed release for this tag.
    run = gh(
        "api",
        "--method",
        "GET",
        f"{repo}/actions/workflows/release-image.yml/runs",
        "-f",
        "event=release",
        "-f",
        f"branch={tag}",
        "-f",
        "per_page=1",
        "--jq",
        '.workflow_runs[0] | "\\(.id) \\(.head_sha) \\(.status) \\(.conclusion)"',
    )
    run_id, _, state = run.partition(" ")
    if (
        not re.fullmatch("[0-9a-f]{40}", sha)
        or not run_id.isdigit()
        or state != f"{sha} completed success"
    ):
        raise ValueError(
            f"{tag} has no successful release run for its current revision"
        )
    promotion = gh(
        "api",
        f"{repo}/actions/runs/{run_id}/jobs",
        "--jq",
        '[.jobs[] | select(.name == "Publish qualified version tags") | .conclusion] | join(" ")',
    )
    if promotion != "success":
        raise ValueError(f"{tag} did not promote both images")
    return sha


def stable_snapshot() -> dict[str, str]:
    tag = gh("release", "view", "--json", "tagName", "--jq", ".tagName")
    if "-" in tag:
        raise ValueError("Expected a stable version")
    sha = qualified_revision(tag)

    def asset(name: str) -> str:
        return gh("release", "download", tag, "--pattern", name, "--output", "-")

    if asset("SOURCE-SHA.txt") != sha:
        raise ValueError("Release evidence does not match the promoted revision")
    rows = [line.split() for line in asset("IMAGE-DIGESTS.txt").splitlines()]

    def manifest(role: str) -> str:
        (row,) = [fields for fields in rows if fields[:2] == [role, "manifest"]]
        _, _, tagged, pinned = row
        image = f"ghcr.io/ccimen/{role}"
        if tagged != f"{image}:{tag}" or not re.fullmatch(
            re.escape(image) + "@sha256:[0-9a-f]{64}", pinned
        ):
            raise ValueError(f"Unexpected {role} manifest")
        return pinned

    return {
        "version": tag,
        "revision": sha,
        "runtime_image": manifest("review-agent"),
        "admin_image": manifest("review-agent-admin"),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    if sys.argv[1:] == ["--stable"]:
        print(json.dumps(stable_snapshot()))
    else:
        qualified_revision(sys.argv[1])
