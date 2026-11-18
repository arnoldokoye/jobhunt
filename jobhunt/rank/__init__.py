"""Deterministic job ranking with optional, advisory evidence review."""

import re

from .review import INSTRUCTION, build_review_prompt, run_review
from .vetoes import eligibility

__all__ = ["build_review_prompt", "rank_job"]

_LEVELS = {
    "internship": r"\b(?:intern(?:ship)?|co[- ]?op)\b",
    "entry level": r"\b(?:entry[- ]level|junior|new grad(?:uate)?|early careers?)\b",
    "mid level": r"\bmid[- ](?:level|career)\b",
    "senior": r"\b(?:senior|staff|principal|lead)\b",
}
_CLOSED = re.compile(
    r"(?:^|(?<=[.!?\n]))[ \t]*((?:we are )?no longer accepting applications|"
    r"applications are closed|(?:this |the )?(?:posting|position|job) "
    r"(?:is closed|has been filled))\b",
    re.I,
)


def _contains(text, term):
    if not term or not term.strip():
        return False
    words = re.split(r"[-\s]+", term.casefold().strip())
    pattern = r"(?<!\w)" + r"[-\s]+".join(map(re.escape, words)) + r"(?!\w)"
    return re.search(pattern, text.casefold()) is not None


def _discard_instructions(text):
    if not INSTRUCTION.search(text):
        return text, False
    parts = re.split(r"(\n|;|(?<=[.!?])\s+)", text)
    return "".join(part for part in parts if not INSTRUCTION.search(part)), True


def rank_job(job, profile, *, review=None):
    """Score a posting on a 0–100 scale. Vetoes always set the score to zero."""
    title, suspicious_title = _discard_instructions(job.title)
    location, suspicious_location = _discard_instructions(job.location)
    description, suspicious_description = _discard_instructions(job.description)
    preferences = profile.get("preferences") or {}
    education = profile.get("education") or {}
    vetoes, reasons, graduation_match = eligibility(title, description, education)
    if suspicious_title or suspicious_location or suspicious_description:
        reasons.append("Ignored possible instructions embedded in the posting.")
    closed = _CLOSED.search(description)
    if closed:
        vetoes.append({"code": "posting_closed", "quote": closed[1]})

    score = 0
    titles = preferences.get("title_keywords") or []
    title_hits = [term for term in titles if _contains(title, term)]
    if title_hits:
        score += 30
        reasons.append("Matching title keywords: " + ", ".join(title_hits))
    elif not titles or not title:
        score += 15

    levels = preferences.get("levels") or []
    observed_levels = [level for level, pattern in _LEVELS.items() if re.search(pattern, title, re.I)]
    level_hits = [level for level in levels if _contains(title, level) or level.casefold() in observed_levels]
    if level_hits:
        score += 25
        reasons.append("Matching role level: " + ", ".join(level_hits))
    elif not levels or not observed_levels:
        score += 12

    locations = preferences.get("locations") or []
    location_hits = [term for term in locations if _contains(location, term)]
    if location_hits:
        score += 20
        reasons.append("Matching location: " + ", ".join(location_hits))
    elif not locations or not location:
        score += 10

    score += 15 if graduation_match else 7
    if graduation_match:
        reasons.append("Profile graduation date matches the posting's window.")

    skills = profile.get("skills") or []
    skill_hits = [skill for skill in skills if _contains(description, skill)]
    if skill_hits:
        score += min(10, 5 + len(skill_hits))
        reasons.append("Profile skills found in the description: " + ", ".join(skill_hits))
    elif not skills or not description:
        score += 5

    result = {"score": 0 if vetoes else score, "vetoes": vetoes, "reasons": reasons}
    if review and not vetoes:
        evidence, notice = run_review(job, profile, review)
        if evidence is not None:
            result["review"] = evidence
        if notice:
            reasons.append(notice)
    return result
