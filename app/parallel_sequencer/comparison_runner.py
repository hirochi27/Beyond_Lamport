"""Benchmark linear ordering with the same prepared inputs for every topology."""

import argparse
import csv
import json
import multiprocessing
import os
import platform
import subprocess
import sys
import uuid
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter, process_time

from .child import order_child_requests
from .experiment_runner import NS_PER_MS, estimate_simulated_offset, order_sequential_baseline
from .models import ChildRequest, OrderedRequestForParent, ParentUserOffsetDistribution
from .parent import merge_child_sequences

ROOT = Path(__file__).resolve().parents[2]


def make_input(count, samples, seed):
    rng = Random(seed)
    requests = []
    generation_times = {}
    offsets = {}
    for index in range(count):
        user = f"user-{index + 1}"
        generated_ns = index * 10 * NS_PER_MS
        clock_offset_ns = rng.randint(-150, 150) * NS_PER_MS
        jitter_ns = 20 * NS_PER_MS
        timestamp_ns = generated_ns + round(rng.gauss(clock_offset_ns, jitter_ns))
        requests.append(ChildRequest(user, user, timestamp_ns))
        generation_times[user] = generated_ns
        offsets[user] = estimate_simulated_offset(user, -clock_offset_ns, jitter_ns, samples, rng)
    rng.shuffle(requests)
    return requests, generation_times, offsets


def order_single(requests, offsets):
    return order_sequential_baseline([
        OrderedRequestForParent(
            request.message_id,
            request.client_timestamp_ns,
            ParentUserOffsetDistribution(
                "single", request.client_id,
                offsets[request.client_id].average_offset_seconds,
                offsets[request.client_id].stddev_offset_seconds ** 2,
            ),
        )
        for request in requests
    ])


def initialize_worker(barrier):
    barrier.wait(timeout=30)


def order_child(requests, parent_offset, offsets):
    start = perf_counter()
    cpu_start = process_time()
    ordered = order_child_requests(requests, parent_offset, offsets)
    return ordered, {
        "pid": os.getpid(),
        "start_s": start,
        "end_s": perf_counter(),
        "cpu_s": process_time() - cpu_start,
    }


def order_hierarchical(pool, requests, offsets, parent_offsets):
    groups = [[] for _ in parent_offsets]
    for index, request in enumerate(requests):
        groups[index % len(groups)].append(request)
    futures = [
        pool.submit(
            order_child, group, parent_offset,
            {request.client_id: offsets[request.client_id] for request in group},
        )
        for group, parent_offset in zip(groups, parent_offsets, strict=True)
    ]
    results = [future.result() for future in futures]
    return merge_child_sequences(sequence for sequence, _ in results), [
        stats for _, stats in results
    ]


