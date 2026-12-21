"""Send repeatable Single or Tree experiment workloads from a separate PC."""

import argparse
import csv
import gzip
import json
import math
import platform
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from random import Random

from ..beyond_lamport import FairSequencer
from ..probe_client import get_json, post_json
from .models import OrderedRequestForParent, ParentUserOffsetDistribution
from .parent import parent_clock_message


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def workload(count, samples, seed):
    rng = Random(seed)
    users = []
    for index in range(count):
        mean = rng.randint(-150, 150) * 1_000_000
        users.append({
            "client_id": f"user-{index + 1}",
            "mean_offset_ns": mean,
            "stddev_offset_ns": 20_000_000,
            "message_offset_ns": round(rng.gauss(mean, 20_000_000)),
            "probe_offsets_ns": [round(rng.gauss(mean, 20_000_000)) for _ in range(samples)],
        })
    return users


def collect_user_probes(receiver, user):
    records = []
    for offset in user["probe_offsets_ns"]:
        start = time.monotonic_ns()
        t1 = time.time_ns()
        probe = get_json(f"{receiver}/api/clock-probe")
        t4 = time.time_ns()
        rtt_ns = time.monotonic_ns() - start
        response = post_json(f"{receiver}/api/clock-offset-samples", {
            "client_id": user["client_id"],
            "client_send_time_ns": t1 + offset,
            "client_receive_time_ns": t4 + offset,
            **probe,
        })
        records.append({"observed_rtt_ns": rtt_ns, "applied_offset_ns": offset,
                        "started_monotonic_ns": start, "registered_monotonic_ns": time.monotonic_ns(),
                        **response})
    return records


def send_message(receiver, user, row):
    sent = time.monotonic_ns()
    response = post_json(f"{receiver}/api/request-messages", {
        "client_id": user["client_id"],
        "client_timestamp_ns": row["client_timestamp_ns"],
        "payload": {"request_id": user["client_id"]},
    })
    return {**row, "send_started_monotonic_ns": sent,
            "acknowledged_monotonic_ns": time.monotonic_ns(), **response}


def rank_agreement(batches, true_ranks):
    correct = incorrect = tied = 0
    ranked = [(rank, true_ranks[message_id])
              for rank, batch in enumerate(batches) for message_id in batch]
    for (first_rank, first_true), (second_rank, second_true) in combinations(ranked, 2):
        if first_rank == second_rank:
            tied += 1
        elif first_true < second_true:
            correct += 1
        else:
            incorrect += 1
    pairs = correct + incorrect + tied
    return {
        "ras": correct - incorrect,
        "ras_normalized": (correct - incorrect) / pairs if pairs else 0.0,
        "ras_correct_pairs": correct,
        "ras_incorrect_pairs": incorrect,
        "ras_tied_pairs": tied,
    }


def evaluation_batches(result):
    requests = [
        OrderedRequestForParent(
            message_id=item["message_id"],
            client_timestamp_ns=item["client_timestamp_ns"],
            parent_user_offset=ParentUserOffsetDistribution(**item["parent_user_offset"]),
        )
        for item in result["ordered_requests"]
    ]
    if [item.message_id for item in requests] != result["ordered_message_ids"]:
        raise ValueError("Returned request details do not match the final order")
    sequencer = FairSequencer()
    batches = sequencer.batch_ordered_messages([parent_clock_message(item) for item in requests])
    return [[item.message_id for item in batch] for batch in batches], sequencer.model.confidence_threshold


