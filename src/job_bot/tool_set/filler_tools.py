import base64
import hashlib
import inspect
import json
import random
import re
from collections.abc import Callable
from typing import Any, Literal

from langchain_community.tools import BaseTool, tool
from playwright.sync_api import Frame, Page, expect
from structlog import get_logger

from job_bot.config import settings
from job_bot.data.schemas import DropdownOption, DropdownSnapshot, FormField, PageInspection
from job_bot.openai_client import get_openai_client
from job_bot.utils.browser_tools import BrowserSession, Locator
from job_bot.utils.caching import AppRedisCache


def fill_text_field(
    locator: Locator,
    value: str,
    canonicalizer: Callable[[str], str] | None = None,
) -> None:
    """Replace and verify the value of one editable text control.

    Args:
        locator: A Playwright locator that must resolve to exactly one visible,
            enabled, editable input or textarea.
        value: The text to enter into the control.
        canonicalizer: Optional function applied to both the requested and
            retained strings before verification. Use it when the page may
            reformat a semantically equivalent value, such as a phone number.
    """
    count = locator.count()
    if count != 1:
        raise LookupError(f"Expected exactly one text field, found {count}")

    locator.wait_for(state="visible", timeout=5000)

    if not locator.is_enabled():
        raise ValueError("Text field is disabled")

    if not locator.is_editable():
        raise ValueError("Text field is not editable")

    locator.click()
    locator.press("ControlOrMeta+A")
    locator.press("Backspace")
    for character in value:
        locator.press_sequentially(character, delay=random.randint(35, 110))
    locator.press("Tab")  # Trigger blur/change.

    actual = locator.input_value()
    expected_comparison = canonicalizer(value) if canonicalizer else value
    actual_comparison = canonicalizer(actual) if canonicalizer else actual
    if actual_comparison != expected_comparison:
        raise RuntimeError(f"Field did not retain value: expected={value!r}, actual={actual!r}")


def locate_by_accessible_name(
    page: Page | Frame,
    accessible_name: str,
    role: str | None = None,
) -> Locator:
    """Build an exact locator for a control's accessible identity.

    Args:
        page: The active Playwright page containing the control.
        accessible_name: The complete accessible name or associated label text.
        role: Optional ARIA role. When provided, role-based lookup is used;
            otherwise the control is located by its associated label.
    """
    if role:
        return page.get_by_role(
            role,
            name=accessible_name,
            exact=True,
        )

    return page.get_by_label(
        accessible_name,
        exact=True,
    )


class DropdownError(RuntimeError):
    pass


class OptionNotFoundError(DropdownError):
    pass


class AmbiguousOptionError(DropdownError):
    pass


def extract_dropdown_options(
    page: Page | Frame,
    dropdown: Locator,
    *,
    timeout: float = 5_000,
) -> DropdownSnapshot:
    """Inspect the options currently exposed by one dropdown control.

    Args:
        page: The active Playwright page containing any custom listbox.
        dropdown: A locator resolving to exactly one native ``select`` or ARIA
            ``combobox`` control.
        timeout: Maximum milliseconds for each visibility or state wait.

    Returns:
        A snapshot describing the dropdown kind, available options, and
        associated listbox. An autocomplete may initially contain no options.
    """
    count = dropdown.count()

    if count != 1:
        raise DropdownError(f"Expected exactly one dropdown, found {count}")

    dropdown.wait_for(state="visible", timeout=timeout)

    if not dropdown.is_enabled():
        raise DropdownError("Dropdown is disabled")

    tag = dropdown.evaluate("element => element.tagName.toLowerCase()")

    if tag == "select":
        return _extract_native_options(dropdown)

    role = dropdown.get_attribute("role")

    if role != "combobox":
        raise DropdownError(f"Expected select or combobox, found tag={tag!r}, role={role!r}")

    return _extract_custom_options(
        page,
        dropdown,
        timeout=timeout,
    )


