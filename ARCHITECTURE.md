# Job Hunter — Architecture

> A Telegram bot (**@openings_radar_bot**) that watches LinkedIn for new jobs and sends each user the
> ones that fit **their** resume and filters, with a match %.
> Visual version: [`docs/architecture.html`](docs/architecture.html) (open it in a browser).

---

## 1. What it does

1. A user opens the bot and sends `/start`. Depending on `ACCESS_MODE`, they're either let in straight away or wait for an admin to approve them.
2. They send their **resume** (PDF / DOCX / TXT). The bot pulls out their skills, years of experience and job titles, and suggests search keywords.
3. They set **filters** from the ⚙️ menu: keywords, locations, date posted, experience level, job type, on-site/remote/hybrid, Easy Apply, **match threshold**, max years a job may ask for, title words / companies to skip, max applicants, and quiet hours.
4. Every `SCAN_EVERY_MINUTES` (default **3**), the bot searches LinkedIn for every user's keywords × locations, newest first. It scores each new job against that user's resume and sends the ones at or above their threshold (default 0 = everything).
5. Each alert shows the match %, the skills they have, the skills the job also wants, and buttons: 🔗/⚡ Open · ✅ Applied · ⭐ Save · 🙈 Hide · 🤝 Referral message.

---

## 2. Components

```
                ┌──────────────── Docker container "job-hunter" (restart: unless-stopped) ────────────────┐
 Telegram  ◄──► │  app/bot.py        handlers, menus, approval flow, Clear chat, background jobs          │
 users          │     │  app/ui.py   texts + keyboards (pure, testable)                                     │
                │     ▼                                                                                   │
                │  app/scanner.py    the scan cycle: plan searches → fetch → match → queue                │
                │     │        │                                                                          │
                │     ▼        ▼                                                                          │
 LinkedIn  ◄─── │  app/linkedin.py   public jobs-guest endpoints, polite delays, stop at first 429/refusal │
 (public,       │  app/matcher.py    hard filters + score 0-100                                           │
  no login)     │  app/resume.py     PDF/DOCX/TXT → text → skills, years, titles, keyword ideas           │
                │  app/skills.py     shared skill taxonomy (~110 skills with aliases)                     │
                │  app/filters.py    per-user Filters + LinkedIn Query (URL params, shared key)           │
                │  app/db.py         SQLite (WAL)          app/storage.py  per-user resume folders        │
                │  app/admin.py      CLI used by the `jobhunter` command                                  │
                │  app/ai.py         client for the Claude worker ───────────────┐                         │
                └───────────────────────────── ./data (volume) ──────────────│────────────────────────────┘
                                                   jobhunter.db · users/<id>/ · logs/ · heartbeat
                ┌──── Docker container "job-hunter-ai" (internal network only, no published port) ─┐
                │  ai/server.py  stdlib HTTP server  →  `claude -p` (Claude Code CLI, headless,     │
                │                Sonnet 5.5, ALL tools off, JSON schema)  →  Claude (your plan)     │
                └───────────────────────────────────────────────────────────────────────────────────┘
```

| File | Responsibility |
|---|---|
| `main.py` | Logging (stdout + `data/logs/bot.log`, rotated **hourly**, kept **12 h**), DB init, starts polling |
| `app/config.py` | Server-wide settings from `.env` (token, admins, access mode, scan interval, delays) |
| `app/bot.py` | All Telegram handlers, access control, filter menu, resume upload, delivery, Clear chat, jobs |
| `app/ui.py` | Every text and keyboard the user sees (no I/O → unit-tested directly) |
| `app/scanner.py` | One scan cycle; cooldown after rate limits; re-scoring after filter/resume changes |
| `app/linkedin.py` | HTTP client + HTML parsers for search results and job details |
| `app/matcher.py` | `evaluate()` → `Match(ok, score, reason, matched, missing, years)` |
| `app/resume.py` | Text extraction, experience years, titles, keyword suggestions |
| `app/skills.py` | Skill taxonomy used by **both** resume parsing and job matching |
| `app/filters.py` | `Filters` dataclass (stored as JSON per user), `Query` (one LinkedIn search), parsers |
| `app/db.py` | SQLite schema + queries |
| `app/storage.py` | `data/users/<telegram_id>/` folders |
| `app/referral.py` | Job-specific referral request messages (template-based) + LinkedIn people-search links |
| `app/admin.py` | `python -m app.admin users / approve / block / make-admin / stats / reset-cooldown / ai-*` |
| `app/apply_profile.py` | 📝 form data: `ApplyProfile`, strict `from_form()`, `guess_from_resume()`, `for_claude()` |
| `app/apply_sites.py` | Known apply sites (login / public), modes, `site_for(url)` |
| `docs/apply-form/index.html` | The Telegram Mini App form (static, GitHub Pages) |
| `app/ai.py` | Claude judge client: `AIClient.judge()`, strict `parse_verdict()`, cache key, AI health status |
| `ai/server.py` | The Claude worker (own container): `GET /health`, `POST /judge` → `claude -p` with tools disabled |
| `ai/Dockerfile` | `node:22-slim` + Python 3 + pinned `@anthropic-ai/claude-code` |

---

## 3. LinkedIn access

* It uses LinkedIn's **public, logged-out** endpoints, the same ones linkedin.com/jobs uses for visitors who aren't signed in:
  * search: `https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=…&location=…&f_TPR=r86400&sortBy=DD&start=0` (10 jobs per page)
  * detail: `https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/<id>`
* **No account or cookies are used, so no account can be blocked.**
* Filter codes are LinkedIn's own:

| Filter | Param | Values |
|---|---|---|
| Date posted | `f_TPR` | **`live` (default) → searches `r3600`, and the bot keeps only jobs ≤ `LIVE_MAX_AGE_MINUTES` (30) old** · `r3600` 1 h · `r21600` 6 h · `r86400` 24 h · `r604800` week · `r2592000` month |
| Experience level | `f_E` | 1 Internship · 2 Entry · 3 Associate · 4 Mid-Senior · 5 Director · 6 Executive |
| Job type | `f_JT` | F Full-time · P Part-time · C Contract · T Temporary · I Internship · V Volunteer · O Other |
| Work type | `f_WT` | 1 On-site · 2 Remote · 3 Hybrid |
| Easy Apply | `f_AL` | `true` (**on by default**) |
| Sort | `sortBy` | `DD` (newest first, always) |

