"""Read-only adapters for public ATS job boards."""
from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from importlib.resources import files
import hashlib
import json
import logging
import math
from pathlib import Path
from queue import Empty, Queue
from random import uniform
import re
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic, sleep
from urllib.parse import quote, unquote, urlsplit

import httpx
import yaml

from jobhunt.untrusted import clean_text

from .urls import canonical_url, verify_destination

_LOG = logging.getLogger(__name__)
_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
_SLUG = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_. -]*")
_WORKDAY_SLUG = re.compile(r"[A-Za-z0-9-]+/wd\d+/[A-Za-z0-9_-]+", re.I)
_PAGE_SIZE = 20
_CATALOG_PAGE_CAP = 2
_FAVORITE_PAGE_CAP = 5
MAX_WORKERS = DEFAULT_WORKERS = 8
DEFAULT_TIME_BUDGET = 300.0
WORKDAY_TIME_BUDGET = 180.0
DEFAULT_WORKDAY_REQUESTS_PER_SECOND = 2
BACKGROUND_WORKDAY_INTERVAL = 2.5
_WORKDAY_BURST = 4
_WORKDAY_CONCURRENCY = 3
_WORKDAY_REQUEST_TIMEOUT = 3.0
_WORKDAY_BACKOFF_SECONDS = 10
_WORKDAY_MAX_BACKOFF_SECONDS = 20
_WORKDAY_MAX_BACKOFF_CYCLES = 3
RUN_BUDGET_REACHED = "Discovery time budget reached"
WORKDAY_BUDGET_REACHED = "Workday time budget reached"
WORKDAY_RATE_LIMITED = "Workday is rate-limiting this connection; will continue next run"
UNKNOWN_TITLE = "Untitled posting"
_RATE_STATUSES = {429, 503}


@dataclass(frozen=True)
class Job:
    id: str
    source: str
    company: str
    title: str
    location: str
    url: str
    description: str
    posted_at: str | None = None
    first_seen: str | None = None


@dataclass(frozen=True)
class BoardRefresh:
    ats: str
    slug: str
    status: str
    jobs: list[Job]
    reason: str | None
    started_at: str
    newest_posted_at: str | None = None
    deferred_reason: str | None = None


@dataclass
class _BoardListing:
    jobs: list[Job]
    issues: list[str]
    newest_posted_at: str | None = None
    filtered: bool = False
    deferred_reason: str | None = None


