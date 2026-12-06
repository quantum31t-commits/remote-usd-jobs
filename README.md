# Remote USD jobs

Every day at 06:00 IST, a GitHub Action scrapes public job boards (Greenhouse, Lever, Ashby,
Workable, SmartRecruiters and Recruitee) plus remote job sites. It keeps roles open to
candidates in India or worldwide that are likely to pay in USD.

- `results.csv` / `results.json`: today's ranked matches (the `why` column explains each score)
- `history.csv`: daily counts
- `companies.txt`: companies scanned (refreshed from Common Crawl every Sunday; add your own as `ats:slug`)

Optional repo variables (Settings → Secrets and variables → Actions → Variables):
`KEYWORDS` (e.g. `engineer,data,devops`) and `MIN_SCORE` (default 2).
Run it manually: Actions → Daily remote USD job scrape → Run workflow.