def measure(requests, generation_times, offsets, parent_offsets, pool):
    start = perf_counter()
    if pool is None:
        ordered = order_single(requests, offsets)
        workers = []
    else:
        ordered, workers = order_hierarchical(pool, requests, offsets, parent_offsets)
    elapsed = perf_counter() - start

    ids = [request.message_id for request in ordered]
    if len(ids) != len(generation_times) or set(ids) != generation_times.keys():
        raise ValueError("Output is not a permutation of the input requests")
    times = [generation_times[message_id] for message_id in ids]
    inversions = sum(first > second for first, second in combinations(times, 2))
    pairs = len(times) * (len(times) - 1) // 2
    return {
        "total_without_rtt": elapsed,
        "throughput_without_rtt": len(ids) / elapsed,
        "inverted_pairs": inversions,
        "total_pairs": pairs,
        "inversion_rate": inversions / pairs,
        "order": ids,
        "workers": workers,
    }


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def git_output(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def run(args, destination):
    started_at = datetime.now(timezone.utc).isoformat()
    cpu = json.loads(subprocess.check_output(["lscpu", "-J"], text=True))
    metadata = {
        "started_at": started_at,
        "git_commit": git_output("rev-parse", "HEAD"),
        "git_status": git_output("status", "--short"),
        "python": sys.version,
        "os": platform.platform(),
        "cpu": cpu,
        "available_logical_cpus": len(os.sched_getaffinity(0)),
        "memory": Path("/proc/meminfo").read_text().splitlines()[0],
        "conditions": vars(args),
        "scope": "Prepared inputs and warm workers through final linear order",
        "clock_model": "Identical user distributions; parent and child clocks are aligned",
    }
    write_json(destination / "metadata.json", metadata)
    rows = []
    context = multiprocessing.get_context("spawn")
    with ExitStack() as stack:
        pools = {}
        for children in range(1, args.children + 1):
            barrier = context.Barrier(children)
            pool = stack.enter_context(ProcessPoolExecutor(
                max_workers=children, mp_context=context,
                initializer=initialize_worker, initargs=(barrier,),
            ))
            # Submitting all tasks starts every process; the initializer gates readiness.
            warmup = [pool.submit(os.getpid) for _ in range(children)]
            for future in warmup:
                future.result(timeout=35)
            pools[children] = pool
        for count in args.requests:
            for repeat in range(1, args.repeats + 1):
                seed = args.seed + repeat - 1
                requests, generation_times, offsets = make_input(count, args.samples, seed)
                parent_offsets = [
                    estimate_simulated_offset(f"child-{index + 1}", 0, 0, args.samples, Random(seed))
                    for index in range(args.children)
                ]
                trial = destination / f"n{count}-r{repeat}"
                trial.mkdir()
                write_json(trial / "input.json", {
                    "requests": [asdict(request) for request in requests],
                    "generation_times_ns": generation_times,
                    "user_offsets": {key: asdict(value) for key, value in offsets.items()},
                    "parent_child_offsets": [asdict(offset) for offset in parent_offsets],
                })

                # Rotate configuration order across repeats to limit run-order bias.
                configurations = list(range(args.children + 1))
                shift = (repeat - 1) % len(configurations)
                results = {
                    children: measure(
                        requests, generation_times, offsets, parent_offsets[:children],
                        pools.get(children),
                    )
                    for children in configurations[shift:] + configurations[:shift]
                }
                baseline = results[0]["total_without_rtt"]
                for children, result in sorted(results.items()):
                    name = "single" if children == 0 else f"child-{children}"
                    result["speedup_without_rtt"] = baseline / result["total_without_rtt"]
                    write_json(trial / f"{name}.json", result)
                    rows.append({
                        "requests": count, "repeat": repeat, "seed": seed,
                        "samples": args.samples, "children": children,
                        **{key: value for key, value in result.items() if key not in {"order", "workers"}},
                    })
                print(f"{count} requests, repeat {repeat}: {len(results)} configurations", flush=True)
    write_csv(destination / "trials.csv", rows)
    summary = []
    for count in args.requests:
        single = median(row["total_without_rtt"] for row in rows
                        if row["requests"] == count and row["children"] == 0)
        for children in range(args.children + 1):
            group = [row for row in rows if row["requests"] == count and row["children"] == children]
            elapsed = median(row["total_without_rtt"] for row in group)
            summary.append({
                "requests": count, "children": children, "repeats": len(group),
                "median_total_without_rtt": elapsed,
                "median_throughput_without_rtt": median(row["throughput_without_rtt"] for row in group),
                "speedup_without_rtt": single / elapsed,
                "median_inversion_rate": median(row["inversion_rate"] for row in group),
            })
    write_csv(destination / "summary.csv", summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", nargs="+", type=int, default=[100, 300, 500, 1000])
    parser.add_argument("--children", type=int, default=4)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.children <= min(args.requests) or min(args.requests) < 2:
        parser.error("Each request count must be at least two and no lower than the number of children")
    if len(set(args.requests)) != len(args.requests) or min(args.samples, args.repeats) < 1:
        parser.error("Request counts must be unique, and samples and repeats must be positive")
    timestamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
    destination = ROOT / "results" / f"{timestamp}-comparison-{uuid.uuid4().hex[:8]}"
    destination.mkdir()
    print(destination, flush=True)
    run(args, destination)


if __name__ == "__main__":
    main()
