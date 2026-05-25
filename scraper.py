"""
LinkedIn Sales Navigator – Company Scraper
==========================================
Scrapes companies filtered by:
  • Headcount  > 500
  • Revenue    > 300 crores (INR)
  • Region     = North India

Prerequisites
-------------
1. Close all Chrome windows completely.
2. Relaunch Chrome with remote-debugging enabled (see README).
3. Log into LinkedIn / Sales Navigator in that browser.
4. Run:  python scraper.py
"""

import time
import json
import re
import logging
import sys
from pathlib import Path
from typing import Optional

import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    NoSuchElementException,
    WebDriverException,
)

import config

# ── Logging setup ──────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("scraper.log", encoding="utf-8"),
    ],
)
# Force stdout to UTF-8 on Windows so unicode chars don't crash
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
log = logging.getLogger(__name__)


# ── Headcount band map (LinkedIn uses bands, not exact numbers) ────────────────
# We include all bands that have employees > 500
HEADCOUNT_BANDS = {
    "501-1000": "D",
    "1001-5000": "E",
    "5001-10000": "F",
    "10001+": "G",
}

# Revenue filter IDs used by Sales Navigator (USD equivalents of ~300 Cr INR ≈ $36 M)
# Sales Navigator revenue bands (annual revenue):
#   1  → Under $1M
#   2  → $1M – $10M
#   3  → $10M – $50M   ← 300 Cr ≈ $36M starts here
#   4  → $50M – $200M
#   5  → $200M – $1B
#   6  → Over $1B
# We grab bands 3-6 to cover >300 crores
# Revenue band IDs — read from config if present (set by dashboard), else use default
try:
    REVENUE_BAND_IDS = config.REVENUE_BAND_IDS
except AttributeError:
    REVENUE_BAND_IDS = ["3", "4", "5", "6"]


# ──────────────────────────────────────────────────────────────────────────────
# India-only location filter
# ──────────────────────────────────────────────────────────────────────────────
# LinkedIn's geoUrn filter surfaces multinationals with large India workforces
# (e.g. IBM, Accenture) alongside India-headquartered companies.  We use this
# set of hints to drop any company whose scraped location clearly shows it is
# NOT based in India.

_INDIA_HINTS: frozenset[str] = frozenset({
    "india", "delhi", "mumbai", "bengaluru", "bangalore", "hyderabad",
    "chennai", "kolkata", "calcutta", "pune", "ahmedabad", "jaipur",
    "surat", "lucknow", "noida", "gurugram", "gurgaon", "faridabad",
    "chandigarh", "haryana", "maharashtra", "karnataka", "telangana",
    "rajasthan", "gujarat", "punjab", "uttar pradesh", "tamil", "kerala",
    "odisha", "assam", "bihar", "jharkhand", "west bengal", "andhra",
    "goa", "madhya pradesh", "chhattisgarh", "uttarakhand", "himachal",
})


def is_india_location(location: str) -> bool:
    """Return True if *location* looks like it is in India, or is empty/unknown."""
    if not location:
        return True          # unknown → keep (benefit of the doubt)
    loc_lower = location.lower()
    return any(hint in loc_lower for hint in _INDIA_HINTS)


# ──────────────────────────────────────────────────────────────────────────────
# Driver helpers
# ──────────────────────────────────────────────────────────────────────────────

def connect_to_existing_chrome(port: int = 9222) -> webdriver.Chrome:
    """Attach Selenium to a Chrome instance already running with --remote-debugging-port."""
    opts = Options()
    opts.add_experimental_option("debuggerAddress", f"127.0.0.1:{port}")
    try:
        driver = webdriver.Chrome(options=opts)
        log.info("Connected to Chrome on port %d  |  title: %s", port, driver.title)
        return driver
    except WebDriverException as exc:
        log.error(
            "Could not connect to Chrome on port %d.\n"
            "Make sure Chrome is running with:\n"
            "  --remote-debugging-port=%d\n"
            "Error: %s",
            port, port, exc,
        )
        sys.exit(1)


def wait(driver: webdriver.Chrome, seconds: float = config.PAGE_DELAY_SECONDS) -> None:
    time.sleep(seconds)


# ──────────────────────────────────────────────────────────────────────────────
# Sales Navigator scraper
# ──────────────────────────────────────────────────────────────────────────────

