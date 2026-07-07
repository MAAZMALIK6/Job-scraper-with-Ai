"""
Portal-specific scraping functions for the D365 Job Scraper.
Each function has the same signature:
    async def scrape_<name>(page, queries, config) -> list[dict]
Returns list of dicts with keys: title, company, location, portal, link, salary, job_type, date_posted

Tier API  — open JSON APIs or RSS feeds; zero bot detection; no Playwright DOM required.
Tier A    — low bot detection; standard Playwright DOM scraping.
Tier B    — higher detection; behavioral simulation, extra delays.
Tier C    — aggregators / niche boards.
"""

import asyncio
import os
import random
import logging
import re
import json
import xml.etree.ElementTree as ET
import urllib.request
from urllib.parse import quote_plus, urlparse

logger = logging.getLogger("job_scraper")


# ── Exceptions ───────────────────────────────────────────────────────────────

class PortalTimeoutAbort(Exception):
    """Raised when a portal exceeds max_portal_timeouts consecutive navigation failures."""
    pass


class PortalEmptyAbort(Exception):
    """Raised when a portal returns 0 job cards on max_portal_empty_tries+ attempts."""
    pass


# ── D365 keyword filter (used by API/RSS portals for local relevance filtering) ─
_D365_KW = frozenset([
    "dynamics", "d365", "power platform", "powerapps", "power apps",
    "power automate", "power bi", "powerbi", "dataverse",
    "business central", "finance & operations", "finance and operations",
    "supply chain", "field service", "copilot studio",
    "model-driven", "canvas app", "dynamics crm", "dynamics 365",
    "dynamics nav", "dynamics gp", "dynamics ax", "f&o", "ce developer",
])


def _matches_d365(text: str) -> bool:
    """Return True if text contains any D365/Power Platform keyword."""
    lower = text.lower()
    return any(kw in lower for kw in _D365_KW)


# ── User-Agent pool ──────────────────────────────────────────────────────────
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36 Edg/123.0.0.0",
]


def _random_ua() -> str:
    return random.choice(USER_AGENTS)


async def _human_delay(config: dict):
    """Random delay between requests to appear human."""
    delay = random.uniform(config["min_delay_seconds"], config["max_delay_seconds"])
    await asyncio.sleep(delay)


async def _slow_scroll(page):
    """Simulate human-like scrolling for Tier B portals."""
    for _ in range(3):
        await page.mouse.wheel(0, random.randint(200, 500))
        await asyncio.sleep(random.uniform(0.3, 0.8))
    await asyncio.sleep(random.uniform(1, 2))


async def _retry_goto(page, url, config: dict, portal: str, timeout: int = 45000,
                      wait_until: str = "domcontentloaded", timeout_tracker: list = None):
    """Navigate to URL with retry logic and exponential backoff.

    timeout_tracker: optional mutable list[int] with a single counter. Each complete
    navigation failure (all retries exhausted) increments timeout_tracker[0]. When the
    count reaches config['max_portal_timeouts'] (default 3), PortalTimeoutAbort is raised.
    """
    max_retries = config.get("max_retries", 3)
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    for attempt in range(1, max_retries + 1):
        try:
            await page.goto(url, timeout=timeout, wait_until=wait_until)
            return True
        except Exception as e:
            # Count every individual timeout/failure toward the portal limit
            if timeout_tracker is not None:
                timeout_tracker[0] += 1
                if timeout_tracker[0] >= max_portal_timeouts:
                    raise PortalTimeoutAbort(
                        f"[{portal}] {timeout_tracker[0]} navigation failures — skipping portal"
                    )
            if attempt < max_retries:
                backoff = 2 ** attempt + random.uniform(0, 1)
                logger.warning(f"[{portal}] Attempt {attempt}/{max_retries} failed: {e} — retrying in {backoff:.1f}s")
                await asyncio.sleep(backoff)
            else:
                logger.warning(f"[{portal}] All {max_retries} attempts failed for {url}: {e}")
                return False


async def _api_get(page, url: str, as_json: bool = True):
    """Make a GET request using Playwright's APIRequestContext — no extra dependencies.

    Uses the browser context's network stack (inherits User-Agent, cookies, etc.).
    Returns parsed JSON (dict/list) when as_json=True, or raw text otherwise.
    Raises Exception on non-2xx HTTP responses.
    """
    resp = await page.context.request.get(
        url,
        headers={
            "User-Agent": _random_ua(),
            "Accept": "application/json, application/rss+xml, text/xml, */*",
        },
    )
    if not resp.ok:
        raise Exception(f"HTTP {resp.status} for {url}")
    return await resp.json() if as_json else await resp.text()


async def _safe_extract(element, selector, attribute=None):
    """Safely extract text or attribute from an element, returning '' on failure."""
    try:
        el = await element.query_selector(selector)
        if el is None:
            return ""
        if attribute:
            return (await el.get_attribute(attribute) or "").strip()
        return (await el.inner_text()).strip()
    except Exception:
        return ""


def _make_job(title, company, location, portal, link, salary="", job_type="", date_posted="", description=""):
    """Create a standardized job dict."""
    return {
        "title": title, "company": company, "location": location,
        "portal": portal, "link": link, "salary": salary,
        "job_type": job_type, "date_posted": date_posted,
        "description": description,
    }


def _extract_date_from_lines(lines: list[str]) -> str:
    """Try to find a date/recency string in a list of card text lines."""
    date_keywords = ["ago", "today", "yesterday", "just now", "just posted",
                     "new", "hour", "day", "week", "month", "posted"]
    for line in lines:
        lower = line.lower().strip()
        if any(kw in lower for kw in date_keywords) and len(lower) < 50:
            return line.strip()
    return ""


# ═══════════════════════════════════════════════════════════════════════════════
# TIER API — Open APIs / RSS feeds — zero bot detection, scraped first
# ═══════════════════════════════════════════════════════════════════════════════


async def scrape_remoteok(page, queries: list[str], config: dict) -> list[dict]:
    """RemoteOK — official open JSON API. No Playwright DOM scraping needed.
    Endpoint: https://remoteok.com/api — returns full job feed; index 0 is metadata.
    Filtered locally by D365 keywords. No per-query loop (global feed)."""
    portal = "RemoteOK"
    max_results = config.get("max_results_per_portal", 100)
    jobs = []
    try:
        data = await _api_get(page, "https://remoteok.com/api")
        if not isinstance(data, list) or len(data) < 2:
            logger.warning(f"[{portal}] Unexpected API response format")
            return jobs
        # Index 0 is the API legal/metadata object — skip it
        for item in data[1:]:
            if not isinstance(item, dict):
                continue
            if len(jobs) >= max_results:
                break
            title = item.get("position", "") or ""
            desc = item.get("description", "") or ""
            tags = item.get("tags", []) or []
            tag_str = " ".join(tags) if isinstance(tags, list) else str(tags)
            if not _matches_d365(f"{title} {desc} {tag_str}"):
                continue
            date_raw = item.get("date", "")
            date_posted = date_raw[:10] if date_raw else ""
            link = item.get("url", "") or f"https://remoteok.com/l/{item.get('id', '')}"
            salary_raw = item.get("salary", "") or ""
            jobs.append(_make_job(
                title=title,
                company=item.get("company", ""),
                location=item.get("location", "") or "Remote",
                portal=portal,
                link=link,
                salary=str(salary_raw) if salary_raw else "",
                job_type=", ".join(tags[:3]) if tags else "",
                date_posted=date_posted,
            ))
        logger.info(f"[{portal}] API returned {len(jobs)} D365-relevant jobs")
    except Exception as e:
        logger.warning(f"[{portal}] API call failed: {e}")
    return jobs


