"""Browser boundary for the automated portion of a guarded fill session."""

from hashlib import sha256
import json
import re
import secrets
from urllib.parse import parse_qsl, unquote, urlsplit

from playwright.sync_api import Error as BrowserError, Locator


_ALLOWED_ADVANCE = re.compile(r"(?:next|continue|save and continue)", re.IGNORECASE)
_FINAL_NAME = re.compile(
    r"\b(?:submit|apply|send|finish|complete|confirm|review and submit|"
    r"enviar|postular|aplicar|finalizar|completar|confirmar|soumettre|postuler|"
    r"envoyer|terminer|confirmer|absenden|bewerben|abschließen|bestätigen|"
    r"invia|candidati|conferma|verzenden|solliciteren|bevestigen)\b",
    re.IGNORECASE,
)
_APPLICATION_PATH = {
    "greenhouse": re.compile(r"(?:^|/)applications?(?:/|$)"),
    "lever": re.compile(r"(?:^|/)(?:apply|applications?)(?:/|$)"),
    "ashby": re.compile(r"apisubmitsingleapplicationformaction|submitapplication"),
    "workday": re.compile(r"(?:^|/)(?:apply|submit)(?:/|$)"),
    "smartrecruiters": re.compile(r"(?:^|/)(?:apply|applications?|submit)(?:/|$)"),
}
_GENERIC_SUBMISSION_PATH = re.compile(r"(?:^|/)(?:submit|submitapplication)(?:/|$)")
# A path-based exception is allowed only for endpoints dedicated to file staging.
_RESUME_STAGE_PATH = re.compile(
    r"(?:^|/)(?:upload|uploads|attachments|uploadattachment|uploadresume|"
    r"apiuploadapplicationfileaction)$"
)
_ASHBY_API = re.compile(r"(?:^|/)api/(?:non-user-)?graphql(?:/|$)")
_AUTH_PATH = re.compile(r"(?:^|/)(?:login|signin|sign-in|authenticate)$")
# Browser-observed public form metadata queries. Pin the normalized documents so
# a mutation cannot borrow the operation name of a read-only GraphQL request.
_ASHBY_PUBLIC_READS = {
    "ApiJobPosting": bytes.fromhex("d645729d845a97c5e15c3559886a74623209422be999b9a08914311cacdd164e"),
    "ApiOrganizationFromHostedJobsPageName": bytes.fromhex("d63b13f85679eaac1d2418df77ce68334a1fe62e9ed8cdd9815b3fa598f982a9"),
}
_BROWSER_GUARDS = r"""
({modeEvent, advanceEvent, report, finalName, pageReport}) => {
  const finalNamePattern = new RegExp(finalName.replace(/\\b/g,
    '(?:(?<![\\p{L}\\p{N}_])(?=[\\p{L}\\p{N}_])|(?<=[\\p{L}\\p{N}_])(?![\\p{L}\\p{N}_]))'), 'iu');
  const advanceName = /^(?:next|continue|save and continue)$/i;
  const nextButton = '[data-automation-id="bottom-navigation-next-button"]';
  const activeStep = '[data-automation-id="progressBarActiveStep"]';
  const nonfinalName = /^(?:my information|personal information|my experience|work experience|application questions|voluntary disclosures|self.identify)$/i;
  const step = '[data-automation-id="personalInformationPage"],'
    + '[data-automation-id="workExperiencePage"],'
    + '[data-automation-id="applicationQuestionsPage"],'
    + '[data-automation-id="voluntaryDisclosuresPage"],'
    + '[data-automation-id="myInformationPage"],'
    + '[data-automation-id="selfIdentifyPage"]';
  const review = '[data-automation-id="reviewPage"],'
    + '[data-automation-id="applicationReview"],'
    + '[data-automation-id="reviewPageHeading"]';
  const control = 'a,button,input,select,textarea,summary,[onclick],[contenteditable],'
    + '[tabindex]:not(main,section,form,[role="tabpanel"],[role="group"],[role="radiogroup"],[role="listbox"]),'
    + ['button', 'link', 'menuitem', 'option', 'switch', 'tab', 'radio', 'checkbox', 'combobox', 'textbox']
      .map(role => `[role="${role}"]`).join(',');
  const send = kind => pageReport ? Promise.resolve(pageReport(kind)) : window[report]?.(kind) ?? new Promise(resolve => {
    setTimeout(() => resolve(window[report]?.(kind)), 0);
  });
  const record = kind => send(kind).catch(() => {});
  let mode = 'active';
  let authorizedAdvance;
  const blockedEvents = new WeakSet();
  const authorizedEvents = new WeakMap();
  const stop = (event, kind) => {
    event.preventDefault();
    event.stopImmediatePropagation();
    if (!blockedEvents.has(event)) {
      blockedEvents.add(event);
      record(kind);
    }
  };
  const normalize = value => String(value || '').trim().replace(/\s+/g, ' ');
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
  const names = el => {
    const root = el.getRootNode();
    const labelled = normalize(el.getAttribute('aria-labelledby')).split(' ')
      .map(id => root.getElementById?.(id)?.textContent).filter(Boolean).join(' ');
    return [el.getAttribute('aria-label'), labelled, el.innerText, el.textContent,
      el.getAttribute('title'), el.getAttribute('alt'),
      el instanceof HTMLInputElement && /^(?:button|submit|reset|image)$/i.test(el.type) ? el.value : '',
      el.getAttribute('value'),
      ...Array.from(el.querySelectorAll('img[alt],svg title'), item => item.getAttribute('alt') || item.textContent),
      ...(el.labels ? Array.from(el.labels, label => label.textContent) : [])].map(normalize).filter(Boolean);
  };
  const isSubmit = el => (el instanceof HTMLButtonElement && el.type === 'submit'
    && (el.form || el.hasAttribute('type')))
    || (el instanceof HTMLInputElement && /^(?:submit|image)$/i.test(el.type))
    || /^(?:submit|image)$/i.test(el.getAttribute('type') || '');
  const mayAdvance = el => {
    if (!el.matches(nextButton) || !el.matches('button,[role="button"],input[type="submit"]')
        || !visible(el) || !names(el).some(name => advanceName.test(name))) return false;
    if (names(el).some(name => finalNamePattern.test(name))) return false;
    const root = el.getRootNode();
    const progress = [...root.querySelectorAll(activeStep)].filter(visible);
    const knownNonfinal = progress.length
      ? progress.length === 1 && nonfinalName.test(normalize(progress[0].innerText))
      : [...root.querySelectorAll(step)].some(visible);
    return knownNonfinal
      && ![...root.querySelectorAll(review)].some(visible)
      && ![...root.querySelectorAll('h1,h2,h3,[role="heading"]')].some(heading =>
        visible(heading) && /^(?:review|review application|review and submit)$/i.test(normalize(heading.textContent)))
      && ![...root.querySelectorAll('button,input[type="submit"],input[type="image"]')].some(other =>
        other !== el && visible(other) && (isSubmit(other) || names(other).some(name => finalNamePattern.test(name))));
  };
  const isAuthForm = form => mode === 'sign-in' && form instanceof HTMLFormElement
    && [...form.querySelectorAll('input[type="password"]')].some(visible)
    && !form.matches(review);
  const formFor = el => el.form || el.closest('form');
  const onClick = event => {
    if (mode === 'released') return;
    for (const el of event.composedPath()) {
      if (!(el instanceof Element) || !el.matches(control)) continue;
      const approved = authorizedEvents.get(event) === el ||
        (authorizedAdvance?.element === el && authorizedAdvance.until >= performance.now());
      if (approved) {
        authorizedEvents.set(event, el);
        authorizedAdvance = undefined;
      }
      if ((approved && mayAdvance(el)) || (event.isTrusted && isAuthForm(formFor(el)))) continue;
      const labels = names(el);
      if (isSubmit(el) || labels.some(name => finalNamePattern.test(name) || advanceName.test(name))) {
        stop(event, 'submit control');
        return;
      }
    }
  };
  const onSubmit = event => {
    if (mode !== 'released' && !(event.isTrusted && isAuthForm(event.target))) stop(event, 'submit event');
  };
  const onKey = event => {
    if (mode === 'released' || event.key !== 'Enter') return;
    const fields = event.composedPath().filter(el => el instanceof Element && el.matches(control));
    if (pageReport && !fields.some(el => el.matches(
      'input:not([type="button"],[type="reset"]),select,textarea,[contenteditable],[role="textbox"],[role="combobox"]'
    ))) return;
    if (!(event.isTrusted && fields.some(el => isAuthForm(formFor(el))))) stop(event, 'Enter');
  };
  const changedMode = event => {
    if (mode !== 'released' && ['active', 'sign-in', 'released'].includes(event.detail)) {
      mode = event.detail;
      authorizedAdvance = undefined;
    }
  };
  const authorize = event => {
    if (mode === 'active' && event.target instanceof Element && mayAdvance(event.target)) {
      authorizedAdvance = {element: event.target, until: performance.now() + 1500};
      event.preventDefault();
    }
  };
  const watched = new WeakSet();
  function watch(root) {
    if (watched.has(root)) return;
    watched.add(root);
    root.addEventListener('click', onClick, true);
    root.addEventListener('auxclick', onClick, true);
    root.addEventListener('keydown', onKey, true);
    root.addEventListener('submit', onSubmit, true);
    if (advanceEvent) root.addEventListener(advanceEvent, authorize, true);
  }
  if (modeEvent) window.addEventListener(modeEvent, changedMode, true);
  watch(window);
  if (!pageReport) {
    send('mode').then(current => {
      if (current === 'released') mode = 'released';
    }).catch(() => {});
  }
  const nativeAttach = Element.prototype.attachShadow;
  Element.prototype.attachShadow = function (options) {
    const root = nativeAttach.call(this, options);
    watch(root);
    return root;
  };
  for (const method of ['submit', 'requestSubmit']) {
    const original = HTMLFormElement.prototype[method];
    Object.defineProperty(HTMLFormElement.prototype, method, {
      configurable: false,
      writable: false,
      value: function (...args) {
        if (mode !== 'released' && !(isAuthForm(this) && navigator.userActivation.isActive)) {
          record(`form.${method}()`);
          return;
        }
        return Reflect.apply(original, this, args);
      },
    });
  }
  if (pageReport) return active => {
    mode = active ? 'active' : 'released';
    if (!active) return;
    // This script can run after a form has already built its open shadow DOM.
    const scan = root => {
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) {
          watch(el.shadowRoot);
          scan(el.shadowRoot);
        }
      }
    };
    scan(document);
  };
}
"""