class SalesNavScraper:
    SEARCH_URL = "https://www.linkedin.com/sales/search/company"

    def __init__(self, driver: webdriver.Chrome):
        self.driver = driver
        self.wait = WebDriverWait(driver, 20)
        self.companies: list[dict] = []

    # ── Navigation ─────────────────────────────────────────────────────────────

    def open_search(self) -> None:
        log.info("Opening Sales Navigator company search ...")
        self.driver.get(self.SEARCH_URL)
        wait(self.driver, 3)
        self._assert_logged_in()

    def _assert_logged_in(self) -> None:
        if "login" in self.driver.current_url or "authwall" in self.driver.current_url:
            log.error(
                "Redirected to login page.  "
                "Please log into LinkedIn in your Chrome window and try again."
            )
            sys.exit(1)
        if "sales/search" not in self.driver.current_url:
            log.warning(
                "Unexpected URL: %s  — you may not have Sales Navigator access.",
                self.driver.current_url,
            )

    # ── Filter application ─────────────────────────────────────────────────────

    def apply_filters(self) -> None:
        log.info("Applying filters ...")
        self._apply_geography_filter()
        wait(self.driver, 1.5)
        self._apply_headcount_filter()
        wait(self.driver, 1.5)
        self._apply_revenue_filter()
        wait(self.driver, 2)
        log.info("All filters applied.")

    def _click_filter_button(self, label_text: str) -> bool:
        """Click a filter panel button by its visible label."""
        try:
            btn = self.wait.until(
                EC.element_to_be_clickable(
                    (By.XPATH, f"//button[contains(., '{label_text}')]")
                )
            )
            btn.click()
            wait(self.driver, 1)
            return True
        except TimeoutException:
            log.warning("Filter button '%s' not found.", label_text)
            return False

    def _apply_geography_filter(self) -> None:
        regions = config.NORTH_INDIA_REGIONS
        log.info("  Setting geography filter (%d region(s): %s) ...",
                 len(regions), ", ".join(regions))
        if not self._click_filter_button("Geography"):
            return
        for region in regions:
            try:
                search_box = self.driver.find_element(
                    By.XPATH,
                    "//input[contains(@placeholder,'Search locations') or contains(@aria-label,'Geography')]",
                )
                search_box.clear()
                search_box.send_keys(region)
                wait(self.driver, 1.5)

                # Prefer exact text match to avoid false positives like
                # "Indiana" when searching for "India".
                exact = self.driver.find_elements(
                    By.XPATH,
                    f"//li[contains(@class,'autocomplete')]"
                    f"//span[normalize-space(text())='{region}']",
                )
                partial = self.driver.find_elements(
                    By.XPATH,
                    f"//li[contains(@class,'autocomplete')]"
                    f"//span[contains(text(),'{region}')]",
                )
                results = exact or partial
                if results:
                    results[0].click()
                    wait(self.driver, 0.8)
                    log.info("    + %s", region)
                else:
                    log.warning("    No autocomplete result for: %s", region)
            except NoSuchElementException:
                log.warning("    Could not add region: %s", region)

    def _apply_headcount_filter(self) -> None:
        log.info("  Setting headcount filter (501+) ...")
        if not self._click_filter_button("Headcount"):
            return
        for label in HEADCOUNT_BANDS:
            try:
                checkbox = self.driver.find_element(
                    By.XPATH,
                    f"//label[contains(.,'{label}')]//input[@type='checkbox'] | "
                    f"//input[@type='checkbox' and following-sibling::*[contains(text(),'{label}')]]",
                )
                if not checkbox.is_selected():
                    checkbox.click()
                wait(self.driver, 0.5)
            except NoSuchElementException:
                # Try clicking the label text itself
                try:
                    label_el = self.driver.find_element(
                        By.XPATH, f"//label[contains(.,'{label}')]"
                    )
                    label_el.click()
                    wait(self.driver, 0.5)
                except NoSuchElementException:
                    log.warning("    Headcount band '%s' not found.", label)

    def _apply_revenue_filter(self) -> None:
        log.info("  Setting annual revenue filter (>= $10M / ~300 Cr INR) ...")
        if not self._click_filter_button("Revenue"):
            # Revenue might be under 'Annual Revenue'
            self._click_filter_button("Annual Revenue")

    # ── Pagination & extraction ────────────────────────────────────────────────

    def scrape_all_pages(self) -> None:
        page = 1
        while True:
            if config.MAX_PAGES and page > config.MAX_PAGES:
                log.info("Reached MAX_PAGES limit (%d).", config.MAX_PAGES)
                break
            log.info("-- Scraping page %d ...", page)
            self._scrape_current_page()
            if not self._go_to_next_page():
                log.info("No more pages.")
                break
            page += 1
            wait(self.driver, config.PAGE_DELAY_SECONDS)

    def _scrape_current_page(self) -> None:
        try:
            self.wait.until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, "[data-anonymize='company-name'], .artdeco-entity-lockup__title")
                )
            )
        except TimeoutException:
            log.warning("Results container did not load in time.")
            return

        cards = self.driver.find_elements(
            By.CSS_SELECTOR,
            "li.artdeco-list__item, li[class*='result-lockup']",
        )
        log.info("  Found %d cards on this page.", len(cards))

        for card in cards:
            company = self._extract_card_data(card)
            if company:
                self.companies.append(company)

    def _extract_card_data(self, card) -> Optional[dict]:
        try:
            name = self._safe_text(card, "[data-anonymize='company-name'], .artdeco-entity-lockup__title a")
            industry = self._safe_text(card, "[data-anonymize='industry'], .artdeco-entity-lockup__subtitle")
            location = self._safe_text(card, "[data-anonymize='location'], .artdeco-entity-lockup__caption")
            headcount = self._safe_text(card, "[data-anonymize='company-size'], span[aria-label*='employees']")
            revenue = self._safe_text(card, "span[aria-label*='revenue'], span[aria-label*='Revenue']")
            profile_url = self._safe_attr(card, "[data-anonymize='company-name'] a, .artdeco-entity-lockup__title a", "href")

            if not name:
                return None

            if not is_india_location(location):
                log.info("  Skipping '%s' — location '%s' is not in India", name, location)
                return None

            return {
                "Company Name": name,
                "Industry": industry,
                "Location": location,
                "Headcount": headcount,
                "Revenue": revenue,
                "LinkedIn URL": profile_url,
            }
        except Exception as exc:
            log.debug("Card extraction error: %s", exc)
            return None

    def _safe_text(self, parent, css: str) -> str:
        try:
            return parent.find_element(By.CSS_SELECTOR, css).text.strip()
        except NoSuchElementException:
            return ""

    def _safe_attr(self, parent, css: str, attr: str) -> str:
        try:
            return parent.find_element(By.CSS_SELECTOR, css).get_attribute(attr) or ""
        except NoSuchElementException:
            return ""

    def _go_to_next_page(self) -> bool:
        try:
            next_btn = self.driver.find_element(
                By.XPATH,
                "//button[@aria-label='Next' or contains(@class,'pagination__catch-btn-next')]"
                "[not(@disabled)]",
            )
            next_btn.click()
            return True
        except NoSuchElementException:
            return False


# ──────────────────────────────────────────────────────────────────────────────
# Fallback: Regular LinkedIn Company Search (if no Sales Navigator)
# ──────────────────────────────────────────────────────────────────────────────

