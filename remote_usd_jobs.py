#!/usr/bin/env python3
"""
remote_usd_jobs.py — find remote roles open to candidates in India (or worldwide)
that are likely to pay in USD.

Strategy
--------
1. DISCOVER companies, not jobs. Pull every company slug that has ever had a public
   job board on the big ATS platforms (Greenhouse, Lever, Ashby, Workable,
   SmartRecruiters, Recruitee) from the Common Crawl URL index, plus your own seed list.
2. FETCH every open job straight from each ATS's public JSON API (the source of truth;
   aggregators only index a fraction of these).
3. ADD remote-first aggregators that have free APIs/feeds (Remotive, RemoteOK,
   Himalayas, Jobicy, We Work Remotely) and the monthly HN "Who is hiring?" thread.
4. CLASSIFY each job on two axes from structured fields + full description text:
     geo  : can someone in India take it?  (worldwide / APAC / India-ok / unclear / blocked)
     pay  : will it pay in USD?            (structured USD, $ amounts, contractor/EOR, INR flags)
5. STORE in SQLite so re-runs only show you NEW matches; export a ranked CSV.

Usage
-----
  pip install requests
  python remote_usd_jobs.py discover            # build companies.txt from Common Crawl (slow, run weekly)
  python remote_usd_jobs.py scrape              # fetch + classify + export results.csv
  python remote_usd_jobs.py scrape --keywords "engineer,data,devops" --min-score 3
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from pathlib import Path
from urllib.parse import urlparse

import requests

UA = {"User-Agent": "Mozilla/5.0 (personal job search script; contact: you@example.com)"}
TIMEOUT = 25
COMPANIES_FILE = Path("companies.txt")   # lines like: greenhouse:stripe
DB_FILE = Path("jobs.sqlite")
OUT_CSV = Path("results.csv")

import threading
_local = threading.local()
session = requests.Session()
session.headers.update(UA)


def get_json(url, **kw):
    for attempt in range(3):
        try:
            r = session.get(url, timeout=TIMEOUT, **kw)
            _local.status = r.status_code
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code != 200:
                return None
            return r.json()
        except (requests.RequestException, ValueError):
            time.sleep(2 * (attempt + 1))
    return None


def fix_text(s: str) -> str:
    """Repair UTF-8 that was decoded as Latin-1 somewhere upstream ("â" in place of "–", "Ã©" for "é")."""
    if s and ("\u00e2\u0080" in s or "\u00c3" in s):
        try:
            return s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return s.replace("\u00e2\u0080\u0093", "–").replace("\u00e2\u0080\u0094", "—").replace("\u00e2\u0080\u0099", "’")
    return s


def strip_html(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(html.unescape(s))
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


@dataclass
class Job:
    source: str
    company: str
    title: str
    url: str
    location: str = ""
    description: str = ""
    remote_flag: bool | None = None       # structured remote marker, if the source has one
    salary_currency: str = ""             # structured currency, if the source has one
    salary_text: str = ""
    ext_id: str = ""                      # the source's own job id (for detail lookups)
    emp_type: str = ""                    # raw employment type from the source, normalized in classify()
    posted: str = ""
    # filled by classify()
    geo: str = ""
    pay: str = ""
    score: int = 0
    reasons: list = field(default_factory=list)

    def __post_init__(self):
        for f in ("title", "company", "location", "description"):
            setattr(self, f, fix_text(getattr(self, f) or ""))

    @property
    def key(self):
        return f"{self.source}|{self.url}"


# ---------------------------------------------------------------------------
# 1. DISCOVERY — Internet Archive + Common Crawl indexes of ATS job-board URLs
# ---------------------------------------------------------------------------
# Host prefix -> (ats, regex extracting the company slug from any URL)
ATS_HOSTS = {
    "boards.greenhouse.io/":       ("greenhouse", r"boards(?:-api)?\.greenhouse\.io/(?:v1/boards/|embed/job_board\?for=)?([A-Za-z0-9_-]+)"),
    "job-boards.greenhouse.io/":   ("greenhouse", r"job-boards\.greenhouse\.io/([A-Za-z0-9_-]+)"),
    "jobs.lever.co/":              ("lever",      r"jobs\.lever\.co/([A-Za-z0-9][A-Za-z0-9_.-]*)"),
    "jobs.eu.lever.co/":           ("lever_eu",   r"jobs\.eu\.lever\.co/([A-Za-z0-9][A-Za-z0-9_.-]*)"),
    "jobs.ashbyhq.com/":           ("ashby",      r"jobs\.ashbyhq\.com/([A-Za-z0-9][A-Za-z0-9_.-]*)"),
    "apply.workable.com/":         ("workable",   r"apply\.workable\.com/([A-Za-z0-9][A-Za-z0-9_-]*)"),
    "jobs.smartrecruiters.com/":   ("smartrecruiters", r"jobs\.smartrecruiters\.com/([A-Za-z0-9][A-Za-z0-9_-]*)"),
    "recruitee.com":               ("recruitee",  r"https?://([A-Za-z0-9][A-Za-z0-9-]*)\.recruitee\.com"),
}
SLUG_BLOCKLIST = {"embed", "api", "v1", "jobs", "careers", "static", "assets", "j", "o", "search", "privacy",
                  "www", "app", "admin", "login", "signin", "oneclick", "boards", "job_board", "robots.txt",
                  "favicon.ico", "sitemap.xml", "includes", "candidate", "apply", "career", "careers-home"}


def clean_slug(s: str) -> str | None:
    s = s.strip("/.").lower()
    if (2 <= len(s) <= 50 and s not in SLUG_BLOCKLIST and not re.fullmatch(r"[0-9a-f-]{20,}", s)
            and not s.isdigit() and not re.search(r"\.(js|css|png|svg|ico|txt|xml|json)$", s)):
        return s
    return None


def slugs_in_text(text: str) -> set[str]:
    """Every 'ats:slug' referenced anywhere in a blob of text (job URLs, descriptions, pages)."""
    out = set()
    for ats, rx in ATS_HOSTS.values():
        for m in re.finditer(rx, text or ""):
            s = clean_slug(m.group(1))
            if s:
                out.add(f"{ats}:{s}")
    return out


def wayback_slugs(prefix: str, deadline: float) -> set[str]:
    """Internet Archive CDX index: every archived URL under an ATS host since 2025."""
    api = "https://web.archive.org/cdx/search/cdx"
    match = "domain" if prefix == "recruitee.com" else "prefix"
    base = {"url": prefix, "matchType": match, "fl": "original", "from": "2025", "filter": "statuscode:200"}
    try:
        pages = int(session.get(api, params={**base, "showNumPages": "true"}, timeout=60).text.strip() or 1)
    except Exception:
        pages = 1
    found = set()
    for p in range(pages):
        if time.time() > deadline:
            break
        for attempt in range(4):
            try:
                r = session.get(api, params={**base, "page": p}, timeout=120)
                if r.status_code == 200:
                    found |= slugs_in_text(r.text)
                    break
                time.sleep(10 * (attempt + 1))  # 429/503: back off
            except requests.RequestException:
                time.sleep(10 * (attempt + 1))
        time.sleep(2)
    return found


def commoncrawl_slugs(prefix: str, deadline: float) -> set[str]:
    """Common Crawl index (often overloaded, so it is a bonus source with heavy backoff)."""
    info = get_json("https://index.commoncrawl.org/collinfo.json") or []
    if not info:
        return set()
    api = info[0]["cdx-api"]
    pattern = "*.recruitee.com" if prefix == "recruitee.com" else prefix + "*"
    meta = get_json(api, params={"url": pattern, "showNumPages": "true", "output": "json"}) or {}
    found = set()
    for p in range(int(meta.get("pages", 1))):
        if time.time() > deadline:
            break
        for attempt in range(4):
            try:
                r = session.get(api, params={"url": pattern, "output": "json", "fl": "url", "page": p}, timeout=90)
                if r.status_code == 200:
                    found |= slugs_in_text(r.text)
                    break
            except requests.RequestException:
                pass
            time.sleep(15 * (attempt + 1))
        time.sleep(3)
    return found


def save_companies(new: set[str]) -> int:
    existing = set(COMPANIES_FILE.read_text().split()) if COMPANIES_FILE.exists() else set()
    dead = set(Path("dead.txt").read_text().split()) if Path("dead.txt").exists() else set()
    allc = sorted((existing | new) - dead)
    COMPANIES_FILE.write_text("\n".join(allc) + "\n")
    return len(set(allc) - existing)


def discover():
    budget = int(os.environ.get("DISCOVER_MINUTES", "60")) * 60
    deadline = time.time() + budget
    found = set()
    prefixes = list(ATS_HOSTS)
    for source, fn, share in (("wayback", wayback_slugs, 0.7), ("commoncrawl", commoncrawl_slugs, 1.0)):
        stage_end = time.time() + (deadline - time.time()) * share
        for i, prefix in enumerate(prefixes):
            remaining = stage_end - time.time()
            if remaining <= 0:
                break
            s = fn(prefix, time.time() + remaining / (len(prefixes) - i))
            print(f"{source:<12} {prefix:<28} {len(s):>6} slugs", file=sys.stderr)
            found |= s
    added = save_companies(found)
    print(f"discovered {len(found)} boards; companies.txt +{added} new")


# ---------------------------------------------------------------------------
# 2. ATS FETCHERS — public, unauthenticated JSON endpoints
# ---------------------------------------------------------------------------
def _workplace(kind, is_remote=None):
    """True for remote, False for hybrid/on-site, None when the source doesn't say."""
    k = (kind or "").lower().replace("_", "").replace("-", "")
    if k in ("remote",):
        return True
    if k in ("hybrid", "onsite", "inoffice", "office"):
        return False
    return is_remote if isinstance(is_remote, bool) else None