_PAGE_GUARD = r"""
({installDom, finalName, endpoints, ashbyApi, ashbySubmit}) => {
  const key = Symbol.for('jobhunt.pageGuard');
  if (window[key]) return window[key]();

  let active = false;
  let submits = 0;
  let requests = 0;
  const setDomActive = installDom({finalName, pageReport: () => submits++});
  const patterns = endpoints.map(pattern => new RegExp(pattern, 'i'));
  const graphql = new RegExp(ashbyApi, 'i');
  const ashbyOperation = new RegExp(ashbySubmit, 'i');
  const decode = value => {
    try { return decodeURIComponent(value); } catch { return value; }
  };
  const resolve = url => {
    try { return new URL(url, document.baseURI); } catch { return null; }
  };
  const writing = method => active && String(method).trim().toUpperCase() !== 'GET';
  const bodyText = body => {
    if (body instanceof FormData) return Array.from(body, pair => pair.join('=')).join('&');
    if (body instanceof ArrayBuffer || ArrayBuffer.isView(body)) return new TextDecoder().decode(body);
    return String(body ?? '');
  };
  const match = (url, body, synchronous = false) => {
    const path = decode(decode(url.pathname));
    return patterns.some(pattern => pattern.test(path))
      || (graphql.test(path) && ((synchronous && body instanceof Blob)
        || ashbyOperation.test(decode(url.search) + ' ' + decode(bodyText(body)))));
  };
  const blocked = () => {
    requests++;
    return new DOMException('jobhunt blocked an application request', 'SecurityError');
  };

  const fetch = window.fetch;
  window.fetch = async function (input, options) {
    const request = input instanceof Request ? input : null;
    const url = writing(options?.method ?? request?.method ?? 'GET')
      ? resolve(request ? request.url : input) : null;
    if (url) {
      if (match(url, options?.body)) throw blocked();
      if (graphql.test(decode(decode(url.pathname)))) {
        const body = options?.body;
        const text = body instanceof Blob ? await body.text()
          : request && body == null ? await request.clone().text() : body;
        if (match(url, text)) throw blocked();
      }
    }
    return Reflect.apply(fetch, this, arguments);
  };

  const xhrTargets = new WeakMap();
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    const target = {method: String(method), url: resolve(url)};
    const result = Reflect.apply(open, this, arguments);
    xhrTargets.set(this, target);
    return result;
  };
  const send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function (body) {
    const target = xhrTargets.get(this);
    if (target?.url && writing(target.method) && match(target.url, body, true)) throw blocked();
    return Reflect.apply(send, this, arguments);
  };

  const sendBeacon = Navigator.prototype.sendBeacon;
  Navigator.prototype.sendBeacon = function (input, body) {
    const url = active ? resolve(input) : null;
    if (url && match(url, body, true)) {
      blocked();
      return false;
    }
    return Reflect.apply(sendBeacon, this, arguments);
  };

  const banner = document.createElement('div');
  banner.style.cssText = 'all: initial; position: fixed; top: 8px; right: 8px; z-index: 2147483647';
  const shadow = banner.attachShadow({mode: 'open'});
  const panel = document.createElement('div');
  panel.style.cssText = 'background: #142337; color: #fff; padding: 8px 12px; border-radius: 6px; '
    + 'box-shadow: 0 2px 4px #0005; font: 14px system-ui, sans-serif';
  const message = document.createElement('span');
  message.setAttribute('role', 'status');
  message.textContent = 'jobhunt guard on: you click Submit';
  const takeover = document.createElement('button');
  takeover.type = 'button';
  takeover.style.marginLeft = '10px';
  takeover.textContent = 'Take control';
  takeover.addEventListener('click', event => {
    if (!event.isTrusted) return;
    active = false;
    setDomActive(false);
    banner.remove();
  });
  panel.append(message, takeover);
  shadow.append(panel);

  const enable = () => {
    active = true;
    setDomActive(true);
    if (!banner.isConnected) document.documentElement.append(banner);
    return {active, submit_attempts_blocked: submits, requests_blocked: requests};
  };
  Object.defineProperty(window, key, {value: enable});
  return enable();
}
"""


