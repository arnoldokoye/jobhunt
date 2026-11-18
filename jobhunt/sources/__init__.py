"""Read-only adapters for public ATS job boards."""
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from importlib.resources import files
import hashlib
import logging
from pathlib import Path
import re
from urllib.parse import quote, unquote

import httpx
import yaml

from .urls import canonical_url

_LOG = logging.getLogger(__name__)
_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
_SLUG = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*")
_WORKDAY_SLUG = re.compile(r"[A-Za-z0-9-]+/wd\d+/[A-Za-z0-9_-]+", re.I)
_PAGE_SIZE = 20
_PAGE_CAP = 5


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


class BoardFetchError(ValueError):
    """A failed public board read or an unexpected API response."""


def _validate_board(board: Mapping[str, str]) -> None:
    if not isinstance(board, Mapping) or set(board) != {"company", "ats", "slug"}:
        raise ValueError("each board needs exactly company, ats and slug")
    if any(not isinstance(value, str) or not value.strip() for value in board.values()):
        raise ValueError("board company, ats and slug must be non-empty text")
    provider, slug = board["ats"], board["slug"]
    if provider == "workday":
        if not _WORKDAY_SLUG.fullmatch(slug):
            raise ValueError("Workday board slug must have the form tenant/wd1/site")
    elif provider not in _ENDPOINTS or not _SLUG.fullmatch(slug):
        raise ValueError("board needs a supported ATS and a valid public slug")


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
        _validate_board(board)
    return boards


class _PlainText(HTMLParser):
    _blocks = {"p", "br", "li", "ul", "ol", "div", "h1", "h2", "h3", "h4", "tr"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.hidden: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = tag
        elif self.hidden is None and tag in self._blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif self.hidden is None and tag in self._blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.hidden is None:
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
    return "\n".join(line for raw in "".join(parser.parts).splitlines() if (line := " ".join(raw.split())))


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
        location=location, url=url, description=description, posted_at=posted_at,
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


def _request(client: httpx.Client, url: str, *, search_body: dict | None = None):
    kwargs = {
        "headers": {"User-Agent": "jobhunt", "Accept": "application/json"},
        "follow_redirects": False,
    }
    # Workday uses POST solely for read-only searches at its /jobs index.
    response = (
        client.get(url, **kwargs) if search_body is None
        else client.post(url, json=search_body, **kwargs)
    )
    response.raise_for_status()
    return response.json()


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


def _workday_jobs(client, board, search: str) -> list[Job]:
    tenant, instance, site = board["slug"].split("/")
    public = f"https://{tenant}.{instance}.myworkdayjobs.com"
    api = f"{public}/wday/cxs/{tenant}/{site}"
    now = datetime.now(timezone.utc)
    listings = {}
    for offset in range(0, _PAGE_CAP * _PAGE_SIZE, _PAGE_SIZE):
        payload = _request(client, f"{api}/jobs", search_body={
            "appliedFacets": {}, "limit": _PAGE_SIZE, "offset": offset, "searchText": search,
        })
        rows = _rows(payload, "workday")
        total = payload.get("total")
        if type(total) is not int or total < 0 or (offset < total and not rows):
            raise BoardFetchError("invalid Workday pagination")
        for row in rows:
            try:
                listings.setdefault(_workday_path(row.get("externalPath")), row)
            except BoardFetchError:
                _LOG.warning("Skipped a posting with an invalid Workday job path")
        if offset + _PAGE_SIZE >= total:
            break
    else:
        _LOG.warning("Workday board %s reached the %s-posting discovery cap", board["slug"], _PAGE_CAP * _PAGE_SIZE)

    jobs = []
    for path, row in listings.items():
        description = ""
        location = row.get("locationsText") or ""
        try:
            payload = _request(client, f"{api}{path}")
            info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
            if not isinstance(info, dict):
                raise BoardFetchError("response has no Workday jobPostingInfo")
            description = plain_text(info.get("jobDescription"))
            location = _workday_locations(info, location)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            _LOG.warning("Workday detail unavailable for a posting on %s", board["slug"])
        try:
            jobs.append(_make_job(
                board, row.get("title"), f"{public}/{site}{path}", location,
                description, _workday_date(row.get("postedOn") or "", now),
            ))
        except (ValueError, TypeError, AttributeError):
            _LOG.warning("Skipped a malformed Workday posting on %s", board["slug"])
    return jobs


def fetch_board(client: httpx.Client, board: Mapping[str, str], *, search: str = "") -> list[Job]:
    """Fetch and normalize public jobs from one board. Search narrows titles."""
    _validate_board(board)
    provider = board["ats"]
    if provider == "workday":
        jobs = _workday_jobs(client, board, search)
    else:
        payload = _request(client, _ENDPOINTS[provider].format(slug=quote(board["slug"], safe="")))
        jobs = []
        for row in _rows(payload, provider):
            try:
                job = _normalize(board, row)
                if job is not None:
                    jobs.append(job)
            except (ValueError, TypeError, AttributeError):
                _LOG.warning("Skipped a malformed posting on %s:%s", provider, board["slug"])
    words = search.casefold().split()
    return [job for job in jobs if all(word in job.title.casefold() for word in words)]


def discover(
    client: httpx.Client, boards: Iterable[Mapping[str, str]] | None = None, *, search: str = "",
) -> list[Job]:
    """Read public boards concurrently and deduplicate by canonical posting URL."""
    targets = list(boards) if boards is not None else load_boards()
    for board in targets:
        _validate_board(board)

    def fetch(board):
        try:
            return fetch_board(client, board, search=search)
        except (httpx.HTTPError, ValueError) as exc:
            _LOG.warning("Public board %s:%s unavailable (%s)", board["ats"], board["slug"], type(exc).__name__)
            return []

    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {}
        for postings in pool.map(fetch, targets):
            for job in postings:
                jobs.setdefault(job.id, job)
    return list(jobs.values())
