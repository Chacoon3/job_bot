from __future__ import annotations

from typing import Any, Literal

from langchain_community.tools import BaseTool, tool
from playwright.sync_api import Locator, Page
from pydantic import BaseModel, Field

from job_bot.data.schemas import ApplicationFileSet, DropdownSnapshot
from job_bot.greenhouse.browser import require_greenhouse_document
from job_bot.tool_set.decorators import wrap_tool_error
from job_bot.tool_set.file_upload import upload_greenhouse_resume
from job_bot.tool_set.filler_tools import extract_dropdown_options, select_dropdown_option
from job_bot.utils.browser_tools import BrowserSession

InteractionKind = Literal[
    "text",
    "textarea",
    "select",
    "combobox",
    "autocomplete",
    "radio",
    "checkbox",
    "file_upload",
    "button",
    "link",
    "contenteditable",
    "date",
    "range",
    "unknown",
]


class HtmlOption(BaseModel):
    """One option exposed by a native select or custom ARIA listbox."""

    label: str
    value: str | None = None
    dom_id: str | None = None
    selected: bool | None = None
    disabled: bool = False


def to_playwright_locator(
    page: Page,
    *,
    role: str | None = None,
    label: str | None = None,
    name: str | None = None,
) -> Locator:
    """Build a semantic Playwright locator from plain string arguments.

    ``name`` is the accessible name used with ``role``. A role/name pair is
    preferred over a label, followed by a role without an accessible name.
    """
    if role is not None and name is not None:
        return page.get_by_role(role, name=name)
    if label is not None:
        return page.get_by_label(label)
    if role is not None:
        return page.get_by_role(role)
    raise ValueError("At least one of role or label must be provided")


def read_combobox_value(locator: Locator) -> str:
    """Read the selected, user-visible value from a combobox.

    Custom comboboxes such as React Select expose a text input whose value is
    only the current search query and is cleared after selection. Their actual
    selection is rendered in a sibling single- or multi-value element, so
    ``Locator.input_value()`` alone does not represent the selected value.
    """
    value = locator.evaluate(
        r"""
        element => {
            const clean = value => (value || '').replace(/\s+/g, ' ').trim();

            if (element instanceof HTMLSelectElement) {
                return [...element.selectedOptions]
                    .map(option => clean(option.label || option.textContent || option.value))
                    .filter(Boolean)
                    .join(', ');
            }

            const control = element.closest('[class*="control"]')
                || element.parentElement;
            const selectedValues = control
                ? [...control.querySelectorAll(
                    '[class*="singleValue"], [class*="single-value"], '
                    + '[class*="multiValue"], [class*="multi-value"]'
                )]
                    .map(node => clean(node.innerText || node.textContent))
                    .filter(Boolean)
                : [];

            if (selectedValues.length) {
                return selectedValues.join(', ');
            }

            const semanticValue = clean(
                element.getAttribute('aria-valuetext')
                || element.getAttribute('data-value')
            );
            if (semanticValue) return semanticValue;

            return 'value' in element ? clean(element.value) : '';
        }
        """
    )
    if not value:
        raise RuntimeError("Combobox selection is not exposed by the control")
    return str(value)


