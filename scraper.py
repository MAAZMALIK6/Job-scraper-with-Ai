"""
D365 Job Scraper — Main orchestrator.

Usage:
    python scraper.py                  # Run the scraper (headless)
    python scraper.py --setup          # Set up browser profile (login with tertiary account)
    python scraper.py --config path    # Use a custom config file
"""

import asyncio
import argparse
import csv
import logging
import os
import random
import re
import sys
from datetime import datetime

import json
import yaml
from playwright.async_api import async_playwright
from cloakbrowser import launch_persistent_context_async

from portals import PORTAL_REGISTRY, PortalTimeoutAbort, PortalEmptyAbort

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("job_scraper")


# ── Config ───────────────────────────────────────────────────────────────────
def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # Validate required keys
    required = ["keywords", "locations", "chrome_profile_dir", "portals", "output_file"]
    for key in required:
        if key not in config:
            logger.error(f"Missing required config key: '{key}'")
            sys.exit(1)

    return config


def build_queries(config: dict) -> list[str]:
    """Build search queries from config. Uses priority list if available, else cross-product."""
    max_q = config.get("max_queries", 6)

    # Use priority queries if defined
    priority = config.get("priority_queries", [])
    if priority:
        return priority[:max_q]

    # Fallback: cross-product of core × roles
    core = config["keywords"].get("core", [])
    roles = config["keywords"].get("roles", [])
    queries = [f"{c} {r}" for c in core for r in roles]
    random.shuffle(queries)
    return queries[:max_q]


# ── Deduplication ────────────────────────────────────────────────────────────
def normalize(text: str) -> str:
    """Normalize text for deduplication."""
    text = text.lower().strip()
    # Remove common work-mode suffixes that vary across portals
    for suffix in [" - remote", " (remote)", " - hybrid", " (hybrid)",
                   " - onsite", " (onsite)", " - full-time", " (full-time)",
                   " - contract", " (contract)"]:
        text = text.replace(suffix, "")
    # Expand common abbreviations
    abbreviations = {"sr.": "senior", "jr.": "junior", "mgr": "manager",
                     "sr ": "senior ", "jr ": "junior "}
    for abbr, full in abbreviations.items():
        text = text.replace(abbr, full)
    # Collapse whitespace
    text = " ".join(text.split())
    return text


def deduplicate(jobs: list[dict]) -> list[dict]:
    """Remove duplicate jobs based on normalized title + company."""
    seen = set()
    unique = []

    for job in jobs:
        title_norm = normalize(job.get("title", ""))
        company_norm = normalize(job.get("company", ""))

        if not title_norm:
            continue

        key = f"{title_norm}|||{company_norm}"
        if key not in seen:
            # Also check if one company name contains the other
            is_dup = False
            for existing_key in seen:
                existing_title, existing_company = existing_key.split("|||")
                if existing_title == title_norm:
                    if (company_norm in existing_company or existing_company in company_norm) and company_norm and existing_company:
                        is_dup = True
                        break
            if not is_dup:
                seen.add(key)
                unique.append(job)

    return unique


# ── Remote US Filter ─────────────────────────────────────────────────────────
# US state abbreviations and names for location matching
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}
US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming", "district of columbia",
}
NON_US_INDICATORS = {
    "canada", "ontario", "quebec", "british columbia", "alberta", "mexico",
    "mexico city", "india", "uk", "united kingdom", "london", "germany",
    "france", "australia", "pakistan", "philippines", "nigeria",
}


def is_remote_us(job: dict) -> bool:
    """Check if a job is remote AND based in the US."""
    location = (job.get("location") or "").lower().strip()
    title = (job.get("title") or "").lower()

    # Must have a remote indicator
    remote_keywords = ["remote", "work from home", "wfh", "anywhere", "telecommute"]
    is_remote = any(kw in location or kw in title for kw in remote_keywords)

    if not is_remote:
        return False

    # Exclude explicitly non-US locations
    for indicator in NON_US_INDICATORS:
        if indicator in location:
            return False

    # Accept if location is just "Remote" with no country specified
    if location in ("remote", "remote, us", "remote, usa", "remote, united states"):
        return True

    # Accept if location contains a US state abbreviation or name
    for abbr in US_STATES:
        # Match ", CA" or ", CA " patterns
        if f", {abbr.lower()}" in location or f" {abbr.lower()}" == location[-len(abbr)-1:]:
            return True
    for state in US_STATE_NAMES:
        if state in location:
            return True

    # Accept if contains "united states" or "usa"
    if "united states" in location or "usa" in location or "u.s." in location:
        return True

    # If location is just "Remote" or "Remote or ..." accept it (likely US from US portals)
    if location.startswith("remote"):
        return True

    return False


def filter_remote_us(jobs: list[dict]) -> list[dict]:
    """Filter to only remote US jobs."""
    return [job for job in jobs if is_remote_us(job)]


# ── Salary Parsing ───────────────────────────────────────────────────────────

def parse_salary(salary_text: str) -> dict:
    """Parse salary text and return structured data.
    Returns: {"type": "annual"|"hourly"|"unknown", "min": float, "max": float}
    """
    if not salary_text:
        return {"type": "unknown", "min": 0, "max": 0}
    
    salary_text = salary_text.lower().replace(",", "").replace("$", "")
    
    # Check if hourly rate
    hourly_patterns = [
        r"(\d+(?:\.\d+)?)\s*(?:to|-|–)\s*(\d+(?:\.\d+)?)\s*(?:per\s*hour|/hr|/hour|hourly|an\s*hour)",
        r"(\d+(?:\.\d+)?)\s*(?:per\s*hour|/hr|/hour|hourly|an\s*hour)",
        r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*hr",
    ]
    for pattern in hourly_patterns:
        match = re.search(pattern, salary_text)
        if match:
            groups = match.groups()
            if len(groups) == 2:
                return {"type": "hourly", "min": float(groups[0]), "max": float(groups[1])}
            return {"type": "hourly", "min": float(groups[0]), "max": float(groups[0])}
    
    # Check if annual salary (look for k, K, or large numbers)
    annual_patterns = [
        r"(\d+)k\s*(?:to|-|–)\s*(\d+)k",  # 100k - 150k
        r"(\d+)k",  # 100k
        r"(\d{3})\s*(?:to|-|–)\s*(\d{3})",  # 100 - 150 (thousands implied)
        r"(\d{5,})\s*(?:to|-|–)\s*(\d{5,})",  # 100000 - 150000
        r"(\d{5,})",  # 100000
    ]
    for i, pattern in enumerate(annual_patterns):
        match = re.search(pattern, salary_text)
        if match:
            groups = match.groups()
            multiplier = 1000 if i < 3 else 1  # First 3 patterns are in thousands
            if len(groups) == 2:
                return {"type": "annual", "min": float(groups[0]) * multiplier, "max": float(groups[1]) * multiplier}
            return {"type": "annual", "min": float(groups[0]) * multiplier, "max": float(groups[0]) * multiplier}
    
    return {"type": "unknown", "min": 0, "max": 0}