* **Being polite** (LinkedIn returns HTTP 429 to clients that are too fast):
  * a random 2–5 s pause before every request, with rotating browser user agents;
  * on the **first** 429 / 999 it stops the cycle, with no retries: retrying a server that just said "slow down" makes its block last longer;
  * a **refused connection** (`httpx.ConnectError` / `ConnectTimeout`, `linkedin.Refused`) is treated the same way. The logs showed "All connection attempts failed" right after 429s while Telegram still worked, so LinkedIn was dropping the connection; before, it counted as a network blip and the next cycle retried 3 min later. A read timeout is still a normal network error;
  * the whole scanner then **cools down** for 10 → 20 → 40 → 60 min, and resets after a clean cycle;
  * **early resume:** halfway through a cooldown (`cooldown_probe_at`, 5 min into a 10 min pause) the next cycle is allowed **one test request**. If LinkedIn answers, the pause ends and the cycle carries on ("▶️ resumed early"); the pause length only resets after a fully clean cycle, so a 429 right after the test still doubles the next pause. If not, the pause doubles and the next test is halfway through that one;
  * **Health guard (rules, always on):** the 3rd rate limit within an hour (`LINKEDIN_REST_AFTER`) turns the pause into a **rest** of `LINKEDIN_REST_HOURS` (default 3): no LinkedIn request at all, not even test requests, so LinkedIn's count for the IP clears completely, then a fresh start with small pauses again. `jobhunter rest [hours]` starts one by hand, and `jobhunter reset-cooldown` ends it. The watchdog alert and `/alive` say it's resting and why;
  * **🩺 LinkedIn watcher (`app/linkedin_watch.py`, Claude):** every `LINKEDIN_WATCH_MINUTES` (default 15), and right after any rate limit (at most every 5 min), the bot sends Claude (`POST /linkedin-watch` on the worker, no tools) the full picture:
    * what the scanner does and must never do (no proxies, other IPs, accounts or fake browsers: waiting is the only remedy);
    * the current pause / rest state;
    * the last 6 h of scans in 15-min buckets (ok / 429 / refused / network error / idle, requests, new jobs);
    * its last 8 decisions, each with what happened in the 30 min after it, so it learns what worked.

    Claude picks **one** action: `none`, `pause` N min (5–90, one test request halfway), `rest` N h (1–6) or `resume` now. Anything else is rejected (`clean`), and values are clamped to those bounds. The bot applies it and messages the admins with what it did and why (`none` is silent unless Claude flags something). The last 20 decisions are kept in `meta.watch_log`. If Claude is unavailable, the rule-based guard above still works on its own. `jobhunter watch` runs one check by hand;
  * `SCAN_EVERY_MINUTES` can't go below 2. **"Every second" isn't possible:** LinkedIn would block the server's IP within minutes. Every 5 min, newest first, gets alerts out a few minutes after posting.

---

## 4. The scan cycle (`app/scanner.py`)

```
every SCAN_EVERY_MINUTES ──► plan ──► search ──► queue per user ──► details ──► match ──► deliver
```

1. **Plan.** For each active, unpaused user, `queries_for(filters)` gives one `Query` per **keyword group** × location. Keywords are joined with OR, `KEYWORDS_PER_SEARCH` (default 4) to a search: `"AI Engineer" OR "LLM Engineer" OR …`, so 7 keywords cost 2 requests a cycle instead of 7 (the main cause of LinkedIn 429s). Each new job is tagged with the keyword its title belongs to (`Query.term_for`, using `matcher.title_relevance`), which the alert shows as "via …"; matching itself still uses all the user's keywords. A single-keyword group keeps the plain keyword, so its key is unchanged. `KEYWORDS_PER_SEARCH=1` restores one search per keyword. Queries with the same `key` (a hash of keyword, location and LinkedIn filters, case-insensitive) are **merged**, so 10 users searching "AI Engineer / India / 24 h" cost one request.
   * If a user joins a search that has already run for others, the jobs that search found in its date window are back-filled to them.
2. **Search.** Least-recently-run searches go first. A page is fetched (newest first), and job IDs the search hasn't seen before (`query_seen`) are "new". Paging stops at the first page with an already-seen job, or a short last page. A brand-new search reads up to `PAGES_FIRST_SCAN` pages (30 jobs).
3. **Queue.** Every new job ID becomes a `deliveries` row with status `waiting` for every user of that search.
4. **Details.**
   * For each `waiting` row, excluded title words are checked first (no request wasted).
   * Otherwise the full description is fetched **once** and cached in `jobs`, so other users reuse it.
   * A cycle fetches at most 60 descriptions; the rest stay `waiting` for the next cycle.
   * After 3 failed fetches, the job is scored on its title only.
5. **Match.** A duplicate check runs first (same title + company sent in the last 7 days, i.e. reposted in another city). Then `matcher.evaluate()` runs, and the row becomes `pending` (with score) or `rejected` (with a reason code).
6. **Deliver.** Every 60 s (also *while* a scan is still running, with its own lock so nothing is sent twice) and right after a cycle, the bot sends `pending` rows best score first, up to `MAX_PER_CYCLE` per user. It skips paused users and users in their quiet hours.
   * If a user has blocked the bot (Forbidden), they're auto-paused.

If a user changes their filters or resume, `reevaluate_user()` re-scores their recent `pending` and `rejected` rows **from the cache, with no new requests**. For example, lowering the threshold sends the newly qualifying jobs right away.

---

### 📍 Location: Delhi NCR (default) and location names
* LinkedIn geocodes free text, and sometimes gets it wrong: **"Delhi NCR" returns jobs in Lansing, Michigan (USA)**. "New Delhi, Delhi, India" returns Delhi, Gurugram, Noida and Gurgaon.
* `filters.DEFAULT_LOCATION = "New Delhi, Delhi, India"`, shown to users as "Delhi NCR (Delhi, Gurugram, Noida)".
* `normalize_location()` turns what users type (Delhi NCR, NCR, Gurgaon, Bangalore, Mumbai…) into LinkedIn's exact strings via `LOCATION_ALIASES`. Unknown text is passed through unchanged. **When you add a city, add it to the aliases and test it.**
* A one-time migration (`migrate_location_default`) moved users from the old "India" default to Delhi NCR.

### ⚡ Easy Apply only (default)
* `Filters.easy_apply` defaults to **True**, so searches send `f_AL=true`.
* The job page is also checked: `linkedin.detect_easy_apply()` looks for the `public_jobs_apply-link-simple` marker (Easy Apply) or `…-offsite` (company site), stored as `jobs.easy_apply`.
* Alerts show **⚡ Easy Apply** with an "⚡ Easy Apply on LinkedIn" button, or **🌐 Applies on the company's website**.
* Users turn it off in ⚙️ Filters → ⚡ Easy Apply only.
* A one-time migration (`migrate_easy_apply_default`) turned it on for existing users.