class HtmlElement(BaseModel):
    # Accessibility / user-facing semantics

    role: str | None = Field(
        default=None,
        description=(
            "The element's computed ARIA role, such as 'button', 'textbox', "
            "'checkbox', 'combobox', or 'option'. This may come from either "
            "an explicit role attribute or the element's implicit HTML role."
        ),
    )

    accessible_name: str | None = Field(
        default=None,
        description=(
            "The element's computed accessible name as exposed to assistive "
            "technologies. This is typically the best user-facing identifier "
            "for controls such as buttons, inputs, checkboxes, and links."
        ),
    )

    label: str | None = Field(
        default=None,
        description=(
            "The human-readable label associated with this form control, "
            "for example the text of a <label> element linked to an input."
        ),
    )

    placeholder: str | None = Field(
        default=None,
        description=(
            "The placeholder text displayed by an input or textarea when it "
            "has no entered value."
        ),
    )

    visible_text: str | None = Field(
        default=None,
        description=(
            "The human-visible text rendered by this element. This describes "
            "displayed text and is distinct from the current value of a form control."
        ),
    )

    test_id: str | None = Field(
        default=None,
        description=(
            "A dedicated test identifier associated with the element, such as "
            "a data-testid value. It may provide a stable programmatic locator."
        ),
    )

    # DOM identity / attributes

    tag_name: str = Field(
        description=(
            "The lowercase HTML tag name of the element, such as 'input', "
            "'button', 'select', 'textarea', 'a', or 'div'."
        ),
    )

    element_id: str | None = Field(
        default=None,
        description=(
            "The value of the element's HTML id attribute, if present. "
            "It identifies the element within the DOM but may be dynamically generated."
        ),
    )

    name: str | None = Field(
        default=None,
        description=(
            "The value of the HTML name attribute. For form controls, this "
            "usually identifies the field when form data is submitted."
        ),
    )

    input_type: str | None = Field(
        default=None,
        description=(
            "The HTML input type when applicable, such as 'text', 'email', "
            "'checkbox', 'radio', 'file', 'date', or 'submit'."
        ),
    )

    attributes: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Raw HTML attributes observed on the element. This contains "
            "additional DOM metadata not represented by dedicated fields."
        ),
    )

    # Runtime state

    visible: bool = Field(
        description=("Whether the element is currently considered visible on the page."),
    )

    enabled: bool = Field(
        description=(
            "Whether the element is currently enabled for interaction. "
            "Disabled controls have this value set to false."
        ),
    )

    editable: bool = Field(
        description=(
            "Whether the element currently accepts editable user input, "
            "such as a writable input, textarea, or contenteditable element."
        ),
    )

    checked: bool | None = Field(
        default=None,
        description=(
            "The current checked state for elements such as checkboxes and "
            "radio buttons. None means the checked state is not applicable "
            "or could not be determined."
        ),
    )

    selected: bool | None = Field(
        default=None,
        description=(
            "Whether this element is currently selected when selection is "
            "meaningful, such as for an option. None means the state is not applicable."
        ),
    )

    value: str | None = Field(
        default=None,
        description=(
            "The element's current form value, if applicable. For inputs, "
            "textareas, and selects, this represents the current value rather "
            "than the text visibly contained by the element."
        ),
    )

    # Native form constraints

    required: bool = Field(
        default=False,
        description=(
            "Whether the HTML control is required before its containing form "
            "can be validly submitted."
        ),
    )

    readonly: bool = Field(
        default=False,
        description=(
            "Whether the control is read-only. A read-only control may expose "
            "a value but does not allow that value to be modified by the user."
        ),
    )

    min_length: int | None = Field(
        default=None,
        description=(
            "The minimum permitted character length of the control's value, "
            "if defined by the HTML minlength constraint."
        ),
    )

    max_length: int | None = Field(
        default=None,
        description=(
            "The maximum permitted character length of the control's value, "
            "if defined by the HTML maxlength constraint."
        ),
    )

    pattern: str | None = Field(
        default=None,
        description=(
            "The HTML pattern constraint that the control's value is expected "
            "to satisfy, if one is defined."
        ),
    )

    # Structural relationships

    form_id: str | None = Field(
        default=None,
        description=(
            "The id of the HTML form associated with this element, if one "
            "exists. The associated form does not necessarily have to be the "
            "element's direct DOM ancestor."
        ),
    )


