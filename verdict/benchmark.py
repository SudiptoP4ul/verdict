"""Score investigators against known faults: python -m verdict.benchmark --seeds 20

Everything goes through the MCP server, as in production. Three strategies:
  latest_change   blame the most recent deploy (a common human shortcut)
  top_hypothesis  trust the evidence ranking without testing it
  verdict         test hypotheses until one is proven, or decline to answer
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from mcp import Client

from .agents import EvidenceInvestigator
from .incidents import SCENARIOS, IncidentStore, create_incident
from .mcp_server import RateLimit, build_server


async def _investigate(incident) -> list[dict]:
    store = IncidentStore()
    store.add(incident)
    server = build_server(store, asyncio.Semaphore(1), RateLimit(1, 1))
    async with Client(server) as client:
        return [event async for event in EvidenceInvestigator().investigate(client, incident.id)]


def run_case(case: tuple[str, int]) -> dict:
    key, seed = case
    incident = create_incident(key, seed)
    events = asyncio.run(_investigate(incident))
    verdict = events[-1]
    truth = incident.true_suspects
    first = next(e for e in events if e["type"] == "hypotheses")["items"][0]["suspect"]
    return {
        "scenario": key, "seed": seed,
        "single_cause": len(truth) == 1,
        "latest_change": {f"change:{incident.changes[-1]['id']}"} == truth,
        "top_hypothesis": {first} == truth,
        "verdict": {verdict.get("suspect")} == truth,
        "declined": verdict["outcome"] == "unproven",
        "experiments": sum(e["type"] == "experiment" for e in events),
    }


def summarize(rows: list[dict]) -> dict:
    single = [r for r in rows if r["single_cause"]]
    combined = [r for r in rows if not r["single_cause"]]

    def rate(items, key):
        return round(sum(r[key] for r in items) / max(1, len(items)), 4)

    return {
        "agent": "evidence (rule-based, no LLM)",
        "single_cause_incidents": len(single),
        "accuracy": {k: rate(single, k) for k in ("latest_change", "top_hypothesis", "verdict")},
        "wrong_accusations": sum(not r["verdict"] and not r["declined"] for r in rows),
        "declined_single_cause": sum(r["declined"] for r in single),
        "mean_experiments": round(sum(r["experiments"] for r in single) / max(1, len(single)), 2),
        "multi_cause_incidents": len(combined),
        "multi_cause_correctly_declined": sum(r["declined"] for r in combined),
        "by_scenario": {
            key: {k: rate([r for r in rows if r["scenario"] == key], k)
                  for k in ("latest_change", "top_hypothesis", "verdict", "declined")}
            for key in SCENARIOS
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--write", action="store_true", help="update the results shown on the dashboard")
    args = parser.parse_args()
    cases = [(key, seed) for key in SCENARIOS for seed in range(1000, 1000 + args.seeds)]
    began = time.perf_counter()
    with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) - 2)) as pool:
        summary = summarize(list(pool.map(run_case, cases, chunksize=4)))
    print(json.dumps(summary, indent=2))
    print(f"{len(cases)} incidents in {time.perf_counter() - began:.1f}s")
    if args.write:
        (Path(__file__).parent / "benchmark.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