async def scrape_weworkremotely(page, queries: list[str], config: dict) -> list[dict]:
    """We Work Remotely — official RSS feeds, no auth, no bot detection.
    Fetches programming + devops-sysadmin category feeds and filters locally.
    No per-query loop (RSS feeds are global category feeds)."""
    portal = "WeWorkRemotely"
    max_results = config.get("max_results_per_portal", 100)
    jobs = []
    RSS_FEEDS = [
        "https://weworkremotely.com/categories/remote-programming-jobs.rss",
        "https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss",
    ]
    for feed_url in RSS_FEEDS:
        if len(jobs) >= max_results:
            break
        try:
            xml_text = await _api_get(page, feed_url, as_json=False)
            root = ET.fromstring(xml_text)
            # WWR uses a custom XML namespace for fields like <wwr:company-name>
            WWR_NS = "http://weworkremotely.com/"
            for item in root.findall(".//item"):
                if len(jobs) >= max_results:
                    break
                title_el = item.find("title")
                title = (title_el.text or "").strip() if title_el is not None else ""
                # Strip CDATA wrappers if present
                title = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", title).strip()

                desc_el = item.find("description")
                desc = (desc_el.text or "") if desc_el is not None else ""

                if not _matches_d365(f"{title} {desc}"):
                    continue

                # <link> in RSS is text content between tags (not an attribute)
                link = ""
                link_el = item.find("link")
                if link_el is not None:
                    # In RSS 2.0, <link> text is sometimes empty with CDATA in tail
                    link = (link_el.text or "").strip()
                    if not link and link_el.tail:
                        link = link_el.tail.strip()
                if link and not link.startswith("http"):
                    link = f"https://weworkremotely.com{link}"

                pub_el = item.find("pubDate")
                date_posted = (pub_el.text or "").strip() if pub_el is not None else ""

                # WWR-specific namespace fields
                region_el = item.find(f"{{{WWR_NS}}}region")
                location = (region_el.text or "Remote").strip() if region_el is not None else "Remote"

                company_el = item.find(f"{{{WWR_NS}}}company-name")
                company = (company_el.text or "").strip() if company_el is not None else ""

                # Fallback: extract company from <title> which is often "Company: Title"
                if not company and ": " in title:
                    parts = title.split(": ", 1)
                    company = parts[0].strip()
                    title = parts[1].strip()

                if title:
                    jobs.append(_make_job(title, company, location, portal, link, "", "", date_posted))

            logger.info(f"[{portal}] RSS '{feed_url.split('/')[-1]}': {len(jobs)} D365 jobs total")
        except Exception as e:
            logger.warning(f"[{portal}] RSS feed {feed_url} failed: {e}")

    return jobs


async def scrape_remotive(page, queries: list[str], config: dict) -> list[dict]:
    """Remotive — free public JSON API, no auth required.
    Endpoint: https://remotive.com/api/remote-jobs?category=<cat>&limit=100
    Fetches software-dev and devops-sysadmin categories, filters locally."""
    portal = "Remotive"
    max_results = config.get("max_results_per_portal", 100)
    jobs = []
    CATEGORIES = ["software-dev", "devops-sysadmin", "product"]
    for category in CATEGORIES:
        if len(jobs) >= max_results:
            break
        url = f"https://remotive.com/api/remote-jobs?category={category}&limit=100"
        try:
            data = await _api_get(page, url)
            for item in data.get("jobs", []):
                if len(jobs) >= max_results:
                    break
                title = item.get("title", "") or ""
                desc = item.get("description", "") or ""
                tags = item.get("tags", "") or ""
                if isinstance(tags, list):
                    tags = " ".join(tags)
                if not _matches_d365(f"{title} {desc} {tags}"):
                    continue
                date_raw = item.get("publication_date", "")
                date_posted = date_raw[:10] if date_raw else ""
                salary = item.get("salary", "") or ""
                jobs.append(_make_job(
                    title=title,
                    company=item.get("company_name", ""),
                    location=item.get("candidate_required_location", "") or "Remote",
                    portal=portal,
                    link=item.get("url", ""),
                    salary=str(salary) if salary else "",
                    job_type=item.get("job_type", ""),
                    date_posted=date_posted,
                ))
            logger.info(f"[{portal}] Category '{category}': {len(jobs)} D365 jobs total")
        except Exception as e:
            logger.warning(f"[{portal}] API failed for category '{category}': {e}")
    return jobs


async def scrape_jobspresso(page, queries: list[str], config: dict) -> list[dict]:
    """Jobspresso — WordPress-powered curated remote board.
    Uses WP REST API: /wp-json/wp/v2/job_listing — no auth, no bot detection.
    Filters locally by D365 keywords on title + excerpt."""
    portal = "Jobspresso"
    max_results = config.get("max_results_per_portal", 100)
    jobs = []
    url = "https://jobspresso.co/wp-json/wp/v2/job_listing?per_page=100&_embed=true"
    try:
        data = await _api_get(page, url)
        if not isinstance(data, list):
            logger.warning(f"[{portal}] Unexpected WP API response format")
            return jobs
        for item in data:
            if len(jobs) >= max_results:
                break
            title = (item.get("title", {}) or {}).get("rendered", "") or ""
            # Strip HTML entities from title
            title = re.sub(r"<[^>]+>", "", title).strip()
            excerpt = (item.get("excerpt", {}) or {}).get("rendered", "") or ""
            excerpt_clean = re.sub(r"<[^>]+>", " ", excerpt)
            if not _matches_d365(f"{title} {excerpt_clean}"):
                continue
            link = item.get("link", "")
            date_raw = item.get("date", "")
            date_posted = date_raw[:10] if date_raw else ""
            # WP meta fields for company/location vary by theme
            meta = item.get("meta", {}) or {}
            company = (meta.get("job_company", "") or meta.get("_company_name", "")
                       or meta.get("_job_location", "").split(",")[0] or "")
            location = (meta.get("job_location", "") or meta.get("_job_location", "") or "Remote")
            if title:
                jobs.append(_make_job(title, company, location, portal, link, "", "", date_posted))
        logger.info(f"[{portal}] WP API returned {len(jobs)} D365-relevant jobs")
    except Exception as e:
        logger.warning(f"[{portal}] WP API failed: {e}")
    return jobs