def get_page_guard_script(ats: str | None = None) -> str:
    """Return a standalone function to evaluate in the current application's page."""
    endpoint_patterns = [_GENERIC_SUBMISSION_PATH.pattern]
    if ats in _APPLICATION_PATH:
        endpoint_patterns.append(_APPLICATION_PATH[ats].pattern)
    else:
        endpoint_patterns.extend(pattern.pattern for pattern in _APPLICATION_PATH.values())
    config = json.dumps({
        "finalName": _FINAL_NAME.pattern,
        "endpoints": endpoint_patterns,
        "ashbyApi": _ASHBY_API.pattern,
        "ashbySubmit": _APPLICATION_PATH["ashby"].pattern,
    })
    return f"() => ({_PAGE_GUARD})({{...{config}, installDom: {_BROWSER_GUARDS}}})"

# Snapshot only the semantic name of the clicked element, independent of visual text.
# ARIA snapshots escape names as JSON strings when quotes or special characters occur.
_ARIA_NAME = re.compile(r'^\s*-\s+\S+\s+("(?:[^"\\]|\\.)*")')
_CLICK_DETAILS = r"""el => {
  const root = el.getRootNode();
  const labelled = (el.getAttribute('aria-labelledby') || '').split(/\s+/)
    .map(id => root.getElementById?.(id)?.textContent).filter(Boolean).join(' ');
  const value = el instanceof HTMLInputElement && /^(?:button|submit|reset|image)$/i.test(el.type) ? el.value : '';
  return {
    names: [el.getAttribute('aria-label'), labelled, el.innerText, el.textContent,
      el.getAttribute('title'), el.getAttribute('alt'), el.getAttribute('value'), value,
      ...Array.from(el.querySelectorAll('img[alt],svg title'), item => item.getAttribute('alt') || item.textContent),
      ...(el.labels ? Array.from(el.labels, label => label.textContent) : [])],
    submit: (el instanceof HTMLButtonElement && el.type === 'submit' &&
      !!(el.form || el.hasAttribute('type'))) ||
      /^(?:submit|image)$/i.test(el.getAttribute('type') || ''),
  };
}"""


