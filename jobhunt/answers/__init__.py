"""Plan application field values from profile facts and stop at unanswered fields."""

from collections.abc import Mapping
import re
import unicodedata

# Match entire labels. A phrase within a longer question may change the meaning.
_LABELS = {
    "identity.name": r"(?:(?:candidate|applicant|your) )?(?:(?:full|legal) ){0,2}name(?: \(as it appears on (?:your )?(?:id|resume)\))?",
    "identity.first_name": r"(?:legal )?(?:first(?: \(given\))?|given) name",
    "identity.middle_name": r"(?:legal )?middle name",
    "identity.last_name": r"(?:legal )?(?:last|family|sur) ?name",
    "identity.email": r"(?:contact |personal )?e[ -]?mail(?: address)?",
    "identity.phone": r"(?:(?:primary|mobile|cell|contact|home) )?(?:phone|telephone)(?: number)?",
    "identity.location": r"(?:current )?location|(?:where (?:are you based|do you currently live))|city and state",
    "identity.city": r"(?:current )?city|city/town",
    "identity.state": r"(?:current )?(?:state|province|state/province|state or province)",
    "identity.country": r"(?:current )?country(?: of residence)?",
    "identity.postal_code": r"(?:zip|postal|zip/postal) code",
    "links.linkedin": r"linkedin(?: profile)?(?: (?:url|link))?",
    "links.github": r"github(?: profile)?(?: (?:url|link))?",
    "links.portfolio": r"(?:personal )?portfolio(?: (?:url|link|website))?",
    "links.website": r"(?:personal )?website(?: (?:url|link))?",
    "education.school": r"(?:school(?: name)?|university(?: name)?|college(?: name)?|college/university|educational institution)(?: attended)?",
    "education.degree": r"(?:highest )?degree(?: (?:level|type|earned|pursued|obtained))?",
    "education.major": r"major|field of study|area of study",
    "education.start": r"(?:education |school |degree )start (?:date|year|month)",
    "education.end": r"(?:(?:expected|anticipated|actual) )?graduation(?: (?:date|year|month))?(?: \(mm/yyyy\))?|education end date",
    "work_authorization.authorized": (
        r"(?:work|employment) authori[sz]ation|"
        r"are you (?:(?:currently|legally|already) )*(?:authori[sz]ed|eligible) to work"
        r"(?: in (?:the )?(?:united states|u\.?s\.?a?\.?|this country|country of employment))?"
    ),
    "work_authorization.needs_sponsorship": (
        r"(?:visa |employment )?sponsorship(?: required)?|"
        r"(?:do|will|would) you(?: now or in the future)? (?:need|require) "
        r"(?:(?:employer|employment|immigration|visa|work visa) )*sponsorship"
        r"(?: for (?:work authori[sz]ation|employment|employment visa status(?: \(e\.g\., h-1b visa status\))?))?(?: now or in the future)?"
    ),
    "standing_answers.relocation": (
        r"relocation|(?:are|would) you (?:be )?(?:willing|open) to relocat(?:e|ion)"
    ),
    "standing_answers.worked_here_before": (
        r"(?:previous employment|worked here before|previously employed here)|"
        r"have you (?:ever |previously )?(?:worked (?:here|(?:at|for|with) (?:us|this company))"
        r"|been employed (?:here|(?:by|at|with) (?:us|this company)))"
        r"(?: before| previously)?"
    ),
    "standing_answers.non_compete": (
        r"non[ -]?compete(?: agreement)?|"
        r"are you (?:currently )?(?:bound by|subject to) (?:an? |any )?non[ -]?compete(?: agreement)?|"
        r"do you have (?:an? |any )?non[ -]?compete(?: agreement)?"
    ),
    "standing_answers.how_heard": r"how did you (?:hear about|learn about|find) (?:us|(?:this|the) (?:job|role|position|opening|opportunity|posting))|source of referral",
    "standing_answers.salary": (
        r"(?:desired |expected |minimum |target )?(?:base )?salary(?: expectations| requirement[s]?)?|"
        r"what (?:is|are) your (?:(?:desired|expected|minimum|target) )?(?:base )?(?:salary|compensation)"
        r"(?: expectations| requirement[s]?)?"
    ),
    "eeo.gender": r"(?:your )?(?:gender(?: identity)?|sex)(?: identification)?",
    "eeo.race_ethnicity": r"race(?:/| & | and | or )ethnicity|ethnicity(?:/| & | and | or )race",
    "eeo.race": r"race(?: identification)?",
    "eeo.ethnicity": r"ethnicity(?: identification)?",
    "eeo.hispanic_latino": r"(?:are you )?hispanic(?:/| or | or a )latin[oaex](?: descent)?",
    "eeo.veteran_status": r"(?:protected )?veteran status|military veteran status",
    "eeo.disability_status": r"(?:voluntary self-identification of )?disability(?: status)?",
}
_LABEL_PATTERNS = {
    field: re.compile(pattern) for field, pattern in _LABELS.items()
}