# ISO 3166 country codes, for boards that give "city, region, cc" (SmartRecruiters, Recruitee)
ISO2 = dict(x.split(" ", 1) for x in """ae United Arab Emirates|ar Argentina|at Austria|au Australia|ba Bosnia|bd Bangladesh|be Belgium|
bg Bulgaria|bh Bahrain|bo Bolivia|br Brazil|by Belarus|ca Canada|ch Switzerland|cl Chile|cn China|co Colombia|cr Costa Rica|
cy Cyprus|cz Czechia|de Germany|dk Denmark|do Dominican Republic|dz Algeria|ec Ecuador|ee Estonia|eg Egypt|es Spain|fi Finland|
fr France|gb United Kingdom|ge Georgia|gh Ghana|gr Greece|gt Guatemala|hk Hong Kong|hn Honduras|hr Croatia|hu Hungary|
id Indonesia|ie Ireland|il Israel|in India|iq Iraq|is Iceland|it Italy|jm Jamaica|jo Jordan|jp Japan|ke Kenya|kh Cambodia|
kr South Korea|kw Kuwait|kz Kazakhstan|lb Lebanon|lk Sri Lanka|lt Lithuania|lu Luxembourg|lv Latvia|ma Morocco|md Moldova|
me Montenegro|mk North Macedonia|mt Malta|mu Mauritius|mx Mexico|my Malaysia|ng Nigeria|ni Nicaragua|nl Netherlands|no Norway|
np Nepal|nz New Zealand|om Oman|pa Panama|pe Peru|ph Philippines|pk Pakistan|pl Poland|pr Puerto Rico|pt Portugal|py Paraguay|
qa Qatar|ro Romania|rs Serbia|ru Russia|sa Saudi Arabia|se Sweden|sg Singapore|si Slovenia|sk Slovakia|sv El Salvador|th Thailand|
tn Tunisia|tr Türkiye|tw Taiwan|tz Tanzania|ua Ukraine|ug Uganda|uk United Kingdom|us United States|uy Uruguay|uz Uzbekistan|
ve Venezuela|vn Vietnam|za South Africa|zm Zambia|zw Zimbabwe""".replace("\n", "").split("|"))


def country_name(code: str | None) -> str:
    return ISO2.get((code or "").strip().lower(), code or "")


def fetch_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    for j in (d or {}).get("jobs", []):
        meta = {str(m.get("name", "")).lower(): m.get("value") for m in (j.get("metadata") or []) if isinstance(m, dict)}
        gh_type = next((str(v) for k, v in meta.items() if v and any(w in k for w in ("employment", "job type", "commitment",
                                                                                       "worker type", "time type"))), "")
        yield Job("greenhouse", slug, j.get("title", ""), j.get("absolute_url", ""), ext_id=str(j.get("id", "")), emp_type=gh_type,
                  location=(j.get("location") or {}).get("name", ""),
                  description=strip_html(j.get("content")), posted=j.get("updated_at", ""))


def _lever(slug, host):
    d = get_json(f"https://{host}/v0/postings/{slug}", params={"mode": "json"})
    for j in d or []:
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location", "")]
        sr = j.get("salaryRange") or {}
        desc = " ".join([j.get("salaryDescriptionPlain", "") or "", j.get("descriptionPlain", ""), j.get("additionalPlain", "")] +
                        [strip_html(l.get("content")) + " " + l.get("text", "") for l in j.get("lists", [])])
        yield Job("lever", slug, j.get("text", ""), j.get("hostedUrl", ""), emp_type=cat.get("commitment") or "",
                  location=" / ".join(filter(None, locs)), description=desc,
                  remote_flag=_workplace(j.get("workplaceType")),
                  salary_currency=sr.get("currency", "") or "",
                  salary_text=(fmt_pay(sr.get("min"), sr.get("max"), interval_word(sr.get("interval"))) if sr and (sr.get("currency") or "USD") == "USD"
                               else extract_salary(j.get("salaryDescriptionPlain") or "")[0] or ""),
                  posted=str(j.get("createdAt", "")))


def fetch_lever(slug):    yield from _lever(slug, "api.lever.co")
def fetch_lever_eu(slug): yield from _lever(slug, "api.eu.lever.co")


def fetch_ashby(slug):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
    for j in (d or {}).get("jobs", []):
        if j.get("isListed") is False:
            continue
        comp = j.get("compensation") or {}
        cur, sal = "", ""
        for c in comp.get("summaryComponents", []) or []:
            if (c.get("compensationType") or "Salary") in ("Salary", "Hourly") and c.get("minValue"):
                cur = c.get("currencyCode") or cur
                if cur == "USD":
                    sal = fmt_pay(c.get("minValue"), c.get("maxValue"), interval_word(c.get("interval") or ""))
        if not sal and comp.get("compensationTierSummary"):
            sal = extract_salary(comp["compensationTierSummary"])[0] or ""
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations", []) or []]
        yield Job("ashby", slug, j.get("title", ""), j.get("jobUrl", ""), emp_type=j.get("employmentType") or "",
                  location=" / ".join(filter(None, locs)),
                  description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
                  remote_flag=_workplace(j.get("workplaceType"), j.get("isRemote")), salary_currency=cur,
                  salary_text=sal, posted=j.get("publishedAt", ""))


def fetch_workable(slug):
    d = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", params={"details": "true"})
    for j in (d or {}).get("jobs", []):
        loc = ", ".join(filter(None, [j.get("city"), j.get("state"), j.get("country")]))
        yield Job("workable", slug, j.get("title", ""), j.get("url") or j.get("shortlink", ""), emp_type=str(j.get("employment_type") or j.get("type") or ""),
                  location=loc, description=strip_html(j.get("description")),
                  remote_flag=j.get("telecommuting"), posted=j.get("published_on", ""))


