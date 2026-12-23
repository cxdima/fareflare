"""Anonymous local browser adapter; never opens a personal Chrome profile."""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from enum import Enum, auto
from typing import Literal, TypeVar
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support.ui import WebDriverWait

from fareflare.contracts import CURRENCIES
from fareflare.links import LANGUAGE, import_link
from fareflare.public_quotes import (
    PageEvidence,
    QuoteUnavailable,
    supported_target,
    verified_reading,
)
from fareflare.refusals import LinkRefused
from fareflare.service import Reading

log = logging.getLogger(__name__)
_WaitResult = TypeVar("_WaitResult")


def _browser_failure_reason(error: Exception) -> str:
    """Extract only a known diagnostic label, never URLs or driver exception text."""
    message = str(error)
    for code in (
        "ERR_CONNECTION_CLOSED",
        "ERR_CONNECTION_RESET",
        "ERR_PROXY_CONNECTION_FAILED",
        "ERR_NAME_NOT_RESOLVED",
        "ERR_CERT_AUTHORITY_INVALID",
        "ERR_HTTP_RESPONSE_CODE_FAILURE",
    ):
        if "net::" + code in message:
            return code
    for phrase, label in (
        ("tab crashed", "tab_crashed"),
        ("invalid session id", "session_lost"),
        ("disconnected", "disconnected"),
    ):
        if phrase in message.lower():
            return label
    return "unclassified"


# Labels from _browser_failure_reason that mean the browser itself is gone,
# whatever page it was on.
_BROWSER_GONE = frozenset({"session_lost", "disconnected", "tab_crashed"})
# Browsers started by this process. A Lambda environment keeps its process, so
# this tells the first launch in a new environment from every later one.
_launches = 0


# What a page showed instead of its prices, as fixed labels. The text itself can
# describe a trip and is never logged; these names say only which parts of the page
# had rendered and whether it carried a known notice.
_PAGE_SIGNS = (
    ("selected_flights", "selected flights"),
    ("booking_options", "booking options"),
    ("lowest_total", "lowest total price"),
    ("cheapest_match", "cheapest option matching your search"),
    ("left_out", "continue anyway"),
    ("price_insights", "price insights"),
    ("getting_prices", "getting prices"),
    ("loading", "loading"),
    ("no_results", "no results"),
    ("no_options", "no booking options"),
    ("unavailable", "unavailable"),
    ("no_longer_available", "no longer available"),
    ("sold_out", "sold out"),
    ("went_wrong", "something went wrong"),
    ("try_again", "try again"),
    # With the first two, what ``_home_page`` goes by. A timeout that shows a home page
    # heading usually means a version of that page the collector does not know yet.
    ("home_title", "find and book cheap flights"),
    ("to_anywhere", "to anywhere"),
    ("results_returned", "results returned"),
)


def _timeout_detail(shown: str | None, waiting: str) -> str:
    """How a timeout's log line ends: what the page held while its link was opening, as
    labels and a rounded length, or else what was still missing."""
    if shown is None:
        return f"waiting={waiting}"
    lowered = shown.lower()
    signs = ",".join(label for label, phrase in _PAGE_SIGNS if phrase in lowered) or "none"
    return f"page={signs} chars={len(shown) // 100 * 100}"


# Google Flights sometimes answers a valid link with its own error page ("Oops,
# something went wrong." above a Reload button). It appears within a second and
# stays, so waiting cannot help; loading the same link again usually does.
_GOOGLE_ERROR = "something went wrong"
_ERROR_PAGE_RELOADS = 2


class _Fallback(Enum):
    ERROR = auto()
    HOME = auto()


# Google can name where the visitor seems to be: "Find cheap flights from United States
# to anywhere".
_HOME_HEADING = re.compile(r"find cheap flights (?:from .{1,80} )?to anywhere")


def _home_page(text: str) -> bool:
    # The location can still be /booking with the exact itinerary token.
    # "Price insights" alone is common to both the landing and booking pages.
    text = " ".join(text.lower().split())
    return (
        "find and book cheap flights worldwide and track prices" in text
        and _HOME_HEADING.search(text) is not None
        and "selected flights" not in text
        and "booking options" not in text
        and "results returned" not in text
    )


