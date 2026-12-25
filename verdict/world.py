"""A small online shop that runs on a virtual clock.

The services are ordinary asyncio code: real semaphores, locks, timeouts and
retries. Only time is simulated. The same seed always gives the same traffic, so
two runs differ only by the configuration under test.
"""

from __future__ import annotations

import asyncio
import math
import random
import selectors
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import lru_cache

BASE_RPS = 20.0
STOCK_ROWS = 20_000
QUEUE_TIMEOUT_S = 3.0


class _WarpSelector(selectors.DefaultSelector):
    """Jumps the clock forward instead of sleeping."""

    now = 0.0

    def select(self, timeout=None):
        if timeout:
            self.now += timeout
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self._warp = _WarpSelector()
        super().__init__(self._warp)

    def time(self):
        return self._warp.now


BASELINE: dict[str, object] = {
    "gateway.max_concurrency": 10,
    "gateway.tax_engine": "v1",
    "gateway.log_level": "info",
    "catalog.cache_ttl_s": 300,
    "catalog.batch_reads": True,
    "catalog.cache_max_items": 5000,
    "inventory.sku_index": True,
    "inventory.pool_size": 8,
    "inventory.lock_scope": "sku",
    "inventory.reservation_ttl_s": 900,
    "payments.timeout_ms": 2000,
    "payments.max_retries": 2,
    "payments.provider": "primary",
    "payments.idempotency_window_s": 60,
}


@dataclass(frozen=True)
class Environment:
    """Conditions outside our control: they cannot be rolled back."""

    traffic: float = 1.0
    provider_slowdown: float = 1.0


@dataclass
class Result:
    requests: list[dict] = field(default_factory=list)
    logs: list[dict] = field(default_factory=list)

    def window(self, start: float, end: float) -> list[dict]:
        return [r for r in self.requests if start <= r["start"] < end]


