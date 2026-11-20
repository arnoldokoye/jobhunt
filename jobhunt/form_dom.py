"""Read browser form controls without using page text as instructions."""

from dataclasses import dataclass

from jobhunt.untrusted import clean_text


_FIELD_SELECTOR = (
    'input:not([type="hidden" i], [type="submit" i], [type="button" i], [type="reset" i], [type="image" i]), '
    'textarea, select, [role="textbox"], [role="searchbox"], [role="spinbutton"], '
    '[role="combobox"], button[aria-haspopup="listbox"], [role="checkbox"], '
    '[role="radio"], [contenteditable="true"], .ashby-application-form-input-yesno'
)

_DESCRIBE = r"""element => {
    const attr = name => element.getAttribute(name) || "";
    const root = element.getRootNode();
    const text = node => {
        if (!node) return "";
        const copy = node.cloneNode(true);
        copy.querySelectorAll("input, select, textarea, button, [role=option], script, style")
            .forEach(child => child.remove());
        return (copy.textContent || "").replace(/\s+/g, " ").trim();
    };
    const reference = name => attr(name).split(/\s+/)
        .map(id => text(root.getElementById(id))).filter(Boolean).join(" ");
    const labels = [...(element.labels || [])].map(text).filter(Boolean);
    const ashbyYesNo = element.matches('.ashby-application-form-input-yesno');
    const field = element.closest('[data-automation-id^="formField"], [role=group], .ashby-application-form-field-entry');
    const localLabel = field?.querySelector(':scope > label, :scope > div > label');
    const leverLabel = element.closest('label')?.querySelector('.application-label');
    const leverDropdownLabel = element.matches("select")
        ? element.closest('.application-field')?.previousElementSibling : null;
    const role = attr("role");
    const file = element.matches('input[type=file]');
    const within = selector => {
        for (let node = element; node; node = node.getRootNode().host) {
            if (node.closest(selector)) return true;
        }
        return false;
    };
    const uploadLabel = !file ? "" : within('oc-resume-upload') ? "Resume" :
        within('oc-apply-with-resume') ? "Autofill from resume" : "";
    const fieldset = element.closest("fieldset");
    const radioGroup = element.closest('[role=radiogroup]');
    const group = radioGroup || element.parentElement?.closest('[role=group], [role=radiogroup]');
    const groupLabel = group?.getAttribute("aria-label") || (group?.getAttribute("aria-labelledby") || "")
        .split(/\s+/).map(id => text(root.getElementById(id))).filter(Boolean).join(" ") ||
        text(fieldset?.querySelector(":scope > legend")) ||
        text(element.closest('.education--form')?.querySelector('.education--header'));
    const type = ashbyYesNo ? "radio" :
        element.matches("select") ? element.type :
        role === "combobox" || (element.tagName === "BUTTON" && attr("aria-haspopup") === "listbox") ? "combobox" :
        role === "radio" || role === "checkbox" ? role :
        element.matches("input") ? element.type :
        element.matches("textarea") ? "textarea" : "unsupported";
    const label = (file ? uploadLabel || text(leverLabel) || groupLabel : "") ||
        reference("aria-labelledby") || attr("aria-label") || text(leverLabel) || labels.join(" ") ||
        text(localLabel) || (leverDropdownLabel?.matches('.application-label.dropdown') ? text(leverDropdownLabel) : "") ||
        (type === "radio" || type === "checkbox" ? text(element) : "") ||
        attr("placeholder");
    const options = element.matches("select") ? [...element.options].map((option, index) => ({
        id: String(index), text: option.label, disabled: option.disabled ||
            Boolean(option.closest("optgroup:disabled"))
    })) : [];
    const form = element.form || element.closest("form");
    return {
        label, group_label: groupLabel,
        concealed: Boolean(element.closest('[aria-hidden=true], [inert], [hidden]')) ||
            (!ashbyYesNo && Boolean(element.closest('.ashby-application-form-input-yesno'))),
        ashby_yes_no: ashbyYesNo,
        sensitive: /(?:^|\s)(?:username|current-password|new-password|one-time-code|cc-[\w-]+)(?:$|\s)/i
            .test(attr("autocomplete")),
        help_text: [reference("aria-describedby"), reference("aria-details"), attr("title")].filter(Boolean).join(" "),
        role: ashbyYesNo ? "radiogroup" : role || null, type, dom_id: element.id || null,
        field_id: element.id || attr("name") || attr("data-automation-id") || localLabel?.htmlFor || null,
        radio_name: type === "radio" ? attr("name") : "",
        required: Boolean(element.required) || attr("aria-required") === "true",
        disabled: element.matches(":disabled, [aria-disabled=true], [readonly]"),
        attached_upload: file &&
            Boolean([...element.labels || [], element.parentElement].some(node => node?.getClientRects().length)),
        form_action: form?.getAttribute("action") ? form.action : "",
        options
    };
}"""

_BODY_TEXT = """() => {
    const parts = [];
    const visit = node => {
        for (const child of node.childNodes) {
            if (child.nodeType === Node.TEXT_NODE) parts.push(child.textContent);
            if (child.nodeType !== Node.ELEMENT_NODE ||
                child.matches('script, style, noscript, template')) continue;
            visit(child);
            if (child.shadowRoot) visit(child.shadowRoot);
        }
    };
    if (document.body) visit(document.body);
    return parts.join(" ").replace(/\\s+/g, " ").slice(0, 250000);
}"""


@dataclass
class Field:
    element: object
    data: dict
    choices: tuple = ()

    @property
    def label(self):
        return self.data["label"] or self.data["group_label"] or "Unlabelled field"


def read_fields(frame):
    fields, radios = [], {}
    for element in frame.locator(_FIELD_SELECTOR).element_handles():
        data = element.evaluate(_DESCRIBE)
        if data["concealed"] or (not element.is_visible() and not data["attached_upload"]):
            continue
        for key in ("label", "group_label", "help_text", "field_id"):
            if isinstance(data[key], str):
                data[key] = clean_text(data[key]).strip()
        if data["ashby_yes_no"]:
            choices = tuple(element.query_selector_all("button[aria-pressed]"))
            data["options"] = [
                {"id": str(index), "text": choice.inner_text().strip(), "disabled": not choice.is_enabled()}
                for index, choice in enumerate(choices)
            ]
            fields.append(Field(element, data, choices))
            continue
        if data["type"] == "radio" and data["radio_name"] and data["group_label"]:
            key = (data["radio_name"], data["group_label"], data["form_action"])
            if key not in radios:
                group = {**data, "label": data["group_label"], "role": "radiogroup", "options": []}
                radios[key] = Field(element, group)
                fields.append(radios[key])
            field = radios[key]
            field.data["options"].append({
                "id": str(len(field.choices)), "text": data["label"], "disabled": data["disabled"],
            })
            field.choices += (element,)
            continue
        if data["type"] == "checkbox":
            data["options"] = [{"id": "0", "text": data["label"], "disabled": data["disabled"]}]
        fields.append(Field(element, data))
    return fields


def describe(element):
    return element.evaluate(_DESCRIBE)


def body_text(frame):
    return frame.evaluate(_BODY_TEXT)
