import json
import unittest
from random import Random
from unittest.mock import patch

from fastapi import HTTPException

from app.main import ClockProbeSampleRequest, RequestMessageRequest
from app.parallel_sequencer import http_api
from app.parallel_sequencer.experiment_runner import estimate_simulated_offset


def endpoint(app, path):
    return next(route.endpoint for route in app.routes if route.path == path)


class TreeHTTPTests(unittest.TestCase):
    def test_parent_collects_child_sequences_and_finalizes(self):
        ports = (8001, 8002)
        children = {port: http_api.create_child_app(f"child-{port}", 8000) for port in ports}
        parent = http_api.create_parent_app(list(ports))
        ready_order = endpoint(parent, "/api/request-messages/topological-order")
        timestamps = {8001: (300, 100), 8002: (200,)}
        message_ids = {}

        for port, child in children.items():
            user = f"user-{port}"
            parent_offset = estimate_simulated_offset(f"child-{port}", 0, 0, 2, Random(42))
            with patch.object(http_api, "measure_parent_clock_offset", return_value=parent_offset) as calibrate:
                endpoint(child, "/api/parent-clock/calibrate")(http_api.CalibrationRequest())
                self.assertEqual(calibrate.call_args.args[0], "http://127.0.0.1:8000")
            endpoint(child, "/api/clock-offset-samples")(ClockProbeSampleRequest(
                client_id=user, client_send_time_ns=0, sequencer_receive_time_ns=10,
                sequencer_send_time_ns=10, client_receive_time_ns=20,
            ))
            add_message = endpoint(child, "/api/request-messages")
            for timestamp in timestamps[port]:
                result = add_message(RequestMessageRequest(client_id=user, client_timestamp_ns=timestamp))
                message_ids[timestamp] = result["request_message"]["message_id"]

        def post(url, payload, *, timeout):
            self.assertEqual(timeout, 60)
            for port, child in children.items():
                if url == f"http://127.0.0.1:{port}/api/internal/ordered-requests":
                    response = endpoint(child, "/api/internal/ordered-requests")(
                        http_api.ChildOrderRequest.model_validate(payload)
                    )
                    return json.loads(json.dumps(response))
            self.fail(f"Unexpected child URL {url}")

        with patch.object(http_api, "post_json", side_effect=post):
            request = http_api.TreeOrderRequest(expected_counts=[2, 1])
            result = ready_order(request)
            self.assertEqual(result["ordered_message_ids"], [message_ids[t] for t in (100, 200, 300)])
            self.assertEqual(ready_order(request), result)

        with self.assertRaises(HTTPException) as error:
            endpoint(children[8001], "/api/request-messages")(
                RequestMessageRequest(client_id="late", client_timestamp_ns=400)
            )
        self.assertEqual(error.exception.status_code, 409)

    def test_child_rejects_finalize_until_expected_count_and_calibration(self):
        child = http_api.create_child_app("child-1", 8000)
        order = endpoint(child, "/api/internal/ordered-requests")
        request = http_api.ChildOrderRequest(expected_count=1)
        with self.assertRaises(HTTPException) as error:
            order(request)
        self.assertEqual(error.exception.status_code, 409)
        endpoint(child, "/api/request-messages")(
            RequestMessageRequest(client_id="user", client_timestamp_ns=100)
        )
        with self.assertRaises(HTTPException) as error:
            order(request)
        self.assertIn("calibration", error.exception.detail)
