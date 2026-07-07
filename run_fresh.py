"""Quick write: re-run just the output step using cached scrape data."""
import asyncio
import os
import random
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))
import logging

from portals import PORTAL_REGISTRY, PortalEmptyAbort
from scraper import (
    apply_all_filters,
    build_queries,
    deduplicate,
    launch_browser,
    load_config,
    write_csv,
    write_html,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("job_scraper")


async def main():
    config = load_config("config.yaml")
    queries = build_queries(config)

    enabled_portals = [(n, f) for n, f in PORTAL_REGISTRY.items() if config["portals"].get(n, False)]
    logger.info(f"Scraping {len(enabled_portals)} portals")

    p, context = await launch_browser(config, headless=True)
    page = context.pages[0] if context.pages else await context.new_page()

    all_jobs = []
    for portal_name, scrape_func in enabled_portals:
        logger.info(f"Scraping: {portal_name.upper()}")
        try:
            jobs = await scrape_func(page, queries, config)
            all_jobs.extend(jobs)
            logger.info(f"[{portal_name}] Total: {len(jobs)} jobs")
        except PortalEmptyAbort as e:
            logger.warning(f"[{portal_name}] Skipping portal — repeated empty results: {e}")
        except Exception as e:
            logger.error(f"[{portal_name}] FAILED: {e}")
        await asyncio.sleep(random.uniform(1, 3))

    await context.close()
    await p.stop()

    unique_jobs = deduplicate(all_jobs)
    logger.info(f"Raw: {len(all_jobs)}, Deduped: {len(unique_jobs)}")
    
    # Apply all filters (remote US, no internships, salary, no clearance, no government)
    filtered_jobs = apply_all_filters(unique_jobs, config)
    logger.info(f"After filters: {len(filtered_jobs)} matching jobs")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_csv = f"outputs/servicenow_jobs_{timestamp}.csv"
    os.makedirs(os.path.dirname(out_csv), exist_ok=True)
    write_csv(filtered_jobs, out_csv)
    write_html(filtered_jobs, out_csv)

    # Verify a few links
    print(f"\n--- Sample links (verify these open real jobs) ---")
    for job in filtered_jobs[:3]:
        print(f"  {job['portal']}: {job['link']}")

asyncio.run(main())
