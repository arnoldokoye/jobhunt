"""Check explicit eligibility requirements against known profile facts."""

import re
from calendar import month_name

_PREFERENCE = re.compile(
    r"\b(?:preferred|desirable|nice to have|bonus points|encouraged|a plus)\b", re.I
)
_DEGREES = (
    (1, r"\b(?:associate(?:'s)?|a\.a\.)(?!\w)"),
    (2, r"\b(?:undergraduate|bachelor(?:'s)?|b\.?s\.?c?|b\.?a\.?)(?!\w)"),
    (3, r"\b(?:master(?:'s)?|m\.?s\.?c?|m\.?b\.?a\.?)(?!\w)"),
    (4, r"\b(?:ph\.?d\.?|doctoral|doctorate)(?!\w)"),
)
_DEGREE_PATTERN = "|".join(pattern for _, pattern in _DEGREES)
_GPA_NUMBER = r"([0-4](?:\.\d+)?)(?!\d|\.\d)"
_GPA_VALUE = r"\bGPA\s*(?:of|:|is|>=|≥|at least|minimum)?\s*" + _GPA_NUMBER
_VALUE_GPA = _GPA_NUMBER + r"\s*(?:\+|or (?:above|higher)\s+)?\s*(?:cumulative\s+)?GPA\b"
_GPA_REQUIREMENTS = (
    r"\b(?:minimum|at least|requires?|must have|must maintain)\s+"
    r"(?:(?:of|an?|overall|cumulative)\s+)*(?:" + _GPA_VALUE + "|" + _VALUE_GPA + ")",
    r"(?:" + _GPA_VALUE + "|" + _VALUE_GPA + r")\s*(?:\+|(?:or (?:above|higher)|(?:is )?required|minimum)\b)",
    r"\bGPA\s*(?:>=|≥|at least|minimum(?: of)?)\s*" + _GPA_NUMBER,
    _GPA_NUMBER + r"\s*\+\s*(?:cumulative\s+)?GPA\b",
)
_MONTHS = {name.lower(): number for number, name in enumerate(month_name) if name}
_MONTHS.update({name[:3]: number for name, number in list(_MONTHS.items())})
_SEASONS = {"spring": (3, 6), "summer": (6, 9), "fall": (9, 12),
            "autumn": (9, 12), "winter": (1, 3)}
_MONTH_OR_SEASON = "|".join(_SEASONS | _MONTHS)
_DATE = re.compile(
    r"\b(?:(?P<word>" + _MONTH_OR_SEASON + r")\.?\s+)?(?P<year>20\d{2})"
    r"(?:-(?P<month>0[1-9]|1[0-2])(?:-\d{2})?)?\b",
    re.I,
)
_GRADUATION = re.compile(
    r"\bgraduat(?:e|es|ed|ing|ion)\s+"
    r"(?:(?:date|expected|is)\s+)*(?P<bound>between|from|on or after|on or before|"
    r"no earlier than|no later than|before|after|by|in)\s+",
    re.I,
)


def required_clauses(text):
    """Keep mandatory clauses and skip clearly marked preference sections."""
    preferred_section = False
    required_section = False
    for clause in re.split(r"\n|;|(?<!Ph\.D\.)(?<!PhD\.)(?<=[.!?])\s+(?=[A-Z0-9])", text):
        clause = clause.strip(" \t•-*")
        if re.match(r"^(?:preferred(?: qualifications)?|nice to have|desired)\s*(?::|$)", clause, re.I):
            preferred_section, required_section = True, False
        elif re.match(r"^(?:required qualifications|requirements|minimum qualifications)\s*(?::|$)", clause, re.I):
            preferred_section, required_section = False, True
        elif re.fullmatch(r"[\w ]{1,40}:", clause):
            preferred_section, required_section = False, False
        if clause and not preferred_section and not _PREFERENCE.search(clause):
            yield clause, required_section


def degree_level(text):
    text = text.replace("’", "'")
    return max((level for level, pattern in _DEGREES if re.search(pattern, text, re.I)), default=0)


