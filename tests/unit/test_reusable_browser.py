import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app.services.retailer_browser import ReusableBrowserRunner


class Browser:
    def __init__(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    async def close(self):
        self.connected = False


def test_browser_reused_and_disconnected_browser_replaced():
    async def launch():
        return Browser()
    runner = ReusableBrowserRunner(launch=launch)
    async def identity(browser):
        return browser
    try:
        first = runner.run(identity, timeout=2)
        assert runner.run(identity, timeout=2) is first
        first.connected = False
        replacement = runner.run(identity, timeout=2)
        assert replacement is not first
        assert runner.launch_count == 2
    finally:
        runner.close()
    assert not replacement.is_connected()


def test_search_timeout_cleans_operation_and_allows_next_search():
    cleaned = []
    async def launch():
        return Browser()
    runner = ReusableBrowserRunner(launch=launch)
    async def blocked(browser):
        try:
            await asyncio.sleep(30)
        finally:
            cleaned.append(True)
    async def succeeding(browser):
        return 'next search'
    try:
        with pytest.raises(TimeoutError):
            runner.run(blocked, timeout=0.05)
        assert cleaned == [True]
        assert runner.run(succeeding, timeout=2) == 'next search'
    finally:
        runner.close()


def test_waiting_search_deadline_includes_queue_time():
    busy = Event()
    entered = []
    async def launch():
        return Browser()
    runner = ReusableBrowserRunner(launch=launch)
    async def occupying(browser):
        entered.append(True)
        if len(entered) == 2:
            busy.set()
        await asyncio.sleep(0.2)
        return 'first'
    async def queued(browser):
        return 'second'
    try:
        with ThreadPoolExecutor() as executor:
            first = executor.submit(runner.run, occupying, timeout=2)
            second = executor.submit(runner.run, occupying, timeout=2)
            assert busy.wait(1)
            with pytest.raises(TimeoutError):
                runner.run(queued, timeout=0.03)
            assert first.result() == 'first'
            assert second.result() == 'first'
            assert runner.launch_count == 1
            assert runner.run(queued, timeout=2) == 'second'
    finally:
        runner.close()


def test_real_browser_shutdown_keeps_protocol_reader_until_browser_is_closed():
    runner = ReusableBrowserRunner()
    async def use(browser):
        context = await browser.new_context()
        try:
            page = await context.new_page()
            await page.goto('data:text/html,<h1>Browser reuse check</h1>')
            assert await page.title() == ''
            return browser
        finally:
            await context.close()
    browser = runner.run(use, timeout=10)
    runner.close()
    assert not browser.is_connected()
