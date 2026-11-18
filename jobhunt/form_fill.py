"""Fill one verified application and hand its browser back to the person."""

import json
import re
import subprocess
import sys
import time
from threading import Thread
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error, sync_playwright

from jobhunt.form_dom import body_text, describe, read_fields
from jobhunt.form_guard import FormGuard
from jobhunt.untrusted import is_suspicious


_NEXT = 'button[data-automation-id="bottom-navigation-next-button"]'
_ACTIVE_STEP = '[data-automation-id="progressBarActiveStep"]'
_NONFINAL = re.compile(
    r"my information|my experience|application questions(?: [12])?|"
    r"voluntary disclosures|self identify|personal information|experience",
    re.I,
)
_RESUME = re.compile(r"(?:upload (?:your )?)?(?:résumé|resumé|resume|cv)(?:/cv| \(pdf\))?", re.I)
_PASSWORD = 'input[type="password"]:visible'
_FIELD_TIMEOUT = 2500
_SIGN_IN_SECONDS = 300

_BANNER = """labels => {
    let box = document.getElementById('jobhunt-ask-user');
    if (!box) {
        box = document.createElement('aside');
        box.id = 'jobhunt-ask-user';
        box.setAttribute('role', 'status');
        Object.assign(box.style, {
            position: 'fixed', bottom: '12px', right: '12px', zIndex: '2147483647',
            boxSizing: 'border-box', maxWidth: 'min(560px, 90vw)', maxHeight: '40vh',
            overflow: 'auto', padding: '14px 18px', color: '#201505', background: '#fff4d8',
            border: '2px solid #a05500', borderRadius: '8px', font: '14px system-ui'
        });
        document.body.append(box);
    }
    const title = document.createElement('strong');
    title.textContent = labels.length ? 'Fields for you to review' : 'Review your application';
    const list = document.createElement('ul');
    for (const label of labels) {
        const item = document.createElement('li');
        item.textContent = label;
        list.append(item);
    }
    box.replaceChildren(title, list);
}"""

_OPTIONS = """element => {
    const root = element.getRootNode();
    const ids = (element.getAttribute('aria-controls') || element.getAttribute('aria-owns') || '')
        .split(/\\s+/).filter(Boolean);
    const list = ids.length === 1 &&
        (root.getElementById(ids[0]) || document.getElementById(ids[0]));
    return list?.matches('[role=listbox]') && list.getClientRects().length ? list.id : null;
}"""


def _origin(url):
    try:
        parts = urlsplit(url)
        return parts.scheme, parts.hostname, parts.port
    except ValueError:
        return None


def _application_url(job):
    suffix = {"lever": "/apply", "ashby": "/application", "workday": "/apply"}.get(job["source"])
    if suffix is None:
        return job["url"]
    parts = urlsplit(job["url"])
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path += suffix
    return urlunsplit(parts._replace(path=path))


def _directory(home, profile_dir):
    path = (home / Path(profile_dir).expanduser()).resolve() if profile_dir else (home / "chromium").resolve()
    if path == home or not path.is_relative_to(home):
        raise ValueError("Browser profile directory must be inside the jobhunt home.")
    return path


def _ask(row, reason):
    return {**row, "status": "ASK_USER", "reason": reason, "answer": None, "source_field": None}


def _inspect(page, check):
    frames = []
    suspicious = False
    for frame in page.frames:
        suspicious |= is_suspicious(body_text(frame))
        fields = read_fields(frame)
        if fields:
            frames.append((frame, fields))
    if any(not check(frame) for frame, _ in frames):
        return [], suspicious, "An editable form frame could not be verified."
    return frames, suspicious, None


def _owning_document(frame):
    while frame.parent_frame and frame.url in {"about:blank", "about:srcdoc"}:
        frame = frame.parent_frame
    return frame


def _form_destination_ok(field, frame):
    action = field.data["form_action"]
    return not action or _origin(action) == _origin(_owning_document(frame).url)


