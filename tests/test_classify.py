"""Regression tests built from real postings seen on Greenhouse, Lever, Ashby, Remotive, RemoteOK,
Jobicy, We Work Remotely, Hacker News and Himalayas. Run: python -m pytest -q"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import remote_usd_jobs as r  # noqa: E402

KW = [k.strip() for k in "engineer,developer,software,swe,sde,full stack,fullstack,backend,frontend,ai,ai/,llm,genai,"
      "generative,machine learning,ml,applied ai,agent,prompt".split(",")]
EX = r.DEFAULT_EXCLUDE.split(",")


def job(title="AI Engineer", location="Remote", description="", source="greenhouse", **kw):
    return r.classify(r.Job(source, "acme", title, "https://example.com/j", location=location, description=description, **kw))


# ---------------------------------------------------------------- salary text
@pytest.mark.parametrize("text,expected", [
    ("Annual base salary range (excluding equity and bonus): $135,320 — $159,200 USD Application Limit", "$135k–$159k/yr"),
    ("The United States base range for this position is $ 116, 994- $ 167, 135, plus equity", "$117k–$167k/yr"),
    ("Grist Labs | Software Engineer | Full-time | NYC OR REMOTE | $100k-$120k + equity |", "$100k–$120k/yr"),
    ("The expected hiring range for this role is $127,000 – $159,000, depending on experience", "$127k–$159k/yr"),
    ("Zone 1: San Francisco/Bay Area or NYC Metropolitan Area: $152,900 - $210,210", "$153k–$210k/yr"),
    ("The United States hourly rate for this position is $60 USD and is overtime eligible", "$60/hr"),
    ("Compensation: $3.5k-$5k/month, paid in USD via Deel.", "$3.5k–$5k/month"),
    ("Pay: $40-$60/hr depending on experience. Home office stipend of $1,000.", "$40–$60/hr"),
    ("Salary range: 60k - 80k USD annually", "$60k–$80k/yr"),
    ("Base Salary $248,000 — $310,000 USD Why Discord?", "$248k–$310k/yr"),
    ("$150K–$180K+ plus benefits", "$150k–$180k/yr"),
    ("Pay: The base salary range is $122,000 â\u0080\u0093 $175,000 per year", "$122k–$175k/yr"),
    ("Signing bonus of $10,000 and a base salary of $120,000", "$120k/yr"),
    ("base salary of $120,000 plus a $5,000 bonus", "$120k/yr"),
    ("Salary: $95k. We provide a $1,000 learning budget.", "$95k/yr"),
    ("Upto $85/hr", "$85/hr"),
    ("OTE $120k–$160k + equity", "$120k–$160k/yr"),
])
def test_salary_found(text, expected):
    assert r.extract_salary(text)[0] == expected


@pytest.mark.parametrize("text", [
    "Remote in Canada: - Engineering Manager ($180k–$250k CAD): https://hiringloop",
    "In Canada, the base compensation range for this role is $ 192,891 CAD - $231,469 CAD",
    "We've raised $781M in funding and our last valuation was $22B",
    "bringing us to a $5.3B valuation",
    "We automate how over $275B in annualized spend flows in and out of 85,000+ companies",
    "A USD$500 Home office setup if you're a remote employee",
    "$200 Annual AI Allowance $75 Monthly internet or phone reimbursement",
    "Guaranteed training stipend of $500 USD total",
    "- Fertility drug coverage (up to $4,000 lifetime) - salary sacrifice option",
    "you'll get $100 per month to support projects you care about",
    "2333 USD per task, with an estimated earning potential of 14 USD per hour",
    "Consistent quota attainment closing large enterprise deals ($1M+ total contract value)",
    "Our customers spend $2,000,000 annually",
])
def test_salary_not_found(text):
    assert r.extract_salary(text)[0] is None


def test_us_only_range_flagged():
    assert r.extract_salary("The base salary range for this role in the United States is $150,000 - $190,000")[1] is True


def test_fmt_pay():
    assert r.fmt_pay(135000, 165000) == "$135k–$165k/yr"
    assert r.fmt_pay(125000, 0, "yr") == "$125k/yr"
    assert r.fmt_pay(50, 75, "hr") == "$50–$75/hr"
    assert r.fmt_pay(None, None) == ""


# ---------------------------------------------------------------- remote / hybrid
def test_ashby_hybrid_is_dropped_even_if_text_says_remote():
    j = job(location="New York, NY (HQ) / San Francisco, CA", source="ashby",
            remote_flag=r._workplace("Hybrid", False), description="remote-friendly perks")
    assert j.geo == "onsite"


def test_city_location_with_passing_mention_of_remote_is_onsite():
    assert job(location="San Francisco", description="Some of our team work remote on Fridays").geo == "onsite"


def test_hybrid_in_location_is_onsite():
    assert job(location="Remote / Hybrid - London").geo == "onsite"


def test_fully_remote_in_text_counts():
    assert job(location="Anywhere", description="This is a fully remote role.").geo == "worldwide"


# ---------------------------------------------------------------- who can apply
@pytest.mark.parametrize("loc", ["Remote, Global", "Anywhere in the World", "Remote - Worldwide", "Worldwide"])
def test_worldwide_locations(loc):
    assert job(location=loc).geo == "worldwide"


@pytest.mark.parametrize("loc", ["Remote - APAC", "Remote (India)", "Bengaluru, India (Remote)", "Remote - Asia Pacific"])
def test_region_locations(loc):
    assert job(location=loc).geo == "region-ok"


@pytest.mark.parametrize("loc", ["Remote, US", "Remote (Canada)", "US-based remote", "Remote - United States"])
def test_restricted_locations(loc):
    assert job(location=loc).geo == "blocked"


def test_other_country_location_is_restricted():
    j = job(title="Senior Software Engineer, Native Mobile - International", location="Remote - Singapore")
    assert j.geo == "blocked"


# Locations from the audit of real postings that used to slip through as "open to India"
@pytest.mark.parametrize("loc", [
    "Remote, AMER", "North America", "Europe", "Remote, EMEA", "Remote (U.S.)", "REMOTE US",
    "Remote (California, Washington, and Oregon Only)", "Jamaica", "Remote, San Francisco, CA, US",
    "San Francisco Bay Area or Remote (West Coast)", "Barbados", "Türkiye", "Colorado, USA, Remote", "Sweden (Remote)", "Remote - Colombia",
    "Austin; Boston; Chicago; Miami; New York City", "Remote, LATAM", "Remote - UK", "Toronto, ON (Remote)",
    "Remote, Portland, OR",
])
def test_location_limited_elsewhere(loc):
    # these sources mark the role remote themselves (Ashby isRemote, Himalayas), so only the place decides
    assert job(location=loc, source="ashby", remote_flag=True,
               description="We hire globally and are a fully distributed team.").geo == "blocked"


@pytest.mark.parametrize("loc", ["Remote - India", "Bengaluru, India (Remote)", "Remote - Singapore or India", "Remote, APAC"])
def test_india_wins_over_other_places(loc):
    assert job(location=loc).geo == "region-ok"


def test_anywhere_label_overridden_by_text():
    j = job(location="Anywhere in the World", source="weworkremotely",
            description="This role is Remote - US. Candidates must be authorized to work in the United States.")
    assert j.geo == "likely-blocked"


def test_fedramp_clearance_blocks():
    j = job(location="Anywhere in the World", source="weworkremotely", description="Requires US Person status for FedRAMP High work.")
    assert j.geo == "likely-blocked"


def test_hn_header_location():
    j = job(location=" Backend Software Engineer  |  Remote (Global)  |  https://e.com", source="hn")
    assert j.geo == "worldwide"
    j = job(location=" Full-Stack Software Engineer  |  REMOTE US  |  Full-time", source="hn")
    assert j.geo == "blocked"


def test_global_company_boilerplate_is_not_worldwide():
    j = job(location="Remote", description="We are a global leader in payments with international customers.")
    assert j.geo == "unclear"


def test_authorized_to_work_in_us_blocks():
    j = job(location="Remote", description="Candidates must be authorized to work in the United States.")
    assert j.geo in ("likely-blocked", "blocked")


# ---------------------------------------------------------------- pay labels
def test_inr_ctc_scores_down():
    j = job(location="Remote (India)", description="CTC 30 LPA")
    assert j.pay == "INR"


def test_structured_usd():
    assert job(location="Remote, Global", salary_currency="USD", salary_text="$120k–$150k/yr").pay == "USD"


def test_other_currency():
    assert job(location="Remote, Global", salary_currency="EUR").pay == "non-USD"


def test_contractor_eor():
    assert job(location="Remote, Global", description="You'll be engaged as a contractor via Deel.").pay == "contractor/EOR"


def test_funding_dollar_amount_is_not_usd_pay():
    assert job(location="Remote, Global", description="We raised $50M in Series B.").pay == "unknown"


# ---------------------------------------------------------------- job type
@pytest.mark.parametrize("kw,expected", [
    (dict(emp_type="FullTime"), "Full-time"), (dict(emp_type="Contract"), "Contract"),
    (dict(emp_type="full_time"), "Full-time"), (dict(emp_type="Contractor"), "Contract"),
    (dict(emp_type="Part Time"), "Part-time"), (dict(emp_type="Intern"), "Internship"),
    (dict(title="AI Engineer (Contract)"), "Contract"),
    (dict(description="This is a contract role for 6 months"), "Contract"),
    (dict(description="We are looking for 20-30 hours per week"), "Part-time"),
    (dict(description="Join us full-time"), "Full-time"),
    (dict(), "Not stated"),
])
def test_job_type(kw, expected):
    base = dict(location="Remote, Global")
    base.update(kw)
    assert job(**base).emp_type == expected


# ---------------------------------------------------------------- title filter
@pytest.mark.parametrize("title,ok", [
    ("AI Engineer", True), ("Staff ML Engineer", True), ("Agentic Systems Engineer", True),
    ("Software Engineer, Backend, Vendor Management", True), ("Senior Software Engineering Lead", True),
    ("Senior Paid Media Manager", False), ("Dental Field Trainer - Chicago", False),
    ("Engineering Manager", False), ("Head of AI", False), ("Director, GTM AI Engineering", False),
    ("Staff Editor, Daily Desk", False), ("Marketing Lead HeyBrain - Asia", False),
    # from the audit: AI words without a technical role, and non-software "engineer" roles
    ("AI Trainers Network - Latvian", False), ("AI Marketer", False), ("Real Estate Agent", False),
    ("Senior Technical Support Engineer", False), ("Senior Value Engineer", False), ("Solutions Engineer, APAC", False),
    ("Customer Success Engineer, India", False), ("Senior Civil Engineer-Federal Projects", False),
    ("Hardware Engineer - Power Electronics", False), ("Network Engineer", False),
    ("Forward Deployed Engineer", True), ("Machine Learning Engineer", True), ("Site Reliability Engineer, Sr. SRE", True),
    ("Senior Infrastructure Engineer", True), ("Applied Scientist, LLM", True), ("Claude Automation AI Engineer", True),
    ("SDK Engineer - Python", True), ("Senior Data Engineer", True), ("AI Agent Developer", True),
])
def test_title_filter(title, ok):
    assert r.title_ok(title, KW, EX) is ok


# ---------------------------------------------------------------- preference
def test_ai_title_scores_higher():
    assert job(title="AI Engineer", location="Remote, Global").score > job(title="Backend Engineer", location="Remote, Global").score


def test_ai_product_work_gets_small_boost():
    a = job(title="Backend Engineer", location="Remote, Global", description="We build AI agents with LLMs, RAG and embeddings.")
    b = job(title="Backend Engineer", location="Remote, Global", description="We build payment rails.")
    assert a.score == b.score + 1


# ---------------------------------------------------------------- discovery
def test_slugs_in_text():
    s = r.slugs_in_text("https://boards.greenhouse.io/acme/jobs/1 https://jobs.ashbyhq.com/Linear/x jobs.lever.co/foo-bar/x "
                        "https://jobs.ashbyhq.com/$10.2K https://acme.recruitee.com/o/x")
    assert s == {"greenhouse:acme", "ashby:linear", "lever:foo-bar", "recruitee:acme"}


def test_apac_in_title_does_not_override_specific_countries():
    assert job(title="Solutions Engineer, APAC", location="Singapore / Australia", source="ashby", remote_flag=True).geo == "blocked"
    assert job(title="Solutions Engineer, APAC", location="Remote", source="ashby", remote_flag=True).geo == "region-ok"


def test_mojibake_repaired():
    j = r.Job("remoteok", "acme", "Senior Engineer \u00e2\u0080\u0093 Platform", "u", location="Remote \u00e2\u0080\u0093 Worldwide")
    assert j.title == "Senior Engineer – Platform" and j.location == "Remote – Worldwide"


def test_country_in_title_limits():
    assert job(title="Junior Software Engineer (Argentina)", location="Anywhere in the World", source="weworkremotely").geo == "blocked"
    j = job(title="Junior Software Engineer (Argentina)", location="Remote", source="weworkremotely")
    assert j.geo == "blocked"
    assert job(title="Backend Engineer - Brazil", location="Remote", source="weworkremotely").geo == "blocked"
    assert job(title="Backend Engineer (Remote, India)", location="Remote", source="weworkremotely").geo == "region-ok"
    assert job(title="Backend Engineer (Python)", location="Remote, Global", source="ashby").geo == "worldwide"


def test_intern_title_beats_site_type():
    assert job(title="Software Engineer Intern", location="Remote, Global", emp_type="Full-Time").emp_type == "Internship"


# ---------------------------------------------------------------- from the full rescan (2,800 boards)
@pytest.mark.parametrize("loc,src", [
    ("Groningen, Netherlands", "smartrecruiters"), ("Milan", "lever"), ("Jakarta", "greenhouse"),
    ("Remote, Belgrade, Serbia", "smartrecruiters"), ("Calgary, Canada", "smartrecruiters"),
    ("Any location, United States", "greenhouse"), ("Any location, Canada", "greenhouse"), ("Anywhere in the US", "greenhouse"),
])
def test_office_city_or_qualified_anywhere_is_limited(loc, src):
    assert job(location=loc, source=src, remote_flag=True).geo == "blocked"


@pytest.mark.parametrize("loc", ["Remote", "Remote job", "Remote Position", "Remote (WFH)", "Fully Remote", "Flexible / Remote"])
def test_generic_remote_words_are_not_places(loc):
    assert job(location=loc, source="recruitee", remote_flag=True).geo == "unclear"


def test_smartrecruiters_country_codes():
    assert r.country_name("in") == "India" and r.country_name("nl") == "Netherlands"
    assert job(location="Remote, " + r.country_name("in"), source="smartrecruiters", remote_flag=True).geo == "region-ok"


def test_location_line_in_description_overrides_anywhere():
    j = job(location="Anywhere in the World", source="weworkremotely",
            description="About the role. Location: San Francisco, CA | New York City, NY. Annual Salary: $325,000 USD")
    assert j.geo == "likely-blocked"


def test_remote_eligible_in_us_overrides_anywhere():
    j = job(location="Anywhere in the World", source="weworkremotely",
            description="This position is remote eligible within the United States.")
    assert j.geo == "likely-blocked"


def test_us_benefits_mark_plain_remote_as_us_only():
    j = job(location="Remote", description="We offer medical, dental and vision coverage, a 401(k) match and PTO.")
    assert j.geo == "likely-blocked"


def test_plain_remote_without_us_signals_stays_unclear_and_ranks_low():
    j = job(title="Backend Engineer", location="Remote", description="Join our team.")
    assert j.geo == "unclear" and j.score < 2


@pytest.mark.parametrize("loc", ["Kolkata", "Remote, Ahmedabad", "Kochi, Kerala", "Thiruvananthapuram", "Chandigarh / Mohali", "Jaipur"])
def test_indian_cities_are_india(loc):
    assert job(location=loc, source="smartrecruiters", remote_flag=True).geo == "region-ok"


# ---------------------------------------------------------------- evidence weighting (second full rescan)
def test_job_board_anywhere_ranks_below_employer_worldwide():
    board = job(title="Backend Engineer", location="Anywhere in the World", source="weworkremotely", remote_flag=True)
    employer = job(title="Backend Engineer", location="Remote, Global", source="ashby", remote_flag=True)
    confirmed = job(title="Backend Engineer", location="Anywhere in the World", source="weworkremotely", remote_flag=True,
                    description="We hire engineers globally, from any country.")
    assert board.geo == employer.geo == confirmed.geo == "worldwide"
    assert board.score < employer.score == confirmed.score


def test_greenhouse_us_pay_range_on_plain_remote_is_us_only():
    j = job(title="Backend Engineer", location="Remote", source="greenhouse", salary_currency="USD", salary_text="$180k–$215k/yr")
    assert j.geo == "likely-blocked"


def test_india_office_role_without_usd_ranks_low():
    j = job(title="Full Stack Engineer", location="Remote, Pune, India", source="smartrecruiters", remote_flag=True)
    assert j.geo == "region-ok" and j.score < 2
    k = job(title="Full Stack Engineer", location="Remote, Pune, India", source="smartrecruiters", remote_flag=True,
            description="Paid in USD as a contractor via Deel. Compensation: $4k-$6k/month")
    assert k.score >= 2
    assert job(title="Backend Engineer", location="Remote - APAC", source="ashby", remote_flag=True).score >= 2


def test_placeholder_structured_pay_dropped():
    assert r.fmt_pay(1, 2, "hr") == "" and r.fmt_pay(5000, 9000, "yr") == "" and r.fmt_pay(100, 200) == "$100–$200/hr"


@pytest.mark.parametrize("title", ["Engineer- Wet Utilities (Infrastructure)", "Senior Physical Engineer - Substations",
                                   "Senior Supplier Industrialization Engineer"])
def test_more_non_software_titles(title):
    assert r.title_ok(title, KW, EX) is False