class LinkedInCompanyScraper:
    """
    Falls back to regular LinkedIn company search.
    Note: Revenue data is not available on regular LinkedIn.
    Headcount and location filters are applied via URL parameters.
    Saves partial results after every page so stopping early is safe.
    """

    # Ordered list of CSS selector strategies — tries each in turn
    CARD_SELECTORS = [
        "li.reusable-search__result-container",
        "li[class*='result-container']",
        "div[data-view-name='search-entity-result-universal-template']",
        ".entity-result__item",
        "li.artdeco-list__item",
    ]

    TITLE_SELECTORS = [
        "span[data-anonymize='company-name']",
        ".entity-result__title-text a span[aria-hidden='true']",
        "[class*='result-lockup__name'] span[aria-hidden='true']",
        "a[href*='/company/'] span[aria-hidden='true']",
        "strong",
    ]

    def __init__(self, driver: webdriver.Chrome):
        self.driver = driver
        self.companies: list[dict] = []
        self._consecutive_empty = 0
        self._existing: dict = {}    # populated by open_search from JSON store
        self._base_search_url = ""   # captured after the initial filtered navigation
        self._current_page    = 1    # 1-indexed page counter (LinkedIn's `page=N`)

    # LinkedIn companySize codes  (code, min_employees, max_employees)
    _SIZE_BUCKETS = [
        ("B", 2,     10),
        ("C", 11,    50),
        ("D", 51,    200),
        ("E", 201,   500),
        ("F", 501,   1_000),
        ("G", 1_001, 5_000),
        ("H", 5_001, 10_000),
        ("I", 10_001, 10_000_000),
    ]

    # LinkedIn strips ALL URL filter params for company search and redirects to
    # a bare URL.  The only reliable approach is to apply filters via the UI
    # after page load — same technique used by SalesNavScraper.
    BASE_SEARCH_URL = "https://www.linkedin.com/search/results/companies/?origin=FACETED_SEARCH"

    # Human-readable labels LinkedIn shows in its Company size filter dropdown.
    _SIZE_LABELS = {
        "F": "501-1,000",
        "G": "1,001-5,000",
        "H": "5,001-10,000",
        "I": "10,001+",
    }

    @staticmethod
    def _ensure_company_size_param(url: str) -> str:
        """Make sure `companySize=["F","G","H","I"]` is present in the URL.

        LinkedIn uses the bracket+quote notation:
          companySize=%5B"F"%2C"G"%2C"H"%2C"I"%5D
        We inject it if the param is absent so the user doesn't have to remember
        to include the size filter when pasting a custom search URL.
        """
        import urllib.parse

        if "companySize" in url:
            return url  # already set by the user — leave it untouched

        min_hc = getattr(config, "MIN_HEADCOUNT", 500)
        # Build the list of size codes whose upper bound exceeds min_hc
        size_codes = [
            code for code, lo, hi in LinkedInCompanyScraper._SIZE_BUCKETS  # type: ignore[attr-defined]
            if hi > min_hc
        ]
        if not size_codes:
            return url

        # LinkedIn's exact encoding: brackets %-encoded, commas %-encoded,
        # but the letter values and surrounding quotes are left literal.
        inner   = "%2C".join(f'"{c}"' for c in size_codes)
        param   = f"companySize=%5B{inner}%5D"
        sep     = "&" if "?" in url else "?"
        new_url = url.rstrip("&") + sep + param
        log.info("  Injected companySize param: %s", param)
        return new_url

    def open_search(self) -> None:
        log.info("Opening LinkedIn company search ...")
        self._existing = load_json_store()

        custom_url = getattr(config, "CUSTOM_SEARCH_URL", "").strip()
        if custom_url:
            custom_url = self._ensure_company_size_param(custom_url)
            log.info("Custom search URL provided — navigating directly (skipping UI filters).")
            self.driver.get(custom_url)
            self._scroll_and_wait(3)
            self._take_debug_screenshot("page_loaded")
            log.info("Current URL: %s", self.driver.current_url)
        else:
            log.info("No custom URL — will apply geography & size filters via LinkedIn UI.")
            self.driver.get(self.BASE_SEARCH_URL)
            self._scroll_and_wait(3)
            self._take_debug_screenshot("page_loaded")
            log.info("Current URL: %s", self.driver.current_url)
            self._apply_ui_filters()
            self._scroll_and_wait(2)
            self._take_debug_screenshot("after_filters")
            log.info("URL after filters: %s", self.driver.current_url)

        # Capture a clean base URL (filters preserved, but no page/start/sid)
        # — this is what we'll append `page=N` to on every subsequent page.
        self._base_search_url = self._strip_pagination_params(self.driver.current_url)
        self._current_page    = 1
        log.info("Pagination base URL: %s", self._base_search_url)

    # ── UI filter helpers ──────────────────────────────────────────────────────

    def _apply_ui_filters(self) -> None:
        self._apply_geography_ui_filter()
        wait(self.driver, 1)
        self._apply_size_ui_filter()
        wait(self.driver, 2)

    def _click_ui_filter_button(self, *labels: str) -> bool:
        """Click the first visible filter button whose label matches any of *labels*."""
        for label in labels:
            for xpath in [
                f"//button[contains(@aria-label,'{label}')]",
                f"//button[normalize-space(.)='{label}']",
                f"//button[contains(normalize-space(.),'{label}')]",
            ]:
                try:
                    btn = WebDriverWait(self.driver, 4).until(
                        EC.element_to_be_clickable((By.XPATH, xpath)))
                    btn.click()
                    wait(self.driver, 1.5)
                    return True
                except TimeoutException:
                    continue
        log.warning("  Filter button not found (tried: %s)", list(labels))
        return False

    def _click_show_results(self) -> None:
        """Click the 'Show results' / 'Apply' button that closes a filter panel."""
        for xpath in [
            "//button[contains(normalize-space(.),'Show results')]",
            "//button[contains(normalize-space(.),'Apply')]",
            "//button[@data-test-reusables-filters-apply-btn]",
        ]:
            btns = self.driver.find_elements(By.XPATH, xpath)
            if btns:
                # Use the last match — LinkedIn sometimes renders a hidden one first
                btns[-1].click()
                wait(self.driver, 2)
                return

    def _apply_geography_ui_filter(self) -> None:
        regions   = getattr(config, "NORTH_INDIA_REGIONS", ["India"])
        search_term = regions[0] if regions else "India"
        log.info("  Geography filter → '%s' ...", search_term)

        if not self._click_ui_filter_button("Locations", "Location", "Geography"):
            return
        try:
            box = WebDriverWait(self.driver, 8).until(
                EC.presence_of_element_located((By.XPATH,
                    "//input[contains(translate(@placeholder,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
                    "'abcdefghijklmnopqrstuvwxyz'),'location')]"
                    " | //input[contains(@aria-label,'ocation')]"
                )))
            box.clear()
            box.send_keys(search_term)
            wait(self.driver, 1.5)

            # Prefer exact match to avoid "Indiana" when we type "India"
            exact   = self.driver.find_elements(By.XPATH,
                f"//*[normalize-space(text())='{search_term}']"
                f"[ancestor::*[contains(@class,'autocomplete') or contains(@class,'option')]]")
            partial = self.driver.find_elements(By.XPATH,
                f"//*[contains(text(),'{search_term}')]"
                f"[ancestor::*[contains(@class,'autocomplete') or contains(@class,'option')]]")
            picked = exact or partial
            if picked:
                picked[0].click()
                wait(self.driver, 1)
                log.info("    + %s selected", search_term)
            else:
                log.warning("    No autocomplete match for '%s'", search_term)

            self._click_show_results()
        except Exception as exc:
            log.warning("    Geography filter error: %s", exc)

    def _apply_size_ui_filter(self) -> None:
        min_hc = getattr(config, "MIN_HEADCOUNT", 500)
        wanted_codes = [
            code for code, lo, hi in self._SIZE_BUCKETS
            if hi > min_hc and code in self._SIZE_LABELS
        ]
        if not wanted_codes:
            return
        log.info("  Company size filter → %s ...",
                 [self._SIZE_LABELS[c] for c in wanted_codes])

        if not self._click_ui_filter_button("Company size", "Company Size"):
            return
        try:
            for code in wanted_codes:
                label_text = self._SIZE_LABELS[code]
                try:
                    # Try label element containing the size text
                    el = self.driver.find_element(By.XPATH,
                        f"//label[contains(.,'{label_text}')]")
                    el.click()
                    wait(self.driver, 0.4)
                    log.info("    + %s", label_text)
                except NoSuchElementException:
                    try:
                        # Fall back to checkbox whose value matches the code
                        cb = self.driver.find_element(By.XPATH,
                            f"//input[@type='checkbox'][@value='{code}']")
                        self.driver.execute_script("arguments[0].click()", cb)
                        wait(self.driver, 0.4)
                        log.info("    + %s (by value)", code)
                    except NoSuchElementException:
                        log.debug("    Size option '%s' not found in UI", label_text)
            self._click_show_results()
        except Exception as exc:
            log.warning("    Size filter error: %s", exc)

    # ── Page scraping ──────────────────────────────────────────────────────────

    def scrape_all_pages(self) -> None:
        page = 1
        max_companies = getattr(config, "MAX_COMPANIES", None)
        while True:
            if config.MAX_PAGES and page > config.MAX_PAGES:
                log.info("Reached MAX_PAGES limit (%d).", config.MAX_PAGES)
                break

            # Count only truly NEW companies (not already in JSON store)
            new_count = sum(
                1 for c in self.companies
                if (c.get("LinkedIn URL") or c.get("Company Name", "")) not in self._existing
            )
            if max_companies and new_count >= max_companies:
                log.info("Found %d new companies (limit %d). Stopping.", new_count, max_companies)
                break

            log.info("-- Page %d  (new so far: %d/%s) ...", page, new_count,
                     str(max_companies) if max_companies else "all")
            found = self._scrape_current_page()

            # Trim new companies to MAX_COMPANIES — keep all existing ones intact
            if max_companies:
                new_only  = [c for c in self.companies
                             if (c.get("LinkedIn URL") or c.get("Company Name","")) not in self._existing]
                old_ones  = [c for c in self.companies
                             if (c.get("LinkedIn URL") or c.get("Company Name","")) in self._existing]
                self.companies = old_ones + new_only[:max_companies]

            # Save partial results after every page
            if self.companies:
                save_results(self.companies, config.OUTPUT_FILE)

            if not found:
                self._consecutive_empty += 1
                if self._consecutive_empty >= 5:
                    log.info("5 consecutive empty pages — stopping.")
                    break
            else:
                self._consecutive_empty = 0

            if not self._go_to_next_page():
                log.info("No more pages.")
                break
            page += 1
            self._scroll_and_wait(config.PAGE_DELAY_SECONDS)

    def _scrape_current_page(self) -> bool:
        """Scrape visible cards. Returns True if any companies were found."""
        log.info("  URL: %s", self.driver.current_url)

        # Scroll until the card count stops growing (lazy-loaded results).
        # LinkedIn loads the main result list AFTER an initial render, so
        # scrolling once isn't always enough on later pages.
        cards = self._wait_for_cards()

        if not cards:
            self._js_debug_dump()
            log.warning("  No result cards found on this page.")
            self._take_debug_screenshot(f"empty_page_{len(self.companies)}")
            return False

        # Filter out cards that live in a "You might also like" / suggested
        # section — those are NOT part of the filtered search results.
        cards = [c for c in cards if not self._is_suggested_section(c)]
        log.info("  %d real result cards (after suggestion filter).", len(cards))

        before = len(self.companies)
        for card in cards:
            rec = self._extract_card(card)
            if rec:
                self.companies.append(rec)

        added = len(self.companies) - before
        log.info("  Extracted %d companies (page total).", added)
        return added > 0

    def _wait_for_cards(self, target: int = 10, max_attempts: int = 6) -> list:
        """Scroll + wait until card count stabilises (or hits *target*).

        Returns the final list of card WebElements (may be empty)."""
        last_count   = -1
        stable_loops = 0
        cards: list  = []

        for attempt in range(max_attempts):
            # Aggressive multi-step scroll to trigger lazy loading
            try:
                self.driver.execute_script(
                    "window.scrollTo(0, document.body.scrollHeight * 0.33);")
                time.sleep(0.6)
                self.driver.execute_script(
                    "window.scrollTo(0, document.body.scrollHeight * 0.66);")
                time.sleep(0.6)
                self.driver.execute_script(
                    "window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(0.8)
                self.driver.execute_script("window.scrollTo(0, 0);")  # back to top
                time.sleep(0.4)
            except Exception:
                time.sleep(1)

            for sel in self.CARD_SELECTORS:
                found = self.driver.find_elements(By.CSS_SELECTOR, sel)
                if found:
                    cards = found
                    break

            count = len(cards)
            if count >= target:
                log.info("  Loaded %d cards (target reached).", count)
                return cards

            if count == last_count and count > 0:
                stable_loops += 1
                if stable_loops >= 2:
                    log.info("  Card count stable at %d after %d attempts.",
                             count, attempt + 1)
                    return cards
            else:
                stable_loops = 0
                last_count   = count

            log.info("  Attempt %d/%d: %d cards so far, scrolling more...",
                     attempt + 1, max_attempts, count)

        return cards

    @staticmethod
    def _SUGGESTED_HEADINGS() -> tuple[str, ...]:
        return (
            "you might also like",
            "people also viewed",
            "companies you may want to follow",
            "recommended for you",
            "similar pages",
            "also viewed",
        )

    def _is_suggested_section(self, card) -> bool:
        """True if *card* sits inside a 'You might also like'-type section."""
        try:
            heading_text = self.driver.execute_script("""
                var card = arguments[0];
                // Walk up the DOM looking for the section's heading
                var el = card.parentElement;
                while (el && el.tagName !== 'BODY') {
                    var h = el.querySelector('h2, h3, [role="heading"]');
                    if (h) {
                        var t = (h.innerText || '').toLowerCase().trim();
                        if (t && !t.includes('search result')) return t;
                    }
                    el = el.parentElement;
                }
                return '';
            """, card) or ""
            heading_text = heading_text.lower()
            return any(h in heading_text for h in self._SUGGESTED_HEADINGS())
        except Exception:
            return False

    def _extract_card(self, card) -> Optional[dict]:
        try:
            js = """
            var card = arguments[0];
            var links = card.querySelectorAll('a[href*="/company/"][data-test-app-aware-link]');
            var nameLink = null;
            for (var i = 0; i < links.length; i++) {
                if (links[i].getAttribute('aria-hidden') !== 'true') {
                    nameLink = links[i]; break;
                }
            }
            var name = nameLink ? nameLink.innerText.trim() : '';
            var url  = nameLink ? nameLink.href.split('?')[0] : '';
            var lines = card.innerText.split('\\n')
                           .map(s => s.trim())
                           .filter(s => s.length > 0 && s !== name);
            return {name: name, url: url, lines: lines};
            """
            data = self.driver.execute_script(js, card)
            if not data or not data.get("name"):
                return None

            name  = data["name"]
            url   = data["url"]
            lines = data.get("lines", [])

            industry, location, followers, headcount, revenue = "", "", "", "", ""

            # LinkedIn uses • (U+2022 bullet) as the industry/location separator
            SEPARATORS = ("\u2022", "\u00b7", " · ", " • ")

            for line in lines:
                low = line.lower()
                # Followers — "1.2M followers"
                if "follower" in low:
                    followers = line
                # Employee count — "10,001+ employees" or "10,001+ employees on LinkedIn"
                elif "employee" in low:
                    headcount = line.replace(" on LinkedIn", "").replace(" on Linkedin", "").strip()
                # Revenue (Sales Navigator only) — "Revenue: $1B–$10B"
                elif "revenue" in low or "annual" in low:
                    revenue = line
                # Open positions — "29K jobs" — skip it
                elif "job" in low and not industry:
                    continue
                # Industry • Location  —  "IT Services • Delhi, India"
                elif any(sep in line for sep in SEPARATORS) and not industry:
                    sep_used = next(s for s in SEPARATORS if s in line)
                    parts = [p.strip() for p in line.split(sep_used)]
                    industry = parts[0] if parts else ""
                    location = parts[1] if len(parts) > 1 else ""

            # Fallback: if no separator-based split found, first clean line = industry
            if not industry:
                skip = {"follower", "employee", "revenue", "annual", "job"}
                non_skip = [l for l in lines
                            if not any(s in l.lower() for s in skip)
                            and not any(sep in l for sep in SEPARATORS)]
                industry = non_skip[0] if len(non_skip) > 0 else ""
                location  = non_skip[1] if len(non_skip) > 1 else ""

            log.debug("Card [%s] lines=%s hc=%r rev=%r", name, lines, headcount, revenue)

            # ── India-only filter ─────────────────────────────────────────────
            # LinkedIn's geoUrn filter also surfaces multinationals that have a
            # large India workforce (e.g. IBM, Accenture) even though their HQ
            # is overseas.  Drop any card whose location is clearly outside India.
            if not is_india_location(location):
                log.info("  Skipping '%s' — location '%s' is not in India",
                         name, location)
                return None

            existing = self._existing.get(url, {})
            return {
                "Company Name": name,
                "Industry":     industry  or existing.get("Industry",  ""),
                "Location":     location  or existing.get("Location",  ""),
                "Headcount":    headcount or existing.get("Headcount", ""),
                "Revenue":      revenue   or existing.get("Revenue",   ""),
                "Followers":    followers or existing.get("Followers", ""),
                "LinkedIn URL": url,
                "Website":      existing.get("Website", ""),
                # Carry over all _ metadata and HR fields
                **{k: v for k, v in existing.items()
                   if k.startswith("HR") or k.startswith("_")},
            }
        except Exception as exc:
            log.debug("Card extraction error: %s", exc)
            return None

    # ── Navigation ─────────────────────────────────────────────────────────────

    @staticmethod
    def _strip_pagination_params(url: str) -> str:
        """Remove `page=`, `start=`, AND `sid=` from the URL.

        Why strip `sid=` too:  the `sid` is LinkedIn's per-page search-session
        token.  Re-using the same `sid` across pages causes LinkedIn to serve
        page 1's cached results for every `page=N` request (confirmed by
        repeated identical output).  Dropping `sid=` forces LinkedIn to mint
        a fresh one for every page, which makes `page=N` work reliably.

        String substitution (NOT urllib.parse) preserves LinkedIn's non-
        standard encoding of params like
        `companySize=%5B"F"%2C"G"%2C"H"%2C"I"%5D` byte-for-byte.
        """
        import re as _re
        cleaned = url
        for name in ("page", "start", "sid"):
            cleaned = _re.sub(rf"[?&]{name}=[^&]*", "", cleaned)
        cleaned = cleaned.replace("?&", "?").rstrip("?&")
        return cleaned

    def _go_to_next_page(self) -> bool:
        """Advance to the next page using LinkedIn's `page=N` URL form.

        Empirical findings:
        • LinkedIn's own Next button generates URLs like `?...&page=N&sid=XYZ`
          with a fresh `sid` for each page.
        • Re-using a stale `sid` causes LinkedIn to return page 1 results for
          every subsequent `page=N`/`start=N` request.
        • Strategy: drop `sid` from base URL, navigate to
          `<base>&page=<N>` — LinkedIn will mint a fresh sid for each request.

        Caps at LinkedIn's 100-page (1 000-result) hard limit.
        """
        self._current_page += 1
        next_page = self._current_page

        if next_page > 100:
            log.info("  Reached LinkedIn's 100-page hard limit. Stopping.")
            return False

        base = self._base_search_url or self.driver.current_url
        sep  = "&" if "?" in base else "?"
        next_url = f"{base}{sep}page={next_page}"

        log.info("  → URL pagination: page=%d", next_page)
        self.driver.get(next_url)
        self._scroll_and_wait(1)

        # Verify LinkedIn honoured the page param (it drops it when out of results)
        import re as _re
        after_url   = self.driver.current_url
        ma          = _re.search(r"[?&]page=(\d+)", after_url)
        actual_page = int(ma.group(1)) if ma else 1
        if actual_page != next_page:
            log.info("  LinkedIn redirected to page=%d (expected %d) — no more pages.",
                     actual_page, next_page)
            return False

        return True

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _scroll_and_wait(self, seconds: float) -> None:
        """Scroll down to trigger lazy-load, then wait."""
        try:
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight / 2);")
            time.sleep(seconds / 2)
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(seconds / 2)
        except Exception:
            time.sleep(seconds)

    def _take_debug_screenshot(self, label: str) -> None:
        try:
            path = Path(__file__).parent / f"debug_{label}.png"
            self.driver.save_screenshot(str(path))
            log.info("  Screenshot saved: %s", path.name)
        except Exception:
            pass

    def _js_debug_dump(self) -> None:
        """Log the page title and first 300 chars of body text to help diagnose issues."""
        try:
            title = self.driver.title
            body  = self.driver.execute_script(
                "return document.body ? document.body.innerText.substring(0, 300) : 'no body';"
            )
            log.info("  Page title: %s", title)
            log.info("  Body preview: %s", body.replace("\n", " ")[:300])
        except Exception:
            pass