def _choices(field, frame, guard, check):
    element = field.element
    if not check(frame) or not guard.click(element):
        return []
    list_id = element.evaluate(_OPTIONS)
    if not list_id:
        lists = frame.get_by_role("listbox").filter(visible=True)
        if lists.count() != 1:
            return []
        # The fallback handles local Workday dropdowns whose buttons omit aria-controls.
        if element.get_attribute("data-automation-id") is None:
            return []
        options = lists.get_by_role("option")
    else:
        options = frame.locator("[id=" + json.dumps(list_id) + "]").get_by_role("option")
    records = []
    field.choices = tuple(options.element_handles())
    for index, option in enumerate(field.choices):
        if option.is_visible():
            text = " ".join((option.get_attribute("aria-label") or option.inner_text()).split())
            records.append({
                "id": str(index), "text": text, "disabled": not option.is_enabled(),
            })
    return records


def _close_choices(field):
    if field.element.is_visible():
        field.element.press("Escape", timeout=_FIELD_TIMEOUT)


def _apply(field, row, frame, guard, check, resume_path):
    element = field.element
    data, kind = field.data, field.data["type"]
    if not check(frame) or not element.evaluate("el => el.isConnected"):
        return False
    current = describe(element)
    if current["sensitive"] or current["disabled"] or current["concealed"] or any(
        current[key] != data[key] for key in ("type", "dom_id", "form_action")
    ):
        return False
    if kind == "select-one" and current["options"] != data["options"]:
        return False
    if kind == "file":
        if not _RESUME.fullmatch(current["label"].strip(" *✱✳:")):
            return False
        element.set_input_files(resume_path, timeout=_FIELD_TIMEOUT)
    elif kind == "select-one":
        element.select_option(index=int(row["option_id"]), timeout=_FIELD_TIMEOUT)
    elif kind == "combobox":
        option = field.choices[int(row["option_id"])]
        text = " ".join((option.get_attribute("aria-label") or option.inner_text()).split())
        matches = [
            choice for choice in field.choices if choice.is_visible()
            and " ".join((choice.get_attribute("aria-label") or choice.inner_text()).split()) == row["answer"]
        ]
        return text == row["answer"] and len(matches) == 1 and guard.click(option)
    elif kind == "radio":
        choice = field.choices[int(row["option_id"])]
        return guard.click(choice)
    elif kind == "checkbox":
        return element.is_checked() == row["answer"] or guard.click(element)
    else:
        element.fill(row["answer"], timeout=_FIELD_TIMEOUT)
    return True


def _step(hunt, job_id, page, frames, guard, check, dry_run):
    entries = []
    upload = None
    seen_uploads = sum(
        field.data["type"] == "file" and bool(_RESUME.fullmatch(field.label.strip(" *✱✳:")))
        for _, fields in frames for field in fields
    )
    for frame, fields in frames:
        plan = hunt.plan_answers([field.data for field in fields], job_id)
        for field, row in zip(fields, plan, strict=True):
            data, kind = field.data, field.data["type"]
            row.update(dom_id=data["dom_id"], field_type=kind, required=data["required"], applied=False)
            resume_path = None
            if data["disabled"]:
                row = _ask(row, "The control is disabled or read-only.")
            elif data["sensitive"]:
                row = _ask(row, "Credential or payment field.")
            elif not _form_destination_ok(field, frame):
                row = _ask(row, "The form action is on an unverified origin.")
            elif kind == "file" and not row["suspicious"] and seen_uploads == 1 and _RESUME.fullmatch(field.label.strip(" *✱✳:")):
                resume = hunt.get_resume_path(job_id, page.url)
                if resume["status"] == "ready":
                    resume_path = resume["path"]
                    row = {**row, "status": "filled", "answer": Path(resume_path).name,
                           "reason": "Uses the configured local résumé PDF.", "source_field": "resume.pdf"}
                else:
                    row = _ask(row, "No configured PDF was available at the verified destination.")
            elif kind == "combobox" and not dry_run and not row["suspicious"]:
                # Probe the label without selecting anything. Only open controls for a profile fact.
                probe = hunt.plan_answers([{**data, "type": "text", "role": None}], job_id)[0]
                if probe["status"] == "filled":
                    try:
                        options = _choices(field, frame, guard, check)
                        choice = hunt.plan_answers([{**data, "options": options}], job_id)[0]
                        row.update(choice)
                        if row["status"] != "filled" and check(frame):
                            _close_choices(field)
                    except Error:
                        row = _ask(row, "The choices could not be read reliably.")
            if row["status"] == "filled" and not dry_run:
                if resume_path:
                    upload = (frame, field, row, resume_path)
                else:
                    _write(field, row, frame, guard, check)
            entries.append((frame, field, row))
    if upload:
        frame, field, row, resume_path = upload
        _write(field, row, frame, guard, check, resume_path)
    return entries


