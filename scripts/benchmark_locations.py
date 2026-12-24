"""Real HTTP rider-location benchmark for a running Docker Compose stack.

Example: python scripts/benchmark_locations.py --duration-seconds 15
Creates fresh evaluation riders in batches and sends authenticated ping bursts
on a five-second cadence. Requires ENABLE_EVAL_HOOKS=true.
"""
import argparse
import asyncio
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

import httpx

BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
DOCKER = os.getenv("DOCKER_BINARY", "docker")


def command(*args):
    return subprocess.run([DOCKER, "compose", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int((len(ordered) - 1) * pct))], 2)


async def create_riders(client, count):
    riders = []
    while len(riders) < count:
        batch = min(500, count - len(riders))
        response = await client.post("/api/eval/actors", json={
            "riders": batch, "restaurants": 0, "customers": 0,
            "near": {"lat": 37.4219, "lng": -122.084}, "rider_capacity": 2})
        response.raise_for_status()
        riders.extend(response.json()["riders"])
    return riders


async def run_scenario(count, duration, interval, concurrency):
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30, limits=limits) as client:
        riders = await create_riders(client, count)
        sem = asyncio.Semaphore(concurrency)
        latencies, statuses, errors = [], {}, []

        async def send_ping(rider, index):
            payload = {"lat": 37.4219 + (index % 13) * 0.000001,
                       "lng": -122.084 + (index % 17) * 0.000001}
            started = time.perf_counter()
            try:
                async with sem:
                    result = await client.post(f"/api/riders/{rider['id']}/location",
                        headers={"Authorization": f"Bearer {rider['token']}"}, json=payload)
                latencies.append((time.perf_counter() - started) * 1000)
                statuses[result.status_code] = statuses.get(result.status_code, 0) + 1
                if result.status_code != 200:
                    errors.append({"status": result.status_code, "body": result.text[:300]})
            except Exception as exc:  # record actual client transport/timeouts
                latencies.append((time.perf_counter() - started) * 1000)
                errors.append({"error": str(exc)[:300]})

        start = time.monotonic()
        burst_starts, burst_durations = [], []

        async def run_burst(round_number):
            burst_starts.append(time.monotonic())
            burst_start = time.monotonic()
            await asyncio.gather(*(send_ping(rider, round_number) for rider in riders))
            burst_durations.append(time.monotonic() - burst_start)

        bursts = []
        round_number = 0
        while time.monotonic() < start + duration:
            bursts.append(asyncio.create_task(run_burst(round_number)))
            round_number += 1
            next_tick = start + round_number * interval
            delay = next_tick - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        await asyncio.gather(*bursts)
        elapsed = time.monotonic() - start
        total = len(latencies)
        successful = statuses.get(200, 0)
        gaps = [round(burst_starts[i] - burst_starts[i - 1], 2)
                for i in range(1, len(burst_starts))]
        return {"riders": count, "target_interval_seconds": interval,
                "rounds": len(bursts), "burst_start_gaps_seconds": gaps,
                "burst_durations_seconds": [round(value, 2) for value in burst_durations],
                "target_cadence_met": all(gap <= interval * 1.05 for gap in gaps),
                "requests": total, "successful": successful, "statuses": statuses,
                "errors": len(errors), "elapsed_seconds_including_drain": round(elapsed, 2),
                "throughput_requests_per_second": round(total / max(elapsed, 0.001), 2),
                "latency_ms": {"p50": percentile(latencies, 0.50), "p95": percentile(latencies, 0.95),
                               "p99": percentile(latencies, 0.99),
                               "max": round(max(latencies), 2) if latencies else None,
                               "mean": round(statistics.mean(latencies), 2) if latencies else None},
                "first_errors": errors[:5]}


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration-seconds", type=int, default=15)
    parser.add_argument("--interval-seconds", type=int, default=5)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--output", type=Path, default=Path("work/location_benchmark.json"))
    args = parser.parse_args()
    if args.duration_seconds < args.interval_seconds or args.interval_seconds != 5:
        parser.error("duration must cover at least one round and cadence must be five seconds")
    before_rows = command("exec", "-T", "postgres", "psql", "-U", "tomato", "-d", "tomato",
                          "-Atc", "SELECT coalesce(sum(n_tup_ins+n_tup_upd),0) FROM pg_stat_user_tables WHERE relname='rider_locations'")
    scenarios = []
    for count in (100, 1000):
        scenarios.append(await run_scenario(count, args.duration_seconds,
                                            args.interval_seconds, args.concurrency))
    after_rows = command("exec", "-T", "postgres", "psql", "-U", "tomato", "-d", "tomato",
                         "-Atc", "SELECT coalesce(sum(n_tup_ins+n_tup_upd),0) FROM pg_stat_user_tables WHERE relname='rider_locations'")
    memory = command("exec", "-T", "redis", "redis-cli", "--raw", "INFO", "memory")
    used_memory = next((line.split(":", 1)[1] for line in memory.splitlines()
                        if line.startswith("used_memory:")), "unknown")
    result = {"base_url": BASE_URL, "cadence_seconds": args.interval_seconds,
              "max_concurrency": args.concurrency, "scenarios": scenarios,
              "postgres_rider_location_insert_update_stat_before": before_rows,
              "postgres_rider_location_insert_update_stat_after": after_rows,
              "redis_used_memory_bytes_after": used_memory,
              "note": "Local Docker Compose benchmark; not a production scalability claim."}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