# ──────────────────────────────────────────────────────────────────────────────
# Company About-page Enrichment  (headcount, website, HQ)
# ──────────────────────────────────────────────────────────────────────────────
# Revenue Enrichment via Google Custom Search API
# ──────────────────────────────────────────────────────────────────────────────

class RevenueEnricher:
    """
    Uses the already-connected Chrome browser to Google each company's revenue.
    Searches: "<Company Name> annual revenue"
    Extracts revenue from Google's knowledge panel and search snippets.
    No API key needed.
    """

    _SEARCH_BASE = "https://www.google.com/search?q="

    # Ordered regex patterns — INR/crore first (India-specific), USD fallback
    _PATTERNS = [
        # "Revenue: ₹1,234 crore" / "revenue of Rs 56,000 crores"
        r"revenue[^\d₹$]{0,25}(?:₹|Rs\.?|INR)?\s*([\d,\.]+)\s*(crore|lakh|cr\b)",
        # "₹1,234 crore" / "Rs 5,000 Cr" standalone
        r"(?:₹|Rs\.?|INR)\s*([\d,\.]+)\s*(crore|lakh|cr\b|billion|million|trillion)",
        # "turnover of ₹..."
        r"turnover[^\d₹$]{0,25}(?:₹|Rs\.?|INR)?\s*([\d,\.]+)\s*(crore|lakh|cr\b|billion|million)",
        # USD fallback: "$12.5 billion"
        r"revenue[^\d$]{0,20}\$\s*([\d,\.]+)\s*(billion|million|trillion)",
        r"\$\s*([\d,\.]+)\s*(billion|million|trillion)",
    ]

    def __init__(self, driver: webdriver.Chrome):
        self.driver = driver

    def _extract_revenue_from_page(self) -> str:
        """Pull all visible text and run regex patterns to find a revenue figure."""
        try:
            text = self.driver.execute_script(
                "var el = document.getElementById('main') || document.getElementById('search') || document.body;"
                "return el ? el.innerText.substring(0, 5000) : '';"
            )
        except Exception:
            return ""

        if not text or len(text) < 50:
            log.debug("    Page text too short (%d chars) — possible CAPTCHA or block", len(text or ""))
            return ""

        # Log first 300 chars so we can see what Google returned
        log.debug("    Page preview: %s", text[:300].replace("\n", " "))

        for pattern in self._PATTERNS:
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                raw = m.group(0).strip()
                num_m = re.search(
                    r"(₹|Rs\.?|INR|\$)?\s*([\d,\.]+)\s*(trillion|billion|million|crore|lakh|cr\b)",
                    raw, re.IGNORECASE
                )
                if num_m:
                    prefix = num_m.group(1) or ""
                    amount = num_m.group(2).replace(",", "")
                    unit   = num_m.group(3).lower()
                    if unit == "cr":
                        unit = "crore"
                    if prefix.upper() in ("RS.", "RS", "INR"):
                        prefix = "₹"
                    return f"{prefix}{amount} {unit}".strip()
        return ""

    def enrich(self, companies: list[dict]) -> list[dict]:
        # Retry if previously marked fetched but Revenue is still empty
        pending = [c for c in companies if not c.get("_revenue_fetched") or not c.get("Revenue")]
        already = len(companies) - len(pending)
        if already:
            log.info("Revenue: skipping %d companies already fetched.", already)
        if not pending:
            log.info("All companies already have revenue data.")
            return companies

        log.info("Revenue lookup via Google for %d companies...", len(pending))
        store = load_json_store()

        for i, company in enumerate(pending):
            name = company.get("Company Name", "")
            if not name:
                company["_revenue_fetched"] = True
                continue

            log.info("  [%d/%d] %s", i + 1, len(pending), name)
            try:
                import urllib.parse
                query = urllib.parse.quote(f"{name} India annual revenue crore FY 2025-26")
                url   = f"{self._SEARCH_BASE}{query}"

                # Open a new tab using Selenium (bypasses Chrome popup blocker)
                original = self.driver.current_window_handle
                self.driver.switch_to.new_window('tab')
                self.driver.get(url)
                time.sleep(3)
                revenue = self._extract_revenue_from_page()
                self.driver.close()
                self.driver.switch_to.window(original)
            except Exception as exc:
                log.warning("    Google search error: %s", exc)
                # Make sure we switch back even on error
                try:
                    self.driver.switch_to.window(self.driver.window_handles[0])
                except Exception:
                    pass
                revenue = ""

            company["Revenue"] = revenue
            company["_revenue_fetched"] = True

            if revenue:
                log.info("    Revenue: %s", revenue)
            else:
                log.info("    Revenue: not found in snippets")

            key = (company.get("LinkedIn URL") or name).strip()
            if key in store:
                store[key].update({"Revenue": revenue, "_revenue_fetched": True})
            else:
                store[key] = company
            save_json_store(store)

            if (i + 1) % 5 == 0 or (i + 1) == len(pending):
                export_xlsx_csv(store)
                log.info("    [checkpoint] %d/%d done.", i + 1, len(pending))

            time.sleep(1)

        return companies