def _write(field, row, frame, guard, check, resume_path=None):
    try:
        row["applied"] = _apply(field, row, frame, guard, check, resume_path)
    except (Error, IndexError):
        row["applied"] = False
    if not row["applied"]:
        row.update(_ask(row, "The control changed or could not be edited safely."))


def _highlight(page, entries, labels, check):
    for frame, field, row in entries:
        if row["status"] == "ASK_USER" and check(frame):
            label = (row["label"] or field.label)[:140] if not row["suspicious"] else "Field with untrusted instructions"
            if label not in labels:
                labels.append(label)
            for element in field.choices if field.data["type"] == "radio" and field.choices else (field.element,):
                try:
                    element.evaluate("""el => {
                        el.style.setProperty('outline', '3px solid #aa5700', 'important');
                        el.style.setProperty('outline-offset', '3px', 'important');
                        for (const label of el.labels || []) {
                            if (el.type === 'file' && !el.getClientRects().length)
                                label.style.setProperty('outline', '3px solid #aa5700', 'important');
                        }
                    }""")
                except Error:
                    pass
    if check(page.main_frame):
        page.evaluate(_BANNER, labels)


def _next_workday(page):
    progress = page.locator(_ACTIVE_STEP).filter(visible=True)
    if progress.count() != 1:
        return None
    active = " ".join(progress.inner_text(timeout=_FIELD_TIMEOUT).split())
    if not _NONFINAL.fullmatch(active):
        return None
    buttons = page.locator(_NEXT).filter(visible=True).element_handles()
    return buttons[0] if len(buttons) == 1 else None


def _step_signature(page):
    return page.url, page.locator(_ACTIVE_STEP).all_inner_texts()


