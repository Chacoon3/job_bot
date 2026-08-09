from types import SimpleNamespace
from unittest.mock import Mock

from job_bot.tool_set.filler_tools import inspect_page as inspect_active_page


def _raw_control(**overrides):
    control = {
        "interaction_strategy": "fill",
        "control_kind": "input",
        "element_id": None,
        "input_name": None,
        "test_id": None,
        "tag": "input",
        "role": None,
        "input_type": "text",
        "accessible_name": None,
        "labels": [],
        "placeholder": None,
        "href": None,
        "current_value": None,
        "options": [],
        "required": False,
        "visible": True,
        "enabled": True,
        "editable": True,
        "readonly": False,
        "checked": None,
        "multiple": False,
        "form_id": None,
        "form_action": None,
        "group_key": None,
        "group_label": None,
        "component": "standalone",
        "frame_url": "https://example.com",
        "frame_name": None,
    }
    control.update(overrides)
    return control


def test_inspect_active_page_builds_validated_form_fields() -> None:
    page = Mock()
    page.evaluate.return_value = [
        {
            "interaction_strategy": "fill",
            "control_kind": "input",
            "element_id": "email",
            "input_name": "email",
            "test_id": None,
            "tag": "input",
            "role": None,
            "input_type": "email",
            "accessible_name": "Email",
            "labels": ["Email*"],
            "placeholder": None,
            "current_value": None,
            "options": [],
            "required": True,
            "visible": True,
            "enabled": True,
            "editable": True,
            "readonly": False,
            "checked": None,
            "multiple": False,
            "form_id": "application-form",
            "group_key": None,
            "group_label": None,
            "component": "standalone",
            "frame_url": "https://example.com/apply",
            "frame_name": None,
        },
        {
            "interaction_strategy": "select_native",
            "control_kind": "select",
            "element_id": "state",
            "input_name": "state",
            "test_id": None,
            "tag": "select",
            "role": None,
            "input_type": None,
            "accessible_name": "State",
            "labels": ["State"],
            "placeholder": None,
            "current_value": "NY",
            "options": [
                {
                    "label": "New York",
                    "value": "NY",
                    "selected": True,
                    "disabled": False,
                }
            ],
            "required": False,
            "visible": True,
            "enabled": True,
            "editable": False,
            "readonly": False,
            "checked": None,
            "multiple": False,
            "form_id": "application-form",
            "group_key": None,
            "group_label": None,
            "component": "standalone",
            "frame_url": "https://example.com/apply",
            "frame_name": None,
        },
    ]

    inspection = inspect_active_page(page)

    assert len(inspection.form_fields) == 2
    assert inspection.form_fields[0].field_key == "email"
    assert inspection.form_fields[0].input_type == "email"
    assert inspection.form_fields[1].interaction_strategy == "select_native"
    assert inspection.form_fields[1].options[0].label == "New York"
    page.evaluate.assert_called_once()


def test_inspect_active_page_identifies_greenhouse_phone_country_combobox() -> None:
    page = Mock()
    page.evaluate.return_value = [
        {
            "interaction_strategy": "select_combobox",
            "control_kind": "input",
            "element_id": "country",
            "input_name": None,
            "test_id": None,
            "tag": "input",
            "role": "combobox",
            "input_type": "text",
            "accessible_name": "Country",
            "labels": ["Country*"],
            "placeholder": None,
            "current_value": None,
            "options": [],
            "required": True,
            "visible": True,
            "enabled": True,
            "editable": True,
            "readonly": False,
            "checked": None,
            "multiple": False,
            "form_id": "application-form",
            "group_key": None,
            "group_label": "Phone",
            "component": "phone_country",
            "frame_url": "https://job-boards.greenhouse.io/example/jobs/1",
            "frame_name": None,
        }
    ]

    inspection = inspect_active_page(page)
    field = inspection.form_fields[0]

    assert field.field_key == "phone_country"
    assert field.role == "combobox"
    assert field.input_type == "text"
    assert field.element_id == "country"
    assert field.interaction_strategy == "select_combobox"


def test_inspect_active_page_prefers_embedded_greenhouse_application() -> None:
    parent_url = "https://company.example/jobs/123"
    frame_url = "https://job-boards.greenhouse.io/embed/job_app?token=123"
    parent = SimpleNamespace(
        url=parent_url,
        evaluate=Mock(
            return_value=[
                _raw_control(
                    tag="a",
                    control_kind="button",
                    interaction_strategy="click",
                    input_type=None,
                    accessible_name="Apply now",
                    href="#application",
                    editable=False,
                    frame_url=parent_url,
                ),
                _raw_control(
                    tag="a",
                    control_kind="button",
                    interaction_strategy="click",
                    input_type=None,
                    accessible_name="Company LinkedIn page",
                    href="https://linkedin.com/company/example",
                    editable=False,
                    frame_url=parent_url,
                ),
            ]
        ),
    )
    application_controls = [
        _raw_control(
            accessible_name=label,
            input_name=name,
            element_id=name,
            input_type=input_type,
            interaction_strategy=strategy,
            control_kind=kind,
            tag=tag,
            required=True,
            form_id="application-form",
            form_action="https://job-boards.greenhouse.io/applications",
            frame_url=frame_url,
            editable=tag in {"input", "textarea"},
        )
        for label, name, input_type, strategy, kind, tag in (
            ("First Name", "first_name", "text", "fill", "input", "input"),
            ("Last Name", "last_name", "text", "fill", "input", "input"),
            ("Email", "email", "email", "fill", "input", "input"),
            ("Why do you want to join us?", "question_42", None, "fill", "textarea", "textarea"),
            (
                "Submit Application",
                None,
                "submit",
                "click",
                "button",
                "button",
            ),
        )
    ]
    child = SimpleNamespace(
        url=frame_url,
        name="greenhouse",
        evaluate=Mock(return_value=application_controls),
    )
    page = SimpleNamespace(url=parent_url, frames=[parent, child])

    inspection = inspect_active_page(page)

    assert [field.field_key for field in inspection.form_fields] == [
        "first_name",
        "last_name",
        "email",
        "custom_question",
        "submit_button",
    ]
    assert {field.frame_url for field in inspection.form_fields} == {frame_url}
    assert all(field.accessible_name != "Company LinkedIn page" for field in inspection.form_fields)


def test_inspect_active_page_ignores_detached_frame() -> None:
    good_frame = SimpleNamespace(
        url="https://example.com",
        evaluate=Mock(return_value=[_raw_control(accessible_name="Email", input_type="email")]),
    )
    detached_frame = SimpleNamespace(
        url="https://ads.example.com",
        evaluate=Mock(side_effect=RuntimeError("frame was detached")),
    )
    page = SimpleNamespace(
        url="https://example.com",
        frames=[good_frame, detached_frame],
    )

    inspection = inspect_active_page(page)

    assert len(inspection.form_fields) == 1
    assert inspection.form_fields[0].field_key == "email"