async def scrape_workingnomads(page, queries: list[str], config: dict) -> list[dict]:
    """Working Nomads — public JSON API, no auth required.
    Endpoint: https://www.workingnomads.com/api/exposed_jobs/?category=development
    Filters locally by D365 keywords."""
    portal = "WorkingNomads"
    max_results = config.get("max_results_per_portal", 100)
    jobs = []
    url = "https://www.workingnomads.com/api/exposed_jobs/?category=development"
    try:
        data = await _api_get(page, url)
        if not isinstance(data, list):
            logger.warning(f"[{portal}] Unexpected API response format")
            return jobs
        for item in data:
            if len(jobs) >= max_results:
                break
            title = item.get("title", "") or ""
            desc = item.get("description", "") or ""
            tags_raw = item.get("tags", []) or []
            tag_str = " ".join(tags_raw) if isinstance(tags_raw, list) else str(tags_raw)
            if not _matches_d365(f"{title} {desc} {tag_str}"):
                continue
            date_raw = item.get("pub_date", "")
            date_posted = date_raw[:10] if date_raw else ""
            jobs.append(_make_job(
                title=title,
                company=item.get("company", ""),
                location=item.get("location", "") or "Remote",
                portal=portal,
                link=item.get("url", ""),
                salary="",
                job_type="",
                date_posted=date_posted,
            ))
        logger.info(f"[{portal}] API returned {len(jobs)} D365-relevant jobs")
    except Exception as e:
        logger.warning(f"[{portal}] API failed: {e}")
    return jobs


# ═══════════════════════════════════════════════════════════════════════════════
# TIER A PORTALS — Low bot detection
# ═══════════════════════════════════════════════════════════════════════════════


async def scrape_dice(page, queries: list[str], config: dict) -> list[dict]:
    """Dice.com — tech-focused job board. SPA requires networkidle wait.
    Paginated with date sorting and retry logic."""
    jobs = []
    portal = "Dice"
    dice_cfg = config.get("dice", {})
    max_results = dice_cfg.get("max_results", config.get("max_results_per_portal", 30))
    max_pages = config.get("max_pages", 2)
    max_days = config.get("max_days_old", 7)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)
    # Dice postedDate filter: ONE=24h, TWO=48h, THREE=3d, SEVEN=7d, FOURTEEN=14d, ANY=all
    date_map = {1: "ONE", 2: "TWO", 3: "THREE", 7: "SEVEN", 14: "FOURTEEN"}
    date_filter = date_map.get(max_days, "SEVEN")

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.dice.com/jobs?q={quote_plus(query)}"
                f"&countryCode=US&radius=30&radiusUnit=mi&page={page_num}"
                f"&pageSize=20&language=en&filters.isRemote=true"
                f"&filters.postedDate={date_filter}&sort=date"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     wait_until="networkidle", timeout_tracker=timeout_tracker):
                break
            try:
                await asyncio.sleep(3)  # Extra wait for SPA hydration
                await page.wait_for_selector('[data-testid="job-card"]', timeout=15000)
                cards = await page.query_selector_all('[data-testid="job-card"]')

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    card_text = await card.inner_text()
                    lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                    link = await _safe_extract(card, 'a[data-testid="job-search-job-card-link"]', "href")
                    title = ""
                    company = ""
                    location = ""
                    salary = ""
                    job_type = ""
                    date_posted = ""
                    for i, line in enumerate(lines):
                        if line == "Easy Apply":
                            if i > 0:
                                company = lines[i - 1] if lines[i - 1] != "Easy Apply" else ""
                            if i + 1 < len(lines):
                                title = lines[i + 1]
                            if i + 2 < len(lines):
                                location = lines[i + 2]
                            break
                    for line in lines:
                        line_lower = line.lower()
                        if "$" in line or "/hr" in line_lower or "/hour" in line_lower or "k -" in line_lower or "per year" in line_lower:
                            salary = line
                        if any(jt in line_lower for jt in ["full-time", "part-time", "contract", "permanent", "temporary"]):
                            job_type = line
                    date_posted = _extract_date_from_lines(lines)
                    if not title and lines:
                        title = lines[0]
                    if title:
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_adzuna(page, queries: list[str], config: dict) -> list[dict]:
    """Adzuna — international job aggregator, low detection. Date-sorted with retries."""
    jobs = []
    portal = "Adzuna"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    max_days = config.get("max_days_old", 7)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.adzuna.com/search?q={quote_plus(query + ' remote')}"
                f"&w=United+States&p={page_num}&sb=1&sd=down&max_days_old={max_days}"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _human_delay(config)
                await page.wait_for_selector("[data-aid='jobListing'], .a-jobListing, .result, article", timeout=15000)
                cards = await page.query_selector_all("[data-aid='jobListing'], .a-jobListing, .result, article")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, "h2 a, .a-jobListing__title a, a h2")
                    company = await _safe_extract(card, ".ui-company, .a-jobListing__company, [data-aid='company']")
                    location = await _safe_extract(card, ".ui-location, .a-jobListing__location, [data-aid='location']")
                    link = await _safe_extract(card, "h2 a, .a-jobListing__title a, a", "href")
                    salary = await _safe_extract(card, ".ui-salary, .a-jobListing__salary, [data-aid='salary']")
                    job_type = await _safe_extract(card, ".ui-job-type, .a-jobListing__jobType, [data-aid='jobType']")
                    date_posted = await _safe_extract(card, ".ui-date, .a-jobListing__date, [data-aid='date'], time")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.adzuna.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_talent(page, queries: list[str], config: dict) -> list[dict]:
    """Talent.com — job aggregator, low detection. Paginated."""
    jobs = []
    portal = "Talent.com"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = f"https://www.talent.com/jobs?k={quote_plus(query)}&l=United+States&r=remote&p={page_num}"
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
                await _human_delay(config)
                await page.wait_for_selector(".card__job, [data-testid='job-card'], .link-job-wrap", timeout=8000)
                cards = await page.query_selector_all(".card__job, [data-testid='job-card'], .link-job-wrap")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, ".card__job-title, .link-job-wrap__title, h2")
                    company = await _safe_extract(card, ".card__job-empname, .link-job-wrap__company")
                    location = await _safe_extract(card, ".card__job-location, .link-job-wrap__location")
                    link = await _safe_extract(card, "a", "href")
                    salary = await _safe_extract(card, ".card__job-salary, .link-job-wrap__salary, [class*='salary']")
                    job_type = await _safe_extract(card, ".card__job-type, .link-job-wrap__type, [class*='job-type']")
                    date_posted = await _safe_extract(card, ".card__job-badge, .link-job-wrap__date, [class*='date'], time")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.talent.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_builtin(page, queries: list[str], config: dict) -> list[dict]:
    """Builtin — tech company job board, low-moderate detection. Paginated."""
    jobs = []
    portal = "Builtin"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = f"https://builtin.com/jobs?search={quote_plus(query)}&country=USA&page={page_num}"
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
                await _human_delay(config)
                await page.wait_for_selector("[data-id='job-card'], .job-card, .job-listing-card", timeout=8000)
                cards = await page.query_selector_all("[data-id='job-card'], .job-card, .job-listing-card")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, ".job-card__title, h2 a, [data-id='job-title']")
                    company = await _safe_extract(card, ".job-card__company, .company-title, [data-id='company-title']")
                    location = await _safe_extract(card, ".job-card__location, .job-location, [data-id='job-location']")
                    link = await _safe_extract(card, "a", "href")
                    salary = await _safe_extract(card, ".job-card__salary, [data-id='salary'], [class*='salary']")
                    job_type = await _safe_extract(card, ".job-card__type, [data-id='job-type'], [class*='job-type']")
                    date_posted = await _safe_extract(card, ".job-card__date, [data-id='date'], [class*='date'], time")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://builtin.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_simplyhired(page, queries: list[str], config: dict) -> list[dict]:
    """SimplyHired — Indeed-powered aggregator. Date-sorted with retries."""
    jobs = []
    portal = "SimplyHired"
    sh_cfg = config.get("simplyhired", {})
    max_results = sh_cfg.get("max_results", config.get("max_results_per_portal", 30))
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    # Map max_days_old to SimplyHired's supported date= values: 1, 3, 7, 14, 30
    _days = config.get("max_days_old", 7)
    _date_param = next((d for d in (1, 3, 7, 14, 30) if _days <= d), 30)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.simplyhired.com/search?q={quote_plus(query)}"
                f"&l=Remote&pn={page_num}&fjt=remote&sb=dd&date={_date_param}"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _human_delay(config)
                await page.wait_for_selector("[data-testid='searchSerpJob'], .SerpJob, .jobposting-subtitle", timeout=15000)
                cards = await page.query_selector_all("[data-testid='searchSerpJob'], .SerpJob, li[data-jobkey]")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, "[data-testid='searchSerpJobTitle'], .SerpJob-link, h2 a")
                    company = await _safe_extract(card, ".SerpJob-metaInfoCompany, [data-testid='companyName'], .jobposting-company")
                    location = await _safe_extract(card, ".SerpJob-metaInfoLocation, [data-testid='searchSerpJobLocation'], .jobposting-location")
                    link = await _safe_extract(card, "a", "href")
                    salary = await _safe_extract(card, ".SerpJob-metaInfoSalary, [data-testid='salary'], .jobposting-salary")
                    job_type = await _safe_extract(card, ".SerpJob-metaInfoJobType, [data-testid='jobType'], .jobposting-jobType")
                    date_posted = await _safe_extract(card, ".SerpJob-metaInfoDate, [data-testid='date'], .jobposting-date")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.simplyhired.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