@lru_cache(maxsize=2)
def rows_examined(indexed: bool) -> tuple[int, str]:
    """Ask SQLite's real query planner how it would run the stock lookup."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE stock (sku TEXT, warehouse INTEGER, qty INTEGER)")
    db.executemany(
        "INSERT INTO stock VALUES (?,?,?)",
        ((f"sku-{i % 5000}", i % 4, 100) for i in range(STOCK_ROWS)),
    )
    if indexed:
        db.execute("CREATE INDEX idx_stock_sku ON stock (sku)")
    plan = db.execute("EXPLAIN QUERY PLAN SELECT qty FROM stock WHERE sku = 'sku-7'").fetchone()[3]
    db.close()
    return (STOCK_ROWS if plan.startswith("SCAN") else STOCK_ROWS // 5000), plan


class ServiceError(Exception):
    def __init__(self, service: str, message: str):
        super().__init__(message)
        self.service = service


class Shop:
    def __init__(self, config: dict, env: Environment):
        self.config = dict(config)
        self.env = env
        self.result = Result()
        self.in_use: dict[str, int] = defaultdict(int)
        self.waiters: dict[str, list[asyncio.Future]] = defaultdict(list)
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.cache = {f"sku-{i}": 0.0 for i in range(200)}

    def now(self) -> float:
        return asyncio.get_running_loop().time()

    def log(self, level: str, service: str, message: str) -> None:
        self.result.logs.append(
            {"t": round(self.now(), 2), "level": level, "service": service, "message": message}
        )

    # Limits are read on every call, so a deploy can resize them mid-run.
    async def acquire(self, name: str, limit_key: str, timeout: float | None = None) -> None:
        deadline = None if timeout is None else self.now() + timeout
        while self.in_use[name] >= self.config[limit_key]:
            waiter = asyncio.get_running_loop().create_future()
            self.waiters[name].append(waiter)
            try:
                async with asyncio.timeout_at(deadline):
                    await waiter
            except TimeoutError:
                if waiter in self.waiters[name]:
                    self.waiters[name].remove(waiter)
                raise
        self.in_use[name] += 1

    def release(self, name: str) -> None:
        self.in_use[name] -= 1
        while self.waiters[name]:
            waiter = self.waiters[name].pop(0)
            if not waiter.done():
                waiter.set_result(None)
                break

    async def checkout(self, number: int, rng: random.Random) -> None:
        # Draw every random value up front: the traffic must not depend on config.
        order = {
            "sku": f"sku-{rng.randrange(200)}",
            "region": "EU" if rng.random() < 0.22 else "US",
            "provider_ms": [90 * math.exp(rng.gauss(0, 0.32)) for _ in range(8)],
        }
        start = self.now()
        spans: list[dict] = []
        record = {"id": f"req-{number:04d}", "start": start, "status": 200, "spans": spans}

        async def timed(name: str, work, **attrs):
            began = self.now()
            try:
                return await work
            finally:
                spans.append({"name": name, "ms": round((self.now() - began) * 1000, 1), **attrs})

        try:
            try:
                await timed("gateway.queue", self.acquire("gateway", "gateway.max_concurrency", QUEUE_TIMEOUT_S))
            except TimeoutError:
                raise ServiceError("gateway", "503 request shed: no worker became free") from None
            try:
                await self._catalog(order, timed)
                await self._inventory(order, timed)
                await self._tax(order, timed)
                await self._payments(order, timed)
            finally:
                self.release("gateway")
        except ServiceError as error:
            record["status"] = 503 if "503" in str(error) else 500
            record["error_service"] = error.service
            self.log("ERROR", error.service, f"{record['id']} {error}")
        record["ms"] = round((self.now() - start) * 1000, 1)
        self.result.requests.append(record)

    async def _catalog(self, order, timed):
        cached_at = self.cache.get(order["sku"], -math.inf)
        if self.now() - cached_at >= self.config["catalog.cache_ttl_s"]:
            await timed("catalog.origin_fetch", asyncio.sleep(0.18), cache="miss")
            self.cache[order["sku"]] = self.now()
        queries = 1 if self.config["catalog.batch_reads"] else 13
        await timed("catalog.db", asyncio.sleep(0.012 * queries), queries=queries)

    async def _inventory(self, order, timed):
        key = "global" if self.config["inventory.lock_scope"] == "global" else order["sku"]
        lock = self.locks[key]
        await timed("inventory.lock_wait", lock.acquire())
        try:
            await timed("inventory.pool_wait", self.acquire("pool", "inventory.pool_size"))
            try:
                rows, plan = rows_examined(bool(self.config["inventory.sku_index"]))
                await timed("inventory.db", asyncio.sleep(0.045 + rows * 0.000012), rows_examined=rows, plan=plan)
            finally:
                self.release("pool")
        finally:
            lock.release()

    async def _tax(self, order, timed):
        await timed("gateway.tax", asyncio.sleep(0.004), engine=self.config["gateway.tax_engine"])
        if self.config["gateway.tax_engine"] == "v2" and order["region"] == "EU":
            raise ServiceError("gateway", "KeyError: 'vat_rate' in tax engine for region=EU")

    async def _payments(self, order, timed):
        backup = self.config["payments.provider"] == "backup"
        factor = 1.15 if backup else self.env.provider_slowdown
        limit_ms = self.config["payments.timeout_ms"]
        for attempt in range(int(self.config["payments.max_retries"]) + 1):
            latency = order["provider_ms"][attempt % 8] * factor
            await timed("payments.provider", asyncio.sleep(min(latency, limit_ms) / 1000), attempt=attempt + 1)
            if latency <= limit_ms:
                return
            self.log("WARN", "payments", f"provider call timed out after {limit_ms}ms (attempt {attempt + 1})")
            await timed("payments.backoff", asyncio.sleep(0.05))
        raise ServiceError("payments", "charge failed: retries exhausted")


@dataclass(frozen=True)
class Step:
    """At `at` seconds, apply `patch` and, if given, switch environment."""

    at: float
    patch: dict = field(default_factory=dict)
    env: Environment | None = None


async def _drive(shop: Shop, steps: list[Step], duration: float, seed: int) -> None:
    rng = random.Random(seed)
    pending = sorted(steps, key=lambda s: s.at)
    tasks, number, clock = [], 0, 0.0
    while True:
        clock += rng.expovariate(BASE_RPS * shop.env.traffic)
        while pending and pending[0].at <= clock:
            step = pending.pop(0)
            await asyncio.sleep(max(0, step.at - shop.now()))
            shop.config.update(step.patch)
            shop.env = step.env or shop.env
        if clock >= duration:
            break
        await asyncio.sleep(max(0, clock - shop.now()))
        number += 1
        tasks.append(asyncio.create_task(shop.checkout(number, random.Random(seed * 100_003 + number))))
    await asyncio.gather(*tasks)


def simulate(config: dict, env: Environment, seed: int, duration: float, steps: list[Step] = ()) -> Result:
    """Run the shop to completion. Call from a worker thread, never the server's loop."""
    shop = Shop(config, env)
    loop = VirtualLoop()
    try:
        loop.run_until_complete(_drive(shop, list(steps), duration, seed))
    finally:
        loop.close()
    shop.result.requests.sort(key=lambda r: r["start"])
    return shop.result


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def health(requests: list[dict]) -> dict:
    failed = sum(r["status"] >= 500 for r in requests)
    return {
        "requests": len(requests),
        "p50_ms": round(percentile([r["ms"] for r in requests], 0.50)),
        "p95_ms": round(percentile([r["ms"] for r in requests], 0.95)),
        "error_rate": round(failed / max(1, len(requests)), 4),
    }


def severity(sample: dict, healthy: dict) -> float:
    """How sick a run is relative to a healthy one. 0 means healthy."""
    slow = max(0.0, sample["p95_ms"] / max(1, healthy["p95_ms"]) - 1)
    failing = max(0.0, sample["error_rate"] - healthy["error_rate"])
    return slow + 10 * failing


__all__ = ["BASELINE", "Environment", "Result", "Step", "health", "percentile", "replace", "severity", "simulate"]