# Scope prices to the summary and the booking options' own buttons, which say what they
# sell. Never take another dollar amount from the page or click a booking button.
_SNAPSHOT = r"""
const norm = s => s.replace(/\s+/g, ' ').trim();
const leaves = [...document.querySelectorAll('body *')].filter(e => !e.children.length);
const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
const totals = leaves.filter(e => norm(e.textContent) === 'Lowest total price' && visible(e));
const prices = totals.flatMap(e => [...(e.closest('[role="text"]')?.querySelectorAll('[aria-label]') || [])]
    .filter(visible).map(n => n.getAttribute('aria-label')));
const offers = [...document.querySelectorAll('button[aria-label^="Continue to book with "]')].filter(visible);
const markers = leaves.filter(e => norm(e.textContent) === 'Cheapest option matching your search' && visible(e));
const matching = markers.flatMap(marker => {
    for (let node = marker.parentElement; node && node !== document.body; node = node.parentElement) {
        const buttons = offers.filter(e => node.contains(e));
        if (buttons.length > 1) return [];
        if (buttons.length === 1) return [buttons[0].getAttribute('aria-label')];
    }
    return [];
});
const headings = [...document.querySelectorAll('h2')].filter(e => norm(e.textContent) === 'Selected flights');
// Observed selected-itinerary container; missing/changed structure fails closed.
const section = headings.length === 1 ? headings[0].closest('[jsname="QKujQ"]') : null;
return {
    url: location.href,
    body: document.body.innerText,
    summary_prices: prices,
    matching_options: matching,
    selected_text: (section?.innerText || '').split('\nBooking options\n')[0],
    flight_numbers: section ? [...section.querySelectorAll('[jsname="lVbzR"] span')]
        .filter(e => visible(e) && /^[A-Z0-9]{2,3} \d{1,5}[A-Z]?$/.test(norm(e.textContent)))
        .map(e => norm(e.textContent)) : [],
    departure_dates: section ? [...section.querySelectorAll('[data-outbound-date]')]
        .map(e => e.getAttribute('data-outbound-date')) : [],
    offers: offers.map(e => ({label: e.getAttribute('aria-label'), button: norm(e.textContent)}))
};
"""

# Called with the name Google's accessible labels give the search's currency.
_SEARCH_SNAPSHOT = r"""
const currency = ' ' + arguments[0];
const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
const buttons = [...document.querySelectorAll('button[aria-label]')].filter(visible);
const details = buttons.filter(e => e.getAttribute('aria-label').startsWith('Flight details.'));
const label = prefix => buttons.find(e => e.getAttribute('aria-label').startsWith(prefix))?.getAttribute('aria-label') || '';
return {
    url: location.href, body: document.body.innerText,
    sort_label: label('Sorted by'), stops_label: label('Nonstop, Stops'),
    passenger_label: label('1 passenger'),
    more_results: buttons.some(e => e.getAttribute('aria-label') === 'View more flights'),
    rows: details.map(e => {
        const row = e.closest('li');
        return {text: row?.innerText || '',
            label: row?.querySelector('[role="link"][aria-label^="From "]')?.getAttribute('aria-label') || '',
            prices: [...(row?.querySelectorAll('[role="text"][aria-label]') || [])]
                .filter(n => n.getAttribute('aria-label').endsWith(currency))
                .filter(visible).map(n => n.getAttribute('aria-label'))};
    })
};
"""