# ──────────────────────────────────────────────────────────────────────────────

class CompanyDetailEnricher:
    """
    Visits each company's /about/ page to extract:
      - Company size  (headcount)
      - Headquarters  (more accurate location)
      - Website
    Only visits companies where headcount is still empty.
    """

    _JS = """
    var result = {};
    // LinkedIn about-page uses <dl> blocks with <dt> labels and <dd> values
    var dts = document.querySelectorAll('dt');
    for (var i = 0; i < dts.length; i++) {
        var label = dts[i].innerText.trim().toLowerCase();
        var dd    = dts[i].nextElementSibling;
        if (!dd) continue;
        var val   = dd.innerText.trim();
        if (!val) continue;
        if (label.includes('company size'))   result.headcount    = val.split('\\n')[0].trim();
        if (label.includes('headquarters'))   result.headquarters = val.split('\\n')[0].trim();
        if (label.includes('website'))        result.website      = val.split('\\n')[0].trim();
        if (label.includes('industry'))       result.industry     = val.split('\\n')[0].trim();
    }
    // Fallback: look for the overview section spans
    if (!result.headcount) {
        var spans = document.querySelectorAll(
            '[data-test-id="about-us__size"] span, .org-about-company-module__company-size-definition-text');
        if (spans.length > 0) result.headcount = spans[0].innerText.trim();
    }
    return result;
    """

    def __init__(self, driver: webdriver.Chrome):
        self.driver = driver

    def enrich(self, companies: list[dict]) -> list[dict]:
        pending = [c for c in companies if not c.get("Headcount")]
        if not pending:
            log.info("All companies already have headcount data.")
            return companies

        log.info("About-page enrichment for %d companies (headcount missing)...", len(pending))
        store = load_json_store()

        for i, company in enumerate(pending):
            url  = company.get("LinkedIn URL", "")
            name = company.get("Company Name", "?")
            if not url:
                continue

            about_url = url.rstrip("/") + "/about/"
            log.info("  [%d/%d] %s", i + 1, len(pending), name)
            try:
                self.driver.get(about_url)
                time.sleep(2)
                details = self.driver.execute_script(self._JS) or {}

                if details.get("headcount"):
                    # Strip trailing "employees" variants for clean display
                    hc = details["headcount"].replace(" employees", "").strip()
                    company["Headcount"] = hc
                    log.info("    Headcount: %s", hc)
                else:
                    log.info("    Headcount: not found on about page")

                if details.get("headquarters") and not company.get("Location"):
                    company["Location"] = details["headquarters"]
                if details.get("website"):
                    company["Website"] = details["website"]
                if details.get("industry") and not company.get("Industry"):
                    company["Industry"] = details["industry"]

            except Exception as exc:
                log.warning("    About-page error for %s: %s", name, exc)

            # Keep JSON store in sync
            key = url.strip()
            if key in store:
                store[key].update(company)
            else:
                store[key] = company
            save_json_store(store)

            # Export every 5 companies
            if (i + 1) % 5 == 0 or (i + 1) == len(pending):
                export_xlsx_csv(store)
                log.info("    [checkpoint] %d/%d done.", i + 1, len(pending))

            time.sleep(1)

        return companies



