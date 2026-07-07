"""Verify scraped job links - check what they actually resolve to."""
import asyncio
import csv
import glob
import os

from playwright.async_api import async_playwright


def _find_latest_csv() -> str:
    pattern = os.path.join("outputs", "*.csv")
    matches = glob.glob(pattern)
    if not matches:
        raise FileNotFoundError(
            "No CSV files found in outputs/. Run scraper.py or run_fresh.py first."
        )
    return max(matches, key=os.path.getmtime)


async def main():
    # Read first few links from each portal
    latest_csv = _find_latest_csv()
    print(f"Using CSV: {latest_csv}\n")

    with open(latest_csv, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        jobs = list(reader)

    # Get sample links from each portal
    samples = {}
    for job in jobs:
        portal = job.get("portal", "")
        link = job.get("link", "")
        # Strip Excel HYPERLINK formula if present
        if link.startswith('=HYPERLINK("'):
            link = link.split('"')[1]
        if portal not in samples and link:
            samples[portal] = link

    print(f"Testing {len(samples)} links (one per portal):\n")

    p = await async_playwright().start()
    browser = await p.chromium.launch(headless=True)
    page = await browser.new_page(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    for portal, link in samples.items():
        print(f"--- {portal} ---")
        print(f"  Link: {link}")
        try:
            resp = await page.goto(link, timeout=15000, wait_until="domcontentloaded")
            title = await page.title()
            final_url = page.url
            print(f"  Status: {resp.status}")
            print(f"  Title: {title[:100]}")
            print(f"  Final URL: {final_url[:120]}")
            # Check if it's a job page or error/redirect
            content = await page.inner_text("body")
            content_preview = content[:200].replace("\n", " ").strip()
            print(f"  Content: {content_preview[:150]}")
        except Exception as e:
            print(f"  ERROR: {e}")
        print()

    await browser.close()
    await p.stop()

asyncio.run(main())
