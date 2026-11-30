from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from job_bot.agent.application_agent import ApplicationReadyAnswer
from job_bot.applier.greenhouse_applier import (
    GreenHouseApplier,
    _greenhouse_embed_candidates,
    _has_correct_value,
    _is_submission_response,
)
from job_bot.data.schemas import FormField, FormOption, InspectedFile, UploadableFile
from job_bot.exceptions import IncompleteApplicationError
from job_bot.greenhouse.browser import is_greenhouse_board_url


def _field(**overrides: object) -> FormField:
    values: dict[str, object] = {
        "tag": "input",
        "field_key": "first_name",
        "interaction_strategy": "fill",
    }
    values.update(overrides)
    return FormField(**values)


def test_greenhouse_embed_candidates_resolves_coinbase_wrapper_url() -> None:
    assert _greenhouse_embed_candidates(
        "https://www.coinbase.com/careers/positions/7997420?gh_jid=7997420,"
    )[0] == (
        "https://job-boards.greenhouse.io/embed/job_app?"
        "token=7997420&for=coinbase&gh_jid=7997420"
    )


def test_open_application_page_uses_working_direct_greenhouse_form(monkeypatch) -> None:
    page = Mock()
    page.url = "https://job-boards.greenhouse.io/embed/job_app?token=7997420"
    page.goto.return_value = SimpleNamespace(status=200)
    browser_session = Mock()
    browser_session.page.return_value = page
    inspection = SimpleNamespace(
        form_fields=[
            _field(field_key="first_name"),
            _field(field_key="email"),
            _field(field_key="submit_button"),
        ]
    )
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.inspect_page",
        Mock(return_value=inspection),
    )
    filler = GreenHouseApplier(
        Mock(),
        Mock(),
        "https://www.coinbase.com/careers/positions/7997420?gh_jid=7997420",
    )

    filler.open_application_page(browser_session)

    page.goto.assert_called_once_with(
        "https://job-boards.greenhouse.io/embed/job_app?"
        "token=7997420&for=coinbase&gh_jid=7997420",
        wait_until="domcontentloaded",
    )
    page.wait_for_timeout.assert_called_once_with(1500)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/job",
        "http://job-boards.greenhouse.io/example/jobs/123",
        "https://job-boards.greenhouse.io.example.com/example/jobs/123",
        "https://job-boards.greenhouse.io:8443/example/jobs/123",
    ],
)
def test_open_application_page_rejects_unapproved_origins(url) -> None:
    page = Mock()
    browser_session = Mock()
    browser_session.page.return_value = page
    filler = GreenHouseApplier(Mock(), Mock(), url)

    with pytest.raises(IncompleteApplicationError, match="hosted Greenhouse form"):
        filler.open_application_page(browser_session)

    page.goto.assert_not_called()


def test_open_application_page_rejects_redirect_to_unapproved_destination() -> None:
    page = Mock(url="https://example.com/job")
    page.goto.return_value.status = 200
    browser_session = Mock()
    browser_session.page.return_value = page
    filler = GreenHouseApplier(Mock(), Mock(), "https://job-boards.greenhouse.io/example/jobs/123")

    with pytest.raises(IncompleteApplicationError, match="hosted Greenhouse form"):
        filler.open_application_page(browser_session)


def test_hosted_application_blocks_unapproved_frame_before_filling(monkeypatch) -> None:
    page = Mock(url="https://job-boards.greenhouse.io/example/jobs/123")
    frame = SimpleNamespace(url="https://example.com/frame", name="form")
    page.frames = [frame]
    filler = GreenHouseApplier(Mock(), Mock(), page.url)
    filler.browser_session = Mock()
    filler.browser_session.page.return_value = page
    locate = Mock()
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.locate_by_accessible_name", locate)

    with pytest.raises(IncompleteApplicationError, match="hosted Greenhouse form"):
        filler.fill(_field(frame_url=frame.url, frame_name=frame.name), "Ada")

    locate.assert_not_called()