class HRContactLookup:
    """
    For each scraped company, visits the LinkedIn People tab filtered by HR
    keywords and returns up to N profile links of currently-employed HR staff.
    """

    # Senior HR roles to target — must match (case-insensitive) any part of the title
    HR_TITLES = [
        "HR Head",
        "Head of HR",
        "Head - HR",
        "CHRO",
        "Chief Human Resource",
        "Chief People",
        "Deputy HR",
        "Deputy - HR",
        "HR Manager",
        "Manager - HR",
        "Manager HR",
        "Assistant General Manager",   # catches AGM HR
        "AGM - HR",
        "AGM HR",
        "Director HR",
        "Director - HR",
        "HR Director",
        "HR Compliance",
        "VP HR",
        "VP - HR",
        "Vice President HR",
        "Vice President - HR",
        "Senior Manager HR",
        "Senior Manager - HR",
    ]

    # Keywords to search on LinkedIn People tab — targeted, not generic "HR"
    HR_SEARCH_KEYWORDS = [
        "CHRO",
        "HR Head",
        "HR Manager",
        "HR Director",
        "AGM HR",
    ]

    def __init__(self, driver: webdriver.Chrome):
        self.driver = driver

    def enrich(self, companies: list[dict]) -> list[dict]:
        enabled = getattr(config, "SCRAPE_HR_CONTACTS", True)
        if not enabled:
            log.info("HR contact lookup is disabled in config.")
            return companies

    def enrich(self, companies: list[dict]) -> list[dict]:
        enabled = getattr(config, "SCRAPE_HR_CONTACTS", True)
        if not enabled:
            log.info("HR contact lookup is disabled in config.")
            return companies

        limit  = getattr(config, "HR_CONTACTS_PER_COMPANY", 8)
        delay  = getattr(config, "HR_LOOKUP_DELAY", 2)

        # Only process companies that don't have HR data yet
        pending = [c for c in companies if not c.get("_hr_fetched")]
        already = len(companies) - len(pending)
        if already:
            log.info("Skipping %d companies that already have HR data.", already)
        if not pending:
            log.info("All companies already have HR data -- skipping lookup.")
            return companies

        log.info("HR lookup for %d companies ...", len(pending))
        store = load_json_store()

        for i, company in enumerate(pending):
            url  = company.get("LinkedIn URL", "")
            name = company.get("Company Name", "?")
            if not url:
                company["_hr_fetched"] = True
                continue

            log.info("  [%d/%d] %s", i+1, len(pending), name)
            contacts = self._get_hr_contacts(url, limit)
            for j, c in enumerate(contacts, 1):
                company[f"HR{j}_Name"]    = c.get("name",  "")
                company[f"HR{j}_Title"]   = c.get("title", "")
                company[f"HR{j}_Profile"] = c.get("url",   "")
            company["_hr_fetched"] = True
            log.info("    Found %d HR contact(s).", len(contacts))

            # Update JSON store and export every 5 companies
            key = url.strip()
            if key in store:
                store[key].update(company)
            else:
                store[key] = company
            save_json_store(store)
            if (i + 1) % 5 == 0 or (i + 1) == len(pending):
                export_xlsx_csv(store)
                log.info("    [checkpoint] %d/%d done.", i+1, len(pending))

            time.sleep(delay)

        return companies

        return companies

    def _get_hr_contacts(self, company_url: str, limit: int) -> list[dict]:
        """Visit the company People tab and extract HR profiles."""
        slug = company_url.rstrip("/").split("/")[-1]
        contacts = []

        for keyword in self.HR_SEARCH_KEYWORDS:
            if len(contacts) >= limit:
                break
            people_url = (
                f"https://www.linkedin.com/company/{slug}/people/"
                f"?keywords={keyword.replace(' ', '%20')}"
            )
            try:
                self.driver.get(people_url)
                time.sleep(2.5)

                if "login" in self.driver.current_url or "authwall" in self.driver.current_url:
                    log.warning("    Login wall hit during HR lookup — stopping.")
                    break

                js = """
                var cards = document.querySelectorAll(
                    'a[href*="/in/"][data-test-app-aware-link], li.org-people-profile-card__profile-card-spacing'
                );
                var results = [];
                for (var i = 0; i < Math.min(cards.length, 20); i++) {
                    var card = cards[i];
                    // Try to get the profile link
                    var link = card.closest ? card.closest('li') : null;
                    var aTag = card.tagName === 'A' ? card : (link ? link.querySelector('a[href*="/in/"]') : null);
                    if (!aTag) continue;
                    var profileUrl = aTag.href ? aTag.href.split('?')[0] : '';
                    if (!profileUrl || profileUrl.includes('/company/')) continue;

                    // Name and title from card text lines
                    var li = aTag.closest('li') || aTag.parentElement;
                    var lines = li ? li.innerText.split('\\n').map(s=>s.trim()).filter(s=>s) : [];
                    results.push({url: profileUrl, name: lines[0]||'', title: lines[1]||''});
                }
                return results;
                """
                found = self.driver.execute_script(js) or []

                for person in found:
                    url   = person.get("url",   "").strip()
                    name  = person.get("name",  "").strip()
                    title = person.get("title", "").strip()

                    # Only include if URL looks like a real profile
                    if not url or "/in/" not in url:
                        continue
                    # Deduplicate
                    if any(c["url"] == url for c in contacts):
                        continue
                    # Must match a senior HR role — skip generic HR/recruiter titles
                    title_lower = title.lower()
                    if not any(t.lower() in title_lower for t in self.HR_TITLES):
                        continue
                    contacts.append({"name": name, "title": title, "url": url})
                    if len(contacts) >= limit:
                        break

            except Exception as exc:
                log.debug("    HR lookup error for %s: %s", slug, exc)

        return contacts[:limit]