@dataclass
class DiscoveryBudget:
    seconds: float
    started_at: float = field(default_factory=lambda: monotonic())
    background: bool = False
    deferred: dict[tuple[str, str], str] = field(default_factory=dict, init=False)
    workday_rate_limited: bool = field(default=False, init=False)
    _attempts: dict[tuple[str, str], str] = field(default_factory=dict, init=False)
    _attempt_lock: Lock = field(default_factory=Lock, init=False)

    def __post_init__(self):
        if (isinstance(self.seconds, bool) or not isinstance(self.seconds, (int, float))
                or not math.isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("Time budget must be a positive number of seconds")
        # Leave time for saving completed results and assembling the response.
        self.deadline = self.started_at + self.seconds - min(2.0, self.seconds / 10)
        self.workday_deadline = self.deadline if self.background else min(
            self.deadline, self.started_at + WORKDAY_TIME_BUDGET,
        )

    def deadline_for(self, provider):
        return self.workday_deadline if provider == "workday" else self.deadline

    def reason_for(self, provider):
        if provider == "workday" and self.workday_deadline < self.deadline:
            return WORKDAY_BUDGET_REACHED
        return RUN_BUDGET_REACHED

    def elapsed(self):
        return monotonic() - self.started_at

    def time_left(self):
        return max(0.0, self.seconds - self.elapsed())

    def check_total(self):
        if not self.time_left():
            raise TimeoutError(RUN_BUDGET_REACHED)

    def record_attempt(self, board, started_at):
        with self._attempt_lock:
            self._attempts[board] = started_at

    def deferred_attempts(self):
        with self._attempt_lock:
            return {board: self._attempts[board] for board in self.deferred if board in self._attempts}


class BoardFetchError(ValueError):
    """A failed public board read or an unexpected API response."""


class BoardTimeout(BoardFetchError):
    """The time budget for a board refresh expired."""


class _DiscoveryStopped(BoardFetchError):
    """A run deadline or the Workday circuit prevented a request."""


class _BoardGone(BoardFetchError):
    """The board's initial listing endpoint returned 404."""


class _RateLimited(BoardFetchError):
    def __init__(self, status, *, retryable=True):
        self.status = status
        self.retryable = retryable
        super().__init__(f"HTTP {status}")


class _RequestPolicy:
    """Share host limits, Retry-After cooldowns and Workday pacing across workers."""

    def __init__(self, workday_requests_per_second, *, defer_workday_retries=False, budget=None):
        self.workday_rate = workday_requests_per_second
        self.workday_tokens = _WORKDAY_BURST
        self.workday_refill = monotonic()
        self.workday_slots = BoundedSemaphore(_WORKDAY_CONCURRENCY)
        self.workday_429s = 0
        self.workday_paused_until = 0.0
        self.workday_backoff_cycles = 0
        self.workday_stopped_at = None
        self.workday_slowed = False
        self.budget = budget
        self.trickle = budget is not None and budget.background
        self.workday_next_request = 0.0
        self.defer_workday_retries = defer_workday_retries
        self.host_slots = {}
        self.cooldowns = {}
        self.lock = Lock()
        self.recovery = False

    def observe_response(self, host, provider, status, delay):
        with self.lock:
            now = monotonic()
            until = now + delay
            if self.trickle and provider == "workday":
                if status in _RATE_STATUSES:
                    self.workday_slowed = True
                    self.workday_backoff_cycles = min(self.workday_backoff_cycles + 1, 2)
                    pause = _WORKDAY_BACKOFF_SECONDS * 2 ** (self.workday_backoff_cycles - 1)
                    self.workday_paused_until = now + max(pause, min(delay, _WORKDAY_MAX_BACKOFF_SECONDS))
                else:
                    self.workday_backoff_cycles = 0
                return
            if delay and until > self.cooldowns.get(host, (0.0, None))[0]:
                self.cooldowns[host] = until, status
            if (provider == "workday" and self.workday_stopped_at is None
                    and now >= self.workday_paused_until):
                self.workday_429s = self.workday_429s + 1 if status == 429 else 0
                if self.workday_429s == 2:
                    self.workday_429s = 0
                    self.workday_backoff_cycles += 1
                    if self.workday_backoff_cycles == _WORKDAY_MAX_BACKOFF_CYCLES:
                        self.workday_stopped_at = now
                    else:
                        backoff = _WORKDAY_BACKOFF_SECONDS * 2 ** (self.workday_backoff_cycles - 1)
                        self.workday_paused_until = now + min(backoff, _WORKDAY_MAX_BACKOFF_SECONDS)

    def check_running(self, provider):
        if provider == "workday" and self.workday_stopped_at is not None:
            raise _DiscoveryStopped(WORKDAY_RATE_LIMITED)
        if self.budget is not None and monotonic() >= self.budget.deadline_for(provider):
            raise _DiscoveryStopped(self.budget.reason_for(provider))

    def workday_ready_at(self, host=None):
        with self.lock:
            return max(self.workday_paused_until, self.workday_next_request,
                       self.cooldowns.get(host, (0.0, None))[0])

    def wait_for_workday(self, host=None):
        """Wait before starting the board's time budget."""
        while True:
            self.check_running("workday")
            remaining = self.workday_ready_at(host) - monotonic()
            if remaining <= 0:
                return
            if self.budget is not None and remaining >= self.budget.workday_deadline - monotonic():
                raise _DiscoveryStopped(self.budget.reason_for("workday"))
            sleep(remaining)

    @contextmanager
    def permit(self, host, provider, deadline):
        self.check_running(provider)
        workday = provider == "workday"
        if workday:
            slots = self.workday_slots
        else:
            with self.lock:
                slots = self.host_slots.get(host)
                if slots is None:
                    slots = self.host_slots[host] = BoundedSemaphore(2 if self.recovery else MAX_WORKERS)
        if not slots.acquire(timeout=_remaining(deadline)):
            raise BoardTimeout("board timeout")
        try:
            while True:
                with self.lock:
                    self.check_running(provider)
                    now = monotonic()
                    until, status = self.cooldowns.get(host, (0.0, None))
                    if until >= deadline:
                        raise _RateLimited(status, retryable=False)
                    ready = until
                    if workday and self.trickle:
                        ready = max(ready, self.workday_paused_until, self.workday_next_request)
                    elif workday:
                        if now < self.workday_paused_until:
                            ready = max(ready, self.workday_paused_until)
                        self.workday_tokens = min(
                            _WORKDAY_BURST,
                            self.workday_tokens + (now - self.workday_refill) * self.workday_rate,
                        )
                        self.workday_refill = now
                        if self.workday_tokens < 1:
                            ready = max(ready, now + (1 - self.workday_tokens) / self.workday_rate)
                    if now >= ready:
                        if workday and self.trickle:
                            self.workday_next_request = now + BACKGROUND_WORKDAY_INTERVAL * uniform(0.8, 1.2)
                        elif workday:
                            self.workday_tokens -= 1
                        break
                _sleep_until_retry(ready - now, deadline)
            yield
        finally:
            slots.release()


def board_key(board: Mapping[str, str | bool]) -> tuple[str, str]:
    """Validate a board and return its ATS and stable public identifier."""
    if not isinstance(board, Mapping):
        raise ValueError("each board needs a company, ATS and public identifier")
    fields = set(board) - {"validated", "favorite"}
    base = {"company", "ats"}
    workday_fields = base | {"tenant", "wd", "site"}
    provider = board.get("ats")
    if fields != base | {"slug"} and (provider != "workday" or fields != workday_fields):
        raise ValueError("each board needs a company, ATS and public identifier")
    if "favorite" in board and type(board["favorite"]) is not bool:
        raise ValueError("board favorite must be true or false")
    if any(not isinstance(value, str) or not value.strip() for key, value in board.items() if key != "favorite"):
        raise ValueError("board values must be non-empty text")
    slug = "/".join(board[field] for field in ("tenant", "wd", "site")) if fields == workday_fields else board["slug"]
    if provider == "workday":
        if not _WORKDAY_SLUG.fullmatch(slug):
            raise ValueError("Workday board slug must have the form tenant/wd1/site")
    elif provider not in _ENDPOINTS or not _SLUG.fullmatch(slug):
        raise ValueError("board needs a supported ATS and a valid public slug")
    return provider, slug


def load_boards(path: str | Path | None = None) -> list[dict[str, str | bool]]:
    """Load the packaged public directory or the same YAML format from a local file."""
    resource = Path(path) if path is not None else files("jobhunt").joinpath("data", "boards.yaml")
    try:
        data = yaml.safe_load(resource.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid boards YAML: {exc}") from exc
    boards = data.get("boards") if isinstance(data, dict) else None
    if not isinstance(boards, list):
        raise ValueError("boards YAML must contain a list named boards")
    for board in boards:
        board_key(board)
    return boards


class _PlainText(HTMLParser):
    _blocks = {"p", "br", "li", "ul", "ol", "div", "h1", "h2", "h3", "h4", "tr"}
    _void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
             "param", "source", "track", "wbr"}
    _hidden_style = re.compile(
        r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
        r"|opacity\s*:\s*0(?:\.0+)?%?)(?=\s*(?:!important|;|$))",
        re.I,
    )

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        hidden = (
            tag in {"script", "style", "template"}
            or "hidden" in attributes
            or (attributes.get("aria-hidden") or "").strip().lower() == "true"
            or self._hidden_style.search(attributes.get("style") or "")
        )
        if self.hidden or hidden:
            if tag not in self._void:
                self.hidden.append(tag)
        elif tag in self._blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                last = len(self.hidden) - 1 - self.hidden[::-1].index(tag)
                del self.hidden[last:]
        elif tag in self._blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain_text(value: str | None) -> str:
    decoded = value or ""
    # Greenhouse descriptions can contain double-encoded editor HTML.
    for _ in range(3):
        next_value = unescape(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    parser = _PlainText()
    parser.feed(decoded)
    parser.close()
    visible = clean_text("".join(parser.parts))
    return "\n".join(line for raw in visible.splitlines() if (line := " ".join(raw.split())))


def _date(value, *, milliseconds: bool = False) -> str | None:
    if value is None:
        return None
    try:
        if milliseconds:
            result = datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc)
        else:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if result.tzinfo is None:
                result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _workday_date(value: str, now: datetime) -> str | None:
    today = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    label = value.casefold()
    if "today" in label:
        return today.isoformat()
    if "yesterday" in label:
        return (today - timedelta(days=1)).isoformat()
    match = re.search(r"\b(\d{1,4})(\+)?\s+days?\s+ago\b", label)
    if match and int(match[1]) <= 3650:
        return (today - timedelta(days=int(match[1]) + bool(match[2]))).isoformat()
    return None


def _locations(values: Iterable[str | None], remote: bool = False) -> str:
    result = ", ".join(dict.fromkeys(value for value in values if value))
    if remote and not re.search(r"\bremote\b", result, re.I):
        result = f"{result}, Remote" if result else "Remote"
    return result


def _make_job(board, title, url, location, description, posted_at) -> Job:
    job_id = hashlib.sha256(url.encode()).hexdigest()[:24]
    return Job(
        id=job_id, source=board["ats"], company=board["company"], title=title or UNKNOWN_TITLE,
        location=location, url=url, description=description, posted_at=posted_at,
    )


def _posting_issue(issues, provider, slug, field, problem):
    message = f"{field}: {problem}"
    if message not in issues:
        issues.append(message)
        _LOG.warning("Public board %s:%s posting field %s", provider, slug, message)


def _object(value, field, issue, *, required=False):
    if isinstance(value, dict):
        return value
    if value is not None or required:
        issue(field, "missing object" if value is None else "expected an object")
    return {}


def _text(value, field, issue, *, required=False):
    if isinstance(value, str):
        if text := plain_text(value):
            return text
        if required:
            issue(field, "missing text")
    elif value is not None or required:
        issue(field, "missing text" if value is None else "expected text")
    return ""


def _location_values(value, field, issue):
    if value is None:
        return []
    if isinstance(value, str):
        label = _text(value, field, issue)
        return [label] if label else []
    if isinstance(value, list):
        return [
            label for index, item in enumerate(value)
            for label in _location_values(item, f"{field}[{index}]", issue)
        ]
    if isinstance(value, dict):
        label_keys = ("name", "descriptor", "displayName", "location", "address", "postalAddress")
        address_parts = (
            ("city", "addressLocality"), ("region", "addressRegion"), ("country", "addressCountry"),
        )
        for key in label_keys:
            if labels := _location_values(value.get(key), f"{field}.{key}", issue):
                return labels
        labels = []
        for aliases in address_parts:
            for key in aliases:
                if label := _text(value.get(key), f"{field}.{key}", issue):
                    labels.append(label)
                    break
        if (not value or any(key in value for key in label_keys)
                or any(key in value for aliases in address_parts for key in aliases)):
            return labels
    issue(field, "expected a location label, object or list")
    return []


def _posting_date(value, field, issue, *, milliseconds=False):
    date = _date(value, milliseconds=milliseconds)
    if value is not None and date is None:
        issue(field, "expected a timestamp")
    return date


_URL_FIELDS = {"greenhouse": "absolute_url", "lever": "hostedUrl", "ashby": "jobUrl"}
_PUBLIC_POSTINGS = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}/jobs/{id}",
    "lever": "https://jobs.lever.co/{slug}/{id}",
    "ashby": "https://jobs.ashbyhq.com/{slug}/{id}",
}


