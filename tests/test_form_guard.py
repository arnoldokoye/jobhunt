"""Exercise the click, DOM and transport guards on isolated local pages."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys
from threading import Thread

from playwright.sync_api import sync_playwright
import pytest

from jobhunt.form_fill import _manual_handoff
from jobhunt.form_guard import FormGuard, _ashby_public_read


_ATTEMPT_PAGE = """
<div role="tabpanel" tabindex="0">
<form id="candidate" action="/applications" method="post">
  <input aria-label="Candidate name" name="candidate" value="Jordan Rivera">
  <button id="normal" type="button" onclick="window.clicks++">Choose file</button>
  <button id="aria" aria-labelledby="aria-name" type="button" onclick="window.clicks++">Check</button>
  <span id="aria-name" hidden>RÉVISER ET SOUMETTRE</span>
  <button id="value" type="button" value="APPLY" onclick="window.clicks++">Check</button>
  <button id="final" type="submit">Continue</button>
  <button type="submit">Submit application</button>
</form>
</div>
<div id="shadow"></div>
<iframe src="/embedded"></iframe>
<script>
window.clicks = 0;
window.submits = 0;
document.addEventListener('submit', () => window.submits++, true);
const shadow = document.getElementById('shadow').attachShadow({mode: 'open'});
shadow.innerHTML = `<form action="/applications" method="post">
  <button id="shadow-final" type="submit">Continue</button></form>`;
shadow.addEventListener('submit', () => window.submits++, true);
</script>
"""
_WORKDAY_PAGE = """
<section data-automation-id="personalInformationPage">
  <h1>My Information</h1>
  <button type="button" data-automation-id="bottom-navigation-next-button" id="step">
    Save and Continue
  </button>
</section>
<section data-automation-id="reviewPage" hidden>
  <h1>Review</h1>
  <form method="post" action="/apply">
    <button type="submit" data-automation-id="bottom-navigation-next-button" id="final">Continue</button>
  </form>
</section>
<script>
  document.querySelector('#step').onclick = () => {
    document.querySelector('[data-automation-id=personalInformationPage]').hidden = true;
    document.querySelector('[data-automation-id=reviewPage]').hidden = false;
  };
</script>
"""
_AUTH_PAGE = """
<form id="auth" action="/login" method="post">
  <input type="password" aria-label="Password">
  <button id="login" type="submit">Sign in</button>
</form>
<form id="candidate" action="/applications" method="post">
  <button id="final" type="submit">Continue</button>
</form>
<script>
  window.authEvents = 0;
  window.appEvents = 0;
  document.querySelector('#auth').onsubmit = event => {
    event.preventDefault();
    window.authEvents++;
  };
  document.querySelector('#candidate').onsubmit = event => {
    event.preventDefault();
    window.appEvents++;
  };