def write_timeline(path, start_ns, end_ns, events, outstanding_events=None):
    second = 1_000_000_000
    duration_ns = end_ns - start_ns
    bucket_count = max(1, (duration_ns + second - 1) // second)
    counts = {name: [0] * bucket_count for name in events}
    for name, timestamps in events.items():
        for timestamp in timestamps:
            index = min((timestamp - start_ns) // second, bucket_count - 1)
            counts[name][index] += 1

    with path.open("w", newline="", encoding="utf-8-sig") as output:
        fields = ["start_s", "duration_s", *events, *(f"{name}_per_s" for name in events)]
        if outstanding_events:
            fields.append("outstanding_at_end")
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        outstanding = 0
        for index in range(bucket_count):
            width = min(second, duration_ns - index * second) / second
            row = {name: values[index] for name, values in counts.items()}
            data = {"start_s": index, "duration_s": width, **row,
                    **{f"{name}_per_s": count / width for name, count in row.items()}}
            if outstanding_events:
                started, completed = outstanding_events
                outstanding += row[started] - row[completed]
                data["outstanding_at_end"] = outstanding
            writer.writerow(data)


def latency_percentiles(records, field):
    values = sorted(record[field] / 1_000_000 for record in records)
    return {f"{field.removesuffix('_ns')}_p{percentile}_ms":
            values[math.ceil(len(values) * percentile / 100) - 1] for percentile in (50, 95)}


def run(args, output, users):
    receivers = [url.rstrip("/") for url in args.receivers]
    parent = args.parent.rstrip("/") if args.parent else None
    assignments = [receivers[index % len(receivers)] for index in range(len(users))]
    counts = [assignments.count(receiver) for receiver in receivers]
    for receiver in receivers:
        post_json(f"{receiver}/api/experiment/reset", {})

    with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        probe_start = time.monotonic_ns()
        calibrations = []
        if parent:
            calibrations = list(executor.map(
                lambda url: post_json(
                    f"{url}/api/parent-clock/calibrate",
                    {"samples": args.samples},
                    # This response waits for every probe and the child's inter-probe sleeps.
                    timeout=max(60, args.samples * 0.05),
                ),
                receivers,
            ))
        calibration_end = time.monotonic_ns()
        probes = list(executor.map(collect_user_probes, assignments, users))
        probe_end = time.monotonic_ns()

        send_start = time.monotonic_ns()
        pending = []
        for index, (receiver, user) in enumerate(zip(assignments, users, strict=True)):
            target_ns = send_start + round(index * args.interval_ms * 1_000_000)
            remaining = target_ns - time.monotonic_ns()
            if remaining > 0:
                time.sleep(remaining / 1_000_000_000)
            generated = time.monotonic_ns()
            wall_time = time.time_ns()
            row = {
                "generation_rank": index,
                "generation_monotonic_ns": generated,
                "generation_wall_ns": wall_time,
                "client_timestamp_ns": wall_time + user["message_offset_ns"],
                "receiver": receiver,
            }
            pending.append(executor.submit(send_message, receiver, user, row))
        submitted = [future.result() for future in pending]
        result = post_json(
            f"{parent or receivers[0]}/api/request-messages/topological-order",
            {"expected_counts": counts},
            timeout=120,
        )
        finish = time.monotonic_ns()

    ordered_ids = result["ordered_message_ids"]
    for row in submitted:
        row["ack_latency_ns"] = row["acknowledged_monotonic_ns"] - row["send_started_monotonic_ns"]
        row["ordering_latency_ns"] = finish - row["send_started_monotonic_ns"]
        row["ordering_latency_from_generation_ns"] = finish - row["generation_monotonic_ns"]
    write_json(output / "timing.json", {
        "probe_start_monotonic_ns": probe_start,
        "parent_calibration_end_monotonic_ns": calibration_end,
        "probe_end_monotonic_ns": probe_end,
        "send_start_monotonic_ns": send_start,
        "final_order_received_monotonic_ns": finish,
    })
    write_timeline(output / "probe_timeline.csv", probe_start, probe_end, {
        "probes_started": (sample["started_monotonic_ns"] for group in probes for sample in group),
        "probes_registered": (sample["registered_monotonic_ns"] for group in probes for sample in group),
    })
    write_timeline(output / "request_timeline.csv", send_start, finish, {
        "generated": (row["generation_monotonic_ns"] for row in submitted),
        "sent": (row["send_started_monotonic_ns"] for row in submitted),
        "acknowledged": (row["acknowledged_monotonic_ns"] for row in submitted),
    }, outstanding_events=("generated", "acknowledged"))
    with gzip.open(output / "probes.json.gz", "wt", encoding="utf-8", compresslevel=3) as archive:
        json.dump({"calibrations": calibrations, "user_probes": probes}, archive, separators=(",", ":"))
    write_json(output / "requests.json", submitted)
    write_json(output / "final_order.json", result)

    ranks = {row["request_message"]["message_id"]: row["generation_rank"] for row in submitted}
    if len(ranks) != len(users) or len(ordered_ids) != len(users) or set(ordered_ids) != ranks.keys():
        raise ValueError("Final order does not contain exactly the submitted requests")
    order = [ranks[message_id] for message_id in ordered_ids]
    inversions = sum(first > second for first, second in combinations(order, 2))
    pairs = len(users) * (len(users) - 1) // 2
    # Rank scoring happens on the generator after both wall-clock timers stop.
    batches, threshold = evaluation_batches(result)
    ras = rank_agreement(batches, ranks)
    write_json(output / "rank_batches.json", {"batch_threshold": threshold, "batches": batches})
    without_rtt = (finish - send_start) / 1_000_000_000
    with_rtt = (finish - probe_start) / 1_000_000_000
    return {
        "requests": len(users),
        "children": len(receivers) if parent else 0,
        "probe_phase_s": (probe_end - probe_start) / 1_000_000_000,
        "parent_calibration_s": (calibration_end - probe_start) / 1_000_000_000 if parent else 0.0,
        "total_without_rtt_s": without_rtt,
        "total_with_rtt_s": with_rtt,
        "throughput_without_rtt": len(users) / without_rtt,
        "throughput_with_rtt": len(users) / with_rtt,
        "inverted_pairs": inversions,
        "total_pairs": pairs,
        "inversion_rate": inversions / pairs,
        **latency_percentiles(submitted, "ack_latency_ns"),
        **latency_percentiles(submitted, "ordering_latency_ns"),
        **latency_percentiles(submitted, "ordering_latency_from_generation_ns"),
        **ras,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receivers", nargs="+", required=True)
    parser.add_argument("--parent", help="Tree parent URL; omit for Single")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--samples", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--interval-ms", type=float, default=0)
    parser.add_argument("--output-root", type=Path, default=Path("results"))
    parser.add_argument("--baseline", type=Path, help="Single trial directory for paired speedup")
    parser.add_argument("--phase", choices=("warmup", "measurement", "cooldown"), default="measurement")
    args = parser.parse_args()
    if args.requests < 2 or min(args.samples, args.concurrency) < 1:
        parser.error("Use at least two requests and positive samples and concurrency")
    if not math.isfinite(args.interval_ms) or args.interval_ms < 0:
        parser.error("--interval-ms must be finite and nonnegative")
    if len(set(url.rstrip("/") for url in args.receivers)) != len(args.receivers):
        parser.error("Receiver URLs must be distinct")
    if not args.parent and len(args.receivers) != 1:
        parser.error("Single takes exactly one receiver")
    if len(args.receivers) > args.requests:
        parser.error("Use at least one request per receiver")

    users = workload(args.requests, args.samples, args.seed)
    baseline = None
    if args.baseline:
        if not args.parent:
            parser.error("--baseline applies to Tree trials")
        try:
            baseline = json.loads((args.baseline / "metrics.json").read_text(encoding="utf-8"))
            metadata = json.loads((args.baseline / "metadata.json").read_text(encoding="utf-8"))
            baseline_users = json.loads((args.baseline / "workload.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            parser.error(f"Could not read baseline: {exc}")
        if (baseline.get("children") != 0 or baseline_users != users
                or metadata.get("concurrency") != args.concurrency
                or metadata.get("interval_ms") != args.interval_ms):
            parser.error("Baseline must be Single with identical workload, concurrency and interval")

    timestamp = datetime.now(timezone.utc)
    output = args.output_root / f"{timestamp:%Y%m%dT%H%M%SZ}-lan-{uuid.uuid4().hex[:8]}"
    output.mkdir(parents=True)
    write_json(output / "workload.json", users)
    write_json(output / "metadata.json", {
        "started_at": timestamp.isoformat(),
        "generator_python": sys.version,
        "generator_platform": platform.platform(),
        "http_connection_policy": "new_tcp_connection_per_request",
        **{key: value for key, value in vars(args).items() if key not in {"output_root", "baseline"}},
        "baseline": str(args.baseline.resolve()) if args.baseline else None,
    })
    print(output, flush=True)
    try:
        result = run(args, output, users)
    except Exception as exc:
        write_json(output / "error.json", {"error": str(exc)})
        raise
    if baseline is not None:
        for scope in ("without_rtt", "with_rtt"):
            result[f"speedup_{scope}"] = baseline[f"total_{scope}_s"] / result[f"total_{scope}_s"]
    write_json(output / "metrics.json", result)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
