"""Local connection exports and company matching."""

import csv
from importlib.resources import files
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit

import yaml


CONTACT_SOURCES = ("connections_export", "alumni_search", "posting", "referral", "manual")
CONTACT_FIELDS = ("school", "profile_url", "mutuals", "source", "role", "note", "source_url", "email", "connected_on")
DEFAULT_WEEKLY_INVITE_CAP = 80

_COMPANY_SUFFIXES = {"inc", "llc", "llp", "corp", "corporation", "ltd", "limited", "co", "plc"}
_EXPORT_COLUMNS = {"first name", "last name", "url", "email address", "company", "position", "connected on"}


def normalize_text(value):
    plain = unicodedata.normalize("NFKD", (value or "").casefold())
    return " ".join("".join(char for char in plain if not unicodedata.combining(char)).split())


def normalize_company(name):
    text = normalize_text(name).replace("&", " and ")
    text = re.sub(r"(?<=\w)\.(?=\w)", "", text)
    words = re.findall(r"[^\W_]+", text)
    if words and words[0] == "the":
        words.pop(0)
    while words and words[-1] in _COMPANY_SUFFIXES:
        words.pop()
    return " ".join(words)


def load_company_aliases(path):
    """Map normalized company names to the same key across overlapping alias groups."""
    source = path if path.is_file() else files("jobhunt").joinpath("data/company_aliases.yaml")
    try:
        groups = yaml.safe_load(source.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError("Invalid company_aliases.yaml. Use a mapping of company names to lists of aliases.") from exc
    if groups is None:
        return {}
    if not isinstance(groups, dict):
        raise ValueError("Company aliases must map company names to lists of aliases")
    roots = {}

    def root(name):
        while name in roots:
            name = roots[name]
        return name

    for company, aliases in groups.items():
        if not isinstance(aliases, list):
            raise ValueError("Each company alias group must be a list")
        names = [company, *aliases]
        if any(not isinstance(name, str) or not normalize_company(name) for name in names):
            raise ValueError("Company aliases must be nonempty company names")
        canonical = root(normalize_company(company))
        for alias in aliases:
            key = root(normalize_company(alias))
            if key != canonical:
                roots[key] = canonical
    return {name: root(name) for name in roots}


def company_key(company, aliases):
    name = normalize_company(company)
    return aliases.get(name, name)


def profile_key(url):
    if not url:
        return ""
    try:
        parsed = urlsplit(url if "://" in url else "https://" + url)
        host = parsed.hostname or ""
    except ValueError:
        return ""
    parts = parsed.path.strip("/").split("/")
    if (host == "linkedin.com" or host.endswith(".linkedin.com")) and len(parts) >= 2:
        if parsed.scheme in {"http", "https"} and parts[0].casefold() == "in" and parts[1]:
            return parts[1].casefold()
    return ""


def read_linkedin_connections(path):
    """Skip the export preamble and parse only recognized columns, entirely offline."""
    rows = []
    skipped = 0
    try:
        with Path(path).expanduser().open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            for row in reader:
                header = [" ".join(cell.casefold().split()) for cell in row]
                if _EXPORT_COLUMNS.intersection(header) and not header[0].startswith("notes:"):
                    break
            else:
                raise ValueError("LinkedIn Connections CSV header was not found")
            for row in reader:
                if not any(cell.strip() for cell in row):
                    continue
                values = dict(zip(header, (cell.strip() for cell in row)))
                name = " ".join(filter(None, (values.get("first name"), values.get("last name"))))
                profile_url = values.get("url") or None
                email = values.get("email address") or None
                if not (name or profile_key(profile_url) or email):
                    skipped += 1
                    continue
                rows.append({
                    "company": values.get("company", ""), "name": name, "profile_url": profile_url,
                    "email": email, "role": values.get("position") or None,
                    "connected_on": values.get("connected on") or None,
                })
    except (csv.Error, UnicodeError) as exc:
        raise ValueError("Use a valid UTF-8 LinkedIn Connections CSV export") from exc
    return rows, skipped


def contact_priority(contact, school, job_id):
    kind = contact["kind"]
    if kind == "connection":
        return 0, "Existing connection at a matching company"
    if school and normalize_text(contact["school"]) == school:
        return 1, "Shares the school in your profile"
    if kind == "manager" and contact["source"] == "posting" and contact["job_id"]:
        if job_id is None:
            return 2, "Hiring manager recorded from a posting at a matching company"
        if contact["job_id"] == job_id:
            return 2, "Hiring manager recorded from this posting"
    if kind == "engineer":
        return 3, "Engineer at a matching company"
    if kind == "recruiter":
        return 5, "Recruiter at a matching company"
    return 4, "Other contact at a matching company"