def extract_combobox_options(
    page: Page | Frame,
    dropdown: Locator,
    *,
    timeout: float = 5_000,
) -> DropdownSnapshot:
    """Open an ARIA combobox and retrieve all options exposed by its listbox.

    Unlike a one-time DOM query, this method traverses the listbox's scrollable
    content and accumulates options as virtualized widgets render them. It also
    supports React Select controls, such as Greenhouse's Country field, which
    add ``aria-controls`` only after the combobox is opened.

    Args:
        page: The page or frame containing the combobox and its listbox portal.
        dropdown: A locator resolving to exactly one ARIA ``combobox``.
        timeout: Maximum milliseconds for each visibility, state, or DOM wait.

    Returns:
        A finite-combobox snapshot when options are available, or an incomplete
        autocomplete snapshot when the control requires a search query.
    """
    count = dropdown.count()
    if count != 1:
        raise DropdownError(f"Expected exactly one combobox, found {count}")

    dropdown.wait_for(state="visible", timeout=timeout)
    if not dropdown.is_enabled():
        raise DropdownError("Combobox is disabled")

    tag = dropdown.evaluate("element => element.tagName.toLowerCase()")
    role = dropdown.get_attribute("role")
    if role != "combobox":
        raise DropdownError(f"Expected combobox, found tag={tag!r}, role={role!r}")

    return _extract_custom_options(page, dropdown, timeout=timeout)


def _extract_native_options(
    dropdown: Locator,
) -> DropdownSnapshot:
    """Read options from a native select.

    Args:
        dropdown: A locator for one native ``select`` element already checked
            for visibility and enabled state.
    """
    raw = dropdown.locator("option").evaluate_all(
        """
        options => options.map((option, index) => ({
            index,
            label: (option.label || option.textContent || "").trim(),
            value: option.value,
            element_id: option.id || null,
            disabled: option.disabled,
            selected: option.selected
        }))
        """
    )

    return DropdownSnapshot(
        kind="native_select",
        options=[DropdownOption(**item) for item in raw],
        complete=True,
    )


def _extract_custom_options(
    page: Page | Frame,
    dropdown: Locator,
    *,
    timeout: float,
) -> DropdownSnapshot:
    """Open an ARIA combobox and inspect its controlled listbox.

    Args:
        page: The active page used to resolve the controlled listbox by ID.
        dropdown: A locator for one enabled ARIA ``combobox``.
        timeout: Maximum milliseconds for each open and visibility wait.
    """
    if dropdown.get_attribute("aria-expanded") != "true":
        dropdown.click(timeout=timeout)

    expect(dropdown).to_have_attribute(
        "aria-expanded",
        "true",
        timeout=timeout,
    )

    # Greenhouse/React Select adds aria-controls only after opening.
    listbox_id = dropdown.get_attribute("aria-controls") or dropdown.get_attribute("aria-owns")

    if not listbox_id:
        raise DropdownError("Opened combobox does not expose aria-controls")

    # json.dumps creates a safely quoted CSS attribute value.
    listbox = page.locator(f'[role="listbox"][id={json.dumps(listbox_id)}]')

    if listbox.count() != 1:
        raise DropdownError(f"Could not uniquely resolve listbox {listbox_id!r}")

    expect(listbox).to_be_visible(timeout=timeout)

    options, complete = _read_all_custom_options(listbox, timeout=timeout)

    if not options:
        # For example, Location (City) needs a query before options exist.
        return DropdownSnapshot(
            kind="autocomplete",
            options=[],
            complete=False,
            listbox_id=listbox_id,
        )

    return DropdownSnapshot(
        kind="finite_combobox",
        options=options,
        complete=complete,
        listbox_id=listbox_id,
    )


