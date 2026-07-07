---
name: add-portal
description: Add a new job portal scraper to portals.py and wire it into the config. Use when asked to add a portal, integrate a new job site, or register a scraper for a new board.
---

Add a new portal scraper for **${input:portalName}** to this ServiceNow job scraper project.

The portal URL/pattern is: `${input:portalUrl}`

Follow these steps:

1. **Research the portal structure** — examine the URL pattern, pagination, and key DOM selectors for job listings (title, company, location, salary, job type, link, date posted).

2. **Add the scraper function** to `portals.py`:
   - Signature: `async def scrape_${input:portalName}(page, queries: list[str], config: dict) -> list[dict]:`
   - Use `_retry_goto(page, url, config, "${input:portalName}")` for all navigation
   - Use `_safe_extract(element, selector, attr)` for DOM reads
   - Return `list[dict]` with keys: `title, company, location, salary, job_type, portal, link, date_posted`
   - Set `portal` value to `"${input:portalName}"`
   - Determine the appropriate tier:
     - **Tier API**: Public API or RSS feed with no bot detection → place before `# Tier A` comment
     - **Tier A**: Standard job board with low bot detection → place in Tier A section
     - **Tier B**: SPA rendering needed or high detection → use `_slow_scroll()`, place in Tier B section
     - **Tier C**: Aggregator or niche board → place in Tier C section

3. **Register in `PORTAL_REGISTRY`** at the bottom of `portals.py` in the correct tier section.

4. **Add config flag** to `config.yaml` under `portals:`:
   ```yaml
   ${input:portalName}: true
   ```

5. **Test** by running with only this portal enabled:
   ```bash
   python scraper.py
   ```
   Temporarily disable other portals in config.yaml, or add `--config` with a test config.

**Do NOT**:
- Add keyword-based relevance filters in the scraper function — the LLM handles relevance
- Hardcode timeouts shorter than 45s for navigation or 15s for selectors
- Skip `_retry_goto()` — direct `page.goto()` calls have no retry logic
