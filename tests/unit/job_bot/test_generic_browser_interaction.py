from types import SimpleNamespace
from unittest.mock import Mock

from job_bot.data.schemas import ApplicationFileSet
from job_bot.tool_set.generic_browser_interaction import (
    build_generic_job_application_tools,
    inspect_page_elements,
    read_combobox_value,
    to_playwright_locator,
)


class FakeLocator:
    def __init__(self, elements: list[dict[str, object]]) -> None:
        self.elements = elements

    def evaluate_all(self, script: str) -> list[dict[str, object]]:
        assert "getAccessibleName" in script
        return self.elements


class FakePage:
    def __init__(self, elements: list[dict[str, object]]) -> None:
        self.elements = elements
        self.selector: str | None = None

    def locator(self, selector: str) -> FakeLocator:
        self.selector = selector
        return FakeLocator(self.elements)


def _raw_element(**overrides: object) -> dict[str, object]:
    element: dict[str, object] = {
        "role": "combobox",
        "accessible_name": "Pronouns *",
        "label": "Pronouns *",
        "tag_name": "input",
        "element_id": "question_123",
        "name": None,
        "input_type": "text",
        "attributes": {
            "id": "question_123",
            "role": "combobox",
            "aria-labelledby": "question_123-label",
        },
        "visible": True,
        "enabled": True,
        "editable": True,
        "value": "",
        "required": True,
        "readonly": False,
        "form_id": "application-form",
    }
    element.update(overrides)
    return element


def test_inspect_page_elements_returns_current_element_schema() -> None:
    page = FakePage([_raw_element()])

    elements = inspect_page_elements(page)  # type: ignore[arg-type]

    assert page.selector == "*"
    assert len(elements) == 1
    pronouns = elements[0]
    assert pronouns.accessible_name == "Pronouns *"
    assert pronouns.element_id == "question_123"
    assert pronouns.label == "Pronouns *"
    assert pronouns.required is True
    assert pronouns.attributes["aria-labelledby"] == "question_123-label"


def test_interactive_mode_filters_non_actionable_elements() -> None:
    page = FakePage(
        [
            _raw_element(),
            _raw_element(role="list", accessible_name="Questions", tag_name="ul"),
            _raw_element(accessible_name="Hidden field", visible=False),
            _raw_element(accessible_name="Toggle flyout"),
            _raw_element(accessible_name="Outside form", form_id=None),
        ]
    )

    elements = inspect_page_elements(page)  # type: ignore[arg-type]

    assert [element.accessible_name for element in elements] == ["Pronouns *"]


def test_non_interactive_mode_returns_every_inspected_dom_element() -> None:
    page = FakePage(
        [
            _raw_element(),
            _raw_element(
                role="list",
                accessible_name="Questions",
                tag_name="ul",
                visible=False,
                form_id=None,
            ),
        ]
    )

    elements = inspect_page_elements(  # type: ignore[arg-type]
        page,
        interactive_only=False,
    )

    assert page.selector == "*"
    assert [element.tag_name for element in elements] == ["input", "ul"]


def test_read_combobox_value_reads_rendered_selection_not_search_input() -> None:
    locator = Mock()
    locator.evaluate.return_value = "United States +1"
    locator.input_value.return_value = ""

    result = read_combobox_value(locator)

    assert result == "United States +1"
    locator.evaluate.assert_called_once()
    locator.input_value.assert_not_called()


def test_to_playwright_locator_prefers_role_and_accessible_name() -> None:
    page = Mock()
    expected = Mock()
    page.get_by_role.return_value = expected

    result = to_playwright_locator(
        page,
        role="combobox",
        label="Country*",
        name="Country",
    )

    assert result is expected
    page.get_by_role.assert_called_once_with("combobox", name="Country")
    page.get_by_label.assert_not_called()


def test_fill_combobox_returns_rendered_selected_value(monkeypatch) -> None:
    locator = Mock()
    page = Mock()
    page.url = "https://job-boards.greenhouse.io/example/jobs/123"
    page.get_by_role.return_value = locator
    browser_session = SimpleNamespace(page=Mock(return_value=page))
    select_option = Mock()
    read_value = Mock(return_value="Canada +1")
    monkeypatch.setattr(
        "job_bot.tool_set.generic_browser_interaction.select_dropdown_option",
        select_option,
    )
    monkeypatch.setattr(
        "job_bot.tool_set.generic_browser_interaction.read_combobox_value",
        read_value,
    )
    tools = build_generic_job_application_tools(
        browser_session,  # type: ignore[arg-type]
        ApplicationFileSet(),
    )
    fill_combobox = next(tool for tool in tools if tool.name == "fill_combobox")

    result = fill_combobox.invoke(
        {
            "option_value": "Canada +1",
            "role": "combobox",
            "name": "Country",
        }
    )

    assert result == "Canada +1"
    select_option.assert_called_once_with(page, locator, "Canada +1")
    read_value.assert_called_once_with(locator)
    assert "locator_suggestion" not in fill_combobox.args_schema.model_fields
