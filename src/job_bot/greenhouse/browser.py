from urllib.parse import urlsplit

from playwright.sync_api import Frame, Page, Route

from job_bot.exceptions import IncompleteApplicationError

GREENHOUSE_BOARD_HOSTS = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})
GREENHOUSE_SUBMISSION_HOSTS = GREENHOUSE_BOARD_HOSTS | {"boards-api.greenhouse.io"}


class ApplicationDestinationError(IncompleteApplicationError):
    """The job could not be opened or submitted on an approved origin."""


def is_greenhouse_board_url(url: str, *, hosts: frozenset[str] = GREENHOUSE_BOARD_HOSTS) -> bool:
    """Allow only exact HTTPS Greenhouse origins on their default port."""
    if not isinstance(url, str) or any(
        ord(character) <= 32 or character.isspace() or character == "\\" for character in url
    ):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname in hosts
            and parsed.port in (None, 443)
            and "@" not in parsed.netloc
        )
    except ValueError:
        return False


def require_greenhouse_document(document: Page | Frame) -> None:
    if not is_greenhouse_board_url(document.url):
        raise ApplicationDestinationError("Applicant data requires a hosted Greenhouse form.")


def restrict_greenhouse_navigation(page: Page) -> None:
    """Keep the application browser on hosted Greenhouse documents."""

    def guard(route: Route) -> None:
        request = route.request
        allowed_hosts = (
            GREENHOUSE_SUBMISSION_HOSTS if request.method == "POST" else GREENHOUSE_BOARD_HOSTS
        )
        if request.resource_type == "document" and not is_greenhouse_board_url(
            request.url, hosts=allowed_hosts
        ):
            route.abort("blockedbyclient")
        else:
            route.continue_()

    page.context.route("**/*", guard)