### ⚡ Just posted (live) — the default
The bot's main job is to send jobs **the moment they're posted**:

* **Date posted defaults to `live`.** LinkedIn is searched for the past hour, newest first, every 3 minutes, and only jobs whose LinkedIn age is ≤ 30 min are sent. In practice they arrive minutes after posting, limited by LinkedIn's indexing and the 3-minute interval.
* **A brand-new search doesn't flood you with old jobs.** Anything older than 30 min is rejected (`old`) without fetching its description.
* **Users can widen it** in ⚙️ Filters → 🕒 Date posted (past hour / 6 h / 24 h / week / month), and then the age cut-off is off.
* **One-time migration on start** (`migrate_live_default`): users still on the old 24 h default are moved to live, and their queued older jobs are dropped.
* **Quiet at night** is expected, because few jobs are posted then.

## 5. Matching & score (`app/matcher.py`)

**Hard filters**: a job is skipped, with the reason stored, if any of these apply:

| Code | Rule |
|---|---|
| `not_easy_apply` | Easy Apply only is on (the default) but the job page's apply button goes to the company site (`public_jobs_apply-link-offsite`) |
| `old` | ⚡ live mode (the default): the job was posted more than `LIVE_MAX_AGE_MINUTES` ago, judged from LinkedIn's "x minutes ago" and stored as `jobs.posted_at`. This is checked **before** the description is fetched. Jobs of unknown age are kept |
| `title` | title contains an excluded word (whole word; default: senior, sr, lead, principal, staff, architect, manager, director, head, vp) |
| `company` | company matches an excluded company |
| `applicants` | more applicants than the user's max |
| `years` | the minimum years the job asks for > allowed (auto = your years + 2, or a fixed number, or "any") |
| `fresher` | the job's upper bound + 1 < your years (e.g. "0-1 years" when you have 3) |
| `unrelated` | the title shares nothing with your keywords **and** the description covers < 40% skills |
| `duplicate` | same title + company already sent in the last 7 days |
| `threshold` | score < your match threshold |

**Score (0–100)**

```
score = 65 × skill coverage + 20 × title relevance + 15 × experience fit
```
* **Skill coverage**: the taxonomy skills found in the job title and description. A skill named in the title, or mentioned twice, counts ×2. Coverage = the weight of those skills that are on your resume ÷ the total weight.
  * Short descriptions (total weight < 4) are pulled toward 40% so that one keyword can't look like a perfect match.
  * A description that names no tech skills gets 25%.
* **Title relevance**: the best overlap between the title and any of your keywords, after normalising (AI = Artificial Intelligence, GenAI = Generative AI, back-end = backend, node.js = node, SDE = software…). Generic words like engineer/developer are ignored. Implications count, e.g. LLM → AI.
* **Experience fit**: 1.0 if the job asks for ≤ your years, otherwise −0.3 per extra year.
* **No resume yet**: no score. Jobs are still sent if their title fits your keywords.

Required years come from the description. It recognises "2-4 years", "3+ yrs", "minimum 5 years", "two years of experience", and takes the **largest minimum** ("5+ years overall, 2 years of Kafka" → 5+).

---

### 🤖 Claude judge (`app/ai.py`, `ai/server.py`)

**Claude looks first; the keyword match is only the fallback.** Claude reads every job that passed the user's own
hard filters, the way a recruiter would, including the keyword "near misses" the formula would have dropped.

* **Who gets it:**
  * admins, plus users an admin allows with `/ai allow <id>` or `jobhunter ai allow <id>`. It spends the owner's
    Claude plan, so it's not on for everyone;
  * the user must have a resume and must not have switched it off (`Filters.ai_judge`, ⚙️ Filters → 🤖);
  * the server needs `AI_URL`, which `docker-compose.yml` sets to `http://ai:8787`, plus a Claude login in
    `.env`.
* **What Claude sees:**
  * keyword matches, and the keyword **near misses** (`scanner.near_miss`): `threshold`, and `unrelated` jobs
    that share at least one skill or title word with the resume;
  * never the user's hard filters: excluded title words or companies, too many applicants, years/fresher, Easy
    Apply only, too old, duplicates. A "Sales Executive" with nothing in common never costs a call.
* **Flow:**
  * `scanner.judge(hold=True)` puts those rows in **`ai_wait`**, keeping the keyword verdict in
    `details["kw"] = {ok, reason, code}`, so nothing is sent before Claude has seen it;
  * step 3 of the cycle (`Scanner.ai_review`) sends each `ai_wait` row to the worker. That's at most
    `AI_MAX_PER_CYCLE` (20) new calls per cycle; the rest wait for the next cycle.
