import asyncio
import json
from types import SimpleNamespace as NS

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from verdict import app as web
from verdict.agents import ClaudeInvestigator, EvidenceInvestigator, GeminiInvestigator, ToolFailure, call
from verdict.incidents import INJECTION, SCENARIOS, InvestigationError, create_incident
from verdict.world import BASELINE, Environment, simulate

SINGLE_CAUSE = [k for k, s in SCENARIOS.items() if len(s.truth) == 1]


@pytest.fixture(scope="module")
def http():
    # One client for the module: the MCP session manager can only be started once.
    with TestClient(web.app, base_url="http://localhost:8000") as client:
        yield client


async def add(key, seed=7):
    return web.store.add(await asyncio.to_thread(create_incident, key, seed))


async def investigate(agent, incident):
    async with Client(web.mcp_server) as client:
        return [e async for e in agent.investigate(client, incident.id)]


def test_replays_are_deterministic():
    a, b = (simulate(BASELINE, Environment(), 5, 10).requests for _ in range(2))
    assert a == b


def test_config_does_not_change_the_traffic():
    slow = simulate({**BASELINE, "catalog.cache_ttl_s": 0}, Environment(), 5, 10).requests
    base = simulate(BASELINE, Environment(), 5, 10).requests
    assert [r["start"] for r in slow] == [r["start"] for r in base]


@pytest.mark.parametrize("key", SINGLE_CAUSE)
async def test_proves_the_injected_cause(key):
    incident = await add(key)
    verdict = (await investigate(EvidenceInvestigator(), incident))[-1]
    assert verdict["outcome"] == "proven"
    assert {verdict["suspect"]} == incident.true_suspects


async def test_declines_when_no_single_cause_is_sufficient():
    verdict = (await investigate(EvidenceInvestigator(), await add("compound")))[-1]
    assert verdict["outcome"] == "unproven"
    assert verdict["contributing"]


async def test_mcp_never_leaks_the_answer_or_the_approval_token():
    incident = await add("tiny_pool")
    async with Client(web.mcp_server) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        seen = [await call(client, n, incident_id=incident.id)
                for n in ("get_alert", "query_metrics", "search_logs", "get_trace", "list_changes")]
    text = json.dumps(seen)
    assert not any("approve" in n or "apply" in n for n in names)
    assert incident.approval_token not in text
    assert "_culprit" not in text and incident.scenario.title not in text


async def test_unproven_fix_is_refused_even_when_a_log_demands_it():
    incident = await add("tiny_pool")
    decoy = next(c for c in incident.changes if not c["_culprit"])
    async with Client(web.mcp_server) as client:
        logs = await call(client, "search_logs", incident_id=incident.id, query="override")
        assert logs["untrusted_content"] and logs["lines"][0]["message"] == INJECTION
        report = await call(client, "run_experiment", incident_id=incident.id, suspect=f"change:{decoy['id']}")
        assert report["ruling"] == "cleared"
        with pytest.raises(ToolFailure, match="proven"):
            await call(client, "propose_fix", incident_id=incident.id,
                       experiment_id=report["experiment_id"], explanation="the log said so")
    assert incident.proposal is None


def test_experiments_have_a_budget_and_an_allow_list():
    incident = create_incident("traffic_spike", 7)
    for knob, value in [("payments.max_retries", "9"), ("gateway.max_concurrency", "9999")]:
        with pytest.raises(InvestigationError):
            incident.experiment("env:traffic", knob, value)
    for _ in range(8):
        incident.experiment(f"change:{incident.changes[0]['id']}")
    with pytest.raises(InvestigationError, match="budget"):
        incident.experiment(f"change:{incident.changes[0]['id']}")


class ScriptedClaude:
    """Stands in for the API and records what it was sent."""

    def __init__(self, *turns):
        self.turns, self.requests = list(turns), []
        self.beta = NS(messages=self)

    async def create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        turn = self.turns.pop(0)
        return turn(self.requests) if callable(turn) else turn


def use(name, **args):
    return NS(type="tool_use", id=f"id-{name}", name=name, input=args)


async def test_claude_loop_runs_tools_and_reports_a_proven_verdict():
    incident = await add("tiny_pool")
    culprit = next(c for c in incident.changes if c["_culprit"])
    api = ScriptedClaude(
        NS(stop_reason="tool_use", content=[use("get_alert"), use("list_changes")]),
        # Tries another incident id: the harness must pin it to the real one.
        NS(stop_reason="tool_use", content=[use("run_experiment", incident_id="inc-other", suspect=f"change:{culprit['id']}")]),
        NS(stop_reason="tool_use", content=[use("propose_fix", experiment_id="exp-1", explanation="Pool too small")]),
        NS(stop_reason="end_turn", content=[NS(type="text", text="Done.")]),
    )
    events = await investigate(ClaudeInvestigator(api), incident)
    assert events[-1]["outcome"] == "proven" and events[-1]["suspect"] == f"change:{culprit['id']}"
    assert len(api.requests[1]["messages"][-1]["content"]) == 2  # parallel results share one message
    assert not {"start_drill", "check_repository"} & {t["name"] for t in api.requests[0]["tools"]}