</script>
"""


@contextmanager
def _server():
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            bodies = {
                "/embedded": '<form action="/applications" method="post"><button type="submit">Continue</button></form>',
                "/workday": _WORKDAY_PAGE,
                "/auth": _AUTH_PAGE,
            }
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(bodies.get(self.path, _ATTEMPT_PAGE).encode())

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            writes.append((self.command, self.path))
            if self.path == "/redirect/uploads":
                self.send_response(307)
                self.send_header("Location", "/applications")
            else:
                self.send_response(200)
            self.end_headers()

        do_PUT = do_POST

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", writes
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def browser():
    with sync_playwright() as engine:
        # The macOS workspace can run local browser tests without registering a
        # Mach port for a renderer subprocess.
        args = ["--single-process", "--disable-gpu", "--in-process-gpu"] if sys.platform == "darwin" else []
        instance = engine.chromium.launch(headless=True, args=args)
        try:
            yield instance
        finally:
            instance.close()


@contextmanager
def _guarded(browser, ats, url):
    context = browser.new_context(service_workers="block")
    try:
        guard = FormGuard(context, ats)
        guard.allow_origin(url)

        def only_loopback(route):
            if route.request.url.startswith("http://127.0.0.1:"):
                route.fallback()
            else:
                route.abort()

        context.route("**/*", only_loopback)
        page = context.new_page()
        page.goto(url)
        yield page, guard
    finally:
        context.close()


def test_click_and_submit_guards_cover_frames_and_shadow_roots(browser):
    with _server() as (base, writes), _guarded(browser, "greenhouse", base) as (page, guard):
        assert guard.click(page.locator("#normal").element_handle())
        assert not guard.click(page.locator("#aria").element_handle())
        assert not guard.click(page.locator("#value"))
        page.locator("#final").click()
        page.locator("#shadow-final").click()
        page.frame_locator("iframe").locator("button").click()
        page.locator("input").press("Enter")
        page.evaluate("""() => {
          const form = document.getElementById('candidate');
          form.submit();
          form.requestSubmit();
          form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
          document.querySelector('#shadow').shadowRoot.querySelector('form').dispatchEvent(
            new Event('submit', {bubbles: true, cancelable: true}));
        }""")
        assert page.evaluate("[window.clicks, window.submits]") == [1, 0]
        assert guard.submit_attempts_blocked == 10
        assert guard.requests_blocked == 0
        assert writes == []


def test_workday_advance_checks_step_and_rejects_final_continue(browser):
    with _server() as (base, writes), _guarded(browser, "workday", base + "/workday") as (page, guard):
        assert not guard.click(page.locator("#step"))
        assert guard.advance_page(page.locator("#step").element_handle())
        assert page.get_by_role("heading", name="Review").is_visible()
        assert not guard.advance_page(page.locator("#final"))
        page.locator("#final").click()
        assert page.evaluate("document.querySelector('[data-automation-id=reviewPage]').hidden") is False
        assert guard.submit_attempts_blocked == 3
        assert writes == []


@pytest.mark.parametrize(("ats", "endpoint"), [
    ("greenhouse", "/v1/boards/example/jobs/123/applications"),
    ("lever", "/example/posting/apply"),
    ("ashby", "/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction"),
    ("ashby", "/submitApplication"),
    ("workday", "/job/posting/apply"),
    ("workday", "/candidate/submit"),
    ("smartrecruiters", "/api/applications"),
])
def test_known_application_endpoints_block_post_and_put(browser, ats, endpoint):
    with _server() as (base, writes), _guarded(browser, ats, base) as (page, guard):
        for method in ("POST", "PUT"):
            result = page.evaluate("""async ([endpoint, method]) =>
              fetch(endpoint, {method, body: '{}'}).then(() => true, () => false)
            """, [endpoint, method])
            assert result is False
        assert guard.requests_blocked == 2
        assert [event["reason"] for event in guard.blocks] == ["application endpoint"] * 2
        assert writes == []


def test_only_verified_file_staging_writes_allowed_without_redirects(browser):
    with _server() as (base, writes), _server() as (other, other_writes), _guarded(browser, "greenhouse", base) as (page, guard):
        result = page.evaluate("""async other => {
          const post = (url, body) => fetch(url, {method: 'POST', body}).then(response => response.ok, () => false);
          const resume = new FormData();
          resume.append('file', new Blob(['Demo resume'], {type: 'application/pdf'}), 'resume.pdf');
          return [await post('/uploads', resume), await post('/uploads', '{}'),
            await post('/applications/uploads', resume), await post(other + '/uploads', resume),
            await post('/unrecognized-action', '{}'),
            await post('/redirect/uploads', resume)];
        }""", other)
        assert result == [True, False, False, False, False, False]
        assert writes == [("POST", "/uploads"), ("POST", "/redirect/uploads")]
        assert other_writes == []
        assert guard.requests_blocked == 5
        assert [event["reason"] for event in guard.blocks] == [
            "write outside the staging and metadata allowlist",
            "application endpoint", "write outside the verified origin",
            "write outside the staging and metadata allowlist", "write-preserving redirect",
        ]


def test_sign_in_pause_is_scoped_to_trusted_password_form_events(browser):
    with _server() as (base, writes), _guarded(browser, "greenhouse", base + "/auth") as (page, guard):
        guard.pause_for_sign_in()
        assert not guard.click(page.locator("#login"))
        page.evaluate("document.getElementById('login').click()")
        page.locator("#login").click()
        page.locator("#final").click()
        assert page.evaluate("[window.authEvents, window.appEvents]") == [1, 0]
        guard.resume()
        page.locator("#login").click()
        assert page.evaluate("[window.authEvents, window.appEvents]") == [1, 0]
        assert writes == []


def test_ashby_rejects_mutations_borrowing_read_operation_names():
    assert not _ashby_public_read("op=ApiJobPosting", {
        "operationName": "ApiJobPosting",
        "query": "mutation ApiJobPosting { submitApplication }",
    })
    assert not _ashby_public_read("op=ApiJobPosting&op=ApiSubmitSingleApplicationFormAction", {})



def test_review_tab_requires_a_trusted_takeover(browser):
    with _server() as (base, writes), _guarded(browser, "greenhouse", base) as (page, guard):
        finish_handoff = _manual_handoff(page.context, page, guard)
        review, = [tab for tab in page.context.pages if tab != page]
        button = review.get_by_role("button", name="Take control of the application tab")
        button.dispatch_event("click")
        assert not review.is_closed()
        assert guard.click(page.locator("#normal"))
        assert not finish_handoff()
        button.click(timeout=3000)
        review.wait_for_timeout(50)
        assert finish_handoff()
        assert review.is_closed()
        assert not page.is_closed()
        assert not guard.click(page.locator("#normal"))
        assert writes == []