def _read_all_custom_options(
    listbox: Locator,
    *,
    timeout: float,
) -> tuple[list[DropdownOption], bool | None]:
    """Read all listbox options, including options rendered while scrolling.

    The browser-side loop starts at the top, records each option by a stable
    identity, advances the scrollable listbox to the bottom, and restores its
    original scroll position. This supports both fully rendered React Select
    menus and common windowed/virtualized listboxes.
    """
    result = listbox.evaluate(
        r"""
        async (listbox, timeoutMs) => {
            const clean = value => (value || "").replace(/\s+/g, " ").trim();
            const sleep = milliseconds => new Promise(
                resolve => setTimeout(resolve, milliseconds)
            );
            const nextPaint = () => new Promise(resolve =>
                requestAnimationFrame(() => requestAnimationFrame(resolve))
            );
            const settle = () => Promise.race([nextPaint(), sleep(50)]);
            const optionNodes = () => [...listbox.querySelectorAll('[role="option"]')];
            const candidates = [listbox, ...listbox.querySelectorAll('*')];
            const scroller = candidates.find(element => {
                const style = getComputedStyle(element);
                return element.scrollHeight > element.clientHeight + 1
                    && /(auto|scroll)/.test(style.overflowY);
            }) || listbox;

            // Allow an asynchronously populated finite menu a short settling
            // period without making query-driven autocompletes wait the entire
            // Playwright timeout.
            const populationDeadline = performance.now() + Math.min(timeoutMs, 500);
            while (!optionNodes().length && performance.now() < populationDeadline) {
                if (listbox.getAttribute('aria-busy') === 'false') break;
                await sleep(25);
            }

            const originalScrollTop = scroller.scrollTop;
            const seen = new Map();
            let reachedEnd = true;

            const recordOptions = () => {
                for (const option of optionNodes()) {
                    const ariaSelected = option.getAttribute('aria-selected');
                    const label = clean(
                        option.getAttribute('aria-label')
                        || option.innerText
                        || option.textContent
                    );
                    const value = option.getAttribute('data-value')
                        || option.getAttribute('value')
                        || null;
                    const position = option.getAttribute('aria-posinset');
                    const key = option.id
                        || (position ? `position:${position}` : null)
                        || (value ? `value:${value}` : null)
                        || `label:${label}`;
                    if (!seen.has(key)) {
                        seen.set(key, {
                            label,
                            value,
                            element_id: option.id || null,
                            disabled:
                                option.getAttribute('aria-disabled') === 'true'
                                || option.hasAttribute('disabled'),
                            selected:
                                ariaSelected === 'true'
                                    ? true
                                    : ariaSelected === 'false'
                                        ? false
                                        : null,
                            position: Number(option.getAttribute('aria-posinset')) || null,
                        });
                    }
                }
            };

            try {
                scroller.scrollTop = 0;
                scroller.dispatchEvent(new Event('scroll', {bubbles: true}));
                await settle();
                recordOptions();

                let unchangedRounds = 0;
                for (let attempt = 0; attempt < 500; attempt += 1) {
                    const maximum = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
                    if (scroller.scrollTop >= maximum - 1) break;

                    const previousTop = scroller.scrollTop;
                    const previousSize = seen.size;
                    const step = Math.max(Math.floor(scroller.clientHeight * 0.8), 40);
                    scroller.scrollTop = Math.min(maximum, previousTop + step);
                    scroller.dispatchEvent(new Event('scroll', {bubbles: true}));
                    await settle();
                    recordOptions();

                    if (scroller.scrollTop === previousTop && seen.size === previousSize) {
                        unchangedRounds += 1;
                        if (unchangedRounds >= 3) {
                            reachedEnd = false;
                            break;
                        }
                    } else {
                        unchangedRounds = 0;
                    }
                }

                const maximum = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
                reachedEnd = reachedEnd && scroller.scrollTop >= maximum - 1;
                recordOptions();
            } finally {
                scroller.scrollTop = originalScrollTop;
                scroller.dispatchEvent(new Event('scroll', {bubbles: true}));
            }

            const options = [...seen.values()];
            options.sort((left, right) => {
                if (left.position != null && right.position != null) {
                    return left.position - right.position;
                }
                return 0;
            });

            const declaredSizes = optionNodes()
                .map(option => option.getAttribute('aria-setsize'))
                .filter(Boolean)
                .map(Number)
                .filter(Number.isFinite);
            const declaredSize = declaredSizes.length ? Math.max(...declaredSizes) : null;

            return {
                options: options.map(({position, ...option}, index) => ({
                    index,
                    ...option,
                })),
                complete: reachedEnd && (declaredSize == null || options.length >= declaredSize),
            };
        }
        """,
        timeout,
        timeout=timeout,
    )

    return (
        [DropdownOption.model_validate(item) for item in result["options"]],
        result["complete"],
    )


def _read_custom_options(listbox: Locator) -> list[DropdownOption]:
    """Convert the current ARIA options within a listbox into model objects.

    Args:
        listbox: A locator for the visible ``role=listbox`` container.
    """
    raw = listbox.get_by_role("option").evaluate_all(
        """
        options => options.map((option, index) => {
            const ariaSelected = option.getAttribute("aria-selected");

            return {
                index,
                label: (
                    option.getAttribute("aria-label")
                    || option.innerText
                    || option.textContent
                    || ""
                ).trim(),
                value:
                    option.getAttribute("data-value")
                    || option.getAttribute("value")
                    || null,
                element_id: option.id || null,
                disabled:
                    option.getAttribute("aria-disabled") === "true"
                    || option.hasAttribute("disabled"),
                selected:
                    ariaSelected === "true"
                        ? true
                        : ariaSelected === "false"
                            ? false
                            : null
            };
        })
        """
    )

    return [DropdownOption(**item) for item in raw]