def _origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
        return parts.scheme, parts.hostname, port
    except ValueError:
        return None


def _ashby_public_read(query_string, payload):
    if not isinstance(payload, dict):
        return False
    query_pairs = parse_qsl(query_string, keep_blank_values=True)
    if len(query_pairs) != 1 or query_pairs[0][0] != "op":
        return False
    operation = query_pairs[0][1]
    fingerprint = _ASHBY_PUBLIC_READS.get(operation)
    query = payload.get("query")
    if not fingerprint or payload.get("operationName", operation) != operation or not isinstance(query, str):
        return False
    return sha256(" ".join(query.split()).encode()).digest() == fingerprint


def _resume_staging(request, path):
    if request.method not in {"POST", "PUT"} or not _RESUME_STAGE_PATH.search(path):
        return False
    content_type = request.headers.get("content-type", "").lower()
    if not content_type.startswith("multipart/form-data;"):
        return False
    return bool(re.search(rb"(?im)^content-disposition:[^\r\n]+\bfilename\s*=", request.post_data_buffer or b""))


class FormGuard:
    """Protect one browser context until the person takes over the browser."""

    def __init__(self, context, ats):
        self.context = context
        self.ats = ats
        self.submit_attempts_blocked = 0
        self.requests_blocked = 0
        self.blocks = []
        self._origin = None
        self._check = None
        self._mode = "active"
        self._mode_event = f"jobhunt-{secrets.token_hex(16)}"
        self._advance_event = f"jobhunt-{secrets.token_hex(16)}"
        report = f"__jobhunt_{secrets.token_hex(16)}"
        context.expose_binding(report, self._on_browser_block)
        context.add_init_script(
            script=f"({_BROWSER_GUARDS})({json.dumps({'modeEvent': self._mode_event, 'advanceEvent': self._advance_event, 'report': report, 'finalName': _FINAL_NAME.pattern})})"
        )
        context.route("**/*", self._route)

    def allow_origin(self, url, *, check=None):
        """Set the HTTP(S) origin only after the caller verifies its posting."""
        self._origin = _origin(url) if url else None
        self._check = check

    def _on_browser_block(self, source, reason):
        if reason == "mode":
            return self._mode
        if reason in {"submit control", "submit event", "Enter", "form.submit()", "form.requestSubmit()"}:
            self._record_submit(reason)
        return None

    def _record_submit(self, reason):
        self.submit_attempts_blocked += 1
        self.blocks.append({"kind": "submit", "reason": reason})

    def _block_request(self, route, reason):
        self.requests_blocked += 1
        origin = _origin(route.request.url)
        self.blocks.append({
            "kind": "request", "method": route.request.method, "reason": reason,
            "origin": f"{origin[0]}://{origin[1]}:{origin[2]}" if origin else "unverified",
        })
        route.abort("blockedbyclient")

    def _allowed_frame(self, frame):
        # about:blank/srcdoc children inherit their nearest real document origin.
        owner = frame
        while owner and owner.url in {"about:blank", "about:srcdoc", ""}:
            owner = owner.parent_frame
        return bool(owner and _origin(owner.url) == self._origin and self._origin is not None
                    and (self._check is None or self._check(frame)))

    def _route(self, route):
        request = route.request
        if self._mode == "released" or request.method == "GET":
            route.continue_()
            return
        if self._origin is None or _origin(request.url) != self._origin:
            self._block_request(route, "write outside the verified origin")
            return
        url = urlsplit(request.url)
        path = unquote(unquote(url.path)).casefold().rstrip("/")
        endpoint = _APPLICATION_PATH.get(self.ats, _GENERIC_SUBMISSION_PATH)
        operation = ""
        ashby_read = False
        if self.ats == "ashby" and _ASHBY_API.search(path):
            body = request.post_data or ""
            try:
                payload = json.loads(body)
                body = json.dumps(payload, ensure_ascii=False)
                ashby_read = request.method == "POST" and _ashby_public_read(url.query, payload)
            except ValueError:
                pass
            operation = (unquote(url.query) + " " + unquote(body)).casefold()
        stage = _resume_staging(request, path)
        if endpoint.search(operation) or endpoint.search(path) or _GENERIC_SUBMISSION_PATH.search(path):
            self._block_request(route, "application endpoint")
            return
        manual_auth = self._mode == "sign-in" and request.method == "POST" and _AUTH_PATH.search(path)
        if not (stage or ashby_read or manual_auth):
            self._block_request(route, "write outside the staging and metadata allowlist")
            return
        try:
            frame = request.frame
            allowed = self._allowed_frame(frame)
        except BrowserError:
            allowed = False
        if not allowed:
            self._block_request(route, "write from an unverified document")
            return
        # HTTP routing does not see all redirect hops. Never let a redirect
        # retransmit the original write or body outside this guarded request.
        try:
            response = route.fetch(max_redirects=0, max_retries=0, timeout=10000)
        except BrowserError:
            self._block_request(route, "guarded request failed")
            return
        preserving_redirect = response.status in {307, 308} or (
            response.status in {301, 302} and request.method != "POST"
        )
        if preserving_redirect and "location" in response.headers:
            self._block_request(route, "write-preserving redirect")
            return
        route.fulfill(response=response)

    def _control_details(self, target):
        if self._mode != "active":
            return None, [], False
        is_locator = isinstance(target, Locator)
        element = target.element_handle(timeout=1500) if is_locator else target
        if element is None or not self._allowed_frame(element.owner_frame()):
            return None, [], False
        details = element.evaluate(_CLICK_DETAILS)
        names = [" ".join(name.split()) for name in details["names"] if name]
        match = _ARIA_NAME.match(target.aria_snapshot(timeout=1500)) if is_locator else None
        if match:
            names.append(" ".join(json.loads(match[1]).split()))
        return element, names, details["submit"]

    def click(self, locator):
        """Click an ordinary control while the document boundary verifies the actual click."""
        element, names, submits = self._control_details(locator)
        if element is None:
            return False
        if submits or any(_FINAL_NAME.search(name) or _ALLOWED_ADVANCE.fullmatch(name) for name in names):
            self._record_submit("submit control")
            return False
        if not self._allowed_frame(element.owner_frame()):
            return False
        before = self.submit_attempts_blocked
        element.click(timeout=1500)
        return self.submit_attempts_blocked == before

    def advance_page(self, locator):
        """Recheck and click a recognized nonfinal Workday step once."""
        element, names, _ = self._control_details(locator)
        if element is None:
            return False
        if self.ats != "workday" or not any(_ALLOWED_ADVANCE.fullmatch(name) for name in names) or any(
            _FINAL_NAME.search(name) for name in names
        ):
            self._record_submit("unverified advance control")
            return False
        if not self._allowed_frame(element.owner_frame()):
            return False
        authorized = element.evaluate(
            "(el, name) => !el.dispatchEvent(new Event(name, {bubbles: true, cancelable: true}))",
            self._advance_event,
        )
        if not authorized:
            self._record_submit("unverified Workday step")
            return False
        before = self.submit_attempts_blocked
        element.click(timeout=1500)
        return self.submit_attempts_blocked == before

    def _set_mode(self, mode):
        if self._mode == "released":
            return
        self._mode = mode
        for page in self.context.pages:
            for frame in page.frames:
                try:
                    frame.evaluate("([name, mode]) => window.dispatchEvent(new CustomEvent(name, {detail: mode}))",
                                   [self._mode_event, mode])
                except BrowserError:
                    # A navigating frame installs active safeguards in its new document.
                    continue

    def pause_for_sign_in(self):
        """Allow trusted user events on a visible password form during manual sign-in."""
        self._set_mode("sign-in")

    def resume(self):
        """Restore the normal automated-session guards after manual sign-in."""
        self._set_mode("active")

    def handoff(self):
        """End automation after the person chooses to take control of the browser."""
        self._set_mode("released")
