# Job bot: new tech jobs in Lebanon → Telegram, at 9 AM and 9 PM

Watches ~280 company career sites (and adds new ones on its own), LinkedIn, Lebanese job boards and Telegram job
channels. Only jobs based in Lebanon are sent (`filters.local_only`). It sends each **new** matching job to your Telegram once, with its description.

## How it works

```
companies.yaml ──► discovery: find each company's careers page / job system (cached monthly)
                     ├─ Greenhouse, Lever, Workable, Ashby, SmartRecruiters, Recruitee, BambooHR,
                     │  Breezy, Personio, Teamtailor, Workday  → read their public job feeds
                     └─ anything else → scrape the careers page (schema.org data or job links)
LinkedIn (searches in Lebanon) ────────────────────┐
HireLebanese, BDD, ReliefWeb (NGO/UN) ─────────────┼─► filters ─► duplicate check ─► ranked by ─► Telegram
(remote boards: off while local_only is true) ─────┤   (role,     (URL / company+title /  grouped by
Telegram channels (t.me/s/RLebanon) ───────────────┘    location,  similar description)   domain
                                                        years)
Companies seen hiring on LinkedIn/boards are added automatically → state/discovered.json
```

- **Company careers pages first:** jobs appear on a company's own careers page before anywhere else, so that's the
  main source. For each company the bot finds its job system (Greenhouse, Workable, Workday, Manatal, Zoho Recruit,
  Odoo Jobs pages…) or its careers page, and keeps watching that page even when it has no openings yet. Company-site
  jobs are sent first in each run and marked "🏢 company careers page". LinkedIn is the last resort: it only provides
  the link when no other source has the job (order set by `sending.source_priority`). See `COMPANIES.md` for the
  full list and what was found for each company.
- **No duplicates:** the same job on the company site, LinkedIn and a board is sent once (the company-site link wins).
  Sent jobs are remembered for 60 days in `state/seen.json`.
- **No floods:** the first run sends one welcome message plus a list of all current openings. Lists are normal
  Telegram messages (about 10 jobs each, title as a link, company, location, tags and a short description excerpt),
  and only the first one makes a sound. When a new company is added later, only its jobs from the last 3 days come
  as separate messages; the rest arrive as one list. More than 40 new jobs in one run → the extra ones come as a list.
- **Grouped by domain:** jobs come grouped by domain (Software, BA / Analyst, Data / BI, QA, Odoo / ERP…, set by
  `filters.categories` in `config.yaml`); inside a domain, jobs from company careers pages first, then newest.
  A summary line ends each run: "📊 12 new jobs: 5 Software · 3 BA / Analyst · …".
- **Internships:** tech internships and graduate programs are kept and listed together under "Internships" (after
  the job domains), tagged with their field ("Internships · Data / BI"). Non-tech ones ("Marketing Intern") are
  dropped, and a title like "Summer Internship" is kept only if its description shows a tech role.
  (Starring and pinning niche jobs is available but off: `filters.relevance.stars`, `sending.pin_niche_jobs`.)
- **Filters** (edit `config.yaml`): CS-relevant titles (BA, software, data, AI, Salesforce, Odoo/ERP, GIS, QA,
  DevOps, IT…), no senior/lead/manager titles, skips jobs asking for 5+ years, and only jobs in Lebanon
  (`local_only: true`). Remote jobs are dropped unless their location names Lebanon.

## Setup (about 10 minutes)

**1. Create the Telegram bot**
1. In Telegram, open **@BotFather** → send `/newbot` → pick a name → copy the **token** it gives you.
2. Open your new bot and send it any message (e.g. "hi").
3. In a browser open `https://api.telegram.org/bot<TOKEN>/getUpdates` (put your token in place of `<TOKEN>`).
   Find `"chat":{"id":123456789` and copy that number. That's your **chat ID**.

**2. Put the code on GitHub**
1. Create a new **private** repository (e.g. `job-bot`).
2. Upload everything in this folder, including the hidden `.github` folder. (`git init && git add . && git commit -m init`,
   then push, or drag the files into GitHub's "Upload files" page. Make sure `.github/workflows/jobbot.yml` is there.)

**3. Add your secrets**
Repository → **Settings → Secrets and variables → Actions → New repository secret**:
- `TELEGRAM_BOT_TOKEN` = the token
- `TELEGRAM_CHAT_ID` = the chat ID

**4. Start it**
Repository → **Actions** tab → enable workflows if asked → **job-bot** → **Run workflow**.
The first run takes ~10–20 minutes (it maps ~240 career sites). You'll get "✅ Job bot is live" + a file of
current openings. After that it runs by itself every day at 9 AM and 9 PM Beirut time.

> If the run fails at "Save state" with a permission error: Settings → Actions → General → Workflow permissions →
> **Read and write permissions** → Save.

## Day-to-day

| You want to… | Do this |
|---|---|
| Add a company | Add a line to `companies.yaml` (just `- { name: X, website: x.com }`) |
| Change which roles you get | Edit `role_keywords` / `exclude_keywords` / `seniority_exclude` in `config.yaml` |
| Also get senior roles | Remove words from `seniority_exclude` |
| Also get remote jobs open to MENA / EMEA / worldwide | `filters.local_only: false`, and turn `sources.remote_boards` back on (the line is commented in `config.yaml`) |
| Add a LinkedIn search | Add a line under `sources.linkedin.searches` |
| See which companies were found | `state/companies.json` (or run `python -m jobbot report` locally) |
| See broken sources | Every Monday morning you get a health report (working / failing / blocked / empty sources, companies with no job source) as a message + HTML file. Send `/health` for one now, or run `python -m jobbot health` locally |
| See every open job again | Send the bot `/openings` (or Actions → job-bot → Run workflow → tick "openings"): the next run sends every matching job open right now, as a list |
| Pause / mute | Send the bot `/pause`, `/resume`, `/mute php, wordpress`, `/unmute php`, `/status`. Commands apply at the next run (9 AM / 9 PM); jobs found while paused arrive as one list after `/resume` |
| Run it right now | Actions → job-bot → Run workflow |
| Test locally | `pip install -r requirements.txt` then `python -m jobbot run --force --dry-run` |

## Limits

- **LinkedIn** is read through its public (logged-out) job search. It's reliable today but LinkedIn can rate-limit
  GitHub's servers at times; when that happens those runs just skip LinkedIn (company sites still work).
- **Bayt, GulfTalent, Tanqeeb, NaukriGulf and Daleel Madani** block automated readers (Cloudflare / AWS bot checks).
  The bot does not try to get around that; they're `enabled: false` in `config.yaml`, and most of their jobs also
  appear on LinkedIn. If a source starts blocking, the health report lists it under "blocked".
- **LinkedIn** searches use the country id `geo_id: 101834488`. A plain `location: Lebanon` returns Lebanon,
  Pennsylvania.
- Career pages built entirely in JavaScript with no standard job system can't be read; they show `0 jobs` in
  `state/health.json`. For those, add a better `careers:` URL or rely on LinkedIn.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The bot commits its state on every run, which
  counts as activity, but if you ever see it stopped, re-enable it in the Actions tab.
- Usage: about 10–15 GitHub Actions minutes/day, well inside the free 2,000 min/month for private repos.

## Tests

`pip install pytest && python -m pytest -q`: 182 tests, all offline (httpx.MockTransport). They include end-to-end runs
(fake sites + fake Telegram) that check the first-run summary, cross-source de-duplication, "nothing new → nothing
sent", job lists, domain grouping, the summary line, and the /pause, /resume, /mute, /openings and /health commands.
