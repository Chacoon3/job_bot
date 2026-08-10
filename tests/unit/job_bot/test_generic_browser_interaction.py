from job_bot.tool_set.generic_browser_interaction import inspect_page_elements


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
