import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.sync_api import Response, expect
from structlog import get_logger
from structlog.contextvars import bind_contextvars, unbind_contextvars

from job_bot.agent.application_agent import (
    agent_check_application_ready,
    agent_infer_interactive_element_answer,
    agent_infer_post_application_status,
)
from job_bot.applier.applier import BaseApplier
from job_bot.data.schemas import FormAnswer, FormField, JobFormFieldKey, UploadableFile, YesNoOption
from job_bot.exceptions import IncompleteApplicationError
from job_bot.llm import OpenAILLMProvider
from job_bot.tool_set.dropdown_regulator import get_dropdown_regulator_by_field_key
from job_bot.tool_set.file_upload import upload_greenhouse_cover_letter, upload_greenhouse_resume
from job_bot.tool_set.filler_tools import (
    build_greenhouse_tools,
    field_scope,
    fill_text_field,
    inspect_page,
    locate_by_accessible_name,
    select_dropdown_option,
)
from job_bot.utils.browser_tools import BrowserSession
from job_bot.utils.file_tools import is_same_file_content


def _canonicalize_phone_number(value: object) -> str:
    """Return the digits used to compare differently formatted phone numbers."""
    return re.sub(r"\D", "", str(value))


def _is_submission_response(response: Response) -> bool:
    """Return whether a response can represent the form submission request."""
    return response.request.method == "POST" and response.request.resource_type in {
        "document",
        "fetch",
        "xhr",
    }


def _greenhouse_embed_candidates(job_url: str) -> list[str]:
    """Build likely direct Greenhouse application URLs from a wrapped job URL."""
    parsed = urlparse(job_url.strip().rstrip(","))
    query = parse_qs(parsed.query)
    raw_job_id = (query.get("gh_jid") or query.get("token") or [""])[0]
    job_id_match = re.match(r"\d+", raw_job_id)
    if job_id_match is None:
        return []
    job_id = job_id_match.group(0)

    board_candidates: list[str] = []
    explicit_board = (query.get("for") or [""])[0].strip()
    if explicit_board:
        board_candidates.append(explicit_board)

    host = (parsed.hostname or "").casefold()
    path_parts = [part for part in parsed.path.split("/") if part]
    if host == "job-boards.greenhouse.io" and path_parts and path_parts[0] != "embed":
        board_candidates.append(path_parts[0])

    ignored_labels = {
        "www",
        "careers",
        "career",
        "jobs",
        "job",
        "apply",
        "job-boards",
        "greenhouse",
        "com",
        "org",
        "net",
        "co",
        "io",
    }
    host_labels = [label for label in host.split(".") if label not in ignored_labels]
    if host_labels:
        company_label = host_labels[-1]
        board_candidates.append(company_label)
        for suffix in ("hq", "inc", "labs"):
            if company_label.endswith(suffix) and len(company_label) > len(suffix):
                board_candidates.append(company_label[: -len(suffix)])

    result: list[str] = []
    for board in board_candidates:
        normalized_board = re.sub(r"[^a-z0-9_-]", "", board.casefold())
        if not normalized_board:
            continue
        candidate = "https://job-boards.greenhouse.io/embed/job_app?" + urlencode(
            {"token": job_id, "for": normalized_board, "gh_jid": job_id}
        )
        if candidate not in result:
            result.append(candidate)
    return result


def _inspection_has_application_form(inspection: Any) -> bool:
    """Return whether an inspection contains the core controls of an application."""
    keys = {field.field_key for field in inspection.form_fields}
    return "submit_button" in keys and len(keys & {"first_name", "last_name", "email"}) >= 2


