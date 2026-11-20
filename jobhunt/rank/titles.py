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
}
_WORDS = re.compile(r"\w+")
_ALIAS = re.compile(r"\b(?:" + "|".join(_EQUIVALENTS) + r")\b")
_LEVEL_WORDS = {
    "intern": "intern",
    "internship": "intern",
    "coop": "co-op",
    "co op": "co-op",
    "new graduate": "new grad",
    "new grad": "new grad",
    "entry level": "new grad",
    "junior": "new grad",
    "early career": "new grad",
    "early careers": "new grad",
    "experienced": "experienced",
    "mid level": "mid level",
    "mid career": "mid level",
    "senior": "senior",
}
_LEVEL_WORD = re.compile(r"\b(?:" + "|".join(_LEVEL_WORDS) + r")\b")
_ROLE_FAMILIES = {
    "software": re.compile(r"\b(?:software|(?:full stack|front end|back end|web|mobile) (?:engineer|developer))\b"),
    "data": re.compile(r"\b(?:data|analyst engineer)\b"),
    "ML/AI": re.compile(r"\b(?:ml|ai)\b"),
    "analytics": re.compile(r"\banalyst\b"),
}


def _words(text):
    return " ".join(_WORDS.findall(text.casefold()))


def canonical_level(level):
    words = _words(level)
    return _LEVEL_WORDS.get(words, level.casefold())


def normalize_title_preferences(preferences):
    """Move standalone level keywords to levels, retaining role phrases."""
    keywords = []
    moved = []
    levels = list(preferences.get("levels") or [])
    seen = {canonical_level(level) for level in levels}
    for phrase in preferences.get("title_keywords") or []:
        level = _LEVEL_WORDS.get(_words(phrase))
        if level is None:
            keywords.append(phrase)
            continue
        moved.append(phrase)
        if level not in seen:
            levels.append(level)
            seen.add(level)
    if not moved:
        return preferences, moved
    return {**preferences, "title_keywords": keywords, "levels": levels}, moved


def _normalize(text):
    phrase = " ".join(_LEVEL_WORD.sub(" ", _words(text)).split())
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
