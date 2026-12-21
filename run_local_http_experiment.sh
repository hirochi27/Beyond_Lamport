#!/usr/bin/env bash
# Usage: bash run_local_http_experiment.sh [requests] [children or comma-separated list] [samples] [seed]
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

python_path=${LAMPORT_PYTHON:-"$HOME/.venvs/beyond-lamport/bin/python"}
requests=${1:-10}
children=${2:-1}
samples=${3:-5}
seed=${4:-42}
warmup_runs=${LAMPORT_WARMUP_RUNS:-0}
warmup_requests=${LAMPORT_WARMUP_REQUESTS:-$requests}
warmup_samples=${LAMPORT_WARMUP_SAMPLES:-$samples}
measurement_runs=${LAMPORT_MEASUREMENT_RUNS:-1}
cooldown_runs=${LAMPORT_COOLDOWN_RUNS:-0}
if [[ ! $children =~ ^([1-9]|10)(,([1-9]|10))*$ ]]; then
    echo "Choose one or more child counts from 1 through 10." >&2
    exit 2
fi
IFS=, read -r -a configurations <<< "$children"

parent_port=18000
parent_cpu=${LAMPORT_PARENT_CPU:-0}
generator_cpu=${LAMPORT_GENERATOR_CPU:-10}
IFS=, read -r -a child_cpus <<< "${LAMPORT_CHILD_CPUS:-2,4,6,8}"
child_ports=()
receiver_urls=()
max_children=0
for count in "${configurations[@]}"; do
    if (( count > max_children )); then max_children=$count; fi
done
if (( max_children > ${#child_cpus[@]} )); then
    echo "Supply a CPU ID for each child through LAMPORT_CHILD_CPUS." >&2
    exit 2
fi
for ((index=0; index<max_children; index++)); do
    port=$((parent_port + index + 1))
    child_ports+=("$port")
    receiver_urls+=("http://127.0.0.1:$port")
done

# Fail before starting any process if the ports are unavailable.
"$python_path" -B - "$parent_port" "${child_ports[@]}" <<'PY'
import socket
import sys
from contextlib import ExitStack

with ExitStack() as stack:
    for value in sys.argv[1:]:
        port = int(value)
        try:
            listener = stack.enter_context(socket.socket())
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
        except OSError as exc:
            sys.exit(f"Cannot bind test port {port}: {exc}")
PY

mkdir -p results
if [[ -n ${LAMPORT_RUN_DIR:-} ]]; then
    output=$LAMPORT_RUN_DIR
    mkdir -- "$output"
else
    output=$(mktemp -d "results/local-http-$(date +%Y%m%dT%H%M%S)-XXXXXX")
fi
printf 'Results: %s\n' "$output"
pids=()

stop_servers() {
    local pid
    for pid in "${pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    for pid in "${pids[@]}"; do
        wait "$pid" 2>/dev/null || true
    done
    pids=()
}
trap stop_servers EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start_server() {
    local cpu=$1 port=$2 name=$3 attempt
    shift 3
    taskset -c "$cpu" "$python_path" -B -m app.parallel_sequencer.http_api "$@" \
        --host 127.0.0.1 --port "$port" --no-access-log >"$output/$name.log" 2>&1 &
    local pid=$!
    pids+=("$pid")
    for ((attempt=0; attempt<50; attempt++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        if curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
            printf '%s CPU %s PID %s\n' "$name" "$cpu" "$pid" >>"$output/cpu-affinity.log"
            awk '/^Cpus_allowed_list:/ {print}' "/proc/$pid/status" >>"$output/cpu-affinity.log"
            return
        fi
        sleep 0.1
    done
    echo "Server $name failed to become ready. See $output/$name.log" >&2
    return 1
}

run_load() {
    local trial_seed=$1 trial_requests=$2 trial_samples=$3
    shift 3
    taskset -c "$generator_cpu" "$python_path" -B -m app.parallel_sequencer.lan_experiment \
        --requests "$trial_requests" --samples "$trial_samples" --seed "$trial_seed" \
        --interval-ms "${LAMPORT_INTERVAL_MS:-0}" "$@"
}

run_series() {
    local directory=$1 phase phase_count index trial_dir trial_seed trial_requests trial_samples
    shift
    local -a baseline_args baseline
    for phase in warmup measurement cooldown; do
        trial_requests=$requests
        trial_samples=$samples
        case "$phase" in
            warmup)
                phase_count=$warmup_runs
                trial_requests=$warmup_requests
                trial_samples=$warmup_samples
                ;;
            measurement) phase_count=$measurement_runs ;;
            cooldown) phase_count=$cooldown_runs ;;
        esac
        for ((index=1; index<=phase_count; index++)); do
            case "$phase" in
                warmup) trial_seed=$((seed - warmup_runs + index - 1)) ;;
                measurement) trial_seed=$((seed + index - 1)) ;;
                cooldown) trial_seed=$((seed + measurement_runs + index - 1)) ;;
            esac
            trial_dir="$output/$phase-$index"
            if (( warmup_runs == 0 && measurement_runs == 1 && cooldown_runs == 0 )); then
                trial_dir="$output"
            fi
            baseline_args=()
            if [[ $directory != single && $phase == measurement ]]; then
                baseline=("$trial_dir"/single/*)
                baseline_args=(--baseline "${baseline[0]}")
            fi
            run_load "$trial_seed" "$trial_requests" "$trial_samples" \
                --phase "$phase" --output-root "$trial_dir/$directory" \
                "${baseline_args[@]}" "$@"
        done
    done
}

start_server "$parent_cpu" "$parent_port" single single
run_series single --receivers "http://127.0.0.1:$parent_port"
stop_servers

for count in "${configurations[@]}"; do
    start_server "$parent_cpu" "$parent_port" "tree-$count-parent" parent --child-ports "${child_ports[@]:0:count}"
    for ((index=0; index<count; index++)); do
        start_server "${child_cpus[index]}" "${child_ports[index]}" "tree-$count-child-$((index+1))" \
            child --child-id "child-$((index+1))" --parent-port "$parent_port"
    done
    tree_dir="tree-$count"
    if (( ${#configurations[@]} == 1 )); then tree_dir="tree"; fi
    run_series "$tree_dir" --parent "http://127.0.0.1:$parent_port" --receivers "${receiver_urls[@]:0:count}"
    stop_servers
done

printf 'Results: %s\n' "$output"