def _has_correct_value(field: FormField, expected_value: object) -> bool:
    """Return whether an application field contains its expected answer."""
    if field.field_key == "application-irrelevant":
        return True

    # Buttons trigger actions; unlike form controls, they do not retain values
    # that can be validated as application answers.
    if field.interaction_strategy == "click":
        return True

    if field.interaction_strategy == "upload_file":
        if expected_value is None:
            return not field.required
        if not isinstance(expected_value, UploadableFile) or field.uploaded_file is None:
            return False
        return is_same_file_content(
            field.uploaded_file.content,
            expected_value.content,
        )

    if expected_value is None:
        return False

    if field.interaction_strategy in {"select_radio", "toggle_checkbox"}:
        if isinstance(expected_value, bool):
            return field.checked is expected_value

        # A radio control represents one option, so it is correct only when the
        # checked option is the requested one.
        if not field.checked:
            return False
        regulator = get_dropdown_regulator_by_field_key(field.field_key)
        actual_value = field.accessible_name or field.current_value
        if regulator and isinstance(actual_value, str):
            return regulator(actual_value) == regulator(str(expected_value))
        return str(actual_value).strip().casefold() == str(expected_value).strip().casefold()

    if field.interaction_strategy in {"select_native", "select_combobox"}:
        actual_values: list[object] = [field.current_value]
        actual_values.extend(
            value
            for option in field.options
            if option.selected
            for value in (option.label, option.value)
        )

        regulator = get_dropdown_regulator_by_field_key(field.field_key)
        if regulator:
            expected_value = regulator(str(expected_value))
            actual_values = [
                regulator(value) if isinstance(value, str) else value for value in actual_values
            ]

        return any(
            actual_value == expected_value
            or (
                isinstance(actual_value, str)
                and actual_value.strip().casefold() == str(expected_value).strip().casefold()
            )
            or (
                field.field_key == "city"
                and isinstance(actual_value, str)
                and actual_value.strip()
                .casefold()
                .startswith(f"{str(expected_value).strip().casefold()},")
            )
            for actual_value in actual_values
        )

    actual_value = field.current_value
    if actual_value == expected_value:
        return True
    if isinstance(actual_value, str):
        if field.field_key == "phone":
            expected_phone = _canonicalize_phone_number(expected_value)
            actual_phone = _canonicalize_phone_number(actual_value)
            if expected_phone and actual_phone == expected_phone:
                return True
        if actual_value.strip().casefold() == str(expected_value).strip().casefold():
            return True

    return False


