#!/usr/bin/env bash
# Usage: bash run_local_http_experiment.sh [requests] [children or comma-separated list] [samples] [seed]
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

python_path=${LAMPORT_PYTHON:-"$HOME/.venvs/beyond-lamport/bin/python"}
requests=${1:-10}
children=${2:-1}
samples=${3:-5}
seed=${4:-42}
if [[ ! $children =~ ^[1-4](,[1-4])*$ ]]; then
    echo "Choose one or more child counts from 1 through 4." >&2
    exit 2
fi
IFS=, read -r -a configurations <<< "$children"

parent_port=18000
child_cpus=(2 4 6 8)
child_ports=()
receiver_urls=()
max_children=0
for count in "${configurations[@]}"; do
    if (( count > max_children )); then max_children=$count; fi
done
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
    taskset -c 10 "$python_path" -B -m app.parallel_sequencer.lan_experiment \
        --requests "$requests" --samples "$samples" --seed "$seed" \
        --interval-ms "${LAMPORT_INTERVAL_MS:-0}" "$@"
}

start_server 0 "$parent_port" single single
run_load --receivers "http://127.0.0.1:$parent_port" --output-root "$output/single"
stop_servers

baseline=("$output"/single/*)
for count in "${configurations[@]}"; do
    start_server 0 "$parent_port" "tree-$count-parent" parent --child-ports "${child_ports[@]:0:count}"
    for ((index=0; index<count; index++)); do
        start_server "${child_cpus[index]}" "${child_ports[index]}" "tree-$count-child-$((index+1))" \
            child --child-id "child-$((index+1))" --parent-port "$parent_port"
    done
    tree_dir="$output/tree-$count"
    if (( ${#configurations[@]} == 1 )); then tree_dir="$output/tree"; fi
    run_load --parent "http://127.0.0.1:$parent_port" --receivers "${receiver_urls[@]:0:count}" \
        --output-root "$tree_dir" --baseline "${baseline[0]}"
    stop_servers
done

printf 'Results: %s\n' "$output"
