"""Watch real repositories: which workflows are broken, and which commit broke them.

CI history is a record of experiments. If a workflow passed on one commit and fails on the
next, that commit is the suspect. As in the lab, one observation is not proof:

  reproduce  the failure happened more than once
  rescue     the last good commit was run again after the breakage, and still passes

Everything here is read-only. Visitor tokens are used for the request and never stored.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict, defaultdict

import httpx2

API = "https://api.github.com"
FAILED = {"failure", "timed_out", "startup_failure"}
OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
TARGET = re.compile(rf"^(?:https?://github\.com/|github\.com/)?({OWNER})(?:/([A-Za-z0-9._-]{{1,100}}?)(?:\.git)?(?:/.*)?)?/?$")
CACHE_SECONDS = 45
DIAGNOSIS_SECONDS = 300
MAX_DIAGNOSES = 5


class GitHubError(Exception):
    """A problem worth showing to the person, with a matching HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def parse_target(text: str) -> tuple[str, str | None]:
    """Accept owner, owner/repo or a GitHub link."""
    match = TARGET.match(text.strip())
    if not match or match.group(2) in (".", ".."):
        raise GitHubError(422, "Enter a GitHub name such as octocat, or a repository such as octocat/hello-world.")
    return match.group(1), match.group(2)