def degree_floor(title, clauses):
    # An alternative such as "Bachelor's or Master's" is a lower floor.
    for clause, heading in [(title, False), *clauses]:
        degree_text = clause.replace("’", "'")
        if re.search(r"\b(?:not required|or equivalent|or relevant experience)\b", degree_text, re.I):
            continue
        degrees = [level for level, pattern in _DEGREES if re.search(pattern, degree_text, re.I)]
        if not degrees:
            continue
        title_track = clause == title and min(degrees) >= 3 and re.search(
            r"\b(?:intern(?:ship)?|fellow(?:ship)?)\b", title, re.I
        )
        explicit = re.search(
            r"(?:" + _DEGREE_PATTERN + r")\s+(?:(?:degree|students?|candidates?|graduates?)\s+)?"
            r"(?:is\s+)?(?:required|only)\b|"
            r"\b(?:must|required to|requires?)\s+"
            r"(?:(?:be|have|hold|possess|currently|enrolled in|pursuing|working toward[s]?)\s+)*"
            r"(?:an?\s+)?(?:" + _DEGREE_PATTERN + ")|"
            r"\bonly\s+(?:open to\s+|for\s+)?(?:" + _DEGREE_PATTERN + ")|"
            r"\b(?:pursuing|enrolled in)\s+(?:an?\s+)?(?:" + _DEGREE_PATTERN + ")",
            degree_text,
            re.I,
        )
        heading_degree = heading and re.match(
            r"(?:(?:required qualifications|requirements|minimum qualifications|education)"
            r"\s*:\s*)*(?:" + _DEGREE_PATTERN + ")", degree_text, re.I
        )
        if title_track or explicit or heading_degree:
            yield min(degrees), clause


def gpa_floor(clauses):
    for clause, heading in clauses:
        if not re.search(r"\bGPA\b", clause, re.I):
            continue
        if re.search(r"\b(?:no minimum|not required|or equivalent)\b", clause, re.I):
            continue
        # Compare only GPA floors that use, or are compatible with, a 4.0 scale.
        scale = re.search(r"(?:/|out of|on a)\s*(\d+(?:\.\d+)?)", clause, re.I)
        if scale and float(scale[1]) != 4:
            continue
        value = re.sub(r"/\s*4(?:\.0)?\b", "", clause)
        patterns = _GPA_REQUIREMENTS
        if heading:
            patterns += (_GPA_VALUE, _VALUE_GPA)
        for pattern in patterns:
            match = re.search(pattern, value, re.I)
            if match:
                floor = float(next(group for group in match.groups() if group is not None))
                if 0 <= floor <= 4:
                    yield floor, clause
                    break


def date_range(match):
    year = int(match["year"])
    if match["month"]:
        month = int(match["month"])
        return (year, month), (year, month)
    name = (match["word"] or "").lower()
    if name in _MONTHS:
        return (year, _MONTHS[name]), (year, _MONTHS[name])
    start, end = _SEASONS.get(name, (1, 12))
    return (year, start), (year, end)


def graduation_window(clauses):
    for clause, _ in clauses:
        match = _GRADUATION.search(clause)
        if not match:
            continue
        dates = list(_DATE.finditer(clause, match.end()))
        if not dates or dates[0].start() != match.end():
            continue
        tail = clause[dates[-1].end():]
        if re.search(r"\b(?:or equivalent|also considered)\b", tail, re.I):
            continue
        bound = match["bound"].lower()
        first_low, first_high = date_range(dates[0])
        if bound in {"between", "from"} and len(dates) == 2:
            yield first_low, date_range(dates[1])[1], clause
        elif len(dates) == 1:
            if bound in {"before", "by", "on or before", "no later than"}:
                yield None, first_high, clause
            elif bound in {"on or after", "after", "no earlier than"}:
                yield first_low, None, clause
            elif bound == "in" and not re.search(r"\bor (?:later|earlier|before|after)\b", tail, re.I):
                yield first_low, first_high, clause


def eligibility(title, description, education):
    """Return vetoes, review notes, and whether a graduation rule matched."""
    clauses = list(required_clauses(description))
    vetoes = []
    notes = []
    matched_graduation = False

    degrees = list(degree_floor(title, clauses))
    if degrees:
        floor, quote = max(degrees, key=lambda requirement: requirement[0])
        candidate = degree_level(education.get("degree") or "")
        if 0 < candidate < floor:
            vetoes.append({"code": "degree_level", "quote": quote})
        elif not candidate:
            notes.append("Check the posting's degree requirement against your education.")

    gpa = education.get("gpa")
    floors = list(gpa_floor(clauses))
    if floors:
        floor, quote = max(floors, key=lambda requirement: requirement[0])
        if type(gpa) in {int, float} and 0 <= gpa < floor:
            vetoes.append({"code": "gpa_minimum", "quote": quote})
        elif gpa is None:
            notes.append("The posting has a minimum GPA. Check your GPA before applying.")

    end = _DATE.fullmatch(str(education.get("end") or ""))
    for earliest, latest, quote in graduation_window(clauses):
        if end is None:
            notes.append("The posting specifies a graduation window. Check your graduation date.")
            break
        candidate_start, candidate_end = date_range(end)
        if (earliest and candidate_end < earliest) or (latest and candidate_start > latest):
            vetoes.append({"code": "graduation_window", "quote": quote})
            break
        if (not earliest or candidate_start >= earliest) and (not latest or candidate_end <= latest):
            matched_graduation = True
    return vetoes, notes, matched_graduation
