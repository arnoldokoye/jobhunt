"""Parse the small Markdown source format and keep claim context immutable."""

import re
from dataclasses import dataclass, field
from datetime import date

from jobhunt.untrusted import clean_text

BULLET = re.compile(r"- \[([A-Za-z][A-Za-z0-9_-]{0,47})\]\s+(\S.*)")
LIST_ITEM = re.compile(r"(?:[-+*]|\d+[.)])\s")
EMAIL = re.compile(r"[^\s<>@]+@[^\s<>@]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<!\w)\+?[\d(][\d .()\-]{5,}\d(?!\w)")
MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
DATE = rf"(?:{MONTH}\s+)?\d{{4}}"
DATE_RANGE = rf"{DATE}\s*[-–—]\s*(?:{DATE}|Present)"
GRAD_DATE = rf"(?:Expected(?:\s+graduation)?|Graduation(?:\s+date)?|Class of)[: ]+{DATE}"
ENTRY_DATE = re.compile(rf"(?:{GRAD_DATE}|{DATE_RANGE}|{DATE})", re.I)
ENTRY_DATE_END = re.compile(
    rf"(?:(?<!,)\s+((?!Class of){GRAD_DATE}|{DATE_RANGE})|(?: {{2,}}|\t+)({GRAD_DATE}|{DATE}))$",
    re.I,
)
CITY_WORD = r"[^\W\d_]+(?:['’.-][^\W\d_]+)*\.?"
ENTRY_LOCATION = re.compile(rf"(?:{CITY_WORD}(?: +{CITY_WORD})*,\s+[A-Z]{{2}}|Remote)")
_EXPERIENCE_AND_PROJECTS = {
    "employment", "employment history", "experience", "leadership experience",
    "personal projects", "professional experience", "projects", "relevant experience",
    "research experience", "volunteer experience", "work experience", "work history",
}


@dataclass(frozen=True)
class Bullet:
    id: str
    text: str


@dataclass
class Section:
    id: str
    heading: str
    blocks: list[str | list[Bullet]] = field(default_factory=list)

    @property
    def education(self):
        return self.heading.casefold() == "education"

    @property
    def editable(self):
        return not (self.education or self.heading.casefold() == "unsorted")

    @property
    def reorderable(self):
        return self.heading.casefold() in _EXPERIENCE_AND_PROJECTS


def split_entry_date(line):
    if match := ENTRY_DATE_END.search(line):
        return line[:match.start()].rstrip(), match[1] or match[2]
    return line, ""


def education_in_progress(text):
    if re.search(r"\b(?:in progress|pursuing|degree candidate|present)\b", text, re.I):
        return True
    today = date.today()
    for match in re.finditer(rf"\b(?:({MONTH})\s+)?(\d{{4}})\b", text, re.I):
        month, year = match.groups()
        # A graduation month or year denotes completion by the end of that period.
        month_names = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        month_number = month_names.index(month[:3].lower()) + 1 if month else 12
        if (today.year, today.month) <= (int(year), month_number) <= (today.year + 10, 12):
            return True
    return False


@dataclass
class Resume:
    name: str
    contact: list[str]
    sections: list[Section]


def has_contact(lines):
    return any(
        EMAIL.search(line)
        or any(
            7 <= sum(char.isdigit() for char in match[0]) <= 15
            and not re.fullmatch(r"\d{4}(?:\s*[-.]\s*\d{2}){2}|\d{4}\s*-\s*\d{4}", match[0])
            for match in PHONE.finditer(line)
        )
        for line in lines
    )


def parse_source(text):
    if clean_text(text) != text:
        raise ValueError("Resume source contains invisible control characters")
    lines = [(count, line.rstrip()) for count, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not lines or not lines[0][1].startswith("# "):
        raise ValueError("Resume source must start with a nonempty '# Name' heading")
    resume = Resume(lines[0][1][2:].strip(), [], [])
    section = None
    headings = set()
    bullet_ids = set()
    for line_number, line in lines[1:]:
        if line.startswith("## "):
            heading = line[3:].strip()
            key = heading.casefold()
            if key in headings:
                raise ValueError(f"Duplicate resume section on line {line_number}")
            headings.add(key)
            section = Section(f"s{len(resume.sections) + 1}", heading)
            resume.sections.append(section)
        elif line.startswith("# "):
            raise ValueError(f"Unexpected top-level heading on line {line_number}")
        elif match := BULLET.fullmatch(line):
            if section is None:
                raise ValueError(f"Bullet on line {line_number} must be in a resume section")
            bullet_id, content = match.groups()
            if bullet_id in bullet_ids:
                raise ValueError(f"Duplicate resume bullet ID on line {line_number}")
            bullet_ids.add(bullet_id)
            if not section.blocks or isinstance(section.blocks[-1], str):
                section.blocks.append([])
            section.blocks[-1].append(Bullet(bullet_id, content))
        elif LIST_ITEM.match(line.lstrip()):
            raise ValueError(f"Resume bullet on line {line_number} needs a stable ID, such as [b12]")
        elif section is None:
            resume.contact.append(line.strip())
        else:
            section.blocks.append(line.strip())
    if not has_contact(resume.contact):
        raise ValueError("Resume source must include an email or phone number beneath the name")
    if not any(section.education and section.blocks for section in resume.sections):
        raise ValueError("Resume source must include a nonempty '## Education' section")
    return resume