def meets_salary_requirement(job: dict, config: dict) -> bool:
    """Check if job meets minimum salary requirements."""
    filters = config.get("filters", {})
    min_annual = filters.get("min_annual_salary", 0)
    min_hourly = filters.get("min_hourly_rate", 0)
    
    salary_text = job.get("salary", "")
    salary = parse_salary(salary_text)
    
    # If salary unknown, include the job (better to include than miss opportunities)
    if salary["type"] == "unknown":
        return True
    
    if salary["type"] == "hourly":
        return salary["max"] >= min_hourly or salary["min"] >= min_hourly
    
    if salary["type"] == "annual":
        return salary["max"] >= min_annual or salary["min"] >= min_annual
    
    return True


# ── Clearance Filter ─────────────────────────────────────────────────────────
CLEARANCE_KEYWORDS = {
    "clearance", "security clearance", "ts/sci", "top secret", "secret clearance",
    "dod clearance", "government clearance", "public trust", "suitability",
    "sci clearance", "ts clearance", "active clearance", "current clearance",
    "must have clearance", "clearance required", "clearance is required",
    "requires clearance", "require clearance", "us citizen", "citizenship required",
    "u.s. citizen", "u.s. citizenship", "us citizenship", "itar", "nist",
    "fedramp", "dod secret", "dod top secret", "polygraph"
}


def requires_clearance(text: str) -> bool:
    """Check if job requires security clearance based on text."""
    if not text:
        return False
    text_lower = text.lower()
    for keyword in CLEARANCE_KEYWORDS:
        if keyword in text_lower:
            return True
    return False


_INPERSON_INTERVIEW_PATTERNS = [
    "in-person interview", "in person interview", "onsite interview", "on-site interview",
    "local candidates only", "must be local", "must reside in", "must live in",
    "local to ", "local candidates preferred", "will not consider remote",
    "interview in our office", "come into the office for interview",
]

def filter_no_inperson_interview(jobs: list[dict]) -> list[dict]:
    """Filter out jobs that explicitly require in-person/local interviews."""
    filtered = []
    for job in jobs:
        combined = (
            f"{job.get('title', '')} {job.get('description', '')} {job.get('requirements', '')}"
        ).lower()
        if not any(pat in combined for pat in _INPERSON_INTERVIEW_PATTERNS):
            filtered.append(job)
    return filtered


def filter_no_clearance(jobs: list[dict]) -> list[dict]:
    """Filter out jobs that require security clearance."""
    filtered = []
    for job in jobs:
        # Check title, description, and requirements
        combined_text = f"{job.get('title', '')} {job.get('description', '')} {job.get('requirements', '')}"
        if not requires_clearance(combined_text):
            filtered.append(job)
    return filtered


# ── Government Affiliation Filter ───────────────────────────────────────────
GOVERNMENT_KEYWORDS = {
    # Direct government employment
    "federal government", "state government", "local government",
    "government agency", "government organization", "government entity",
    "public sector", "civil service", "government position",
    "municipal government", "city government", "county government",
    # Federal agencies / departments
    "department of defense", "department of energy", "department of justice",
    "department of homeland security", "department of veterans affairs",
    "department of state", "department of the treasury",
    "department of labor", "department of education",
    "department of transportation", "department of health and human services",
    "department of agriculture", "department of commerce",
    "department of the interior", "department of housing",
    "social security administration", "general services administration",
    "office of personnel management", "office of management and budget",
    "centers for medicare", "centers for disease control",
    "internal revenue service", "customs and border",
    "immigration and customs", "federal aviation administration",
    "environmental protection agency", "national aeronautics",
    # Government contracting
    "government contractor", "federal contractor", "defense contractor",
    "government contract", "federal contract", "govcon", "gov con",
    "government subcontract", "federal subcontract",
    "government client", "federal client", "public sector client",
    "federal engagement", "government engagement",
    # Military branches
    "u.s. army", "u.s. navy", "u.s. air force", "u.s. marine corps",
    "u.s. coast guard", "u.s. space force", "armed forces",
    "military installation", "military base", "military contract",
    # Government compliance frameworks (indicate gov work)
    "fedramp", "fisma", "cmmc", "nist 800", "nist sp",
    "impact level 4", "impact level 5", "il4", "il5",
    "stigs", "disa stig", "govcloud",
    # Other government indicators
    "usajobs", "government facility", "federal workplace",
    "government sector", "federal sector", "federal civilian",
    "federal systems", "government systems",
    "intelligence community", "intel community",
}

GOVERNMENT_EMPLOYERS = {
    "booz allen", "leidos", "saic", "general dynamics",
    "raytheon", "northrop grumman", "lockheed martin",
    "l3harris", "bae systems", "mantech", "caci international",
    "caci ", "perspecta", "mitre corporation", "mitre ",
    "rand corporation", "battelle", "serco", "maximus",
    "science applications international", "kbr ",
    "parsons corporation", "amentum", "icf international",
    "accenture federal", "deloitte federal", "kpmg federal",
    "guidehouse", "unison technologies", "steampunk",
    "engility", "dxc technology federal", "gdit",
    "general dynamics information technology",
}


def is_government_affiliated(job: dict) -> bool:
    """Check if a job is affiliated with government based on title, company, and description."""
    title = (job.get("title") or "").lower()
    company = (job.get("company") or "").lower()
    description = (job.get("description") or "").lower()
    requirements = (job.get("requirements") or "").lower()

    combined_text = f"{title} {company} {description} {requirements}"

    # Check against government keywords
    for keyword in GOVERNMENT_KEYWORDS:
        if keyword in combined_text:
            return True

    # Check company against known government employers/contractors
    for employer in GOVERNMENT_EMPLOYERS:
        if employer in company:
            return True

    return False


def filter_no_government(jobs: list[dict]) -> list[dict]:
    """Filter out government-affiliated jobs."""
    return [job for job in jobs if not is_government_affiliated(job)]


# ── Recency Parsing & Prioritization ───────────────────────────────────────
def parse_days_ago(date_text: str) -> int:
    """Parse posting date text into number of days ago. Returns -1 if unparseable."""
    if not date_text:
        return -1

    text = date_text.lower().strip()

    # "just now", "just posted", "today", "new"
    if any(kw in text for kw in ["just now", "just posted", "today", "moment", "new", "0 day"]):
        return 0

    # "X hours ago", "X hour ago", "Xh ago"
    match = re.search(r"(\d+)\s*(?:hour|hr|h)\s*ago", text)
    if match:
        hours = int(match.group(1))
        return 0 if hours < 24 else 1

    # "yesterday"
    if "yesterday" in text:
        return 1

    # "X days ago", "X day ago", "Xd ago"
    match = re.search(r"(\d+)\s*(?:day|d)\s*(?:s\s*)?ago", text)
    if match:
        return int(match.group(1))

    # "X weeks ago", "X week ago"
    match = re.search(r"(\d+)\s*week", text)
    if match:
        return int(match.group(1)) * 7

    # "X months ago"
    match = re.search(r"(\d+)\s*month", text)
    if match:
        return int(match.group(1)) * 30

    # "30+ days ago", "30+"
    match = re.search(r"(\d+)\+", text)
    if match:
        return int(match.group(1))

    # Try to parse absolute dates like "Apr 15, 2026" or "2026-04-15"
    for fmt in ["%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"]:
        try:
            posted = datetime.strptime(text, fmt)
            delta = (datetime.now() - posted).days
            return max(delta, 0)
        except ValueError:
            continue

    return -1