def fetch_smartrecruiters(slug):
    offset = 0
    while True:
        d = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                     params={"limit": 100, "offset": offset})
        items = (d or {}).get("content", [])
        for j in items:
            loc = j.get("location") or {}
            remote = loc.get("remote")
            desc = ""
            if remote:  # only pull full text for remote ones (saves requests)
                det = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{j['id']}") or {}
                secs = (det.get("jobAd") or {}).get("sections") or {}
                desc = " ".join(strip_html((v or {}).get("text")) for v in secs.values())
            yield Job("smartrecruiters", slug, j.get("name", ""),
                      f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}", emp_type=(j.get("typeOfEmployment") or {}).get("label", ""),
                      location=("Remote, " if remote else "") + ", ".join(filter(None, [loc.get("city"), country_name(loc.get("country"))])),
                      description=desc, remote_flag=remote, posted=j.get("releasedDate", ""))
        if len(items) < 100:
            break
        offset += 100


def fetch_recruitee(slug):
    d = get_json(f"https://{slug}.recruitee.com/api/offers/")
    for j in (d or {}).get("offers", []):
        sal = j.get("salary") or {}
        yield Job("recruitee", slug, j.get("title", ""), j.get("careers_url", ""), emp_type=j.get("employment_type_code") or "",
                  location=", ".join(filter(None, [("Remote" if j.get("remote") else ""), j.get("city") or "",
                                                   j.get("country") or country_name(j.get("country_code"))])) or j.get("location", ""),
                  description=strip_html((j.get("description") or "") + " " + (j.get("requirements") or "")),
                  remote_flag=j.get("remote"), salary_currency=(sal.get("currency") or "") if isinstance(sal, dict) else "",
                  posted=j.get("published_at", ""))


ATS_FETCHERS = {
    "greenhouse": fetch_greenhouse, "lever": fetch_lever, "lever_eu": fetch_lever_eu,
    "ashby": fetch_ashby, "workable": fetch_workable,
    "smartrecruiters": fetch_smartrecruiters, "recruitee": fetch_recruitee,
}

# ---------------------------------------------------------------------------
# 3. AGGREGATORS + HN
# ---------------------------------------------------------------------------
def _unique(seq, key):
    seen = set()
    for x in seq:
        k = key(x)
        if k and k not in seen:
            seen.add(k)
            yield x


def fetch_remotive():
    feeds = [get_json("https://remotive.com/api/remote-jobs")] + [
        get_json("https://remotive.com/api/remote-jobs", params={"category": c})
        for c in ("software-dev", "data", "devops", "ai-ml", "qa")]
    for j in _unique((j for d in feeds for j in (d or {}).get("jobs", [])), lambda j: j.get("url")):
        yield Job("remotive", j.get("company_name", ""), j.get("title", ""), j.get("url", ""), emp_type=j.get("job_type") or "",
                  location=j.get("candidate_required_location", ""), description=strip_html(j.get("description")),
                  remote_flag=True, salary_text=extract_salary("salary " + (j.get("salary") or ""))[0] or "",
                  posted=j.get("publication_date", ""))


def fetch_remoteok():
    d = get_json("https://remoteok.com/api")
    for j in (d or [])[1:]:
        sal = fmt_pay(j.get("salary_min"), j.get("salary_max"), "yr") if j.get("salary_min") else ""
        yield Job("remoteok", j.get("company", ""), j.get("position", ""), j.get("url", ""), emp_type=" ".join(j.get("tags") or []),
                  location=j.get("location", ""), description=strip_html(j.get("description")),
                  remote_flag=True, salary_currency="USD" if sal else "", salary_text=sal, posted=j.get("date", ""))


def fetch_himalayas(max_pages=200):
    for p in range(max_pages):
        d = get_json("https://himalayas.app/jobs/api", params={"limit": 20, "offset": p * 20})
        jobs = (d or {}).get("jobs", [])
        if not jobs:
            break
        for j in jobs:
            yield Job("himalayas", j.get("companyName", ""), j.get("title", ""),
                      j.get("applicationLink") or j.get("guid", ""), emp_type=j.get("employmentType") or "",
                      location=", ".join(j.get("locationRestrictions") or []) or "Worldwide",
                      description=strip_html(j.get("description")), remote_flag=True,
                      salary_currency=j.get("currency") or "",
                      salary_text=fmt_pay(j.get("minSalary"), j.get("maxSalary")) if j.get("minSalary") and (j.get("currency") or "USD") == "USD" else "",
                      posted=str(j.get("pubDate", "")))
        time.sleep(1)


def fetch_jobicy():
    feeds = [get_json("https://jobicy.com/api/v2/remote-jobs", params={"count": 100})] + [
        get_json("https://jobicy.com/api/v2/remote-jobs", params={"count": 100, "industry": i})
        for i in ("dev", "engineering", "data-science", "technical-support")]
    for j in _unique((j for d in feeds for j in (d or {}).get("jobs", [])), lambda j: j.get("url")):
        yield Job("jobicy", j.get("companyName", ""), j.get("jobTitle", ""), j.get("url", ""), emp_type=" ".join(j.get("jobType") or []) if isinstance(j.get("jobType"), list) else str(j.get("jobType") or ""),
                  location=j.get("jobGeo", ""), description=strip_html(j.get("jobDescription")),
                  remote_flag=True, salary_currency=j.get("salaryCurrency") or "",
                  salary_text=fmt_pay(j.get("annualSalaryMin"), j.get("annualSalaryMax"), "yr") if j.get("annualSalaryMin") and (j.get("salaryCurrency") or "USD") == "USD" else "",
                  posted=j.get("pubDate", ""))


def fetch_wwr():
    import xml.etree.ElementTree as ET
    feeds = ["remote-jobs", "categories/remote-programming-jobs", "categories/remote-back-end-programming-jobs",
             "categories/remote-front-end-programming-jobs", "categories/remote-full-stack-programming-jobs",
             "categories/remote-devops-sysadmin-jobs"]
    seen = set()
    for f in feeds:
        try:
            r = session.get(f"https://weworkremotely.com/{f}.rss", timeout=TIMEOUT)
            root = ET.fromstring(r.content)
        except Exception:
            continue
        for it in root.iter("item"):
            link = it.findtext("link", "")
            if not link or link in seen:
                continue
            seen.add(link)
            t = it.findtext("title", "")
            company, _, title = t.partition(":")
            yield Job("weworkremotely", company.strip(), title.strip(), link, emp_type=it.findtext("type", "") or "",
                      location=it.findtext("region", ""), description=strip_html(it.findtext("description")),
                      remote_flag=True, posted=it.findtext("pubDate", ""))


def fetch_hn_whos_hiring():
    s = get_json("https://hn.algolia.com/api/v1/search_by_date",
                 params={"tags": "story,author_whoishiring", "query": "Who is hiring"})
    hits = [h for h in (s or {}).get("hits", []) if "who is hiring" in h.get("title", "").lower()]
    if not hits:
        return
    item = get_json(f"https://hn.algolia.com/api/v1/items/{hits[0]['objectID']}")
    for c in (item or {}).get("children", []):
        text = strip_html(c.get("text"))
        if not text or "remote" not in text.lower():
            continue
        first = text.split("|")
        yield Job("hn", first[0].strip()[:80], " | ".join(x.strip() for x in first[1:3])[:150],
                  f"https://news.ycombinator.com/item?id={c.get('id')}",
                  location=" | ".join(first[1:4]), description=text, posted=c.get("created_at", ""))


AGGREGATORS = [fetch_remotive, fetch_remoteok, fetch_himalayas, fetch_jobicy, fetch_wwr, fetch_hn_whos_hiring]

