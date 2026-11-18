"""Turn-by-turn profile setup for a local MCP session."""

from copy import deepcopy

from jobhunt.profile import EXAMPLE_PROFILE, load_profile, validate_profile


QUESTIONS = (
    ("identity.name", "What full name should applications use?"),
    ("identity.email", "What email address should applications use?"),
    ("identity.phone", "What phone number should applications use?"),
    ("identity.location", "What city and region should applications use?"),
    ("preferences.title_keywords", "What job titles or keywords should we look for? Separate them with commas."),
    ("preferences.levels", "What level are you looking for? Choose intern, new grad, or experienced."),
    ("preferences.locations", "Where would you work? Separate places with commas and include Remote if you want it."),
    ("education.school", "What school should your profile list?"),
    ("education.degree_in_progress", "What degree are you working toward?"),
    ("education.major", "What is your field of study?"),
    ("education.end", "When do you expect to graduate? Use YYYY-MM, such as 2028-05."),
    ("education.gpa", "Optional: what is your GPA on a 0–4 scale? Skip if you prefer."),
    ("eeo.gender", "Optional: what gender answer, if any, should jobhunt use when the form offers a match?"),
    ("eeo.race_ethnicity", "Optional: what race or ethnicity answer, if any, should jobhunt use when the form offers a match?"),
    ("eeo.veteran_status", "Optional: what veteran status, if any, should jobhunt use when the form offers a match?"),
    ("eeo.disability_status", "Optional: what disability status, if any, should jobhunt use when the form offers a match?"),
    ("resume.pdf", "Where is your resume PDF? Give its file path, or skip."),
    ("resume.source", "Where is your resume Markdown file for tailoring? Give its file path, or skip to use resume.md in the jobhunt folder."),
)


def _parse_answer(field, answer):
    value = answer.strip()
    if field in {"preferences.title_keywords", "preferences.locations"}:
        return [item.strip() for item in value.split(",") if item.strip()]
    if field == "preferences.levels":
        if value.casefold() not in {"intern", "new grad", "experienced"}:
            raise ValueError("Choose intern, new grad, or experienced.")
        return [value.casefold()]
    if field == "education.gpa":
        try:
            return float(value)
        except ValueError:
            raise ValueError("Enter a number on a 0–4 scale, or skip.") from None
    return value


class ProfileSetup:
    def __init__(self, app):
        self.app = app
        self.draft = None
        self.original = None
        self.index = 0
        self.questions = tuple(
            entry for entry in QUESTIONS if not (entry[0] == "resume.pdf" and app.resume_override)
        )

    def start(self):
        try:
            self.original = self.app.profile_path.read_bytes()
        except FileNotFoundError:
            self.original = None
        self.draft = load_profile(EXAMPLE_PROFILE if self.original is None else self.app.profile_path)
        self.index = 0
        return {
            **self.next_question(),
            "instructions": (
                "Ask only the returned question and wait for the person before calling again. "
                "Allow 'skip' for any question and never ask for credentials or passwords. "
                "Explain that the chat provider can process chat answers. "
                "Skipping keeps any existing answer. Ask permission before saving at the end."
            ),
        }

    def next_question(self):
        if self.index == len(self.questions):
            return {"status": "confirm_save", "question": "May I save your profile on this computer?"}
        field, prompt = self.questions[self.index]
        return {"status": "question", "field": field, "question": prompt, "can_skip": True}

    def answer(self, field, answer):
        current = self.next_question()
        if field is None or field != current.get("field"):
            return current
        if answer is None or not answer.strip():
            return {**current, "fix": "Enter an answer or say skip."}
        if answer.strip().casefold() != "skip":
            section, key = field.split(".")
            draft = deepcopy(self.draft)
            try:
                value = _parse_answer(field, answer)
                if isinstance(value, list) and not value:
                    raise ValueError("Enter at least one item, or skip.")
                draft.setdefault(section, {})[key] = value
                validate_profile(draft)
            except ValueError as error:
                return {**current, "fix": str(error).replace("Invalid profile:\n" + f"profile.{field}: ", "")}
            self.draft = draft
        self.index += 1
        return self.next_question()

    def run(self, action, field, answer):
        if action == "start":
            return self.start()
        if action == "cancel":
            self.draft = self.original = None
            return {"status": "cancelled", "message": "Your draft was discarded."}
        if self.draft is None:
            return {"status": "start_required", "message": "Call setup_profile with action start."}
        if action == "answer":
            return self.answer(field, answer)
        if self.index != len(self.questions):
            return self.next_question()
        result = self.app.save_profile(self.draft, original=self.original)
        self.draft = self.original = None
        return {"status": "saved", **result, "next": "Call jobhunt doctor to check your setup."}
