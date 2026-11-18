"""Read-only adapters for public ATS job boards."""
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from importlib.resources import files
import hashlib
import json
import logging
import math
from pathlib import Path
import re
from time import monotonic
from urllib.parse import quote, unquote

import httpx
import yaml

from jobhunt.untrusted import clean_text

from .urls import canonical_url

_LOG = logging.getLogger(__name__)
_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
_SLUG = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_. -]*")
_WORKDAY_SLUG = re.compile(r"[A-Za-z0-9-]+/wd\d+/[A-Za-z0-9_-]+", re.I)
_PAGE_SIZE = 20
_PAGE_CAP = 5
DEFAULT_WORKERS = 16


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


@dataclass(frozen=True)
class BoardRefresh:
    ats: str
    slug: str
    status: str
    jobs: list[Job]
    reason: str | None
    started_at: str


class BoardFetchError(ValueError):
    """A failed public board read or an unexpected API response."""


class BoardTimeout(BoardFetchError):
    """The time budget for a board refresh expired."""


def board_key(board: Mapping[str, str]) -> tuple[str, str]:
    """Validate a board and return its ATS and stable public identifier."""
    if not isinstance(board, Mapping):
        raise ValueError("each board needs a company, ATS and public identifier")
    fields = set(board) - {"validated"}
    base = {"company", "ats"}
    workday_fields = base | {"tenant", "wd", "site"}
    provider = board.get("ats")
    if fields != base | {"slug"} and (provider != "workday" or fields != workday_fields):
        raise ValueError("each board needs a company, ATS and public identifier")
    if any(not isinstance(value, str) or not value.strip() for value in board.values()):
        raise ValueError("board values must be non-empty text")
    slug = "/".join(board[field] for field in ("tenant", "wd", "site")) if fields == workday_fields else board["slug"]
    if provider == "workday":
        if not _WORKDAY_SLUG.fullmatch(slug):
            raise ValueError("Workday board slug must have the form tenant/wd1/site")
    elif provider not in _ENDPOINTS or not _SLUG.fullmatch(slug):
        raise ValueError("board needs a supported ATS and a valid public slug")
    return provider, slug


def load_boards(path: str | Path | None = None) -> list[dict[str, str]]:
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
    match = re.search(r"\b(\d+)(\+)?\s+days?\s+ago\b", label)
    if match and int(match[1]) <= 3650:
        return (today - timedelta(days=int(match[1]) + bool(match[2]))).isoformat()
    return None


def _locations(values: Iterable[str | None], remote: bool = False) -> str:
    result = ", ".join(dict.fromkeys(value for value in values if value))
    if remote and not re.search(r"\bremote\b", result, re.I):
        result = f"{result}, Remote" if result else "Remote"
    return result


def _make_job(board, title, url, location, description, posted_at) -> Job:
    title = plain_text(title)
    if not title or not isinstance(url, str) or not url:
        raise BoardFetchError("posting is missing a title or URL")
    if not isinstance(location, str):
        raise BoardFetchError("posting location is not text")
    url = canonical_url(url)
    job_id = hashlib.sha256(url.encode()).hexdigest()[:24]
    return Job(
        id=job_id, source=board["ats"], company=board["company"], title=title,
        location=plain_text(location), url=url, description=description, posted_at=posted_at,
    )


def _normalize(board, row) -> Job | None:
    provider = board["ats"]
    if provider == "greenhouse":
        title, url = row.get("title"), row.get("absolute_url")
        location = (row.get("location") or {}).get("name") or ""
        description = plain_text(row.get("content"))
        posted_at = _date(row.get("first_published")) or _date(row.get("updated_at"))
    elif provider == "lever":
        title, url = row.get("text"), row.get("hostedUrl")
        categories = row.get("categories") or {}
        location = _locations(
            categories.get("allLocations") or [categories.get("location")],
            row.get("workplaceType") == "remote",
        )
        sections = [row.get("description") or row.get("descriptionPlain")]
        for section in row.get("lists") or []:
            sections.extend([section.get("text"), section.get("content")])
        sections.append(row.get("additional") or row.get("additionalPlain"))
        description = "\n".join(text for section in sections if (text := plain_text(section)))
        posted_at = _date(row.get("createdAt"), milliseconds=True)
    else:  # Ashby
        if row.get("isListed") is False:
            return None
        title, url = row.get("title"), row.get("jobUrl")
        location = _locations(
            [row.get("location"), *(loc.get("location") for loc in row.get("secondaryLocations") or [])],
            bool(row.get("isRemote")) or row.get("workplaceType") == "Remote",
        )
        description = plain_text(row.get("descriptionHtml") or row.get("descriptionPlain"))
        posted_at = _date(row.get("publishedAt"))
    return _make_job(board, title, url, location, description, posted_at)