def _posting_url(row, provider, slug, issue):
    for field in (_URL_FIELDS[provider], "applyUrl"):
        value = row.get(field)
        if field == "applyUrl" and (provider == "greenhouse" or value is None):
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            issue(field, "missing URL")
            continue
        if not isinstance(value, str):
            issue(field, "expected URL text")
            continue
        try:
            url = canonical_url(value)
            url.encode("utf-8")
            return url
        except ValueError:
            issue(field, "expected a valid HTTPS posting URL")
    posting_id = row.get("id")
    if type(posting_id) is int:
        posting_id = str(posting_id)
    if isinstance(posting_id, str):
        pattern = r"[0-9]+" if provider == "greenhouse" else r"[a-zA-Z0-9_-]+"
        if re.fullmatch(pattern, posting_id) and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", slug):
            return _PUBLIC_POSTINGS[provider].format(slug=slug, id=posting_id)
    issue("id", "missing posting ID" if posting_id is None else "expected a hosted posting ID")
    return None


def _normalize(board, slug, row, title, issue) -> Job | None:
    provider = board["ats"]
    url = _posting_url(row, provider, slug, issue)
    if url is None:
        return None
    if provider == "greenhouse":
        location = _locations(_location_values(row.get("location"), "location", issue))
        description = _text(row.get("content"), "content", issue)
        posted_at = _posting_date(row.get("first_published"), "first_published", issue) or (
            _posting_date(row.get("updated_at"), "updated_at", issue)
        )
    elif provider == "lever":
        categories = _object(row.get("categories"), "categories", issue)
        labels = _location_values(categories.get("allLocations"), "categories.allLocations", issue)
        labels = labels or _location_values(categories.get("location"), "categories.location", issue)
        location = _locations(labels, row.get("workplaceType") == "remote")
        sections = [_text(row.get("description"), "description", issue)
                    or _text(row.get("descriptionPlain"), "descriptionPlain", issue)]
        lists = row.get("lists")
        if isinstance(lists, list):
            for index, value in enumerate(lists):
                field = f"lists[{index}]"
                section = _object(value, field, issue)
                sections.extend([_text(section.get(key), f"{field}.{key}", issue) for key in ("text", "content")])
        elif lists is not None:
            issue("lists", "expected an array")
        sections.append(_text(row.get("additional"), "additional", issue)
                        or _text(row.get("additionalPlain"), "additionalPlain", issue))
        description = "\n".join(filter(None, sections))
        posted_at = _posting_date(row.get("createdAt"), "createdAt", issue, milliseconds=True)
    else:  # Ashby
        location = _locations(
            _location_values(row.get("location"), "location", issue)
            + _location_values(row.get("secondaryLocations"), "secondaryLocations", issue),
            row.get("isRemote") is True or row.get("workplaceType") == "Remote",
        )
        description = _text(row.get("descriptionHtml"), "descriptionHtml", issue) or (
            _text(row.get("descriptionPlain"), "descriptionPlain", issue)
        )
        posted_at = _posting_date(row.get("publishedAt"), "publishedAt", issue)
    return _make_job(board, title, url, location, description, posted_at)


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise BoardTimeout("board timeout")
    return seconds


