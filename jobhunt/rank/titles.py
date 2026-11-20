"""Normalize role titles and identify related technical roles."""

import re

_EQUIVALENTS = {
    "machine learning": "ml",
    "artificial intelligence": "ai",
    "swe": "software engineer",
    "engineers": "engineer",
    "engineering": "engineer",
    "analysts": "analyst",
    "analytics": "analyst",
    "analysis": "analyst",
    "developers": "developer",
    "development": "developer",
    "scientists": "scientist",
    "science": "scientist",
    "internship": "intern",
    "co op": "coop",
}
_WORDS = re.compile(r"\w+")
_ALIAS = re.compile(r"\b(?:" + "|".join(_EQUIVALENTS) + r")\b")
_ROLE_FAMILIES = {
    "software": re.compile(r"\b(?:software|(?:full stack|front end|back end|web|mobile) (?:engineer|developer))\b"),
    "data": re.compile(r"\b(?:data|analyst engineer)\b"),
    "ML/AI": re.compile(r"\b(?:ml|ai)\b"),
    "analytics": re.compile(r"\banalyst\b"),
}


def _normalize(text):
    phrase = " ".join(_WORDS.findall(text.casefold()))
    return _ALIAS.sub(lambda match: _EQUIVALENTS[match[0]], phrase)


def compare_titles(title, keywords):
    """Return matching phrases and any families shared with the keywords."""
    title = _normalize(title)
    terms = [(keyword, _normalize(keyword)) for keyword in keywords]
    exact = [
        keyword for keyword, term in terms
        if term and f" {term} " in f" {title} "
    ]
    if exact:
        return exact, []
    target_families = {
        name for name, pattern in _ROLE_FAMILIES.items() if any(pattern.search(term) for _, term in terms)
    }
    if "data" in target_families:
        target_families.add("ML/AI")
    relatives = [
        name for name, pattern in _ROLE_FAMILIES.items()
        if name in target_families and pattern.search(title)
    ]
    return exact, relatives