# ---------------------------------------------------------------------------
# 4. CLASSIFICATION
# ---------------------------------------------------------------------------
GEO_OPEN = [  # used on the location field and title
    r"\bworld\s?wide\b", r"\banywhere\b", r"\bglobal(ly)?\b", r"\bany (time ?zone|country|location)\b",
    r"\binternational\b", r"\bremote\s*[-–(,/]?\s*(world|earth)\b",
]
GEO_OPEN_BODY = [  # stronger phrases needed inside a description ("global company" is not enough)
    r"\bwork(ing)? from anywhere\b", r"\banywhere in the world\b", r"\bremote[- ]worldwide\b",
    r"\bworldwide remote\b", r"\bfrom any country\b", r"\bany time ?zone\b", r"\bregardless of (your )?location\b",
    r"\bhir(e|ing) (talent |people |engineers )?(globally|worldwide|internationally|anywhere)\b",
    r"\bopen to (candidates|applicants) (worldwide|globally|from anywhere)\b", r"\b100% remote,? (worldwide|global)\b",
]
GEO_REGION = [r"\bapac\b", r"\basia\b", r"\bindia\b", r"\bist\b", r"utc ?\+ ?5:?30", r"gmt ?\+ ?5:?30",
              r"\bsouth asia\b", r"\basia[- ]pacific\b",
              r"\b(bengaluru|bangalore|hyderabad|pune|mumbai|delhi|new delhi|ncr|chennai|gurgaon|gurugram|noida|kolkata|"
              r"ahmedabad|jaipur|kochi|cochin|coimbatore|indore|chandigarh|mohali|thiruvananthapuram|trivandrum|mysuru|mysore|"
              r"nagpur|lucknow|bhubaneswar|visakhapatnam|vizag|vadodara|surat|goa|gandhinagar|navi mumbai|thane|madurai|"
              r"vijayawada|nashik|bhopal|dehradun|kanpur|ludhiana|mangaluru|mangalore|hubli|guwahati|ranchi|patna|raipur)\b"]
GEO_REGION_BODY = [r"\bapac\b", r"\basia[- ]pacific\b", r"utc ?\+ ?5:?30", r"gmt ?\+ ?5:?30",
                   r"\b(based|located|reside|residing|candidates) in india\b", r"\bindia[- ]based\b",
                   r"\b(including|such as|e\.g\.,?) [^.]{0,40}\bindia\b", r"\bist (hours|time ?zone)\b"]
COUNTRIES = [r"\b(united states|usa|canada|mexico|brazil|argentina|colombia|chile|peru|united kingdom|uk|ireland|germany|"
             r"france|spain|portugal|italy|netherlands|belgium|poland|romania|ukraine|sweden|norway|denmark|finland|"
             r"switzerland|austria|czech|hungary|greece|turkey|israel|uae|saudi|egypt|nigeria|kenya|south africa|"
             r"singapore|japan|korea|china|hong kong|taiwan|philippines|vietnam|indonesia|malaysia|thailand|"
             r"australia|new zealand|pakistan|bangladesh|sri lanka|estonia|latvia|lithuania|serbia|croatia|bulgaria)\b"]
GEO_BLOCK = [
    r"\b(us|u\.s\.|usa|united states|north america|canada|uk|europe|eu|latam|latin america)[- ]?(only|based)\b",
    r"\bonly (open to|hiring in|accepting) (candidates|applicants)?\s*(in|from)? ?(the )?(us|u\.s\.|usa|united states|canada|uk|eu|europe)",
    r"\bmust (be|reside|live|be located)\b[^.]{0,40}\b(us|u\.s\.|usa|united states|canada|uk|eu|europe)\b",
    r"\b(authorized|authorization|eligible) to work in the (us|u\.s\.|united states|uk|eu)\b",
    r"\bremote\s*[-–(,]\s*(us|usa|u\.s\.|united states|canada|uk|germany|france|spain|brazil|mexico)\)?\b",
    r"\b(est|pst|cst|mst|et|pt) (hours|business hours|time ?zone)\b.*\brequired\b",
    r"\bsecurity clearance\b", r"\bus citizen", r"\bgreen card\b", r"\bw-?2\b",
]
PAY_USD = [r"\$\s?\d", r"\busd\b", r"\bus\$", r"\bpaid in (usd|us dollars|dollars)\b"]
PAY_CONTRACT = [r"\bcontractor\b", r"\bindependent contract", r"\bdeel\b", r"\boyster\b", r"\bremote\.com\b",
                r"\bemployer of record\b", r"\beor\b", r"\bpapaya global\b", r"\brippling\b", r"\bvelocity global\b",
                r"\bglobalization partners\b", r"\bmultiplier\b"]
PAY_INR = [r"₹", r"\binr\b", r"\blpa\b", r"\blakhs?\b", r"\bctc\b", r"\bper annum\b.*\b(lakh|inr)"]
INDIA_ENTITY = [r"\bprivate limited\b", r"\bpvt\.? ltd\b", r"\bindia office\b"]


# --- salary extraction -------------------------------------------------------
# Tuned on real postings from Greenhouse, Lever, Ashby, Remotive, RemoteOK, Jobicy, WWR, HN and Himalayas.
_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?([kK])?"
_CUR = r"(?:US\s?\$|USD\s?\$?|(?<![A-Za-z])\$)"          # "$", "US$", "USD" - but not "CA$", "A$", "NZ$"
_DASH = r"\s*(?:-|–|—|to|and)\s*"
_NOT_OTHER = r"(?![\dkK])(?![.,]\d)(?!\s?[mMbB](?:n|illion)?\b)(?!\s*\+?\s*(?:CAD|AUD|EUR|GBP|NZD|SGD|CHF|INR)\b)"
_PERIOD = r"(?:\s*(?:/|per|an|a)\s*(?P<per>year|yr|annum|hour|hr|month|mo|week|wk)\b|\s+(?P<per2>annually|yearly|hourly|monthly))?"
SAL_RANGE = re.compile(_CUR + r"\s?" + _NUM + _DASH + _CUR + r"?\s?" + _NUM + _NOT_OTHER + r"(?:\s?USD)?" + _PERIOD)
SAL_RANGE_SUFFIX = re.compile(_NUM + _DASH + _NUM + r"\s?(?:USD|US\$)" + _PERIOD)
SAL_SINGLE = re.compile(_CUR + r"\s?" + _NUM + _NOT_OTHER + r"(?![\d,])(?:\s?USD)?" + _PERIOD)
PAY_WORDS = re.compile(r"salary|compensation|\bpay\b|pay range|base|\bote\b|on-target|hiring range|\brate\b|per year|per hour|"
                       r"annual|wage|earn|package|ctc|\brange\b", re.I)
# words that, right next to an amount, mean it is not pay ("$781M in funding", "$500 home office setup")
NOT_PAY = re.compile(r"raised|funding|series [a-e]\b|valuation|revenue|\barr\b|investor|stipend|allowance|budget|reimburs|"
                     r"bonus|grant|credit|gift|donat|million|billion|customers|spend|learning|wellness|coworking|"
                     r"home office|office setup|set ?up|internet|phone|401|insurance|referral|per task|per article|"
                     r"per word|words|commission|guaranteed minimum|transaction|volume|assets|contract value|deal|lifetime|coverage|"
                     r"\bhra\b|match|per employee|in annualized|annualized spend", re.I)
# a non-pay word that leads straight into the amount: "raised $50M", "stipend of $500", "budget of up to $1,000"
NOT_PAY_BEFORE = re.compile(r"(raised|valued at|valuation of|worth|revenue of|(funding|stipend|allowance|budget|bonus|credit|"
                            r"grant|gift|referral|reimbursement)( of)?( up to)?)\s*\(?\s*$", re.I)
US_RANGE = re.compile(r"united states|\bu\.?s\.?\b(?:-based| based| only| candidates| employees| locations?| base)|california|"
                      r"new york|colorado|washington|nyc|san francisco|bay area|seattle|los angeles|zone [1-3a-c]\b|"
                      r"geographic|us pay|u\.s\. pay|(?:in|for) the (?:us|u\.s\.)\b", re.I)


def _amt(num: str, k: str | None) -> float:
    v = float(num.replace(",", ""))
    return v * 1000 if k else v


def _period(m) -> str:
    p = (m.group("per") or m.group("per2") or "").lower()
    if not p:
        return ""
    if p.startswith("h"):
        return "hr"
    if p.startswith("mo"):
        return "month"
    if p.startswith("w"):
        return "week"
    return "yr"


def _fmt(v: float) -> str:
    if v >= 1000:
        k = v / 1000
        return f"${k:.0f}k" if k >= 10 or k == int(k) else f"${k:.1f}k"
    return f"${v:g}"