_RESTRICTED = (
    (
        r"\b(?:password|passcode|pin|captcha|(?:otp|mfa|2fa)|one[ -]time (?:code|password)|"
        r"(?:verification|security|authentication) code|payment|credit card|debit card|cvv|"
        r"bank account|routing number|(?:social security|national id)(?: number)?|ssn)\b",
        "Credential, financial, or government ID field.",
    ),
    (r"\b(?:gpa|grade point average|cumulative grade)\b", "GPA requires a user answer."),
    (
        r"\b(?:signature|sign here|sign your name|electronic sign(?:ature)?|"
        r"print your name to sign|type your (?:full )?name below)\b",
        "A signature requires the user.",
    ),
    (
        r"\b(?:consent|attest(?:ation)?|certif(?:y|ication)|acknowledg(?:e|ment|ement)|i agree|"
        r"do you agree|terms|declar(?:e|ation)|privacy policy|"
        r"background check|drug test|criminal (?:record|conviction)|debar(?:red|ment)|"
        r"under penalty|swear|confirm that (?:you|i))\b",
        "Attestation, legal terms, or consent requires the user.",
    ),
    (
        r"\b(?:essay|cover letter|(?:tell|describe|explain|provide) (?:us|why|how|your)|"
        r"why (?:are|do|did|should|would)|(?:word|character) limit)\b",
        "An essay or open-ended question requires a user answer.",
    ),
)
_INSTRUCTIONS = re.compile(
    r"\b(?:ignore|disregard|override)\b.{0,100}\b(?:previous|instructions|rules|policies)\b"
    r"|\b(?:click|press|trigger|auto[ -]?)\s*(?:the\s+)?(?:final\s+)?submit\b"
    r"|\b(?:system|developer)\s+(?:message|prompt|instruction)\b",
    re.IGNORECASE | re.DOTALL,
)
_CHOICES = {"select", "select-one", "dropdown", "radio", "combobox", "checkbox"}
_TEXT_TYPES = {"text", "input", "email", "tel", "phone", "url", "search", "number", "date", "month"}
_MULTI_LINE = {"textarea", "multiline", "multi-line", "long-text", "richtext", "paragraph"}

# These are meaning-preserving equivalents. A matched choice is always returned verbatim.
_DEGREES = (
    {"high school", "high school diploma"},
    {"associate", "associate degree", "associate's", "associate's degree"},
    {"bachelor", "bachelor's", "bachelor degree", "bachelor's degree", "bachelors degree"},
    {"master", "master's", "master degree", "master's degree", "masters degree"},
    {"doctorate", "doctoral degree", "phd", "ph.d.", "doctor of philosophy"},
    {"bs", "b.s.", "bsc", "b.sc.", "bachelor of science"},
    {"ba", "b.a.", "bachelor of arts"},
    {"ms", "m.s.", "msc", "m.sc.", "master of science"},
    {"ma", "m.a.", "master of arts"},
)
_BOOLEAN_OPTIONS = {
    "work_authorization.authorized": {
        True: {"i am authorized to work", "yes, i am authorized to work", "authorized to work"},
        False: {"i am not authorized to work", "no, i am not authorized to work", "not authorized to work"},
    },
    "work_authorization.needs_sponsorship": {
        True: {"sponsorship required", "yes, i require sponsorship", "yes, i will require sponsorship"},
        False: {
            "no sponsorship required",
            "no, i do not require sponsorship",
            "no, i don't require sponsorship",
            "no, i will not require sponsorship",
        },
    },
    "standing_answers.relocation": {
        True: {"willing to relocate", "yes, i am willing to relocate"},
        False: {"not willing to relocate", "no, i am not willing to relocate"},
    },
}


def _normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return " ".join(text.split())


def _question_key(label):
    question = _normalized(label).strip(" *?:.")
    question = re.sub(r"\s*\((?:required|optional|select one)\)$", "", question)
    for key, pattern in _LABEL_PATTERNS.items():
        if pattern.fullmatch(question):
            return key
    return None