def _fill_browser(hunt, job_id, job, url, context, *, dry_run, headless, observe, publish):
    report = _report()
    guard = FormGuard(context, job["source"])
    page = context.pages[0] if context.pages else context.new_page()

    def check(frame):
        if hunt.check_destination(job_id, page.url)["status"] != "verified":
            return False
        if frame.parent_frame and frame.url in {"about:blank", "about:srcdoc"}:
            return check(frame.parent_frame)
        return hunt.check_destination(job_id, frame.url)["status"] == "verified"

    def update_origin(frame):
        if frame == page.main_frame and check(frame):
            guard.allow_origin(frame.url, check=check)

    labels = []
    guard.allow_origin(url, check=check)
    page.on("framenavigated", update_origin)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=20000)
        if not headless:
            _wait_for_page(page, guard, url, check)
        if not check(page.main_frame):
            report.update(status="needs_user_check")
            report["warnings"].append("The observed browser destination needs to be verified.")
            return report
        guard.allow_origin(page.url, check=check)
        for step in range(12):
            if not check(page.main_frame):
                report.update(status="needs_user_check")
                report["warnings"].append("The destination changed during the form flow.")
                break
            if any(frame.locator(_PASSWORD).count() for frame in page.frames):
                report.update(status="needs_user_check")
                report["warnings"].append("A sign-in field is still visible. Finish authentication yourself.")
                break
            frames, suspicious, blocker = _inspect(page, check)
            if suspicious and "Untrusted instructions were found and ignored." not in report["warnings"]:
                report["warnings"].append("Untrusted instructions were found and ignored.")
            if blocker:
                report.update(status="needs_user_check")
                report["warnings"].append(blocker)
                break
            if frames:
                application_url = _owning_document(frames[0][0]).url
                if any(_origin(_owning_document(frame).url) != _origin(application_url) for frame, _ in frames):
                    report.update(status="needs_user_check")
                    report["warnings"].append("The editable frames use more than one origin.")
                    break
                guard.allow_origin(application_url, check=check)
            if observe:
                observe(page, step, "before")
            entries = _step(hunt, job_id, page, frames, guard, check, dry_run)
            if not dry_run:
                _highlight(page, entries, labels, check)
            if observe:
                observe(page, step, "after")
            report["pages"].append({"step": step, "fields": [row for _, _, row in entries]})
            if dry_run:
                report["status"] = "dry_run"
                break
            button = _next_workday(page) if job["source"] == "workday" else None
            if button is None or not check(page.main_frame):
                if not frames and step == 0:
                    report["warnings"].append("No supported application controls were found.")
                break
            before = _step_signature(page)
            if not guard.advance_page(button):
                break
            for _ in range(30):
                page.wait_for_timeout(100)
                if _step_signature(page) != before:
                    break
            else:
                report["warnings"].append("The Workday step did not change. Continue in the browser.")
                break
        else:
            report["warnings"].append("The Workday step limit was reached.")
    except Error:
        # Playwright exception messages can include raw form text or entered values.
        report.update(status="needs_user_check")
        report["warnings"].append("Chromium could not complete the verified form flow.")
    finally:
        report.update(submit_attempts_blocked=guard.submit_attempts_blocked,
                      requests_blocked=guard.requests_blocked, blocks=guard.blocks)
        if publish:
            _publish_and_wait(context, page, guard, publish, report)
    return report


def _publish_and_wait(context, page, guard, publish, report):
    finish_handoff = None
    if not page.is_closed():
        try:
            finish_handoff = _manual_handoff(context, page, guard)
        except Error:
            report["warnings"].append("The browser review controls could not be opened.")
    publish(report)
    while context.pages:
        if finish_handoff and finish_handoff():
            finish_handoff = None
        else:
            context.pages[0].wait_for_timeout(250)


def _manual_handoff(context, application, guard):
    review = context.new_page()
    requested = False

    def take_control(source):
        nonlocal requested
        if source["page"] == review and source["frame"] == review.main_frame and review.url == "about:blank":
            requested = True

    review.expose_binding("jobhuntTakeControl", take_control)
    review.set_content("""
        <!doctype html><meta charset="utf-8"><title>Jobhunt review</title>
        <main style="margin:5rem auto;max-width:32rem;font:16px/1.5 system-ui">
          <h1>Review your application</h1>
          <p>Check the application tab and complete the highlighted fields. Use this button when
             you are ready to take control of the browser yourself.</p>
          <button type="button">Take control of the application tab</button>
        </main>
        <script>
          document.querySelector('button').addEventListener('click', event => {
              if (event.isTrusted) window.jobhuntTakeControl();
          });
        </script>
    """)
    application.bring_to_front()

    def finish_handoff():
        if not requested:
            return False
        guard.handoff()
        if not application.is_closed():
            application.bring_to_front()
        if not review.is_closed():
            review.close()
        return True

    return finish_handoff