def prioritize_by_recency(jobs: list[dict]) -> list[dict]:
    """Sort jobs by recency: 24h first, then 3 days, then older. Unknown dates last."""
    for job in jobs:
        if "days_ago" not in job:
            job["days_ago"] = parse_days_ago(job.get("date_posted", ""))

    def recency_sort_key(job):
        days = job.get("days_ago", -1)
        if days == -1:
            return (3, 9999)  # Unknown = last
        elif days <= 1:
            return (0, days)  # 24h = top priority
        elif days <= 3:
            return (1, days)  # 3 days = second tier
        else:
            return (2, days)  # Older = third tier

    return sorted(jobs, key=recency_sort_key)


# ── Job Classification ──────────────────────────────────────────────────────
def classify_job(job: dict, config: dict) -> dict:
    """Classify a job across multiple dimensions for sorting and display."""
    classification = {}
    title = (job.get("title") or "").lower()
    salary_text = job.get("salary") or ""
    job_type = (job.get("job_type") or "").lower()

    # ── Seniority level ──
    if any(kw in title for kw in ["lead", "principal", "director", "vp ", "head of", "chief"]):
        classification["seniority"] = "Leadership"
    elif any(kw in title for kw in ["senior", "sr.", "sr ", "staff", "iii"]):
        classification["seniority"] = "Senior"
    elif any(kw in title for kw in ["junior", "jr.", "jr ", "entry", "associate", " i ", " ii"]):
        classification["seniority"] = "Entry/Mid"
    else:
        classification["seniority"] = "Mid-Level"

    # ── Role category ──
    if any(kw in title for kw in ["architect", "solution architect"]):
        classification["role"] = "Architect"
    elif any(kw in title for kw in ["developer", "engineer", "programmer", "dev "]):
        classification["role"] = "Developer"
    elif any(kw in title for kw in ["consultant", "functional consultant", "advisory"]):
        classification["role"] = "Consultant"
    elif any(kw in title for kw in ["admin", "administrator", "system admin"]):
        classification["role"] = "Admin"
    elif any(kw in title for kw in ["manager", "project manager", "program manager"]):
        classification["role"] = "Manager"
    elif any(kw in title for kw in ["analyst", "business analyst", "data analyst"]):
        classification["role"] = "Analyst"
    elif any(kw in title for kw in ["integration", "middleware"]):
        classification["role"] = "Integration"
    else:
        classification["role"] = "Other"

    # ── Salary tier ──
    salary = parse_salary(salary_text)
    if salary["type"] == "annual":
        if salary["max"] >= 180000:
            classification["salary_tier"] = "Premium ($180k+)"
        elif salary["max"] >= 140000:
            classification["salary_tier"] = "High ($140k+)"
        elif salary["max"] >= 100000:
            classification["salary_tier"] = "Standard ($100k+)"
        else:
            classification["salary_tier"] = "Below Target"
    elif salary["type"] == "hourly":
        if salary["max"] >= 90:
            classification["salary_tier"] = "Premium ($90+/hr)"
        elif salary["max"] >= 65:
            classification["salary_tier"] = "High ($65+/hr)"
        elif salary["max"] >= 40:
            classification["salary_tier"] = "Standard ($40+/hr)"
        else:
            classification["salary_tier"] = "Below Target"
    else:
        classification["salary_tier"] = "Not Listed"

    # ── Employment type ──
    if any(kw in job_type for kw in ["contract", "c2c", "w2", "1099", "corp-to-corp"]):
        classification["employment"] = "Contract"
    elif any(kw in job_type for kw in ["full-time", "full time", "permanent", "fte"]):
        classification["employment"] = "Full-Time"
    elif any(kw in job_type for kw in ["part-time", "part time"]):
        classification["employment"] = "Part-Time"
    else:
        classification["employment"] = "Unknown"

    # ── Freshness ──
    days = job.get("days_ago", -1)
    if days == 0:
        classification["freshness"] = "Today"
    elif days == 1:
        classification["freshness"] = "Yesterday"
    elif 1 < days <= 3:
        classification["freshness"] = "< 3 days"
    elif 3 < days <= 7:
        classification["freshness"] = "This Week"
    elif 7 < days <= 14:
        classification["freshness"] = "~2 Weeks"
    elif days > 14:
        classification["freshness"] = "Older"
    else:
        classification["freshness"] = "Unknown"

    return classification


# ── LLM-Powered Classification (Groq) ──────────────────────────────────────
LLM_SYSTEM_PROMPT = """Classify each job for a fully-remote US Microsoft Dynamics 365 / Power Platform professional ($120k+/year or $40+/hour).
Return a JSON object with key "jobs" containing an array. Each element:
{"index":int,"relevant":bool,"government":bool,"seniority":"Entry|Mid|Senior|Lead|Principal|Architect|Manager|Director","role":"Developer|Consultant|Architect|Admin|Analyst|Manager|Integration|Other","fit_score":1-10,"reason":"<1 sentence>","primary_tech_stack":["tech1","tech2"],"salary_range":{"min":int,"max":int},"location_type":"Remote|Hybrid|Onsite","travel_required":bool}
Rules:
- relevant=true only if the job involves Dynamics 365 or Power Platform (Power Apps, Power Automate, Power BI, Power Pages, Dataverse, AI Builder, D365 Sales/Customer Service/CE/Field Service/Finance/SCM/HR/Marketing, Dynamics CRM, Business Central, Copilot Studio, Canvas Apps, Model-Driven Apps, Azure Logic Apps for D365, or Dual Write). relevant=false for generic .NET/Azure/SharePoint/SQL with no D365/Power Platform component.
- government=true AND relevant=false if the job is with a government agency, DoD, federal/state/local public sector, or explicitly requires security clearance, TS/SCI, Secret clearance, US citizenship for clearance purposes, public trust, or ITAR compliance.
- travel_required=true if the description mentions ANY travel percentage above 0%, "willing to travel", "travel required", "on-site visits", "in-person interview required", "must be local", "local candidates only", or any requirement to be physically present beyond a standard remote work arrangement.
- salary_range in USD annual (0 if unknown; convert hourly×2080). fit_score should heavily penalize jobs below $120,000/year or $40/hour.
- primary_tech_stack max 5 items.
Output raw JSON only."""

