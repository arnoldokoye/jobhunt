"""Canonical public posting links, without network redirects."""
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

_GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
_LEVER_HOSTS = {"jobs.lever.co", "jobs.eu.lever.co"}
_SMARTRECRUITERS_HOST = "jobs.smartrecruiters.com"
_SMARTRECRUITERS_PATH = re.compile(
    r"/oneclick-ui/company/(?P<company>[a-zA-Z0-9_.-]+)/publication/"
    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)


def canonical_url(url: str) -> str:
    """Strip known tracking and application aliases while retaining posting IDs."""
    parts = urlsplit(url.strip())
    host = parts.hostname
    if parts.scheme != "https" or not host or parts.username is not None or parts.port is not None:
        raise ValueError("posting URL must be HTTPS without credentials or a custom port")
    path = parts.path.rstrip("/")
    query = parse_qsl(parts.query, keep_blank_values=True)
    hosted = (
        host in _GREENHOUSE_HOSTS or host in _LEVER_HOSTS
        or host in {"jobs.ashbyhq.com", _SMARTRECRUITERS_HOST} or host.endswith(".myworkdayjobs.com")
    )

    if host in _GREENHOUSE_HOSTS:
        host = "job-boards.greenhouse.io"
        # Greenhouse's short embedded-form link carries its posting ID in the query.
        if path == "/embed/job_app":
            values = dict(query)
            board, job_id = values.get("for", ""), values.get("token", "")
            if re.fullmatch(r"[a-zA-Z0-9_-]+", board) and job_id.isascii() and job_id.isdecimal():
                path, query = f"/{board}/jobs/{job_id}", []
    if host in _LEVER_HOSTS or host.endswith(".myworkdayjobs.com"):
        path = path.removesuffix("/apply")
    if host == "jobs.ashbyhq.com":
        path = path.removesuffix("/application")
    if host == _SMARTRECRUITERS_HOST and (form := _SMARTRECRUITERS_PATH.fullmatch(path)):
        if query == [("dcr_ci", form["company"])]:
            query = []
    if host.endswith(".myworkdayjobs.com"):
        path = re.sub(r"^/[a-z]{2}-[a-z]{2}(?=/)", "", path, flags=re.I)
        query = []

    filtered = [
        (key, value) for key, value in query
        if not key.lower().startswith("utm_")
        and key.lower() not in {"embed", "ref", "source", "gh_src"}
        and not (key.lower() == "gh_jid" and value and value in path.split("/"))
    ]
    # A custom employer site may use a fragment to route to its posting.
    return urlunsplit(("https", host, path or "/", urlencode(sorted(filtered)), "" if hosted else parts.fragment))


# Browser destinations may use public posting and application hosts only.
_WORKDAY_HOST = re.compile(r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com")
_POSTING_PATHS = {
    "greenhouse": re.compile(r"/[a-zA-Z0-9_-]+/jobs/[0-9]+"),
    "lever": re.compile(r"/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_-]+"),
    "ashby": re.compile(r"/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_-]+"),
    "workday": re.compile(r"/[a-zA-Z0-9_-]+/job/[^/]+(?:/[^/]+)*"),
    "smartrecruiters": _SMARTRECRUITERS_PATH,
}


def verify_destination(job, url):
    """Compare a browser URL with the selected posting. Redirect checks are offline."""
    source = job["source"] if isinstance(job, dict) else job.source
    expected_url = job["url"] if isinstance(job, dict) else job.url

    def posting_key(value):
        if re.search(r"[\\\x00-\x20\x7f]", value):
            return None
        parts = urlsplit(value)
        if parts.fragment:
            return None
        query = parse_qsl(parts.query, keep_blank_values=True)
        if source == "greenhouse" and parts.path.rstrip("/") == "/embed/job_app":
            names = [key for key, _ in query]
            if names.count("for") != 1 or names.count("token") != 1 or any(
                key not in {"for", "token", "gh_src", "source", "ref"}
                and not key.casefold().startswith("utm_")
                for key in names
            ):
                return None
        if source == "workday" and any(
            not key.casefold().startswith("utm_")
            and key.casefold() not in {"source", "ref"}
            for key, _ in query
        ):
            return None
        # Browsers resolve encoded separators and dot segments differently.
        for segment in parts.path.split("/"):
            decoded = unquote(segment)
            if decoded in {".", ".."} or re.search(r"[/\\%\x00-\x1f\x7f]", decoded):
                return None
        normalized = urlsplit(canonical_url(value))
        host = normalized.hostname
        known_host = {
            "greenhouse": host in _GREENHOUSE_HOSTS,
            "lever": host in _LEVER_HOSTS,
            "ashby": host == "jobs.ashbyhq.com",
            "workday": bool(_WORKDAY_HOST.fullmatch(host)),
            "smartrecruiters": host == _SMARTRECRUITERS_HOST,
        }.get(source, False)
        if not known_host or not _POSTING_PATHS[source].fullmatch(normalized.path):
            return None
        # Tracking aliases are removed by canonical_url. Remaining parameters may change routing.
        return normalized if not normalized.query else None

    try:
        expected = posting_key(expected_url)
        candidate = posting_key(url)
    except (ValueError, TypeError):
        expected = candidate = None
    if expected is not None and candidate == expected:
        return {"status": "verified", "reason": "The ATS destination matches the selected posting."}
    return {
        "status": "needs_user_check",
        "reason": "The destination could not be verified for the selected ATS posting.",
    }
