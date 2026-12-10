"""Official CleverTap counts APIs, with bounded asynchronous report polling."""

from __future__ import annotations

import heapq
import itertools
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import date
from urllib.parse import urlsplit

import requests


_MAX_WORKERS = 3
_HTTP_SLOTS = threading.BoundedSemaphore(_MAX_WORKERS)
_REQUEST_TIMEOUT = (10, 60)
_POLL_INTERVAL = 30
_MAX_POLLS = 10
_TOP_LIMIT = 100
_TREND_EVENTS = {
    "sent": "Notification Sent",
    "viewed": "Notification Viewed",
    "clicked": "Notification Clicked",
}
_TRENDS_PATH = "/1/counts/trends.json"
_TOP_PATH = "/1/counts/top.json"


class CleverTapAPIError(RuntimeError):
    """A requested report could not be obtained completely and safely."""


def _campaign_id(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise CleverTapAPIError("Campaign IDs must be positive integers.")
    return value


def _parse_date(value: str) -> date:
    if (
        not isinstance(value, str)
        or len(value) != 8
        or not value.isascii()
        or not value.isdigit()
    ):
        raise CleverTapAPIError("Dates must use YYYYMMDD format.")
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        raise CleverTapAPIError("A report date is not a valid calendar date.") from None


def _count(value: int) -> int:
    if type(value) is not int or value < 0:
        raise CleverTapAPIError("CleverTap returned an invalid or negative count.")
    return value


@dataclass(frozen=True)
class _Report:
    campaign_id: int
    metric: str
    dates: tuple[str, ...]
    req_id: str | int | None = None
    polls: int = 0

    @property
    def path(self) -> str:
        return _TOP_PATH if self.metric == "delivered" else _TRENDS_PATH

    def payload(self) -> dict:
        common = {"from": int(self.dates[0]), "to": int(self.dates[-1])}
        if self.metric == "delivered":
            return {
                **common,
                "event_name": "Notification Delivered",
                "event_properties": [
                    {
                        "name": "wzrk_id",
                        "operator": "contains",
                        "value": f"{self.campaign_id}_",
                    }
                ],
                "groups": {
                    "routing": {
                        "property_type": "event_properties",
                        "name": "wzrk_id",
                        "top_n": _TOP_LIMIT,
                    }
                },
            }
        return {
            **common,
            "event_name": _TREND_EVENTS[self.metric],
            "unique": False,
            "event_properties": [
                {
                    "name": "Campaign id",
                    "operator": "equals",
                    "value": str(self.campaign_id),
                }
            ],
            "groups": {"daily": {"trend_type": "daily"}},
        }


@dataclass(frozen=True)
class _PendingReport:
    report: _Report
    ready_at: float


class CleverTapAPI:
    """Fetch four daily campaign metrics without browser authentication.

    Cache loads are serialized and transactional: a failed batch leaves all
    previously cached cells intact and publishes none of the new cells.
    """

    def __init__(self, account_id: str, passcode: str, api_base_url: str):
        if not isinstance(account_id, str) or not account_id.strip():
            raise CleverTapAPIError("A CleverTap account ID is required.")
        if not isinstance(passcode, str) or not passcode.strip():
            raise CleverTapAPIError("A CleverTap passcode is required.")
        try:
            parsed = urlsplit(api_base_url)
            valid_url = (
                parsed.scheme == "https"
                and parsed.hostname
                and (
                    parsed.hostname == "api.clevertap.com"
                    or parsed.hostname.endswith(".api.clevertap.com")
                )
                and parsed.port in (None, 443)
                and parsed.path in ("", "/")
                and parsed.username is None
                and parsed.password is None
                and not parsed.query
                and not parsed.fragment
            )
        except (TypeError, ValueError):
            valid_url = False
        if not valid_url:
            raise CleverTapAPIError("A valid CleverTap API base URL is required.")
        self._base_url = api_base_url.rstrip("/")
        self._headers = {
            "X-CleverTap-Account-Id": account_id,
            "X-CleverTap-Passcode": passcode,
        }
        self._cache: dict[int, dict[str, dict[str, int]]] = {}
        self._cache_lock = threading.RLock()

    def prefetch(self, campaign_ids, dates) -> None:
        """Load uncached campaign/date cells, committing only a complete batch."""
        campaigns = tuple(dict.fromkeys(_campaign_id(value) for value in campaign_ids))
        ordinals = {value: _parse_date(value).toordinal() for value in dates}
        requested_dates = tuple(sorted(ordinals))
        if not campaigns or not requested_dates:
            return

        with self._cache_lock:
            missing = {}
            for campaign in campaigns:
                cached = self._cache.get(campaign, {})
                missing_dates = tuple(day for day in requested_dates if day not in cached)
                if missing_dates:
                    missing[campaign] = missing_dates
            if not missing:
                return
            staged = self._fetch(missing, ordinals)
            for campaign, values in staged.items():
                self._cache.setdefault(campaign, {}).update(values)

    def get_daily_stats(self, campaign_id, dates) -> dict[str, dict[str, int]]:
        """Return requested daily metrics, fetching only missing cached cells."""
        campaign = _campaign_id(campaign_id)
        requested_dates = tuple(sorted(set(dates)))
        with self._cache_lock:
            self.prefetch((campaign,), requested_dates)
            cached = self._cache.get(campaign, {})
            return {day: cached[day] for day in requested_dates}

    @staticmethod
    def _reports(missing, ordinals):
        for campaign, dates in missing.items():
            start = 0
            for end in range(1, len(dates) + 1):
                if end < len(dates) and ordinals[dates[end]] - ordinals[dates[start]] < 365:
                    continue
                chunk = dates[start:end]
                for metric in _TREND_EVENTS:
                    yield _Report(campaign, metric, chunk)
                start = end
            for day in dates:
                yield _Report(campaign, "delivered", (day,))

    def _fetch(self, missing, ordinals):
        staged = {campaign: {day: {} for day in dates} for campaign, dates in missing.items()}
        worker_state = threading.local()
        sessions = []
        stopped = threading.Event()

        def send(report):
            with _HTTP_SLOTS:
                if stopped.is_set():
                    raise CleverTapAPIError("CleverTap report loading was cancelled.")
                session = getattr(worker_state, "session", None)
                if session is None:
                    session = requests.Session()
                    worker_state.session = session
                    sessions.append(session)
                return self._request(session, report)

        reports = iter(self._reports(missing, ordinals))
        pending = []
        sequence = itertools.count()
        futures = {}
        exhausted = False
        executor = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
        try:
            while True:
                while len(futures) < _MAX_WORKERS:
                    if pending and pending[0][0] <= time.monotonic():
                        _, _, report = heapq.heappop(pending)
                    elif not exhausted:
                        try:
                            report = next(reports)
                        except StopIteration:
                            exhausted = True
                            continue
                    else:
                        break
                    futures[executor.submit(send, report)] = report

                if not futures:
                    if not pending:
                        break
                    time.sleep(max(0, pending[0][0] - time.monotonic()))
                    continue

                timeout = None
                if pending and len(futures) < _MAX_WORKERS:
                    timeout = max(0, pending[0][0] - time.monotonic())
                done, _ = wait(futures, timeout=timeout, return_when=FIRST_COMPLETED)
                # Surface every failure in this completed group before scheduling
                # more work. At most three requests are ever outstanding.
                for future in done:
                    if future.exception() is not None:
                        future.result()
                for future in done:
                    report = futures.pop(future)
                    result = future.result()
                    if isinstance(result, _PendingReport):
                        heapq.heappush(
                            pending, (result.ready_at, next(sequence), result.report)
                        )
                    else:
                        values = staged[report.campaign_id]
                        for day, count in result.items():
                            values[day][report.metric] = count
        finally:
            stopped.set()
            for future in futures:
                future.cancel()
            executor.shutdown(wait=True)
            for session in sessions:
                session.close()
        return staged

    def _request(self, session, report):
        method = "POST" if report.req_id is None else "GET"
        arguments = (
            {"json": report.payload()}
            if method == "POST"
            else {"params": {"req_id": report.req_id}}
        )
        try:
            response = session.request(
                method,
                self._base_url + report.path,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
                allow_redirects=False,
                **arguments,
            )
        except requests.RequestException:
            # Transport exceptions and API error bodies may contain credentials;
            # never include their text or exception chain in public errors.
            raise CleverTapAPIError("The CleverTap API request failed.") from None
        if response.status_code in (401, 403):
            raise CleverTapAPIError("CleverTap API authentication was rejected.")
        if not 200 <= response.status_code < 300:
            raise CleverTapAPIError(f"CleverTap API returned HTTP {response.status_code}.")
        try:
            payload = response.json()
        except ValueError:
            raise CleverTapAPIError("CleverTap API returned invalid JSON.") from None
        if not isinstance(payload, dict) or "error" in payload:
            raise CleverTapAPIError("CleverTap API returned a malformed or failed report.")
        status = payload.get("status")
        if status == "partial":
            req_id = payload.get("req_id")
            if type(req_id) not in (str, int) or (
                isinstance(req_id, str) and not req_id.strip()
            ):
                raise CleverTapAPIError("CleverTap returned a partial report without a request ID.")
            if report.polls >= _MAX_POLLS:
                raise CleverTapAPIError("CleverTap report did not complete within the polling limit.")
            return _PendingReport(
                replace(report, req_id=req_id, polls=report.polls + 1),
                time.monotonic() + _POLL_INTERVAL,
            )
        if status != "success":
            raise CleverTapAPIError("CleverTap API did not return a successful report.")
        if report.metric == "delivered":
            return self._delivery_counts(report, payload)
        return self._trend_counts(report, payload)

    @staticmethod
    def _trend_counts(report, payload):
        daily = payload.get("daily")
        if not isinstance(daily, dict):
            raise CleverTapAPIError("CleverTap trend report is missing daily counts.")
        for day, value in daily.items():
            _parse_date(day)
            _count(value)
        return {day: daily.get(day, 0) for day in report.dates}

    @staticmethod
    def _delivery_counts(report, payload):
        routing = payload.get("routing")
        if not isinstance(routing, dict):
            raise CleverTapAPIError("CleverTap delivery report is missing routing counts.")
        if not routing:
            return {report.dates[0]: 0}
        for datatype, values in routing.items():
            if datatype != "STR" and (not isinstance(values, dict) or values):
                raise CleverTapAPIError("CleverTap returned an unexpected delivery grouping type.")
        strings = routing.get("STR")
        if not isinstance(strings, dict):
            raise CleverTapAPIError("CleverTap delivery report is missing its string grouping.")
        if len(strings) >= _TOP_LIMIT:
            raise CleverTapAPIError("CleverTap delivery report may be truncated at the top-count limit.")
        campaign = str(report.campaign_id)
        total = 0
        for key, value in strings.items():
            if not isinstance(key, str):
                raise CleverTapAPIError("CleverTap returned an invalid delivery grouping key.")
            count = _count(value)
            if key.split("_", 1)[0] == campaign:
                total += count
        # The query date is the event day; grouping suffixes are send dates.
        return {report.dates[0]: total}