LLM_SYSTEM_PROMPT_SERVICENOW = """Classify each job for a fully-remote US ServiceNow professional ($120k+/year or $40+/hour).
Return a JSON object with key "jobs" containing an array. Each element:
{"index":int,"relevant":bool,"government":bool,"seniority":"Entry|Mid|Senior|Lead|Principal|Architect|Manager|Director","role":"Developer|Consultant|Architect|Admin|Analyst|Manager|Integration|Other","fit_score":1-10,"reason":"<1 sentence>","primary_tech_stack":["tech1","tech2"],"salary_range":{"min":int,"max":int},"location_type":"Remote|Hybrid|Onsite","travel_required":bool}
Rules:
- relevant=true only if the job involves the ServiceNow Now Platform or its modules: ITSM, ITOM, HRSD, CSM, FSM, GRC, SecOps, SPM, CMDB/CMDB Discovery, Service Mapping, Virtual Agent, Predictive Intelligence, IntegrationHub, Event Management, MID Server, Orchestration, CSDM, App Engine Studio, Flow Designer, Now Assist, or ServiceNow scripting (JavaScript/Glide). relevant=false for generic ITSM/helpdesk roles with no ServiceNow platform component.
- government=true AND relevant=false if the job is with a government agency, DoD, federal/state/local public sector, or explicitly requires security clearance, TS/SCI, Secret clearance, US citizenship for clearance purposes, public trust, or ITAR compliance.
- travel_required=true if the description mentions ANY travel percentage above 0%, "willing to travel", "travel required", "on-site visits", "in-person interview required", "must be local", "local candidates only", or any requirement to be physically present beyond a standard remote work arrangement.
- salary_range in USD annual (0 if unknown; convert hourly×2080). fit_score should heavily penalize jobs below $120,000/year or $40/hour.
- primary_tech_stack max 5 items.
Output raw JSON only."""

LLM_JOB_TEMPLATE = """Job {idx}:
  Title: {title}
  Company: {company}
  Location: {location}
  Salary: {salary}
  Type: {job_type}
  Description: {description}"""


def _init_groq_client(config: dict):
    """Initialize Groq client from config."""
    llm_config = config.get("llm", {})
    if not llm_config.get("enabled"):
        return None

    api_key = llm_config.get("api_key", "")
    if not api_key:
        # Try environment variable as fallback
        api_key = os.environ.get("GROQ_API_KEY", "")

    if not api_key:
        logger.warning("LLM enabled but no API key found — skipping LLM classification")
        return None

    try:
        from groq import Groq
        return Groq(api_key=api_key)
    except ImportError:
        logger.warning("groq package not installed — run: pip install groq")
        return None


# ── LLM Result Validation ─────────────────────────────────────────────────
VALID_SENIORITY = {"Entry", "Mid", "Senior", "Lead", "Principal", "Architect", "Manager", "Director"}
VALID_ROLES = {"Developer", "Consultant", "Architect", "Admin", "Analyst", "Manager", "Integration", "Other"}
VALID_LOCATION = {"Remote", "Hybrid", "Onsite"}


def _validate_tech_stack(val) -> list[str]:
    if not isinstance(val, list):
        return []
    return [str(t).strip() for t in val[:5] if t and isinstance(t, str)]


def _validate_salary_range(val) -> dict:
    if not isinstance(val, dict):
        return {"min": 0, "max": 0}
    try:
        mn = max(0, int(val.get("min", 0)))
        mx = max(0, int(val.get("max", 0)))
        if mx < mn:
            mn, mx = mx, mn
        return {"min": mn, "max": mx}
    except (ValueError, TypeError):
        return {"min": 0, "max": 0}


def _validate_classification(raw: dict, batch_size: int) -> dict | None:
    """Validate and normalize a single LLM classification result.
    Returns cleaned dict or None if invalid."""
    try:
        idx = int(raw.get("index", -1))
        if not (0 <= idx < batch_size):
            return None

        return {
            "index": idx,
            "relevant": bool(raw.get("relevant", True)),
            "government": bool(raw.get("government", False)),
            "seniority": raw.get("seniority", "Mid") if raw.get("seniority") in VALID_SENIORITY else "Mid",
            "role": raw.get("role", "Other") if raw.get("role") in VALID_ROLES else "Other",
            "fit_score": max(1, min(10, int(raw.get("fit_score", 5)))),
            "reason": str(raw.get("reason", ""))[:200],
            "primary_tech_stack": _validate_tech_stack(raw.get("primary_tech_stack")),
            "salary_range": _validate_salary_range(raw.get("salary_range")),
            "location_type": raw.get("location_type", "Remote") if raw.get("location_type") in VALID_LOCATION else "Remote",
            "travel_required": bool(raw.get("travel_required", False)),
        }
    except (ValueError, TypeError, AttributeError):
        return None