def select_dropdown_option(
    page: Page | Frame,
    dropdown: Locator,
    option_label: str,
    regulator: Callable[[str], str] | None = None,
    *,
    query: str | None = None,
    timeout: float = 5_000,
) -> None:
    """Select one semantic option from a native select or custom combobox.

    Args:
        page: The active Playwright page containing the dropdown and listbox.
        dropdown: A locator resolving to exactly one dropdown control.
        option_label: The desired option's canonical or displayed label.
        regulator: Optional canonicalizer applied to the desired label and all
            displayed labels before matching.
        query: Optional text to type when an autocomplete has no initial
            options. Defaults to ``option_label``; callers may provide a more
            specific query such as city, state, and country.
        timeout: Maximum milliseconds for each dropdown state or option wait.
    """
    snapshot = extract_dropdown_options(
        page,
        dropdown,
        timeout=timeout,
    )

    if snapshot.kind == "autocomplete" and not snapshot.options:
        dropdown.press("ControlOrMeta+A")
        dropdown.press("Backspace")
        dropdown.press_sequentially(
            query or option_label,
            delay=random.randint(35, 110),
        )

        listbox_locator = page.locator(f'[role="listbox"][id={json.dumps(snapshot.listbox_id)}]')
        options_locator = listbox_locator.get_by_role("option")
        expect(options_locator.nth(0)).to_be_visible(timeout=timeout)
        snapshot.options = _read_custom_options(listbox_locator)

    if not snapshot.options:
        raise OptionNotFoundError("Dropdown has no options")

    normalize = regulator or (lambda value: value.strip().casefold())
    normalized_target = normalize(option_label)

    matches = [
        option for option in snapshot.options if normalize(option.label) == normalized_target
    ]

    if not matches and snapshot.kind == "autocomplete":
        matches = [
            option
            for option in snapshot.options
            if normalize(option.label).startswith(f"{normalized_target},")
        ]

    if not matches:
        available = [option.label for option in snapshot.options]
        raise OptionNotFoundError(
            f"No matching option found for {option_label!r}; available options: {available}"
        )

    if len(matches) > 1:
        raise AmbiguousOptionError(
            f"Multiple options match {option_label!r}: {[option.label for option in matches]}"
        )

    match = matches[0]

    if match.disabled:
        raise ValueError(f"Matching option is disabled: {match.label!r}")

    listbox_locator = page.locator(f'[role="listbox"][id={json.dumps(snapshot.listbox_id)}]')

    expect(listbox_locator).to_be_visible(timeout=timeout)

    if match.element_id:
        # Attribute selector avoids having to CSS-escape the ID.
        option_locator = listbox_locator.locator(
            f'[role="option"][id={json.dumps(match.element_id)}]'
        )
    else:
        # nth() counts only elements with role="option", unlike :nth-child().
        option_locator = listbox_locator.get_by_role("option").nth(match.index)

    expect(option_locator).to_be_visible(timeout=timeout)
    expect(option_locator).to_be_enabled(timeout=timeout)

    option_locator.click(timeout=timeout)

    # React Select normally closes the listbox after selection.
    expect(listbox_locator).to_be_hidden(timeout=timeout)
    expect(dropdown).to_have_attribute(
        "aria-expanded",
        "false",
        timeout=timeout,
    )