def _remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise BoardTimeout("board timeout")
    return seconds


def _request(client: httpx.Client, url: str, *, deadline=None, search_body: dict | None = None):
    kwargs = {} if deadline is None else {"timeout": _remaining(deadline)}
    # Workday uses POST solely for read-only searches at its /jobs index.
    with client.stream(
        "GET" if search_body is None else "POST", url, json=search_body,
        headers={"User-Agent": "jobhunt", "Accept": "application/json"},
        follow_redirects=False, **kwargs,
    ) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if deadline is not None:
                _remaining(deadline)
            data.extend(chunk)
        payload = json.loads(data)
        if deadline is not None:
            _remaining(deadline)
        return payload


def _rows(payload, provider: str) -> list[dict]:
    if provider == "lever":
        rows = payload
    else:
        key = "jobPostings" if provider == "workday" else "jobs"
        rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise BoardFetchError("response has no valid jobs array")
    return rows


def _workday_path(value) -> str:
    if not isinstance(value, str) or not value.startswith("/job/"):
        raise BoardFetchError("invalid Workday job path")
    # Refuse endpoint changes hidden in encoded separators or dot segments.
    segments = [unquote(segment) for segment in value.split("/")[2:]]
    if any(segment in {"", ".", ".."} or re.search(r"[/\\?#%\x00-\x1f\x7f]", segment) for segment in segments):
        raise BoardFetchError("invalid Workday job path")
    return quote("/job/" + "/".join(segments), safe="/")


def _workday_locations(info: dict, summary: str) -> str:
    locations = [info.get("location"), info.get("jobLocation"), *(info.get("additionalLocations") or [])]
    descriptors = [item.get("descriptor") if isinstance(item, dict) else item for item in locations]
    return _locations(value for value in descriptors if isinstance(value, str)) or summary


def _title_matches(row, provider, words):
    raw = row.get("text" if provider == "lever" else "title")
    if not isinstance(raw, str) or not (title := plain_text(raw)):
        raise BoardFetchError("posting is missing a title")
    return all(word in title.casefold() for word in words)


def _workday_jobs(client, board, slug, search, deadline, cutoff):
    tenant, instance, site = slug.split("/")
    public = f"https://{tenant}.{instance}.myworkdayjobs.com"
    api = f"{public}/wday/cxs/{tenant}/{site}"
    now = datetime.now(timezone.utc)
    listings = {}
    issues = []
    expected_total = None
    stopped_at_cutoff = False
    for offset in range(0, _PAGE_CAP * _PAGE_SIZE, _PAGE_SIZE):
        try:
            payload = _request(client, f"{api}/jobs", deadline=deadline, search_body={
                "appliedFacets": {}, "limit": _PAGE_SIZE, "offset": offset,
                # Use the board's default listing order for the age-based scan.
                "searchText": search if cutoff is None else "",
            })
            rows = _rows(payload, "workday")
            total = payload.get("total")
            if type(total) is not int or total < 0 or (offset < total and not rows):
                raise BoardFetchError("invalid Workday pagination")
        except (httpx.HTTPError, ValueError) as exc:
            if not listings:
                raise
            issues.append(_failure_reason(exc, fallback="Workday listing page unavailable"))
            break
        if expected_total is not None and total != expected_total:
            issues.append("Workday total changed during pagination")
        expected_total = total
        old_rows = 0
        for row in rows:
            try:
                posted_on = row.get("postedOn")
                posted_at = _workday_date(posted_on, now) if isinstance(posted_on, str) else None
                # Workday exposes only day labels. Keep a day's results if any part
                # of that day falls in the window.
                old = cutoff is not None and posted_at is not None and (
                    datetime.fromisoformat(posted_at) + timedelta(days=1) <= cutoff
                )
                old_rows += old
                listings.setdefault(_workday_path(row.get("externalPath")), (row, posted_at, old))
            except BoardFetchError:
                issues.append("invalid Workday job path")
                _LOG.warning("Skipped a posting with an invalid Workday job path")
        if cutoff is not None and rows and old_rows == len(rows):
            stopped_at_cutoff = True
            break
        if offset + _PAGE_SIZE >= total:
            break
    else:
        issues.append("Workday listing cap reached")
    if not stopped_at_cutoff and expected_total != len(listings):
        issues.append("incomplete Workday listing set")

    jobs = []
    timed_out = False
    words = search.casefold().split()
    for path, (row, posted_at, old) in listings.items():
        try:
            if old or not _title_matches(row, "workday", words):
                continue
        except BoardFetchError:
            issues.append("malformed Workday posting")
            continue
        description = ""
        location = row.get("locationsText") or ""
        if not timed_out:
            try:
                payload = _request(client, f"{api}{path}", deadline=deadline)
                info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
                if not isinstance(info, dict):
                    raise BoardFetchError("response has no Workday jobPostingInfo")
                description = plain_text(info.get("jobDescription"))
                location = _workday_locations(info, location)
            except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                timed_out = isinstance(exc, BoardTimeout)
                issues.append(_failure_reason(exc, fallback="Workday detail unavailable"))
                _LOG.warning("Workday detail unavailable for a posting on %s", slug)
        try:
            jobs.append(_make_job(
                board, row.get("title"), f"{public}/{site}{path}", location,
                description, posted_at,
            ))
        except (ValueError, TypeError, AttributeError):
            issues.append("malformed Workday posting")
            _LOG.warning("Skipped a malformed Workday posting on %s", slug)
    return jobs, issues