def fmt_pay(lo, hi=None, per: str = "") -> str:
    """Uniform salary text from structured numbers: fmt_pay(135000, 165000) -> '$135k–$165k/yr'."""
    try:
        lo = float(lo or 0); hi = float(hi or 0)
    except (TypeError, ValueError):
        return ""
    if lo <= 0 and hi <= 0:
        return ""
    if lo <= 0 or hi <= 0:
        lo = hi = max(lo, hi)
    lo, hi = min(lo, hi), max(lo, hi)
    per = per or ("hr" if hi < 500 else "month" if hi < 20000 else "yr")
    floor, ceil = {"hr": (8, 500), "week": (200, 10000), "month": (800, 60000), "yr": (12000, 1500000)}.get(per, (1, 1e9))
    if not (floor <= lo and hi <= ceil):      # placeholders like "$1-$2" or numbers in the wrong unit
        return ""
    return (_fmt(lo) if lo == hi else f"{_fmt(lo)}–{_fmt(hi)}") + f"/{per}"


def interval_word(s: str) -> str:
    s = (s or "").lower()
    return "hr" if "hour" in s else "month" if "month" in s else "week" if "week" in s else "yr" if s else ""


def _tidy(text: str) -> str:
    if "\u00e2\u0080" in text or "\u00e2" in text:                 # UTF-8 read as Latin-1 ("â" for "–")
        try:
            text = text.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            text = text.replace("\u00e2\u0080\u0093", "–").replace("\u00e2\u0080\u0094", "—").replace(" \u00e2 ", " – ")
    text = re.sub(r"(\d),\s(\d{3})\b", r"\1,\2", text)        # "$ 116, 994" -> "$ 116,994"
    return re.sub(r"\$\s+(?=\d)", "$", text)


def extract_salary(text: str):
    """Best USD pay figure in a description -> (text like '$120k–$160k/yr', is_us_range) or (None, False)."""
    if not text:
        return None, False
    text = _tidy(text)
    cands = []
    for rx, kind in ((SAL_RANGE, "range"), (SAL_RANGE_SUFFIX, "range"), (SAL_SINGLE, "single")):
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 90): m.start()]
            # an amount right next to a non-pay word is not pay ("raised $50M", "$500 home office setup")
            after = text[m.end(): m.end() + 22].split("$")[0]     # stop at the next amount
            if NOT_PAY_BEFORE.search(text[max(0, m.start() - 40): m.start()]) or NOT_PAY.search(after):
                continue
            g = m.groups()
            if kind == "range":
                lo, hi = _amt(g[0], g[1]), _amt(g[2], g[3] or g[1])
                if g[1] and not g[3] and hi < 1000:      # "$120k-160" -> 160k
                    hi *= 1000
            else:
                lo = hi = _amt(g[0], g[1])
            per = _period(m)
            explicit = bool(per)
            if not per:
                per = "hr" if hi < 500 else "month" if hi < 20000 else "yr"
            ok_size = {"hr": (8, 500), "week": (200, 10000), "month": (800, 60000), "yr": (12000, 1500000)}[per]
            if not (ok_size[0] <= lo <= hi <= ok_size[1] and hi <= lo * 4):
                continue
            paywords = PAY_WORDS.search(before + text[m.end(): m.end() + 30])
            if kind == "single":
                # a lone amount needs pay words close by and no benefit words in between ("up to $4,000 lifetime")
                near_before = text[max(0, m.start() - 45): m.start()]
                pw = [x.end() for x in PAY_WORDS.finditer(near_before)]
                npw = [x.end() for x in NOT_PAY.finditer(near_before)]
                if not (explicit or pw) or (npw and (not pw or npw[-1] > pw[-1])):
                    continue
            if kind == "range" and not (paywords or explicit or (g[1] or lo >= 20000)):
                continue
            txt = (_fmt(lo) if lo == hi else f"{_fmt(lo)}–{_fmt(hi)}") + f"/{per}"
            ctx = text[max(0, m.start() - 220): m.end() + 60]
            cands.append((0 if kind == "range" else 1, m.start(), txt, bool(US_RANGE.search(ctx))))
    if not cands:
        return None, False
    cands.sort()
    best = cands[0]
    return best[2], best[3]


def _any(pats, text):
    return [p for p in pats if re.search(p, text, flags=re.I)]


AI_TITLE = re.compile(r"(?<![a-z])(ai|ml|llms?|genai|gen ai|machine learning|applied ai|deep learning|nlp|agents?|agentic|"
                      r"generative|prompt|rag|mlops|inference|computer vision|foundation models?)(?![a-z])", re.I)
AI_BODY = re.compile(r"(?<![a-z])(llms?|large language models?|ai agents?|agentic|rag|retrieval[- ]augmented|fine[- ]tun\w*|"
                     r"embeddings?|vector (db|database|search)|langchain|llamaindex|openai|anthropic|claude|gpt-?\d?|prompt engineering|"
                     r"evals?|inference|genai|generative ai)(?![a-z])", re.I)


def job_type(job: Job) -> str:
    """Full-time / Part-time / Contract / Internship / Not stated, from the source's field, then the title, then the text."""
    def norm(s):
        s = (s or "").lower()
        if re.search(r"intern", s): return "Internship"
        if re.search(r"contract|freelanc|temporary|\btemp\b|c2c|1099|consult", s): return "Contract"
        if re.search(r"part[-_ ]?time|parttime", s): return "Part-time"
        if re.search(r"full[-_ ]?time|fulltime|permanent", s): return "Full-time"
        return ""
    t = norm(job.title) or norm(job.emp_type)      # "Software Engineer Intern" beats a site's default "Full-Time"
    if t:
        return t
    body = (job.description or "")[:4000].lower()
    if re.search(r"\b(this is a|as a|hired as an?|engagement as an?|position is an?) ?(independent )?(contract|contractor|freelance)", body) \
            or re.search(r"\b(contract|freelance) (role|position|engagement|basis)\b", body):
        return "Contract"
    if re.search(r"\bpart[- ]time (role|position|basis)\b|\b\d{1,2}[-–]\d{1,2} hours (per|a) week\b", body):
        return "Part-time"
    if re.search(r"\bfull[- ]time\b", body):
        return "Full-time"
    return "Not stated"


# --- places that limit a remote role to somewhere other than India -----------------------------------
_COUNTRY_NAMES = """afghanistan albania algeria andorra angola antigua argentina armenia australia austria azerbaijan bahamas
bahrain belarus belgium belize benin bhutan bolivia bosnia botswana brazil brunei bulgaria burkina burundi cambodia cameroon
canada cape verde chad chile china colombia comoros congo costa rica croatia cuba cyprus czechia czech republic denmark
djibouti dominica dominican republic ecuador egypt el salvador estonia eswatini ethiopia fiji finland france gabon gambia
georgia germany ghana greece grenada guatemala guinea guyana haiti honduras hong kong hungary iceland indonesia iran iraq
ireland israel italy ivory coast jamaica japan jordan kazakhstan kenya kosovo kuwait kyrgyzstan laos latvia lebanon lesotho
liberia libya liechtenstein lithuania luxembourg macau madagascar malawi malaysia maldives mali malta mauritania mauritius
mexico moldova monaco mongolia montenegro morocco mozambique myanmar namibia nepal netherlands new zealand nicaragua niger
nigeria north macedonia norway oman pakistan panama papua paraguay peru philippines poland portugal puerto rico qatar romania
russia rwanda saudi arabia senegal serbia seychelles sierra leone singapore slovakia slovenia somalia south africa south korea
korea spain sri lanka sudan suriname sweden switzerland syria taiwan tajikistan tanzania thailand togo trinidad tunisia turkey
turkiye turkmenistan uganda ukraine united arab emirates uae united kingdom uk england scotland wales uruguay uzbekistan
venezuela vietnam yemen zambia zimbabwe barbados bermuda cayman curacao curaçao aruba türkiye réunion guam greenland
faroe samoa tonga vanuatu palau micronesia kiribati nauru tuvalu timor eritrea gibraltar palestine martinique guadeloupe
anguilla montserrat"""
_MULTI = [n for n in ("cape verde|costa rica|czech republic|dominican republic|el salvador|hong kong|ivory coast|new zealand|"
          "north macedonia|papua|puerto rico|saudi arabia|sierra leone|south africa|south korea|sri lanka|united arab emirates|"
          "united kingdom|south sudan|central african republic|equatorial guinea|san marino|isle of man|"
          "virgin islands|new caledonia|french polynesia|solomon islands|marshall islands|saint lucia|saint kitts|"
          "st\\. lucia|st\\. kitts|sao tome|são tomé|cote d.ivoire|côte d.ivoire").split("|")]