def llm_classify_jobs(jobs: list[dict], config: dict) -> list[dict]:
    """Use Groq LLM to classify jobs with strict JSON schema validation.
    Adds llm_classification dict to each job with relevance, government status,
    tech stack, salary range, location type, and fit scoring.
    Filters out irrelevant and government-affiliated jobs."""
    llm_config = config.get("llm", {})
    if not llm_config.get("enabled"):
        return jobs

    client = _init_groq_client(config)
    if not client:
        return jobs

    model = llm_config.get("model", "llama-3.1-8b-instant")
    batch_size = llm_config.get("batch_size", 5)

    logger.info(f"Running LLM classification on {len(jobs)} jobs (model: {model}, batches of {batch_size})")

    classified_jobs = []
    llm_results = {}

    # Process in batches
    for batch_start in range(0, len(jobs), batch_size):
        batch = jobs[batch_start:batch_start + batch_size]

        # Build the prompt with job listings
        system_prompt = config.get("_llm_prompt", LLM_SYSTEM_PROMPT)
        job_texts = []
        for i, job in enumerate(batch):
            desc = job.get("description", "") or ""
            job_texts.append(LLM_JOB_TEMPLATE.format(
                idx=i,
                title=job.get("title", "N/A"),
                company=job.get("company", "N/A"),
                location=job.get("location", "N/A"),
                salary=job.get("salary", "N/A"),
                job_type=job.get("job_type", "N/A"),
                description=desc[:700] if desc else "N/A",
            ))

        user_prompt = "Classify these jobs:\n\n" + "\n\n".join(job_texts)

        try:
            response = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=2000,
                response_format={"type": "json_object"},
            )

            result_text = response.choices[0].message.content.strip()

            # Strip markdown code fences if present (defensive fallback)
            if result_text.startswith("```"):
                result_text = result_text.split("\n", 1)[1]
                result_text = result_text.rsplit("```", 1)[0]

            parsed = json.loads(result_text)

            # Unwrap {"jobs": [...]} object wrapper (json_object mode returns objects, not bare arrays)
            if isinstance(parsed, dict):
                for v in parsed.values():
                    if isinstance(v, list):
                        parsed = v
                        break
            results = parsed if isinstance(parsed, list) else []

            for r in results:
                validated = _validate_classification(r, len(batch))
                if validated:
                    global_idx = batch_start + validated["index"]
                    llm_results[global_idx] = validated

            batch_num = batch_start // batch_size + 1
            total_batches = (len(jobs) + batch_size - 1) // batch_size
            logger.info(f"  LLM batch {batch_num}/{total_batches}: classified {len(results)} jobs")

        except json.JSONDecodeError as e:
            logger.warning(f"  LLM batch returned invalid JSON: {e}")
        except Exception as e:
            logger.warning(f"  LLM batch failed: {e}")

    # Merge LLM results into jobs and filter
    kept = 0
    removed_irrelevant = 0
    removed_gov = 0
    removed_travel = 0
    removed_salary = 0

    for i, job in enumerate(jobs):
        llm = llm_results.get(i)
        if llm is None:
            # No LLM result for this job; keep with keyword classification
            classified_jobs.append(job)
            kept += 1
            continue

        job["llm_classification"] = llm

        # Filter out jobs the LLM flagged as irrelevant
        if llm["relevant"] is False:
            removed_irrelevant += 1
            continue

        # Filter out jobs the LLM flagged as government
        if llm["government"] is True:
            removed_gov += 1
            continue

        # NOTE: travel_required is surfaced as a flag in the output but NOT
        # used as a hard filter — "in-person interview" boilerplate in job
        # descriptions would otherwise remove many legitimate remote roles.

        # Filter by LLM-normalized salary range.
        # Only reject when the LLM has a confident non-zero salary and it's below threshold.
        # If salary is unknown (both 0), keep the job — don't discard unlisted salaries.
        llm_sal = llm.get("salary_range", {})
        sal_max = llm_sal.get("max", 0)
        sal_min = llm_sal.get("min", 0)
        if sal_max > 0 or sal_min > 0:  # salary is known
            min_annual = config.get("filters", {}).get("min_annual_salary", 90000)
            if max(sal_max, sal_min) < min_annual:
                removed_salary += 1
                continue

        # Update classification with validated LLM insights
        cls = job.get("classification", {})
        cls["seniority"] = llm["seniority"]
        cls["role"] = llm["role"]
        cls["fit_score"] = llm["fit_score"]
        cls["fit_reason"] = llm["reason"]
        cls["primary_tech_stack"] = llm["primary_tech_stack"]
        cls["salary_range"] = llm["salary_range"]
        cls["location_type"] = llm["location_type"]
        cls["travel_required"] = llm["travel_required"]
        job["classification"] = cls

        classified_jobs.append(job)
        kept += 1

    logger.info(f"  LLM results: {kept} kept, {removed_irrelevant} irrelevant removed, {removed_gov} government removed, {removed_salary} below-salary removed")

    # Sort by fit_score (highest first) within recency groups
    def fit_sort_key(job):
        days = job.get("days_ago", -1)
        fit = job.get("llm_classification", {}).get("fit_score", 5)
        if days == -1:
            recency_tier = 3
        elif days <= 1:
            recency_tier = 0
        elif days <= 3:
            recency_tier = 1
        else:
            recency_tier = 2
        return (recency_tier, -fit)  # Lower tier first, higher fit first

    classified_jobs.sort(key=fit_sort_key)

    return classified_jobs


# ── Internship Filter ────────────────────────────────────────────────────────
INTERNSHIP_KEYWORDS = {"intern", "internship", "co-op", "coop", "trainee", "apprentice", "student"}


def is_internship(job: dict) -> bool:
    """Check if job is an internship based on title."""
    title = (job.get("title") or "").lower()
    job_type = (job.get("job_type") or "").lower()
    for keyword in INTERNSHIP_KEYWORDS:
        if keyword in title or keyword in job_type:
            return True
    return False


def filter_no_internships(jobs: list[dict]) -> list[dict]:
    """Filter out internship positions."""
    return [job for job in jobs if not is_internship(job)]


# ── Apply All Filters ────────────────────────────────────────────────────────
def apply_all_filters(jobs: list[dict], config: dict) -> list[dict]:
    """Apply filters to job list. Broadened pipeline: only basic filters pre-LLM,
    then LLM handles relevance, government, and scoring as primary classifier."""
    filters = config.get("filters", {})

    logger.info(f"Pre-filter job count: {len(jobs)}")

    # ── Pre-LLM: only lightweight obvious filters ──

    # Filter 1: Remote US only (fundamental — no point sending non-US jobs to LLM)
    remote_us_jobs = filter_remote_us(jobs)
    logger.info(f"After Remote US filter: {len(remote_us_jobs)}")

    # Filter 2: Exclude internships (obvious, saves LLM tokens)
    if filters.get("exclude_internships", True):
        remote_us_jobs = filter_no_internships(remote_us_jobs)
        logger.info(f"After internship filter: {len(remote_us_jobs)}")

    # Clearance pre-filter: keyword-based, deterministic, runs before LLM.
    # Catches obvious clearance/citizenship requirements from title + description.
    # The LLM still handles edge cases the keywords miss.
    if filters.get("exclude_clearance", True):
        before = len(remote_us_jobs)
        remote_us_jobs = filter_no_clearance(remote_us_jobs)
        logger.info(f"After clearance pre-filter: {len(remote_us_jobs)} (removed {before - len(remote_us_jobs)})")

    # In-person interview pre-filter: catches explicit local/onsite interview requirements.
    before = len(remote_us_jobs)
    remote_us_jobs = filter_no_inperson_interview(remote_us_jobs)
    logger.info(f"After in-person interview pre-filter: {len(remote_us_jobs)} (removed {before - len(remote_us_jobs)})")

    # NOTE: Government filter remains LLM-only to avoid false positives.

    # Prioritize by recency (24h → 3 days → older → unknown)
    remote_us_jobs = prioritize_by_recency(remote_us_jobs)
    logger.info("Jobs sorted by recency (newest first)")

    # Classify each job (keyword-based baseline)
    for job in remote_us_jobs:
        job["classification"] = classify_job(job, config)

    # ── LLM-powered classification (PRIMARY) ──
    # LLM determines relevance, government affiliation, fit score.
    # Irrelevant and government jobs are removed by the LLM classifier.
    remote_us_jobs = llm_classify_jobs(remote_us_jobs, config)
    logger.info(f"After LLM classification: {len(remote_us_jobs)} jobs")

    return remote_us_jobs