def _sleep_until_retry(delay, deadline):
    if delay >= _remaining(deadline):
        raise BoardTimeout("board timeout")
    sleep(delay)


def _retry_after(value):
    if value is None:
        return 0.0
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        try:
            delay = float(value)
            return delay if math.isfinite(delay) else 0.0
        except ValueError:
            return 0.0
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _request(client: httpx.Client, url: str, policy, provider, *, deadline, search_body=None, initial=False):
    host = httpx.URL(url).host
    rate_retries = 0
    lever_retried = False
    last_rate = None
    for attempt in range(4):
        try:
            with policy.permit(host, provider, deadline):
                return _read_response(client, url, policy, provider, host, deadline, search_body)
        except _RateLimited as exc:
            if (provider == "workday" and policy.defer_workday_retries) or attempt == 3 or not exc.retryable:
                raise
            last_rate = exc.status
            delay = 0.5 * 2 ** rate_retries + uniform(0, 0.25)
            rate_retries += 1
        except BoardTimeout:
            if last_rate is not None:
                raise _RateLimited(last_rate) from None
            raise
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if initial and status == 404:
                raise _BoardGone("HTTP 404") from None
            transient = isinstance(exc, httpx.TransportError) or status in {500, 502, 504}
            if attempt == 3 or provider != "lever" or lever_retried or not transient:
                raise
            lever_retried = True
            last_rate = None
            delay = 0.0
        try:
            _sleep_until_retry(delay, deadline)
        except BoardTimeout:
            if last_rate is not None:
                raise _RateLimited(last_rate) from None
            raise