_SINGLE = [w for w in _COUNTRY_NAMES.split() if not any(w in m.split() for m in _MULTI)]
OTHER_COUNTRY = re.compile(r"\b(" + "|".join(sorted(_MULTI + _SINGLE, key=len, reverse=True)) + r")\b")
US_PLACE = re.compile(
    r"(?<![a-z])(united states|usa|u\.s\.a?\.?|us|america|americas|amer|north america|nyc|new york|san francisco|sf bay|bay area|"
    r"seattle|austin|boston|chicago|los angeles|denver|atlanta|miami|dallas|houston|portland|philadelphia|washington,? d\.?c|"
    r"west coast|east coast|pacific time|eastern time|central time|alabama|alaska|arizona|arkansas|california|colorado|"
    r"connecticut|delaware|florida|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
    r"michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|north carolina|"
    r"north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|"
    r"virginia|washington|west virginia|wisconsin|wyoming)(?![a-z])")
US_STATE_CODE = re.compile(r",\s*(A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[DLNA]|K[SY]|LA|M[EDAINSOT]|N[EVHJMYCD]|O[HKR]|PA|RI|S[CD]|"
                           r"T[NX]|UT|V[TA]|W[AVIY])\b")
OTHER_REGION = re.compile(r"\b(europe|european union|eu|emea|eea|cet|cest|gmt\+?[0-2]?\b|uk|latam|latin america|south america|"
                          r"central america|caribbean|nordics?|dach|benelux|baltics?|middle east|mena|africa|oceania|anz|"
                          r"london|berlin|paris|amsterdam|dublin|madrid|barcelona|lisbon|warsaw|munich|stockholm|zurich|"
                          r"toronto|vancouver|montreal|sydney|melbourne|tokyo|seoul|tel aviv|s[aã]o paulo|mexico city|"
                          r"buenos aires|bogot[aá]|cape town|lagos|nairobi|dubai)\b")
# words in a description that keep a role to one country even when its location says "anywhere"
BODY_LIMIT = [
    r"\b(must|need to|required to|should) (be |currently )?(reside|live|be based|be located|be authorized|have (the )?(legal )?right)\b[^.]{0,60}\b(us|u\.s\.|usa|united states|canada|uk|united kingdom|europe|eu|e\.u\.)\b",
    r"\b(authorized|authorization|eligible|eligibility) to work in the (us|u\.s\.|united states|uk|united kingdom|eu)\b",
    r"\b(us|u\.s\.) (citizens?|persons?|citizenship)\b", r"\bsecurity clearance\b", r"\bfedramp\b", r"\bitar\b",
    r"\bgreen card\b", r"\bw-?2 (employees?|only|position)\b",
    r"\b(open|available) (only )?to (candidates|applicants|residents) (in|of|located in|based in) (the )?(us|u\.s\.|united states|canada|uk|europe|eu|latam|latin america)\b",
    r"\b(us|u\.s\.|usa|united states|canada|uk|eu|europe|emea|latam|north america)[- ]?(only|based)\b",
    r"\bremote\s*[-–(,:]\s*(us|usa|u\.s\.|united states|canada|uk|europe|emea|latam)\b",
    r"\bwithin the (us|u\.s\.|united states|uk|eu)\b",
]


GENERIC_LOC = re.compile(r"\b(remote|remotely|fully|100%|work from home|wfh|home[- ]?based|home|flexible|distributed|virtual|"
                         r"telecommute|telework|anywhere|any|location|locations|multiple|various|job|position|opportunity|"
                         r"based|first|friendly|or|and|only|n/?a|tbd|global|worldwide|world|the|in|of|from|team|office|"
                         r"time ?zones?|utc|gmt|[+-]?\d+)\b", re.I)


def where_limited(loc_raw: str, loose: bool = True) -> str | None:
    """If a location names somewhere other than India/APAC (a country, region, US state or city), say where.
    Anything left once generic words ("Remote", "Flexible", "Home-based") are removed is taken as a place,
    so office cities nobody listed ("Milan", "Groningen") still count."""
    loc = loc_raw.lower()
    for rx in (US_PLACE, OTHER_REGION, OTHER_COUNTRY):
        m = rx.search(loc)
        if m:
            return m.group(1)
    m = US_STATE_CODE.search(loc_raw)
    if m:
        return m.group(1)
    if not loose:
        return None
    rest = re.sub(r"[^\w\s]", " ", GENERIC_LOC.sub(" ", loc_raw))
    rest = re.sub(r"\s+", " ", rest).strip()
    return rest if len(rest) >= 3 else None


GEO_STRONG = re.compile(r"\b(world\s?wide|global(ly)?|anywhere in the world|any country|earth)\b", re.I)
US_SIGNALS = [r"\b401\(?k\)?", r"\bmedical,? dental,? (and|&) vision\b", r"\bw-?2\b", r"\bus (time ?zones?|hours|holidays)\b",
              r"\b(est|edt|pst|pdt|cst|et|pt|ct|mt)\b[^.]{0,20}\b(hours|time ?zone|overlap)\b", r"\bhsa\b|\bfsa\b",
              r"\bstate of residence\b", r"\b(eligible|hire|hiring|employ) (in|from) (all|the following|these) (50 )?states\b",
              r"\bcolorado|california|new york city|washington state\b[^.]{0,40}\b(pay|salary|range)\b",
              r"\b(pay|salary) (range|transparency)\b[^.]{0,80}\b(us|u\.s\.|united states)\b"]
LOCATION_LINE = re.compile(r"\b(?:locations?|based in|office)\s*:\s*([^\n.|]{2,120})", re.I)


AGGREGATOR_SOURCES = {"weworkremotely", "remotive", "remoteok", "himalayas", "jobicy", "hn"}


