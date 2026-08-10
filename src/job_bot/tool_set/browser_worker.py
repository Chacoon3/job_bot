from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

from job_bot.utils.singin import ThreadSafeSingletonMeta

_lock = Lock()


class BrowserWorker(metaclass=ThreadSafeSingletonMeta):
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.executor.submit(self._start).result()
        self.playwright: Playwright = None
        self.browser: Browser = None
        self.context: BrowserContext = None
        self.page: Page = None
        self._started = False

    def _start(self):
        with _lock:
            if not self._started:
                self.playwright = sync_playwright().start()
                self.browser = self.playwright.chromium.launch(headless=False)
                self.context = self.browser.new_context()
                self.page = self.context.new_page()
                self._started = True

    def run(self, operation, *args, **kwargs):
        self._start()
        return self.executor.submit(operation, *args, **kwargs).result()

    def close(self):
        def shutdown():
            self.context.close()
            self.browser.close()
            self.playwright.stop()

        self.executor.submit(shutdown).result()
        self.executor.shutdown()
