"""Deterministic job ranking with optional, advisory evidence review."""

import re
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from jobhunt.untrusted import clean_text, is_suspicious

from .review import build_review_prompt, run_review
from .titles import compare_titles
from .vetoes import eligibility

__all__ = ["STALE_WARNING", "build_review_prompt", "location_fit", "posting_age_info", "rank_job"]

_CO_OP = r"co[- ]?op"
_LEVELS = {
    "intern": rf"\b(?:intern(?:ship)?|{_CO_OP})\b",
    "co-op": rf"\b{_CO_OP}\b",
    "new grad": r"\b(?:entry[- ]level|junior|new grad(?:uate)?|early careers?)\b",
    "mid level": r"\bmid[- ](?:level|career)\b|\bi{2,3}\b",
    "senior": r"\b(?:senior|staff|principal|lead)\b",
}
_LEVEL_ALIASES = {"internship": "intern", "entry level": "new grad", "coop": "co-op", "co op": "co-op"}
_CLOSED = re.compile(
    r"(?:^|(?<=[.!?\n]))[ \t]*((?:we are )?no longer accepting applications|"
    r"applications are closed|(?:this |the )?(?:posting|position|job) "
    r"(?:is closed|has been filled))\b",
    re.I,
)
_NON_REMOTE = re.compile(r"\b(?:non[- ]|not\s+(?:a\s+)?|no\s+)remote\b", re.I)
_LOCATION_SUMMARY = re.compile(r"(?:\d+|multiple|various)\s+locations?", re.I)
_STALE_AFTER = timedelta(days=180)
STALE_WARNING = "possibly reposted or stale: check it is open"
DEFAULT_MIN_SCORE = 18


def ranking_profile_hash(profile):
    """Identify the ranking inputs and scoring rules used by saved results."""
    inputs = [profile.get(key) or {} for key in ("preferences", "education", "skills")]
    return sha256(json.dumps([1, *inputs], sort_keys=True).encode()).hexdigest()


def _contains(text, term):
    if not term or not term.strip():
        return False
    words = re.split(r"[-\s]+", term.casefold().strip())
    pattern = r"(?<!\w)" + r"[-\s]+".join(map(re.escape, words)) + r"(?!\w)"
    return re.search(pattern, text.casefold()) is not None


def _discard_instructions(text):
    text = clean_text(text)
    if not is_suspicious(text):
        return text, False
    parts = re.split(r"(\n|;|(?<=[.!?])\s+)", text)
    remaining = "".join(part for part in parts if not is_suspicious(part))
    # Phrases spanning a line or sentence break cannot safely be isolated.
    return ("" if is_suspicious(remaining) else remaining), True


def _level_matches(title, level):
    canonical = _LEVEL_ALIASES.get(level.casefold(), level.casefold())
    if canonical == "experienced":
        student_or_entry = any(re.search(_LEVELS[key], title, re.I) for key in ("intern", "new grad"))
        return not student_or_entry and any(
            re.search(_LEVELS[key], title, re.I) for key in ("mid level", "senior")
        )
    if canonical in _LEVELS:
        return bool(re.search(_LEVELS[canonical], title, re.I))
    return _contains(title, level)


def _location_fit(location, accepted_locations):
    remote_location = _NON_REMOTE.sub("", location)
    hits = [
        term for term in accepted_locations
        if _contains(remote_location if term.strip().casefold() == "remote" else location, term)
    ]
    observed = bool(location.strip() and not _LOCATION_SUMMARY.fullmatch(location.strip()))
    return hits, bool(accepted_locations and not hits and observed)


def location_fit(location, accepted_locations):
    """Report accepted location matches and whether a posting names only other locations."""
    sanitized, _ = _discard_instructions(location)
    return _location_fit(sanitized, accepted_locations)


def _posting_age(posted_at):
    if not posted_at:
        return None
    try:
        timestamp = datetime.fromisoformat(posted_at)
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return max(datetime.now(timezone.utc) - timestamp, timedelta())