class GitHub:
    def __init__(self, server_token: str | None = None, transport: httpx2.AsyncBaseTransport | None = None,
                 clock=time.monotonic):
        self.server_token, self.clock = server_token, clock
        self.http = httpx2.AsyncClient(
            base_url=API, timeout=15, transport=transport, follow_redirects=True,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "verdict-monitor"},
        )
        self._cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._diagnoses: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()

    async def _get(self, path: str, token: str | None, **params) -> dict | list:
        credential = token or self.server_token
        headers = {"Authorization": f"Bearer {credential}"} if credential else {}
        try:
            reply = await self.http.get(path, params=params, headers=headers)
        except httpx2.HTTPError as error:
            raise GitHubError(502, "GitHub could not be reached. Try again shortly.") from error
        if reply.status_code == 200:
            return reply.json()
        if reply.status_code == 401:
            raise GitHubError(401, "GitHub did not accept this access token. It may be wrong or expired.")
        if reply.status_code == 429 or reply.headers.get("x-ratelimit-remaining") == "0":
            raise GitHubError(429, "GitHub's hourly request limit is used up. Add an access token, or try again later.")
        if reply.status_code in (403, 404):
            raise GitHubError(404, "Not found. Check the spelling. A private repository needs an access token "
                                   "that can read it.")
        raise GitHubError(502, f"GitHub returned an error ({reply.status_code}). Try again shortly.")

    async def repositories(self, owner: str, token: str | None) -> list[dict]:
        """List what this person or company has, most recently active first."""
        account = await self._get(f"/users/{owner}", token)
        # The organisation route is the one that includes private repositories.
        base = "orgs" if account.get("type") == "Organization" else "users"
        found = await self._get(f"/{base}/{owner}/repos", token, sort="pushed", per_page=50)
        return [
            {"name": r["full_name"], "description": r["description"] or "", "private": r["private"]}
            for r in found if not r["archived"] and (token or not r["private"])
        ]

    async def check(self, owner: str, repo: str, token: str | None = None) -> dict:
        """Report the health of every workflow on the default branch."""
        key = f"{owner}/{repo}".lower()
        # Only reports made without a visitor's token are shared between visitors.
        if not token and key in self._cache and self.clock() - self._cache[key][0] < CACHE_SECONDS:
            return self._cache[key][1]
        info = await self._get(f"/repos/{owner}/{repo}", token)
        if info["private"] and not token:
            # The server's own token must never reveal a private repository to a visitor.
            raise GitHubError(404, "Not found. Check the spelling. A private repository needs an access token "
                                   "that can read it.")
        name, branch = info["full_name"], info["default_branch"]
        runs = await self._runs(f"/repos/{name}/actions/runs", name, branch, token)

        grouped = defaultdict(list)
        for run in runs:
            grouped[run["workflow_id"]].append(run)
        workflows, diagnosed = [], 0
        for history in grouped.values():
            finished = _finished(history)
            latest = finished[0] if finished else None
            state = "unknown" if latest is None else "failing" if latest["conclusion"] in FAILED else "passing"
            item = {
                "name": history[0]["name"] or history[0]["path"], "state": state,
                "running": any(r["status"] != "completed" or r.get("rerunning") for r in history),
                "url": (latest or history[0])["html_url"],
                "finished_at": latest["updated_at"] if latest else None,
                "history": [r["conclusion"] not in FAILED for r in reversed(finished[:20])],
                "diagnosis": None,
            }
            if state == "failing" and diagnosed < MAX_DIAGNOSES:
                diagnosed += 1
                item["diagnosis"] = await self._cached_diagnosis(name, branch, history, token)
                item["history"] = item["diagnosis"]["history"]
            workflows.append(item)
        workflows.sort(key=lambda w: ({"failing": 0, "passing": 1, "unknown": 2}[w["state"]], w["name"].lower()))
        states = {w["state"] for w in workflows}
        report = {
            "repository": name, "url": f"https://github.com/{name}", "branch": branch, "private": info["private"],
            "state": "failing" if "failing" in states else "passing" if "passing" in states else "unknown",
            "workflows": workflows,
        }
        if not token:
            self._cache[key] = (self.clock(), report)
            while len(self._cache) > 200:
                self._cache.popitem(last=False)
        return report

    async def _runs(self, path: str, name: str, branch: str, token: str | None) -> list[dict]:
        data = await self._get(path, token, branch=branch, per_page=100)
        # A fork's pull request can come from a branch with the same name as ours.
        runs = [
            r for r in data["workflow_runs"]
            if r["event"] not in ("pull_request", "pull_request_target")
            and (r.get("head_repository") or {}).get("full_name", name) == name
        ]
        # A re-run hides the earlier result until it finishes. Use that result meanwhile, or a
        # broken workflow would look fixed the moment someone presses "Re-run".
        rerunning = [i for i, r in enumerate(runs) if r["status"] != "completed" and r["run_attempt"] > 1]
        for i in rerunning[:5]:
            previous = f"/repos/{name}/actions/runs/{runs[i]['id']}/attempts/{runs[i]['run_attempt'] - 1}"
            runs[i] = {**runs[i], **await self._get(previous, token), "html_url": runs[i]["html_url"], "rerunning": True}
        return runs

    async def _cached_diagnosis(self, name: str, branch: str, history: list[dict], token: str | None) -> dict:
        """Reuse a diagnosis while the runs are unchanged. It expires because an older run,
        outside the recent list, may have been re-run."""
        if token:
            return await self._diagnose(name, branch, history, token)
        key = (name, history[0]["workflow_id"], *((r["id"], r["run_attempt"], r["conclusion"]) for r in _finished(history)))
        if key in self._diagnoses and self.clock() - self._diagnoses[key][0] < DIAGNOSIS_SECONDS:
            return self._diagnoses[key][1]
        self._diagnoses[key] = (self.clock(), await self._diagnose(name, branch, history, token))
        while len(self._diagnoses) > 200:
            self._diagnoses.popitem(last=False)
        return self._diagnoses[key][1]

    async def _diagnose(self, name: str, branch: str, history: list[dict], token: str | None) -> dict:
        finished = _finished(history)
        if all(r["conclusion"] in FAILED for r in finished):
            path = f"/repos/{name}/actions/workflows/{history[0]['workflow_id']}/runs"
            finished = _finished(await self._runs(path, name, branch, token)) or finished

        streak = []
        for run in finished:
            if run["conclusion"] not in FAILED:
                break
            streak.append(run)
        latest, first_bad = streak[0], streak[-1]
        good = finished[len(streak)] if len(streak) < len(finished) else None
        result = {
            "failing_step": await self._failing_step(name, latest, token),
            "history": [r["conclusion"] not in FAILED for r in reversed(finished[:20])],
            "failed_runs": len(streak), "failing_since": first_bad["created_at"],
            "suspects": [], "total_suspects": 0, "files": [], "compare_url": None,
            "retest_url": good["html_url"] if good else None,
            "checks": {"failed_again": len(streak) > 1 or first_bad["run_attempt"] > 1, "last_good_still_passes": False},
        }

        def rule(ruling: str, summary: str, next_step: str) -> dict:
            return {**result, "ruling": ruling, "summary": summary, "next_step": next_step}

        if good is None:
            return rule("unknown", "There is no passing run in the recent history to compare with.",
                        "Open the latest run and fix the failing step. Verdict can compare once a run passes.")
        same_code = good["head_sha"] == first_bad["head_sha"]
        if not same_code and first_bad["run_attempt"] > 1:
            first_try = await self._get(f"/repos/{name}/actions/runs/{first_bad['id']}/attempts/1", token)
            same_code = first_try["conclusion"] == "success"
        if same_code:
            return rule("not_code", "The same commit has both passed and failed, so a code change did not cause this.",
                        "Look for a flaky test, an expired secret, or an outside service or dependency that changed.")

        comparison = await self._get(f"/repos/{name}/compare/{good['head_sha']}...{first_bad['head_sha']}", token)
        commits = comparison["commits"]
        if comparison["status"] != "ahead" or not commits:
            return rule("unknown", "The branch history was rewritten, so the runs cannot be compared directly.",
                        "Open the latest run and check the failing step.")
        result["compare_url"] = f"https://github.com/{name}/compare/{good['head_sha']}...{first_bad['head_sha']}"
        result["total_suspects"] = comparison["total_commits"]
        result["files"] = [f["filename"] for f in comparison.get("files") or []][:12]
        result["suspects"] = [
            {"sha": c["sha"], "title": c["commit"]["message"].split("\n")[0][:140],
             "author": (c.get("author") or {}).get("login") or c["commit"]["author"]["name"],
             "url": f"https://github.com/{name}/commit/{c['sha']}"}
            for c in reversed(commits[-10:])
        ]
        # ISO timestamps in UTC sort as text.
        result["checks"]["last_good_still_passes"] = (
            good["run_attempt"] > 1 and good["run_started_at"] > first_bad["created_at"]
        )
        if result["total_suspects"] > 1:
            return rule("narrowed", f"One of {result['total_suspects']} commits broke this workflow. "
                                    "They were never tested separately.",
                        "Run the workflow on a commit in the middle of the list to halve the suspects.")
        if all(result["checks"].values()):
            return rule("proven", "This commit broke the workflow. The failure repeats, and the commit before it "
                                  "still passes today.", "Fix the commit, or undo it with git revert.")
        if not result["checks"]["failed_again"]:
            return rule("likely", "The workflow passed before this commit and failed on it, but only once so far.",
                        "Re-run the failed run. If it fails again, re-run the last good one to confirm the cause.")
        return rule("likely", "The workflow passed before this commit and has failed since.",
                    "Re-run the last good run. If it still passes, the cause is proven.")

    async def _failing_step(self, name: str, run: dict, token: str | None) -> str | None:
        data = await self._get(f"/repos/{name}/actions/runs/{run['id']}/jobs", token, per_page=50)
        for job in data["jobs"]:
            if job["conclusion"] in FAILED:
                step = next((s["name"] for s in job.get("steps") or [] if s["conclusion"] in FAILED), None)
                return f"{job['name']}: {step}" if step else job["name"]
        return None


def _finished(runs: list[dict]) -> list[dict]:
    """Runs with a clear pass or fail, newest first. Skipped and cancelled runs prove nothing."""
    clear = [r for r in runs if r["status"] == "completed" and (r["conclusion"] in FAILED or r["conclusion"] == "success")]
    return sorted(clear, key=lambda r: r["created_at"], reverse=True)