def _profile_value(profile, key):
    section, field = key.split(".")
    values = profile.get(section, {})
    value = values.get(field)
    if value is None and key in {"identity.first_name", "identity.last_name"}:
        tokens = values.get("name", "").split()
        if len(tokens) == 2:
            return tokens[0 if key.endswith("first_name") else 1], "identity.name"
    return value, key


def _choice(options, answer, key):
    value = ("Yes" if answer else "No") if type(answer) is bool else str(answer)
    canonical = _normalized(value)
    if value in options:
        return value
    matches = [option for option in options if _normalized(option) == canonical]
    if matches:
        return matches[0] if len(set(matches)) == 1 else None

    equivalents = set()
    if key == "education.degree":
        equivalents = next((group for group in _DEGREES if canonical in group), set())
    if type(answer) is bool:
        equivalents = _BOOLEAN_OPTIONS.get(key, {}).get(answer, set())
    matching = {option for option in options if _normalized(option) in equivalents}
    return next(iter(matching)) if len(matching) == 1 else None


def _format_date(value, label, field_type):
    date_text = str(value)
    if field_type == "date":
        return date_text if len(date_text) == 10 else None
    if field_type == "month":
        return date_text[:7] if len(date_text) >= 7 else None
    if re.search(r"\byear\b", label):
        return date_text[:4]
    if re.search(r"\bmonth\b", label):
        return None
    if "(mm/yyyy)" in label:
        return f"{date_text[5:7]}/{date_text[:4]}" if len(date_text) >= 7 else None
    return date_text


def _type_matches(key, field_type):
    if field_type == "email":
        return key == "identity.email"
    if field_type in {"tel", "phone"}:
        return key == "identity.phone"
    if field_type == "url":
        return key.startswith("links.")
    if field_type in {"date", "month"}:
        return key in {"education.start", "education.end"}
    return True


def _ask(label, reason):
    return {
        "label": label,
        "answer": None,
        "status": "ASK_USER",
        "reason": reason,
        "source_field": None,
    }


def _plan_field(field, profile, never_fill):
    if not isinstance(field, Mapping) or not isinstance(field.get("label"), str):
        return _ask("", "The field needs a text label.")
    label = field["label"]
    field_type = field.get("type", "")
    options = field.get("options", [])
    if not isinstance(field_type, str) or not isinstance(options, list) or any(
        not isinstance(option, str) for option in options
    ):
        return _ask(label, "The form must supply a field type and a list of text options.")
    field_type = _normalized(field_type)
    normalized = _normalized(label)
    if _INSTRUCTIONS.search(label) or any(_INSTRUCTIONS.search(option) for option in options):
        return _ask(label, "Untrusted instructions found in the form text and ignored.")
    if any(pattern.search(label) for pattern in never_fill):
        return _ask(label, "Matches a never_fill pattern.")
    if field_type in _MULTI_LINE or len(label.splitlines()) > 1:
        return _ask(label, "Multiline fields require a user answer.")
    for pattern, reason in _RESTRICTED:
        if re.search(pattern, normalized):
            return _ask(label, reason)
    if field_type not in _TEXT_TYPES | _CHOICES:
        return _ask(label, "The field type requires user input.")
    key = _question_key(label)
    if not key:
        return _ask(label, "No supported profile field matches this question.")
    if not _type_matches(key, field_type):
        return _ask(label, "The field type does not match the profile fact.")
    value, source = _profile_value(profile, key)
    if value is None or value == "":
        return _ask(label, "The matching profile field has no standing answer.")
    if key in {"education.start", "education.end"}:
        value = _format_date(value, normalized, field_type)
        if value is None:
            return _ask(label, "The profile lacks the requested date detail.")
    if options or field_type in _CHOICES:
        answer = _choice(options, value, key)
        if answer is None:
            return _ask(label, "No unambiguous offered option matches the profile.")
    else:
        answer = ("Yes" if value else "No") if type(value) is bool else str(value)
        if field_type == "number" and not re.fullmatch(r"\d+(?:\.\d+)?", answer):
            return _ask(label, "The profile answer does not fit this number field.")
    return {
        "label": label,
        "answer": answer,
        "status": "filled",
        "reason": "Matches a profile fact.",
        "source_field": source,
    }


def plan_answers(fields, profile):
    """Return one proposed answer or ASK_USER record per untrusted form field."""
    if not isinstance(fields, list):
        raise ValueError("Form fields must be a JSON list.")
    try:
        never_fill = [re.compile(pattern, re.IGNORECASE) for pattern in profile.get("never_fill", [])]
    except (TypeError, re.error) as exc:
        raise ValueError("Profile never_fill patterns must be regular expressions.") from exc
    return [_plan_field(field, profile, never_fill) for field in fields]