def posting_age_info(posted_at):
    """Calculate age from the source date, when the ATS supplied one."""
    age = _posting_age(posted_at)
    return {
        "posting_age_days": age.days if age is not None else None,
        "stale": age is not None and age > _STALE_AFTER,
    }


def rank_job(job, profile, *, review=None):
    """Score a posting on a 0–100 scale. Vetoes always set the score to zero."""
    title, suspicious_title = _discard_instructions(job.title)
    location, suspicious_location = _discard_instructions(job.location)
    description, suspicious_description = _discard_instructions(job.description)
    preferences = profile.get("preferences") or {}
    education = profile.get("education") or {}
    vetoes, reasons, graduation_match, eligibility_review = eligibility(title, description, education)
    suspicious = suspicious_title or suspicious_location or suspicious_description
    warnings = ["Ignored possible instructions embedded in the posting."] if suspicious else []
    closed = _CLOSED.search(description)
    if closed:
        vetoes.append({"code": "posting_closed", "quote": closed[1]})

    score = 0
    titles = list(dict.fromkeys([
        *(preferences.get("title_keywords") or []), *(preferences.get("role_families") or []),
    ]))
    title_hits, related_families = compare_titles(title, titles)
    if title_hits:
        score += 30
        reasons.append("Matching title keywords: " + ", ".join(title_hits))
    elif related_families:
        score += 18
        reasons.append("Related title role families: " + ", ".join(related_families))
    elif not titles:
        reasons.append("unknown: set preferences.title_keywords in profile")
    else:
        reasons.append("No target role family observed in the title.")

    levels = preferences.get("levels") or []
    level_hits = [level for level in levels if _level_matches(title, level)]
    if level_hits:
        score += 25
        reasons.append("Matching role level: " + ", ".join(level_hits))
    elif not levels:
        reasons.append("unknown: set preferences.levels in profile")
    else:
        reasons.append("No target role level observed in the title.")

    locations = preferences.get("locations") or []
    location_hits, outside_locations = _location_fit(location, locations)
    if location_hits:
        score += 20
        reasons.append("Matching location: " + ", ".join(location_hits))
    elif not locations:
        reasons.append("unknown: set preferences.locations in profile")
    elif outside_locations:
        reasons.append("location outside your list")
        if preferences.get("locations_strict"):
            vetoes.append({"code": "location_outside_list", "quote": location})
    else:
        reasons.append("No location observed in the posting.")

    if graduation_match:
        score += 15
        reasons.append("Profile graduation date matches the posting's window.")
    elif not education.get("end"):
        reasons.append("unknown: set education.end in profile")
    else:
        reasons.append("No confirmed graduation window match.")

    skills = profile.get("skills") or []
    skill_hits = [skill for skill in skills if _contains(description, skill)]
    if skill_hits:
        score += min(10, 5 + len(skill_hits))
        reasons.append("Profile skills found in the description: " + ", ".join(skill_hits))
    elif not skills:
        reasons.append("unknown: set skills in profile")
    else:
        reasons.append("No profile skills observed in the description.")

    age_info = posting_age_info(job.posted_at)
    if age_info["stale"]:
        score = max(0, score - 25)
        warnings.append(STALE_WARNING)
        reasons.append("The posting's own date is more than 180 days old.")

    if vetoes:
        reasons.append("An explicit eligibility conflict or closed posting sets the score to zero.")
    result = {
        "score": 0 if vetoes else score,
        "title_match": bool(title_hits or related_families),
        "level_match": bool(level_hits),
        "vetoes": vetoes,
        "reasons": reasons,
        "warnings": warnings,
        "eligibility_review": eligibility_review,
        "suspicious": suspicious,
        "posted_at": job.posted_at,
        "first_seen": job.first_seen,
        **age_info,
    }
    if review and not vetoes:
        sanitized = replace(job, title=title, location=location, description=description)
        evidence, notice = run_review(sanitized, profile, review)
        if evidence is not None:
            result["review"] = evidence
        if notice:
            reasons.append(notice)
    return result