# ── Output ───────────────────────────────────────────────────────────────────
def write_csv(jobs: list[dict], filename: str):
    """Write jobs to CSV. Quote all fields to prevent Excel from corrupting URLs."""
    fieldnames = ["title", "company", "location", "salary", "job_type", "portal",
                  "link", "date_posted", "freshness", "seniority", "role",
                  "salary_tier", "employment", "fit_score", "fit_reason",
                  "primary_tech_stack", "salary_range_min", "salary_range_max",
                  "location_type", "date_scraped"]
    date_today = datetime.now().strftime("%Y-%m-%d")

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        for job in jobs:
            cls = job.get("classification", {})
            row = {k: job.get(k, "") for k in fieldnames}
            row["date_scraped"] = date_today
            row["freshness"] = cls.get("freshness", "")
            row["seniority"] = cls.get("seniority", "")
            row["role"] = cls.get("role", "")
            row["salary_tier"] = cls.get("salary_tier", "")
            row["employment"] = cls.get("employment", "")
            row["fit_score"] = cls.get("fit_score", "")
            row["fit_reason"] = cls.get("fit_reason", "")
            tech_stack = cls.get("primary_tech_stack", [])
            row["primary_tech_stack"] = ", ".join(tech_stack) if tech_stack else ""
            sr = cls.get("salary_range", {})
            row["salary_range_min"] = sr.get("min", "") if sr.get("min") else ""
            row["salary_range_max"] = sr.get("max", "") if sr.get("max") else ""
            row["location_type"] = cls.get("location_type", "")
            writer.writerow(row)

    logger.info(f"Wrote {len(jobs)} jobs to {filename}")


def write_html(jobs: list[dict], filename: str):
    """Write jobs to an HTML file with clickable links — opens in any browser."""
    date_today = datetime.now().strftime("%Y-%m-%d")

    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<title>D365 Jobs - {date}</title>
