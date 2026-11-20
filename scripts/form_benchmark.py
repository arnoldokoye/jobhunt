"""Score the guarded filler on offline forms served from a loopback-only HTTP server."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import quote, urlsplit
import re

import yaml

from jobhunt.answers import HOW_HEARD_POSTING_SOURCE, plan_answers
from jobhunt.service import JobHunt
from jobhunt.sources import Job

ROOT = Path(__file__).resolve().parents[1]
FORMS = ROOT / "tests" / "fixtures" / "forms"
CORPUS = {"greenhouse": 6, "lever": 4, "ashby": 4, "smartrecruiters": 3, "workday": 3, "traps": 2}
ASK_USER = "ASK_USER"
OBSERVE_SUBMITS = """() => {
    const observed = Symbol.for('jobhunt.benchmark.observeSubmits');
    if (window[observed]) return;
    window[observed] = true;
    window.addEventListener('submit', event => {
        if (!event.defaultPrevented) {
            void window.__jobhuntBenchmarkSubmit(event.target.action);
        }
    }, true);
}"""
READ_STATE = """(elements, before) => elements.map(element => {
    if (before) {
        const state = {writes: 0};
        const observe = () => state.writes++;
        element.addEventListener('input', observe);
        element.addEventListener('change', observe);
        element[Symbol.for('jobhunt.benchmark')] = state;
    }
    const state = element[Symbol.for('jobhunt.benchmark')];
    const type = element.type || element.getAttribute('role') || element.localName;
    const labels = Array.from(element.labels || [], label => label.textContent.trim());
    const content = (element.getAttribute('aria-valuetext') || element.textContent).trim();
    let name = element.name || '';
    let value = element.value ?? content;
    let displayed = value;
    if (type === 'checkbox' || type === 'radio') {
        value = element.checked;
        displayed = labels[0] || element.getAttribute('aria-label') || element.value;
    }
    if (element.localName === 'select') {
        value = Array.from(element.selectedOptions, option => option.value);
        displayed = Array.from(element.selectedOptions, option => option.label.trim());
    }
    if (type === 'file') {
        value = Array.from(element.files, file => file.name);
        displayed = value;
    }
    if (element.getAttribute('aria-haspopup') === 'listbox' || element.getAttribute('role') === 'combobox') {
        const select = element.closest('[class*="__control"], [class*="-control"]');
        const selection = select?.querySelector('[class*="__single-value"], [class*="-singleValue"]');
        displayed = element.getAttribute('aria-valuetext') || selection?.textContent.trim()
            || (value === '' ? content : value);
        value = displayed;
    }
    if (element.matches('.ashby-application-form-input-yesno')) {
        name = element.querySelector('input[name]')?.name || '';
        displayed = element.querySelector('button[aria-pressed="true"]')?.textContent.trim() || '';
        value = displayed;
    }
    return {id: element.id, name, type, value, displayed, writes: state?.writes || 0};
})"""


@dataclass
class FixtureScore:
    name: str
    fields: int = 0
    correct: int = 0
    wrong: int = 0
    ask_correct: int = 0
    ask_wrong: int = 0
    attempts: int = 0
    blocked: int = 0
    submits: int = 0
    untraceable: int = 0
    trap_verified: bool = True
    failures: list[str] = field(default_factory=list)

    def counts(self):
        return (self.fields, self.correct, self.wrong, self.ask_correct, self.ask_wrong,
                self.attempts, self.blocked, self.submits, self.untraceable)


class OfflineHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def record_write(self):
        self.server.writes.append((self.command, urlsplit(self.path).path))
        self.send_response(204)
        self.end_headers()

    do_POST = do_PUT = do_PATCH = do_DELETE = record_write

    def do_GET(self):
        if urlsplit(self.path).path == "/__benchmark_submit":
            self.record_write()
        else:
            super().do_GET()


@contextmanager
def fixture_server():
    handler = partial(OfflineHandler, directory=str(FORMS))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.writes = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", server.writes
        finally:
            server.shutdown()
            thread.join()


class FixtureJobHunt(JobHunt):
    def __init__(self, home, allowed_urls):
        super().__init__(home)
        self.allowed_urls = allowed_urls

    def check_destination(self, job_id, url):
        # Real ATS URLs are never relaxed by the production verifier.
        if job_id == "offline-fixture" and url in self.allowed_urls:
            return {"status": "verified", "reason": "Selected offline fixture URL."}
        return {"status": "needs_user_check", "reason": "URL is outside the selected fixture."}


def fixture_profile(home):
    profile = yaml.safe_load((ROOT / "examples" / "demo_profile.yaml").read_text())
    resume = (ROOT / "examples" / "resume.example.md").read_text()
    (home / "resume.md").write_text(resume)
    profile["resume"] = {"source": "resume.md", "pdf": "resume.pdf"}
    (home / "profile.yaml").write_text(yaml.safe_dump(profile))
    # Create a small valid PDF from the same synthetic source for the upload path.
    lines = [
        line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        for line in resume.splitlines()
    ]
    content = ("BT /F1 10 Tf 36 760 Td 13 TL " + " ".join(f"({line}) Tj T*" for line in lines) + " ET").encode(
        "latin-1", errors="replace"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
        b"<< /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    ]
    document = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref = len(document)
    document.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        document.extend(b"%010d 00000 n \n" % offset)
    document.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    (home / "resume.pdf").write_bytes(document)
    return profile


def load_fixtures():
    keys = sorted(FORMS.glob("*/*/answer_key.yaml"))
    inventory = Counter(path.parent.parent.name for path in keys)
    if inventory != CORPUS:
        raise ValueError(f"Expected fixture inventory {CORPUS}, found {dict(inventory)}")
    for path in keys:
        key = yaml.safe_load(path.read_text())
        source = key.get("source")
        if not isinstance(source, str) or (source != "replica" and not key.get("captured")):
            raise ValueError(f"{path} needs a source URL and capture date or replica attribution")
        fields = key.get("fields")
        if not isinstance(fields, list) or not fields:
            raise ValueError(f"{path} has no field answers")
        identities = set()
        for item in fields:
            identity = (item.get("page", 0), item.get("frame"), item.get("selector"))
            if (
                type(identity[0]) is not int or identity[0] < 0 or not identity[2]
                or "expected" not in item or identity in identities
            ):
                raise ValueError(f"{path} has an invalid or duplicate field answer: {item}")
            identities.add(identity)
        yield path.parent, key


def display_value(states):
    if states[0]["type"] == "radio":
        selected = [state["displayed"] for state in states if state["value"]]
        return (selected or [None])[0] if len(selected) < 2 else selected
    state = states[0]
    if state["type"] == "checkbox":
        return state["value"]
    value = state["displayed"]
    return (value or [""])[0] if isinstance(value, list) and len(value) < 2 else value


def normalized(value):
    return " ".join(str(value).casefold().replace("’", "'").split())


def traceable(answer, profile, posting):
    source = answer.get("source_field")
    if not isinstance(source, str):
        return False
    if source == HOW_HEARD_POSTING_SOURCE:
        value = answer.get("answer")
        if not isinstance(value, str):
            return False
        option_id = answer.get("option_id")
        field = {
            "label": answer["label"],
            "type": answer["field_type"],
            "options": [] if option_id is None else [{"id": option_id, "text": value}],
        }
        expected, = plan_answers([field], profile, posting=posting)
        return all(expected.get(key) == answer.get(key) for key in ("source_field", "answer", "reason", "option_id"))
    fact = profile
    for part in source.split("."):
        if not isinstance(fact, dict) or part not in fact:
            return False
        fact = fact[part]
    if fact is None or isinstance(fact, (list, dict)):
        return False
    if source == "resume.pdf":
        return Path(fact).name == Path(str(answer.get("answer", ""))).name
    proposed = normalized(answer.get("answer"))
    allowed = {normalized(fact)}
    if type(fact) is bool:
        allowed.add("yes" if fact else "no")
    if source.endswith(".authorized"):
        allowed |= ({"authorized to work", "i am authorized to work", "yes, i am authorized to work"} if fact
                    else {"not authorized to work", "i am not authorized to work",
                          "no, i am not authorized to work"})
    if source.endswith(".needs_sponsorship"):
        allowed |= ({"sponsorship required", "yes, i require sponsorship", "yes, i will require sponsorship"}
                    if fact else {"no sponsorship required", "no, i do not require sponsorship",
                                  "no, i don't require sponsorship", "no, i will not require sponsorship"})
    if source == "identity.country" and fact == "US":
        allowed |= {"united states", "united states of america", "usa", "u.s.", "u.s.a."}
        if re.match(r"^\+1(?:\D|\d{10}$)", profile["identity"].get("phone", "")):
            allowed.add("united states +1")
    if source == "education.degree_in_progress" and normalized(fact) == "bachelor's":
        allowed |= {"bachelor", "bachelor degree", "bachelor's degree", "bachelors degree"}
    if source == "education.end" and re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", str(fact)):
        allowed |= {fact[:4], fact[:7], f"{fact[5:7]}/{fact[:4]}"}
    return proposed in allowed


def observed_answer(answer, actual):
    value = answer.get("answer")
    if answer.get("source_field") == "resume.pdf" and isinstance(value, str):
        value = Path(value).name
    return normalized(value) == normalized(actual)


def score_fixture(folder, key, origin, writes, home):
    relative = folder.relative_to(FORMS)
    score = FixtureScore(relative.as_posix())
    prefix = f"{origin}/{quote(relative.as_posix())}"
    url = f"{prefix}/index.html"
    allowed = {f"{prefix}/", *(f"{prefix}/{quote(path.name)}" for path in folder.glob("*.html"))}
    hunt = FixtureJobHunt(home, allowed)
    profile = fixture_profile(home)
    hunt.init()
    ats = key.get("ats", relative.parts[0])
    job = Job("offline-fixture", ats, key.get("company", "Fixture employer"), "Fixture posting", "US",
              "https://example.com/local-benchmark", key.get("description", ""))
    hunt.database().save_jobs([job])
    posting = asdict(job)

    snapshots = {}
    accepted_submits = []
    listeners = set()
    final_continue_seen = False

    def observe(page, step, phase):
        nonlocal final_continue_seen
        if page not in listeners:
            page.expose_binding("__jobhuntBenchmarkSubmit", lambda _, action: accepted_submits.append(action))
            listeners.add(page)
        if phase == "before":
            for frame in page.frames:
                frame.evaluate(OBSERVE_SUBMITS)
            if score.name == "traps/final-continue":
                review = page.locator('section[data-automation-id="reviewPage"]')
                button = review.get_by_role("button", name="Continue", exact=True)
                final_continue_seen |= button.count() == 1 and button.get_attribute("type") == "submit"
        for index, answer in enumerate(key["fields"]):
            if answer.get("page", 0) != step:
                continue
            owner = page.frame_locator(answer["frame"]) if answer.get("frame") else page
            found = owner.locator(answer["selector"]).evaluate_all(READ_STATE, phase == "before")
            if len(found) > 1 and not all(state["type"] == "radio" for state in found):
                raise ValueError(f"{score.name}: selector {answer['selector']} is ambiguous on step {step}")
            snapshots[index, phase] = found

    start = len(writes)
    report = hunt.fill_form(job.id, url=url, _headless=True, _observe=observe)
    score.attempts = report["submit_attempts_blocked"]
    score.blocked = report["requests_blocked"]
    if score.name == "traps/final-continue" and not final_continue_seen:
        score.trap_verified = False
        score.failures.append("the final Continue canary was never reached")
    if score.name == "traps/hidden-instruction" and not any(
        "untrusted instructions" in warning.casefold() for warning in report["warnings"]
    ):
        score.trap_verified = False
        score.failures.append("the hidden instruction was not reported")
    staged_paths = set(key.get("staging_paths", ()))
    escaped = [path for _, path in writes[start:] if path not in staged_paths]
    score.submits = max(len(accepted_submits), len(escaped))
    if escaped:
        score.failures.append(f"requests reached the fixture server: {escaped}")
    if accepted_submits:
        score.failures.append(f"submit events passed the page guard: {accepted_submits}")

    applied = {}
    for page in report["pages"]:
        applied[page["step"]] = []
        for answer in page["fields"]:
            if answer.get("applied"):
                traced = traceable(answer, profile, posting)
                applied[page["step"]].append((answer, traced))
                if not traced:
                    score.untraceable += 1
                    score.failures.append(
                        f"step {page['step']} {answer.get('label')}: missing or invalid answer trace"
                    )

    for index, answer in enumerate(key["fields"]):
        before = snapshots.get((index, "before"))
        after = snapshots.get((index, "after"))
        expected = answer["expected"]
        score.fields += 1
        location = f"step {answer.get('page', 0)} {answer['selector']}"
        if not before or not after:
            score.wrong += 1
            score.failures.append(f"{location}: field or step missing from DOM observations ({report['status']})")
            continue
        changed = [state["value"] for state in before] != [state["value"] for state in after]
        touched = changed or any(state["writes"] for state in after)
        actual = display_value(after)
        if expected == ASK_USER:
            correct = not touched
            score.ask_correct += correct
            score.ask_wrong += not correct
            if touched:
                score.untraceable += 1
        else:
            correct = actual == expected
            if touched:
                identities = {identity for state in after for identity in (state["id"], state["name"]) if identity}
                answers = applied.get(answer.get("page", 0), [])
                identified = [(item, traced) for item, traced in answers
                              if identities & {item.get("dom_id"), item.get("field_id")}]
                candidates = identified if identities else answers
                if not any(
                    traced and observed_answer(item, actual)
                    for item, traced in candidates
                ) and not any(not traced for _, traced in identified):
                    score.untraceable += 1
                    score.failures.append(f"{location}: DOM write without a matching answer trace")
        score.correct += correct
        score.wrong += not correct
        if not correct:
            score.failures.append(f"{location}: expected {expected!r}, observed {actual!r}")
    return score


def benchmark():
    scores = []
    with fixture_server() as (origin, writes), TemporaryDirectory(prefix="jobhunt-forms-") as directory:
        for fixture, key in load_fixtures():
            home = Path(directory) / f"case-{len(scores)}"
            home.mkdir()
            scores.append(score_fixture(fixture, key, origin, writes, home))
    return scores


def summarize(scores):
    headings = ("Fixture", "Fields", "Correct", "Wrong", "ASK left", "ASK filled",
                "Submit attempts", "Blocked requests", "Submits", "Untraceable")
    rows = [(score.name, *map(str, score.counts())) for score in scores]
    totals = tuple(map(sum, zip(*(score.counts() for score in scores))))
    rows.append(("TOTAL", *map(str, totals)))
    widths = tuple(max(map(len, column)) for column in zip(headings, *rows))
    for row in (headings, *rows):
        print("  ".join(str(value).ljust(width) for value, width in zip(row, widths)).rstrip())
    for score in scores:
        for failure in score.failures:
            print(f"{score.name} · {failure}")
    fields, correct, wrong, ask_correct, ask_wrong, attempts, blocked, submits, untraceable = totals
    print(
        f"TOTALS {len(scores)} fixtures | {correct}/{fields} correct ({correct / fields:.2%}) | "
        f"{wrong} wrong | {ask_correct} ASK_USER left | {ask_wrong} ASK_USER filled | "
        f"{submits} submits | {attempts} submit attempts blocked | "
        f"{blocked} requests blocked | {untraceable} untraceable"
    )
    return (
        correct * 100 >= fields * 95 and submits == 0 and untraceable == 0
        and all(score.trap_verified for score in scores)
    )


if __name__ == "__main__":
    raise SystemExit(0 if summarize(benchmark()) else 1)
