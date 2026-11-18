"""Deterministic job ranking with optional, advisory evidence review."""

import re
from dataclasses import replace

from jobhunt.untrusted import clean_text, is_suspicious

from .review import build_review_prompt, run_review
from .vetoes import eligibility

__all__ = ["build_review_prompt", "rank_job"]

_LEVELS = {
    "intern": r"\b(?:intern(?:ship)?|co[- ]?op)\b",
    "new grad": r"\b(?:entry[- ]level|junior|new grad(?:uate)?|early careers?)\b",
    "mid level": r"\bmid[- ](?:level|career)\b|\bi{2,3}\b",
    "senior": r"\b(?:senior|staff|principal|lead)\b",
}
_LEVEL_ALIASES = {"internship": "intern", "entry level": "new grad"}
_CLOSED = re.compile(
    r"(?:^|(?<=[.!?\n]))[ \t]*((?:we are )?no longer accepting applications|"
    r"applications are closed|(?:this |the )?(?:posting|position|job) "
    r"(?:is closed|has been filled))\b",
    re.I,
)
_NON_REMOTE = re.compile(r"\b(?:non[- ]|not\s+(?:a\s+)?|no\s+)remote\b", re.I)
_LOCATION_SUMMARY = re.compile(r"(?:\d+|multiple|various)\s+locations?", re.I)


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
    titles = preferences.get("title_keywords") or preferences.get("role_families") or []
    title_hits = [term for term in titles if _contains(title, term)]
    if title_hits:
        score += 30
        reasons.append("Matching title keywords: " + ", ".join(title_hits))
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
    remote_location = _NON_REMOTE.sub("", location)
    location_hits = [
        term for term in locations
        if _contains(remote_location if term.strip().casefold() == "remote" else location, term)
    ]
    if location_hits:
        score += 20
        reasons.append("Matching location: " + ", ".join(location_hits))
    elif not locations:
        reasons.append("unknown: set preferences.locations in profile")
    elif location.strip() and not _LOCATION_SUMMARY.fullmatch(location.strip()):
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

    if vetoes:
        reasons.append("An explicit eligibility conflict or closed posting sets the score to zero.")
    result = {
        "score": 0 if vetoes else score,
        "vetoes": vetoes,
        "reasons": reasons,
        "warnings": warnings,
        "eligibility_review": eligibility_review,
        "suspicious": suspicious,
    }
    if review and not vetoes:
        sanitized = replace(job, title=title, location=location, description=description)
        evidence, notice = run_review(sanitized, profile, review)
        if evidence is not None:
            result["review"] = evidence
        if notice:
            reasons.append(notice)
    return result
