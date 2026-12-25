import json

import httpx2
import pytest
from fastapi.testclient import TestClient

from verdict import app as web
from verdict.github import GitHub, GitHubError, parse_target


def run(id, sha, conclusion, at, attempt=1, started=None, **extra):
    return {
        "id": id, "workflow_id": 1, "name": "Tests", "path": ".github/workflows/t.yml", "head_sha": sha,
        "status": "completed", "conclusion": conclusion, "created_at": at, "updated_at": at,
        "run_started_at": started or at, "run_attempt": attempt, "event": "push",
        "html_url": f"https://github.com/o/r/actions/runs/{id}", "head_repository": {"full_name": "o/r"}, **extra,
    }


def commit(sha, title="Change something"):
    return {"sha": sha, "commit": {"message": f"{title}\n\nbody", "author": {"name": "Ada"}}, "author": {"login": "ada"}}


class FakeGitHub:
    def __init__(self, runs, commits=(), private=False, first_attempt="failure", status="ahead", previous=None):
        self.requests, self.now = [], 0.0
        routes = {
            "/repos/o/r": {"full_name": "o/r", "default_branch": "main", "private": private},
            "/repos/o/r/actions/runs": {"workflow_runs": runs},
            "/repos/o/r/actions/workflows/1/runs": {"workflow_runs": runs},
        }

        def handle(request):
            self.requests.append(request)
            path = request.url.path
            if path in routes:
                return httpx2.Response(200, json=routes[path])
            if path.endswith("/jobs"):
                return httpx2.Response(200, json={"jobs": [{"name": "unit", "conclusion": "failure", "steps": [
                    {"name": "Install", "conclusion": "success"}, {"name": "pytest", "conclusion": "failure"}]}]})
            if path.endswith("/attempts/1"):
                return httpx2.Response(200, json=previous or {"conclusion": first_attempt})
            if "/compare/" in path:
                return httpx2.Response(200, json={"status": status, "total_commits": len(commits),
                                                  "commits": list(commits), "files": [{"filename": "app.py"}]})
            return httpx2.Response(404, json={})

        self.api = GitHub("server-token", transport=httpx2.MockTransport(handle), clock=lambda: self.now)

    async def diagnosis(self):
        return (await self.api.check("o", "r"))["workflows"][0]["diagnosis"]


GOOD = run(1, "aaa", "success", "2026-01-01T00:00:00Z")
BAD = run(2, "bbb", "failure", "2026-01-02T00:00:00Z")
WORSE = run(3, "ccc", "failure", "2026-01-03T00:00:00Z")
GOOD_RETESTED = run(1, "aaa", "success", "2026-01-01T00:00:00Z", 2, "2026-01-04T00:00:00Z")


@pytest.mark.parametrize("runs, commits, ruling", [
    ([BAD, GOOD], [commit("bbb")], "likely"),
    ([WORSE, BAD, GOOD], [commit("bbb")], "likely"),
    ([BAD, GOOD_RETESTED], [commit("bbb")], "likely"),  # good still passes, but only one failure
    ([WORSE, BAD, GOOD_RETESTED], [commit("bbb")], "proven"),
    ([WORSE, BAD, GOOD_RETESTED], [commit("b1"), commit("bbb")], "narrowed"),
    ([run(2, "aaa", "failure", "2026-01-02T00:00:00Z"), GOOD], [], "not_code"),
    ([WORSE, BAD], [], "unknown"),
])
async def test_rulings_match_the_evidence(runs, commits, ruling):
    result = await FakeGitHub(runs, commits).diagnosis()
    assert result["ruling"] == ruling
    assert result["failing_step"] == "unit: pytest"


async def test_a_retest_before_the_breakage_is_not_proof():
    early = run(1, "aaa", "success", "2026-01-01T00:00:00Z", 2, "2026-01-01T06:00:00Z")
    assert (await FakeGitHub([WORSE, BAD, early], [commit("bbb")]).diagnosis())["ruling"] == "likely"