def _infer_field_key(field: dict[str, Any]) -> str:
    """Infer a common application-field key from live DOM metadata.

    Args:
        field: Raw control metadata produced by :func:`inspect_active_page`,
            including names, labels, element type, and group information.
    """
    name = " ".join(
        str(field.get(key) or "")
        for key in (
            "accessible_name",
            "input_name",
            "element_id",
            "placeholder",
            "group_label",
        )
    ).casefold()
    group = str(field.get("group_label") or "").casefold()
    tag = str(field.get("tag") or "").casefold()
    input_type = str(field.get("input_type") or "").casefold()

    # Links and ordinary buttons are page navigation, social links, upload
    # triggers, or other chrome. Do not classify them as applicant data merely
    # because their text contains words such as "LinkedIn" or "resume".
    if tag == "a":
        return "unknown"

    # Consent questions often mention the applicant's phone number while asking
    # for a Yes/No communications preference. Classify their purpose before the
    # broader contact-field rules inspect words such as "phone" or "telephone".
    if any(marker in name for marker in ("consent", "opt-in", "opt in")) and any(
        marker in name
        for marker in ("communication", "sms", "text message", "phone message", "whatsapp")
    ):
        return "communications_consent"
    if "country" in name and "phone" in group:
        return "phone_country"
    if input_type == "tel":
        return "phone"
    if input_type == "file" and any(marker in name for marker in ("resume", "cv")):
        return "attach_resume_button"
    if input_type == "file" and "cover letter" in name:
        return "attach_cover_letter_button"
    if input_type == "submit" or (
        tag == "button"
        and any(marker in name for marker in ("submit application", "submit my application"))
    ):
        return "submit_button"
    if tag == "button":
        return "unknown"

    if input_type == "email":
        return "email"

    rules = (
        (("first name", "first_name", "firstname"), "first_name"),
        (("last name", "last_name", "lastname"), "last_name"),
        (("email",), "email"),
        (("phone", "telephone"), "phone"),
        (("linkedin",), "linkedin_url"),
        (("github",), "github_url"),
        (("portfolio",), "portfolio_url"),
        (("website",), "website_url"),
        (("address line 1", "address_line_1", "street address"), "address_line_1"),
        (("address line 2", "address_line_2", "apartment", "suite"), "address_line_2"),
        (("postal code", "postal_code", "zip code", "zipcode"), "postal_code"),
        (("sponsorship", "sponsor you", "work permit"), "requires_sponsorship"),
        (("authorized to work", "authorization to work"), "authorized_to_work"),
        (("visa status", "immigration status"), "visa_status"),
        (("salary",), "desired_salary"),
        (
            ("available_start_date", "available to start", "earliest start", "availability date"),
            "available_start_date",
        ),
        (("willing to relocate", "relocation"), "willing_to_relocate"),
        (
            ("how did you hear", "referral source", "job_application[source]", "source_id"),
            "referral_source",
        ),
        (("veteran",), "veteran_status"),
        (("disability",), "disability_status"),
        (("hispanic", "latino"), "is_hispanic_or_latino"),
        (("race", "ethnicity"), "race"),
        (("gender",), "gender"),
        (("privacy consent", "privacy policy"), "privacy_consent"),
        (("terms and conditions", "terms acknowledgement"), "terms_acknowledgement"),
    )
    # Match city as an identifier or word, not as a substring of words such as
    # "ethnicity". Underscores and hyphens are intentionally valid boundaries
    # so Greenhouse identifiers such as ``location_city`` still match.
    if re.search(r"(?<![a-z])city(?![a-z])", name):
        return "city"
    if re.search(r"(?<![a-z])state(?![a-z])", name) and "united states" not in name:
        return "state"
    for needles, field_key in rules:
        if any(needle in name for needle in needles):
            return field_key
    if "country" in name and input_type not in {"checkbox", "radio"}:
        return "country"
    return "unknown"


def _is_application_scope(fields: list[dict[str, Any]]) -> bool:
    """Return whether one document contains a likely job application form."""
    keys = {str(field.get("field_key")) for field in fields}
    identity_count = len(keys & {"first_name", "last_name", "email", "phone"})
    has_material = bool(keys & {"attach_resume_button", "attach_cover_letter_button"})
    has_submit = "submit_button" in keys
    fillable_count = sum(
        field.get("interaction_strategy") not in {"click", "unsupported"}
        and str(field.get("input_type") or "").casefold() != "hidden"
        for field in fields
    )
    form_hint = any(
        any(
            marker in str(field.get(key) or "").casefold()
            for marker in ("application", "greenhouse", "job_app")
        )
        for field in fields
        for key in ("form_id", "form_action", "frame_url")
    )
    return (
        identity_count >= 2
        or (identity_count >= 1 and has_material)
        or (has_submit and fillable_count >= 2)
        or (form_hint and fillable_count >= 3)
    )