def _read_response(client, url, policy, provider, host, deadline, search_body):
    policy.check_running(provider)
    timeout = _remaining(deadline)
    if provider == "lever":
        timeout = httpx.Timeout(min(12.0, timeout), read=min(20.0, timeout))
    elif provider == "workday" and policy.defer_workday_retries:
        timeout = min(_WORKDAY_REQUEST_TIMEOUT, timeout)
    # Workday uses POST solely for read-only searches at its /jobs index.
    with client.stream(
        "GET" if search_body is None else "POST", url, json=search_body,
        headers={"User-Agent": "jobhunt", "Accept": "application/json"},
        follow_redirects=False, timeout=timeout,
    ) as response:
        status = response.status_code
        delay = _retry_after(response.headers.get("Retry-After")) if status in _RATE_STATUSES else 0
        policy.observe_response(host, provider, status, delay)
        if status in _RATE_STATUSES:
            raise _RateLimited(status, retryable=monotonic() + delay < deadline)
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            _remaining(deadline)
            data.extend(chunk)
        payload = json.loads(data)
        _remaining(deadline)
        return payload


def _rows(payload, provider: str) -> list:
    if provider == "lever":
        rows = payload
    else:
        key = "jobPostings" if provider == "workday" else "jobs"
        rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise BoardFetchError("response has no valid jobs array")
    return rows


def _workday_path(value) -> str:
    if not isinstance(value, str) or not value.startswith("/job/"):
        raise BoardFetchError("invalid Workday job path")
    # Refuse endpoint changes hidden in encoded separators or dot segments.
    segments = [unquote(segment) for segment in value.split("/")[2:]]
    if any(segment in {"", ".", ".."} or re.search(r"[/\\?#%\x00-\x1f\x7f]", segment) for segment in segments):
        raise BoardFetchError("invalid Workday job path")
    try:
        return quote("/job/" + "/".join(segments), safe="/")
    except UnicodeEncodeError as exc:
        raise BoardFetchError("invalid Workday job path") from exc


def _title_matches(title, words):
    return all(word in title.casefold() for word in words)


def _workday_host(slug):
    tenant, instance, _ = slug.split("/")
    return f"{tenant}.{instance}.myworkdayjobs.com".lower()


