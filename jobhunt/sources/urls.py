"""Canonical public posting links, without network redirects."""
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}
_LEVER_HOSTS = {"jobs.lever.co", "jobs.eu.lever.co"}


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
        or host == "jobs.ashbyhq.com" or host.endswith(".myworkdayjobs.com")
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
