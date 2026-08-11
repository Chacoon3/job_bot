import re
from inspect import signature
from types import SimpleNamespace
from unittest.mock import Mock

from job_bot.data.schemas import DropdownSnapshot
from job_bot.tool_set.filler_tools import (
    _dropdown_option_cache_key,
    _infer_field_key,
    extract_combobox_options,
    extract_dropdown_options,
    fill_text_field,
    inspect_page,
    llm_infer_correct_dropdown_option,
    select_dropdown_option,
)


def _combobox(
    *,
    expanded: bool = False,
    controls: str | None = "react-select-country-listbox",
    owns: str | None = None,
) -> Mock:
    dropdown = Mock()
    dropdown.count.return_value = 1
    dropdown.is_enabled.return_value = True
    dropdown.evaluate.return_value = "input"
    attributes = {
        "role": "combobox",
        "aria-expanded": "true" if expanded else "false",
        "aria-controls": controls,
        "aria-owns": owns,
    }
    dropdown.get_attribute.side_effect = attributes.get
    return dropdown


def test_extract_combobox_options_has_dropdown_options_signature() -> None:
    assert signature(extract_combobox_options) == signature(extract_dropdown_options)


def test_extract_combobox_options_reads_all_country_options(monkeypatch) -> None:
    dropdown = _combobox()
    page = Mock()
    listbox = Mock()
    listbox.count.return_value = 1
    raw_options = [
        {
            "index": index,
            "label": label,
            "value": None,
            "element_id": f"react-select-country-option-{index}",
            "disabled": False,
            "selected": False,
        }
        for index, label in enumerate(
            ["United States +1", "Afghanistan +93", "Åland Islands +358"]
            + [f"Country {index}" for index in range(3, 244)]
        )
    ]
    listbox.evaluate.return_value = {"options": raw_options, "complete": True}
    page.locator.return_value = listbox
    assertion = SimpleNamespace(to_have_attribute=Mock(), to_be_visible=Mock())
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.expect",
        Mock(return_value=assertion),
    )

    snapshot = extract_combobox_options(page, dropdown)

    assert snapshot.kind == "finite_combobox"
    assert snapshot.complete is True
    assert snapshot.listbox_id == "react-select-country-listbox"
    assert len(snapshot.options) == 244
    assert [option.label for option in snapshot.options[:3]] == [
        "United States +1",
        "Afghanistan +93",
        "Åland Islands +358",
    ]
    dropdown.click.assert_called_once_with(timeout=5_000)
    page.locator.assert_called_once_with('[role="listbox"][id="react-select-country-listbox"]')
    listbox.evaluate.assert_called_once()
    assert listbox.evaluate.call_args.kwargs["timeout"] == 5_000


def test_extract_combobox_options_supports_open_aria_owned_autocomplete(monkeypatch) -> None:
    dropdown = _combobox(
        expanded=True,
        controls=None,
        owns="city-results",
    )
    page = Mock()
    listbox = Mock()
    listbox.count.return_value = 1
    listbox.evaluate.return_value = {"options": [], "complete": True}
    page.locator.return_value = listbox
    assertion = SimpleNamespace(to_have_attribute=Mock(), to_be_visible=Mock())
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.expect",
        Mock(return_value=assertion),
    )

    snapshot = extract_combobox_options(page, dropdown, timeout=750)

    assert snapshot == DropdownSnapshot(
        kind="autocomplete",
        options=[],
        complete=False,
        listbox_id="city-results",
    )
    dropdown.click.assert_not_called()


def test_fill_text_field_accepts_canonical_phone_match() -> None:
    locator = Mock()
    locator.count.return_value = 1
    locator.is_enabled.return_value = True
    locator.is_editable.return_value = True
    locator.input_value.return_value = "(301) 742-4626"

    (
        fill_text_field(
            locator,
            "301-742-4626",
            canonicalizer=lambda value: re.sub(r"\D", "", value),
        )
    )


def test_infer_field_key_treats_phone_sms_prompt_as_communications_consent() -> None:
    field_key = _infer_field_key(
        {
            "accessible_name": (
                "By selecting YES, I consent to receive recruiting SMS messages from "
                "PerfectServe at the phone number provided on my job application."
            ),
            "input_name": "question_123",
            "element_id": "question_123",
            "input_type": "text",
            "interaction_strategy": "select_combobox",
        }
    )

    assert field_key == "communications_consent"


def test_infer_field_key_does_not_treat_ethnicity_as_city() -> None:
    field_key = _infer_field_key(
        {
            "accessible_name": "Are you Hispanic/Latino?",
            "input_name": "job_application[ethnicity]",
            "element_id": "job_application_ethnicity",
            "input_type": "text",
            "interaction_strategy": "select_combobox",
        }
    )

    assert field_key == "is_hispanic_or_latino"


def test_infer_field_key_recognizes_city_identifier_boundaries() -> None:
    assert _infer_field_key({"input_name": "job_application[location_city]"}) == "city"


def test_infer_field_key_does_not_classify_social_link_as_candidate_profile() -> None:
    assert (
        _infer_field_key(
            {
                "tag": "a",
                "accessible_name": "Company LinkedIn page",
                "href": "https://linkedin.com/company/example",
            }
        )
        == "unknown"
    )


def test_infer_field_key_supports_common_greenhouse_address_fields() -> None:
    assert _infer_field_key({"input_name": "job_application[address_line_1]"}) == "address_line_1"
    assert _infer_field_key({"accessible_name": "State"}) == "state"
    assert _infer_field_key({"accessible_name": "ZIP Code"}) == "postal_code"