def _workday_jobs(client, board, slug, search, deadline, cutoff, policy, new_grad):
    tenant, _, site = slug.split("/")
    public = f"https://{_workday_host(slug)}"
    api = f"{public}/wday/cxs/{tenant}/{site}"
    now = datetime.now(timezone.utc)
    terms = [search]
    if new_grad and " ".join(search.casefold().split()) != "new grad":
        terms.append("new grad")
    cap = _FAVORITE_PAGE_CAP if board.get("favorite") else _CATALOG_PAGE_CAP
    jobs = {}
    issues = []
    newest = None
    read_page = False
    rate_limited = False
    filtered = bool(search or new_grad or cutoff is not None)

    def issue(field, problem):
        _posting_issue(issues, "workday", slug, field, problem)

    for term in terms:
        expected_total = None
        seen = set()
        for offset in range(0, cap * _PAGE_SIZE, _PAGE_SIZE):
            try:
                payload = _request(client, f"{api}/jobs", policy, "workday", deadline=deadline,
                                   initial=not read_page, search_body={
                    "appliedFacets": {}, "limit": _PAGE_SIZE, "offset": offset, "searchText": term,
                })
                rows = _rows(payload, "workday")
                total = payload.get("total")
                if type(total) is not int or total < 0 or (offset < total and not rows):
                    raise BoardFetchError("invalid Workday pagination")
            except (httpx.HTTPError, ValueError) as exc:
                if not read_page:
                    raise
                if isinstance(exc, _DiscoveryStopped):
                    issues.append(str(exc))
                    return _BoardListing(list(jobs.values()), issues, newest, filtered, str(exc))
                issues.append(_failure_reason(exc, fallback="Workday listing page unavailable"))
                rate_limited = isinstance(exc, _RateLimited)
                break
            read_page = True
            if expected_total is not None and total != expected_total:
                issues.append("Workday total changed during pagination")
            expected_total = total
            if len(rows) != min(_PAGE_SIZE, max(0, total - offset)):
                issues.append("incomplete Workday listing set")
            for row in rows:
                if not isinstance(row, dict):
                    issue("jobPostings[]", "expected a posting object")
                    continue
                external_path = row.get("externalPath")
                try:
                    path = _workday_path(external_path)
                except BoardFetchError as exc:
                    issue("externalPath", "missing Workday job path" if external_path is None else str(exc))
                    continue
                if path in seen:
                    issues.append("incomplete Workday listing set")
                seen.add(path)
                posted_on = _text(row.get("postedOn"), "postedOn", issue)
                posted_at = _workday_date(posted_on, now) if posted_on else None
                if posted_at is not None:
                    newest = max(newest or posted_at, posted_at)
                    # Workday provides day labels. Keep dates that overlap the window.
                    if cutoff is not None and datetime.fromisoformat(posted_at) + timedelta(days=1) <= cutoff:
                        continue
                title = _text(row.get("title"), "title", issue, required=True)
                location = _locations(_location_values(row.get("locationsText"), "locationsText", issue))
                jobs.setdefault(path, _make_job(
                    board, title, canonical_url(f"{public}/{site}{path}"), location, "", posted_at,
                ))
            if offset + _PAGE_SIZE >= total:
                break
        else:
            filtered = True
        if rate_limited:
            break
    return _BoardListing(list(jobs.values()), issues, newest, filtered)


def load_workday_detail(client: httpx.Client, job: Job) -> Job:
    """Read details for a selected Workday posting using its verified public URL."""
    if job.source != "workday" or verify_destination(job, job.url)["status"] != "verified":
        raise BoardFetchError("invalid Workday posting URL")
    try:
        public = urlsplit(canonical_url(job.url))
        tenant, instance, _ = public.hostname.split(".", 2)
        _, site, external_path = public.path.split("/", 2)
        path = _workday_path(f"/{external_path}")
    except ValueError as exc:
        raise BoardFetchError("invalid Workday posting URL") from exc
    url = f"https://{public.hostname}/wday/cxs/{tenant}/{site}{path}"
    policy = _RequestPolicy(DEFAULT_WORKDAY_REQUESTS_PER_SECOND)
    payload = _request(client, url, policy, "workday", deadline=_deadline("workday"))
    info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        raise BoardFetchError("invalid Workday posting detail")
    issues = []

    def issue(field, problem):
        _posting_issue(issues, "workday", f"{tenant}/{instance}/{site}", f"jobPostingInfo.{field}", problem)

    title = _text(info.get("title"), "title", issue) if job.title == UNKNOWN_TITLE else job.title
    description = _text(info.get("jobDescription"), "jobDescription", issue)
    labels = [
        label for key in ("location", "jobLocation", "additionalLocations")
        for label in _location_values(info.get(key), key, issue)
    ]
    return replace(job, title=title or job.title, location=_locations(labels) or job.location,
                   description=description or job.description)