# ═══════════════════════════════════════════════════════════════════════════════
# TIER B PORTALS — Higher bot detection, extra caution needed
# ═══════════════════════════════════════════════════════════════════════════════


async def scrape_remoteco(page, queries: list[str], config: dict) -> list[dict]:
    """Remote.co — curated remote jobs, WordPress Job Manager backend.
    Cards: li.job_listing. Date-sorted, paginated via ?page=N."""
    jobs = []
    portal = "Remote.co"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://remote.co/remote-jobs/search/"
                f"?search_keywords={quote_plus(query)}&page={page_num}&orderby=date&order=DESC"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _human_delay(config)
                await page.wait_for_selector(
                    "li.job_listing, .job_listing, [class*='job_listing'], .job-card",
                    timeout=15000
                )
                cards = await page.query_selector_all(
                    "li.job_listing, .job_listing, [class*='job_listing']"
                )

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    link = await _safe_extract(card, "a", "href")
                    title = await _safe_extract(card, "h3.job-title, h3, .position h3, .job_listing-title")
                    company = await _safe_extract(card, ".company strong, .company, .job_listing-company")
                    location = await _safe_extract(card, ".location, .job-location, .job_listing-location")
                    job_type = await _safe_extract(card, ".job-type, .job_listing-type, [class*='job-type']")
                    date_posted = await _safe_extract(card, "time, .date, .job_listing-date, [datetime]")
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                        if not date_posted:
                            date_posted = _extract_date_from_lines(lines)
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://remote.co{link}"
                        jobs.append(_make_job(title, company, location, portal, link, "", job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_wellfound(page, queries: list[str], config: dict) -> list[dict]:
    """Wellfound (AngelList) — startup jobs, React SPA. Requires JS rendering."""
    jobs = []
    portal = "Wellfound"
    max_results = config.get("max_results_per_portal", 30)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        url = f"https://wellfound.com/jobs?q={quote_plus(query)}&remote=true"
        if not await _retry_goto(page, url, config, portal, timeout=45000,
                                 wait_until="networkidle", timeout_tracker=timeout_tracker):
            continue
        try:
            await asyncio.sleep(3)  # SPA hydration
            current_url = page.url
            if "/login" in current_url or "/signin" in current_url:
                logger.warning(f"[{portal}] Login wall detected — run 'python scraper.py --setup' to authenticate")
                return jobs

            card_sel = "[data-test='StartupResult'], [data-test='JobSearchResult'], [class*='styles_component'], [class*='JobSearchResult'], [class*='jobListing']"
            try:
                await page.wait_for_selector(card_sel, timeout=12000)
            except Exception:
                await page.wait_for_selector("main a[href*='/jobs/'], main [class*='job']", timeout=8000)

            cards = await page.query_selector_all(card_sel)
            if not cards:
                cards = await page.query_selector_all("main a[href*='/jobs/']")

            if not cards:
                empty_result_count += 1
                if empty_result_count >= max_portal_empty_tries:
                    raise PortalEmptyAbort(
                        f"[{portal}] {empty_result_count} empty queries — skipping portal"
                    )
                continue

            for card in cards:
                if len(jobs) >= max_results:
                    break
                card_text = await card.inner_text()
                lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                title = await _safe_extract(card, "h2, h3, [class*='title'], [class*='Title'], [class*='role']")
                company = await _safe_extract(card, "[class*='company'], [class*='Company'], [class*='startup'], [class*='employer']")
                location = await _safe_extract(card, "[class*='location'], [class*='Location'], [class*='remote']")
                salary = await _safe_extract(card, "[class*='salary'], [class*='Salary'], [class*='compensation'], [class*='pay']")
                link = await _safe_extract(card, "a[href*='/jobs/'], a[href*='/role/'], a", "href")
                date_posted = await _safe_extract(card, "time, [class*='date'], [class*='Date'], [class*='posted']")
                if not title and lines:
                    title = lines[0]
                if not company and len(lines) > 1:
                    company = lines[1]
                if not date_posted:
                    date_posted = _extract_date_from_lines(lines)
                if title:
                    if link and not link.startswith("http"):
                        link = f"https://wellfound.com{link}"
                    jobs.append(_make_job(title, company, location, portal, link, salary, "", date_posted))

            logger.info(f"[{portal}] Query '{query}': found {len(cards)} cards")
            await _human_delay(config)
        except PortalEmptyAbort:
            raise
        except Exception as e:
            logger.warning(f"[{portal}] Query '{query}' failed: {e}")
            continue

    return jobs


async def scrape_flexjobs(page, queries: list[str], config: dict) -> list[dict]:
    """FlexJobs — curated remote/flex job board. Requires paid subscription for full access."""
    jobs = []
    portal = "FlexJobs"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.flexjobs.com/search"
                f"?search={quote_plus(query)}&location=Remote"
                f"&page={page_num}&sortby=newest"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await asyncio.sleep(3)
                login_wall = await page.query_selector(".sign-in-wall, [class*='paywall'], #login-modal, [class*='LoginModal']")
                if login_wall:
                    logger.warning(f"[{portal}] Subscription wall detected — FlexJobs requires a paid account.")
                    return jobs

                await page.wait_for_selector(
                    "[data-testid='job-card'], .job-card, #job-list li, .sc-job-card, [class*='JobCard']",
                    timeout=15000
                )
                cards = await page.query_selector_all(
                    "[data-testid='job-card'], .job-card, #job-list li, .sc-job-card, [class*='JobCard']"
                )

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, "h2, h3, .job-title, [class*='title'], [data-testid='job-title']")
                    company = await _safe_extract(card, ".company, [class*='company'], [data-testid='company']")
                    location = await _safe_extract(card, ".location, [class*='location'], [data-testid='location']")
                    link = await _safe_extract(card, "a", "href")
                    salary = await _safe_extract(card, ".salary, [class*='salary'], [data-testid='salary']")
                    job_type = await _safe_extract(card, ".job-type, [class*='type'], [data-testid='jobType']")
                    date_posted = await _safe_extract(card, "time, .date, [class*='date'], [data-testid='date']")
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                        if not date_posted:
                            date_posted = _extract_date_from_lines(lines)
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.flexjobs.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_ziprecruiter(page, queries: list[str], config: dict) -> list[dict]:
    """ZipRecruiter — moderate detection, extra delays. Paginated."""
    jobs = []
    portal = "ZipRecruiter"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = f"https://www.ziprecruiter.com/jobs-search?search={quote_plus(query)}&location=United+States&page={page_num}"
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
                await asyncio.sleep(random.uniform(3, 5))
                await page.wait_for_selector(".job_card, [data-testid='job-card'], .job_result", timeout=10000)
                cards = await page.query_selector_all(".job_card, [data-testid='job-card'], .job_result")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, ".job_title, [data-testid='job-title'], h2 a")
                    company = await _safe_extract(card, ".company_name, [data-testid='company-name'], .t_org_link")
                    location = await _safe_extract(card, ".location, [data-testid='job-location'], .t_location_link")
                    link = await _safe_extract(card, ".job_title a, [data-testid='job-title'] a, h2 a", "href")
                    salary = await _safe_extract(card, ".salary, [data-testid='salary'], .t_salary")
                    job_type = await _safe_extract(card, ".job_type, [data-testid='job-type'], .t_job_type")
                    date_posted = await _safe_extract(card, ".job_age, [data-testid='posted-date'], .t_posted_date, time")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.ziprecruiter.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_indeed(page, queries: list[str], config: dict) -> list[dict]:
    """Indeed — high detection. Behavioral scrolling, skip on CAPTCHA. Paginated."""
    jobs = []
    portal = "Indeed"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            start = (page_num - 1) * 10
            url = f"https://www.indeed.com/jobs?q={quote_plus(query)}&l=Remote&fromage=14&remotejob=032b3046-06a3-4876-8dfd-474eb5e7ed11&start={start}"
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
                await asyncio.sleep(random.uniform(2, 4))
                captcha = await page.query_selector("iframe[src*='captcha'], #recaptcha, iframe[title*='reCAPTCHA']")
                if captcha:
                    logger.warning(f"[{portal}] CAPTCHA detected — skipping Indeed entirely")
                    return jobs
                await _slow_scroll(page)
                await page.wait_for_selector(".jobsearch-ResultsList, #mosaic-provider-jobcards, .job_seen_beacon", timeout=10000)
                cards = await page.query_selector_all(".job_seen_beacon, [data-testid='job-card'], .resultContent")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, ".jobTitle span, [data-testid='jobTitle'], h2 span")
                    company = await _safe_extract(card, "[data-testid='company-name'], .companyName, .company_location .companyName")
                    location = await _safe_extract(card, "[data-testid='text-location'], .companyLocation, .company_location .companyLocation")
                    link = await _safe_extract(card, ".jobTitle a, [data-testid='jobTitle'] a, h2 a", "href")
                    salary = await _safe_extract(card, ".salary-snippet-container, [data-testid='attribute_snippet_salary'], .metadata .salary")
                    job_type = await _safe_extract(card, ".metadata .jobType, [data-testid='attribute_snippet_jobType']")
                    date_posted = await _safe_extract(card, ".date, [data-testid='myJobsStateDate'], .new, span.date")
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.indeed.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_glassdoor(page, queries: list[str], config: dict) -> list[dict]:
    """Glassdoor — high detection. Uses search URL with keyword+location params."""
    jobs = []
    portal = "Glassdoor"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = f"https://www.glassdoor.com/Job/jobs.htm?sc.keyword={quote_plus(query)}&locT=N&locId=1&locKeyword=United+States&remoteWorkType=1&p={page_num}"
            try:
                await page.goto(url, timeout=20000, wait_until="domcontentloaded")
                await asyncio.sleep(random.uniform(3, 5))
                login_wall = await page.query_selector(".LoginModal, [data-test='login-modal'], #LoginModal")
                current_url = page.url
                if login_wall or "/member/" in current_url:
                    logger.warning(f"[{portal}] Login wall detected — run 'python scraper.py --setup' to re-authenticate")
                    return jobs
                no_results = await page.query_selector("text='No results found'")
                if no_results:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty queries — skipping portal"
                        )
                    logger.info(f"[{portal}] No results for '{query}' — trying next query")
                    await _human_delay(config)
                    break
                await _slow_scroll(page)
                card_selectors = "li.JobsList_jobListItem__JBBUV, [data-test='jobListing'], .JobCard_jobCardContainer__arQlj, .react-job-listing"
                try:
                    await page.wait_for_selector(card_selectors, timeout=8000)
                except Exception:
                    pass
                cards = await page.query_selector_all(card_selectors)
                if not cards:
                    cards = await page.query_selector_all("[class*='JobCard'], [class*='jobCard']")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    card_text = await card.inner_text()
                    lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                    title = await _safe_extract(card, "[data-test='job-title'], .JobCard_jobTitle__GLyJ1, .job-title")
                    company = await _safe_extract(card, "[data-test='emp-name'], .EmployerProfile_compactEmployerName__9MGcV, .employer-name")
                    location = await _safe_extract(card, "[data-test='emp-location'], .JobCard_location__Ds1fM, .job-location")
                    link = await _safe_extract(card, "a[data-test='job-title'], a.JobCard_jobTitle__GLyJ1, a", "href")
                    if not title and lines:
                        title = lines[0]
                    if not company and len(lines) > 1:
                        company = lines[1]
                    if not location and len(lines) > 2:
                        location = lines[2]
                    date_posted = _extract_date_from_lines(lines)
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.glassdoor.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, "", "", date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_jobright(page, queries: list[str], config: dict) -> list[dict]:
    """JobRight.ai — newer portal, moderate detection. May require login."""
    jobs = []
    portal = "JobRight"
    max_results = config.get("max_results_per_portal", 30)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        url = f"https://jobright.ai/jobs?query={quote_plus(query)}&location=United+States"
        try:
            await page.goto(url, timeout=15000, wait_until="domcontentloaded")
            await asyncio.sleep(random.uniform(2, 4))
            current_url = page.url
            if "/login" in current_url or "/signin" in current_url:
                logger.warning(f"[{portal}] Login required — run 'python scraper.py --setup' to authenticate")
                return jobs
            selectors = ".job-card, [class*='JobCard'], [class*='jobCard'], [data-testid='job-card']"
            try:
                await page.wait_for_selector(selectors, timeout=8000)
            except Exception:
                empty_result_count += 1
                if empty_result_count >= max_portal_empty_tries:
                    raise PortalEmptyAbort(
                        f"[{portal}] {empty_result_count} empty queries — skipping portal"
                    )
                logger.warning(f"[{portal}] No job cards found for query '{query}'")
                continue
            cards = await page.query_selector_all(selectors)

            if not cards:
                empty_result_count += 1
                if empty_result_count >= max_portal_empty_tries:
                    raise PortalEmptyAbort(
                        f"[{portal}] {empty_result_count} empty queries — skipping portal"
                    )
                continue

            for card in cards:
                if len(jobs) >= max_results:
                    break
                title = await _safe_extract(card, "h2, h3, [class*='title'], [class*='Title']")
                company = await _safe_extract(card, "[class*='company'], [class*='Company'], [class*='employer']")
                location = await _safe_extract(card, "[class*='location'], [class*='Location']")
                link = await _safe_extract(card, "a", "href")
                salary = await _safe_extract(card, "[class*='salary'], [class*='Salary']")
                job_type = await _safe_extract(card, "[class*='jobType'], [class*='JobType'], [class*='type']")
                date_posted = await _safe_extract(card, "[class*='date'], [class*='Date'], [class*='time'], time")
                if title:
                    if link and not link.startswith("http"):
                        link = f"https://jobright.ai{link}"
                    jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

            logger.info(f"[{portal}] Query '{query}': found {len(cards)} cards")
            await _human_delay(config)
        except PortalEmptyAbort:
            raise
        except Exception as e:
            if "timeout" in str(e).lower():
                timeout_count += 1
                if timeout_count >= max_portal_timeouts:
                    raise PortalTimeoutAbort(
                        f"[{portal}] {timeout_count} timeouts — skipping portal"
                    )
            logger.warning(f"[{portal}] Query '{query}' failed: {e}")
            continue

    return jobs


