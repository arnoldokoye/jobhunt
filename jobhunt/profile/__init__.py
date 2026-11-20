"""Load and validate local profile facts."""

from collections.abc import Mapping
from datetime import date
from importlib.resources import files
from pathlib import Path
import re

import yaml

EXAMPLE_PROFILE = files(__package__).joinpath("profile.example.yaml")


class _ProfileLoader(yaml.SafeLoader):
    # Preserve ISO dates as the text used by the schema and the answer planner.
    yaml_implicit_resolvers = {
        character: [(tag, regex) for tag, regex in resolvers if tag != "tag:yaml.org,2002:timestamp"]
        for character, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def construct_mapping(self, node, deep=False):
        # PyYAML treats plain NO as false even when used as Norway's country key.
        self.flatten_mapping(node)
        for index, (key, value) in enumerate(node.value):
            if key.tag == "tag:yaml.org,2002:bool" and key.value == "NO":
                node.value[index] = (yaml.ScalarNode("tag:yaml.org,2002:str", key.value), value)
        return super().construct_mapping(node, deep)


def _object(**properties):
    return {"type": "object", "properties": properties}


def _keyed(values, *, key_pattern=r".*\S.*", **properties):
    return {**_object(**properties), "values": values, "key_pattern": key_pattern}


TEXT = {"type": "string", "minLength": 1}
BOOLEAN = {"type": "boolean"}
TEXT_LIST = {"type": "array", "items": TEXT}
DATE = {"type": ["string", "integer"], "format": "profile-date"}

PROFILE_SCHEMA = _object(
    identity=_object(
        name=TEXT,
        first_name=TEXT,
        middle_name=TEXT,
        last_name=TEXT,
        email={"type": "string", "pattern": r"[^\s@]+@[^\s@]+\.[^\s@]+"},
        phone=TEXT,
        location=TEXT,
        city=TEXT,
        state=TEXT,
        country=TEXT,
        postal_code=TEXT,
    ),
    links=_object(linkedin=TEXT, github=TEXT, portfolio=TEXT, website=TEXT),
    education=_object(
        school=TEXT,
        degree=TEXT,
        degree_in_progress=TEXT,
        highest_degree_earned=TEXT,
        major=TEXT,
        start=DATE,
        end=DATE,
        gpa={"type": "number", "minimum": 0, "maximum": 4},
    ),
    work_authorization=_keyed(
        _object(authorized=BOOLEAN, needs_sponsorship=BOOLEAN),
        key_pattern=r"[A-Z]{2}",
        authorized=BOOLEAN,
        needs_sponsorship=BOOLEAN,
    ),
    eeo=_object(
        gender=TEXT,
        race=TEXT,
        ethnicity=TEXT,
        race_ethnicity=TEXT,
        hispanic_latino={"type": ["boolean", "string"], "minLength": 1},
        veteran_status=TEXT,
        disability_status=TEXT,
    ),
    standing_answers=_object(
        non_compete=BOOLEAN,
        worked_here_before={**_keyed(BOOLEAN), "type": ["object", "boolean"]},
        never_worked_at_any_listed_employer=BOOLEAN,
        checkboxes=_keyed(_keyed(BOOLEAN)),
        on_site_or_hybrid=BOOLEAN,
        relocation=BOOLEAN,
        how_heard=TEXT,
        how_heard_from_source=BOOLEAN,
        sms_consent=BOOLEAN,
        salary={"type": ["number", "string"], "minLength": 1, "minimum": 0},
        salary_text=TEXT,
    ),
    never_worked_at_any_listed_employer=BOOLEAN,
    never_fill={"type": "array", "items": {**TEXT, "format": "regex"}},
    resume=_object(source=TEXT, pdf=TEXT),
    preferences=_object(
        title_keywords=TEXT_LIST, role_families=TEXT_LIST, levels=TEXT_LIST, locations=TEXT_LIST,
        locations_strict=BOOLEAN, favorite_companies=TEXT_LIST,
        min_score={"type": "integer", "minimum": 0, "maximum": 100},
        weekly_invite_cap={"type": "integer", "minimum": 0},
    ),
    skills=TEXT_LIST,
    llm_review={"type": ["string", "null"], "enum": ["claude", "codex", None]},
)

_TYPES = {
    "object": lambda item: isinstance(item, Mapping),
    "string": lambda item: isinstance(item, str),
    "integer": lambda item: type(item) is int,
    "number": lambda item: type(item) in (int, float),
    "boolean": lambda item: type(item) is bool,
    "array": lambda item: isinstance(item, list),
    "null": lambda item: item is None,
}


def _validate(value, schema, path):
    allowed = schema["type"]
    if isinstance(allowed, str):
        allowed = [allowed]
    if not any(_TYPES[kind](value) for kind in allowed):
        yield f"{path}: expected {' or '.join(allowed)}"
        return
    if "enum" in schema and value not in schema["enum"]:
        yield f"{path}: expected claude, codex, or null"
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in schema["properties"]:
                yield from _validate(item, schema["properties"][key], f"{path}.{key}")
            elif "values" in schema and isinstance(key, str) and re.fullmatch(schema["key_pattern"], key):
                yield from _validate(item, schema["values"], f"{path}.{key}")
            else:
                yield f"{path}: unknown property; check the example for valid fields"
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _validate(item, schema["items"], f"{path}[{index}]")
    elif isinstance(value, str):
        if "minLength" in schema and len(value.strip()) < schema["minLength"]:
            yield f"{path}: expected nonempty text"
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            yield f"{path}: expected an email address"
        if schema.get("format") == "regex":
            try:
                re.compile(value, re.IGNORECASE)
            except re.error:
                yield f"{path}: invalid regular expression"
    if type(value) in (int, float) and (
        not schema.get("minimum", float("-inf")) <= value <= schema.get("maximum", float("inf"))
        or value in (float("-inf"), float("inf"))
    ):
        yield f"{path}: number outside the supported range"
    if schema.get("format") == "profile-date":
        if not _valid_date(str(value)):
            yield f"{path}: expected YYYY, YYYY-MM, or YYYY-MM-DD"


def _valid_date(value):
    if not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
        return False
    parts = [int(part) for part in value.split("-")]
    try:
        date(*(parts + [1] * (3 - len(parts))))
    except ValueError:
        return False
    return True


def validate_profile(profile):
    """Raise ValueError with field paths for all profile schema violations."""
    errors = list(_validate(profile, PROFILE_SCHEMA, "profile"))
    if errors:
        raise ValueError("Invalid profile:\n" + "\n".join(errors))
    return profile


def load_profile(path, *, normalize_levels=True):
    """Read profile YAML without constructing arbitrary Python objects."""
    try:
        profile_path = path if hasattr(path, "open") else Path(path)
        with profile_path.open(encoding="utf-8") as stream:
            profile = yaml.load(stream, Loader=_ProfileLoader)
    except FileNotFoundError as exc:
        raise ValueError("Profile file is missing. Run jobhunt init to create it.") from exc
    except (yaml.YAMLError, UnicodeError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(f"Invalid profile YAML{location}") from exc
    from jobhunt.rank.titles import normalize_title_preferences

    validate_profile(profile)
    if normalize_levels and "preferences" in profile:
        profile["preferences"], _ = normalize_title_preferences(profile["preferences"])
    return profile