# ──────────────────────────────────────────────────────────────────────────────
# JSON data store  (primary)  +  XLSX/CSV export  (secondary)
# ──────────────────────────────────────────────────────────────────────────────

JSON_FILE = Path(__file__).resolve().parent / "companies_data.json"


def load_json_store() -> dict:
    """Load existing JSON store. Returns dict keyed by LinkedIn URL."""
    # Also check for a valid backup (.tmp left from a previous atomic write)
    for candidate in [JSON_FILE, JSON_FILE.with_suffix(".tmp")]:
        if not candidate.exists():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                store = {r.get("LinkedIn URL", r.get("Company Name", str(i))): r
                         for i, r in enumerate(raw)}
            else:
                store = raw
            if store:
                log.info("Loaded %d companies from %s", len(store), candidate.name)
                return store
        except Exception as exc:
            log.warning("Could not read %s: %s — will start fresh.", candidate.name, exc)
    return {}


def save_json_store(store: dict) -> None:
    """Persist the store dict to JSON using an atomic write (temp → rename)."""
    records = list(store.values())
    content = json.dumps(records, ensure_ascii=False, indent=2)
    tmp = JSON_FILE.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(JSON_FILE)   # atomic on all OSes


def export_xlsx_csv(store: dict) -> None:
    """Export the current JSON store to a single XLSX + CSV (no timestamped copies)."""
    if not store:
        return
    records = list(store.values())
    df = pd.DataFrame(records)
    # Move metadata cols to end
    meta_cols = [c for c in df.columns if c.startswith("_")]
    other_cols = [c for c in df.columns if not c.startswith("_")]
    df = df[other_cols + meta_cols]
    df.index = range(1, len(df) + 1)

    xlsx_path = Path(config.OUTPUT_FILE)
    df.to_excel(xlsx_path, index_label="S.No.")
    df.to_csv(xlsx_path.with_suffix(".csv"), index_label="S.No.")
    log.info("Exported %d companies -> %s + .csv", len(df), xlsx_path.name)


