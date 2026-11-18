"""Find posting keywords and define the exact wording changes the checker allows."""

import re

from jobhunt.rank import _discard_instructions

# These parenthetical expansions preserve the original fact and its context.
ALIASES = {
    "PostgreSQL": "Postgres",
    "JavaScript": "JS",
    "TypeScript": "TS",
    "Amazon Web Services": "AWS",
    "Google Cloud Platform": "GCP",
    "continuous integration": "CI",
    "application programming interfaces": "APIs",
}
VERBS = {
    "Built": "Developed",
    "Developed": "Built",
    "Created": "Built",
    "Implemented": "Built",
}
GLOSSARY = (
    "Python", "SQL", "JavaScript", "TypeScript", "Java", "Kotlin", "Swift", "Rust", "Go",
    "C++", "C#", ".NET", "React", "Vue", "Angular", "Node.js", "Django", "Flask", "FastAPI",
    "PostgreSQL", "Postgres", "MySQL", "SQLite", "MongoDB", "Redis", "Snowflake", "BigQuery",
    "Docker", "Kubernetes", "Terraform", "Git", "GitHub Actions", "Linux", "AWS",
    "Amazon Web Services", "Azure", "Google Cloud Platform", "GCP", "REST", "GraphQL",
    "continuous integration", "continuous delivery", "CI", "CI/CD", "unit testing",
    "integration testing", "distributed systems", "data pipelines", "machine learning",
    "statistics", "accessibility", "technical writing", "agile", "Tableau", "Power BI",
)
CUE = re.compile(
    r"\b(?:experience\s+(?:with|in|using)|proficien(?:t|cy)\s+(?:with|in)|"
    r"knowledge\s+of|familiarity\s+with|skills\s+(?:in|include))\s+([^\n;]+)",
    re.I,
)
LIST_SPLIT = re.compile(r",|\||\s+(?:and/or|and|or)\s+", re.I)


def _pattern(term):
    return r"(?<!\w)" + re.escape(term) + r"(?!\w)"


def contains(text, term):
    flags = 0 if term in {"Go", "R", "C", "JS", "TS", "CI"} else re.I
    return bool(re.search(_pattern(term), text, flags))


def posting_keywords(job):
    title, bad_title = _discard_instructions(job.title)
    description, bad_description = _discard_instructions(job.description)
    text = f"{title}\n{description}"
    candidates = [term for term in GLOSSARY if contains(text, term)]
    for match in CUE.finditer(text):
        sentence = re.split(r"[.!?](?:\s|$)", match[1], maxsplit=1)[0]
        for term in LIST_SPLIT.split(sentence):
            term = term.strip(" \t.:").removeprefix("and ").removeprefix("or ")
            if re.fullmatch(r"[\w.+#/-]+(?: [\w.+#/-]+){0,4}", term):
                candidates.append(term)
    unique = {}
    for term in candidates:
        unique.setdefault(term.casefold(), term)
    return list(unique.values()), bad_title or bad_description


def wording_options(original, keywords):
    """Return text with only exact, reviewed synonyms and keyword expansions."""
    expanded = original
    for wording, alias in ALIASES.items():
        if not contains(expanded, alias) and any(term.casefold() == alias.casefold() for term in keywords):
            expanded = re.sub(_pattern(wording), lambda match: f"{match[0]} ({alias})", expanded, count=1)
    rewrites = [original, expanded]
    verb, _, remainder = original.partition(" ")
    if verb in VERBS and remainder:
        rewrites += [VERBS[verb] + option[len(verb):] for option in rewrites]
    return list(dict.fromkeys(rewrites))