async def test_a_commit_that_passed_first_and_failed_on_rerun_is_not_blamed():
    flaky = run(2, "bbb", "failure", "2026-01-02T00:00:00Z", 2)
    assert (await FakeGitHub([flaky, GOOD], [commit("bbb")], first_attempt="success").diagnosis())["ruling"] == "not_code"


async def test_rewritten_history_is_not_guessed_at():
    assert (await FakeGitHub([BAD, GOOD], [commit("bbb")], status="diverged").diagnosis())["ruling"] == "unknown"


async def test_forks_pull_requests_and_skipped_runs_are_ignored():
    noise = [
        run(9, "zzz", "failure", "2026-02-01T00:00:00Z", event="pull_request"),
        run(8, "zzz", "failure", "2026-02-01T00:00:00Z", head_repository={"full_name": "stranger/r"}),
        run(7, "zzz", "cancelled", "2026-02-01T00:00:00Z"),
    ]
    report = await FakeGitHub([*noise, GOOD]).api.check("o", "r")
    assert report["state"] == "passing" and report["workflows"][0]["history"] == [True]


async def test_the_servers_token_never_reveals_a_private_repository():
    fake = FakeGitHub([GOOD], private=True)
    with pytest.raises(GitHubError) as denied:
        await fake.api.check("o", "r")
    assert denied.value.status == 404 and len(fake.requests) == 1
    assert (await fake.api.check("o", "r", "visitor-token"))["private"]
    assert fake.requests[-1].headers["authorization"] == "Bearer visitor-token"
    with pytest.raises(GitHubError):  # a visitor's private report must not be cached for others
        await fake.api.check("o", "r")


async def test_a_rerun_in_progress_does_not_look_like_a_recovery():
    rerun = {**run(2, "bbb", None, "2026-01-02T00:00:00Z", 2), "status": "in_progress"}
    fake = FakeGitHub([rerun, GOOD], [commit("bbb")], previous=run(2, "bbb", "failure", "2026-01-02T00:00:00Z"))
    workflow = (await fake.api.check("o", "r"))["workflows"][0]
    assert workflow["state"] == "failing" and workflow["running"] and workflow["history"] == [True, False]


async def test_an_unchanged_failure_is_not_diagnosed_again():
    fake = FakeGitHub([BAD, GOOD], [commit("bbb")])
    await fake.api.check("o", "r")
    before, fake.now = len(fake.requests), 60
    await fake.api.check("o", "r")
    assert len(fake.requests) - before == 2  # the repository and its runs only


async def test_public_reports_are_cached_briefly():
    fake = FakeGitHub([GOOD])
    await fake.api.check("o", "r")
    before = len(fake.requests)
    await fake.api.check("O", "R")
    assert len(fake.requests) == before
    fake.now = 60
    await fake.api.check("o", "r")
    assert len(fake.requests) > before


@pytest.mark.parametrize("text, expected", [
    ("octocat", ("octocat", None)), ("o/r", ("o", "r")), (" https://github.com/o/r.git ", ("o", "r")),
    ("github.com/o/r/actions/runs/1", ("o", "r")), ("https://github.com/o/my.repo/", ("o", "my.repo")),
])
def test_targets_people_paste(text, expected):
    assert parse_target(text) == expected


@pytest.mark.parametrize("text", ["", "o/..", "../etc", "https://evil.example/o/r", "o r", "o/r?x=1", "-o/r"])
def test_unsafe_targets_are_refused(text):
    with pytest.raises(GitHubError):
        parse_target(text)


def test_http_errors_are_clear_and_the_page_is_locked_down(monkeypatch):
    monkeypatch.setattr(web, "github", FakeGitHub([GOOD]).api)
    http = TestClient(web.app)  # no lifespan: the MCP session manager is not needed here
    assert http.get("/api/github/check", params={"repository": "o/r"}).json()["state"] == "passing"
    assert http.get("/api/github/check", params={"repository": "o"}).status_code == 422
    missing = http.get("/api/github/check", params={"repository": "o/none"})
    assert missing.status_code == 404 and "private repository" in missing.json()["detail"]
    page = http.get("/")
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert http.get("/static/app.js").status_code == 200
    assert "server-token" not in json.dumps(http.get("/api/setup").json())
