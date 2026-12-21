"""Run or export a CPU-pinned Single/Tree study with Excel-ready CSV files."""

import argparse
import csv
import json
import os
import platform
import subprocess
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = ["Single", *(f"Child {count}" for count in range(1, 11))]
DEFAULT_REQUESTS = [100, 300, 500, *range(1000, 10_001, 500)]
CHARTS = {
    "time_with_rtt": "total_with_rtt_s",
    "time_without_rtt": "total_without_rtt_s",
    "throughput_without_rtt": "throughput_without_rtt",
    "ordering_accuracy_ras": "ras_normalized",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_csv(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def export(destination, sources):
    rows = []
    for source in sources:
        for path in sorted(source.rglob("metrics.json")):
            metrics = read_json(path)
            metadata = read_json(path.with_name("metadata.json"))
            requests = read_json(path.with_name("requests.json"))
            times = sorted(item["generation_monotonic_ns"] for item in requests)
            gaps_ms = [(second - first) / 1_000_000 for first, second in zip(times, times[1:])]
            children = metrics["children"]
            row = {
                "configuration": CONFIGS[children],
                "samples": metadata["samples"],
                "seed": metadata["seed"],
                "concurrency": metadata["concurrency"],
                "scheduled_interval_ms": metadata["interval_ms"],
                "observed_median_generation_gap_ms": median(gaps_ms),
                "trial_directory": str(path.parent.resolve()),
                "phase": metadata.get("phase", "measurement"),
                **metrics,
            }
            if "ras_tied_pairs" in row:
                row["ras_tied_fraction"] = row["ras_tied_pairs"] / row["total_pairs"]
            rows.append(row)
    if not rows:
        return 0

    fields = list(dict.fromkeys(key for row in rows for key in row))
    write_csv(destination / "all_phases.csv", fields, rows)
    rows = [row for row in rows if row["phase"] == "measurement"]
    if not rows:
        return 0
    write_csv(destination / "trials.csv", fields, rows)

    inputs = ("requests", "samples", "concurrency", "scheduled_interval_ms")
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in (*inputs, "configuration"))].append(row)
    excluded = {*inputs, "configuration", "children", "seed", "trial_directory", "phase"}
    measures = [field for field in fields if field not in excluded]
    summary = []
    for key, group in sorted(groups.items()):
        row = dict(zip((*inputs, "configuration"), key, strict=True))
        row["trials"] = len(group)
        for measure in measures:
            values = [trial[measure] for trial in group if measure in trial]
            if values:
                row[f"median_{measure}"] = median(values)
                row[f"min_{measure}"] = min(values)
                row[f"max_{measure}"] = max(values)
        summary.append(row)
    write_csv(destination / "summary.csv", list(dict.fromkeys(key for row in summary for key in row)), summary)

    scaling_fields = ["children", "configuration", *inputs, "trials",
                      "median_throughput_without_rtt", "median_throughput_with_rtt"]
    scaling = [{**{key: row[key] for key in scaling_fields[1:]},
                "children": CONFIGS.index(row["configuration"])} for row in summary]
    write_csv(destination / "throughput_by_children.csv", scaling_fields,
              sorted(scaling, key=lambda row: (tuple(row[key] for key in inputs), row["children"])))
    latency_fields = ["configuration", *inputs, "seed", "throughput_without_rtt",
                      "ordering_latency_p50_ms", "ordering_latency_p95_ms",
                      "ordering_latency_from_generation_p50_ms", "ordering_latency_from_generation_p95_ms"]
    latency_rows = [{key: row[key] for key in latency_fields} for row in rows if "ordering_latency_p95_ms" in row]
    if latency_rows:
        write_csv(destination / "latency_vs_throughput.csv", latency_fields, latency_rows)

    configurations = CONFIGS[:max(5, max(row["children"] for row in rows) + 1)]
    for chart, measure in CHARTS.items():
        wide = {}
        for row in summary:
            key = tuple(row[name] for name in inputs)
            record = wide.setdefault(key, dict(zip(inputs, key, strict=True)))
            record[row["configuration"]] = row.get(f"median_{measure}", "")
        write_csv(destination / f"{chart}.csv", [*inputs, *configurations], wide.values())
    return len(rows)


def capture(*args):
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, check=False)
    return result.stdout.strip()