def _fetch_board(client, board, provider, slug, search, deadline, cutoff, policy, new_grad):
    if provider == "workday":
        return _workday_jobs(client, board, slug, search, deadline, cutoff, policy, new_grad)
    url = _ENDPOINTS[provider].format(slug=quote(slug, safe=""))
    payload = _request(client, url, policy, provider, deadline=deadline, initial=True)
    jobs = []
    issues = []


    def issue(field, problem):
        _posting_issue(issues, provider, slug, field, problem)

    rows = _rows(payload, provider)
    words = search.casefold().split()
    title_field = "text" if provider == "lever" else "title"
    if provider == "greenhouse" and (meta := payload.get("meta")) is not None:
        total = meta.get("total", len(rows)) if isinstance(meta, dict) else None
        if type(total) is not int or total != len(rows):
            issues.append("incomplete Greenhouse listing set")
    for row in rows:
        if monotonic() >= deadline:
            issues.append("board timeout")
            break
        if not isinstance(row, dict):
            issue("response[]" if provider == "lever" else "jobs[]", "expected a posting object")
            continue
        if provider == "ashby" and row.get("isListed") is False:
            continue
        title = _text(row.get(title_field), title_field, issue, required=True)
        if title and words and not _title_matches(title, words):
            continue
        if job := _normalize(board, slug, row, title, issue):
            jobs.append(job)
    return _BoardListing(jobs, issues, filtered=bool(search))


def fetch_board(
    client: httpx.Client, board: Mapping[str, str | bool], *, search: str = "", new_grad: bool = False,
) -> list[Job]:
    """Fetch and normalize public jobs from one board."""
    provider, slug = board_key(board)
    policy = _RequestPolicy(DEFAULT_WORKDAY_REQUESTS_PER_SECOND)
    return _fetch_board(client, board, provider, slug, search.strip(),
                        _deadline(provider), None, policy, new_grad).jobs


def _failure_reason(exc, fallback="invalid board response"):
    if isinstance(exc, (_BoardGone, _RateLimited)):
        return str(exc)
    if isinstance(exc, (BoardTimeout, httpx.TimeoutException)):
        return "board timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return "board connection failed"
    return fallback


def _deadline(provider, timeout=None):
    if timeout is None:
        timeout = 60.0 if provider == "lever" else 15.0
    return monotonic() + timeout