* **Verdict:** `{score 0-100, verdict strong|good|stretch|skip, why, missing_skills, seniority_ok}`, strictly
  validated by `parse_verdict`.
  * `skip` → rejected with code **`ai_skip`**;
  * a score below the user's threshold → `threshold`;
  * otherwise `pending`, with Claude's score replacing the keyword score. The alert shows `🤖 Claude: 82% ·
    Strong fit` plus the *why*;
  * every alert says where it came from: **"✅ Reviewed by Claude"** or **"⚙️ Keyword match"** (plus "Claude
    didn't review this one: it was unavailable" when it fell back). The user's 🎯 threshold is compared with
    Claude's score when Claude reviewed the job, otherwise with the keyword score;
  * when the keyword match had said no, the alert adds "🔍 Found by Claude: the keyword match had missed this
    one" (`details["ai_rescued"]`).
* **Cache:** `ai_verdicts(job_id, phash)`, where `phash` = sha1(resume text, targets, years). A job is judged once
  per resume, re-scoring after a filter change reuses it, and two users with the same resume share it.
* **Never blocks alerts:** if the worker is offline, busy, over its hourly budget (`AI_MAX_CALLS_PER_HOUR`, 120) or
  returns something invalid twice, or a row has waited `AI_WAIT_MAX_MINUTES` (90) behind the per-cycle cap:
  * the keyword verdict decides: a keyword match goes out with the tag "keyword match — Claude unavailable",
    a keyword reject stays rejected with its keyword reason;
  * no more calls are made for the rest of that cycle;
  * the review also runs during a LinkedIn cooldown.
* **Health:**
  * the state is kept in meta keys `ai_last_ok`, `ai_last_error` and `ai_failing_since`;
  * 🟢 Is it working? shows a 🤖 line;
  * the admin watchdog alerts after 30 min offline (budget limits don't count);
  * `/ai` (admin) shows the worker, the login, calls used this hour and who has AI.
* **Safety:**
  * the worker runs `claude -p --tools "" --strict-mcp-config --setting-sources "" --no-session-persistence
    --json-schema …`, so it has no tools at all;
  * the job text is sent on stdin, inside `<job>` tags, and the system prompt says to treat it as data only;
  * the container is read-only with `/tmp` as tmpfs, runs as the host UID and publishes no port;
  * it only gets the Claude variables from `.env`, never the Telegram token;
  * nothing is logged except one line per request (no resume text).
* **Login** (`ai/server.py: auth_source`, first that exists):
  1. **the host's own Claude Code login.** `docker-compose.yml` mounts `~/.claude` (or `CLAUDE_DIR`) at
     `/claude-host`. At start `prepare_home()` links `$HOME/.claude` to it and gives Claude an empty
     `$HOME/.claude.json` in the tmpfs, so the worker uses the same account and plan as `claude` on the server,
     and the only thing it writes to the host folder is the shared token refresh;
  2. `CLAUDE_CODE_OAUTH_TOKEN` in `.env`, from `jobhunter ai login` (`claude setup-token`);
  3. `ANTHROPIC_API_KEY`.

  `/health` reports `auth_source` (host / token / api_key). Claude's own settings files are still ignored
  (`--setting-sources ""`), so a plugin or hook of the host never runs inside the worker.

### 🤝 Referral messages (written by Claude)

* For admins and AI-allowed users with a resume, **🤝 Referral message** asks Claude straight away. There's no
  question first: the messages start "Hi [Name]," for the user to fill in.
* The worker's `POST /referral` (no tools) gets the resume text, the years, the user's name and the job (inside
  `<job>` tags, as data only). It returns `{note, message, followup, subject}`. `ai.parse_referral` validates it,
  and `ai.fit_note` keeps the connection note ≤ 200 characters, cut at a word.
* The answer comes with the same 🔎 People / Recruiters search buttons. A `user_data["referring"]` guard stops
  double taps.
* **Fallback:** if Claude is off for the user, offline or invalid, the template messages from `app/referral.py`
  are sent (with a one-line note when Claude failed), so the button always answers.
* The API also accepts an optional `person` ("Priya, SDE-2 there"), which the bot doesn't use for now.

### 📝 Application form (Telegram Mini App) and ✍️ Prepare

**The form.**
* It's a static page, `docs/apply-form/index.html`, published by GitHub Pages
  (`FORM_URL`, default `https://harsh-1000.github.io/job-hunter/apply-form/`).
* `/form` or the menu button 📝 Application form sends a **reply-keyboard** `web_app` button. Only that kind of
  button can send data back to the bot.
* Pre-fill: the current answers are sent in the URL **`#d=<base64url JSON>`**. Browsers never send the hash
  to a server, so GitHub only serves the empty page. The first time, the answers are guessed from the resume
  (`apply_profile.guess_from_resume`: name, email, phone, LinkedIn/GitHub links, years).
* **Save** calls `Telegram.WebApp.sendData(json)`, which is at most 4096 bytes and is checked in the page and
  in the bot. The bot receives `web_app_data`, and `apply_profile.from_form()` validates it strictly:
  * lengths, email and phone patterns, https-only links, number ranges;
  * notice / yes-no enums, known sites and modes only;
  * consent is required for any site that isn't Off.