def _fetch_board(client, board, provider, slug, search, deadline, cutoff=None):
    if provider == "workday":
        jobs, issues = _workday_jobs(client, board, slug, search, deadline, cutoff)
    else:
        payload = _request(client, _ENDPOINTS[provider].format(slug=quote(slug, safe="")), deadline=deadline)
        jobs = []
        issues = []
        rows = _rows(payload, provider)
        words = search.casefold().split()
        if provider == "greenhouse" and (meta := payload.get("meta")) is not None:
            total = meta.get("total", len(rows)) if isinstance(meta, dict) else None
            if type(total) is not int or total != len(rows):
                issues.append("incomplete Greenhouse listing set")
        for row in rows:
            if deadline is not None and monotonic() >= deadline:
                issues.append("board timeout")
                break
            try:
                if words and not _title_matches(row, provider, words):
                    continue
                job = _normalize(board, row)
                if job is not None:
                    jobs.append(job)
            except (ValueError, TypeError, AttributeError):
                issues.append("malformed posting")
                _LOG.warning("Skipped a malformed posting on %s:%s", provider, slug)
    return jobs, issues


def fetch_board(client: httpx.Client, board: Mapping[str, str], *, search: str = "") -> list[Job]:
    """Fetch and normalize public jobs from one board. Search narrows titles."""
    jobs, _ = _fetch_board(client, board, *board_key(board), search, None)
    return jobs


def _failure_reason(exc, fallback="invalid board response"):
    if isinstance(exc, (BoardTimeout, httpx.TimeoutException)):
        return "board timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return "board connection failed"
    return fallback


def refresh_boards(
    client: httpx.Client, boards: Iterable[Mapping[str, str]] | None = None, *,
    search: str = "", workers: int = DEFAULT_WORKERS, board_timeout: float = 15.0,
    since_hours: int | None = None, progress=None,
) -> list[BoardRefresh]:
    """Fetch boards concurrently and report coverage separately from sightings."""
    if type(workers) is not int or workers < 1:
        raise ValueError("Workers must be a positive integer")
    if not math.isfinite(board_timeout) or board_timeout <= 0:
        raise ValueError("Board timeout must be a positive number of seconds")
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

    def fetch(board, provider, slug):
        started_at = datetime.now(timezone.utc).isoformat()
        deadline = monotonic() + board_timeout
        try:
            jobs, issues = _fetch_board(client, board, provider, slug, search, deadline, cutoff)
        except (httpx.HTTPError, ValueError) as exc:
            reason = _failure_reason(exc)
            _LOG.warning("Public board %s:%s unavailable (%s)", provider, slug, reason)
            return BoardRefresh(provider, slug, "failed", [], reason, started_at)
        if monotonic() >= deadline:
            issues.append("board timeout")
        if issues:
            return BoardRefresh(provider, slug, "partial", jobs, "; ".join(dict.fromkeys(issues)), started_at)
        filtered = search or (provider == "workday" and cutoff is not None)
        return BoardRefresh(provider, slug, "filtered" if filtered else "complete", jobs, None, started_at)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch, board, *key) for board, key in zip(targets, keys)]
        for done, future in enumerate(as_completed(futures), start=1):
            result = future.result()
            if progress is not None:
                progress(done, len(futures), result)
        return [future.result() for future in futures]


def discover(
    client: httpx.Client, boards: Iterable[Mapping[str, str]] | None = None, *, search: str = "",
) -> list[Job]:
    """Read public boards concurrently and deduplicate by canonical posting URL."""
    jobs = {}
    for result in refresh_boards(client, boards, search=search):
        for job in result.jobs:
            jobs.setdefault(job.id, job)
    return list(jobs.values())