@contextmanager
def anonymous_browser(chrome_binary: str | None = None, chromedriver: str | None = None):
    with tempfile.TemporaryDirectory(prefix="fareflare-public-") as profile:
        options = Options()
        for argument in (
            "--headless=new",
            "--disable-sync",
            "--disable-extensions",
            "--no-first-run",
            f"--lang={LANGUAGE}",
            "--window-size=1280,1000",
            f"--user-data-dir={profile}",
        ):
            options.add_argument(argument)
        if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
            # Lambda cannot run Chromium's sandbox or zygote and has no /dev/shm.
            # Renderers still get their own processes: --single-process crashed
            # the browser whenever it started slowly, which is how the first
            # launch goes after an environment has been frozen. Keep each
            # invocation's profile private; never kill other browser processes.
            for argument in (
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--no-zygote",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--disable-crash-reporter",
            ):
                options.add_argument(argument)
        if chrome_binary:
            options.binary_location = chrome_binary
        options.page_load_strategy = "eager"
        driver = None
        try:
            service = Service(executable_path=chromedriver) if chromedriver else Service()
            try:
                driver = webdriver.Chrome(service=service, options=options)
            except WebDriverException:
                raise QuoteUnavailable("browser_start_failed") from None
            driver.set_page_load_timeout(35)
            driver.set_script_timeout(10)
            yield driver
        finally:
            if driver is not None:
                with suppress(WebDriverException):
                    driver.quit()


class _Refused(QuoteUnavailable):
    """Google turned the browser away; ``signal`` is a fixed name for what showed it."""

    def __init__(self, code: str, signal: str):
        super().__init__(code)
        self.signal = signal


def _check_text(text: str) -> None:
    """Google's robot check can also arrive as text on a flights address."""
    if "unusual traffic" in text.lower():
        raise _Refused("challenge", "unusual_traffic")


def _check_page(driver) -> None:
    parts = urlsplit(driver.current_url)
    if parts.hostname == "consent.google.com":
        raise _Refused("consent_required", "consent_page")
    if parts.hostname == "accounts.google.com":
        raise _Refused("login_required", "sign_in_page")
    if parts.path.startswith("/sorry"):
        raise _Refused("challenge", "sorry_page")
    if (
        parts.scheme != "https"
        or parts.hostname not in ("google.com", "www.google.com")
        or parts.path
        not in ("/travel/flights", "/travel/flights/booking", "/travel/flights/search")
    ):
        raise QuoteUnavailable("unexpected_page")


def _checked_body(browser: WebDriver) -> str:
    _check_page(browser)
    text = browser.find_element(By.TAG_NAME, "body").text
    _check_text(text)
    return text


def _booking_ready(text: str) -> bool:
    # Insights and unrelated offers can still be loading after the selected fare. Beside
    # options the search leaves out, wait for Google's mark: the page may change with it.
    # Whether what is shown settles the price is for ``verified_reading`` to say.
    normalized = " ".join(text.split())
    options = normalized.partition("Booking options")[2]
    return "Lowest total price" in normalized and (
        "Cheapest option matching your search" in normalized
        or ("Continue" in options and "Continue anyway" not in options)
    )


class _CollectionDeadline:
    """Keep all page waits within the collector's 120-second durable lease."""

    def __init__(self):
        self.started = time.monotonic()
        # Leave time for browser cleanup and committing the observation.
        self.expires_at = self.started + 100

    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self.started) * 1000))

    def remaining(self, maximum: float = 100) -> float:
        budget = self.expires_at - time.monotonic()
        if budget <= 0:
            raise TimeoutException()
        return min(maximum, budget)

    def wait(
        self, browser: WebDriver, condition: Callable[[WebDriver], _WaitResult | Literal[False]]
    ) -> _WaitResult:
        return WebDriverWait(browser, self.remaining(25)).until(condition)


def _opened[Shown](
    batch: _BrowserBatch,
    driver: WebDriver,
    target: dict,
    deadline: _CollectionDeadline,
    ready: Callable[[WebDriver, str], Shown | Literal[False]],
) -> Shown:
    """Wait for a link that was just loaded to show what ``ready`` looks for.

    Only the original validated link can be requested again. Allow one reload
    for an isolated home page and at most two overall for error pages. Recheck
    after the pause: a trip can finish loading or a refusal can appear.
    """

    def settled(browser: WebDriver) -> Shown | _Fallback | Literal[False]:
        text = _checked_body(browser)
        if result := ready(browser, text):
            return result
        if _home_page(text):
            return _Fallback.HOME
        return _GOOGLE_ERROR in text.lower() and _Fallback.ERROR

    reloads = 0
    while isinstance(result := deadline.wait(driver, settled), _Fallback):
        if result is _Fallback.ERROR and reloads == batch.error_reloads:
            log.warning("Public browser provider error page reloads=%d", reloads)
            raise QuoteUnavailable("provider_error")
        time.sleep(deadline.remaining(3 if result is _Fallback.HOME else 1))
        deadline.remaining()
        confirmed = settled(driver)
        if confirmed and not isinstance(confirmed, _Fallback):
            return confirmed
        if confirmed is not result:
            continue
        if result is _Fallback.HOME and (reloads or not batch.allow_home_reload):
            raise _Refused("flights_home", "home_page")
        reloads += 1
        batch.page_reloads += 1
        driver.set_page_load_timeout(deadline.remaining(35))
        driver.get(target["url"])
    return result