def test_select_radio_checks_only_the_matching_option(monkeypatch) -> None:
    page = Mock(url="https://job-boards.greenhouse.io/example/jobs/123")
    filler = GreenHouseApplier(Mock(), Mock(), page.url)
    filler.browser_session = Mock()
    filler.browser_session.page.return_value = page
    locate = Mock()
    checked_assertion = Mock()
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.locate_by_accessible_name", locate)
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.expect", Mock(return_value=checked_assertion)
    )
    yes = _field(
        field_key="authorized_to_work",
        interaction_strategy="select_radio",
        accessible_name="Yes",
        input_name="authorization",
        required=True,
    )
    no = yes.model_copy(update={"accessible_name": "No"})

    filler.select_radio(no, "yes")
    filler.select_radio(yes, "yes")

    locate.assert_called_once_with(page, "Yes", "radio")
    locate.return_value.check.assert_called_once_with()
    checked_assertion.to_be_checked.assert_called_once_with()


def test_verify_radio_answers_checks_a_required_group_once() -> None:
    user = SimpleNamespace(authorized_to_work="yes")
    filler = GreenHouseApplier(Mock(), user, "https://job-boards.greenhouse.io/example/jobs/123")
    yes = _field(
        field_key="authorized_to_work",
        interaction_strategy="select_radio",
        accessible_name="Yes",
        input_name="authorization",
        required=True,
        checked=True,
    )
    no = yes.model_copy(update={"accessible_name": "No", "checked": False})

    assert not filler._incorrect_radio_groups([yes, no])
    yes.checked, no.checked = False, True
    assert list(filler._incorrect_radio_groups([yes, no]).values()) == ["authorization"]


def test_greenhouse_url_check_rejects_credentials_and_accepts_legacy_host() -> None:
    assert is_greenhouse_board_url("https://boards.greenhouse.io/example/jobs/123")
    assert not is_greenhouse_board_url("https://user@boards.greenhouse.io/example/jobs/123")


def test_has_correct_value_requires_the_rendered_value_to_match() -> None:
    assert _has_correct_value(_field(current_value="Ada"), "Ada")
    assert not _has_correct_value(_field(current_value="Grace"), "Ada")
    assert not _has_correct_value(_field(current_value=None), "Ada")


def test_has_correct_value_compares_phone_numbers_in_canonical_format() -> None:
    field = _field(field_key="phone", input_type="tel", current_value="212-555-0198")

    assert _has_correct_value(field, "(212) 555-0198")
    assert _has_correct_value(field, "2125550198")
    assert not _has_correct_value(field, "2125550199")


def test_has_correct_value_ignores_non_application_elements() -> None:
    field = _field(field_key="application-irrelevant", current_value=None)

    assert _has_correct_value(field, None)


def test_has_correct_value_ignores_action_buttons_without_values() -> None:
    field = _field(
        tag="button",
        field_key="submit_button",
        interaction_strategy="click",
        current_value=None,
    )

    assert _has_correct_value(field, None)


def test_has_correct_value_checks_the_selected_dropdown_option_semantically() -> None:
    field = _field(
        tag="select",
        field_key="authorized_to_work",
        interaction_strategy="select_native",
        current_value="1",
        options=[FormOption(label="Yes, I am authorized", value="1", selected=True)],
    )

    assert _has_correct_value(field, "yes")
    assert not _has_correct_value(field, "no")


def test_has_correct_value_canonicalizes_current_dropdown_value() -> None:
    field = _field(
        tag="select",
        field_key="country",
        interaction_strategy="select_native",
        current_value="US",
    )

    assert _has_correct_value(field, "United States")
    assert not _has_correct_value(field, "United Kingdom")


def test_has_correct_value_accepts_selected_location_for_city() -> None:
    field = _field(
        role="combobox",
        field_key="city",
        interaction_strategy="select_combobox",
        current_value="New York, New York, United States",
    )

    assert _has_correct_value(field, "New York")
    assert not _has_correct_value(field, "York")


