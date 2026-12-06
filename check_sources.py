"""Smoke-test every fetcher against a few known public boards; exits non-zero if a platform returns nothing."""
import sys
import remote_usd_jobs as r

KNOWN = {
    "greenhouse": ["gitlab", "cloudflare", "datadog"],
    "lever": ["spotify", "toptal", "zapier"],
    "ashby": ["supabase", "linear", "ramp"],
    "workable": ["huggingface", "careers", "workable", "typeform", "hotjar"],
    "smartrecruiters": ["Visa", "BoschGroup", "Ubisoft2", "ServiceNow", "Wix2"],
    "recruitee": ["bunq", "channable", "mollie", "personio", "framer"],
}
bad = []
for ats, slugs in KNOWN.items():
    total, sample = 0, None
    for s in slugs:
        try:
            jobs = list(r.ATS_FETCHERS[ats](s))
        except Exception as e:
            print(f"  {ats}:{s} raised {type(e).__name__}: {e}")
            continue
        total += len(jobs)
        if jobs and not sample:
            sample = jobs[0]
        print(f"  {ats}:{s} -> {len(jobs)} jobs")
    if sample:
        print(f"{ats}: {total} jobs; sample: {sample.title!r} | loc={sample.location!r} | remote={sample.remote_flag} | "
              f"type={sample.emp_type!r} | salary={sample.salary_text!r} | desc chars={len(sample.description)}")
    else:
        bad.append(ats)
for fn in r.AGGREGATORS:
    jobs = list(fn())
    j = jobs[0] if jobs else None
    print(f"{fn.__name__}: {len(jobs)} jobs" + (f"; sample: {j.title!r} | loc={j.location!r} | type={j.emp_type!r} | salary={j.salary_text!r}" if j else ""))
    if not jobs:
        bad.append(fn.__name__)
print("NO JOBS FROM:", bad if bad else "none")
sys.exit(1 if bad else 0)
