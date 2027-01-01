"""Propose the latest published Tuya Local release, without merging or deploying."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from http.client import HTTPSConnection
from typing import Any

FORK = "Muriel2Horak/tuya-local"
SOURCE = "make-all/tuya-local"
BASE = "stable"
API = Callable[..., Any]


def github(path: str, **payload: str) -> Any:
    """Use a fixed API host and the ephemeral workflow token."""
    client = HTTPSConnection("api.github.com", timeout=30)
    headers = {
        "User-Agent": "tuya-local-release-review",
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Content-Type": "application/json",
    }
    try:
        client.request(
            "POST" if payload else "GET",
            "/repos/" + path,
            body=json.dumps(payload) if payload else None,
            headers=headers,
        )
        response = client.getresponse()
        if response.status not in (200, 201):
            raise RuntimeError(f"GitHub API {response.status} for {path}")
        return json.load(response)
    finally:
        client.close()


def propose(api: API) -> int | None:
    """Create one immutable source branch per release and one review PR."""
    release = api(f"{SOURCE}/releases/latest")
    tag = release["tag_name"]
    if (
        release["draft"]
        or release["prerelease"]
        or not re.fullmatch(r"\d{4}\.\d{1,2}\.\d+(?:-rel)?", tag)
    ):
        raise ValueError("Unexpected upstream release")
    sha = api(f"{SOURCE}/commits/{tag}")["sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Unexpected upstream commit")
    diff = api(f"{FORK}/compare/{BASE}...{sha}")
    print(f"Release {tag} at {sha}, incoming commits: {diff['ahead_by']}")
    if diff["ahead_by"] == 0:
        return None
    branch = f"upstream/{tag}"
    owner = FORK.split("/", maxsplit=1)[0]
    pulls = api(f"{FORK}/pulls?base={BASE}&head={owner}:{branch}&state=all")
    if pulls:
        if pulls[0]["head"]["sha"] != sha:
            raise ValueError("Refusing to overwrite an existing PR")
        print(f"Existing review #{pulls[0]['number']} ({pulls[0]['state']})")
        return int(pulls[0]["number"]) if pulls[0]["state"] == "open" else None
    ref = f"refs/heads/{branch}"
    matches = api(f"{FORK}/git/matching-refs/heads/{branch}")
    old = [item["object"]["sha"] for item in matches if item["ref"] == ref]
    if not old:
        api(f"{FORK}/git/refs", ref=ref, sha=sha)
    elif old != [sha]:
        raise ValueError("Refusing to replace an existing release branch")
    result = api(
        f"{FORK}/pulls",
        head=branch,
        base=BASE,
        title=f"Review Tuya Local {tag}",
        body=(
            f"- Inspect https://github.com/{SOURCE}/releases/tag/{tag}\n"
            f"- Verify upstream commit `{sha}` and the merged test run.\n"
            "- Preserve registry identities and optional meter polling.\n"
            "- Use a merge commit to retain release ancestry.\n"
            "- Review manually before merging. Deployment is separate."
        ),
    )
    return int(result["number"])


def main() -> None:
    """Never target upstream or run a publishing job from a feature branch."""
    if (
        os.environ.get("GITHUB_REPOSITORY") != FORK
        or os.environ.get("GITHUB_REF") != f"refs/heads/{BASE}"
    ):
        raise RuntimeError("Unexpected repository or branch")
    number = propose(github)
    if number:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(f"pr={number}\n")
        print(f"https://github.com/{FORK}/pull/{number}")


if __name__ == "__main__":
    main()
