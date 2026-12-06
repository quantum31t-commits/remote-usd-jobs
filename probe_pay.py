"""Print how pay is worded on each platform: structured pay fields + description snippets."""
import json, re, sys, random
import remote_usd_jobs as r

PAYRX = re.compile(r"[^.\n]{0,160}(\$\s?\d|\bUSD\b|US\$|salary|compensation|pay range|base pay|hourly rate|per hour|/hr\b|/hour|per month|/month|annual(ly)? base|OTE\b)[^.\n]{0,160}", re.I)
random.seed(1)
companies = [l.strip() for l in open("companies.txt") if ":" in l]
out = {}

def show(src, title, structured, desc):
    snips = [m.group(0).strip() for m in PAYRX.finditer(desc or "")][:4]
    if not snips and not structured:
        return False
    sal, us = r.extract_salary(desc or "")
    out.setdefault(src, []).append({"title": title[:70], "structured": structured, "snippets": snips, "extracted": sal, "us_range": us})
    return True

# Greenhouse: list + pay transparency detail endpoint
for c in [c for c in companies if c.startswith("greenhouse:")][:12]:
    slug = c.split(":", 1)[1]
    d = r.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"}) or {}
    for j in (d.get("jobs") or [])[:25]:
        det = r.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{j['id']}", params={"pay_transparency": "true"}) or {}
        pr = det.get("pay_input_ranges") or []
        show("greenhouse", f"{slug}: {j.get('title','')}", pr[:2] or None, r.strip_html(j.get("content")))
# Lever
for c in [c for c in companies if c.startswith("lever:")][:6]:
    slug = c.split(":", 1)[1]
    for j in (r.get_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}) or [])[:30]:
        desc = " ".join([j.get("descriptionPlain", ""), j.get("additionalPlain", "")] + [r.strip_html(l.get("content")) for l in j.get("lists", [])])
        show("lever", f"{slug}: {j.get('text','')}", {"salaryRange": j.get("salaryRange"), "commitment": (j.get("categories") or {}).get("commitment"), "salaryDescriptionPlain": (j.get("salaryDescriptionPlain") or "")[:300]} if (j.get("salaryRange") or j.get("salaryDescriptionPlain")) else None, desc)
# Ashby
for c in [c for c in companies if c.startswith("ashby:")][:8]:
    slug = c.split(":", 1)[1]
    d = r.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"}) or {}
    for j in (d.get("jobs") or [])[:20]:
        comp = j.get("compensation") or {}
        show("ashby", f"{slug}: {j.get('title','')}", {"summary": comp.get("compensationTierSummary"), "components": comp.get("summaryComponents"), "employmentType": j.get("employmentType")} if comp else None, j.get("descriptionPlain") or "")
# Aggregators via the normal fetchers
for fn in (r.fetch_remotive, r.fetch_remoteok, r.fetch_jobicy, r.fetch_wwr, r.fetch_hn_whos_hiring):
    n = 0
    for j in fn():
        if show(j.source, j.title, {"salary_text": j.salary_text, "currency": j.salary_currency, "type": j.emp_type} if (j.salary_text or j.salary_currency) else None, j.description):
            n += 1
        if n >= 30:
            break
n = 0
for j in r.fetch_himalayas(max_pages=3):
    if show("himalayas", j.title, {"salary_text": j.salary_text, "currency": j.salary_currency, "type": j.emp_type}, j.description):
        n += 1

json.dump(out, open("pay_probe.json", "w"), indent=1, ensure_ascii=False)
for src, items in out.items():
    print(f"== {src}: {len(items)} postings with pay info, {sum(1 for i in items if i['extracted'])} extracted, {sum(1 for i in items if i['structured'])} structured")
