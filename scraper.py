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
        log.info("  Setting geography filter to North India regions ...")
        if not self._click_filter_button("Geography"):
            return
        for region in config.NORTH_INDIA_REGIONS:
            try:
                search_box = self.driver.find_element(
                    By.XPATH,
                    "//input[contains(@placeholder,'Search locations') or contains(@aria-label,'Geography')]",
                )
                search_box.clear()
                search_box.send_keys(region)
                wait(self.driver, 1.5)
                # Click first autocomplete result that matches
                results = self.driver.find_elements(
                    By.XPATH,
                    f"//li[contains(@class,'autocomplete')]//span[contains(text(),'{region}')]",
                )
                if results:
                    results[0].click()
                    wait(self.driver, 0.8)
                    log.info("    + %s", region)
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
        self._existing: dict = {}  # populated by open_search from JSON store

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

    @property
    def SEARCH_URL(self) -> str:
        """Build search URL dynamically from config headcount + GeoURNs."""
        import urllib.parse

        min_hc = getattr(config, "MIN_HEADCOUNT", 500)

        # Include all buckets whose MAX is >= min_hc
        size_params = "&".join(
            f"companySize={code}"
            for code, lo, hi in self._SIZE_BUCKETS
            if hi >= min_hc
        )

        try:
            urns = config.SELECTED_GEO_URNS
        except AttributeError:
            urns = ["105556991","100025711","103641578","103688848",
                    "102316672","102713980","104015428","103556400","100025415"]
        geo_param = urllib.parse.quote(json.dumps(urns))

        url = (
            "https://www.linkedin.com/search/results/companies/"
            f"?{size_params}"
            f"&geoUrn={geo_param}"
            "&origin=FACETED_SEARCH"
        )
        log.info("Search URL company sizes (min %d): %s", min_hc,
                 [c for c, lo, hi in self._SIZE_BUCKETS if hi >= min_hc])
        return url

    def open_search(self) -> None:
        log.info("Opening LinkedIn company search ...")
        # Pre-load existing store so we can skip duplicates and already-fetched HR
        self._existing = load_json_store()
        self.driver.get(self.SEARCH_URL)
        self._scroll_and_wait(4)
        self._take_debug_screenshot("page_loaded")
        log.info("Current URL: %s", self.driver.current_url)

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
                if self._consecutive_empty >= 2:
                    log.info("Two consecutive empty pages - stopping.")
                    break
            else:
                self._consecutive_empty = 0

            if not self._go_to_next_page():
                log.info("No 'Next' button found - done.")
                break
            page += 1
            self._scroll_and_wait(config.PAGE_DELAY_SECONDS)

    def _scrape_current_page(self) -> bool:
        """Scrape visible cards. Returns True if any companies were found."""
        self._scroll_and_wait(2)

        # Try to find cards with each selector strategy
        cards = []
        for sel in self.CARD_SELECTORS:
            cards = self.driver.find_elements(By.CSS_SELECTOR, sel)
            if cards:
                log.info("  Selector '%s' matched %d cards.", sel, len(cards))
                break

        if not cards:
            # Last resort: use JavaScript to inspect the page
            self._js_debug_dump()
            log.warning("  No result cards found on this page.")
            self._take_debug_screenshot(f"empty_page_{len(self.companies)}")
            return False

        before = len(self.companies)
        for card in cards:
            rec = self._extract_card(card)
            if rec:
                self.companies.append(rec)

        added = len(self.companies) - before
        log.info("  Extracted %d companies (page total).", added)
        return added > 0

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

    def _go_to_next_page(self) -> bool:
        selectors = [
            "//button[@aria-label='Next' and not(@disabled)]",
            "//button[contains(@class,'next') and not(@disabled)]",
            "//a[@aria-label='Next']",
        ]
        for xpath in selectors:
            try:
                btn = self.driver.find_element(By.XPATH, xpath)
                self.driver.execute_script("arguments[0].click();", btn)
                self._scroll_and_wait(1)
                return True
            except NoSuchElementException:
                continue
        return False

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
    log.info("Filters: headcount > %d | revenue %d-%s Cr | region: North India",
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

    # Enrich each company with headcount from their About page
    companies = CompanyDetailEnricher(driver).enrich(companies)

    # Enrich each company with revenue by Googling in the connected Chrome
    companies = RevenueEnricher(driver).enrich(companies)

    # Enrich each company with HR contacts
    companies = HRContactLookup(driver).enrich(companies)

    save_results(companies, config.OUTPUT_FILE, final=True)
    log.info("Done.")


if __name__ == "__main__":
    main()
