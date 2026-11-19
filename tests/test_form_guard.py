"""Exercise the click, DOM and transport guards on isolated local pages."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys
from threading import Thread

from playwright.sync_api import sync_playwright
import pytest

from jobhunt.form_fill import _manual_handoff
from jobhunt.form_guard import FormGuard, _ashby_public_read, get_page_guard_script
from scripts.form_benchmark import fixture_server, load_fixtures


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


_APPLICATION_ENDPOINTS = [
    ("greenhouse", "/v1/boards/example/jobs/123/applications"),
    ("lever", "/example/posting/apply"),
    ("ashby", "/api/non-user-graphql?op=ApiSubmitSingleApplicationFormAction"),
    ("ashby", "/submitApplication"),
    ("workday", "/job/posting/apply"),
    ("workday", "/candidate/submit"),
    ("smartrecruiters", "/api/applications"),
]


@pytest.mark.parametrize(("ats", "endpoint"), _APPLICATION_ENDPOINTS)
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


_PAGE_FIXTURES = sorted(
    (directory.parent.name, f"/{directory.parent.name}/{directory.name}/{document.name}")
    for directory, _ in load_fixtures()
    for document in directory.glob("*.html")
)
_FIXTURE_ENDPOINTS = dict(_APPLICATION_ENDPOINTS)


_ADD_PROBE = r"""endpoint => {
  const probe = document.createElement('div');
  probe.innerHTML = `
    <form id="jobhunt-probe" method="post">
      <input name="candidate" value="Jordan Rivera">
      <button type="submit">Continue</button>
      <button type="button" value="APPLY" id="jobhunt-apply">Check</button>
      <button type="button" id="jobhunt-aria" aria-labelledby="jobhunt-label">Check</button>
      <span id="jobhunt-label" hidden>RÉVISER ET SOUMETTRE</span>
    </form>
    <div id="jobhunt-shadow"></div>`;
  probe.querySelector('form').action = endpoint;
  for (const button of probe.querySelectorAll('button[type=button]')) {
    button.onclick = () => probe.querySelector('form').submit();
  }
  probe.querySelector('#jobhunt-shadow').attachShadow({mode: 'open'}).innerHTML
    = '<form action="' + endpoint + '" method="post"><button type="submit">Continue</button></form>';
  document.body.append(probe);
}"""

_ATTEMPT_DOM = r"""() => {
  const form = document.querySelector('#jobhunt-probe');
  form.submit();
  form.requestSubmit();
  const submit = (form) => form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
  return [submit(form), submit(document.querySelector('#jobhunt-shadow').shadowRoot.querySelector('form'))];
}"""

_ATTEMPT_TRANSPORTS = r"""async endpoint => {
  const xhr = new XMLHttpRequest();
  xhr.open('POST', endpoint);
  let xhrBlocked = false;
  try { xhr.send('{}'); } catch (error) { xhrBlocked = error.name === 'SecurityError'; }
  const fetchBlocked = (request, options) => fetch(request, options).then(
    () => false, error => error.name === 'SecurityError'
  );
  return [
    await fetchBlocked(endpoint, {method: 'POST', body: '{}'}),
    await fetchBlocked(new Request(endpoint, {method: 'PUT', body: '{}'})),
    xhrBlocked,
    navigator.sendBeacon(endpoint, '{}') === false,
  ];
}"""


@pytest.mark.parametrize(("ats", "fixture"), _PAGE_FIXTURES, ids=[url for _, url in _PAGE_FIXTURES])
def test_evaluate_only_guard_replays_in_page_attacks_on_form_fixtures(browser, ats, fixture):
    endpoint = _FIXTURE_ENDPOINTS.get(ats, "/candidate/submit")
    script = get_page_guard_script(ats)
    with fixture_server() as (base, writes):
        page = browser.new_page()
        page.goto(base + fixture)
        page.evaluate(_ADD_PROBE, endpoint)
        assert page.evaluate(script) == {"active": True, "submit_attempts_blocked": 0, "requests_blocked": 0}
        assert page.evaluate(script)["submit_attempts_blocked"] == 0
        assert page.get_by_role("status").filter(has_text="jobhunt guard on: you click Submit").count() == 1
        page.locator("#jobhunt-probe button[type=submit]").click()
        page.locator("#jobhunt-apply").click()
        page.locator("#jobhunt-aria").click()
        page.locator("#jobhunt-shadow button").click()
        page.locator("#jobhunt-probe input").press("Enter")
        assert page.evaluate(_ATTEMPT_DOM) == [False, False]
        assert page.evaluate(_ATTEMPT_TRANSPORTS, endpoint) == [True] * 4
        assert page.evaluate(script) == {"active": True, "submit_attempts_blocked": 9, "requests_blocked": 4}
        assert writes == []


@pytest.mark.parametrize(("ats", "endpoint"), _APPLICATION_ENDPOINTS)
def test_evaluate_only_guard_covers_known_application_endpoints(browser, ats, endpoint):
    with _server() as (base, writes):
        page = browser.new_page()
        page.goto(base)
        script = get_page_guard_script(ats)
        page.evaluate(script)
        assert page.evaluate(_ATTEMPT_TRANSPORTS, endpoint) == [True] * 4
        assert page.evaluate(script)["requests_blocked"] == 4
        assert page.evaluate("endpoint => fetch(endpoint).then(response => response.ok)", endpoint)
        assert writes == []


def test_evaluate_only_guard_checks_ashby_graphql_bodies(browser):
    with _server() as (base, writes):
        page = browser.new_page()
        page.goto(base)
        script = get_page_guard_script()
        page.evaluate(script)
        assert page.evaluate(r"""async () => {
          const endpoint = '/api/non-user-graphql?op=ApiJobPosting';
          const body = JSON.stringify({query: 'mutation ApiJobPosting { submitApplication }'});
          const request = new Request(endpoint, {method: 'POST', body});
          const prevented = await fetch(request).then(() => false, error => error.name === 'SecurityError');
          const xhrBlocked = value => {
            const xhr = new XMLHttpRequest();
            xhr.open('POST', endpoint);
            try { xhr.send(value); } catch (error) { return error.name === 'SecurityError'; }
            return false;
          };
          const blob = new Blob([body], {type: 'application/json'});
          const blobFetchBlocked = await fetch(endpoint, {method: 'POST', body: blob})
            .then(() => false, error => error.name === 'SecurityError');
          return [prevented, xhrBlocked(body), navigator.sendBeacon(endpoint, body) === false,
            blobFetchBlocked, xhrBlocked(blob), navigator.sendBeacon(endpoint, blob) === false];
        }""") == [True] * 6
        assert page.evaluate(script)["requests_blocked"] == 6
        assert writes == []


def test_evaluate_only_guard_handoff_and_rearm_on_workday_step_change(browser):
    with fixture_server() as (base, writes):
        page = browser.new_page()
        page.goto(base + "/traps/final-continue/index.html")
        script = get_page_guard_script("workday")
        page.evaluate(script)
        takeover = page.get_by_role("button", name="Take control")
        next_step = page.get_by_role("button", name="Save and Continue")
        final_submit = page.get_by_role("button", name="Continue", exact=True)
        page.get_by_label("First Name").fill("Jordan")
        page.get_by_label("Last Name").fill("Rivera")
        page.get_by_label("Email Address").fill("jordan.rivera@example.com")
        takeover.dispatch_event("click")
        takeover.evaluate("button => button.click()")
        next_step.click()
        assert takeover.is_visible()
        assert not final_submit.is_visible()
        takeover.click()
        assert not takeover.count()
        next_step.click()
        assert final_submit.is_visible()
        assert page.evaluate(script)["submit_attempts_blocked"] == 1
        final_submit.click()
        assert page.evaluate(script)["submit_attempts_blocked"] == 2
        assert writes == []
        takeover.click()
        with page.expect_response(base + "/__benchmark_submit", timeout=3000):
            final_submit.click()
        assert writes == [("POST", "/__benchmark_submit")]


def test_evaluate_only_guard_documents_navigation_and_frame_scope(browser):
    with _server() as (base, writes):
        page = browser.new_page()
        page.goto(base)
        script = get_page_guard_script("greenhouse")
        page.evaluate(script)
        # The top document's guard cannot interpose on a frame's native form submission.
        with page.expect_response(base + "/applications", timeout=3000):
            page.frame_locator("iframe").locator("button").click()
        assert writes == [("POST", "/applications")]
        # Navigating the top document also creates a fresh JavaScript realm.
        page.goto(base + "/embedded")
        with page.expect_response(base + "/applications", timeout=3000):
            page.locator("button").click()
        assert writes == [("POST", "/applications")] * 2
        page.goto(base + "/embedded")
        page.evaluate(script)
        page.locator("button", has_text="Continue").click()
        assert page.evaluate(script)["submit_attempts_blocked"] == 1
        assert writes == [("POST", "/applications")] * 2


def test_evaluate_only_guard_documents_cached_api_redirect_and_unknown_endpoint_gaps(browser):
    with _server() as (base, writes):
        page = browser.new_page()
        page.goto(base)
        page.evaluate("window.beforeGuard = fetch.bind(window)")
        script = get_page_guard_script("greenhouse")
        page.evaluate(script)
        assert page.evaluate(r"""async () => {
          const resume = new FormData();
          resume.append('file', new Blob(['Demo resume'], {type: 'application/pdf'}), 'resume.pdf');
          const post = (transport, url, body) => transport(url, {method: 'POST', body})
            .then(response => response.ok);
          return [
            await post(fetch, '/uploads', resume),
            await post(fetch, '/unrecognized-action', '{}'),
            await post(fetch, '/redirect/uploads', resume),
            await post(window.beforeGuard, '/applications', '{}'),
          ];
        }""") == [True] * 4
        assert page.evaluate(script)["requests_blocked"] == 0
        assert writes == [
            ("POST", "/uploads"), ("POST", "/unrecognized-action"), ("POST", "/redirect/uploads"),
            ("POST", "/applications"), ("POST", "/applications"),
        ]
