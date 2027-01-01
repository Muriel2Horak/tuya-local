"""Offline checks for proposing an upstream release for manual review."""

import json
from unittest.mock import Mock, call

import pytest

from util import sync_fork as sync

TAG = "2026.1.2-rel"
SHA = "a" * 40
OTHER_SHA = "b" * 40
BRANCH = f"upstream/{TAG}"
REF = f"refs/heads/{BRANCH}"
OWNER = sync.FORK.split("/")[0]
RELEASE = {"tag_name": TAG, "draft": False, "prerelease": False}
LATEST = f"{sync.SOURCE}/releases/latest"
COMMIT = f"{sync.SOURCE}/commits/{TAG}"
COMPARE = f"{sync.FORK}/compare/{sync.BASE}...{SHA}"
PULLS = f"{sync.FORK}/pulls"
REVIEWS = f"{PULLS}?base={sync.BASE}&head={OWNER}:{BRANCH}&state=all"
MATCHES = f"{sync.FORK}/git/matching-refs/heads/{BRANCH}"


@pytest.fixture(autouse=True)
def connection(monkeypatch):
    """Keep all HTTP calls in memory, including calls from the action entry point."""
    constructor = Mock()
    monkeypatch.setattr(sync, "HTTPSConnection", constructor)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    return constructor.return_value


def test_up_to_date(capsys):
    api = Mock(side_effect=[RELEASE, {"sha": SHA}, {"ahead_by": 0}])
    assert sync.propose(api) is None
    assert api.call_args_list == [call(LATEST), call(COMMIT), call(COMPARE)]
    assert "incoming commits: 0" in capsys.readouterr().out


@pytest.mark.parametrize("existing", [False, True])
def test_review_new_release(existing):
    # Matching refs may also include branches with a longer name.
    matches = [{"ref": REF + "-extra", "object": {"sha": OTHER_SHA}}]
    responses = [RELEASE, {"sha": SHA}, {"ahead_by": 2}, [], matches]
    expected = [call(LATEST), call(COMMIT), call(COMPARE), call(REVIEWS), call(MATCHES)]
    if existing:
        matches.append({"ref": REF, "object": {"sha": SHA}})
    else:
        responses.append({})
        expected.append(call(f"{sync.FORK}/git/refs", ref=REF, sha=SHA))
    api = Mock(side_effect=[*responses, {"number": 42}])

    assert sync.propose(api) == 42
    assert api.call_args_list[:-1] == expected
    assert api.call_args.args == (PULLS,)
    review = api.call_args.kwargs
    assert review["base"] == sync.BASE
    assert review["head"] == BRANCH
    assert TAG in review["title"]
    assert SHA in review["body"]
    assert f"{sync.SOURCE}/releases/tag/{TAG}" in review["body"]


@pytest.mark.parametrize("state", ["open", "closed"])
def test_existing_review_is_not_recreated(state, capsys):
    review = {"number": 42, "state": state, "head": {"sha": SHA}}
    api = Mock(side_effect=[RELEASE, {"sha": SHA}, {"ahead_by": 1}, [review]])
    assert sync.propose(api) == (42 if state == "open" else None)
    assert api.call_args_list == [
        call(LATEST),
        call(COMMIT),
        call(COMPARE),
        call(REVIEWS),
    ]
    assert f"#42 ({state})" in capsys.readouterr().out


def test_conflicting_review_head():
    review = {"head": {"sha": OTHER_SHA}}
    api = Mock(side_effect=[RELEASE, {"sha": SHA}, {"ahead_by": 1}, [review]])
    with pytest.raises(ValueError, match="existing PR"):
        sync.propose(api)
    assert api.call_args == call(REVIEWS)


def test_conflicting_release_branch():
    matches = [{"ref": REF, "object": {"sha": OTHER_SHA}}]
    api = Mock(side_effect=[RELEASE, {"sha": SHA}, {"ahead_by": 1}, [], matches])
    with pytest.raises(ValueError, match="existing release branch"):
        sync.propose(api)
    assert api.call_args == call(MATCHES)


@pytest.mark.parametrize(
    "change",
    [
        {"tag_name": "2026.1.2/other"},
        {"tag_name": "latest"},
        {"draft": True},
        {"prerelease": True},
    ],
)
def test_invalid_release(change):
    api = Mock(return_value=RELEASE | change)
    with pytest.raises(ValueError, match="upstream release"):
        sync.propose(api)
    api.assert_called_once_with(LATEST)


def test_invalid_commit():
    api = Mock(side_effect=[RELEASE | {"tag_name": "2026.12.3"}, {"sha": "abc"}])
    with pytest.raises(ValueError, match="upstream commit"):
        sync.propose(api)
    assert api.call_count == 2


@pytest.mark.parametrize(
    ("method", "status", "payload"),
    [("GET", 200, {}), ("POST", 201, {"head": BRANCH, "base": sync.BASE})],
)
def test_github_success(connection, method, status, payload):
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = b'{"number": 42}'
    assert sync.github(PULLS, **payload) == {"number": 42}
    connection.request.assert_called_once()
    request = connection.request.call_args
    assert request.args == (method, f"/repos/{PULLS}")
    assert request.kwargs["headers"]["Authorization"] == "Bearer test-token"
    body = request.kwargs["body"]
    if payload:
        assert json.loads(body) == payload
    else:
        assert body is None
    connection.close.assert_called_once_with()


def test_github_failure(connection):
    response = connection.getresponse.return_value
    response.status = 403
    with pytest.raises(RuntimeError, match="GitHub API 403"):
        sync.github(LATEST)
    response.read.assert_not_called()
    connection.close.assert_called_once_with()


@pytest.fixture
def action(monkeypatch, tmp_path):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_REPOSITORY", sync.FORK)
    monkeypatch.setenv("GITHUB_REF", f"refs/heads/{sync.BASE}")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    return output


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GITHUB_REPOSITORY", sync.SOURCE),
        ("GITHUB_REPOSITORY", "other/fork"),
        ("GITHUB_REF", "refs/heads/feature"),
        ("GITHUB_REF", f"refs/tags/{sync.BASE}"),
    ],
)
def test_action_rejects_other_repositories_and_refs(
    action, connection, monkeypatch, variable, value
):
    monkeypatch.setenv(variable, value)
    with pytest.raises(RuntimeError, match="repository or branch"):
        sync.main()
    connection.request.assert_not_called()
    assert not action.exists()


@pytest.mark.parametrize("number", [None, 42])
def test_action_only_outputs_pending_review(action, monkeypatch, capsys, number):
    propose = Mock(return_value=number)
    monkeypatch.setattr(sync, "propose", propose)
    action.write_text("previous=1\n", encoding="utf-8")
    sync.main()
    propose.assert_called_once_with(sync.github)
    expected = "previous=1\n" + ("pr=42\n" if number else "")
    assert action.read_text(encoding="utf-8") == expected
    url = f"https://github.com/{sync.FORK}/pull/42"
    assert capsys.readouterr().out.strip() == (url if number else "")