def test_has_correct_value_checks_boolean_controls() -> None:
    checked = _field(
        field_key="privacy_consent",
        interaction_strategy="toggle_checkbox",
        input_type="checkbox",
        checked=True,
        current_value=True,
    )

    assert _has_correct_value(checked, True)
    assert not _has_correct_value(checked, False)


def test_has_correct_value_compares_uploaded_file_content() -> None:
    expected = UploadableFile(
        filename="expected.pdf",
        content=b"same PDF bytes",
        mime_type="application/pdf",
    )
    field = _field(
        field_key="attach_resume_button",
        interaction_strategy="upload_file",
        input_type="file",
        current_value=r"C:\fakepath\different-name.pdf",
        uploaded_file=InspectedFile(
            filename="different-name.pdf",
            content=b"same PDF bytes",
            mime_type="application/pdf",
            size=14,
        ),
    )

    assert _has_correct_value(field, expected)


def test_has_correct_value_rejects_missing_or_different_uploaded_content() -> None:
    expected = UploadableFile(
        filename="resume.pdf",
        content=b"expected bytes",
        mime_type="application/pdf",
    )
    missing = _field(
        field_key="attach_resume_button",
        interaction_strategy="upload_file",
        input_type="file",
    )
    different = missing.model_copy(
        update={
            "uploaded_file": InspectedFile(
                filename="resume.pdf",
                content=b"different bytes",
                mime_type="application/pdf",
                size=15,
            )
        }
    )

    assert not _has_correct_value(missing, expected)
    assert not _has_correct_value(different, expected)


def test_has_correct_value_rejects_missing_required_upload() -> None:
    field = _field(
        field_key="attach_resume_button",
        interaction_strategy="upload_file",
        input_type="file",
        required=True,
    )

    assert not _has_correct_value(field, None)


def test_submission_response_accepts_form_post_transport_types() -> None:
    for resource_type in ("document", "fetch", "xhr"):
        response = MagicMock()
        response.request.method = "POST"
        response.request.resource_type = resource_type

        assert _is_submission_response(response)


def test_submission_response_rejects_non_post_or_background_resources() -> None:
    get_response = MagicMock()
    get_response.request.method = "GET"
    get_response.request.resource_type = "document"
    image_response = MagicMock()
    image_response.request.method = "POST"
    image_response.request.resource_type = "image"

    assert not _is_submission_response(get_response)
    assert not _is_submission_response(image_response)


def test_ensure_on_application_page_supports_link_or_button(monkeypatch) -> None:
    page = Mock()
    page.url = "https://job-boards.greenhouse.io/example/jobs/123"
    browser_session = Mock()
    browser_session.page.return_value = page
    link_locator = MagicMock()
    button_locator = MagicMock()
    combined_locator = MagicMock()
    visible_locator = MagicMock()
    application_page_control = MagicMock()
    link_locator.or_.return_value = combined_locator
    combined_locator.filter.return_value = visible_locator
    visible_locator.first = application_page_control
    locate = Mock(side_effect=[link_locator, button_locator])
    visible_assertion = SimpleNamespace(to_be_visible=Mock())

    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.inspect_page",
        Mock(return_value=SimpleNamespace(form_fields=[])),
    )
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.agent_check_application_ready",
        Mock(
            return_value=ApplicationReadyAnswer(
                status="not_ready",
                accessible_name="Apply now",
            )
        ),
    )
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.locate_by_accessible_name", locate)
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.expect",
        Mock(return_value=visible_assertion),
    )
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.time.sleep", Mock())

    filler = GreenHouseApplier(Mock(), Mock(), page.url)
    filler.ensure_on_application_page(browser_session)

    assert locate.call_args_list == [
        ((page, "Apply now", "link"),),
        ((page, "Apply now", "button"),),
    ]
    link_locator.or_.assert_called_once_with(button_locator)
    combined_locator.filter.assert_called_once_with(visible=True)
    visible_assertion.to_be_visible.assert_called_once_with(timeout=5000)
    application_page_control.click.assert_called_once_with()
