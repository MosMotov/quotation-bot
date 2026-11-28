"""One browser/event loop per process, with isolated, deadline-bound operations."""
import atexit
import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from threading import Lock, Thread


class ReusableBrowserRunner:
    def __init__(self, *, launch=None):
        self.launch = launch
        self.launch_count = 0
        self._guard = Lock()
        self._loop = None
        self._thread = None
        self._browser = None
        self._playwright = None
        self._closed = False
        self._operations = set()
        atexit.register(self.close)

    def _start(self):
        with self._guard:
            if self._closed:
                raise RuntimeError('Browser runner is closed')
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._operation_lock = asyncio.Lock()
                self._operation_slots = asyncio.Semaphore(2)
                self._thread = Thread(target=self._loop.run_forever,
                                      name='retailer-browser', daemon=True)
                self._thread.start()

    async def _execute(self, operation):
        async with self._operation_slots:
            async with self._operation_lock:
                if self._browser is None or not self._browser.is_connected():
                    if self._browser is not None:
                        await self._browser.close()
                    if self.launch:
                        self._browser = await self.launch()
                    else:
                        from playwright.async_api import async_playwright
                        if self._playwright is None:
                            self._playwright = await async_playwright().start()
                        self._browser = await self._playwright.chromium.launch(headless=True)
                    self.launch_count += 1
                browser = self._browser
            return await operation(browser)

    def run(self, operation, *, timeout):
        self._start()
        async def bounded():
            task = asyncio.current_task()
            self._operations.add(task)
            try:
                return await asyncio.wait_for(self._execute(operation), timeout)
            finally:
                self._operations.discard(task)
        future = asyncio.run_coroutine_threadsafe(bounded(), self._loop)
        try:
            return future.result(timeout=timeout + 5)
        except FutureTimeout:
            future.cancel()
            raise TimeoutError('Retailer browser operation timed out') from None

    async def _shutdown(self):
        # Playwright's protocol reader must remain alive until browser.close completes.
        tasks = list(self._operations)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        await self._loop.shutdown_asyncgens()

    def close(self):
        with self._guard:
            if self._closed:
                return
            self._closed = True
            if self._loop is None:
                return
            try:
                asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result(timeout=10)
            finally:
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=5)
                if not self._thread.is_alive():
                    self._loop.close()


_shared_runner = ReusableBrowserRunner()


def shared_browser_runner():
    return _shared_runner
