"""HTTP entry points for one Tree parent and its child sequencers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Lock
from typing import Annotated
from urllib.error import URLError

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, TypeAdapter

from ..beyond_lamport import ClockOffsetEstimator, ClockProbeSample
from ..main import (
    ClockProbeSampleRequest,
    RequestMessageRequest,
    build_probe_response,
    build_probe_sample,
    build_request_message,
    clock_probe,
    health,
)
from ..probe_client import post_json
from .child import measure_parent_clock_offset, order_child_requests
from .models import ChildRequest, OrderedRequestForParent
from .parent import merge_child_sequences


class CalibrationRequest(BaseModel):
    samples: int = Field(default=20, gt=0)
    warmup: int = Field(default=2, ge=0)
    interval: float = Field(default=0.01, ge=0, allow_inf_nan=False)


class ChildOrderRequest(BaseModel):
    expected_count: int = Field(ge=0)


class TreeOrderRequest(BaseModel):
    expected_counts: list[Annotated[int, Field(ge=0)]]


CHILD_SEQUENCE = TypeAdapter(list[OrderedRequestForParent])


def add_common_routes(app: FastAPI) -> None:
    app.add_api_route("/api/health", health)
    app.add_api_route("/api/clock-probe", clock_probe)


def create_child_app(child_id: str, parent_port: int | None) -> FastAPI:
    app = FastAPI(title=f"Beyond Lamport Tree {child_id}")
    add_common_routes(app)
    lock = Lock()
    estimator = ClockOffsetEstimator()
    messages: list[dict] = []
    identity_offset = None
    if parent_port is None:
        identity_offset = ClockOffsetEstimator().add_sample(ClockProbeSample(child_id, 0, 1, 1, 2))
    parent_offset = identity_offset
    sealed_order = None
    generation = 0

    @app.post("/api/experiment/reset")
    def reset():
        nonlocal estimator, sealed_order, parent_offset, generation
        with lock:
            estimator = ClockOffsetEstimator()
            messages.clear()
            parent_offset = identity_offset
            sealed_order = None
            generation += 1
        return {"status": "ready"}

    @app.post("/api/parent-clock/calibrate")
    def calibrate(request: CalibrationRequest):
        nonlocal parent_offset
        if parent_port is None:
            raise HTTPException(400, "Single has no parent clock to calibrate")
        with lock:
            if sealed_order is not None:
                raise HTTPException(409, "This run is finalized; reset before recalibrating")
            current_generation = generation
        try:
            offset = measure_parent_clock_offset(
                f"http://127.0.0.1:{parent_port}",
                child_id,
                sample_count=request.samples,
                warmup_count=request.warmup,
                interval=request.interval,
            )
        except (OSError, ValueError, KeyError) as exc:
            raise HTTPException(502, "Parent clock probe failed") from exc
        with lock:
            if current_generation != generation or sealed_order is not None:
                raise HTTPException(409, "The run changed during calibration")
            parent_offset = offset
        return asdict(offset)

    @app.post("/api/clock-offset-samples")
    def add_sample(request: ClockProbeSampleRequest):
        sample = build_probe_sample(request)
        with lock:
            if sealed_order is not None:
                raise HTTPException(409, "This run is finalized")
            distribution = estimator.add_sample(sample)
        return build_probe_response(sample, distribution)

    @app.get("/api/clock-offset-distributions")
    def distributions():
        with lock:
            return {"distributions": [asdict(offset) for offset in estimator.distributions()]}

    @app.post("/api/request-messages")
    def add_message(request: RequestMessageRequest):
        with lock:
            if sealed_order is not None:
                raise HTTPException(409, "This run is finalized")
            message = build_request_message(request)
            messages.append(message)
        return {"request_message": message}

    @app.post("/api/internal/ordered-requests")
    def ordered_requests(request: ChildOrderRequest):
        nonlocal sealed_order
        with lock:
            if len(messages) != request.expected_count:
                raise HTTPException(409, f"{child_id} has {len(messages)} of {request.expected_count} requests")
            if sealed_order is None:
                if messages and parent_offset is None:
                    raise HTTPException(409, f"{child_id} needs parent clock calibration")
                requests = [
                    ChildRequest(message["message_id"], message["client_id"], message["client_timestamp_ns"])
                    for message in messages
                ]
                try:
                    offsets = {
                        client_id: estimator.distribution_for(client_id)
                        for client_id in {item.client_id for item in requests}
                    }
                    sealed_order = order_child_requests(requests, parent_offset, offsets) if requests else []
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
            return {"child_id": child_id, "requests": [asdict(item) for item in sealed_order]}

    if parent_port is None:
        @app.post("/api/request-messages/topological-order")
        def finalize_single(request: TreeOrderRequest):
            if len(request.expected_counts) != 1:
                raise HTTPException(422, "Supply one expected count for Single")
            result = ordered_requests(ChildOrderRequest(expected_count=request.expected_counts[0]))
            items = result["requests"]
            return {"ordered_message_ids": [item["message_id"] for item in items], "ordered_requests": items}

    return app


def fetch_child_order(port: int, expected_count: int) -> list[OrderedRequestForParent]:
    try:
        response = post_json(
            f"http://127.0.0.1:{port}/api/internal/ordered-requests",
            {"expected_count": expected_count},
            timeout=60,
        )
        items = CHILD_SEQUENCE.validate_python(response["requests"])
    except URLError as exc:
        if getattr(exc, "code", None) == 409:
            raise HTTPException(409, f"Child on port {port} is not ready") from exc
        raise HTTPException(502, f"Could not contact child on port {port}") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, f"Invalid response from child on port {port}") from exc
    if len(items) != expected_count:
        raise HTTPException(502, f"Unexpected request count from child on port {port}")
    return items


def create_parent_app(child_ports: list[int]) -> FastAPI:
    ports = tuple(child_ports)
    if not ports or len(set(ports)) != len(ports):
        raise ValueError("Configure one or more distinct child ports")
    app = FastAPI(title="Beyond Lamport Tree parent")
    add_common_routes(app)

    @app.post("/api/request-messages/topological-order")
    def finalize(request: TreeOrderRequest):
        if len(request.expected_counts) != len(ports):
            raise HTTPException(422, "Supply one expected count per child, in configured port order")
        with ThreadPoolExecutor(max_workers=len(ports)) as executor:
            sequences = list(executor.map(fetch_child_order, ports, request.expected_counts))
        ordered = merge_child_sequences(sequences)
        ids = [item.message_id for item in ordered]
        if len(set(ids)) != len(ids):
            raise HTTPException(502, "Duplicate request IDs across child responses")
        return {"ordered_message_ids": ids, "ordered_requests": [asdict(item) for item in ordered]}

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    parent = roles.add_parser("parent")
    parent.add_argument("--child-ports", type=int, nargs="+", required=True)
    child = roles.add_parser("child")
    child.add_argument("--child-id", required=True)
    child.add_argument("--parent-port", type=int, required=True)
    single = roles.add_parser("single")
    for role in (parent, child, single):
        role.add_argument("--host", default="127.0.0.1")
        role.add_argument("--port", type=int, required=True)
        role.add_argument("--no-access-log", action="store_true")
    args = parser.parse_args()
    linked_ports = args.child_ports if args.role == "parent" else []
    if args.role == "child":
        linked_ports = [args.parent_port]
    if any(not 1 <= port <= 65535 for port in [args.port, *linked_ports]):
        parser.error("Ports must be between 1 and 65535")
    if args.port in linked_ports or len(set(linked_ports)) != len(linked_ports):
        parser.error("Use different ports for the parent and each child")
    if args.role == "parent":
        app = create_parent_app(args.child_ports)
    elif args.role == "child":
        app = create_child_app(args.child_id, args.parent_port)
    else:
        app = create_child_app("single", None)
    uvicorn.run(app, host=args.host, port=args.port, workers=1, access_log=not args.no_access_log)


if __name__ == "__main__":
    main()