def classify(job: Job) -> Job:
    loc = (job.location or "").lower()
    head = loc + " " + job.title.lower()
    body = (job.description or "")[:20000].lower()
    full = head + " " + body
    r = []
    score = 0

    is_remote = job.remote_flag is True or "remote" in head or bool(_any(GEO_OPEN, loc)) or job.source in {
        "remotive", "remoteok", "himalayas", "jobicy", "weworkremotely"} or (
        job.remote_flag is None and re.search(r"\b(this (is a|role is|position is)( fully)? remote|fully remote|100% remote|"
                                              r"remote[- ](first|friendly) (company|team|role)|work remotely from)\b", body[:4000]))
    if job.remote_flag is False or re.search(r"\bhybrid\b|\bon-?site\b|in[- ]office", head):
        is_remote = False
    if not is_remote:
        job.geo, job.pay, job.score, job.reasons = "onsite", "", -10, ["not remote"]
        return job

    open_hits = _any(GEO_OPEN_BODY, body)
    region_hits = _any(GEO_REGION_BODY, body)
    body_limit = _any(BODY_LIMIT, body)
    # Hacker News has no location field: its "location" is the header line, which also holds the title
    where_text = job.location if job.source != "hn" else re.sub(r"https?://\S+", "", job.location)
    limited = where_limited(where_text)
    title_limited = None
    if job.source != "hn":
        # a place named in the title's brackets or after its last dash: "Junior Software Engineer (Argentina)"
        bits = re.findall(r"\(([^)]*)\)", job.title) + re.findall(r"[-–|]\s*([^-–|()]+)$", job.title)
        for b in bits:
            if not _any(GEO_OPEN, b.lower()) and not _any(GEO_REGION, b.lower()):
                title_limited = where_limited(b, loose=False) or title_limited

    # a "Location: San Francisco, CA" line inside the description (common on We Work Remotely re-posts)
    body_place = None
    for m in LOCATION_LINE.finditer(job.description or ""):
        frag = m.group(1)
        if not GEO_STRONG.search(frag) and not _any(GEO_REGION, frag.lower()):
            body_place = where_limited(frag) or body_place
            if body_place:
                break
    us_signals = sum(1 for rx in US_SIGNALS if re.search(rx, body))
    # Greenhouse publishes pay ranges where US pay-transparency laws require them: a US hire in practice
    gh_us_pay = job.source == "greenhouse" and job.salary_currency.upper() == "USD" and bool(job.salary_text) \
        and not GEO_STRONG.search(loc)
    strong_open = bool(GEO_STRONG.search(loc))

    if title_limited and not _any(GEO_REGION, loc):
        job.geo, score = "blocked", score - 6; r.append(f"title limits it to {title_limited}")
    elif _any(GEO_REGION, loc):
        job.geo, score = "region-ok", score + 3; r.append("location names APAC/India")
    elif limited and not strong_open:
        # "Any location, United States" / "Anywhere in the US": the place qualifies the open word
        job.geo, score = "blocked", score - 6; r.append(f"location limited to {limited}")
    elif _any(GEO_OPEN, loc) and (body_limit or body_place):
        job.geo, score = "likely-blocked", score - 3
        r.append("location says worldwide but the text limits it: " + (f"lists {body_place}" if body_place else "eligibility"))
    elif _any(GEO_OPEN, loc):
        job.geo = "worldwide"
        if job.source in AGGREGATOR_SOURCES and not (open_hits or region_hits):
            # job boards apply "Anywhere in the World" loosely; without the employer saying so, rank it lower
            score += 2; r.append(f"{job.source} lists it as anywhere; the posting doesn't confirm")
        else:
            score += 4; r.append("location says worldwide/anywhere")
    elif _any(GEO_REGION, job.title.lower()):
        job.geo, score = "region-ok", score + 3; r.append("title names APAC/India")
    elif body_limit or body_place:
        job.geo, score = "likely-blocked", score - 3
        r.append("text limits who can apply" + (f" ({body_place})" if body_place else ""))
    elif us_signals + int(gh_us_pay) >= 2 or (gh_us_pay and not (open_hits or region_hits)):
        job.geo, score = "likely-blocked", score - 3; r.append("US pay-transparency range / US-only benefits")
    elif us_signals >= 2:
        job.geo, score = "likely-blocked", score - 3; r.append("US-only benefits/hours in text")
    elif open_hits or region_hits:
        job.geo, score = "body-ok", score + 2; r.append("description says worldwide/APAC/India")
    else:
        job.geo, score = "unclear", score - 1; r.append("remote, region not stated")

    # pay
    usd_struct = job.salary_currency.upper() == "USD"
    other_cur = job.salary_currency.upper() not in ("", "USD", "INR")
    inr = _any(PAY_INR, full) or job.salary_currency.upper() == "INR"
    sal, us_range = extract_salary(job.description or "")
    if sal and not job.salary_text.strip(" -"):
        job.salary_text = sal
    usd_text = bool(sal) or bool(re.search(r"\bpaid in (usd|us dollars)\b", body)) or "$" in job.salary_text
    contract = _any(PAY_CONTRACT, body)
    if inr:
        job.pay, score = "INR", score - 4; r.append("INR/LPA/CTC mentioned")
    elif other_cur:
        job.pay, score = "non-USD", score - 2; r.append(f"pay listed in {job.salary_currency.upper()}")
    elif usd_struct and us_range:
        job.pay, score = "USD", score + 2; r.append("USD pay range given for US locations (may differ for India)")
    elif usd_struct:
        job.pay, score = "USD", score + 3; r.append("structured USD comp")
    elif usd_text and us_range:
        job.pay, score = "USD-likely", score + 1; r.append("USD pay range given for US locations (may differ for India)")
    elif usd_text and contract:
        job.pay, score = "USD-likely", score + 3; r.append("USD pay in posting + contractor/EOR")
    elif usd_text:
        job.pay, score = "USD-likely", score + 2; r.append("USD pay in posting")
    elif contract:
        job.pay, score = "contractor/EOR", score + 2; r.append("contractor/EOR (often USD)")
    else:
        job.pay = "unknown"
    india_based = job.geo == "region-ok" and bool(re.search(r"\bindia\b|" + GEO_REGION[-1][2:-2], loc)) \
        and not re.search(r"\bapac\b|asia|worldwide|global", loc)
    if india_based and job.pay in ("unknown", ""):
        score -= 3; r.append("India-based role with no USD pay shown (usually INR)")
    if _any(INDIA_ENTITY, full) and job.pay != "USD":
        score -= 1; r.append("India entity/hybrid signal (maybe INR)")

    # preference: AI engineering first, then roles building AI products
    if AI_TITLE.search(job.title):
        score += 2; r.append("AI engineering role")
    elif len({m.group(1).lower() for m in AI_BODY.finditer(body)}) >= 3:
        score += 1; r.append("works on AI/LLM products")

    job.emp_type = job_type(job)
    job.score, job.reasons = score, r
    return job

# ---------------------------------------------------------------------------
# 5. STORAGE + RUN
# ---------------------------------------------------------------------------
def db():
    con = sqlite3.connect(DB_FILE)
    con.execute("""CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, first_seen REAL, last_seen REAL,
                   source TEXT, company TEXT, title TEXT, url TEXT, location TEXT, geo TEXT, pay TEXT,
                   score INT, reasons TEXT, salary TEXT)""")
    return con


DEFAULT_EXCLUDE = ("manager,director,head of,vp,vice president,chief,cto,cio,ciso,svp,evp,"
                   # engineer titles that are not software work
                   "sales,support,customer success,presales,pre-sales,value engineer,solutions engineer,solutions consultant,"
                   "field engineer,civil,mechanical,electrical,hardware,structural,manufacturing,process engineer,chemical,"
                   "network engineer,recruiter,trainer,trainers,marketer,marketing,account executive,writer,annotator,"
                   "tutor,translator,real estate,utilities,substation,substations,physical engineer,industrialization,supplier,"
                   "geotechnical,environmental,construction,facilities,hvac,piping,surveyor,estimator,draftsman,drafter")
# a kept title must name a technical role; AI words alone ("AI Trainer", "AI Marketer") are not enough
ROLE_WORDS = re.compile(r"(?<![a-z])(engineer\w*|developer|programmer|swe|sde|architect|scientist|researcher|devops|sre|"
                        r"mlops|full[- ]?stack|back[- ]?end|front[- ]?end|coder|data engineer\w*|ml|technologist)(?![a-z])", re.I)


def _kw_rx(k: str) -> str:
    # short words must stand alone ("ai" must not match "paid"); longer ones may continue ("engineer" -> "engineering")
    tail = r"(?![a-z])" if len(k) <= 3 else ""
    return r"(?<![a-z])" + re.escape(k) + tail


def title_ok(title: str, kw: list[str], exclude: list[str]) -> bool:
    t = title.lower()
    if kw and not any(re.search(_kw_rx(k), t) for k in kw):
        return False
    if not ROLE_WORDS.search(t):
        return False
    return not any(re.search(_kw_rx(k) + r"(?![a-z])", t) for k in exclude)


def enrich_greenhouse_pay(jobs: list, workers: int = 16):
    """Greenhouse hides structured pay ranges behind the job detail endpoint (?pay_transparency=true)."""
    todo = [j for j in jobs if j.source == "greenhouse" and j.ext_id]

    def one(j):
        d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{j.company}/jobs/{j.ext_id}", params={"pay_transparency": "true"}) or {}
        ranges = d.get("pay_input_ranges") or []
        if not ranges:
            return
        r0 = ranges[0]
        cur = (r0.get("currency_type") or "").upper()
        j.salary_currency = cur
        if cur == "USD" and r0.get("min_cents"):
            j.salary_text = fmt_pay(r0["min_cents"] / 100, (r0.get("max_cents") or 0) / 100)
        # keep the range's own words ("For work locations in the San Francisco Bay Area...") for the US-range check
        label = strip_html(r0.get("title") or "")
        j.description = f"Pay range: {label} {j.salary_text} {cur}. " + (j.description or "")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    print(f"  greenhouse pay ranges checked for {len(todo)} jobs", file=sys.stderr)


