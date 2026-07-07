# ServiceNow Job Scraper — Agent Guidelines

> Targets ServiceNow / Now Platform roles (was originally D365). Output filenames reflect this: `servicenow_remote_us_jobs_<timestamp>.csv/html`.

## Setup

```bash
pip install -r requirements.txt
# requirements: playwright, cloakbrowser, pyyaml, groq
playwright install chromium

# Optional stealth (reduces bot detection on Tier B portals)
pip install playwright-stealth

# First-time: opens headed browser to log into portals (use a burner account)
python scraper.py --setup
```

## Running

```bash
# Full scrape — output goes to CWD
python scraper.py

# Quick re-scrape → outputs/servicenow_jobs_<timestamp>.csv/html
python run_fresh.py

# Spot-check links from previous CSV
python verify_links.py

# Custom config
python scraper.py --config path/to/config.yaml
```

> **CWD matters**: Output files write to CWD. `output_file` in `config.yaml` is currently
> `"outputs/servicenow_remote_us_jobs.csv"` — run from the project root.

Exit codes: `0` = success, `1` = partial portal failures, `2` = all portals failed.

## Architecture

See project source files in the repository root for architecture details.

All code lives in the repository root:

| File | Role |
|------|------|
| `scraper.py` | Orchestrator: loads config, builds queries, runs filter pipeline, writes CSV/HTML |
| `portals.py` | One `async scrape_<name>(page, queries, config)` per portal; `PORTAL_REGISTRY` at bottom |
| `config.yaml` | Keywords, filters, portal flags, LLM settings, rate limits, pagination |
| `run_fresh.py` | Convenience wrapper → `outputs/servicenow_jobs_<timestamp>.*` |
| `verify_links.py` | Spot-checks one link per portal from a previous CSV |

Currently enabled portals (in `config.yaml`): `jsearch`, `dice`, `simplyhired`.

## Adding a Portal

1. Add `async def scrape_<name>(page, queries, config) -> list[dict]` to `portals.py`
   - Required return keys: `title, company, location, salary, job_type, portal, link, date_posted`
   - Use `_retry_goto()` for navigation, `_safe_extract()` for DOM reads
   - Tier B portals need `_slow_scroll()` for behavioral simulation
2. Register in `PORTAL_REGISTRY` at the bottom of `portals.py` in the correct tier section
3. Add `<name>: true` under `portals:` in `config.yaml`

Use `/add-portal` prompt for a guided walkthrough.

## Key Conventions

- **Filter pipeline is intentionally broad pre-LLM.** Do NOT add keyword relevance filters before `llm_classify_jobs()`. The LLM (`scraper.py:llm_classify_jobs`) is the primary classifier for relevance, government detection, and fit scoring.
- **Deduplication runs before filtering**, using normalized title+company keys with fuzzy company-name containment matching.
- **Portal tiers** (controls execution order in `PORTAL_REGISTRY`):
  - Tier API — open APIs/RSS, zero bot detection (jsearch, remoteok, weworkremotely…)
  - Tier A — low bot detection (dice, simplyhired, talent, builtin…)
  - Tier B — high detection, need `_slow_scroll()` (ziprecruiter, indeed, glassdoor…)
  - Tier C — aggregators/niche (jooble, nigelfrank)
- **LLM JSON schema**: The LLM returns `{"jobs": [...]}`. Each job gets `relevant`, `government`, `fit_score`, `primary_tech_stack`, `salary_range`, `location_type`. Invalid results fall back to keyword classification via `_validate_classification()`.
- **Groq free tier**: Keep `batch_size` at 5–10 to avoid 429 rate limits. The client auto-retries, but larger batches fire too fast.

## Common Pitfalls

- **API keys in config.yaml**: `llm.api_key` and `jsearch.api_key` are stored in `config.yaml`. Do not hardcode in Python files. Do not commit `config.yaml` with live keys to public repos — add it to `.gitignore` or rotate keys after exposure.
- **Playwright profile**: Session cookies at `~/.job_scraper_profile`. Run `--setup` with a burner account for Glassdoor/Indeed — do not use a primary account.
- **Disabling portals**: Set `<name>: false` in `config.yaml` rather than removing from `portals.py`.
- **Adzuna**: Uses `sb=1&sd=down&max_days_old=N`. **Dice**: Uses `sort=date&postedDate` filter. **SimplyHired**: Uses `sb=dd`. All three have 45s navigation timeout + 15s selector wait.
- **Indeed/Glassdoor**: Scraper checks for CAPTCHA iframes / login walls and aborts if detected — this is expected behavior, not a bug.
- **JSearch (RapidAPI)**: Free tier = 200 requests/month. Set `jsearch.max_queries` conservatively to avoid exhausting quota mid-run.
