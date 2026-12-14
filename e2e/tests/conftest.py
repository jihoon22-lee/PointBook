import os
import time

import pytest
from playwright.sync_api import Browser, Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "e2e-password")


@pytest.fixture(scope="session")
def browser() -> Browser:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture()
def page(browser: Browser) -> Page:
    context = browser.new_context()
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    yield page
    context.close()


def wait_until(page: Page, expression: str, arg=None, timeout: float = 15.0) -> None:
    """Strict CSP(unsafe-eval 금지) 하에서 Playwright 1.30 wait_for_function의 eval 오류를 피한다."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = page.evaluate(expression) if arg is None else page.evaluate(expression, arg)
        except PlaywrightError:
            result = False
        if result:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for: {expression}")
        page.wait_for_timeout(50)


def login(page: Page) -> None:
    page.goto(f"{BASE_URL}/login")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', ADMIN_PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_selector("text=PointBook")


def monthly_flow(
    page: Page, personal_no: str, name: str, amount: str, carry: str, month: str = "2099-01"
) -> None:
    """붙여넣기 → 검수 → 확정까지의 월간 처리 전체 흐름."""
    point_no = personal_no.zfill(8)
    page.goto(f"{BASE_URL}/monthly")
    page.fill('input[name="month"]', month)
    page.fill(
        'textarea[name="pasted"]',
        f"1팀\t{name}\t소방위\t{amount}\t{personal_no}\t{point_no}",
    )
    page.click('.card button[type="submit"]')
    page.wait_for_selector("text=요청서 검수")
    page.fill('input[name="carry_0"]', carry)
    for deactivated_carry in page.locator('input[name^="deactivated_carry_"]').all():
        deactivated_carry.fill("0")
    acknowledgement = page.locator('input[name="ack_warnings"]')
    if acknowledgement.count():
        acknowledgement.check()
    page.locator('button:has-text("확정 · 동기화")').last.click()
    page.wait_for_selector("text=처리가 완료되었습니다", timeout=15000)


def choose_incoming_profiles(page: Page) -> None:
    """검수에서 달라진 합성 인원 정보를 명시적으로 선택한다."""
    pending = 'button[data-choice-pending="yes"][value$=":incoming"]:not([disabled])'
    while page.locator(pending).count():
        button = page.locator(pending).first
        value = button.get_attribute("value")
        with page.expect_response(
            lambda response: (
                response.url.endswith("/monthly/choose") and response.request.method == "POST"
            )
        ):
            button.click()
        page.wait_for_selector(f'button[value="{value}"][aria-pressed="true"]')