def scrape(args):
    kw = [k.strip().lower() for k in (args.keywords or "").split(",") if k.strip()]
    exclude = [k.strip().lower() for k in (args.exclude or "").split(",") if k.strip()]
    companies = [l.strip() for l in COMPANIES_FILE.read_text().splitlines() if ":" in l] if COMPANIES_FILE.exists() else []
    if args.limit:
        companies = companies[: args.limit]
    print(f"Scraping {len(companies)} ATS boards + {len(AGGREGATORS)} aggregators…", file=sys.stderr)

    tasks = []
    for c in companies:
        ats, slug = c.split(":", 1)
        if ats in ATS_FETCHERS:
            tasks.append((ATS_FETCHERS[ats], slug))
    tasks += [(f, None) for f in AGGREGATORS]

    dead = set()
    deadline = time.time() + args.max_minutes * 60
    health = {}                     # per source: boards tried, failed, skipped, jobs
    hlock = threading.Lock()

    def note(src, **inc):
        with hlock:
            h = health.setdefault(src, {"boards": 0, "failed": 0, "skipped": 0, "jobs": 0})
            for k, v in inc.items():
                h[k] += v

    def run(fn, slug):
        src = fn.__name__.replace("fetch_", "")
        if time.time() > deadline:   # time budget: leave the rest for tomorrow rather than lose today's results
            note(src, skipped=1)
            return []
        _local.status = None
        try:
            out = list(fn(slug) if slug is not None else fn())
        except Exception as e:  # one broken board never kills the run
            print(f"  ! {src}({slug}): {type(e).__name__}: {e}", file=sys.stderr)
            note(src, boards=1, failed=1)
            return []
        if slug is not None and not out and _local.status == 404:
            dead.add(f"{src}:{slug}")
        note(src, boards=1, jobs=len(out), failed=int(not out and _local.status not in (None, 200, 404)))
        return out

    jobs: list[Job] = []
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = [ex.submit(run, fn, s) for fn, s in tasks]
        for i, f in enumerate(as_completed(futs), 1):
            jobs.extend(f.result())
            if i % 200 == 0:
                print(f"  {i}/{len(futs)} sources, {len(jobs)} jobs", file=sys.stderr)

    # snowball discovery: every ATS board linked from any job we saw joins the list
    linked = set()
    for j in jobs:
        linked |= slugs_in_text(j.url + " " + j.description[:5000])
    if dead:
        with Path("dead.txt").open("a") as f:
            f.write("\n".join(sorted(dead)) + "\n")
    added = save_companies(linked)
    print(f"  {len(dead)} dead boards retired, {added} new boards found in job links", file=sys.stderr)

    if kw or exclude:
        jobs = [j for j in jobs if title_ok(j.title, kw, exclude)]
    enrich_greenhouse_pay(jobs, args.workers)
    jobs = [classify(j) for j in jobs]
    if args.audit:
        Path(args.audit).write_text(json.dumps([{
            "source": j.source, "company": j.company, "title": j.title, "url": j.url, "location": j.location,
            "remote_flag": j.remote_flag, "geo": j.geo, "pay": j.pay, "type": j.emp_type, "salary": j.salary_text,
            "currency": j.salary_currency, "score": j.score, "why": j.reasons,
            "text": (j.description or "")[:2500]} for j in jobs], ensure_ascii=False, indent=0))
        print(f"  audit: {len(jobs)} classified jobs → {args.audit}", file=sys.stderr)

    # de-dupe the same role seen on an ATS and an aggregator (company+title)
    best = {}
    for j in jobs:
        k = (re.sub(r"\W", "", j.company.lower()), re.sub(r"\W", "", j.title.lower()))
        if k not in best or j.score > best[k].score:
            best[k] = j
    jobs = sorted((j for j in best.values() if j.score >= args.min_score), key=lambda j: -j.score)

    # health: a remote-job site that returns nothing, or many failing boards, usually means its API changed
    warnings = []
    for src, h in sorted(health.items()):
        if src not in ATS_FETCHERS and h["jobs"] == 0:
            warnings.append(f"{src} returned no jobs")
        elif src in ATS_FETCHERS and h["boards"] >= 20 and h["jobs"] == 0:
            warnings.append(f"all {h['boards']} {src} boards returned no jobs")
        if h["skipped"]:
            warnings.append(f"{h['skipped']} {src} boards skipped (time budget)")
    for w in warnings:
        print(f"  WARNING: {w}", file=sys.stderr)
    print("  sources: " + ", ".join(f"{s} {h['jobs']} jobs/{h['boards']} boards" for s, h in sorted(health.items())), file=sys.stderr)

    con, now, new = db(), time.time(), []
    for j in jobs:
        row = con.execute("SELECT 1 FROM jobs WHERE key=?", (j.key,)).fetchone()
        if not row:
            new.append(j)
        con.execute("""INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(key) DO UPDATE SET last_seen=excluded.last_seen, score=excluded.score""",
                    (j.key, now, now, j.source, j.company, j.title, j.url, j.location, j.geo, j.pay,
                     j.score, "; ".join(j.reasons), j.salary_text))
    con.commit()

    with OUT_CSV.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["new", "score", "geo", "pay", "type", "company", "title", "location", "salary", "source", "url", "why"])
        newkeys = {j.key for j in new}
        for j in jobs:
            w.writerow(["NEW" if j.key in newkeys else "", j.score, j.geo, j.pay, j.emp_type, j.company, j.title,
                        j.location, j.salary_text, j.source, j.url, "; ".join(j.reasons)])
    # JSON for the dashboard: current matches + first-seen date from the DB
    first = dict(con.execute("SELECT key, first_seen FROM jobs").fetchall())
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "sources_scraped": len(tasks), "jobs_scanned": len(best), "health": health,
        "warnings": warnings,
        "jobs": [{"company": j.company, "title": j.title, "url": j.url, "location": j.location[:120],
                  "geo": j.geo, "pay": j.pay, "score": j.score, "salary": j.salary_text,
                  "source": j.source, "why": "; ".join(j.reasons), "type": j.emp_type,
                  "first_seen": time.strftime("%Y-%m-%d", time.gmtime(first.get(j.key, now)))}
                 for j in jobs],
    }
    Path("results.json").write_text(json.dumps(payload, ensure_ascii=False))
    # daily history line for trend charts
    with Path("history.csv").open("a") as h:
        if h.tell() == 0:
            h.write("date,matches,new,worldwide,usd\n")
        h.write(f"{payload['generated_at'][:10]},{len(jobs)},{len(new)},"
                f"{sum(j.geo == 'worldwide' for j in jobs)},{sum(j.pay in ('USD', 'USD-likely') for j in jobs)}\n")
    print(f"{len(jobs)} matches (score ≥ {args.min_score}), {len(new)} new → {OUT_CSV}, results.json")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    s = sub.add_parser("scrape")
    s.add_argument("--keywords", help="comma-separated title keywords, e.g. 'engineer,product,data'")
    s.add_argument("--exclude", default=DEFAULT_EXCLUDE, help="comma-separated title words to drop (default: managerial roles)")
    s.add_argument("--min-score", type=int, default=3)
    s.add_argument("--workers", type=int, default=16)
    s.add_argument("--limit", type=int, help="only first N companies (for testing)")
    s.add_argument("--max-minutes", type=float, default=150, help="stop starting new boards after this long")
    s.add_argument("--audit", help="also write every classified job with its text to this JSON file")
    a = ap.parse_args()
    discover() if a.cmd == "discover" else scrape(a)


if __name__ == "__main__":
    main()