def test_infer_field_key_treats_country_checkbox_group_as_custom() -> None:
    assert (
        _infer_field_key(
            {
                "accessible_name": "Canada",
                "input_name": "question_123[]",
                "input_type": "checkbox",
                "group_label": "Select all countries where you anticipate working",
            }
        )
        == "unknown"
    )


def test_infer_field_key_does_not_confuse_employment_start_date_with_availability() -> None:
    assert _infer_field_key({"accessible_name": "Start date month"}) == "unknown"
    assert _infer_field_key({"accessible_name": "When are you available to start?"}) == (
        "available_start_date"
    )


def test_infer_field_key_only_classifies_resume_file_input_as_attachment() -> None:
    resume_group = "Resume/CV*"

    assert (
        _infer_field_key(
            {
                "accessible_name": "Attach",
                "element_id": "resume",
                "input_type": "file",
                "tag": "input",
                "group_label": resume_group,
            }
        )
        == "attach_resume_button"
    )

    for button_name in ("Attach", "Dropbox", "Google Drive", "Enter manually"):
        assert (
            _infer_field_key(
                {
                    "accessible_name": button_name,
                    "input_type": "button",
                    "tag": "button",
                    "group_label": resume_group,
                }
            )
            == "unknown"
        )


def test_inspect_page_decodes_selected_file_content() -> None:
    page = Mock()
    page.evaluate.return_value = [
        {
            "tag": "input",
            "input_type": "file",
            "interaction_strategy": "upload_file",
            "control_kind": "input",
            "element_id": "resume",
            "accessible_name": "Attach",
            "group_label": "Resume/CV",
            "current_value": r"C:\fakepath\resume.pdf",
            "required": True,
            "uploaded_file": {
                "filename": "resume.pdf",
                "mime_type": "application/pdf",
                "size": 12,
                "content_base64": "cmVzdW1lIGJ5dGVz",
            },
        }
    ]

    inspection = inspect_page(page)
    field = inspection.form_fields[0]

    assert field.field_key == "attach_resume_button"
    assert field.uploaded_file is not None
    assert field.uploaded_file.filename == "resume.pdf"
    assert field.uploaded_file.content == b"resume bytes"
    assert field.required


def test_dropdown_option_cache_key_uses_bound_arguments() -> None:
    def infer(page, locator, expected_value):
        raise AssertionError("The cache key builder must not call the function")

    page = SimpleNamespace(url="https://boards.example/jobs/123")

    positional_key = _dropdown_option_cache_key(
        infer,
        (page, "get_by_label('Location')", "New York"),
        {},
    )
    keyword_key = _dropdown_option_cache_key(
        infer,
        (),
        {
            "page": page,
            "locator": "get_by_label('Location')",
            "expected_value": "New York",
        },
    )
    different_value_key = _dropdown_option_cache_key(
        infer,
        (page, "get_by_label('Location')", "Boston"),
        {},
    )

    assert positional_key == keyword_key
    assert positional_key != different_value_key


def test_llm_dropdown_inference_returns_generated_output(monkeypatch) -> None:
    response = SimpleNamespace(
        output_text="  New York, New York, United States  ",
        text=object(),
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(create=Mock(return_value=response)),
    )
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.get_openai_client",
        Mock(return_value=client),
    )
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.extract_dropdown_options",
        Mock(return_value=DropdownSnapshot(kind="autocomplete", options=[])),
    )

    infer_without_cache = llm_infer_correct_dropdown_option.__wrapped__
    result = infer_without_cache(Mock(), Mock(), "New York")

    assert result == "New York, New York, United States"


def test_llm_dropdown_inference_converts_none_sentinel(monkeypatch) -> None:
    response = SimpleNamespace(output_text="None")
    client = SimpleNamespace(
        responses=SimpleNamespace(create=Mock(return_value=response)),
    )
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.get_openai_client",
        Mock(return_value=client),
    )
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.extract_dropdown_options",
        Mock(return_value=DropdownSnapshot(kind="autocomplete", options=[])),
    )

    infer_without_cache = llm_infer_correct_dropdown_option.__wrapped__
    result = infer_without_cache(Mock(), Mock(), "Unknown")

    assert result is None


def test_select_dropdown_option_queries_an_empty_autocomplete(monkeypatch) -> None:
    dropdown = Mock()
    page = Mock()
    listbox = Mock()
    options = Mock()
    option = Mock()
    options.nth.return_value = option
    options.evaluate_all = Mock(
        return_value=[
            {
                "index": 0,
                "label": "New York, New York, United States",
                "value": None,
                "element_id": None,
                "disabled": False,
                "selected": False,
            }
        ]
    )
    listbox.get_by_role.return_value = options
    page.locator.return_value = listbox

    assertion = SimpleNamespace(
        to_be_visible=Mock(),
        to_be_enabled=Mock(),
        to_be_hidden=Mock(),
        to_have_attribute=Mock(),
    )
    monkeypatch.setattr(
        "job_bot.tool_set.filler_tools.extract_dropdown_options",
        Mock(
            return_value=DropdownSnapshot(
                kind="autocomplete",
                options=[],
                complete=False,
                listbox_id="location-listbox",
            )
        ),
    )
    monkeypatch.setattr("job_bot.tool_set.filler_tools.expect", Mock(return_value=assertion))

    (
        select_dropdown_option(
            page,
            dropdown,
            "New York",
            query="New York, NY, United States",
        )
    )

    dropdown.press_sequentially.assert_called_once()
    assert dropdown.press_sequentially.call_args.args[0] == "New York, NY, United States"
    option.click.assert_called_once_with(timeout=5_000)
