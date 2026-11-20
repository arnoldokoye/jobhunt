"""Plan application field values from profile facts and stop at unanswered fields."""

from collections.abc import Mapping
import re
import unicodedata
from urllib.parse import urlsplit

from jobhunt.sources import plain_text
from jobhunt.untrusted import clean_text, is_suspicious

_SMS_CONSENT = "standing_answers.sms_consent"
_HOW_HEARD = "standing_answers.how_heard"
HOW_HEARD_POSTING_SOURCE = "posting.source"
_ATS_BOARDS = {
    "ashby": "Ashby", "greenhouse": "Greenhouse", "lever": "Lever",
    "smartrecruiters": "SmartRecruiters", "workday": "Workday",
}
_JOB_BOARD_OPTIONS = ("job board", "online job board", "job posting")
_ONLINE_OPTIONS = ("internet", "online", "web search", "other")
_CAREERS_OPTIONS = (
    "company website", "company careers page", "careers page", "career page", "career site", "website",
)
_AGGREGATOR_OPTIONS = {"job_board": (), "indeed": (), "glassdoor": (), "linkedin": ("linkedin",)}

# Match entire labels. A phrase within a longer question may change the meaning.
_LABELS = {
    "identity.name": r"(?:(?:candidate|applicant|your) )?(?:(?:full|legal) ){0,2}name(?: \(as it appears on (?:your )?(?:id|resume)\))?|(?:please )?list (?:your )?legal first and last name",
    "identity.first_name": r"(?:legal )?(?:first(?: \(given\))?|given) name",
    "identity.middle_name": r"(?:legal )?middle name",
    "identity.last_name": r"(?:legal )?(?:last|family|sur) ?name",
    "identity.email": r"(?:confirm (?:your )?|contact |personal )?e[ -]?mail(?: address)?",
    "identity.phone": r"(?:(?:primary|mobile|cell|contact|home) )?(?:phone|telephone)(?: number)?",
    "identity.location": r"(?:current )?location|(?:where (?:are you based|do you currently live))|city and state",
    "identity.city": r"(?:current )?city|city/town",
    "identity.state": r"(?:current )?(?:state|province|state/province|state or province)",
    "identity.country": (
        r"(?:current )?country(?: of residence)?|what country are you based in|"
        r"are you currently based in any of these countries\? please note these are the only countries where "
        r"we are accepting applications"
    ),
    "identity.postal_code": r"(?:zip|postal|zip/postal) code",
    "links.linkedin": r"linkedin(?: profile)?(?: (?:url|link))?",
    "links.github": r"github(?: profile)?(?: (?:url|link))?",
    "links.portfolio": r"(?:personal )?portfolio(?: (?:url|link|website))?",
    "links.website": r"(?:personal |other )?website(?: (?:url|link))?|personal website/portfolio",
    "education.school": r"(?:school(?: name)?|university(?: name)?|college(?: name)?|college/university|educational institution)(?: attended)?",
    "education.degree_in_progress": r"(?:current degree|degree (?:in progress|pursued|being pursued))",
    "education.highest_degree_earned": r"(?:highest )?degree (?:earned|obtained|completed)",
    "education.major": r"major|field of study|area of study",
    "education.start": r"(?:education |school |degree )start (?:date|year|month)",
    "education.end": r"(?:(?:expected|anticipated) )?graduation(?: (?:date|year|month))?(?: \(mm/yyyy\))?|education end date",
    "work_authorization.authorized": (
        r"(?:work|employment) authori[sz]ation|"
        r"are you (?:(?:currently|legally|already) )*(?:authori[sz]ed|eligible) to work"
    ),
    "work_authorization.needs_sponsorship": (
        r"(?:visa |employment )?sponsorship(?: required)?|"
        r"(?:do|will|would) you(?: now,? or (?:will you )?in the future,?)? (?:need|require) "
        r"(?:(?:company|employer|employment|immigration|visa|work visa) )*sponsorship"
        r"(?: for (?:work authori[sz]ation|employment(?: visa status)?)| to work|"
        r" to retain or extend your work authori[sz]ation)?(?: now,? or in the future)?"
        r"(?: \(e\.g\.,? h[- ]?1b visa status\))?"
    ),
    "standing_answers.on_site_or_hybrid": (
        r"(?:are|would) you (?:be )?(?:willing|able|open) to work "
        r"(?:on[ -]?site(?: or hybrid)?|hybrid|in[ -](?:the )?office|"
        r"from (?:our |the )?(?:us )?office)"
        r"(?: (?:3|three) days(?:(?: per| a| each) week|/week))?|"
        r"in[ -]office (?:3|three) days(?:(?: per| a| each) week|/week)"
    ),
    "standing_answers.relocation": (
        r"relocation|(?:are|would) you (?:be )?(?:willing|open) to relocat(?:e|ion)"
        r"(?: for this (?:role|job|position|opportunity))?"
    ),
    _HOW_HEARD: (
        r"(?:how did you (?:(?:initially|first) )?hear|where did you (?:first )?hear|"
        r"please tell us how you heard) about (?:us|this (?:role|job|position|opening|opportunity))"
    ),
    _SMS_CONSENT: (
        r"(?:application )?sms consent|"
        r"(?:(?:do you|i) (?:agree|consent|opt in) to (?:receive|receiving)|"
        r"would you like to receive) "
        r"(?:sms(?: messages)?|text messages) (?:about|regarding|related to) "
        r"(?:this|your|my) (?:job )?application"
    ),
    "standing_answers.non_compete": (
        r"are you (?:currently )?(?:bound by|subject to) (?:an? |any )?non[ -]?compete(?: agreement)?|"
        r"do you have (?:an? |any )?non[ -]?compete(?: agreement)?"
    ),
    "standing_answers.salary_text": (
        r"(?:desired |expected |target )?(?:base )?salary(?: expectations| requirement[s]?)?|"
        r"what (?:is|are) your (?:(?:desired|expected|target) )?(?:base )?(?:salary|compensation)"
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
_WORK_HISTORY = re.compile(
    r"have you (?:ever |previously )?(?:worked|been employed)"
    r"(?: (?P<here>here)| (?:at|for|with|by) (?P<company>.+?))(?: before| previously| in the past)?"
)
_COUNTRY_NAMES = {
    "united states": "US", "united states of america": "US", "u.s": "US", "u.s.a": "US", "usa": "US",
    "united kingdom": "GB", "uk": "GB", "u.k": "GB",
    "canada": "CA", "australia": "AU", "new zealand": "NZ",
    "india": "IN", "germany": "DE", "france": "FR", "ireland": "IE",
    "netherlands": "NL", "singapore": "SG", "japan": "JP", "china": "CN",
    "mexico": "MX", "brazil": "BR", "spain": "ES", "norway": "NO",
}
_COUNTRY_SUFFIX = re.compile(r"(?P<question>.+) (?:\((?P<parentheses>[^()]+)\)|(?:in|for) (?P<place>.+))", re.I)
_RELATIVE_COUNTRY = re.compile(
    r"(?P<question>.+) (?:in|for) (?:this country|(?:the )?country of employment|"
    r"the country where the job is located|the country in which the job you're applying for is located)"
)

_ATTESTATION_PATTERN = (
    r"\b(?:consent|attest(?:ation)?|certif(?:y|ication)|acknowledg(?:e|ment|ement)|i agree|"
    r"do you agree|(?:i|you) accept|terms|declar(?:e|ation)|privacy policy|"
    r"background check|drug test|criminal (?:record|conviction)|debar(?:red|ment)|"
    r"under penalty|swear|confirm that (?:you|i))\b"
)
_ESSAY_PATTERN = (
    r"\b(?:essay|cover letter|(?:tell|describe|explain|provide) (?:us|why|how|your)|"
    r"why (?:are|do|did|should|would)|(?:word|character) limit)\b"
)
_RESTRICTED = (
    (
        r"\b(?:password|passcode|pin|captcha|(?:otp|mfa|2fa)|one[ -]time (?:code|password)|"
        r"(?:verification|security|authentication) code|payment|credit card|debit card|cvv|"
        r"bank account|routing number|(?:social security|national id)(?: number)?|ssn)\b",
        "Credential, financial, or government ID field.",
    ),
    (r"\b(?:gpa|grade point average|cumulative grade)\b", "GPA requires a user answer."),
    (
        r"\b(?:signature|e[ -]?sign|sign here|sign your name|electronic sign(?:ature)?|"
        r"print your name to sign|type your (?:full )?name below)\b",
        "A signature requires the user.",
    ),
    (
        _ATTESTATION_PATTERN,
        "Attestation, legal terms, or consent requires the user.",
    ),
    (_ESSAY_PATTERN, "An essay or open-ended question requires a user answer."),
)
_CHOICES = {"select", "select-one", "dropdown", "radio", "combobox", "checkbox"}
_TEXT_TYPES = {"text", "input", "email", "tel", "phone", "url", "search", "number", "date", "month"}
_MULTI_LINE = {"textarea", "multiline", "multi-line", "long-text", "richtext", "paragraph"}
_ROLE_TYPES = {
    "textbox": _TEXT_TYPES - {"number", "search"},
    "searchbox": {"search"},
    "spinbutton": {"number"},
    "combobox": {"select", "select-one", "dropdown", "combobox"},
    "listbox": {"select", "select-one", "dropdown", "combobox"},
    "radio": {"radio"},
    "radiogroup": {"radio"},
    "checkbox": {"checkbox"},
}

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
    _SMS_CONSENT: {
        True: {"i agree", "i consent", "yes, i agree", "yes, i consent", "opt in"},
        False: {"i do not agree", "i do not consent", "no, i do not agree", "no, i do not consent", "opt out"},
    },
}


def _normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return " ".join(text.split())


def _question(label):
    question = re.sub(r"\s*\((?:required|optional|select one)\)$", "", label.strip(" *✱✳?:."), flags=re.I)
    return question.rstrip(" *✱✳?:.")


def _question_key(question):
    question = _normalized(question)
    for key, pattern in _LABEL_PATTERNS.items():
        if pattern.fullmatch(question):
            return key
    return None


def _country(text):
    location = re.sub(r"^the ", "", text.strip(" .*?: "), flags=re.I)
    if location == "UK":
        return "GB"
    if re.fullmatch(r"[A-Z]{2}", location):
        return location
    return _COUNTRY_NAMES.get(_normalized(location))


def _authorization_question(question):
    question = re.sub(r" either now or at any point in the future$", "", question, flags=re.I)
    key = _question_key(question)
    if key and key.startswith("work_authorization."):
        return key, None, False
    relative = _RELATIVE_COUNTRY.fullmatch(_normalized(question))
    if relative:
        key = _question_key(relative["question"])
        if key and key.startswith("work_authorization."):
            return key, None, False
    scoped = _COUNTRY_SUFFIX.fullmatch(question)
    if scoped:
        key = _question_key(scoped["question"])
        if key and key.startswith("work_authorization."):
            place = scoped["parentheses"] or scoped["place"]
            country = _country(place)
            unresolved = not country and _normalized(place) not in {"this country", "the country of employment", "country of employment"}
            return key, country, unresolved
    return None, None, False


def _country_context(text):
    _, qualified, _ = _authorization_question(_question(text))
    explicit = re.fullmatch(r"(?:country of (?:employment|work)|employment country)\s*:\s*(.+)", text, re.I)
    return qualified or _country(explicit[1] if explicit else text)


def _employer_entry(mapping, company):
    if not isinstance(mapping, Mapping) or not company:
        return None, None
    company = _normalized(company)
    matches = [
        (key, value) for key, value in mapping.items() if isinstance(key, str) and _normalized(key) == company
    ]
    return matches[0] if len(matches) == 1 else (None, None)


def _work_history_value(profile, company, employer):
    standing = profile.get("standing_answers", {})
    parent = "standing_answers.worked_here_before"
    if not company:
        return None, parent
    name, answer = _employer_entry(standing.get("worked_here_before"), company)
    if type(answer) is bool:
        return answer, f"{parent}.{name}"
    flag = "never_worked_at_any_listed_employer"
    if employer and _normalized(company) == _normalized(employer):
        if standing.get(flag, profile.get(flag)) is True:
            return False, f"standing_answers.{flag}" if flag in standing else flag
    return None, parent


def _choice(options, answer, key, *, phone=""):
    value = ("Yes" if answer else "No") if type(answer) is bool else str(answer)
    canonical = _normalized(value)
    accepted = {canonical}
    if key in {"education.degree_in_progress", "education.highest_degree_earned"}:
        accepted.update(next((group for group in _DEGREES if canonical in group), set()))
    if type(answer) is bool:
        accepted.update(_BOOLEAN_OPTIONS.get(key, {}).get(answer, set()))
    country = _country(value) if key == "identity.country" else None
    if country == "US" and re.match(r"^\+1(?:\D|\d{10}\b)", phone.strip()):
        accepted.add("united states +1")
    matches = [
        option for option in options
        if not option["disabled"] and (
            _normalized(option["text"]) in accepted or (country and _country(option["text"]) == country)
        )
    ]
    return matches[0] if len(matches) == 1 else None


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


def _ask(label, reason, *, suspicious=False):
    return {
        "label": label,
        "answer": None,
        "status": "ASK_USER",
        "reason": reason,
        "source_field": None,
        "suspicious": suspicious,
    }


def _filled(label, answer, source, option_id=None):
    result = {
        "label": label,
        "answer": answer,
        "status": "filled",
        "reason": "Matches a profile fact.",
        "source_field": source,
        "suspicious": False,
    }
    if option_id is not None:
        result["option_id"] = option_id
    return result


def _posting_how_heard(label, field_type, options, posting):
    source = posting["source"].casefold()
    company = _visible(posting["company"])
    ats = _ATS_BOARDS.get(source)
    if ats:
        answer = "Company careers page"
        reason = f"found through jobhunt on {company}'s {ats} careers board"
        preferences = (*_CAREERS_OPTIONS, *_JOB_BOARD_OPTIONS, *_ONLINE_OPTIONS)
        company_careers = re.compile(
            rf"{re.escape(_normalized(company))}(?:\.com)?(?:'s)? "
            r"(?:careers?(?: page| website| site)?|website|site|jobs? page)"
        )
    else:
        try:
            host = urlsplit(posting["url"]).hostname or ""
        except ValueError:
            host = ""
        linkedin = host == "linkedin.com" or host.endswith(".linkedin.com")
        if source not in _AGGREGATOR_OPTIONS and not linkedin:
            return None
        named_options = ("linkedin",) if linkedin else _AGGREGATOR_OPTIONS[source]
        answer = "Job board"
        reason = f"found through jobhunt on {'LinkedIn' if named_options else 'a job board'}"
        preferences = (*_JOB_BOARD_OPTIONS, *named_options, *_ONLINE_OPTIONS)
        company_careers = None

    if field_type not in _CHOICES:
        return {**_filled(label, answer, HOW_HEARD_POSTING_SOURCE), "reason": reason}
    ranked = []
    for option in options:
        text = _normalized(option["text"])
        if option["disabled"]:
            continue
        if company_careers and company_careers.fullmatch(text):
            ranked.append((-1, option))
        elif text in preferences:
            ranked.append((preferences.index(text), option))
    if ranked:
        best = min(rank for rank, _ in ranked)
        matches = [option for rank, option in ranked if rank == best]
        if len(matches) == 1:
            option = matches[0]
            return {**_filled(label, option["text"], HOW_HEARD_POSTING_SOURCE, option["id"]), "reason": reason}
    return _ask(label, "No unambiguous enabled option matches where jobhunt found the posting.")


def _visible(text):
    # Browser snapshots should send visible strings, but can contain serialized elements.
    if re.search(r"<[a-z][^>]*>|<!--", text, re.I):
        text = plain_text(text)
    return clean_text(text)


def _read_options(options):
    """Read option context separately from the IDs needed for a safe choice."""
    if not isinstance(options, list):
        return None, None
    seen = set()
    raw_labels, identified = [], []
    for option in options:
        if isinstance(option, str):
            raw_labels.append(option)
            continue
        if not isinstance(option, Mapping):
            return None, None
        identifier, text, disabled = option.get("id"), option.get("text"), option.get("disabled", False)
        if (
            not isinstance(identifier, str) or not identifier.strip() or identifier in seen
            or identifier != clean_text(identifier) or not isinstance(text, str) or type(disabled) is not bool
        ):
            return None, None
        seen.add(identifier)
        raw_labels.append(text)
        identified.append({"id": identifier, "text": _visible(text), "disabled": disabled})
    # Choice selection needs a representation for every option, including duplicates.
    return raw_labels, identified if len(identified) == len(options) else []


def _field_fact(label, group, help_text, profile, employer):
    question = _question(label)
    authorization_key, country, unresolved = _authorization_question(question)
    if authorization_key:
        countries = {item for item in (country, _country_context(group), _country_context(help_text)) if item}
        if unresolved or len(countries) != 1:
            return authorization_key, None, None
        jurisdiction = countries.pop()
        field = authorization_key.split(".")[1]
        authorization = profile.get("work_authorization", {}).get(jurisdiction, {})
        value = authorization.get(field) if isinstance(authorization, Mapping) else None
        return authorization_key, value if type(value) is bool else None, f"work_authorization.{jurisdiction}.{field}"

    work_history = _WORK_HISTORY.fullmatch(_normalized(question))
    if work_history:
        name = work_history["company"]
        company = name if name not in {None, "us", "this company", "this employer"} else employer
        answer, source = _work_history_value(profile, company, employer)
        return "standing_answers.worked_here_before", answer, source

    key = _question_key(question)
    if not key and _normalized(group) == "education" and _normalized(question) == "end date year":
        key = "education.end"
    if not key:
        return None, None, None
    section, field = key.split(".")
    values = profile.get(section, {})
    value = values.get(field)
    if key in {"links.website", "links.portfolio"} and not value:
        alternate = "portfolio" if field == "website" else "website"
        return key, values.get(alternate), f"links.{alternate}"
    if key in {"standing_answers.salary_text", _HOW_HEARD} and not isinstance(value, str):
        value = None
    if key in {_SMS_CONSENT, "standing_answers.on_site_or_hybrid", "standing_answers.relocation"} and type(value) is not bool:
        value = None
    return key, value, key


def _plan_checkbox(label, field_id, options, profile, employer, *, sms_question):
    standing = profile.get("standing_answers", {})
    if sms_question:
        source, answer = _SMS_CONSENT, standing.get("sms_consent")
        if type(answer) is not bool:
            return _ask(label, "The matching profile field has no standing answer.")
    else:
        company, answers = _employer_entry(standing.get("checkboxes"), employer)
        answer = answers.get(field_id) if isinstance(answers, Mapping) and isinstance(field_id, str) else None
        if type(answer) is not bool:
            return _ask(label, "Checkboxes need a standing answer for this employer and field ID.")
        source = f"standing_answers.checkboxes.{company}"
    enabled = [option for option in options if not option["disabled"]]
    if len(enabled) != 1:
        return _ask(label, "A checkbox standing answer needs exactly one enabled option ID.")
    option = enabled[0]
    if (
        sms_question and _question_key(_question(option["text"])) != _SMS_CONSENT
        and _normalized(option["text"]) not in {"yes", "on"} | _BOOLEAN_OPTIONS[_SMS_CONSENT][True]
    ):
        return _ask(label, "The enabled option does not unambiguously describe application text messages.")
    return _filled(label, answer, source, option["id"])


def _plan_field(field, profile, never_fill, employer, posting):
    if not isinstance(field, Mapping) or not isinstance(field.get("label"), str):
        return _ask("", "The field needs a text label.")
    raw_context = [field[name] if field.get(name) is not None else "" for name in ("label", "group_label", "help_text")]
    if not all(isinstance(text, str) for text in raw_context):
        return _ask(_visible(field["label"]), "The label, group label, and help text must be text.")
    label, group, help_text = map(_visible, raw_context)
    context = "\n".join((label, group, help_text))
    field_type = field.get("type", "")
    role = field.get("role")
    raw_options, options = _read_options(field.get("options", []))
    if not isinstance(field_type, str) or (role is not None and not isinstance(role, str)) or options is None:
        return _ask(label, "The form must supply a field type and valid options with distinct IDs.")
    field_type = _normalized(field_type)
    if any(is_suspicious(text) or is_suspicious(_visible(text)) for text in [*raw_context, *raw_options, context]):
        return _ask(label, "Untrusted instructions found in the form text and ignored.", suspicious=True)
    if any(pattern.search(text) for pattern in never_fill for text in (label, group, help_text)):
        return _ask(label, "Matches a never_fill pattern.")
    if field_type in _MULTI_LINE or len(label.splitlines()) > 1:
        return _ask(label, "Multiline fields require a user answer.")
    label_key = _question_key(_question(label))
    sms_question = label_key == _SMS_CONSENT
    for pattern, reason in _RESTRICTED:
        # A saved SMS preference applies only to the narrow question it names.
        # Attestations in surrounding copy still require the user.
        restricted_context = context
        if sms_question and pattern == _ATTESTATION_PATTERN:
            restricted_context = "\n".join(
                text for text in (group, help_text) if _question_key(_question(text)) != _SMS_CONSENT
            )
        elif label_key == _HOW_HEARD and pattern == _ESSAY_PATTERN:
            restricted_context = "\n".join((group, help_text))
        if re.search(pattern, _normalized(restricted_context)):
            return _ask(label, reason)
    if field_type not in _TEXT_TYPES | _CHOICES:
        return _ask(label, "The field type requires user input.")
    if role and field_type not in _ROLE_TYPES.get(_normalized(role), ()):
        return _ask(label, "The field role and type do not describe a supported input.")

    if field_type == "checkbox":
        return _plan_checkbox(label, field.get("field_id"), options, profile, employer, sms_question=sms_question)
    key, value, source = _field_fact(label, group, help_text, profile, employer)
    if not key:
        return _ask(label, "No supported profile field matches this question.")
    if not _type_matches(key, field_type):
        return _ask(label, "The field type does not match the profile fact.")
    if source is None:
        return _ask(label, "The work authorization question needs one explicit country.")
    if (
        key == _HOW_HEARD and not value and posting is not None
        and profile.get("standing_answers", {}).get("how_heard_from_source", True)
        and (field_type in _CHOICES or (field_type in {"text", "input", "search"} and not raw_options))
    ):
        derived = _posting_how_heard(label, field_type, options, posting)
        if derived is not None:
            if derived["status"] == "ASK_USER":
                derived["options"] = [_visible(text) for text in raw_options]
            return derived
    if value is None or value == "":
        return _ask(label, "The matching profile field has no standing answer.")
    if key in {"education.start", "education.end"}:
        value = _format_date(value, _normalized(label), field_type)
        if value is None:
            return _ask(label, "The profile lacks the requested date detail.")
    if field_type in _CHOICES:
        option = _choice(options, value, key, phone=profile.get("identity", {}).get("phone", ""))
        if option is None:
            return _ask(label, "No unambiguous enabled option ID matches the profile.")
        return _filled(label, option["text"], source, option["id"])
    if raw_options:
        return _ask(label, "The text field also reports options. Confirm its control type.")
    if key == "standing_answers.non_compete":
        return _ask(label, "Non-compete answers require an explicit offered choice.")
    if key == _SMS_CONSENT:
        return _ask(label, "SMS consent requires an explicit offered choice.")
    answer = ("Yes" if value else "No") if type(value) is bool else str(value)
    if (key == "identity.country" and value == "US"
            and _normalized(_question(label)) == "what country are you based in"):
        answer = "United States"
    if field_type == "number" and not re.fullmatch(r"\d+(?:\.\d+)?", answer):
        return _ask(label, "The profile answer does not fit this number field.")
    return _filled(label, answer, source)


def plan_answers(fields, profile, *, employer=None, posting=None):
    """Return one proposed answer or ASK_USER record per untrusted form field."""
    if not isinstance(fields, list):
        raise ValueError("Form fields must be a JSON list.")
    try:
        never_fill = [re.compile(pattern, re.IGNORECASE) for pattern in profile.get("never_fill", [])]
    except (TypeError, re.error) as exc:
        raise ValueError("Profile never_fill patterns must be regular expressions.") from exc
    if posting is not None and employer is None:
        employer = posting["company"]
    results = []
    for field in fields:
        result = _plan_field(field, profile, never_fill, employer, posting)
        field_id = field.get("field_id") if isinstance(field, Mapping) else None
        if field_id is not None:
            if not isinstance(field_id, str) or not field_id.strip() or field_id != clean_text(field_id):
                result = _ask(result["label"], "The form must supply a valid field ID.", suspicious=result["suspicious"])
            else:
                result["field_id"] = field_id
        results.append(result)
    return results