def _stored(target: dict, *, allow_search: bool = False) -> dict:
    """What the flight's stored address imports to now. One the current rules refuse
    cannot be checked, and retrying cannot change that: its checks stop, recording the
    refusal's check, so a release whose rules read the address again lifts the stop.
    The check is logged, never the address."""
    try:
        return import_link(target["url"], allow_search=allow_search)
    except LinkRefused as refusal:
        log.warning("Stored address refused check=%s", refusal.check)
        raise QuoteUnavailable.refused_link(refusal.check) from None


def _landed(url: str) -> dict:
    """What the page Google took the browser to imports to; one that does not import is
    an unexpected page. The refusal's check is logged, never the address."""
    try:
        return import_link(url)
    except LinkRefused as refusal:
        log.warning("Landed address refused check=%s", refusal.check)
        raise QuoteUnavailable("unexpected_page") from None


# These can occur while an otherwise correct booking page is being updated.
# Identity, currency parsing and eligibility rules still run on every snapshot.
_PENDING_QUOTE_CODES = frozenset(
    {"incomplete_trip_context", "ambiguous_fare", "price_disagreement"}
)


class PublicGoogleFlightsProvider:
    def __init__(
        self,
        chrome_binary: str | None = None,
        chromedriver: str | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.chrome_binary, self.chromedriver, self.clock = chrome_binary, chromedriver, clock

    def collect(self, target: dict) -> Reading:
        # Individual calls remain disposable. Only an explicit batch shares a
        # browser, and each batch owns its own state even if providers are shared.
        with self.batch() as batch:
            return batch.collect(target)

    def collect_retry(self, target: dict, last_error: str) -> Reading:
        with self.batch() as batch:
            return batch.collect_retry(target, last_error)

    def collect_probe(self, target: dict) -> Reading:
        with self.batch() as batch:
            return batch.collect_probe(target)

    @contextmanager
    def batch(self):
        """Lazily reuse Chrome for at most 20 sequential, verified collections."""
        batch = _BrowserBatch(self)
        try:
            yield batch
        finally:
            batch.close()

    def _collect(self, target: dict, batch: _BrowserBatch) -> Reading:
        if target.get("kind") == "search":
            return self._collect_search(target, batch)
        supported_target(target)  # Unsupported targets never launch Chrome.
        # Revalidate the navigation URL before a browser sees it, even if callers
        # constructed a target themselves instead of using the importer.
        checked = _stored(target)
        if checked != target:
            raise QuoteUnavailable("itinerary_changed")
        deadline = _CollectionDeadline()
        phase = "browser_start"
        shown: str | None = None  # The page text last seen while the link is opening.
        waiting = "page"  # What the page last lacked while its price was being verified.
        try:
            driver = batch.browser_for(target)
            phase = "navigation"
            driver = batch.load(driver, target, deadline)

            def ready(_browser, text):
                nonlocal shown
                shown = text
                return _booking_ready(text)

            phase = "summary"
            _opened(batch, driver, target, deadline, ready)
            phase, shown = "details", None
            details = driver.find_elements(By.CSS_SELECTOR, 'button[aria-label^="Flight details."]')
            details = [button for button in details if button.is_displayed()]
            if len(details) != len(target["segments"]):
                raise QuoteUnavailable("incomplete_trip_context")
            for index in range(len(details)):
                # Expanding a slice can replace sibling DOM nodes: reacquire each time.
                current = driver.find_elements(
                    By.CSS_SELECTOR, 'button[aria-label^="Flight details."]'
                )
                driver.set_page_load_timeout(deadline.remaining(20))
                [button for button in current if button.is_displayed()][index].click()

            def expanded(browser):
                nonlocal waiting
                _check_page(browser)
                browser.set_script_timeout(deadline.remaining(10))
                snapshot = PageEvidence(**browser.execute_script(_SNAPSHOT))
                _check_text(snapshot.body)
                if len(snapshot.flight_numbers) < len(target["segments"]):
                    waiting = "flight_numbers"
                    return False
                try:
                    return verified_reading(target, snapshot, int(self.clock()))
                except QuoteUnavailable as exc:
                    if exc.code not in _PENDING_QUOTE_CODES:
                        raise
                    waiting = exc.code
                    return False

            phase = "evidence"
            reading = deadline.wait(driver, expanded)
            deadline.remaining()
            return reading
        except _Refused as exc:
            # Which sign Google gave and how soon, never the address or the page.
            log.warning(
                "Public browser refused code=%s signal=%s phase=%s elapsed_ms=%d",
                exc.code,
                exc.signal,
                phase,
                deadline.elapsed_ms(),
            )
            raise
        except QuoteUnavailable:
            raise
        except TimeoutException:
            detail = _timeout_detail(shown, waiting)
            log.warning("Public browser timeout phase=%s %s", phase, detail)
            raise QuoteUnavailable("timeout") from None
        except (WebDriverException, TypeError, KeyError, IndexError) as exc:
            # WebDriver diagnostics can contain page data; return only stable codes.
            log.warning(
                "Public browser failure phase=%s kind=%s reason=%s",
                phase,
                type(exc).__name__,
                _browser_failure_reason(exc),
            )
            raise QuoteUnavailable("browser_failed") from None

    def _collect_search(self, target: dict, batch: _BrowserBatch) -> Reading:
        from fareflare.search_quotes import (
            SearchPageEvidence,
            verified_search_minimum,
            verified_search_reading,
        )

        if _stored(target, allow_search=True) != target:
            raise QuoteUnavailable("itinerary_changed")
        currency = CURRENCIES[target["currency"]].name
        deadline = _CollectionDeadline()

        phase = "search_navigation"
        shown: str | None = None  # The page text last seen while the link is opening.
        waiting = "page"  # What the page last lacked while its price was being verified.
        try:
            driver = batch.load(batch.browser_for(target), target, deadline)

            def wait_for(
                condition: Callable[[WebDriver], _WaitResult | Literal[False]],
            ) -> _WaitResult:
                return deadline.wait(driver, condition)

            def page_ready(browser, text):
                nonlocal shown
                shown = text
                return [
                    button
                    for button in browser.find_elements(
                        By.CSS_SELECTOR, 'button[aria-label^="Sorted by"]'
                    )
                    if button.is_displayed()
                ]

            sort = _opened(batch, driver, target, deadline, page_ready)[0]
            shown = None
            if sort.get_attribute("aria-label") != "Sorted by price, Change sort order.":
                driver.set_page_load_timeout(deadline.remaining(20))
                sort.click()
                choice = wait_for(
                    lambda browser: [
                        item
                        for item in browser.find_elements(By.CSS_SELECTOR, '[role="menuitemradio"]')
                        if item.is_displayed() and item.text == "Price"
                    ]
                )
                driver.set_page_load_timeout(deadline.remaining(20))
                choice[0].click()
            phase = "search_results"
            expansions = 0

            def complete_results(browser):
                nonlocal expansions, waiting
                _checked_body(browser)
                driver.set_script_timeout(deadline.remaining(10))
                evidence = SearchPageEvidence(**browser.execute_script(_SEARCH_SNAPSHOT, currency))
                if evidence.more_results:
                    if expansions >= 3:
                        raise QuoteUnavailable("unsupported_itinerary")
                    visible = [
                        button
                        for button in browser.find_elements(
                            By.CSS_SELECTOR, 'button[aria-label="View more flights"]'
                        )
                        if button.is_displayed()
                    ]
                    if visible:
                        driver.set_page_load_timeout(deadline.remaining(20))
                        visible[0].click()
                        expansions += 1
                    return False
                try:
                    verified_search_minimum(target, evidence)
                    return evidence
                except QuoteUnavailable as exc:
                    if exc.code in ("unexpected_page", "itinerary_changed"):
                        raise
                    waiting = exc.code
                    return False

            search = wait_for(complete_results)
            phase, waiting = "search_selection", "page"
            driver.set_script_timeout(deadline.remaining(10))
            fresh = SearchPageEvidence(**driver.execute_script(_SEARCH_SNAPSHOT, currency))
            if (
                verified_search_minimum(target, fresh) != verified_search_minimum(target, search)
                or fresh.rows[0]["label"] != search.rows[0]["label"]
            ):
                raise QuoteUnavailable("price_disagreement")
            details = [
                button
                for button in driver.find_elements(
                    By.CSS_SELECTOR, 'li button[aria-label^="Flight details."]'
                )
                if button.is_displayed()
                and button.find_element(By.XPATH, "ancestor::li[1]")
                .find_element(By.CSS_SELECTOR, '[role="link"][aria-label^="From "]')
                .get_attribute("aria-label")
                == search.rows[0]["label"]
            ]
            if len(details) != 1:
                raise QuoteUnavailable("ambiguous_fare")
            driver.set_page_load_timeout(deadline.remaining(20))
            details[0].click()
            selections = wait_for(
                lambda browser: [
                    button
                    for button in browser.find_elements(
                        By.CSS_SELECTOR, 'button[aria-label="Select flight"]'
                    )
                    if button.is_displayed()
                ]
            )
            if len(selections) != 1:
                raise QuoteUnavailable("ambiguous_fare")
            # This navigates to Google's quote page, never to an airline or a purchase.
            driver.set_page_load_timeout(deadline.remaining(20))
            selections[0].click()
            phase = "search_booking"

            def booking_ready(browser):
                body = _checked_body(browser)
                if _home_page(body):
                    # Reopening a route link would lose the verified selection.
                    raise _Refused("flights_home", "home_page")
                return _booking_ready(body)

            wait_for(booking_ready)
            selected = _landed(driver.current_url)
            details = [
                button
                for button in driver.find_elements(
                    By.CSS_SELECTOR, 'button[aria-label^="Flight details."]'
                )
                if button.is_displayed()
            ]
            if len(details) != 1:
                raise QuoteUnavailable("incomplete_trip_context")
            driver.set_page_load_timeout(deadline.remaining(20))
            details[0].click()

            def expanded(browser):
                nonlocal waiting
                _check_page(browser)
                driver.set_script_timeout(deadline.remaining(10))
                evidence = PageEvidence(**browser.execute_script(_SNAPSHOT))
                _check_text(evidence.body)
                if not evidence.flight_numbers:
                    waiting = "flight_numbers"
                    return False
                try:
                    return verified_search_reading(
                        target, search, selected, evidence, int(self.clock())
                    )
                except QuoteUnavailable as exc:
                    if exc.code not in _PENDING_QUOTE_CODES:
                        raise
                    waiting = exc.code
                    return False

            reading = wait_for(expanded)
            deadline.remaining()
            return reading
        except _Refused as exc:
            log.warning(
                "Public search refused code=%s signal=%s phase=%s elapsed_ms=%d",
                exc.code,
                exc.signal,
                phase,
                deadline.elapsed_ms(),
            )
            raise
        except QuoteUnavailable:
            raise
        except TimeoutException:
            detail = _timeout_detail(shown, waiting)
            log.warning("Public search timeout phase=%s %s", phase, detail)
            raise QuoteUnavailable("timeout") from None
        except (WebDriverException, TypeError, KeyError, IndexError, ValueError) as exc:
            log.warning(
                "Public search failure phase=%s kind=%s reason=%s",
                phase,
                type(exc).__name__,
                _browser_failure_reason(exc),
            )
            raise QuoteUnavailable("browser_failed") from None


class _BrowserBatch:
    """One worker's bounded browser lifetime, never shared across invocations."""

    def __init__(self, provider: PublicGoogleFlightsProvider):
        self.provider = provider
        self._stack = ExitStack()
        self._driver = None
        self._scope = None
        self._closed = False
        self._attempts = 0
        self.browser_launches = 0
        self.browser_reuses = 0
        self.browser_restarts = 0
        self.page_reloads = 0
        self.allow_home_reload = True
        self.error_reloads = _ERROR_PAGE_RELOADS

    def collect(self, target: dict) -> Reading:
        return self._attempt(target, allow_home_reload=True)

    def collect_retry(self, target: dict, last_error: str) -> Reading:
        # An isolated home page can be transient. Don't double the traffic
        # when Google has also turned the previous scheduled check away.
        return self._attempt(target, allow_home_reload=last_error not in QuoteUnavailable.REFUSED)

    def collect_probe(self, target: dict) -> Reading:
        # One request for this link while Google is refusing multiple flights.
        return self._attempt(target, allow_home_reload=False, error_reloads=0)

    def _attempt(
        self, target: dict, *, allow_home_reload: bool, error_reloads: int = _ERROR_PAGE_RELOADS
    ) -> Reading:
        if self._closed or self._attempts >= 20:
            raise ValueError("Browser batch is closed or exhausted")
        self._attempts += 1
        self.allow_home_reload = allow_home_reload
        self.error_reloads = error_reloads
        try:
            return self.provider._collect(target, self)
        except BaseException:
            # Failed navigation/validation must not leave stale evidence or a
            # broken browser available to the next target. Also close on cancel.
            self._discard_browser()
            raise

    def browser_for(self, target: dict):
        scope = (target["market"], target["currency"], target["adults"], target["cabin"])
        if self._driver is not None and scope != self._scope:
            self._discard_browser()
        if self._driver is None:
            started = time.monotonic()
            global _launches
            for attempt in range(2):
                self.browser_launches += 1
                _launches += 1
                try:
                    self._driver = self._stack.enter_context(
                        anonymous_browser(self.provider.chrome_binary, self.provider.chromedriver)
                    )
                    break
                except QuoteUnavailable as exc:
                    elapsed = time.monotonic() - started
                    if attempt or exc.code != "browser_start_failed" or elapsed > 10:
                        raise
                    # The failed context has already removed its profile. Retry
                    # only fast startup failures, with a new isolated profile;
                    # callers retain their original cumulative deadline.
                    log.warning(
                        "Public browser startup retry attempt=2 reason=browser_start_failed elapsed_ms=%d",
                        max(0, int(elapsed * 1000)),
                    )
            assert self._driver is not None
            self._scope = scope
        else:
            # Clear the previous document and anonymous preference state before
            # loading the next explicit URL. A fresh validation still follows.
            _check_page(self._driver)
            self._driver.execute_script(
                "window.stop(); window.localStorage.clear(); window.sessionStorage.clear();"
            )
            self._driver.delete_all_cookies()
            self._driver.set_page_load_timeout(5)
            self._driver.get("about:blank")
            self._driver.set_page_load_timeout(35)
            self.browser_reuses += 1
        return self._driver

    def load(self, driver: WebDriver, target: dict, deadline: _CollectionDeadline) -> WebDriver:
        """Load the target's link, starting a new browser once if this one has died.

        The first Chromium started in a new Lambda environment exits two to three
        seconds after it starts about one time in three; a browser started after
        it in the same environment does not. When that happens before a session
        exists, browser_for already starts another. This covers the same exit
        when it lands a moment later, as the link is loaded. Nothing has been
        read by then, and the new browser has its own empty profile.
        """
        try:
            driver.set_page_load_timeout(deadline.remaining(35))
            driver.get(target["url"])
            return driver
        except WebDriverException as exc:
            reason = _browser_failure_reason(exc)
            if reason not in _BROWSER_GONE:
                raise
        deadline.remaining()
        log.warning("Public browser restart attempt=2 reason=%s launch=%d", reason, _launches)
        self._discard_browser()
        self.browser_restarts += 1
        driver = self.browser_for(target)
        driver.set_page_load_timeout(deadline.remaining(35))
        driver.get(target["url"])
        return driver

    def _discard_browser(self) -> None:
        self._driver = None
        self._scope = None
        self._stack.close()

    def close(self) -> None:
        self._closed = True
        self._discard_browser()