def _wait_for_page(page, guard, url, check):
    """Wait for a visible form and let the user handle supported sign-in screens."""
    start = time.monotonic()
    password = page.locator(_PASSWORD)
    while not password.count() and not read_fields(page.main_frame) and time.monotonic() - start < 8:
        page.wait_for_timeout(200)
    if not password.count() or _origin(page.url) != _origin(url):
        return
    # This branch only runs in the headed worker and issues no input to the page.
    guard.allow_origin(url)
    guard.pause_for_sign_in()
    try:
        until = time.monotonic() + _SIGN_IN_SECONDS
        while time.monotonic() < until:
            page.wait_for_timeout(250)
            if check(page.main_frame) and not password.count() and read_fields(page.main_frame):
                break
    finally:
        guard.resume()
        guard.allow_origin(None)


def _report():
    return {"status": "review", "pages": [], "warnings": [],
            "submit_attempts_blocked": 0, "requests_blocked": 0, "blocks": []}


def _run(hunt, job_id, url, profile_dir, dry_run, *, headless, observe=None, publish=None):
    job = hunt.get_job(job_id, details=False)
    url = url or _application_url(job)
    if hunt.check_destination(job_id, url)["status"] != "verified":
        report = _report()
        report.update(status="needs_user_check", warnings=["The requested ATS destination could not be verified."])
        if publish:
            publish(report)
        return report
    if not headless and job["source"] == "workday" and not job["description"]:
        job = hunt.get_job(job_id)
    hunt.profile()
    directory = _directory(hunt.home, profile_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    options = {"headless": headless, "service_workers": "block", "accept_downloads": False,
               "args": ["--disable-background-networking", "--disable-sync"]}
    if headless:
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname != "127.0.0.1":
            raise ValueError("Headless form filling is reserved for local fixtures.")
        options["proxy"] = {"server": "http://127.0.0.1:1", "bypass": "127.0.0.1"}
        options["args"].append("--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1")
        if sys.platform == "darwin":
            options["args"].extend(["--single-process", "--disable-gpu", "--in-process-gpu"])
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(directory, **options)
            try:
                report = _fill_browser(hunt, job_id, job, url, context, dry_run=dry_run,
                                       headless=headless, observe=observe, publish=publish)
            finally:
                context.close()
    except Error as exc:
        if publish and publish.sent:
            return publish.result
        raise ValueError("Chromium could not start or was closed. Run jobhunt setup-browser or ask jobhunt "
                         "to set up Chromium, and close any other jobhunt browser windows before retrying.") from exc
    return report


def fill_form(hunt, job_id, *, url=None, profile_dir=None, dry_run=False, headless=False, observe=None):
    if headless:
        return _run(hunt, job_id, url, profile_dir, dry_run, headless=True, observe=observe)
    # The worker owns the driver after JSON is returned to CLI or MCP. Closing its last tab ends it.
    args = [sys.executable, "-m", "jobhunt.form_fill", str(hunt.home), job_id, url or "",
            str(profile_dir) if profile_dir is not None else "", "1" if dry_run else "0", hunt.resume_override or ""]
    child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        with child.stdout:
            line = child.stdout.readline()
    except BaseException:
        child.terminate()
        child.wait()
        raise
    if not line:
        child.wait()
        raise ValueError("The form worker exited before returning its report.")
    result = json.loads(line)
    if "error" in result:
        child.wait()
        raise ValueError(result["error"])
    Thread(target=child.wait, daemon=True).start()
    return result


class _Publish:
    result = None

    @property
    def sent(self):
        return self.result is not None

    def __call__(self, result):
        print(json.dumps(result, ensure_ascii=False), flush=True)
        self.result = result


def _main():
    from jobhunt.service import JobHunt

    home, job_id, url, profile_dir, dry_run, resume_override = sys.argv[1:]
    publish = _Publish()
    try:
        _run(JobHunt(Path(home), resume_override), job_id, url or None, profile_dir or None, dry_run == "1",
             headless=False, publish=publish)
    except (ValueError, OSError) as exc:
        if not publish.sent:
            publish({"error": str(exc)})


if __name__ == "__main__":
    _main()