def cpu_layout(args):
    child_count = max(args.children)
    allowed = os.sched_getaffinity(0)
    topology = Path("/sys/devices/system/cpu")

    def core(cpu):
        return (topology / f"cpu{cpu}/topology/thread_siblings_list").read_text().strip()

    if args.auto_cpus:
        representatives = {}
        for cpu in sorted(allowed):
            representatives.setdefault(core(cpu), cpu)
        cpus = list(representatives.values())[:child_count + 2]
        if len(cpus) != child_count + 2:
            raise ValueError(f"Need {child_count + 2} distinct cores for parent, generator and children, "
                             f"but only {len(cpus)} are available")
        parent, generator, *children = cpus
    else:
        parent = 0 if args.parent_cpu is None else args.parent_cpu
        generator = 10 if args.generator_cpu is None else args.generator_cpu
        children = (args.child_cpus if args.child_cpus is not None else [2, 4, 6, 8])[:child_count]
        if len(children) < child_count:
            raise ValueError("Supply enough --child-cpus for the largest configuration, or use --auto-cpus")
        cpus = [parent, generator, *children]
        if set(cpus) - allowed:
            raise ValueError(f"CPU IDs outside the permitted affinity: {sorted(set(cpus) - allowed)}")
        if len({core(cpu) for cpu in cpus}) != len(cpus):
            raise ValueError("Parent, generator and children must use distinct cores")
    return {"single_or_parent": parent, "children": children, "generator": generator}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, nargs="+", default=DEFAULT_REQUESTS, help="default: 100, 300, 500, then 1000 to 10000 in steps of 500")
    parser.add_argument("--children", type=int, nargs="+", default=[1, 2, 3, 4])
    parser.add_argument("--auto-cpus", action="store_true", help="select one allowed CPU per distinct core")
    parser.add_argument("--parent-cpu", type=int)
    parser.add_argument("--generator-cpu", type=int)
    parser.add_argument("--child-cpus", type=int, nargs="+")
    parser.add_argument("--samples", type=int, default=500, help="probes per client (default: 500)")
    parser.add_argument("--repeats", type=int, default=1, help="measured trials per configuration (default: 1)")
    parser.add_argument("--warmup-runs", type=int, default=1, help="trials before measurement (default: 1)")
    parser.add_argument("--warmup-requests", type=int, default=20, help="up to this many requests per warmup (default: 20)")
    parser.add_argument("--warmup-samples", type=int, default=5, help="up to this many probes per warmup client (default: 5)")
    parser.add_argument("--cooldown-runs", type=int, default=0, help="trials after measurement (default: 0)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--interval-ms", type=float, default=0)
    parser.add_argument("--export-existing", nargs="+", type=Path)
    args = parser.parse_args()
    if not args.export_existing and (
        len(set(args.requests)) != len(args.requests)
        or len(set(args.children)) != len(args.children)
        or not 1 <= min(args.children) <= max(args.children) < len(CONFIGS)
        or min(args.requests) < max(2, max(args.children))
        or min(args.samples, args.repeats) < 1
        or min(args.warmup_runs, args.cooldown_runs) < 0
        or (args.warmup_runs and (args.warmup_requests < max(2, max(args.children)) or args.warmup_samples < 1))
        or not 0 <= args.interval_ms < float("inf")
    ):
        parser.error("Invalid study configuration")
    affinity = None
    if not args.export_existing:
        if args.auto_cpus and any(value is not None for value in (args.parent_cpu, args.generator_cpu, args.child_cpus)):
            parser.error("Use --auto-cpus or explicit CPU IDs")
        try:
            affinity = cpu_layout(args)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))

    timestamp = datetime.now(timezone.utc)
    destination = ROOT / "results" / f"{timestamp:%Y%m%dT%H%M%SZ}-http-study-{uuid.uuid4().hex[:8]}"
    if args.export_existing and any(not path.is_dir() for path in args.export_existing):
        parser.error("Each --export-existing path must be a trial-group directory")
    destination.mkdir(parents=True)
    print(f"Study: {destination}", flush=True)
    metadata = {
        "started_at": timestamp.isoformat(),
        "git_commit": capture("git", "rev-parse", "HEAD"),
        "git_status": capture("git", "status", "--short"),
        "cpu_topology": capture("lscpu", "-e=CPU,CORE,SOCKET"),
        "platform": platform.platform(),
        "python": sys.version,
        "cpu_affinity": affinity,
        "mode": "export_existing" if args.export_existing else "new_measurement",
        "http_connection_policy": "new_tcp_connection_per_request",
        "parameters": vars(args),
    }
    (destination / "study.json").write_text(json.dumps(metadata, indent=2, default=str) + "\n", encoding="utf-8")

    if args.export_existing:
        print(f"Exported {export(destination, args.export_existing)} trials.", flush=True)
        return

    sources = []
    for index, count in enumerate(args.requests):
        shift = index % len(args.children)
        children = args.children[shift:] + args.children[:shift]
        directory = destination / f"n{count}"
        try:
            subprocess.run(
                ["bash", "run_local_http_experiment.sh", str(count), ",".join(map(str, children)),
                 str(args.samples), str(args.seed)],
                cwd=ROOT, check=True,
                env={**os.environ, "LAMPORT_RUN_DIR": str(directory),
                     "LAMPORT_PYTHON": sys.executable, "LAMPORT_INTERVAL_MS": str(args.interval_ms),
                     "LAMPORT_PARENT_CPU": str(affinity["single_or_parent"]),
                     "LAMPORT_GENERATOR_CPU": str(affinity["generator"]),
                     "LAMPORT_CHILD_CPUS": ",".join(map(str, affinity["children"])),
                     "LAMPORT_WARMUP_RUNS": str(args.warmup_runs),
                     "LAMPORT_WARMUP_REQUESTS": str(min(args.warmup_requests, count)),
                     "LAMPORT_WARMUP_SAMPLES": str(min(args.warmup_samples, args.samples)),
                     "LAMPORT_MEASUREMENT_RUNS": str(args.repeats),
                     "LAMPORT_COOLDOWN_RUNS": str(args.cooldown_runs)},
            )
        except subprocess.CalledProcessError as exc:
            sys.exit(f"Study stopped at {count} requests (exit {exc.returncode}).")
        finally:
            sources.append(directory)
            print(f"Exported {export(destination, sources)} measured trials.", flush=True)


if __name__ == "__main__":
    main()