def merge_into_store(store: dict, new_companies: list[dict]) -> tuple[int, int]:
    """
    Merge new_companies into store.
    Returns (added, updated) counts.
    Deduplicates by LinkedIn URL; falls back to Company Name.
    """
    from datetime import datetime
    now = datetime.now().isoformat(timespec="seconds")
    added = updated = 0
    for company in new_companies:
        key = (company.get("LinkedIn URL") or company.get("Company Name") or "").strip()
        if not key:
            continue
        if key in store:
            existing = store[key]
            # Always refresh these fields — old data may have had wrong values
            for field in ("Headcount", "Revenue", "Followers", "Industry", "Location"):
                if company.get(field):
                    existing[field] = company[field]
            existing["_updated_at"] = now
            updated += 1
        else:
            company["_scraped_at"] = now
            company["_updated_at"] = now
            company["_hr_fetched"] = False
            store[key] = company
            added += 1
    return added, updated


def save_results(companies: list[dict], output_file: str, final: bool = False) -> None:
    """Merge new companies into JSON store, then export XLSX/CSV."""
    if not companies:
        log.warning("No companies found — nothing to save.")
        return

    store = load_json_store()
    added, updated = merge_into_store(store, companies)
    save_json_store(store)
    log.info("JSON store: %d total | +%d new | ~%d updated", len(store), added, updated)

    # Always keep XLSX/CSV in sync
    export_xlsx_csv(store)



# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

def detect_scraper_mode(driver: webdriver.Chrome) -> str:
    """Check if the user has LinkedIn Sales Navigator access."""
    driver.get("https://www.linkedin.com/sales/home")
    wait(driver, 3)
    if "sales" in driver.current_url and "login" not in driver.current_url:
        return "sales_navigator"
    return "regular"


def main() -> None:
    log.info("=" * 60)
    log.info("LinkedIn Company Scraper")
    log.info("Filters: headcount > %d | revenue %d-%s Cr | region: All India",
             config.MIN_HEADCOUNT,
             config.MIN_REVENUE_CRORES,
             getattr(config, "MAX_REVENUE_CRORES", "unlimited"))
    log.info("=" * 60)

    driver = connect_to_existing_chrome(config.CHROME_DEBUG_PORT)

    mode = detect_scraper_mode(driver)
    log.info("Mode detected: %s", mode.replace("_", " ").title())

    if mode == "sales_navigator":
        scraper = SalesNavScraper(driver)
        scraper.open_search()
        scraper.apply_filters()
        scraper.scrape_all_pages()
        companies = scraper.companies
    else:
        log.info(
            "Sales Navigator not detected — using regular LinkedIn search.\n"
            "Note: Revenue filter cannot be applied on regular LinkedIn."
        )
        scraper = LinkedInCompanyScraper(driver)
        scraper.open_search()
        scraper.scrape_all_pages()
        companies = scraper.companies

    save_results(companies, config.OUTPUT_FILE, final=True)
    log.info("Done — {} companies saved. Use 'Get Details' in the dashboard to enrich individual companies.".format(len(companies)))


def main_enrich(linkedin_url: str) -> None:
    """Enrich a single company (headcount, revenue, HR contacts) by its LinkedIn URL."""
    # Normalise — strip query string and trailing slash
    linkedin_url = linkedin_url.split("?")[0].rstrip("/")
    log.info("Single-company enrichment: %s", linkedin_url)

    driver = connect_to_existing_chrome(config.CHROME_DEBUG_PORT)
    store  = load_json_store()

    # Locate the company record in the store
    company: dict | None = None
    for key, val in store.items():
        stored = (val.get("LinkedIn URL") or key).split("?")[0].rstrip("/")
        if stored == linkedin_url:
            company = val
            break

    if not company:
        log.warning("Company not found in store — creating stub record.")
        company = {"LinkedIn URL": linkedin_url, "Company Name": ""}

    # Clear enrichment flags so all three enrichers re-run
    for flag in ("_revenue_fetched", "_hr_fetched"):
        company.pop(flag, None)

    log.info("Enriching: %s", company.get("Company Name") or linkedin_url)
    companies = [company]
    companies = CompanyDetailEnricher(driver).enrich(companies)
    companies = RevenueEnricher(driver).enrich(companies)
    companies = HRContactLookup(driver).enrich(companies)
    log.info("Enrichment complete.")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--enrich-url", default="", help="Enrich a single company by LinkedIn URL")
    args, _ = ap.parse_known_args()
    if args.enrich_url:
        main_enrich(args.enrich_url)
    else:
        main()
