from types import SimpleNamespace
from unittest.mock import Mock

from job_bot.applier.greenhouse_applier import GreenHouseApplier
from job_bot.data.schemas import FormField


def test_greenhouse_filler_uses_the_active_page(monkeypatch) -> None:
    locator = Mock()
    page = Mock()
    page.url = "https://job-boards.greenhouse.io/example/jobs/123"
    browser_session = Mock()
    browser_session.page.return_value = page
    field = FormField(
        tag="input",
        interaction_kind="text",
        input_type="text",
        accessible_name="First Name",
        required=True,
        editable=True,
    )
    locate = Mock(return_value=locator)
    fill_text = Mock()
    visible_assertion = SimpleNamespace(to_be_visible=Mock())
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.locate_by_accessible_name", locate)
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.fill_text_field", fill_text)
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.expect",
        Mock(return_value=visible_assertion),
    )

    filler = GreenHouseApplier(Mock(), Mock(), page.url)
    filler.browser_session = browser_session

    (filler.fill(field, "Zizheng"))

    browser_session.page.assert_called_once_with()
    locate.assert_called_once_with(page, "First Name", None)
    visible_assertion.to_be_visible.assert_called_once_with(timeout=5000)
    fill_text.assert_called_once_with(locator, "Zizheng")


def test_greenhouse_filler_uses_the_inspected_child_frame(monkeypatch) -> None:
    locator = Mock()
    child_frame = SimpleNamespace(
        url="https://job-boards.greenhouse.io/embed/job_app?token=123",
        name="greenhouse",
    )
    page = Mock()
    page.url = "https://job-boards.greenhouse.io/example/jobs/123"
    page.frames = [SimpleNamespace(url=page.url, name=""), child_frame]
    browser_session = Mock()
    browser_session.page.return_value = page
    field = FormField(
        tag="input",
        input_type="text",
        accessible_name="First Name",
        frame_url=child_frame.url,
        frame_name=child_frame.name,
        required=True,
        editable=True,
    )
    locate = Mock(return_value=locator)
    fill_text = Mock()
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.locate_by_accessible_name", locate)
    monkeypatch.setattr("job_bot.applier.greenhouse_applier.fill_text_field", fill_text)
    monkeypatch.setattr(
        "job_bot.applier.greenhouse_applier.expect",
        Mock(return_value=SimpleNamespace(to_be_visible=Mock())),
    )
    filler = GreenHouseApplier(Mock(), Mock(), page.url)
    filler.browser_session = browser_session

    filler.fill(field, "Zizheng")

    locate.assert_called_once_with(child_frame, "First Name", None)
    fill_text.assert_called_once_with(locator, "Zizheng")