def inspect_page_elements(page: Page, interactive_only: bool = True) -> list[HtmlElement]:
    """
    Inspect every DOM element in the current page and return normalized
    HtmlElement metadata.

    The extraction is performed in one browser-side pass to avoid one
    Playwright round trip per field per element.
    """

    raw_elements: list[dict[str, Any]] = page.locator("*").evaluate_all(
        """
        (elements) => {
            const normalizeText = (value) => {
                if (value == null) {
                    return null;
                }

                const normalized = String(value)
                    .replace(/\\s+/g, " ")
                    .trim();

                return normalized || null;
            };

            const boolAttr = (el, name) => {
                return el.hasAttribute(name);
            };

            const parseNullableBool = (value) => {
                if (value == null) {
                    return null;
                }

                const normalized = value.toLowerCase();

                if (normalized === "true") {
                    return true;
                }

                if (normalized === "false") {
                    return false;
                }

                return null;
            };

            const textByIds = (ids) => {
                if (!ids) {
                    return null;
                }

                const text = ids
                    .split(/\\s+/)
                    .map((id) => document.getElementById(id))
                    .filter(Boolean)
                    .map((el) => el.innerText || el.textContent || "")
                    .join(" ");

                return normalizeText(text);
            };

            const getLabel = (el) => {
                // Native label association.
                if ("labels" in el && el.labels?.length) {
                    const text = Array.from(el.labels)
                        .map((label) => label.innerText || label.textContent || "")
                        .join(" ");

                    const normalized = normalizeText(text);

                    if (normalized) {
                        return normalized;
                    }
                }

                // Fallback for controls nested inside a <label>.
                const parentLabel = el.closest?.("label");

                if (parentLabel) {
                    return normalizeText(
                        parentLabel.innerText || parentLabel.textContent
                    );
                }

                return null;
            };

            const getAccessibleName = (el, label) => {
                /*
                 * Best-effort DOM-derived accessible name.
                 *
                 * This intentionally uses objective DOM/ARIA relationships
                 * rather than guessing from business semantics.
                 */

                const labelledBy = textByIds(
                    el.getAttribute("aria-labelledby")
                );

                if (labelledBy) {
                    return labelledBy;
                }

                const ariaLabel = normalizeText(
                    el.getAttribute("aria-label")
                );

                if (ariaLabel) {
                    return ariaLabel;
                }

                if (label) {
                    return label;
                }

                if (el instanceof HTMLImageElement) {
                    const alt = normalizeText(el.alt);

                    if (alt) {
                        return alt;
                    }
                }

                if (
                    el instanceof HTMLInputElement &&
                    ["button", "submit", "reset"].includes(el.type)
                ) {
                    const value = normalizeText(el.value);

                    if (value) {
                        return value;
                    }
                }

                const title = normalizeText(
                    el.getAttribute("title")
                );

                if (title) {
                    return title;
                }

                /*
                 * Text content contributes to accessible names for many
                 * interactive/native elements such as buttons and links.
                 */
                if (
                    el.matches(
                        "button, a, summary, option, " +
                        "[role='button'], [role='link'], " +
                        "[role='option'], [role='tab']"
                    )
                ) {
                    return normalizeText(
                        el.innerText || el.textContent
                    );
                }

                return null;
            };

            const getImplicitRole = (el) => {
                const tag = el.tagName.toLowerCase();

                switch (tag) {
                    case "button":
                        return "button";

                    case "textarea":
                        return "textbox";

                    case "select":
                        return el.multiple ? "listbox" : "combobox";

                    case "option":
                        return "option";

                    case "a":
                        return el.hasAttribute("href")
                            ? "link"
                            : null;

                    case "img":
                        return "img";

                    case "form":
                        return "form";

                    case "nav":
                        return "navigation";

                    case "main":
                        return "main";

                    case "article":
                        return "article";

                    case "aside":
                        return "complementary";

                    case "ul":
                    case "ol":
                        return "list";

                    case "li":
                        return "listitem";

                    case "table":
                        return "table";

                    case "tr":
                        return "row";

                    case "th":
                        return "columnheader";

                    case "td":
                        return "cell";

                    case "progress":
                        return "progressbar";

                    case "input": {
                        const type = (
                            el.getAttribute("type") || "text"
                        ).toLowerCase();

                        switch (type) {
                            case "checkbox":
                                return "checkbox";

                            case "radio":
                                return "radio";

                            case "button":
                            case "submit":
                            case "reset":
                                return "button";

                            case "range":
                                return "slider";

                            case "number":
                                return "spinbutton";

                            case "search":
                                return "searchbox";

                            case "hidden":
                                return null;

                            case "file":
                                return null;

                            default:
                                return "textbox";
                        }
                    }

                    default:
                        return null;
                }
            };

            const isVisible = (el) => {
                const style = getComputedStyle(el);

                if (
                    style.display === "none" ||
                    style.visibility === "hidden" ||
                    style.visibility === "collapse"
                ) {
                    return false;
                }

                const rect = el.getBoundingClientRect();

                return rect.width > 0 && rect.height > 0;
            };

            const isEnabled = (el) => {
                if ("disabled" in el && el.disabled === true) {
                    return false;
                }

                if (
                    el.getAttribute("aria-disabled")?.toLowerCase() === "true"
                ) {
                    return false;
                }

                return true;
            };

            const isEditable = (el) => {
                if (!isEnabled(el)) {
                    return false;
                }

                if (el.isContentEditable) {
                    return true;
                }

                if (el instanceof HTMLTextAreaElement) {
                    return !el.readOnly;
                }

                if (el instanceof HTMLInputElement) {
                    const nonEditableTypes = new Set([
                        "button",
                        "checkbox",
                        "file",
                        "hidden",
                        "image",
                        "radio",
                        "reset",
                        "submit",
                    ]);

                    return (
                        !el.readOnly &&
                        !nonEditableTypes.has(el.type)
                    );
                }

                return false;
            };

            const getValue = (el) => {
                if (
                    el instanceof HTMLInputElement ||
                    el instanceof HTMLTextAreaElement ||
                    el instanceof HTMLSelectElement
                ) {
                    return el.value;
                }

                return null;
            };

            const getSelected = (el) => {
                if (el instanceof HTMLOptionElement) {
                    return el.selected;
                }

                const ariaSelected = parseNullableBool(
                    el.getAttribute("aria-selected")
                );

                return ariaSelected;
            };

            const getChecked = (el) => {
                if (
                    el instanceof HTMLInputElement &&
                    ["checkbox", "radio"].includes(el.type)
                ) {
                    return el.checked;
                }

                return null;
            };

            /*
             * Assign a deterministic-in-this-inspection reference so parent
             * relationships can be represented without relying on HTML id.
             */
            const refs = new Map();

            elements.forEach((el, index) => {
                refs.set(el, `el_${index}`);
            });

            return elements.map((el) => {
                const attrs = Object.fromEntries(
                    Array.from(el.attributes).map((attr) => [
                        attr.name,
                        attr.value,
                    ])
                );

                const label = getLabel(el);

                const explicitRole = normalizeText(
                    el.getAttribute("role")
                );

                const form =
                    "form" in el && el.form instanceof HTMLFormElement
                        ? el.form
                        : el.closest?.("form");

                const inputType =
                    el instanceof HTMLInputElement
                        ? el.type
                        : null;

                const minLength =
                    "minLength" in el && el.minLength >= 0
                        ? el.minLength
                        : null;

                const maxLength =
                    "maxLength" in el && el.maxLength >= 0
                        ? el.maxLength
                        : null;

                return {
                    ref_id: refs.get(el),

                    role:
                        explicitRole ||
                        getImplicitRole(el),

                    accessible_name:
                        getAccessibleName(el, label),

                    label,

                    placeholder:
                        normalizeText(
                            el.getAttribute("placeholder")
                        ),

                    visible_text:
                        normalizeText(el.innerText),

                    test_id:
                        normalizeText(
                            el.getAttribute("data-testid")
                        ),

                    attributes: attrs,

                    tag_name:
                        el.tagName.toLowerCase(),

                    element_id:
                        normalizeText(el.id),

                    name:
                        normalizeText(
                            el.getAttribute("name")
                        ),

                    input_type:
                        inputType,

                    visible:
                        isVisible(el),

                    enabled:
                        isEnabled(el),

                    editable:
                        isEditable(el),

                    checked:
                        getChecked(el),

                    selected:
                        getSelected(el),

                    value:
                        getValue(el),

                    aria_expanded:
                        parseNullableBool(
                            el.getAttribute("aria-expanded")
                        ),

                    aria_selected:
                        parseNullableBool(
                            el.getAttribute("aria-selected")
                        ),

                    aria_checked:
                        parseNullableBool(
                            el.getAttribute("aria-checked")
                        ),

                    aria_required:
                        parseNullableBool(
                            el.getAttribute("aria-required")
                        ),

                    aria_invalid:
                        parseNullableBool(
                            el.getAttribute("aria-invalid")
                        ),

                    aria_controls:
                        normalizeText(
                            el.getAttribute("aria-controls")
                        ),

                    aria_describedby:
                        normalizeText(
                            el.getAttribute("aria-describedby")
                        ),

                    aria_labelledby:
                        normalizeText(
                            el.getAttribute("aria-labelledby")
                        ),

                    required:
                        Boolean(
                            "required" in el && el.required
                        ),

                    readonly:
                        Boolean(
                            "readOnly" in el && el.readOnly
                        ),

                    min_length:
                        minLength,

                    max_length:
                        maxLength,

                    pattern:
                        normalizeText(
                            el.getAttribute("pattern")
                        ),

                    min:
                        normalizeText(
                            el.getAttribute("min")
                        ),

                    max:
                        normalizeText(
                            el.getAttribute("max")
                        ),

                    step:
                        normalizeText(
                            el.getAttribute("step")
                        ),

                    form_id:
                        form
                            ? normalizeText(form.id)
                            : null,

                    parent_ref:
                        el.parentElement
                            ? refs.get(el.parentElement) ?? null
                            : null,
                };
            });
        }
        """
    )

    return [
        HtmlElement.model_validate(element)
        for element in raw_elements
        if not interactive_only
        or (
            (
                element["role"] is not None
                and element["role"]
                not in (
                    "form",
                    "log",
                    "list",
                    "listitem",
                    "separator",
                    "presentation",
                    "img",
                    "main",
                )
            )
            and element["visible"] is True
            and element["accessible_name"] != "Toggle flyout"
            and element["accessible_name"] is not None
            and element["form_id"] is not None
        )
    ]