* Fields, in sections like real job forms:
  * **About you:** name, email, phone, city, PIN code, date of birth, links;
  * **Experience:** total and relevant years, then **a list of jobs** (`+ Add experience`, up to 6: company,
    title, type Full-time / Internship / Contract / Part-time / Freelance, location, start and end month or "I
    work here now", what you did ≤ 200 characters). `current_company` / `current_title` are derived from the
    "I work here now" entry. Then notice period and current / expected CTC;
  * **Preferences:** preferred locations, work mode, relocation, sponsorship, work authorisation;
  * the rest below.
  Repeatable lists share one generic `makeList()` in the page.
* Other fields: profile (headline, key skills, summary, languages), **education: a list of up to 6 entries** (`+ Add education` / `✕ Remove`; each has level PhD / Master's /
  Bachelor's / Diploma / Class XII / Class X / Other, degree, college or board, start and end year, CGPA or %;
  forms saved before this load into the list via `_old_education`), gender and disability (both optional, "prefer not to say"), default answers.
  `for_claude()` leaves out email, phone, PIN code, date of birth and disability.
* **Whose form it is:** the form has no Telegram ID field, on purpose. Telegram attaches the sender to every
  `web_app_data` message, and the bot saves to `update.effective_user.id`, so a page can't save to someone else's
  account. The page only *shows* "Saving to your bot account: name · Telegram ID" (from the `#d=` data).
* Stored in `data/users/<id>/apply_profile.json` (0600) and deleted by `/deleteme`.
* The page loads only Telegram's `telegram-web-app.js`, has no `fetch`, no storage and no backend. A test checks
  that its field names and site list match `apply_profile.py` and `apply_sites.py`.

**Sites** (`app/apply_sites.py`), each set to Off / Ask me / Auto in the form, plus a daily limit (default 10,
max 25):

| Site | Kind | Notes |
|---|---|---|
| LinkedIn Easy Apply, Naukri, Indeed, Wellfound, GFG Jobs | `login` | the user's own account; CAPTCHAs / Cloudflare stop Claude and the user gets a "finish here" link |
| Greenhouse, Lever, Ashby (company career sites) | `public` | public application forms, no account |

`site_for(url)` matches by host. It checks the exact host or a sub-domain, so `evilgreenhouse.io` doesn't match.

**🗂 Answer bank: Claude asks you, once.**
* When ✍️ Prepare writes a kit, Claude also returns `unknown_questions`: up to 3 things this job's form will
  very likely ask that neither the resume, the 📝 form nor the saved answers cover (shifts, a certification, a
  bond…). It never asks for passwords, OTPs or ID numbers, and writes "[to confirm]" instead of guessing.
* They're queued in the `questions` table (open → asked → answered / skipped, de-duplicated) and the bot asks
  at most 3 at a time, each as a message with `ForceReply`. Your reply (or plain text when only one question
  is waiting) is saved to `data/users/<id>/answers.json` (0600, newest 100, same question replaces the old
  answer). `skip` closes it.
* Every later Prepare (and auto-apply) gets the saved answers inside `<saved_answers>`. `/answers` lists them
  with 🗑 buttons. `/deleteme` removes them.

**🔐 Signing in from a phone: `/signin`** (`login/server.py`, the `login` container):
* `/signin` (AI-allowed users) shows each login site with ✅ / Sign out. Tapping a site makes the bot ask the
  `login` service's **internal** API (`http://login:8791`, never published) for a ticket and send a **single-use
  link** `SIGNIN_PUBLIC_URL/s/<token>` (32 random bytes, 10 minutes, one browser).
* The link page streams a fresh **headless Chromium** (CDP `Page.startScreencast`, JPEG over a websocket) sized
  to the phone, on the site's real login page. Taps become touch events, drags scroll, and a typing bar sends
  text and Enter / ⌫ / Tab. The user logs in themselves, OTP and CAPTCHA included, then taps **✅ I'm signed in,
  save**.
* The service keeps **only that site's cookies** and hands them to the bot **exactly once** (`GET
  /tickets/<token>`); the bot's `signin_poll` job (every 5 s, up to 11 min) stores them with
  `storage.save_session` (0600 / 0700). The browser and its profile are deleted at once.
* Guard rails: the remote browser may open only the site plus sign-in and CAPTCHA providers (`ALLOWED_EXTRA`:
  Google, Apple, Microsoft, reCAPTCHA, hCaptcha, Cloudflare); other pages are blocked with CDP `Fetch`. At most
  `LOGIN_MAX_BROWSERS` (2) at once, swept on expiry. One live ticket per user + site. No access log (URLs carry
  tokens). Strict CSP, `no-store`, `X-Frame-Options: DENY`.
* Isolation: the `login` container has **no volumes**, no bot token and no data, runs read-only as the host UID
  with a tmpfs `/tmp`, 1.5 GB memory cap. Only port 8790 (the page) is published, and only on `127.0.0.1`.
* **Public address:** `jobhunter tunnel on` runs `tailscale funnel --bg 8790` and writes
  `SIGNIN_PUBLIC_URL=https://<machine>.<tailnet>.ts.net` to `.env`. Funnel is a stable HTTPS name on Tailscale,
  so ngrok isn't needed. Only `/s/<token>` pages exist on that address. `jobhunter tunnel off` removes it.

**🔐 Signing in on the server's own screen** (`jobhunter connect <site> [user id]`, `scripts/connect_site.mjs`):
* These sites have no sign-in for outside apps, so there is no token to request. The bot **never asks for a
  password**: a password page of ours would be an account-takeover risk for every user, and automated logins trip
  the sites' OTP / CAPTCHA checks anyway.
* Instead, on the server's desktop, `jobhunter connect naukri` opens Google Chrome with a fresh throw-away profile
  on the site's **real** login page (`SITES[k]["login_url"]`). The user logs in there themselves, OTP and
  CAPTCHA included, then presses Enter in the terminal.
* The script reads the cookies over Chrome's local DevTools port (`127.0.0.1` only), keeps **only that site's
  cookies** (`hosts`), and saves them in Playwright *storage state* format to
  `data/users/<id>/sessions/<site>.json` (dir 0700, file 0600, atomic). Then Chrome is closed and the temporary
  profile deleted. With no site cookies, nothing is saved.
* `storage.session_status()` reports only the date saved, the cookie count and the latest expiry (never values).
  The form shows "🔐 Signed in (saved …)" or the `jobhunter connect <site>` command per site, and so does the
  summary after saving. `jobhunter connections [id]` lists them; `jobhunter disconnect <site> [id]` deletes one;
  `/deleteme` removes the whole folder.
* The saved sign-in is for auto-apply (next phase): it will be loaded only into the apply browser, never sent to
  Claude as text.

**✍️ Prepare application** is a button on every job, for admins and AI-allowed users.
* The worker's `POST /prepare` also runs with no tools. It gets the resume text, `ApplyProfile.for_claude()`
  (which leaves out email and phone) and the job.
* It returns `{cover_note, answers[{question, answer}], highlights[3], referral_note ≤ 200}`, validated by
  `ai.parse_kit`.
* The kit is cached in `ai_prepared(user_id, job_id)`.
* `ui.prep_messages` splits it into messages of ≤ 3800 characters and never splits a copy block.

### 🌍 Worldwide (`app/world.py`): a separate feature, off by default

AI and backend engineer jobs for **0–2 years** of experience, from anywhere. It runs **next to** the LinkedIn
scanner and shares nothing with it except the Telegram send lock and the Claude worker: own tables
(`world_jobs`, `world_deliveries`), own schedule (`WORLD_SCAN_EVERY_MINUTES`, default 30), own alerts
(🌍 header, `w:` buttons). Its settings (`Filters.world_scan / world_roles / world_where`) are saved without
re-scoring the LinkedIn queue. Each user turns it on in `/world`.

* **Sources (public job APIs only; no logins, no page scraping, no proxies):**
  * company job boards on Greenhouse (`boards-api.greenhouse.io/v1/boards/<t>/jobs`), Lever
    (`api.lever.co/v0/postings/<t>`) and Ashby (`api.ashbyhq.com/posting-api/job-board/<t>`): a seed list of ~45
    tech / AI companies in `world.BOARDS`, plus `WORLD_BOARDS=greenhouse:x,lever:y` in `.env`. Each board is read
    every 3 h. A board that answers 404 is skipped for 7 days and listed for admins in `/world`.
  * Remotive (every 6 h, their limit is ~4 a day), Remote OK and Arbeitnow (every 2 h). Alerts link back to
    them and name them ("via Remote OK"), as their terms ask.
  * At most 15 requests a cycle, 1.5 s apart, with an honest `User-Agent`.
* **Cheap first pass (no Claude):** `title_role()` keeps engineering titles that look AI/ML/LLM or
  backend/software/platform, and drops senior / staff / lead / manager / architect / III / intern. Posts older
  than 14 days are dropped.
* **Claude reads each new job** (`POST /world` on the worker, 6 jobs per call, no tools, JSON schema): role
  (ai / backend / other), `min_years`, `entry_level_ok` for 0–2 years, where (remote_global / remote_region /
  onsite), `open_to_india`, `visa` sponsorship, score 0–100 and one line why. One verdict per job, shared by
  every user. At most 3 calls a cycle, so the LinkedIn judge keeps priority on the shared hourly budget.
  Answers are validated (`clean_verdict`); a mangled one is decided by the rules.
* **Rules fallback** (`rule_verdict`): when Claude is off, or a job waited 2 h, years are read with a regex,
  visa / region wording is matched, and unknown stays unknown. Alerts say "⚙️ Rule match" instead of
  "✅ Reviewed by Claude".
* **Per user** (`fits_user`): the role is one of theirs, the level fits 0–2 years, Claude's score is ≥ 50, and
  "Where" is either *open* (default: remote open to India, an Indian office, or visa sponsorship), *remote*
  (remote open to India only) or *any*. Switching on back-fills the last day. At most 5 alerts per user per cycle;
  quiet hours apply.

## 6. Resume handling & the per-user folder

**Parsing** (`app/resume.py`, all local, nothing is sent anywhere):
* **Text**: `pypdf` (first 10 pages), `python-docx` (paragraphs + tables), or UTF-8 text. Scanned or empty files are rejected with a hint.
* **Skills**: `skills.find_skills()`, the same taxonomy the matcher uses. Ordered by number of mentions.
* **Experience years**:
  * Date ranges such as `Jan 2024 – Present`, `03/2021 - 02/2023` and `Feb '24 – Nov 2024` are collected. Lines that look like education (university, B.Tech, CGPA…) are skipped.
  * Overlapping ranges are merged, so two jobs at once aren't double-counted, and the months are summed.
  * Fallback: "X+ years of experience". The user can override it with `/years`.
* **Keyword suggestions**: from skill categories (3+ AI skills → AI Engineer, Generative AI Engineer, LLM Engineer; backend → Backend Developer, Software Engineer; Node.js → Node.js Developer…) plus the job titles found in the resume, up to 6. They're applied automatically on the first upload if the user has no keywords yet.

**Storage** (`app/storage.py`):
```
data/users/<telegram_user_id>/      0700
    resume.pdf | resume.docx | resume.txt   the file the user sent (only the latest; a new upload replaces it)
    resume.txt.extracted                    the extracted plain text
    profile.json                            the parsed profile (skills, years, titles, keyword ideas)
```
* The folder name is the **numeric Telegram user ID**. Telegram authenticates it and it never changes, so a handler can only ever reach the sender's own folder. `user_dir()` refuses anything that isn't an int, so no path tricks are possible.
* Files are written atomically (temp file + rename) with mode 0600.
* The parsed profile is also stored in `users.resume` (JSON) so scans don't read files.
* 🗑 Delete my resume (button) removes the folder. `/deleteme confirm` removes the folder, the DB rows and the chat messages.

---

## 7. Data model (`data/jobhunter.db`, SQLite WAL)

| Table | Key | What |
|---|---|---|
| `users` | `id` (Telegram user ID) | chat_id, name, `status` pending/active/blocked, `is_admin`, `ai_allowed`, `filters` JSON, `resume` JSON, `paused`, `last_manual_scan` |
| `jobs` | `id` (LinkedIn job ID) | title, company, location, url, posted, `posted_at` (UTC, from "x min ago"), description, criteria, applicants, seniority, `detail_status` none/ok/failed |
| `query_seen` | (`qkey`, `job_id`) | which jobs each search has returned (for paging) |
| `query_state` | `qkey` | last run, run count |
| `user_queries` | (`user_id`, `qkey`) | searches a user is attached to (for back-fill) |
| `deliveries` | (`user_id`, `job_id`) | `status` waiting → [ai_wait] → pending → sent → applied/saved/hidden, or rejected · `score`, `reason`, `reason_code`, `details` JSON (match breakdown), `message_id` |
| `messages` | (`chat_id`, `message_id`) | every message in each chat with `kind` ui/job/user, for Clear chat |
| `meta` | `key` | cooldown (`cooldown_until`, `cooldown_minutes`, `cooldown_probe_at`), last cycle summary, `alert_open` (watchdog) |
| `cycles` | — | one row per scheduled scan: ts, searches, listings, new_jobs, matched, error (kept 2 days) |
| `ai_verdicts` | (`job_id`, `phash`) | Claude's verdict JSON per job + resume hash (kept 30 days) |
| `world_jobs` | `uid` (`source:board:id`) | 🌍 worldwide posts from public job boards + the verdict JSON (Claude or rules), kept 30 days |
| `world_deliveries` | (`user_id`, `uid`) | 🌍 which worldwide job went to whom: pending → sent / hidden |
| `ai_prepared` | (`user_id`, `job_id`) | ✍️ Prepare kit JSON (kept 30 days, deleted with the user) |

**Pruning** (every 12 h): deliveries older than 30 days are removed, except applied and saved ones. So are unreferenced jobs older than 30 days, search history older than 35 days, and message IDs older than 3 days.

---

## 8. Telegram UX

**Main menu** (persistent keyboard): 🟢 Is it working? · 🔍 Find jobs now · ⚙️ Filters · 📄 My resume · 📊 Status · ⭐ Saved · 💡 Insights · ⏯ Pause / Resume · 🧹 Clear chat · ❓ Help

**Commands**: `/start /intro (/tour /guide) /help /scan /filters /resume (/cv) /titles /addtitle … /keywords … /location … /threshold N /years N /saved (/applied) /insights /status /pause /clear /deleteme`. Admin only: `/users /approve <id> /block <id>`.

* **Job titles menu** (⚙️ Filters → 🔎 Job titles / keywords, or `/titles`): it lists the current titles with ❌ to remove
  each one, ➕ Add titles (appends, case-insensitive dedupe), ✏️ Replace all, and 📄 Add resume suggestions. Up to
  `MAX_KEYWORDS` = 10 titles. `/addtitle A, B` adds and `/keywords A, B` replaces.
* **Filters menu** (inline):
  * multi-select toggles for experience level, job type and work type;
  * single-select for date posted;
  * presets plus a custom value for the threshold and max years;
  * free-text prompts for keywords, locations, excluded words and companies, max applicants, quiet hours and your years.
* **Network blips** (Telegram unreachable for a moment) are logged as one WARNING line, not a traceback.
* **Access**: `ACCESS_MODE=approval` (default). A new user is `pending`, and admins get ✅ Approve / 🚫 Block buttons; the user is told when they're approved. The first user ever becomes admin when `ADMIN_IDS` is empty. `open` mode lets anyone in, up to `MAX_USERS`.
* **Clear chat**: every message the bot sends, and every message the user sends, is recorded in `messages`. 🧹 offers *Clear everything* or *Clear but keep job alerts*. It deletes in batches of 100 with `deleteMessages`, then sends a fresh menu. Telegram only lets bots delete messages from the **last 48 h**; older ones stay, and the user can use Telegram's own "Clear history" for those.
* **Guided tour** (`/intro`, also offered as a 📖 Take the tour button after /start, approval and /help):
  7 pages with ◀️ / ▶️ buttons: what the bot is · sending your resume · filters · how the match % works ·
  job alerts & buttons · every menu button · privacy & tips. Pages live in `ui.INTRO_PAGES`. It works even
  for users still waiting for approval. A test checks every feature and menu button is explained, so **when you add
  a feature, add it to the tour**.
* **🤝 Referral message** (a button on every alert, `ref:<job_id>`). `referral.build()` fills templates with the job (title, cleaned company name, job ID, link, the job's skills that the user has) and the resume (name from the first lines, current role, years). It produces:
  * a **connection note**: the richest variant that fits LinkedIn's 200-character limit;
  * a **full message**, which doubles as a DM or email, plus an email subject;
  * a **follow-up**;
  * buttons to open LinkedIn people search for employees and for recruiters at the company.
  Messages come in `<pre>` blocks, so they're tap-to-copy. It's template-based: no AI, no cost, nothing leaves the server. A user can only generate messages for their own jobs.
* **🟢 Is it working?** (`/alive`, `/working`, `/check`, or the top menu button). `ui.health_verdict()` decides the state from the last `cycles` row:
  * 🟢 hunting: the last scan was ≤ 3 × interval ago;
  * 🟡 slowed down: rate-limit cooldown, or the last scan errored;
  * 🔴 stopped: no scan for > 3 × interval;
  * "just restarted": no scan yet and the bot started recently.
  It also shows the last and next scan, today's numbers for the user (checked / matched / sent / best %, via `db.user_window`), what's being searched, and uptime. The user's own blockers (paused, no titles, no resume) each get a fix button.
* **🌅 Daily report**: 09:00 (TIMEZONE), last 24 h per user: jobs checked, matched, sent, best match, and whether scans ran all day. `Filters.daily_report` (default on) is toggled in Filters.
* **In-bot watchdog** (every 5 min): if there's been no scan for > max(15 min, 4 × interval), a cooldown, or 3 failed scans in a row, every admin gets **one** 🔴 alert. When it's healthy again they get ✅ "back to normal".
* **Insights**: from the last 30 days of the user's matches: the average and best match, the top "missing" skills (what to learn next), their most-wanted skills, and the most active companies.
* **Manual scan**: runs only that user's searches, at most once every `MANUAL_SCAN_COOLDOWN_SECONDS`. It shares a lock with the scheduled cycle.

---

## 9. Deployment

* **Docker** (`Dockerfile`, multi-stage):
  * `base`: dependencies.
  * `test`: copies the code and tests and runs **pytest**. If any test fails, the image doesn't build.
  * `runtime`: depends on `test`, so tests always run.
  * Healthcheck: `data/heartbeat` must have been touched in the last 150 s (the bot touches it every 30 s).
* **docker-compose.yml**:
  * `restart: unless-stopped`, and Docker itself is enabled at boot, so **the bot starts on boot and after crashes**;
  * runs as your host UID/GID, so `./data` stays yours;
  * mounts `./data` and `./.env` (read-only);
  * Docker's own copy of the output is capped at 2 × 1 MB.

### Disk usage / log retention
| What | Limit |
|---|---|
| `data/logs/bot.log*` | rotated every hour, `LOG_RETENTION_HOURS` (12) files kept; an hourly job and each start delete anything older |
| Docker container logs | `max-size 1m`, `max-file 2` → at most ~2 MB |
| Old images / build cache | removed by `jobhunter rebuild` / `jobhunter update` / `jobhunter clean` |
| Database | prune every 6 h: deliveries & jobs > 30 days (applied/saved kept), search history > 35 days, message IDs > 3 days |
| Resumes | one file per user (a new upload replaces the old one) |
* **Server setup** (once): `./scripts/install.sh`. It creates the venv and runs the tests, installs the git hooks, links the `jobhunter` command, and starts Docker.

### Server watchdog (cron)
`scripts/watchdog.sh` runs every 10 min from the user's crontab (`jobhunter watchdog install`, also done by `install.sh`). It covers the case the bot can't report itself: the container stopped, crashed or is unhealthy, or the heartbeat is older than 5 min.
* It runs `docker compose up -d` and sends **one** Telegram alert to `ADMIN_IDS`, or to the admins in the DB, using curl with `--form-string`.
* When things recover, it sends one ✅ message. The open alert is remembered in `data/watchdog.alerted`.

### `jobhunter` command (like `wnc`)
`~/.local/bin/jobhunter → <repo>/scripts/jobhunter`, works from any directory and over SSH:

```
jobhunter health            container, heartbeat, stats, disk, last problems
jobhunter logs | log | errors | scans
jobhunter users | approve <id> | block <id> | make-admin <id> | stats | reset-cooldown
jobhunter start | stop | restart
jobhunter rebuild           rebuild (tests run) + restart     ← after you change code
jobhunter update            git pull + rebuild                ← after pushing from another machine
jobhunter watchdog install  cron check every 10 min (restart + Telegram alert)
jobhunter clean             free space: logs older than 12 h, old images, build cache
jobhunter test | env | backup | shell
jobhunter ai login          optional: a separate Claude token (default: this machine's own `claude` login)
jobhunter ai status | test [id] | allow <id> | block <id> | logs
jobhunter connect <site> [id]   sign in to naukri / indeed / wellfound / gfg / linkedin in Chrome, save the sign-in
jobhunter connections [id] · jobhunter disconnect <site> [id]
```

---

## 10. Tests & quality gates

`tests/` contains about 500 tests. They make no network calls: LinkedIn and Telegram are faked in `tests/fakes.py`, Claude by a `FakeAI` / MockTransport and, for the worker, a fake `claude` binary.

| File | Covers |
|---|---|
| `test_skills_filters.py` | skill aliases (Java≠JavaScript, Go≠"go to"…), Filters JSON, LinkedIn params, query sharing, quiet hours, input parsers |
| `test_resume_storage.py` | PDF/DOCX/TXT extraction, errors, years (merge, education skip, formats), titles, suggestions, per-user folders (perms, replace, isolation, path safety) |
| `test_matcher.py` | required years, title relevance, exclusions, years/fresher rules, threshold, score monotonicity, no-resume mode |
| `test_linkedin.py` | HTML parsing on saved real pages, params sent, stop at first 429 / 999 (no retries), refused connection = rate limit, read timeout stays a network error, last page |
| `test_db.py` | users, deliveries, duplicates, 48 h message window, pruning |
| `test_scanner.py` | full cycles, shared searches, single detail fetch, paging, back-fill, duplicates, pause, rate-limit cooldown & recovery, health guard (3rd limit in an hour → 3 h rest with no requests, old limits don't count, admin rest / reset), early resume after a test request (and doubling when it fails), refused connection → cooldown, no hammering detail fetches, re-evaluation |
| `test_world.py` | 🌍 title pre-filter, all six parsers (and junk), timestamps, extra boards from env, rule and Claude verdict validation, per-user "where" / roles, cycle: Claude decides, bad answer → rules, busy → wait → rules, call cap, missing board skipped a week, per-user queues, LinkedIn tables untouched, delete/prune; AI client + worker route; bot screen, toggles (no LinkedIn re-score), alerts, hide/undo |
| `test_linkedin_watch.py` | 🩺 history buckets, context (about / state / limits), decision validation + clamping (anything else rejected), pause / rest / resume applied, memory with 30-min outcomes and cap, no answer changes nothing, admin message (admins only, `none` silent), check right after a rate limit (max every 5 min), worker prompt / schema / route, CLI, watchdog text for a rest |
| `test_or_search.py` | OR syntax and quoting, groups of 4, 7 keywords → 2 searches, `KEYWORDS_PER_SEARCH=1` = old behaviour, unchanged key for one keyword, per-job "via" keyword, shared OR search, back-fill tagged by keyword |
| `test_referral.py` | every message is job-specific, the note stays ≤ 200 chars even with huge titles, no-resume fallback, name parsing, people-search links, handler + isolation |
| (locations) | `test_skills_filters.py::test_normalize_location`: Delhi NCR → New Delhi string, aliases, pass-through |
| `test_health.py` | health verdicts, `/alive` (healthy / down / slow / cooldown / blockers / restart), cycles table + pruning, user_window, in-bot watchdog (alert once, recover), daily report + toggle, **watchdog.sh run against fake docker/curl** (restart, single alert, recovery, frozen bot, admins from DB) |
| `test_ai.py` | verdict validation (clamp, reject malformed, trim), cache key, payload limits, HTTP client (retry once, no retry on 429/503/400, offline), scanner: ai_wait hold, Claude score, `ai_skip`, threshold, offline release + stop calling, shared cache, not-allowed users, per-cycle cap, no delivery while waiting, review during cooldown; alert/alive/filter UI, `/ai` admin, AI watchdog |
| `test_ai_server.py` | worker command has no tools / no MCP / no settings, job text only on stdin inside `<job>`, empty API key dropped, parse + failure modes, timeout, hourly budget, HTTP API, compose isolation (no port, read-only, no Telegram token) |
| `test_apply_form.py` | form validation (every rule), consent, profile storage 0600 + delete, site host matching, the page (sites/fields match Python, only Telegram's script, no backend), `#d=` URL round-trip, web_app keyboard, `/form` pre-fill from resume, saving / rejecting `web_app_data`, ✍️ Prepare (not allowed, kit + cache, failure, split messages), worker `/prepare` prompt |
| `test_claude_first.py` | near-miss rule (which keyword rejects Claude reads, hard filters never), Claude rescues a keyword reject + alert tag, offline / AI-off / long-wait fallback to the keyword verdict, host-login detection + `prepare_home`, compose mount, referral: note fit, validation, client errors, payload, button → Claude straight away (no question), template fallback when Claude fails or isn't allowed, worker `/referral` prompt + endpoint, sign-ins: status without values, delete, path safety, removal with the user, login URLs on the site, admin `connect-info` / `connections` / `disconnect`, connect script (syntax, cookies of the site only, 0600), form status, new form fields |
| `test_signin.py` | login service with a fake browser: host allow-list, cookie filter, ticket validation, random tokens + one live ticket per site, full flow (page → stream → tap → frame → save → cookies handed over once → link used up), public port has no API, expiry / busy / save-before-login / cancel, sweep; bot `/signin` gates, link button, poll saves 0600 / expiry message, sign out; compose isolation |
| `test_bot.py` | approval flow, admin-only, resume upload, filter buttons & text, job buttons, user isolation, delivery cap/quiet/pause/blocked, Clear chat, /deleteme, manual scan cooldown |

**The tests run automatically:**
1. **pre-commit** and **pre-push** git hooks (`scripts/hooks`, enabled by `git config core.hooksPath scripts/hooks`);
2. **GitHub Actions** (`.github/workflows/tests.yml`) on every push and PR, plus a Docker build;
3. **every Docker build** (`jobhunter rebuild`), so a broken bot is never deployed.

---

## 11. Making changes (checklist)

1. Change the code and **add or adjust tests** next to the feature (see the table above).
2. `jobhunter test`
3. If you changed the behaviour, update this file and `docs/architecture.html`.
4. `git commit` (the hook runs the tests), then `git push` (the hook and CI run them again).
5. `jobhunter rebuild` on the server (the build runs the tests again, then restarts the bot).

**Common extensions**
* *New skill* → `app/skills.py` (+ a case in `test_skills_filters.py::test_find_skills`).
* *New filter*:
  1. add a field to `Filters`, and to `summary()` and `filters_kb()`;
  2. add a handler branch in `on_filter_button` / `apply_text_setting`;
  3. if LinkedIn supports it, add it to `Query` and `Query.params()`;
  4. if it's applied after fetching, add it to `matcher.evaluate()`.
* *Any user-facing feature* → also explain it in `ui.INTRO_PAGES` (the tour) and `ui.HELP`.
* *New menu button* → `ui.MENU_BUTTONS` / `MAIN_KB` plus the `buttons` dict in `bot.build()` (a test checks every button is wired).

## 12. Configuration (`.env`)

| Var | Default | |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | from @BotFather (**never commit `.env`**) |
| `ADMIN_IDS` | empty | comma-separated Telegram IDs; empty → the first /start becomes admin |
| `ACCESS_MODE` | approval | `approval` or `open` |
| `MAX_USERS` | 50 | cap for open mode |
| `SCAN_EVERY_MINUTES` | 3 | min 2 |
| `LIVE_MAX_AGE_MINUTES` | 30 | ⚡ Just posted: max job age (min 5) |
| `PAGES_FIRST_SCAN` | 3 | backlog pages for a new search |
| `MAX_PER_CYCLE` | 10 | alerts per user per cycle |
| `MANUAL_SCAN_COOLDOWN_SECONDS` | 120 | |
| `REQUEST_DELAY_MIN/MAX` | 2 / 5 | seconds between LinkedIn requests |
| `MAX_COOLDOWN_MINUTES` | 60 | cap for the rate-limit back-off |
| `MAX_RESUME_MB` | 5 | |
| `LOG_RETENTION_HOURS` | 12 | hours of log files kept in `data/logs` |
| `TIMEZONE` | Asia/Kolkata | for quiet hours and display |
