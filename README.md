# Verdict

**An AI incident investigator that proves the root cause by experiment before it proposes a fix.**

**Live demo:** https://verdict-mmnx.onrender.com (free tier, so the first load can take about a minute) · [User guide](USER_GUIDE.md)

When a service breaks, the obvious suspect is often innocent. Verdict gathers evidence, ranks
hypotheses, then replays identical traffic to test each suspect in two directions:

| Test | Question | What it rules out |
|---|---|---|
| **Rescue** | Remove the suspect from the broken system. Does it heal? | Bystanders |
| **Reproduce** | Add only the suspect to a healthy system. Does it break? | Changes that only matter in combination |

Both scores must reach 70% for a suspect to be ruled *proven*. Otherwise Verdict declines to name a
single cause and reports what contributed.

## How it works

```mermaid
flowchart LR
  F[Fault injector] --> S[Demo shop<br/>virtual clock]
  S --> E[Metrics, logs, traces, changes]
  E --> M[MCP server]
  M <--> A[Investigator<br/>Gemini, Claude or evidence rules]
  M --> X[Counterfactual replay<br/>rescue + reproduce]
  X -->|proven| P[Proposed fix]
  P --> H{Person approves}
  H --> S
```

- **Deterministic simulation.** The shop is real asyncio code with real semaphores, locks, timeouts and
  retries, running on a virtual clock. SQLite's query planner decides whether a lookup scans the table.
  The same seed gives the same traffic, so a replay isolates the one thing that changed.
- **MCP is the only door.** All investigators use the same tools as any outside client. They never see
  the injected fault.
- **Approval is not a tool.** Agents can propose a fix after a proven experiment, but cannot apply one.
  Every incident includes a prompt-injection attempt in its logs, and the tests check the guard holds.

## MCP tools

| Tier | Tools |
|---|---|
| Read | `get_alert`, `query_metrics`, `search_logs`, `get_trace`, `list_changes` |
| Experiment | `start_drill`, `run_experiment` (eight per incident) |
| Propose | `propose_fix` (requires a proven experiment) |

```bash
claude mcp add --transport http verdict https://verdict-mmnx.onrender.com/mcp
```

The demo endpoint has no sign-in. It exposes only simulated data, is rate limited and keeps at most 40
incidents in memory. Add OAuth before connecting anything real.

## Results

200 simulated incidents across 10 fault types, scored with the rule-based investigator:

| Strategy | Correct cause (180 single-cause incidents) |
|---|---|
| Blame the latest change | 63% |
| Trust the top hypothesis | 86% |
| **Verdict: test, then decide** | **100%**, 1.23 experiments on average |

In the other 20, two harmless events combine to cause the outage. Verdict declined to blame either alone in all 20.

**Limits.** I designed both the faults and the simulator, and replays use the same model as the
incident, so 100% shows that the proof step works in principle. It does not predict accuracy on real
systems, where replays are noisy and incomplete. The AI investigators have not been benchmarked.

## Run it

Needs Python 3.11 or later.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn verdict.app:app --port 8000
.venv/bin/python -m pytest
.venv/bin/python -m verdict.benchmark --seeds 20
```

| Investigator | Cost | Server settings |
|---|---|---|
| Evidence rules | Free, no key | None |
| Gemini | Free tier available | `GEMINI_API_KEY`, optional `GEMINI_MODELS` (tried in order) and `GEMINI_DAILY_LIMIT` (default 20) |
| Claude | Paid per use | `ANTHROPIC_API_KEY`, optional `CLAUDE_DAILY_LIMIT` (default 20) |

Google may use free-tier content to improve its products. Verdict sends only simulated data, so keep it that
way on the free tier. Claude Opus 5.6 requires 30-day data retention.

## Layout

| Path | Purpose |
|---|---|
| `verdict/world.py` | Shop, virtual clock, health scoring |
| `verdict/incidents.py` | Faults, evidence, counterfactual proof, approval |
| `verdict/mcp_server.py` | MCP tools and permission tiers |
| `verdict/agents.py` | Evidence and Claude investigators |
| `verdict/benchmark.py` | Scoring against known faults |
| `verdict/app.py`, `verdict/static/` | API, live stream, dashboard |
