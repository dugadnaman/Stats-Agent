"""Offline consumer-contract regressions for the official CleverTap APIs."""
import contextlib
import io
import math
import threading
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

import clevertap_api as api


EVENTS = {
    "Notification Sent": "sent",
    "Notification Viewed": "viewed",
    "Notification Clicked": "clicked",
    "Notification Delivered": "delivered",
}
DATES = ("20261209", "20261210")
ACCOUNT = "offline-account-secret"
PASSCODE = "offline-passcode-secret"
BASE = "https://in1.api.clevertap.com"


def day(value):
    return datetime.strptime(str(value), "%Y%m%d").date()


class Clock:
    def __init__(self):
        self.now = 0.0
        self.lock = threading.Lock()

    def monotonic(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        if not math.isfinite(seconds) or seconds < 0:
            raise AssertionError("Invalid polling delay")
        with self.lock:
            self.now += seconds


class Response:
    def __init__(self, payload=None, status=200, invalid_json=False):
        self.payload = payload
        self.status_code = status
        self.invalid_json = invalid_json
        self.headers = {}
        self.text = "invalid JSON" if invalid_json else repr(payload)
        self.content = self.text.encode()
        self.ok = status < 400

    def json(self):
        if self.invalid_json:
            raise ValueError("Invalid JSON")
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError("HTTP {}".format(self.status_code), response=self)

    def close(self):
        pass


@dataclass
class Call:
    method: str
    path: str
    payload: object
    params: dict
    at: float


class Session:
    def __init__(self, transport):
        self.transport = transport
        self.headers = {}
        self.closed = False

    def request(self, method, url, **kwargs):
        if self.closed:
            raise AssertionError("A closed HTTP session was reused")
        return self.transport.request(self, method.upper(), url, kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Transport:
    """Reject live transport and validate the actual official API requests."""

    def __init__(self, case, clock, handler):
        self.case = case
        self.clock = clock
        self.handler = handler
        self.calls = []
        self.sessions = []
        self.lock = threading.Lock()

    def session(self):
        session = Session(self)
        with self.lock:
            self.sessions.append(session)
        return session

    def request(self, session, method, url, kwargs):
        case = self.case
        parsed = urlsplit(url)
        case.assertEqual(parsed.scheme + "://" + parsed.netloc, BASE)
        case.assertFalse(parsed.query)
        case.assertIn(parsed.path, ("/1/counts/trends.json", "/1/counts/top.json"))
        headers = dict(session.headers)
        headers.update(kwargs.get("headers") or {})
        headers = {key.lower(): value for key, value in headers.items()}
        case.assertEqual(headers.get("x-clevertap-account-id"), ACCOUNT)
        case.assertEqual(headers.get("x-clevertap-passcode"), PASSCODE)
        timeout = kwargs.get("timeout")
        case.assertIsNotNone(timeout, "HTTP requests need finite timeouts")
        for component in timeout if isinstance(timeout, (tuple, list)) else (timeout,):
            case.assertIsInstance(component, (int, float))
            case.assertTrue(math.isfinite(component) and component > 0)
        payload = kwargs.get("json")
        params = kwargs.get("params") or {}
        for secret in (ACCOUNT, PASSCODE):
            case.assertNotIn(secret, url)
            case.assertNotIn(secret, repr(payload))
            case.assertNotIn(secret, repr(params))
        if method == "POST":
            case.assertIsInstance(payload, dict)
            event = payload.get("event_name")
            case.assertIn(event, EVENTS)
            start, end = day(payload["from"]), day(payload["to"])
            case.assertLessEqual(start, end)
            case.assertLessEqual((end - start).days + 1, 365)
            properties = payload.get("event_properties")
            case.assertIsInstance(properties, list)
            case.assertEqual(len(properties), 1)
            prop = properties[0]
            if event == "Notification Delivered":
                case.assertEqual(parsed.path, "/1/counts/top.json")
                case.assertEqual(start, end)
                case.assertEqual(prop["name"], "wzrk_id")
                case.assertEqual(prop["operator"], "contains")
                case.assertTrue(prop["value"].endswith("_"))
                int(prop["value"][:-1])
                case.assertEqual(payload["groups"], {
                    "routing": {"property_type": "event_properties", "name": "wzrk_id", "top_n": 100}
                })
            else:
                case.assertEqual(parsed.path, "/1/counts/trends.json")
                case.assertEqual(prop["name"], "Campaign id")
                case.assertEqual(prop["operator"], "equals")
                case.assertIsInstance(prop["value"], str)
                int(prop["value"])
                case.assertIs(payload["unique"], False)
                case.assertEqual(payload["groups"], {"daily": {"trend_type": "daily"}})
        else:
            case.assertEqual(method, "GET")
            case.assertIn("req_id", params)
        call = Call(method, parsed.path, payload, params, self.clock.monotonic())
        with self.lock:
            self.calls.append(call)
        response = self.handler(call)
        return response if isinstance(response, Response) else Response(response)


class CleverTapAPITests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.transport = Transport(self, self.clock, self.success)
        self.output = io.StringIO()
        patches = (
            patch.object(api.requests, "Session", self.transport.session),
            patch.object(api.time, "sleep", self.clock.sleep),
            patch.object(api.time, "monotonic", self.clock.monotonic),
            contextlib.redirect_stdout(self.output),
            contextlib.redirect_stderr(self.output),
        )
        for item in patches:
            item.__enter__()
            self.addCleanup(item.__exit__, None, None, None)
        self.client = api.CleverTapAPI(ACCOUNT, PASSCODE, BASE)

    def tearDown(self):
        for secret in (ACCOUNT, PASSCODE):
            self.assertNotIn(secret, self.output.getvalue())

    @staticmethod
    def campaign(call):
        value = call.payload["event_properties"][0]["value"]
        return value[:-1] if call.path.endswith("top.json") else value

    @staticmethod
    def success(call):
        if call.path.endswith("top.json"):
            return {"status": "success", "routing": {"STR": {}}}
        return {"status": "success", "daily": {}}

    def assert_api_error(self, client=None, dates=DATES):
        with self.assertRaises(api.CleverTapAPIError) as caught:
            (client or self.client).get_daily_stats(5243, list(dates))
        for secret in (ACCOUNT, PASSCODE):
            self.assertNotIn(secret, str(caught.exception))

    def test_four_metrics_use_event_date_and_exact_campaign_id(self):
        expected = {
            DATES[0]: {"sent": 37, "delivered": 20, "viewed": 9, "clicked": 2},
            DATES[1]: {"sent": 11, "delivered": 5, "viewed": 4, "clicked": 1},
        }

        def respond(call):
            if call.path.endswith("top.json"):
                event_day = str(call.payload["from"])
                groups = ({"5243_20261201": 17, "5243_20261209_extra": 3,
                           "15243_20261209": 800, "52430_20261209": 500}
                          if event_day == DATES[0] else {"5243_20261209": 5})
                return {"status": "success", "routing": {"STR": groups}}
            metric = EVENTS[call.payload["event_name"]]
            return {"status": "success", "daily": {
                value: counts[metric] for value, counts in expected.items()
                if call.payload["from"] <= int(value) <= call.payload["to"]
            }}

        self.transport.handler = respond
        self.assertEqual(self.client.get_daily_stats(5243, list(DATES)), expected)

    def test_successful_missing_days_and_empty_groups_are_zero(self):
        for routing in ({}, {"STR": {}}):
            with self.subTest(routing=routing):
                self.transport.handler = lambda call: (
                    {"status": "success", "routing": routing}
                    if call.path.endswith("top.json") else self.success(call)
                )
                client = api.CleverTapAPI(ACCOUNT, PASSCODE, BASE)
                self.assertEqual(client.get_daily_stats(5243, list(DATES)), {
                    value: {"sent": 0, "delivered": 0, "viewed": 0, "clicked": 0}
                    for value in DATES
                })

    def test_sparse_multiyear_dates_obey_limit_without_extra_output_days(self):
        dates = ["20240101", "20250102", "20261209"]

        def respond(call):
            start, end = day(call.payload["from"]), day(call.payload["to"])
            if call.path.endswith("top.json"):
                self.assertIn(start.strftime("%Y%m%d"), dates)
                return {"status": "success", "routing": {"STR": {"5243_20231201": 7}}}
            # Include every day in the queried window, not merely the requested dates.
            daily = {}
            while start <= end:
                daily[start.strftime("%Y%m%d")] = 3
                start += timedelta(days=1)
            return {"status": "success", "daily": daily}

        self.transport.handler = respond
        self.assertEqual(self.client.get_daily_stats(5243, dates), {
            value: {"sent": 3, "delivered": 7, "viewed": 3, "clicked": 3}
            for value in dates
        })

    def test_prefetch_cache_serves_multiple_campaigns_without_http(self):
        def respond(call):
            campaign = self.campaign(call)
            if call.path.endswith("top.json"):
                return {"status": "success", "routing": {"STR": {campaign + "_20261201": int(campaign)}}}
            return {"status": "success", "daily": {value: int(campaign) for value in DATES}}

        self.transport.handler = respond
        self.assertIsNone(self.client.prefetch([5243, 88], list(DATES)))

        def reject(call):
            self.fail("Cached reads must not contact the provider")

        self.transport.handler = reject
        for campaign in (88, 5243):
            for dates in ([DATES[1]], list(reversed(DATES)), [DATES[0]]):
                self.assertEqual(self.client.get_daily_stats(campaign, dates), {
                    value: {metric: campaign for metric in EVENTS.values()} for value in dates
                })
        self.assertIsNone(self.client.prefetch([88, 5243], list(DATES)))

    def test_failed_prefetch_does_not_publish_partial_metric_cache(self):
        def respond(call):
            if call.payload["event_name"] == "Notification Clicked":
                return {"status": "fail", "error": "count unavailable"}
            if call.path.endswith("top.json"):
                return {"status": "success", "routing": {"STR": {"5243_20261201": 91}}}
            return {"status": "success", "daily": {value: 91 for value in DATES}}

        self.transport.handler = respond
        with self.assertRaises(api.CleverTapAPIError):
            self.client.prefetch([5243], list(DATES))
        self.transport.handler = self.success
        self.assertEqual(self.client.get_daily_stats(5243, list(DATES)), {
            value: {metric: 0 for metric in EVENTS.values()} for value in DATES
        })

    def async_handler(self, terminal):
        jobs = {}
        lock = threading.Lock()

        def respond(call):
            with lock:
                if call.method == "POST":
                    # Numeric IDs exceed float precision; string IDs retain leading zeroes.
                    number = len(jobs)
                    req_id = 9007199254740993123 + number if number % 2 else "000667819771342548" + str(number)
                    jobs[str(req_id)] = [call, call.at, 0]
                    return {"status": "partial", "req_id": req_id}
                req_id = call.params["req_id"]
                self.assertIsInstance(req_id, (str, int))
                self.assertNotIsInstance(req_id, bool)
                submitted, previous, polls = jobs[str(req_id)]
                self.assertEqual(call.path, submitted.path)
                self.assertGreaterEqual(call.at - previous, 30)
                jobs[str(req_id)] = [submitted, call.at, polls + 1]
                self.assertLessEqual(polls + 1, 50, "Polling must have a finite bound")
                if polls == 0:
                    return {"status": "partial", "req_id": req_id}
                return terminal(submitted, req_id)

        return respond

    def test_partial_jobs_poll_same_endpoint_with_safe_delays_and_exact_ids(self):
        def complete(submitted, req_id):
            if submitted.path.endswith("top.json"):
                return {"status": "success", "routing": {"STR": {"5243_20261201": 6}}}
            return {"status": "success", "daily": {DATES[0]: 8}}

        self.transport.handler = self.async_handler(complete)
        self.assertEqual(self.client.get_daily_stats(5243, [DATES[0]]), {
            DATES[0]: {"sent": 8, "delivered": 6, "viewed": 8, "clicked": 8}
        })

    def test_partial_job_failure_is_not_zero(self):
        self.transport.handler = self.async_handler(
            lambda submitted, req_id: {"status": "fail", "error": "count job failed"}
        )
        self.assert_api_error(dates=[DATES[0]])

    def test_never_finishing_partial_job_is_bounded(self):
        self.transport.handler = self.async_handler(
            lambda submitted, req_id: {"status": "partial", "req_id": req_id}
        )
        self.assert_api_error(dates=[DATES[0]])

    def test_http_auth_failures_are_errors_without_secret_disclosure(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.transport.handler = lambda call: Response({"status": "fail"}, status=status)
                self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_malformed_and_failed_responses_are_not_zero(self):
        responses = [
            Response(invalid_json=True), Response(None), Response([]), Response({}),
            Response({"status": "fail", "error": "bad request"}),
            Response({"status": "success", "error": "incomplete result", "daily": {}, "routing": {}}),
            Response({"status": "partial"}),
            Response({"status": "partial", "req_id": None}),
            Response({"status": "unknown"}),
        ]
        for response in responses:
            with self.subTest(response=response.text):
                self.transport.handler = lambda call: response
                self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_missing_or_malformed_daily_group_is_not_zero(self):
        for grouping in ({}, {"daily": None}, {"daily": []}, {"daily": ""}):
            with self.subTest(grouping=grouping):
                self.transport.handler = lambda call: (
                    dict(status="success", **grouping)
                    if call.path.endswith("trends.json") else self.success(call)
                )
                self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_missing_or_malformed_delivery_group_is_not_zero(self):
        groupings = [
            {}, {"routing": None}, {"routing": []}, {"routing": ""},
            {"routing": {"STR": None}}, {"routing": {"STR": []}},
            {"routing": {"STR": ""}}, {"routing": {"NUM": {"5243_20261209": 2}}},
            {"routing": {"STR": {}, "NUM": {"5243_20261209": 2}}},
        ]
        for grouping in groupings:
            with self.subTest(grouping=grouping):
                self.transport.handler = lambda call: (
                    dict(status="success", **grouping)
                    if call.path.endswith("top.json") else self.success(call)
                )
                self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_negative_or_invalid_counts_are_rejected_for_every_metric(self):
        invalid = (-1, "12", 1.5, True, None, {}, [], float("inf"), float("nan"))
        for event in EVENTS:
            for value in invalid:
                with self.subTest(event=event, count=value):
                    def respond(call):
                        if call.payload["event_name"] != event:
                            return self.success(call)
                        if call.path.endswith("top.json"):
                            return {"status": "success", "routing": {"STR": {"5243_20261201": value}}}
                        return {"status": "success", "daily": {DATES[0]: value}}

                    self.transport.handler = respond
                    self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_top_limit_fails_closed_even_when_other_campaigns_fill_limit(self):
        for size in (100, 101):
            with self.subTest(size=size):
                groups = {"15243_{}".format(index): 1 for index in range(size - 1)}
                groups["5243_20261201"] = 17
                self.transport.handler = lambda call: (
                    {"status": "success", "routing": {"STR": groups}}
                    if call.path.endswith("top.json") else self.success(call)
                )
                self.assert_api_error(api.CleverTapAPI(ACCOUNT, PASSCODE, BASE))

    def test_credentials_cannot_be_sent_to_untrusted_or_unencrypted_hosts(self):
        for base in (
            "http://in1.api.clevertap.com",
            "https://example.test",
            "https://api.clevertap.com.attacker.test",
            "https://user@in1.api.clevertap.com",
            "https://in1.api.clevertap.com:444",
        ):
            with self.subTest(base=base):
                with self.assertRaises(api.CleverTapAPIError) as caught:
                    client = api.CleverTapAPI(ACCOUNT, PASSCODE, base)
                    client.get_daily_stats(5243, [DATES[0]])
                self.assertNotIn(PASSCODE, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
