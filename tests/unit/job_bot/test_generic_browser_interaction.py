from job_bot.tool_set.generic_browser_interaction import inspect_html_elements


class FakeFrame:
    def __init__(self, elements: list[dict[str, object]]) -> None:
        self.url = "https://example.test/application"
        self.name = "application"
        self.elements = elements
        self.evaluate_args: dict[str, object] | None = None

    def evaluate(self, script: str, args: dict[str, object]) -> list[dict[str, object]]:
        assert "querySelectorAll" in script
        self.evaluate_args = args
        return self.elements


class FakePage:
    def __init__(self, frame: FakeFrame) -> None:
        self.frames = [frame]


def _raw_element(**overrides: object) -> dict[str, object]:
    element: dict[str, object] = {
        "tag_name": "input",
        "document_index": 3,
        "dom_id": "question_123",
        "input_name": None,
        "test_id": None,
        "css_selector": '[id="question_123"]',
        "role": "combobox",
        "accessible_name": "Pronouns",
        "labels": ["Pronouns *"],
        "interaction_kind": "combobox",
        "input_type": "text",
        "required": True,
        "visible": True,
        "disabled": False,
        "labelled_by": ["question_123-label"],
        "described_by": ["question_123-placeholder"],
    }
    element.update(overrides)
    return element


def test_inspect_html_elements_builds_semantic_and_css_locators() -> None:
    frame = FakeFrame([_raw_element()])

    elements = inspect_html_elements(
        FakePage(frame),  # type: ignore[arg-type]
        include_combobox_options=False,
    )

    assert len(elements) == 1
    pronouns = elements[0]
    assert pronouns.accessible_name == "Pronouns"
    assert pronouns.required is True
    assert pronouns.frame_url == frame.url
    assert pronouns.recommended_locator == (
        "scope.get_by_role('combobox', name='Pronouns', exact=True)"
    )
    assert pronouns.locator_candidates[-1].playwright == ("scope.locator('[id=\"question_123\"]')")
    assert all(candidate.unique for candidate in pronouns.locator_candidates)


def test_duplicate_semantic_names_fall_back_to_unique_id() -> None:
    frame = FakeFrame(
        [
            _raw_element(),
            _raw_element(
                document_index=4,
                dom_id="question_456",
                css_selector='[id="question_456"]',
                labelled_by=["question_456-label"],
            ),
        ]
    )

    elements = inspect_html_elements(
        FakePage(frame),  # type: ignore[arg-type]
        include_combobox_options=False,
    )

    assert elements[0].locator_candidates[0].strategy == "role"
    assert elements[0].locator_candidates[0].unique is False
    assert elements[0].recommended_locator == ("scope.locator('[id=\"question_123\"]')")


def test_non_interactive_mode_requests_every_dom_element() -> None:
    frame = FakeFrame([_raw_element()])

    inspect_html_elements(
        FakePage(frame),  # type: ignore[arg-type]
        interactive_only=False,
        include_hidden=True,
        include_combobox_options=False,
    )

    assert frame.evaluate_args is not None
    assert frame.evaluate_args["selector"] == "*"
    assert frame.evaluate_args["includeHidden"] is True