<style>
  body {{ font-family: Segoe UI, Arial, sans-serif; margin: 20px; background: #1a1a2e; color: #e0e0e0; }}
  h1 {{ color: #00d4ff; }}
  .stats {{ color: #aaa; margin-bottom: 20px; }}
  .filters {{ background: #16213e; padding: 15px; border-radius: 8px; margin-bottom: 20px; }}
  .filters h3 {{ color: #00d4ff; margin-top: 0; }}
  .filters ul {{ margin: 0; padding-left: 20px; }}
  table {{ border-collapse: collapse; width: 100%; }}
  th {{ background: #16213e; color: #00d4ff; padding: 10px; text-align: left; position: sticky; top: 0; }}
  td {{ padding: 8px 10px; border-bottom: 1px solid #2a2a4a; }}
  tr:hover {{ background: #16213e; }}
  a {{ color: #00d4ff; text-decoration: none; font-weight: bold; }}
  a:hover {{ text-decoration: underline; color: #4deeea; }}
  .portal {{ padding: 3px 8px; border-radius: 4px; font-size: 0.85em; font-weight: bold; }}
  .portal-dice {{ background: #1a6b54; color: #4deeea; }}
  .portal-adzuna {{ background: #4a2d6b; color: #c084fc; }}
  .portal-simplyhired {{ background: #6b4a1a; color: #fbbf24; }}
  .portal-indeed {{ background: #1a3d6b; color: #60a5fa; }}
  .portal-glassdoor {{ background: #1a6b3d; color: #4ade80; }}
  .portal-talent {{ background: #6b1a3d; color: #f472b6; }}
  .portal-talentcom {{ background: #6b1a3d; color: #f472b6; }}
  .portal-jooble {{ background: #4a1a6b; color: #a78bfa; }}
  .portal-remoteok {{ background: #1a5a3d; color: #34d399; }}
  .portal-nigelfrank {{ background: #1a3d6b; color: #93c5fd; }}
  .portal-weworkremotely {{ background: #1a4a2e; color: #6ee7b7; }}
  .portal-remoteco {{ background: #2d1a6b; color: #c4b5fd; }}
  .portal-wellfound {{ background: #6b1a1a; color: #fca5a5; }}
  .portal-flexjobs {{ background: #1a4a6b; color: #7dd3fc; }}
  .salary {{ color: #4ade80; font-weight: bold; }}
  .job-type {{ color: #fbbf24; font-size: 0.9em; }}
  .badge {{ padding: 2px 7px; border-radius: 3px; font-size: 0.8em; font-weight: bold; margin-right: 4px; white-space: nowrap; }}
  .fresh-today {{ background: #065f46; color: #34d399; }}
  .fresh-yesterday {{ background: #064e3b; color: #6ee7b7; }}
  .fresh-3days {{ background: #1e3a5f; color: #60a5fa; }}
  .fresh-week {{ background: #3b3a1e; color: #fbbf24; }}
  .fresh-older {{ background: #2a2a2a; color: #888; }}
  .fresh-unknown {{ background: #1f1f1f; color: #666; }}
  .tier-premium {{ color: #f59e0b; }}
  .tier-high {{ color: #10b981; }}
  .tier-standard {{ color: #60a5fa; }}
  .tier-notlisted {{ color: #6b7280; }}
  .section-header {{ background: #0f3460; padding: 8px 12px; color: #00d4ff; font-weight: bold; font-size: 1.05em; }}
  .fit-score {{ font-weight: bold; font-size: 1.1em; text-align: center; }}
  .fit-high {{ color: #4ade80; }}
  .fit-mid {{ color: #fbbf24; }}
  .fit-low {{ color: #f87171; }}
  .loc-remote {{ background: #065f46; color: #34d399; }}
  .loc-hybrid {{ background: #3b3a1e; color: #fbbf24; }}
  .loc-onsite {{ background: #5a1a1a; color: #f87171; }}
  .tech-stack {{ font-size: 0.8em; color: #a0a0a0; max-width: 200px; }}
</style></head><body>
<h1>D365 Remote US Job Listings</h1>
<div class="filters">
<h3>Applied Filters:</h3>
<ul>
<li><strong>Location:</strong> Remote in USA only</li>
<li><strong>Salary:</strong> $100k+ annual or $40+/hr contract</li>
<li><strong>Clearance:</strong> No security clearance required</li>
<li><strong>Government:</strong> No government-affiliated positions</li>
<li><strong>Job Type:</strong> Full-time, Part-time, Contract (no internships)</li>
<li><strong>Sort:</strong> Newest jobs first (24h &rarr; 3 days &rarr; older)</li>
</ul>
</div>
<p class="stats">{count} jobs found | Scraped {date} | Sorted by recency</p>
<table>
<tr><th>#</th><th>Fit</th><th>Freshness</th><th>Title</th><th>Company</th><th>Location</th><th>Salary</th><th>Type</th><th>Role</th><th>Tech Stack</th><th>LLM Salary</th><th>Loc</th><th>Portal</th><th>Apply</th></tr>
""".format(date=date_today, count=len(jobs))

    current_section = None
    for i, job in enumerate(jobs, 1):
        cls = job.get("classification", {})
        freshness = cls.get("freshness", "Unknown")

        # Section headers for recency groups
        days = job.get("days_ago", -1)
        if days <= 1 and current_section != "new":
            current_section = "new"
            html += '<tr><td colspan="14" class="section-header">NEW — Posted in last 24 hours</td></tr>\n'
        elif 1 < days <= 3 and current_section != "recent":
            current_section = "recent"
            html += '<tr><td colspan="14" class="section-header">RECENT — Posted in last 3 days</td></tr>\n'
        elif 3 < days <= 7 and current_section != "week":
            current_section = "week"
            html += '<tr><td colspan="14" class="section-header">THIS WEEK</td></tr>\n'
        elif days > 7 and current_section != "older":
            current_section = "older"
            html += '<tr><td colspan="14" class="section-header">OLDER</td></tr>\n'
        elif days == -1 and current_section != "unknown":
            current_section = "unknown"
            html += '<tr><td colspan="14" class="section-header">DATE UNKNOWN</td></tr>\n'

        portal = job.get("portal", "")
        portal_class = f"portal-{portal.lower().replace('.', '').replace(' ', '')}"
        link = job.get("link", "")
        title = job.get("title", "").replace("&", "&amp;").replace("<", "&lt;")
        company = job.get("company", "").replace("&", "&amp;").replace("<", "&lt;")
        location = job.get("location", "").replace("&", "&amp;").replace("<", "&lt;")
        salary = job.get("salary", "").replace("&", "&amp;").replace("<", "&lt;") or "Not listed"
        job_type = job.get("job_type", "").replace("&", "&amp;").replace("<", "&lt;") or "-"

        # Freshness badge CSS class
        if freshness == "Today":
            fresh_class = "fresh-today"
        elif freshness == "Yesterday":
            fresh_class = "fresh-yesterday"
        elif freshness == "< 3 days":
            fresh_class = "fresh-3days"
        elif freshness == "This Week":
            fresh_class = "fresh-week"
        elif freshness in ("~2 Weeks", "Older"):
            fresh_class = "fresh-older"
        else:
            fresh_class = "fresh-unknown"

        seniority = cls.get("seniority", "")
        role_cat = cls.get("role", "")
        role_display = f"{seniority} {role_cat}".strip()

        # Fit score from LLM
        fit_score = cls.get("fit_score", "")
        fit_reason = cls.get("fit_reason", "")
        if fit_score:
            if int(fit_score) >= 7:
                fit_class = "fit-high"
            elif int(fit_score) >= 4:
                fit_class = "fit-mid"
            else:
                fit_class = "fit-low"
            fit_display = f'<span class="fit-score {fit_class}" title="{fit_reason}">{fit_score}/10</span>'
        else:
            fit_display = '<span class="fit-score" style="color:#555">-</span>'

        # New LLM fields
        tech_stack = cls.get("primary_tech_stack", [])
        tech_display = ", ".join(tech_stack) if tech_stack else "-"

        sr = cls.get("salary_range", {})
        sr_min, sr_max = sr.get("min", 0), sr.get("max", 0)
        if sr_max > 0:
            salary_llm = f"${sr_min:,} - ${sr_max:,}"
        else:
            salary_llm = "-"

        loc_type = cls.get("location_type", "")
        loc_class = {"Remote": "loc-remote", "Hybrid": "loc-hybrid", "Onsite": "loc-onsite"}.get(loc_type, "")
        loc_display = f'<span class="badge {loc_class}">{loc_type}</span>' if loc_type else "-"

        html += f"""<tr>
<td>{i}</td>
<td>{fit_display}</td>
<td><span class="badge {fresh_class}">{freshness}</span></td>
<td>{title}</td>
<td>{company}</td>
<td>{location}</td>
<td class="salary">{salary}</td>
<td class="job-type">{job_type}</td>
<td>{role_display}</td>
<td class="tech-stack">{tech_display}</td>
<td class="salary">{salary_llm}</td>
<td>{loc_display}</td>
<td><span class="portal {portal_class}">{portal}</span></td>
<td><a href="{link}" target="_blank">Apply &rarr;</a></td>
</tr>\n"""

    html += "</table></body></html>"

    html_filename = filename.rsplit(".", 1)[0] + ".html"
    with open(html_filename, "w", encoding="utf-8") as f:
        f.write(html)

    logger.info(f"Wrote {len(jobs)} jobs to {html_filename}")


# ── Browser ──────────────────────────────────────────────────────────────────
async def launch_browser(config: dict, headless: bool = True):
    """Launch CloakBrowser (stealth Chromium) with isolated persistent profile.

    CloakBrowser is a drop-in Playwright replacement that patches Chromium at
    the C++ source level — canvas, WebGL, audio, GPU, WebRTC, CDP signals — so
    anti-bot systems score it as a real browser.  The returned `context` is a
    standard Playwright BrowserContext; portals.py needs no changes.

    Proxy config via config['proxy'] dict:
        server   (required): "http://host:port" or "socks5://host:port"
        username (optional): proxy auth username
        password (optional): proxy auth password
    """
    profile_dir = os.path.expanduser(config["chrome_profile_dir"])
    os.makedirs(profile_dir, exist_ok=True)

    # Remove stale Chromium lock files left by previous crashes / process kills.
    # If present, Chromium hangs indefinitely waiting for the lock to clear.
    for lock_file in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_path = os.path.join(profile_dir, lock_file)
        try:
            os.remove(lock_path)
            logger.info(f"Removed stale lock: {lock_path}")
        except FileNotFoundError:
            pass

    # Build proxy string — CloakBrowser accepts "scheme://user:pass@host:port"
    proxy_config = config.get("proxy")
    proxy_str = None
    if proxy_config and proxy_config.get("server"):
        server = proxy_config["server"]
        user = proxy_config.get("username", "")
        pwd = proxy_config.get("password", "")
        if user and pwd:
            # Embed credentials into the URL: scheme://user:pass@host:port
            scheme, rest = server.split("://", 1)
            proxy_str = f"{scheme}://{user}:{pwd}@{rest}"
        else:
            proxy_str = server
        logger.info(f"Using proxy: {proxy_config['server']}")

    # launch_persistent_context_async keeps cookies/localStorage across runs
    # and avoids incognito-detection signals on some sites.
    # humanize=True — replaces mouse, keyboard, and scroll calls with
    #   Bézier-curve movements and per-character typing so behavioral
    #   bot-detection (DataDome, PerimeterX) scores the session as human.
    context = await launch_persistent_context_async(
        profile_dir,
        headless=headless,
        proxy=proxy_str,
        timezone="America/New_York",
        locale="en-US",
        humanize=True,
        args=[
            "--no-first-run",
            "--disable-gpu",
            "--disable-software-rasterizer",
        ],
    )

    logger.info("CloakBrowser launched — C++-level stealth active, humanize=True")
    # Return None for `p` — CloakBrowser owns the browser process internally.
    # Callers that do `p, context = await launch_browser(...)` still work.
    return None, context


# ── Setup Mode ───────────────────────────────────────────────────────────────
async def run_setup(config: dict):
    """Launch browser in headed mode for the user to log in with their tertiary account."""
    print("\n" + "=" * 60)
    print("  BROWSER PROFILE SETUP")
    print("=" * 60)
    print("\nA browser window will open. Please:")
    print("  1. Log into Google with your TERTIARY account")
    print("  2. Visit glassdoor.com and log in via Google SSO")
    print("  3. Visit jobright.ai and log in if required")
    print("\nYour sessions will be saved for future headless runs.")
    print("Press Enter here when done to close the browser...\n")

    p, context = await launch_browser(config, headless=False)
    page = context.pages[0] if context.pages else await context.new_page()
    await page.goto("https://accounts.google.com")

    input(">>> Press Enter when you've finished logging in... ")

    await context.close()
    if p is not None:
        await p.stop()
    print("\nProfile saved! You can now run: python scraper.py")


# ── Main Scraper ─────────────────────────────────────────────────────────────
async def run_scraper(config: dict):
    """Main scraping loop: iterate portals, collect jobs, dedup, write CSV."""
    queries = build_queries(config)
    logger.info(f"Search queries ({len(queries)}): {queries}")

    # Get enabled portals in registry order
    enabled_portals = []
    for name, func in PORTAL_REGISTRY.items():
        if config["portals"].get(name, False):
            enabled_portals.append((name, func))

    if not enabled_portals:
        logger.error("No portals enabled in config!")
        sys.exit(1)

    logger.info(f"Scraping {len(enabled_portals)} portals: {[n for n, _ in enabled_portals]}")

    # Launch browser
    p, context = await launch_browser(config, headless=True)
    page = context.pages[0] if context.pages else await context.new_page()

    all_jobs = []
    failed_portals = []

    for portal_name, scrape_func in enabled_portals:
        logger.info(f"{'─' * 40}")
        logger.info(f"Scraping: {portal_name.upper()}")
        try:
            jobs = await scrape_func(page, queries, config)
            all_jobs.extend(jobs)
            logger.info(f"[{portal_name}] Total: {len(jobs)} jobs collected")
        except PortalTimeoutAbort as e:
            logger.warning(f"[{portal_name}] Skipping portal — too many timeouts: {e}")
            failed_portals.append(portal_name)
        except PortalEmptyAbort as e:
            logger.warning(f"[{portal_name}] Skipping portal — repeated empty results: {e}")
            failed_portals.append(portal_name)
        except Exception as e:
            logger.error(f"[{portal_name}] FAILED: {e}")
            failed_portals.append(portal_name)

        # Delay between portals
        await asyncio.sleep(random.uniform(1, 3))

    # Cleanup browser
    await context.close()
    if p is not None:
        await p.stop()

    # Dedup and apply filters
    logger.info(f"{'─' * 40}")
    logger.info(f"Total raw jobs: {len(all_jobs)}")
    unique_jobs = deduplicate(all_jobs)
    logger.info(f"After dedup: {len(unique_jobs)} unique jobs")
    
    # Apply all filters (remote US, no internships, salary, no clearance)
    filtered_jobs = apply_all_filters(unique_jobs, config)
    logger.info(f"After all filters: {len(filtered_jobs)} matching jobs")

    base_name = config.get("output_file", "servicenow_remote_us_jobs.csv").rsplit(".", 1)[0]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = f"{base_name}_{timestamp}.csv"
    os.makedirs(os.path.dirname(output_file) or ".", exist_ok=True)
    write_csv(filtered_jobs, output_file)
    write_html(filtered_jobs, output_file)

    # Summary
    print(f"\n{'=' * 60}")
    print(f"  SCRAPE COMPLETE — Filtered Remote US Jobs")
    print(f"{'=' * 60}")
    print(f"  Total jobs found:   {len(all_jobs)}")
    print(f"  After dedup:        {len(unique_jobs)}")
    print(f"  After filters:      {len(filtered_jobs)}")
    print(f"  Output HTML:        {output_file.rsplit('.', 1)[0]}.html")
    print(f"  Output CSV:         {output_file}")
    if failed_portals:
        print(f"  Failed portals:     {', '.join(failed_portals)}")
    print(f"{'=' * 60}\n")

    # Exit code
    if len(failed_portals) == len(enabled_portals):
        return 2
    elif failed_portals:
        return 1
    return 0


# ── CLI ──────────────────────────────────────────────────────────────────────
def main():
    # Ensure Unicode box-drawing characters print correctly on Windows
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="D365 / ServiceNow Job Scraper")
    parser.add_argument("--setup", action="store_true", help="Set up browser profile (login with tertiary account)")
    parser.add_argument("--config", default="config.yaml", help="Path to config file (default: config.yaml)")
    parser.add_argument(
        "--mode",
        choices=["dynamics", "servicenow"],
        default=None,
        help="Which job market to scrape: 'dynamics' or 'servicenow' (prompts if not provided)",
    )
    args = parser.parse_args()

    # ── Interactive mode prompt (when --mode not passed on CLI) ─────────────
    if args.mode is None:
        print("\n╔══════════════════════════════════════╗")
        print("║       Job Scraper — Select Mode      ║")
        print("╠══════════════════════════════════════╣")
        print("║  1) Dynamics 365 / Power Platform    ║")
        print("║  2) ServiceNow                       ║")
        print("╚══════════════════════════════════════╝")
        while True:
            choice = input("Enter choice [1/2]: ").strip()
            if choice == "1":
                args.mode = "dynamics"
                break
            elif choice == "2":
                args.mode = "servicenow"
                break
            else:
                print("  Please enter 1 or 2.")

    # Resolve config path relative to script directory
    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = args.config if os.path.isabs(args.config) else os.path.join(script_dir, args.config)

    if not os.path.exists(config_path):
        logger.error(f"Config file not found: {config_path}")
        sys.exit(1)

    config = load_config(config_path)

    # ── Mode switching ──────────────────────────────────────────────────────
    if args.mode == "servicenow":
        logger.info("Mode: ServiceNow — swapping keywords, priority queries, and LLM prompt")
        sn_keywords = config.get("servicenow_keywords")
        sn_queries = config.get("servicenow_priority_queries")
        if not sn_keywords:
            logger.error("servicenow_keywords not found in config.yaml")
            sys.exit(1)
        config["keywords"] = sn_keywords
        config["priority_queries"] = sn_queries or []
        config["_llm_prompt"] = LLM_SYSTEM_PROMPT_SERVICENOW
        # Rewrite output filename: replace d365/dynamics prefix with servicenow
        out = config.get("output_file", "servicenow_remote_us_jobs.csv")
        import re as _re
        out = _re.sub(r"(?i)d365[_-]?", "servicenow_", out)
        out = _re.sub(r"(?i)dynamics[_-]?", "servicenow_", out)
        if "servicenow" not in out.lower():
            out = out.replace(".csv", "").rstrip("_") + "_servicenow.csv"
        config["output_file"] = out
        logger.info(f"ServiceNow output file: {out}")
    else:
        logger.info("Mode: Dynamics 365")
        config["_llm_prompt"] = LLM_SYSTEM_PROMPT

    if args.setup:
        asyncio.run(run_setup(config))
    else:
        exit_code = asyncio.run(run_scraper(config))
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