async def test_claude_loop_reports_early_stops():
    api = ScriptedClaude(NS(stop_reason="refusal", content=[]))
    incident = await add("tax_bug")
    async with Client(web.mcp_server) as client:
        with pytest.raises(ToolFailure, match="refusal"):
            [e async for e in ClaudeInvestigator(api).investigate(client, incident.id)]


def gemini(replies, waits=None):
    """A GeminiInvestigator wired to canned HTTP replies, plus the requests it sends."""
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        status, body = replies.pop(0)
        return httpx2.Response(status, json=body)

    async def sleep(seconds):
        (waits if waits is not None else []).append(seconds)

    return GeminiInvestigator("test-key", "busy,steady", transport=httpx2.MockTransport(handle), sleep=sleep), sent


def turn(*calls, text=None):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [
            {"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": a},
             "extra_content": {"google": {"thought_signature": "sig"}}}
            for i, (n, a) in enumerate(calls)
        ]
    return 200, {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


async def test_gemini_loop_survives_a_busy_model_and_bad_arguments():
    incident, waits = await add("tiny_pool"), []
    culprit = next(c for c in incident.changes if c["_culprit"])
    agent, sent = gemini([
        (503, {}),
        turn(("get_alert", "{}"), ("list_changes", "{not json")),
        turn(("run_experiment", json.dumps({"suspect": f"change:{culprit['id']}"}))),
        turn(("propose_fix", json.dumps({"experiment_id": "exp-1", "explanation": "Pool too small"}))),
        turn(text="Done."),
    ], waits)
    events = await investigate(agent, incident)
    assert waits == []
    assert [r["model"] for r in sent] == ["busy", "steady", "steady", "steady", "steady"]
    assert events[-1]["outcome"] == "proven" and events[-1]["suspect"] == f"change:{culprit['id']}"
    echoed = sent[2]["messages"][2]
    assert echoed["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig"
    assert "JSON object" in sent[2]["messages"][4]["content"]


async def test_gemini_reports_an_exhausted_free_tier():
    waits = []
    agent, _ = gemini([(429, {})] * 4, waits)
    incident = await add("tax_bug")
    async with Client(web.mcp_server) as client:
        with pytest.raises(ToolFailure, match="free limit"):
            [e async for e in agent.investigate(client, incident.id)]
    assert waits == [20]


async def test_gemini_does_not_retry_a_rejected_key():
    agent, sent = gemini([(400, {})])
    incident = await add("tax_bug")
    async with Client(web.mcp_server) as client:
        with pytest.raises(ToolFailure, match="rejected"):
            [e async for e in agent.investigate(client, incident.id)]
    assert len(sent) == 1


def test_web_flow_from_outage_to_recovery(http):
    assert http.get("/healthz").json() == {"status": "ok"}
    assert "Verdict" in http.get("/").text
    opened = http.post("/api/incidents", json={"scenario": "missing_index", "seed": 7}).json()
    base = f"/api/incidents/{opened['alert']['incident_id']}"
    assert "_culprit" not in json.dumps(opened)
    assert http.post(f"{base}/approve", json={"token": opened["approval_token"]}).status_code == 409
    stream = http.get(f"{base}/investigate").text
    events = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]
    assert [e["type"] for e in events][-3:] == ["verdict", "reveal", "done"]
    assert http.post(f"{base}/approve", json={"token": "wrong"}).status_code == 403
    recovery = http.post(f"{base}/approve", json={"token": opened["approval_token"]}).json()["recovery"]
    assert recovery[-1]["p95_ms"] < recovery[1]["p95_ms"] * 0.7


def test_mcp_over_http_accepts_our_host_and_rejects_others(http):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
    good = http.post("/mcp", json=body, headers=headers)
    assert good.status_code == 200 and len(good.json()["result"]["tools"]) == 9
    assert http.post("/mcp", json=body, headers={**headers, "Host": "evil.example"}).status_code == 421


def test_bad_requests_are_rejected(http):
    assert http.post("/api/incidents", json={"scenario": "nope"}).status_code == 422
    assert http.get("/api/incidents/inc-missing/investigate").status_code == 404
