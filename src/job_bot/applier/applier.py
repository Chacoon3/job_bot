from abc import ABC, abstractmethod

from playwright.sync_api import Playwright

from job_bot.config import settings
from job_bot.data.schemas import ApplicationFileSet, FormField, User
from job_bot.utils.browser_tools import BrowserSession


class BaseApplier(ABC):
    def __init__(
        self,
        playwright: Playwright,
        user: User,
        job_url: str,
        file_set: ApplicationFileSet | None = None,
    ) -> None:
        self.playwright = playwright
        self.browser_session = BrowserSession(playwright, settings().APP_ENV != "local")
        self.job_url = job_url
        self.user = user
        self.file_set = file_set

    @abstractmethod
    def fill(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def select_native(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def select_combobox(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def select_radio(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def toggle_checkbox(self, field: FormField, value: bool) -> None: ...

    @abstractmethod
    def upload_file(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def click(self, field: FormField) -> None: ...

    @abstractmethod
    def fill_contenteditable(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def pick_date(self, field: FormField, value: str) -> None: ...

    @abstractmethod
    def apply(self) -> None: ...