class GreenHouseApplier(BaseApplier):

    def open_application_page(self, browser_session: BrowserSession) -> None:
        """Open a direct Greenhouse form when the employer wrapper is unavailable."""
        page = browser_session.page()
        for candidate in _greenhouse_embed_candidates(self.job_url):
            try:
                response = page.goto(candidate, wait_until="domcontentloaded")
                if response is not None and response.status >= 400:
                    continue
                page.wait_for_timeout(1500)
                if _inspection_has_application_form(inspect_page(page)):
                    get_logger().info(
                        "Opened direct Greenhouse application",
                        application_url=candidate,
                    )
                    return
            except Exception as exc:
                get_logger().debug(
                    "Direct Greenhouse application candidate failed",
                    application_url=candidate,
                    error=str(exc)[:200],
                )

        response = page.goto(self.job_url.rstrip(","), wait_until="domcontentloaded")
        if response is not None and response.status >= 400:
            raise IncompleteApplicationError(
                f"Job page returned HTTP {response.status}; no direct Greenhouse form was found."
            )

    def get_answer(self, field_key: JobFormFieldKey) -> Any:
        """Get the answer for a given field key."""
        if field_key in {"attach_resume_button", "attach_cover_letter_button"}:
            if self.file_set is None:
                return None
            if field_key == "attach_resume_button":
                return self.file_set.resume
            return self.file_set.cover_letter
        return getattr(self.user, field_key, None)

    def fill(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        locator = locate_by_accessible_name(
            scope,
            field.accessible_name,
            field.role,
        )
        expect(locator).to_be_visible(timeout=5000)
        if field.field_key == "phone":
            fill_text_field(locator, value, canonicalizer=_canonicalize_phone_number)
        else:
            fill_text_field(locator, value)

    def select_native(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        dropdown_locator = locate_by_accessible_name(
            scope,
            field.accessible_name,
            field.role,
        )

        get_logger().info("Filling native dropdown field", field_name=field.accessible_name)

        select_dropdown_option(
            scope,
            dropdown_locator,
            value,
            regulator=get_dropdown_regulator_by_field_key(field.field_key),
        )

    def select_combobox(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        dropdown_locator = locate_by_accessible_name(
            scope,
            field.accessible_name,
            field.role,
        )

        query = value
        if field.field_key == "city":
            dropdown_locator.click()
            dropdown_locator.fill(self.user.city)
            scope.wait_for_timeout(1000)  # Allow the autocomplete menu to open.
            dropdown_locator.press("Tab")
            return
        elif field.field_key == "communications_consent" or field.field_key == "privacy_consent":
            value: YesNoOption = "no"
            query = value

        select_dropdown_option(
            scope,
            dropdown_locator,
            value,
            regulator=get_dropdown_regulator_by_field_key(field.field_key),
            query=query,
        )

    def select_radio(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        radio_locator = locate_by_accessible_name(
            scope,
            field.accessible_name,
            field.role,
        )

        get_logger().info(
            "Filling radio field",
            field_name=field.accessible_name,
            field_value=value,
        )

        radio_locator.check()

    def toggle_checkbox(self, field: FormField, value: bool) -> None: ...

    def upload_file(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        if field.field_key == "attach_resume_button":
            if self.file_set.resume is None:
                get_logger().warning("No resume file provided for upload.")
                return
            else:
                upload_greenhouse_resume(
                    page,
                    self.file_set.resume,
                    scope=scope,
                )

        elif field.field_key == "attach_cover_letter_button":
            if self.file_set.cover_letter is None:
                get_logger().warning("No cover letter file provided for upload.")
                return
            else:
                upload_greenhouse_cover_letter(
                    page,
                    self.file_set.cover_letter,
                    scope=scope,
                )

    def click(self, field: FormField) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, field)
        button_locator = locate_by_accessible_name(
            scope,
            field.accessible_name,
            field.role,
        )

        get_logger().info(
            "Clicking button",
            field_name=field.accessible_name,
        )

        button_locator.click()

    def fill_contenteditable(self, field: FormField, value: str) -> None:
        pass

    def pick_date(self, field: FormField, value: str) -> None:
        pass

    def playwright_apply(self, browser_session: BrowserSession) -> None:
        page_inspection = inspect_page(browser_session.page())

        for field in page_inspection.form_fields:
            try:
                bind_contextvars(
                    field_key=field.field_key,
                    accessible_name=field.accessible_name,
                    interaction_kind=field.interaction_strategy,
                    input_type=field.input_type,
                    field_required=field.required,
                )

                if field.field_key == "application-irrelevant" or field.field_key == "unknown":
                    get_logger().info("Skipping not supported field")
                    continue

                answer = self.get_answer(field.field_key)
                # check if already filled with correct answer
                if _has_correct_value(field, answer):
                    continue

                filler = getattr(self, field.interaction_strategy, None)
                if filler is None:
                    raise ValueError("No filler found for interaction kind.")

                filler(field, answer)
                get_logger().info("Field filled successfully", field_value=str(answer)[:5])
            except Exception as e:
                get_logger().error("Error filling field", error=str(e)[:100])
            finally:
                unbind_contextvars(
                    "field_key",
                    "accessible_name",
                    "interaction_kind",
                    "input_type",
                    "field_required",
                )

        completed_inspection = inspect_page(browser_session.page())
        field_correctness = {
            field.accessible_name: (
                _has_correct_value(field, self.get_answer(field.field_key)),
                self.get_answer(field.field_key),
                field.current_value,
            )
            for field in completed_inspection.form_fields
            if field.required is True
        }
        all_fields_filled = all(correctness for correctness, _, _ in field_correctness.values())

        get_logger().debug(
            "application state",
            field_correctness=field_correctness,
            all_fields_filled=all_fields_filled,
        )
        if not all_fields_filled:
            not_filled_fields = [
                accessible_name
                for accessible_name, (correctness, _, _) in field_correctness.items()
                if not correctness
            ]
            raise IncompleteApplicationError(f"Fields not filled: {not_filled_fields}")

    def llm_assist_incomplete_application(self, browser_session: BrowserSession) -> None:
        get_logger().info("Attempting to resolve incomplete application using LLM (assisted).")
        tools = build_greenhouse_tools(browser_session, "read")
        page_inspection = inspect_page(browser_session.page())
        fields_to_fill = [
            field
            for field in page_inspection.form_fields
            if not _has_correct_value(field, self.get_answer(field.field_key))
            and field.required is True
            and field.accessible_name is not None
        ]

        inferred_answers: list[FormAnswer] = agent_infer_interactive_element_answer(
            OpenAILLMProvider().get_model(), tools, fields_to_fill, self.user
        )
        answers_by_accessible_name = {
            suggestion.field_accessible_name: suggestion.answer for suggestion in inferred_answers
        }

        for field in fields_to_fill:
            try:
                bind_contextvars(
                    field_key=field.field_key,
                    accessible_name=field.accessible_name,
                    interaction_kind=field.interaction_strategy,
                    input_type=field.input_type,
                    field_required=field.required,
                )

                if field.accessible_name not in answers_by_accessible_name:
                    get_logger().warning("No inferred answer returned for field.")
                    continue

                answer = answers_by_accessible_name[field.accessible_name]
                if answer is None:
                    get_logger().warning("Inferred answer is empty; skipping field.")
                    continue

                filler = getattr(self, field.interaction_strategy, None)
                if filler is None:
                    raise ValueError("No filler found for interaction kind.")

                filler(field, answer)
                get_logger().info("Field filled successfully", field_value=str(answer)[:5])
            except Exception as e:
                get_logger().error("Error filling field", error=str(e)[:100])
            finally:
                unbind_contextvars(
                    "field_key",
                    "accessible_name",
                    "interaction_kind",
                    "input_type",
                    "field_required",
                )

    def submit(self, button_info: FormField) -> None:
        page = self.browser_session.page()
        scope = field_scope(page, button_info)
        submit_button_locator = locate_by_accessible_name(
            scope,
            button_info.accessible_name,
            "button",
        )
        expect(submit_button_locator).to_be_visible(timeout=5000)

        # locator.click() waits for actionability and navigations, but a Greenhouse
        # form may submit through fetch/XHR. Start listening before clicking so the
        # response cannot race past us, and do not return until its body is complete.
        with page.expect_response(
            _is_submission_response,
            timeout=10_000,
        ) as response_info:
            submit_button_locator.click()

        response = response_info.value
        failure = response.finished()
        if failure is not None:
            raise IncompleteApplicationError(f"Submission request failed: {failure}")
        if not response.ok:
            raise IncompleteApplicationError(f"Submission request returned HTTP {response.status}.")

        get_logger().info(
            "Application submission request completed.",
            response_status=response.status,
            response_url=response.url,
        )

    def ensure_on_application_page(self, browser_session: BrowserSession) -> None:
        page_inspection = inspect_page(browser_session.page())
        application_ready = agent_check_application_ready(
            OpenAILLMProvider().get_model(), page_inspection
        )
        if application_ready.status != "ready":
            if application_ready.accessible_name:
                link_locator = locate_by_accessible_name(
                    browser_session.page(),
                    application_ready.accessible_name,
                    "link",
                )
                button_locator = locate_by_accessible_name(
                    browser_session.page(),
                    application_ready.accessible_name,
                    "button",
                )
                application_page_control = (
                    link_locator.or_(button_locator).filter(visible=True).first
                )
                expect(application_page_control).to_be_visible(timeout=5000)
                application_page_control.click()
                time.sleep(3)
            else:
                raise IncompleteApplicationError(
                    "Current page is not the application page, and no link or button to the "
                    "application page was found."
                )

    def apply(self) -> None:

        with self.browser_session as browser_session:
            self.open_application_page(browser_session)
            time.sleep(3)

            try:
                self.ensure_on_application_page(browser_session)
                self.playwright_apply(browser_session)
            except IncompleteApplicationError as e:
                get_logger().warning("Incomplete application detected", error=str(e))
                self.llm_assist_incomplete_application(browser_session)

            page_inspection = inspect_page(browser_session.page())
            submit_button = next(
                (
                    field
                    for field in page_inspection.form_fields
                    if field.interaction_strategy == "click" and field.field_key == "submit_button"
                ),
                None,
            )
            if submit_button is None:
                raise IncompleteApplicationError("Submit button not found.")

            self.submit(submit_button)

            llm_inferred_status = agent_infer_post_application_status(
                OpenAILLMProvider().get_model(), build_greenhouse_tools(browser_session, "read")
            )

            get_logger().info(
                "LLM inferred application submission status",
                llm_inferred_status=llm_inferred_status,
            )

            if llm_inferred_status != "success":
                raise IncompleteApplicationError(
                    "Application submission may have failed. "
                    f"LLM inferred status: {llm_inferred_status}"
                )
