"""The web app: dashboard, live event stream, human approval and the MCP endpoint."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
from pathlib import Path

import anthropic
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from mcp import Client
from pydantic import BaseModel, Field

from .agents import GEMINI_MODELS, ClaudeInvestigator, EvidenceInvestigator, GeminiInvestigator, ToolFailure
from .github import GitHub, GitHubError, parse_target
from .incidents import SCENARIOS, IncidentStore, InvestigationError, create_incident
from .mcp_server import RateLimit, build_server, transport_security

log = logging.getLogger("verdict")
ROOT = Path(__file__).parent
STATIC = ROOT / "static"
BENCHMARK = ROOT / "benchmark.json"

store = IncidentStore()
simulations = asyncio.Semaphore(2)
drills = RateLimit(calls=30, per_seconds=60)
claude_runs = RateLimit(calls=int(os.environ.get("CLAUDE_DAILY_LIMIT", "20")), per_seconds=86_400)
gemini_runs = RateLimit(calls=int(os.environ.get("GEMINI_DAILY_LIMIT", "20")), per_seconds=86_400)
github = GitHub(os.environ.get("GITHUB_TOKEN"))
github_calls = RateLimit(calls=240, per_seconds=60)
mcp_server = build_server(store, simulations, drills, github, github_calls)
mcp_app = mcp_server.streamable_http_app(
    stateless_http=True, json_response=True, transport_security=transport_security()
)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp_server.session_manager.run():
        yield


app = FastAPI(title="Verdict", version="1.0.0", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")


def claude_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


class NewIncident(BaseModel):
    scenario: str = "random"
    seed: int | None = Field(default=None, ge=0, le=1_000_000)


class Approval(BaseModel):
    token: str = Field(max_length=100)


def find(incident_id: str):
    try:
        return store.get(incident_id)
    except InvestigationError as error:
        raise HTTPException(404, str(error)) from error


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/api/setup")
async def setup():
    return {
        "scenarios": [{"key": s.key, "title": s.title, "detail": s.detail} for s in SCENARIOS.values()],
        "claude": claude_available(),
        "gemini": bool(os.environ.get("GEMINI_API_KEY")),
        "github_token": bool(github.server_token),
        "benchmark": json.loads(BENCHMARK.read_text()) if BENCHMARK.exists() else None,
    }


@app.post("/api/incidents", status_code=201)
async def open_incident(body: NewIncident):
    if body.scenario != "random" and body.scenario not in SCENARIOS:
        raise HTTPException(422, "Unknown scenario.")
    if not drills.allow():
        raise HTTPException(429, "The demo is busy. Try again in a minute.")
    key = random.choice(list(SCENARIOS)) if body.scenario == "random" else body.scenario
    seed = random.randrange(10_000) if body.seed is None else body.seed
    async with simulations:
        incident = store.add(await asyncio.to_thread(create_incident, key, seed))
    # The token goes only to the browser that opened the incident, never to MCP.
    return {
        "alert": incident.alert(), "timeline": incident.timeline(),
        "changes": incident.public_changes(), "approval_token": incident.approval_token,
    }


@app.get("/api/incidents/{incident_id}/investigate")
async def investigate(incident_id: str, request: Request, agent: str = "evidence"):
    incident = find(incident_id)
    if agent == "claude":
        if not claude_available():
            raise HTTPException(409, "Claude mode needs ANTHROPIC_API_KEY on the server.")
        if not claude_runs.allow():
            raise HTTPException(429, "Claude mode has reached its daily limit.")
        investigator = ClaudeInvestigator()
    elif agent == "gemini":
        if not (key := os.environ.get("GEMINI_API_KEY")):
            raise HTTPException(409, "Gemini mode needs GEMINI_API_KEY on the server.")
        if not gemini_runs.allow():
            raise HTTPException(429, "Gemini mode has reached its daily limit.")
        investigator = GeminiInvestigator(key, os.environ.get("GEMINI_MODELS", GEMINI_MODELS))
    else:
        investigator = EvidenceInvestigator()

    async def stream():
        def pack(event):
            return f"data: {json.dumps(event)}\n\n"

        # Handle errors inside the client block: its task group wraps anything that escapes.
        async with Client(mcp_server) as client:
            try:
                async for event in investigator.investigate(client, incident_id):
                    if await request.is_disconnected():
                        return
                    yield pack(event)
                yield pack({"type": "reveal", "scenario": incident.scenario.title,
                            "suspects": sorted(incident.true_suspects)})
            except ToolFailure as error:
                yield pack({"type": "error", "message": str(error)})
            except anthropic.APIError:
                log.exception("Claude request failed")
                yield pack({"type": "error", "message": "Claude could not be reached. Try the evidence agent."})
        yield pack({"type": "done"})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/incidents/{incident_id}/approve")
async def approve(incident_id: str, body: Approval):
    incident = find(incident_id)
    try:
        async with simulations:
            return await asyncio.to_thread(incident.approve, body.token)
    except PermissionError as error:
        raise HTTPException(403, str(error)) from error
    except InvestigationError as error:
        raise HTTPException(409, str(error)) from error


# A visitor's token arrives in a header, so it stays out of URLs and access logs.
VisitorToken = Header(default=None, alias="X-GitHub-Token", max_length=300)


async def from_github(call, *args):
    if not github_calls.allow():
        raise HTTPException(429, "Verdict is busy. Try again in a minute.")
    try:
        return await call(*args)
    except GitHubError as error:
        raise HTTPException(error.status, str(error)) from error


def target(text: str) -> tuple[str, str | None]:
    try:
        return parse_target(text)
    except GitHubError as error:
        raise HTTPException(error.status, str(error)) from error


@app.get("/api/github/repositories")
async def list_repositories(owner: str, token: str | None = VisitorToken):
    name, _ = target(owner)
    return await from_github(github.repositories, name, token)


@app.get("/api/github/check")
async def check_repository(repository: str, token: str | None = VisitorToken):
    owner, repo = target(repository)
    if repo is None:
        raise HTTPException(422, "Give a full repository name, such as octocat/hello-world.")
    return await from_github(github.check, owner, repo, token)


# The page can hold a visitor's token, so only our own scripts may run on it.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
        "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
}


@app.get("/", include_in_schema=False)
async def dashboard():
    return FileResponse(STATIC / "index.html", headers=PAGE_HEADERS)


app.mount("/static", StaticFiles(directory=STATIC), name="static")


# Last, so the MCP app only sees paths nothing above has claimed (/mcp).
app.mount("/", mcp_app)