def refresh_boards(
    client: httpx.Client, boards: Iterable[Mapping[str, str | bool]] | None = None, *,
    search: str = "", workers: int = DEFAULT_WORKERS, board_timeout: float | None = None,
    since_hours: int | None = None, progress=None, new_grad: bool = False,
    workday_requests_per_second: float = DEFAULT_WORKDAY_REQUESTS_PER_SECOND,
    budget: DiscoveryBudget | None = None, partial_progress=None,
) -> list[BoardRefresh]:
    """Fetch boards concurrently and report coverage separately from sightings."""
    if type(workers) is not int or workers < 1:
        raise ValueError("Workers must be a positive integer")
    workers = min(workers, MAX_WORKERS)
    if board_timeout is not None and (not math.isfinite(board_timeout) or board_timeout <= 0):
        raise ValueError("Board timeout must be a positive number of seconds")
    if not math.isfinite(workday_requests_per_second) or workday_requests_per_second <= 0:
        raise ValueError("Workday request rate must be a positive number per second")
    cutoff = None
    if since_hours is not None:
        if type(since_hours) is not int or since_hours < 1:
            raise ValueError("Since hours must be a positive integer")
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=since_hours)
        except OverflowError as exc:
            raise ValueError("Since hours is outside the supported range") from exc
    search = search.strip()
    targets = list(boards) if boards is not None else load_boards()
    keys = [board_key(board) for board in targets]
    policy = _RequestPolicy(workday_requests_per_second, defer_workday_retries=True, budget=budget)

    def fetch(index, *, final):
        board = targets[index]
        provider, slug = keys[index]
        if provider == "workday":
            policy.wait_for_workday(_workday_host(slug) if final else None)
        started_at = datetime.now(timezone.utc).isoformat()
        deadline = _deadline(provider, board_timeout)
        if budget is not None:
            budget.record_attempt((provider, slug), started_at)
            deadline = min(deadline, budget.deadline_for(provider))
        try:
            listing = _fetch_board(client, board, provider, slug, search, deadline, cutoff, policy, new_grad)
        except _DiscoveryStopped:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            if isinstance(exc, (BoardTimeout, httpx.TimeoutException)):
                policy.check_running(provider)
            reason = _failure_reason(exc)
            status = "gone" if isinstance(exc, _BoardGone) else "failed"
            _LOG.warning("Public board %s:%s unavailable (%s)", provider, slug, reason)
            return BoardRefresh(provider, slug, status, [], reason, started_at)
        if monotonic() >= deadline:
            if budget is not None and monotonic() >= budget.deadline_for(provider):
                listing.deferred_reason = budget.reason_for(provider)
            listing.issues.append(listing.deferred_reason or "board timeout")
        if listing.issues:
            status = "partial"
            reason = "; ".join(dict.fromkeys(listing.issues))
        else:
            status = "filtered" if listing.filtered else "complete"
            reason = None
        return BoardRefresh(provider, slug, status, listing.jobs, reason, started_at,
                            listing.newest_posted_at, listing.deferred_reason)

    results = {}
    retry = {}

    def run_pass(indices, concurrency, *, final):
        workday = []
        other = []
        for index in indices:
            (workday if keys[index][0] == "workday" else other).append(index)
        if final:
            workday.sort(key=lambda index: policy.workday_ready_at(_workday_host(keys[index][1])))
        workday_concurrency = 1 if policy.trickle else _WORKDAY_CONCURRENCY
        if concurrency == 1:
            batches = [(list(indices) if policy.trickle and not final else other + workday, 1)]
        elif workday and other:
            workday_workers = min(len(workday), workday_concurrency, concurrency - 1)
            batches = [(workday, workday_workers), (other, concurrency - workday_workers)]
        elif workday:
            batches = [(workday, min(concurrency, workday_concurrency))]
        else:
            batches = [(other, concurrency)]

        completed = Queue()
        pending = {"workday": set(workday), "other": set(other)}

        def worker(queue):
            while queue:
                try:
                    index = queue.popleft()
                except IndexError:
                    return
                try:
                    provider, _ = keys[index]
                    policy.check_running(provider)
                    completed.put((index, fetch(index, final=final)))
                except Exception as exc:
                    completed.put((index, exc))

        def defer(index, reason):
            if budget is not None and (not final or retry[index].status == "partial"
                                       or (budget.background and keys[index][0] == "workday")):
                budget.deferred[keys[index]] = reason
            if final:
                record(index, retry[index])

        def record(index, result):
            results[index] = result
            if progress is not None:
                progress(len(results), len(targets), result)

        # HTTPX timeouts bound socket phases. The coordinator also enforces an
        # absolute cutoff, including when DNS or another transport phase stalls.
        for batch, size in batches:
            queue = deque(batch)
            for _ in range(min(size, len(batch))):
                Thread(target=worker, args=(queue,), daemon=True).start()

        while any(pending.values()):
            try:
                index, result = completed.get_nowait()
            except Empty:
                deadlines = []
                now = monotonic()
                for provider, group in pending.items():
                    if not group:
                        continue
                    deadline = budget.deadline_for(provider) if budget is not None else math.inf
                    reason = budget.reason_for(provider) if budget is not None else None
                    if provider == "workday" and policy.workday_stopped_at is not None:
                        drain_until = policy.workday_stopped_at + _WORKDAY_REQUEST_TIMEOUT
                        if drain_until < deadline:
                            deadline, reason = drain_until, WORKDAY_RATE_LIMITED
                    if now >= deadline:
                        for index in group:
                            defer(index, reason)
                        group.clear()
                    else:
                        deadlines.append(deadline)
                if not deadlines:
                    break
                timeout = min(deadlines) - now
                try:
                    index, result = completed.get(timeout=None if math.isinf(timeout) else timeout)
                except Empty:
                    continue
            group = pending["workday" if keys[index][0] == "workday" else "other"]
            if index not in group:
                continue
            group.remove(index)
            if isinstance(result, _DiscoveryStopped):
                defer(index, str(result))
                continue
            if isinstance(result, Exception):
                raise result
            if budget is not None and result.deferred_reason:
                budget.deferred[keys[index]] = result.deferred_reason
            rate_limited = {"HTTP 429", "HTTP 503"}.intersection((result.reason or "").split("; "))
            if not final and not result.deferred_reason and rate_limited and (
                result.status == "failed" or result.ats == "workday"
            ):
                if partial_progress is not None:
                    partial_progress(result)
                retry[index] = result
                continue
            if final and retry[index].status == "partial" and result.status in {"partial", "failed", "gone"}:
                previous = retry[index]
                jobs = {job.id: job for job in previous.jobs}
                jobs.update((job.id, job) for job in result.jobs)
                dates = (date for date in (previous.newest_posted_at, result.newest_posted_at) if date)
                reasons = dict.fromkeys(f"{previous.reason}; {result.reason}".split("; "))
                result = replace(result, status="partial", jobs=list(jobs.values()),
                                 reason="; ".join(reasons), newest_posted_at=max(dates, default=None))
            record(index, result)

    run_pass(range(len(targets)), workers, final=False)
    if retry:
        policy.recovery = True
        policy.host_slots.clear()
        run_pass(sorted(retry), max(1, min(workers // 2, 4)), final=True)
    if budget is not None:
        budget.workday_rate_limited = policy.workday_stopped_at is not None or policy.workday_slowed
    return [results[index] for index in sorted(results)]


def discover(
    client: httpx.Client, boards: Iterable[Mapping[str, str | bool]] | None = None, *,
    search: str = "", new_grad: bool = False,
) -> list[Job]:
    """Read public boards concurrently and deduplicate by canonical posting URL."""
    jobs = {}
    for result in refresh_boards(client, boards, search=search, new_grad=new_grad):
        for job in result.jobs:
            jobs.setdefault(job.id, job)
    return list(jobs.values())
