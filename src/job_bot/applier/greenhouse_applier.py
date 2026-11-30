import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.sync_api import Frame, Page, Response, expect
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
from job_bot.greenhouse.browser import (
    GREENHOUSE_SUBMISSION_HOSTS,
    ApplicationDestinationError,
    is_greenhouse_board_url,
    require_greenhouse_document,
    restrict_greenhouse_navigation,
)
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

RadioGroupKey = tuple[str | None, ...]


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


def _radio_option_matches(field: FormField, expected_value: object) -> bool:
    label = field.accessible_name or field.current_value
    if expected_value is None or not isinstance(label, str):
        return False
    expected = str(expected_value)
    regulator = get_dropdown_regulator_by_field_key(field.field_key)
    if regulator:
        return regulator(label) == regulator(expected)
    return label.strip().casefold() == expected.strip().casefold()


def _radio_group(field: FormField) -> RadioGroupKey:
    return (
        field.frame_url,
        field.frame_name,
        field.form_id,
        field.input_name
        or field.group_key
        or field.group_label
        or field.element_id
        or field.accessible_name,
    )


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

    if field.interaction_strategy == "select_radio":
        return field.checked is True and _radio_option_matches(field, expected_value)

    if field.interaction_strategy == "toggle_checkbox":
        if isinstance(expected_value, bool):
            return field.checked is expected_value
        return field.checked is True and _radio_option_matches(field, expected_value)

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
        """Open a hosted form, resolving employer wrappers without visiting them."""
        page = browser_session.page()
        restrict_greenhouse_navigation(page)
        job_url = self.job_url.strip().rstrip(",")
        try:
            candidates = _greenhouse_embed_candidates(job_url)
        except ValueError as exc:
            raise ApplicationDestinationError("Invalid job URL.") from exc
        for candidate in candidates:
            try:
                response = page.goto(candidate, wait_until="domcontentloaded")
                if response is not None and response.status >= 400:
                    continue
                page.wait_for_timeout(1500)
                require_greenhouse_document(page)
                if _inspection_has_application_form(
                    inspect_page(page, allow_document=is_greenhouse_board_url)
                ):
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

        if not is_greenhouse_board_url(job_url):
            raise ApplicationDestinationError(
                "Could not resolve the job to a hosted Greenhouse form."
            )
        response = page.goto(job_url, wait_until="domcontentloaded")
        require_greenhouse_document(page)
        if response is not None and response.status >= 400:
            raise IncompleteApplicationError(
                f"Job page returned HTTP {response.status}; no direct Greenhouse form was found."
            )

    def _field_scope(self, page: Page, field: FormField) -> Page | Frame:
        require_greenhouse_document(page)
        scope = field_scope(page, field)
        require_greenhouse_document(scope)
        if field.frame_url and scope.url != field.frame_url:
            raise IncompleteApplicationError("The inspected Greenhouse form is no longer open.")
        return scope

    def get_answer(self, field_key: JobFormFieldKey | None) -> Any:
        """Get the answer for a given field key."""
        if field_key in {"attach_resume_button", "attach_cover_letter_button"}:
            if self.file_set is None:
                return None
            if field_key == "attach_resume_button":
                return self.file_set.resume
            return self.file_set.cover_letter
        return getattr(self.user, field_key, None) if field_key is not None else None

    def fill(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = self._field_scope(page, field)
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
        scope = self._field_scope(page, field)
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
        scope = self._field_scope(page, field)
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
        if not _radio_option_matches(field, value):
            return
        page = self.browser_session.page()
        scope = self._field_scope(page, field)
        if field.element_id:
            escaped_id = re.sub(
                r"[^a-zA-Z0-9_-]", lambda match: f"\\{ord(match[0]):x} ", field.element_id
            )
            radio_locator = scope.locator(f'input[type="radio"][id="{escaped_id}"]')
        else:
            radio_locator = locate_by_accessible_name(scope, field.accessible_name, "radio")

        get_logger().info(
            "Filling radio field",
            field_name=field.accessible_name,
            field_value=value,
        )

        radio_locator.check()
        expect(radio_locator).to_be_checked()

    def toggle_checkbox(self, field: FormField, value: bool) -> None: ...

    def upload_file(self, field: FormField, value: str) -> None:
        page = self.browser_session.page()
        scope = self._field_scope(page, field)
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
        scope = self._field_scope(page, field)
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

    def _incorrect_radio_groups(
        self,
        fields: list[FormField],
        inferred: dict[RadioGroupKey, str] | None = None,
    ) -> dict[RadioGroupKey, str]:
        groups: dict[RadioGroupKey, list[FormField]] = {}
        for field in fields:
            if field.interaction_strategy == "select_radio":
                groups.setdefault(_radio_group(field), []).append(field)

        incorrect = {}
        for key, options in groups.items():
            answer = next(
                (
                    value
                    for option in options
                    if (value := self.get_answer(option.field_key)) is not None
                ),
                (inferred or {}).get(key),
            )
            checked = [option for option in options if option.checked]
            needs_answer = any(option.required for option in options) or (
                checked and answer is not None
            )
            if needs_answer and (
                len(checked) != 1 or not _radio_option_matches(checked[0], answer)
            ):
                incorrect[key] = options[0].group_label or options[0].input_name or "radio group"
        return incorrect

    def playwright_apply(self, browser_session: BrowserSession) -> None:
        page_inspection = inspect_page(
            browser_session.page(), allow_document=is_greenhouse_board_url
        )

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
                if field.interaction_strategy == "select_radio" and not _radio_option_matches(
                    field, answer
                ):
                    continue

                filler = getattr(self, field.interaction_strategy, None)
                if filler is None:
                    raise ValueError("No filler found for interaction kind.")

                filler(field, answer)
                get_logger().info("Field filled successfully", field_value=str(answer)[:5])
            except ApplicationDestinationError:
                raise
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

        completed_inspection = inspect_page(
            browser_session.page(), allow_document=is_greenhouse_board_url
        )
        incorrect_radio_groups = self._incorrect_radio_groups(completed_inspection.form_fields)
        field_correctness = {
            field.accessible_name: (
                _has_correct_value(field, self.get_answer(field.field_key)),
                self.get_answer(field.field_key),
                field.current_value,
            )
            for field in completed_inspection.form_fields
            if field.required and field.interaction_strategy != "select_radio"
        }
        all_fields_filled = not incorrect_radio_groups and all(
            correctness for correctness, _, _ in field_correctness.values()
        )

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
            not_filled_fields.extend(incorrect_radio_groups.values())
            raise IncompleteApplicationError(f"Fields not filled: {not_filled_fields}")

    def llm_assist_incomplete_application(
        self, browser_session: BrowserSession
    ) -> dict[RadioGroupKey, str]:
        get_logger().info("Attempting to resolve incomplete application using LLM (assisted).")
        tools = build_greenhouse_tools(browser_session, "read")
        page_inspection = inspect_page(
            browser_session.page(), allow_document=is_greenhouse_board_url
        )
        incorrect_radio_groups = self._incorrect_radio_groups(page_inspection.form_fields)
        fields_to_fill = [
            field
            for field in page_inspection.form_fields
            if field.accessible_name is not None
            and (
                _radio_group(field) in incorrect_radio_groups
                if field.interaction_strategy == "select_radio"
                else field.required
                and not _has_correct_value(field, self.get_answer(field.field_key))
            )
        ]
        inferred_radio_answers: dict[RadioGroupKey, str] = {}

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
                if field.interaction_strategy == "select_radio":
                    key = _radio_group(field)
                    answer = self.get_answer(field.field_key) or inferred_radio_answers.get(
                        key, answer
                    )
                    if not _radio_option_matches(field, answer):
                        continue
                    self.select_radio(field, answer)
                    inferred_radio_answers[key] = str(answer)
                    continue

                filler = getattr(self, field.interaction_strategy, None)
                if filler is None:
                    raise ValueError("No filler found for interaction kind.")

                filler(field, answer)
                get_logger().info("Field filled successfully", field_value=str(answer)[:5])
            except ApplicationDestinationError:
                raise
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
        return inferred_radio_answers

    def submit(self, button_info: FormField) -> None:
        page = self.browser_session.page()
        scope = self._field_scope(page, button_info)
        submit_button_locator = locate_by_accessible_name(
            scope,
            button_info.accessible_name,
            "button",
        )
        expect(submit_button_locator).to_be_visible(timeout=5000)
        form_action = submit_button_locator.evaluate(
            "button => button.hasAttribute('formaction')"
            " ? button.formAction : button.form?.action"
        )
        if form_action and not is_greenhouse_board_url(
            form_action, hosts=GREENHOUSE_SUBMISSION_HOSTS
        ):
            raise ApplicationDestinationError("The form submits outside Greenhouse.")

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
        page = browser_session.page()
        require_greenhouse_document(page)
        page_inspection = inspect_page(page, allow_document=is_greenhouse_board_url)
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
                require_greenhouse_document(page)
            else:
                raise IncompleteApplicationError(
                    "Current page is not the application page, and no link or button to the "
                    "application page was found."
                )

    def apply(self) -> None:

        with self.browser_session as browser_session:
            self.open_application_page(browser_session)
            time.sleep(3)

            inferred_radio_answers = None
            try:
                self.ensure_on_application_page(browser_session)
                self.playwright_apply(browser_session)
            except ApplicationDestinationError:
                raise
            except IncompleteApplicationError as e:
                get_logger().warning("Incomplete application detected", error=str(e))
                inferred_radio_answers = self.llm_assist_incomplete_application(browser_session)

            page_inspection = inspect_page(
                browser_session.page(), allow_document=is_greenhouse_board_url
            )
            incorrect_radio_groups = self._incorrect_radio_groups(
                page_inspection.form_fields, inferred_radio_answers
            )
            if incorrect_radio_groups:
                raise IncompleteApplicationError(
                    f"Radio answers could not be verified: {list(incorrect_radio_groups.values())}"
                )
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