def _application_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep controls belonging to the application and classify custom questions."""
    core_form_ids = {
        str(field["form_id"])
        for field in fields
        if field.get("form_id")
        and field.get("field_key") not in {"unknown", "application-irrelevant"}
    }
    result: list[dict[str, Any]] = []
    for field in fields:
        input_type = str(field.get("input_type") or "").casefold()
        strategy = str(field.get("interaction_strategy") or "unsupported")
        has_identity = any(
            field.get(key) for key in ("accessible_name", "input_name", "element_id", "test_id")
        )
        if input_type == "hidden" or not field.get("enabled", True):
            continue
        if not has_identity:
            continue
        if core_form_ids and field.get("form_id") not in core_form_ids:
            continue
        if strategy == "click" and field.get("field_key") != "submit_button":
            continue
        if strategy == "unsupported":
            continue
        if not field.get("visible", True) and input_type not in {"file", "radio", "checkbox"}:
            continue
        if field.get("field_key") == "unknown":
            field["field_key"] = "custom_question"
        result.append(field)
    return result


def field_scope(page: Page, field: FormField) -> Page | Frame:
    """Resolve the Playwright document that owns an inspected field."""
    if not field.frame_url or field.frame_url == page.url:
        return page
    frames = getattr(page, "frames", [])
    if not isinstance(frames, (list, tuple)):
        return page
    exact = [frame for frame in frames if frame.url == field.frame_url]
    if field.frame_name:
        named = [frame for frame in exact if frame.name == field.frame_name]
        if named:
            return named[0]
    return exact[0] if exact else page


def inspect_page(
    page: Page, *, allow_document: Callable[[str], bool] | None = None
) -> PageInspection:
    """Inspect interactive controls in the active Playwright page.

    The browser computes DOM- and accessibility-derived facts in every attached
    frame. No network lookup or language-model inference is involved, so the
    returned roles and element identities describe the documents that will be
    filled.

    Args:
        page: The active Playwright page and its attached frames.

    Returns:
        Validated metadata for every discovered interactive control.
    """
    inspection_script = r"""
        async () => {
          const clean = value => (value || '').replace(/\s+/g, ' ').trim();
          const textByIds = value => clean(value).split(' ').filter(Boolean)
            .map(id => document.getElementById(id))
            .filter(Boolean)
            .map(node => clean(node.innerText || node.textContent));
          const labelsFor = element => {
            const native = element.labels
              ? [...element.labels].map(label => clean(label.innerText || label.textContent))
              : [];
            const referenced = textByIds(element.getAttribute('aria-labelledby'));
            const wrappingLabel = element.closest('label');
            const wrapped = wrappingLabel
              ? [clean(wrappingLabel.innerText || wrappingLabel.textContent)]
              : [];
            return [...new Set([...native, ...referenced, ...wrapped].filter(Boolean))];
          };
          const accessibleName = (element, labels) => clean(
            element.getAttribute('aria-label')
            || labels.join(' ')
            || element.getAttribute('title')
            || element.getAttribute('placeholder')
            || (['BUTTON', 'A'].includes(element.tagName)
              ? element.innerText || element.textContent
              : '')
          ).replace(/\s*\*\s*$/, '');
          const groupFor = element => {
            const group = element.closest('fieldset, [role="group"]') || element.closest(
              '.field, .field-container, .application-question, .question, '
              + '[data-field], [data-testid*="field"]'
            );
            if (!group) return {key: null, label: null, required: false};
            const legend = group.querySelector(':scope > legend, :scope > label, :scope > .label');
            const referenced = textByIds(group.getAttribute('aria-labelledby'));
            return {
              key: group.id || group.getAttribute('name') || null,
              label: clean(
                group.getAttribute('aria-label')
                || referenced.join(' ')
                || (legend && (legend.innerText || legend.textContent))
              ) || null,
              required: group.getAttribute('aria-required') === 'true',
            };
          };
          const controls = document.querySelectorAll(
            'input, textarea, select, button, a[href], [contenteditable="true"], [role="combobox"]'
          );

          const bytesToBase64 = bytes => {
            let binary = '';
            const chunkSize = 0x8000;
            for (let offset = 0; offset < bytes.length; offset += chunkSize) {
              binary += String.fromCharCode(...bytes.subarray(offset, offset + chunkSize));
            }
            return btoa(binary);
          };

          return Promise.all([...new Set(controls)].map(async element => {
            const tag = element.tagName.toLowerCase();
            const role = element.getAttribute('role');
            const type = element.getAttribute('type');
            const labels = labelsFor(element);
            const name = accessibleName(element, labels);
            const group = groupFor(element);
            const isCombobox = role === 'combobox';
            const isNativeSelect = tag === 'select';
            const isContentEditable = element.isContentEditable;
            const interactionStrategy = isNativeSelect ? 'select_native'
              : isCombobox ? 'select_combobox'
              : type === 'radio' ? 'select_radio'
              : type === 'checkbox' ? 'toggle_checkbox'
              : type === 'file' ? 'upload_file'
              : type === 'date' ? 'pick_date'
              : isContentEditable ? 'fill_contenteditable'
              : ['input', 'textarea'].includes(tag) ? 'fill'
              : ['button', 'a'].includes(tag) ? 'click'
              : 'unsupported';
            const controlKind = tag === 'textarea' ? 'textarea'
              : isNativeSelect ? 'select'
              : tag === 'button' || tag === 'a' ? 'button'
              : isContentEditable ? 'contenteditable'
              : tag === 'input' ? 'input'
              : 'unknown';
            const selectedComboboxValue = isCombobox
              ? element.closest('[class*="control"]')?.querySelector('[class*="singleValue"]')
              : null;
            const value = type === 'radio' ? element.getAttribute('value')
              : type === 'checkbox'
              ? Boolean(element.checked)
              : isCombobox && selectedComboboxValue
                ? clean(selectedComboboxValue.innerText || selectedComboboxValue.textContent)
                : 'value' in element ? element.value || null : null;
            const selectedFile = type === 'file' ? element.files?.[0] : null;
            const uploadedFile = selectedFile ? {
              filename: selectedFile.name,
              mime_type: selectedFile.type || 'application/octet-stream',
              size: selectedFile.size,
              content_base64: bytesToBase64(
                new Uint8Array(await selectedFile.arrayBuffer())
              ),
            } : null;

            return {
              interaction_strategy: interactionStrategy,
              control_kind: controlKind,
              element_id: element.id || null,
              input_name: element.getAttribute('name'),
              test_id: element.getAttribute('data-testid'),
              tag,
              role,
              input_type: type,
              accessible_name: name || null,
              labels,
              placeholder: element.getAttribute('placeholder'),
              href: tag === 'a' ? element.href || null : null,
              current_value: value,
              uploaded_file: uploadedFile,
              options: isNativeSelect ? [...element.options].map(option => ({
                label: clean(option.label || option.textContent),
                value: option.value || null,
                selected: option.selected,
                disabled: option.disabled,
              })) : [],
              required: Boolean(
                element.required
                || element.getAttribute('aria-required') === 'true'
                || group.required
                || labels.some(label => /\*\s*$/.test(label))
                || /\*\s*$/.test(group.label || '')
              ),
              visible: Boolean(element.getClientRects().length),
              enabled: !Boolean(
                element.disabled || element.getAttribute('aria-disabled') === 'true'
              ),
              editable: ['input', 'textarea'].includes(tag) || isContentEditable,
              readonly: Boolean(
                element.readOnly || element.getAttribute('aria-readonly') === 'true'
              ),
              checked: type === 'checkbox' || type === 'radio' ? Boolean(element.checked) : null,
              multiple: Boolean(element.multiple),
              form_id: element.form ? element.form.id || null : null,
              form_action: element.form ? element.form.action || null : null,
              group_key: group.key,
              group_label: group.label,
              component: isCombobox && name.toLowerCase().includes('country')
                && (group.label || '').toLowerCase().includes('phone') ? 'phone_country'
                : name.toLowerCase().includes('phone') ? 'phone_number'
                : 'standalone',
              frame_url: window.location.href,
              frame_name: window.name || null,
            };
          }));
        }
        """

    frame_objects = getattr(page, "frames", None)
    targets: list[Any]
    if isinstance(frame_objects, (list, tuple)) and frame_objects:
        targets = list(frame_objects)
    else:
        # Keeps lightweight Page test doubles and older wrappers compatible.
        targets = [page]

    fields_by_document: list[list[dict[str, Any]]] = []
    for target in targets:
        if allow_document is not None and not allow_document(target.url):
            continue
        try:
            raw_fields = target.evaluate(inspection_script)
        except Exception as exc:  # A detached or sandboxed frame must not abort inspection.
            get_logger().debug(
                "Skipping inaccessible frame during form inspection",
                frame_url=getattr(target, "url", None),
                error=str(exc)[:200],
            )
            continue
        if allow_document is not None:
            raw_fields = [field for field in raw_fields if allow_document(field["frame_url"])]
        for raw_field in raw_fields:
            raw_field["field_key"] = _infer_field_key(raw_field)
        fields_by_document.append(raw_fields)

    application_documents = [
        document for document in fields_by_document if _is_application_scope(document)
    ]
    if application_documents:
        raw_fields = [
            field for document in application_documents for field in _application_fields(document)
        ]
    else:
        # On a job-description page, retain visible navigation controls so the
        # readiness agent can find an Apply link without ingesting cookie UI.
        raw_fields = [
            field
            for document in fields_by_document
            for field in document
            if field.get("visible", True)
            and field.get("enabled", True)
            and str(field.get("input_type") or "").casefold() != "hidden"
        ]

    fields: list[FormField] = []
    for raw_field in raw_fields:
        uploaded_file = raw_field.get("uploaded_file")
        if uploaded_file is not None:
            uploaded_file["content"] = base64.b64decode(
                uploaded_file.pop("content_base64"),
                validate=True,
            )
        fields.append(FormField.model_validate(raw_field))
    page_url = page.url if isinstance(page.url, str) else ""
    if not page_url:
        page_url = next((field.frame_url for field in fields if field.frame_url), "")
    return PageInspection(form_fields=fields, url=page_url)


def _dropdown_option_cache_key(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> str:
    """Build a key for one dropdown, requested value, and page URL."""
    bound = inspect.signature(func).bind(*args, **kwargs)
    payload = json.dumps(
        {
            "url": bound.arguments["page"].url,
            "locator": str(bound.arguments["locator"]),
            "expected_value": bound.arguments["expected_value"],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return f"dropdown_option_{hashlib.sha256(payload.encode()).hexdigest()}"


@AppRedisCache.cached(key_builder=_dropdown_option_cache_key, ttl=60 * 60 * 24 * 7)
def llm_infer_correct_dropdown_option(
    page: Page | Frame,
    locator: Locator,
    expected_value: str,
) -> str | None:
    """Use an LLM to infer the correct option for a dropdown.

    Args:
        page: The active Playwright page containing the dropdown.
        locator: A locator resolving to exactly one native select or ARIA
            combobox.
        expected_value: The canonical value that should be selected, such as
            "United States" or "California".

    Returns:
        The label of the inferred option, or None if no match could be found.
    """
    model = get_openai_client()
    dropdown_options = extract_dropdown_options(page, locator)
    resp = model.responses.create(
        model=settings().JOB_BOT_LLM_MODEL,
        input=[
            {
                "role": "system",
                "content": (
                    "You are an expert in playwright browser automation and web accessibility. "
                    "You are given a dropdown control with a set of options. "
                    "You are also given a canonical value that should be selected. "
                    "Your task is to determine which option best matches the canonical value. "
                    "Return only the label of the best matching option, or 'None' if no match."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Given the canonical value '{expected_value}', "
                    f"and the following dropdown options: {dropdown_options.options}, "
                    "which option should be selected? "
                    "Return only the label of the best matching option, or 'None' if no match."
                ),
            },
        ],
    )

    inferred_option = resp.output_text.strip()
    if not inferred_option or inferred_option.casefold() == "none":
        return None

    return inferred_option


def build_greenhouse_tools(
    browser_session: BrowserSession, mode: Literal["read", "write", "read_write"] = "read_write"
) -> list[BaseTool]:
    """Build a set of LangChain tools for filling a Greenhouse application.

    Args:
        browser_session: The active Playwright browser session used to fill
            the application. The tools will use this session to interact with
            the page.
    Returns:
        A list of LangChain tools that can be used to fill the application.
    """

    @tool(
        name_or_callable="inspect_page",
        description=(
            "Inspect the current page and return a JSON representation of all "
            "interactive form fields, including their accessible names, types, "
        ),
    )
    def inspect_page_tool() -> PageInspection:
        return inspect_page(browser_session.page())

    @tool(
        name_or_callable="fill_text_field",
        description=(
            "Fill a text field identified by its accessible name with the given value. "
            "The accessible name is the label or aria-label of the field. "
            "This tool will locate the field, fill it with the value, and verify that "
            "the value was retained. If the field is not found or not editable, it will "
            "raise an error."
        ),
    )
    def fill_text_field_tool(
        accessible_name: str,
        value: str,
    ) -> None:
        locator = locate_by_accessible_name(browser_session.page(), accessible_name)
        fill_text_field(locator, value)

    if mode == "read":
        return [inspect_page_tool]
    if mode == "write":
        return [fill_text_field_tool]
    return [inspect_page_tool, fill_text_field_tool]