# ═══════════════════════════════════════════════════════════════════════════════
# TIER C PORTALS — Aggregators / niche boards
# ═══════════════════════════════════════════════════════════════════════════════


async def scrape_jooble(page, queries: list[str], config: dict) -> list[dict]:
    """Jooble — international job aggregator. Low-moderate detection. Paginated."""
    jobs = []
    portal = "Jooble"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_count = 0
    empty_result_count = 0
    max_portal_timeouts = config.get("max_portal_timeouts", 3)
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = f"https://jooble.org/SearchResult?ukw={quote_plus(query + ' remote')}&loc=United+States&p={page_num}"
            try:
                await page.goto(url, timeout=15000, wait_until="domcontentloaded")
                await _human_delay(config)
                await page.wait_for_selector("[data-test='serp-item'], .vacancy-card, article[class*='vacancy'], [class*='_jobCard']", timeout=8000)
                cards = await page.query_selector_all("[data-test='serp-item'], .vacancy-card, article[class*='vacancy'], [class*='_jobCard']")

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, "[data-test='serp-item-title'], h2 a, [class*='_title'] a, header a")
                    company = await _safe_extract(card, "[data-test='serp-item-company'], [class*='_company'], [class*='company']")
                    location = await _safe_extract(card, "[data-test='serp-item-location'], [class*='_location'], [class*='location']")
                    link = await _safe_extract(card, "a[data-test='serp-item-title'], h2 a, [class*='_title'] a, header a", "href")
                    salary = await _safe_extract(card, "[data-test='serp-item-salary'], [class*='_salary'], [class*='salary']")
                    date_posted = await _safe_extract(card, "[data-test='serp-item-date'], [class*='_date'], [class*='date'], time")
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                        if len(lines) > 1:
                            company = lines[1]
                        date_posted = _extract_date_from_lines(lines)
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://jooble.org{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, "", date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                if "timeout" in str(e).lower():
                    timeout_count += 1
                    if timeout_count >= max_portal_timeouts:
                        raise PortalTimeoutAbort(
                            f"[{portal}] {timeout_count} timeouts — skipping portal"
                        )
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_nigelfrank(page, queries: list[str], config: dict) -> list[dict]:
    """Nigel Frank International — specialist Microsoft Dynamics/Power Platform recruiter."""
    jobs = []
    portal = "NigelFrank"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.nigelfrank.com/jobs/search?"
                f"search_keywords={quote_plus(query)}"
                f"&location=United+States&remote=true"
                f"&page={page_num}&sort=date_desc"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _human_delay(config)
                await page.wait_for_selector(
                    ".job-card, [class*='JobCard'], [class*='job-listing'], article.job, .vacancy-item",
                    timeout=15000
                )
                cards = await page.query_selector_all(
                    ".job-card, [class*='JobCard'], [class*='job-listing'], article.job, .vacancy-item"
                )

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(card, "h2, h3, .job-title, [class*='title']")
                    company = await _safe_extract(card, ".company, [class*='company'], [class*='employer']")
                    location = await _safe_extract(card, ".location, [class*='location']")
                    link = await _safe_extract(card, "a", "href")
                    salary = await _safe_extract(card, ".salary, [class*='salary'], [class*='compensation']")
                    job_type = await _safe_extract(card, ".job-type, [class*='type'], [class*='contract']")
                    date_posted = await _safe_extract(card, "time, .date, [class*='date'], [class*='posted']")
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                        date_posted = date_posted or _extract_date_from_lines(lines)
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.nigelfrank.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_monster(page, queries: list[str], config: dict) -> list[dict]:
    """Monster.com — major job board, Tier B, date-sorted with retries."""
    jobs = []
    portal = "Monster"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            # Monster paginates via &start=N (25 per page)
            start = (page_num - 1) * 25
            url = (
                f"https://www.monster.com/jobs/search?"
                f"q={quote_plus(query)}&where=Remote&rad=30&sort=date_desc&start={start}"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _slow_scroll(page)
                await _human_delay(config)
                await page.wait_for_selector(
                    "[data-jobid], [class*='JobCard'], [class*='job-card'], .results-card",
                    timeout=15000,
                )
                cards = await page.query_selector_all(
                    "[data-jobid], [class*='JobCardComponent'], [class*='job-card-wrapper']"
                )

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(
                        card,
                        "[data-testid='jobTitle'], [class*='JobTitle'], [class*='job-title'], h2 a, h3 a",
                    )
                    company = await _safe_extract(
                        card,
                        "[data-testid='company'], [class*='Company'], [class*='company-name'], .company",
                    )
                    location = await _safe_extract(
                        card,
                        "[data-testid='location'], [class*='Location'], [class*='location'], .location",
                    )
                    link = await _safe_extract(card, "a[href]", "href")
                    salary = await _safe_extract(
                        card,
                        "[data-testid='salary'], [class*='Salary'], [class*='salary']",
                    )
                    job_type = await _safe_extract(
                        card,
                        "[data-testid='jobType'], [class*='JobType'], [class*='job-type']",
                    )
                    date_posted = await _safe_extract(
                        card,
                        "time, [class*='Date'], [class*='date-posted'], [class*='posted']",
                    )
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.monster.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


async def scrape_careerbuilder(page, queries: list[str], config: dict) -> list[dict]:
    """CareerBuilder — major US job board, Tier B, date-sorted with retries."""
    jobs = []
    portal = "CareerBuilder"
    max_results = config.get("max_results_per_portal", 30)
    max_pages = config.get("max_pages", 2)
    timeout_tracker = [0]
    empty_result_count = 0
    max_portal_empty_tries = config.get("max_portal_empty_tries", 3)

    for query in queries:
        if len(jobs) >= max_results:
            break
        for page_num in range(1, max_pages + 1):
            if len(jobs) >= max_results:
                break
            url = (
                f"https://www.careerbuilder.com/jobs?"
                f"keywords={quote_plus(query)}&location=Remote&radius=30"
                f"&sort=date_desc&pg={page_num}"
            )
            if not await _retry_goto(page, url, config, portal, timeout=45000,
                                     timeout_tracker=timeout_tracker):
                break
            try:
                await _slow_scroll(page)
                await _human_delay(config)
                await page.wait_for_selector(
                    "[data-job-id], .data-results-content, .job-listing, .results-item, [class*='job-listing']",
                    timeout=15000,
                )
                cards = await page.query_selector_all(
                    "[data-job-id], .data-results-content-parent, .job-listing-item, "
                    "[class*='JobListItem'], [class*='job-listing']:not(.header)"
                )

                if not cards:
                    empty_result_count += 1
                    if empty_result_count >= max_portal_empty_tries:
                        raise PortalEmptyAbort(
                            f"[{portal}] {empty_result_count} empty pages — skipping portal"
                        )
                    break

                for card in cards:
                    if len(jobs) >= max_results:
                        break
                    title = await _safe_extract(
                        card,
                        ".job-title a, [data-cb-jc='title'], h2 a, h3 a, [class*='job-title']",
                    )
                    company = await _safe_extract(
                        card,
                        ".data-details span:first-child, [data-cb-jc='company'], "
                        ".company, [class*='company-name']",
                    )
                    location = await _safe_extract(
                        card,
                        "[data-cb-jc='location'], .location, [class*='location']",
                    )
                    link = await _safe_extract(card, ".job-title a, a[href]", "href")
                    salary = await _safe_extract(
                        card,
                        "[data-cb-jc='salary'], .salary, [class*='salary']",
                    )
                    job_type = await _safe_extract(
                        card,
                        "[data-cb-jc='employmenttype'], .job-type, [class*='job-type']",
                    )
                    date_posted = await _safe_extract(
                        card,
                        "time, .date-posted, [class*='date'], [class*='posted']",
                    )
                    if not title:
                        card_text = await card.inner_text()
                        lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                        if lines:
                            title = lines[0]
                    if title:
                        if link and not link.startswith("http"):
                            link = f"https://www.careerbuilder.com{link}"
                        jobs.append(_make_job(title, company, location, portal, link, salary, job_type, date_posted))

                logger.info(f"[{portal}] Query '{query}' page {page_num}: found {len(cards)} cards")
                await _human_delay(config)
            except PortalEmptyAbort:
                raise
            except Exception as e:
                logger.warning(f"[{portal}] Query '{query}' page {page_num} failed: {e}")
                break

    return jobs


# ═══════════════════════════════════════════════════════════════════════════════
# TIER API — JSearch (Google for Jobs aggregator via RapidAPI)
# ═══════════════════════════════════════════════════════════════════════════════

async def scrape_jsearch(page, queries: list[str], config: dict) -> list[dict]:
    """JSearch — RapidAPI wrapper around Google for Jobs.

    Aggregates listings from Indeed, LinkedIn, Glassdoor, ZipRecruiter, Monster,
    and every other public job site indexed by Google for Jobs — all via one
    authorized REST API, no browser scraping, no CAPTCHA.

    Free tier: 200 requests/month (hard cap, no credit card required).
    Sign up at https://rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch
    and add your key to config.yaml under jsearch.api_key.

    Rate limit note: free plan is capped at 1 000 req/hour by RapidAPI;
    each query page = 1 request, so we conserve by limiting max queries.
    """
    portal = "JSearch"
    jsearch_cfg = config.get("jsearch", {})
    api_key = jsearch_cfg.get("api_key", "") or os.environ.get("RAPIDAPI_KEY", "")
    if not api_key or api_key == "YOUR_RAPIDAPI_KEY":
        logger.warning(f"[{portal}] No API key configured — skipping. "
                       "Set jsearch.api_key in config.yaml or RAPIDAPI_KEY env var")
        return []

    max_results = jsearch_cfg.get("max_results", config.get("max_results_per_portal", 100))
    max_q = jsearch_cfg.get("max_queries", 5)
    num_pages = max(1, int(jsearch_cfg.get("num_pages", 1)))
    date_posted = jsearch_cfg.get("date_posted", "week")

    # Preferred publisher targeting (case-insensitive, substring matching).
    target_sites = [s.lower().strip() for s in jsearch_cfg.get("target_sites", []) if s and str(s).strip()]
    target_rank = {name: idx for idx, name in enumerate(target_sites)}
    # Publishers to exclude (case-insensitive substring match)
    excluded_publishers = [p.lower() for p in jsearch_cfg.get("excluded_publishers", [])]

    headers = {
        "X-RapidAPI-Key": api_key,
        "X-RapidAPI-Host": "jsearch.p.rapidapi.com",
        "Accept": "application/json",
    }

    jobs = []
    seen_links: set[str] = set()

    # Build expanded query list — no site: targeting (Google for Jobs ignores it)
    # Publisher filtering is handled post-fetch via excluded_publishers
    expanded_queries = [(query, None) for query in queries[:max_q]]

    for query, _site in expanded_queries:
        if len(jobs) >= max_results:
            break
        try:
            search_q = query if "remote" in query.lower() else f"{query} remote"
            data = []
            added = 0
            for page_num in range(1, num_pages + 1):
                if len(jobs) >= max_results:
                    break
                url = (
                    f"https://jsearch.p.rapidapi.com/search"
                    f"?query={quote_plus(search_q)}"
                    f"&page={page_num}&num_pages=1"
                    f"&date_posted={date_posted}"
                    f"&country=us"
                    f"&remote_jobs_only=true"
                )

                def _fetch(u, h):
                    req = urllib.request.Request(u, headers=h)
                    with urllib.request.urlopen(req, timeout=60) as r:
                        return r.status, r.read()

                loop = asyncio.get_event_loop()
                # Retry up to 3 times with backoff on timeout/network errors
                _max_fetch_retries = 3
                status, body_bytes = None, None
                for _attempt in range(1, _max_fetch_retries + 1):
                    try:
                        status, body_bytes = await loop.run_in_executor(None, _fetch, url, headers)
                        break  # success
                    except urllib.error.HTTPError as http_err:
                        body_bytes = http_err.read()
                        logger.warning(f"[{portal}] HTTP {http_err.code} for query '{query}' page {page_num} — {body_bytes[:300].decode(errors='replace')}")
                        body_bytes = None
                        break  # non-retriable
                    except Exception as fetch_err:
                        if _attempt < _max_fetch_retries:
                            backoff = 5 * _attempt
                            logger.warning(f"[{portal}] Attempt {_attempt}/{_max_fetch_retries} timed out for query '{query}' page {page_num}: {fetch_err} — retrying in {backoff}s")
                            await asyncio.sleep(backoff)
                        else:
                            logger.warning(f"[{portal}] All {_max_fetch_retries} attempts failed for query '{query}' page {page_num}: {fetch_err}")
                if body_bytes is None:
                    break
                payload = json.loads(body_bytes)
                if payload.get("status") != "OK":
                    logger.warning(f"[{portal}] API error: {payload.get('message') or payload.get('error', {})}")
                    break
                page_data = payload.get("data", [])
                if not page_data:
                    break
                data.extend(page_data)
                await _human_delay(config)
            for item in data:
                if len(jobs) >= max_results:
                    break
                link = item.get("job_apply_link") or item.get("job_google_link") or ""
                if link in seen_links:
                    continue

                # Build publisher metadata from API + URL.
                publisher = (item.get("job_publisher") or "").strip()
                netloc = ""
                if not publisher and link:
                    netloc = urlparse(link).netloc.lower().replace("www.", "")
                    publisher = netloc.split(".")[0].capitalize() if netloc else "jsearch"

                if not netloc and link:
                    netloc = urlparse(link).netloc.lower().replace("www.", "")

                publisher_l = publisher.lower()
                match_fields = [publisher_l, netloc]

                # Exclude unwanted publishers/sites.
                if excluded_publishers and any(ex in publisher.lower() for ex in excluded_publishers):
                    continue
                if excluded_publishers and any(ex and any(ex in field for field in match_fields) for ex in excluded_publishers):
                    continue

                # Keep only preferred publishers when a target list is configured.
                matched_target = None
                if target_sites:
                    for target in target_sites:
                        if any(target in field for field in match_fields):
                            matched_target = target
                            break
                    if not matched_target:
                        continue

                seen_links.add(link)

                # Build location string
                city = item.get("job_city") or ""
                state = item.get("job_state") or ""
                country = item.get("job_country") or ""
                is_remote = item.get("job_is_remote", False)
                if is_remote:
                    location = "Remote"
                elif city and state:
                    location = f"{city}, {state}"
                elif city:
                    location = city
                elif state:
                    location = state
                else:
                    location = country or "Remote"

                # Build salary string
                s_min = item.get("job_min_salary")
                s_max = item.get("job_max_salary")
                s_period = (item.get("job_salary_period") or "").lower()
                if s_min and s_max:
                    salary = f"${int(s_min):,}–${int(s_max):,} {s_period}".strip()
                elif s_min:
                    salary = f"${int(s_min):,}+ {s_period}".strip()
                else:
                    salary = ""

                # Date posted — API returns ISO datetime
                date_raw = item.get("job_posted_at_datetime_utc") or ""
                date_posted_str = date_raw[:10] if date_raw else ""

                # Description — combine job_description + qualifications highlights
                # (qualifications often contain clearance/travel/citizenship requirements)
                raw_desc = item.get("job_description") or ""
                highlights = item.get("job_highlights") or {}
                quals = " ".join(highlights.get("Qualifications") or [])
                full_desc = f"{raw_desc} {quals}".strip()

                portal_display = publisher or "jsearch"

                job = _make_job(
                    title=item.get("job_title", ""),
                    company=item.get("employer_name", ""),
                    location=location,
                    portal=portal_display,
                    link=link,
                    salary=salary,
                    job_type=item.get("job_employment_type", ""),
                    date_posted=date_posted_str,
                    description=full_desc,
                )
                if matched_target is not None:
                    job["_target_rank"] = target_rank.get(matched_target, 999)
                jobs.append(job)
                added += 1

            logger.info(f"[{portal}] Query '{query}': {added} jobs added")

        except Exception as e:
            logger.warning(f"[{portal}] Query '{query}' failed: {e}")

    # Prioritize preferred publishers in configured order.
    if target_sites and jobs:
        jobs.sort(key=lambda j: j.get("_target_rank", 999))
        for job in jobs:
            job.pop("_target_rank", None)

    logger.info(f"[{portal}] Total: {len(jobs)} jobs")
    return jobs


# ═══════════════════════════════════════════════════════════════════════════════
# PORTAL REGISTRY — controls execution order
# ═══════════════════════════════════════════════════════════════════════════════

PORTAL_REGISTRY = {
    # Tier API — open APIs/RSS feeds, zero bot detection (run first for max results)
    "jsearch": scrape_jsearch,
    "remoteok": scrape_remoteok,
    "weworkremotely": scrape_weworkremotely,
    "remotive": scrape_remotive,
    "jobspresso": scrape_jobspresso,
    "workingnomads": scrape_workingnomads,
    # Tier A — low detection
    "dice": scrape_dice,
    "simplyhired": scrape_simplyhired,
    "talent": scrape_talent,
    "builtin": scrape_builtin,
    "remoteco": scrape_remoteco,
    # Tier B — higher detection / SPA rendering required
    "wellfound": scrape_wellfound,
    "flexjobs": scrape_flexjobs,
    # Tier B — high detection, scraped last
    "ziprecruiter": scrape_ziprecruiter,
    "indeed": scrape_indeed,
    "glassdoor": scrape_glassdoor,
    "jobright": scrape_jobright,
    "monster": scrape_monster,
    "careerbuilder": scrape_careerbuilder,
    # Tier C — aggregators / niche boards
    "jooble": scrape_jooble,
    "nigelfrank": scrape_nigelfrank,
}
