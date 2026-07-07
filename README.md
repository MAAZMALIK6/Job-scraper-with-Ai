# ServiceNow and Dynamics Job Scraper

A Playwright-based multi-portal scraper that discovers remote US jobs, deduplicates results, applies quality filters, and exports CSV + HTML reports.

The project supports two search modes:
- `dynamics`: Dynamics 365 / Power Platform focus
- `servicenow`: ServiceNow / Now Platform focus

## Features

- Multi-source collection (API + browser portals)
- Portal execution tiers (API, low detection, high detection, niche)
- Automatic deduplication by normalized title + company
- Pre-LLM safety filters:
  - Remote US only
  - Exclude internships
  - Exclude government / clearance jobs
  - Minimum salary thresholds
- Optional LLM classification (Groq) for relevance + fit scoring
- Timestamped CSV and HTML output reports
- Backward-compatible commands for legacy path usage (`python job_scraper/scraper.py`)

## Project Structure

```text
.
|-- scraper.py                 # Main orchestrator
|-- portals.py                 # Portal implementations + registry
|-- run_fresh.py               # Fast re-run to produce fresh output
|-- verify_links.py            # Spot-check sampled links from latest output
|-- config.example.yaml        # Safe template config (committable)
|-- config.yaml                # Local config with secrets (gitignored)
|-- requirements.txt
|-- .gitignore
|-- README.md
|-- .github/prompts/add-portal.prompt.md
|-- job_scraper/               # Compatibility wrappers for old command paths
```

## Requirements

- Python 3.10+
- Playwright Chromium runtime
- (Optional) Groq API key for LLM classification
- (Optional) RapidAPI key for JSearch portal

## Setup

### 1. Create and activate virtual environment

PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```powershell
pip install -r requirements.txt
playwright install chromium
```

### 3. Create local config

```powershell
Copy-Item config.example.yaml config.yaml
```

### 4. Provide API keys (recommended via environment variables)

PowerShell (current session):

```powershell
$env:GROQ_API_KEY = "your_groq_api_key"
$env:RAPIDAPI_KEY = "your_rapidapi_key"
```

You can also place keys in `config.yaml`, but environment variables are safer for GitHub workflows.

## Usage

### Main scraper

```powershell
python scraper.py
```

Mode selection:

```powershell
python scraper.py --mode dynamics
python scraper.py --mode servicenow
```

Custom config path:

```powershell
python scraper.py --config path/to/config.yaml
```

Profile setup (first run for login-protected portals):

```powershell
python scraper.py --setup
```

### Convenience scripts

```powershell
python run_fresh.py
python verify_links.py
```

### Legacy compatible commands

The following still work:

```powershell
python job_scraper/scraper.py
python job_scraper/run_fresh.py
python job_scraper/verify_links.py
```

## Output

By default, files are written under `outputs/`:

- `outputs/servicenow_remote_us_jobs_<timestamp>.csv`
- `outputs/servicenow_remote_us_jobs_<timestamp>.html`
- `outputs/servicenow_jobs_<timestamp>.csv` (from `run_fresh.py`)

## Configuration Guide

Primary config file keys:

- `keywords`, `priority_queries`: Dynamics mode queries
- `servicenow_keywords`, `servicenow_priority_queries`: ServiceNow mode queries
- `filters`: salary and exclusion rules
- `llm`: classifier settings (`GROQ_API_KEY` fallback supported)
- `jsearch`: API scraper settings (`RAPIDAPI_KEY` fallback supported)
- `portals`: enable/disable each portal
- `output_file`: report base path and filename

## How Filtering Works

1. Fetch jobs from enabled portals
2. Deduplicate (normalized title + fuzzy company comparison)
3. Filter to remote US
4. Exclude internships
5. Enforce salary threshold where available
6. Exclude government/clearance jobs
7. Optionally run LLM classification for relevance and fit scoring

## Add a New Portal

Use the repository prompt:

- `.github/prompts/add-portal.prompt.md`

Implementation steps are documented there, including tier placement and required return schema.

## Security and GitHub Publishing Checklist

Before pushing publicly:

1. Ensure `config.yaml` has no live secrets.
2. Keep `config.yaml` ignored (`.gitignore` already includes it).
3. Use `config.example.yaml` as the shared template.
4. Rotate any previously exposed API keys immediately.
5. Remove old output files/logs from commits if they contain sensitive data.

## Troubleshooting

- Error: `can't open file ... job_scraper/scraper.py`
  - Use `python scraper.py`, or keep using the legacy command now supported by compatibility wrappers.

- JSearch returns nothing
  - Confirm `RAPIDAPI_KEY` or `jsearch.api_key` is set.
  - Check free-tier quota limits.

- LLM classification skipped
  - Confirm `GROQ_API_KEY` or `llm.api_key` is set.

- Frequent CAPTCHA or blocked pages
  - Reduce scraping aggressiveness in config delays.
  - Use `--setup` and a fresh profile for manual login where required.

## License

Add your preferred license file (`LICENSE`) before publishing.