def build_generic_job_application_tools(
    browser_session: BrowserSession, file_set: ApplicationFileSet
) -> list[BaseTool]:
    def current_page() -> Page:
        page = browser_session.page()
        require_greenhouse_document(page)
        return page

    @tool(
        name_or_callable="inspect_page",
        description=(
            "Inspect the current page and return a list of all HTML elements "
            "with their normalized metadata. This includes accessibility, "
            "DOM attributes, and runtime state. The output is a list of "
            "HtmlElement objects."
            "The method always inspects the current page and receives no arguments."
        ),
    )
    @wrap_tool_error
    def inspect_page() -> list[HtmlElement]:
        page = current_page()
        return inspect_page_elements(page, interactive_only=True)

    @tool(
        name_or_callable="get_combobox_options",
        description=(
            "Extract the options from a combobox on the page. "
            "You can specify either the role or the label of the dropdown to locate it."
        ),
    )
    @wrap_tool_error
    def get_combobox_options(
        role: str | None = None,
        label: str | None = None,
        name: str | None = None,
    ) -> DropdownSnapshot:

        page = current_page()
        locator = to_playwright_locator(page, role=role, label=label, name=name)
        return extract_dropdown_options(page, locator)

    @tool(
        name_or_callable="fill_text_input",
        description=(
            "Fill a text input or textarea identified by its label with the specified text."
            "returns the current value of the input after filling."
        ),
    )
    @wrap_tool_error
    def fill_text_input(
        text: str,
        role: str | None = None,
        label: str | None = None,
        name: str | None = None,
    ) -> str:

        page = current_page()
        locator = to_playwright_locator(page, role=role, label=label, name=name)
        locator.click()  # Focus the input
        locator.clear()  # Clear any existing text
        locator.fill(text)
        locator.press("Tab")  # Move focus away to trigger any change events

        current_value = locator.input_value()
        return current_value

    @tool(
        name_or_callable="fill_combobox",
        description=(
            "Select an option from a combobox identified by its label with the specified value."
            "returns the current value of the combobox after selection."
        ),
    )
    @wrap_tool_error
    def fill_combobox(
        option_value: str,
        role: str | None = None,
        label: str | None = None,
        name: str | None = None,
    ) -> str:

        page = current_page()
        locator = to_playwright_locator(page, role=role, label=label, name=name)
        select_dropdown_option(page, locator, option_value)
        current_value = read_combobox_value(locator)
        return current_value

    @tool(
        name_or_callable="upload_resume",
        description=("Upload the resume file to the appropriate file input field on the page."),
    )
    @wrap_tool_error
    def upload_resume() -> str:
        page = current_page()
        upload_greenhouse_resume(page, file_set.resume)
        return "Resume uploaded successfully."

    return [
        inspect_page,
        get_combobox_options,
        fill_text_input,
        fill_combobox,
        upload_resume,
    ]
