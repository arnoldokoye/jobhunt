# jobhunt

jobhunt finds new internship and job postings across public company career boards, checks your eligibility before you spend time reading them, and ranks what's left against your profile. For the jobs you choose, it tailors your resume and fills the application for your review. Nothing is submitted without a person clicking Submit.

It runs locally as a command-line tool and as an MCP server for Claude or Codex. The bundled catalog covers 3,421 company boards on Greenhouse, Lever, Ashby and Workday.

Results: the Playwright filler got 417 of 422 fields right across 22 test forms with 0 submits, the submit guards blocked all 299 attempts on hostile test pages, and 464 offline tests cover the code. I used the private version for 77 applications, 41% of them sent within 48 hours of posting. To try it with invented data, use [`examples/demo_profile.yaml`](examples/demo_profile.yaml) and the [Quickstart](#quickstart).

## Why I built it

Most of my wasted time in my internship search went to jobs I was never going to get. I'd read a description, see that I lined up with the role, and then find a graduation window or a GPA cutoff that took me out of consideration. Checking that by hand for every posting was tedious, and I was doing the same reading over and over.

Finding the postings was its own problem. In CS, jobs show up in a lot of places, and I was checking four or five of them every day with multiple browsers open, jumping between job portals, boards and GitHub repos just to see what was new. A lot of getting interviews comes down to applying early, so that scramble mattered.

jobhunt does that reading for me. It pulls new postings from each source into one queue, checks the posting's eligibility rules against my profile and quotes the line it used, and warns me when a posting looks like an old repost.

## Quickstart

Run these commands from the repository in a POSIX shell such as bash or zsh.

- [ ] **Install with Python 3.11 or later.**

  ```sh
  python3 -m venv .venv
  .venv/bin/python -m pip install -e '.[dev]'
  .venv/bin/python -m playwright install chromium
  .venv/bin/jobhunt --home .jobhunt doctor
  ```

  The Python check should pass. The profile and database checks become ready after setup.

- [ ] **Create and edit your local profile.** Init asks for target roles, level, acceptable locations, and current degree and graduation date. You can leave answers blank. Edit the resulting YAML and put your existing résumé PDF in `.jobhunt` or use an absolute path.

  ```sh
  .venv/bin/jobhunt --home .jobhunt init
  "${EDITOR:-vi}" .jobhunt/profile.yaml
  .venv/bin/jobhunt --home .jobhunt doctor
  ```

  Add facts under the template's existing keys. The following fragment uses placeholders and empty values for facts you supply. Delete empty scalar keys you leave unset. Use a two-letter country key under `work_authorization` when adding authorization and sponsorship facts.

  ```yaml
  identity: {}  # Add name, first_name, last_name, email, and phone as needed.
  education: {}  # Add degree_in_progress, highest_degree_earned, and end as applicable.
  work_authorization: {}
  preferences:
    title_keywords: []  # Target role families.
    levels: []  # Any of intern, co-op, new grad, and experienced.
    locations: []  # Cities and/or Remote.
    locations_strict: false  # Set true to exclude jobs with only outside locations.
    min_score: 18  # Minimum queue score on the 0–100 scale.
  resume: {}  # Set pdf to the filename or absolute path of your existing PDF.
  skills: []  # Skills to match in posting descriptions.
  ```

  For scripted setup, use `init --non-interactive` with repeatable `--role-family`, `--location`, and `--level` (including `co-op`). Use `--strict-locations` to enforce the location list. Init also accepts `--remote`, `--degree-in-progress`, and `--graduation-date` and preserves an existing profile. [The synthetic demo](examples/demo_profile.yaml) is for trying discovery and ranking with invented facts.

- [ ] **Check discovery and the queue.**

  ```sh
  .venv/bin/jobhunt --home .jobhunt find --ats greenhouse --limit-boards 10 --search intern
  .venv/bin/jobhunt --home .jobhunt rank
  .venv/bin/jobhunt --home .jobhunt queue --limit 10
  ```

  Discovery shows progress on stderr and reports partial and failed boards in its JSON output. If there are no matches, check those outcomes and widen the board limit or search term. Set role keywords and levels to populate the queue. Run `rank` after CLI discovery or after changing preferences.

### Claude Code

- [ ] **Install and connect the client.** Set up Claude Code and complete its login yourself. Install Claude in Chrome, then run `claude --version` and start `claude --chrome`. In the session, run `/chrome` to check extension pairing and site permissions. [Claude in Chrome setup](https://code.claude.com/docs/en/chrome)

- [ ] **Register the server and load the skills for this checkout.**

  ```sh
  claude mcp add --scope local jobhunt -- "$(pwd)/.venv/bin/jobhunt" --home "$(pwd)/.jobhunt" mcp
  claude mcp get jobhunt
  mkdir -p .claude/skills
  cp -R agent/claude/skills/{apply,find,find-people,tailor,outreach} .claude/skills/
  test -f .claude/skills/find/SKILL.md && test -f .claude/skills/apply/SKILL.md
  ```

  Open a new `claude --chrome` session from this checkout. Run `/mcp` and confirm jobhunt is connected. Check that `/find`, `/apply`, `/tailor`, `/find-people` and `/outreach` appear. Approve the local server and browser actions only for your selected posting. Test browser access by asking Claude to open `https://example.com` and report the title. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp)

- [ ] **Try one posting.** Run `/find` to start a background search. Ask “How is the search going?” and choose one ID from the completed results for `/apply JOB_ID`. Verify the agent stops before the final review action and lists unanswered fields.

### Codex

- [ ] **Register from the Codex CLI, then open a local Codex app session for this checkout.** Run `codex --version` and use the same local user and Codex configuration for the CLI and app. Trust this checkout if the client prompts you to do so. [Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

  ```sh
  codex mcp add jobhunt -- "$(pwd)/.venv/bin/jobhunt" --home "$(pwd)/.jobhunt" mcp
  codex mcp get jobhunt
  ```

- [ ] **Verify the active session.** Start a fresh session after registration. Ask it to call the jobhunt `get_stats` tool and report the count, then ask it to open `https://example.com` and report the title. If the server is missing, check that the app and CLI share the configuration used above, then restart the session. Approve the local server and browser actions only for the selected posting. [Codex browser setup](https://learn.chatgpt.com/docs/browser?surface=app)

- [ ] **Try one posting.** Use the prompts below. Verify that discovery returns a run ID, then ask “How is the search going?” before choosing a posting.

  > Read AGENTS.md and agent/claude/skills/find/SKILL.md. Use jobhunt to start a background search for intern postings across up to 10 Greenhouse boards.

  > Read AGENTS.md and agent/claude/skills/apply/SKILL.md. Use jobhunt for JOB_ID and hand me the form before the final review action.

### Handoff checklist

- [ ] If the session has no browser and the filler cannot start Chromium, supply the visible form fields and ask for an answer plan. If the browser cannot access your PDF, upload it yourself. A successful `doctor` PDF check verifies local readability only.
- [ ] If the site requires authentication or a CAPTCHA, complete that step yourself. Ask the agent to resume only when the form is visible. It checks the destination again before editing. Custom employer domains and other unverified destinations stay with you.
- [ ] Review the filled form, resolve any `ASK_USER` fields, and submit it yourself. Tell the agent after the site confirms receipt. Verify the ledger with `.venv/bin/jobhunt --home .jobhunt stats`.


## Fill one application

For an existing signed-in Chrome profile, prefer the agent's Chrome extension and follow the
[apply skill](agent/claude/skills/apply/SKILL.md). Run `jobhunt setup` to check Chrome and both
extensions at standard local paths. The extension path requires an evaluator that can install
the guard in the page. Re-run the guard after navigation or a step change. Only the person
reviews and submits the application.

Use the Playwright fallback if the extension cannot install the guard.

What each path protects:

- `jobhunt fill` (Playwright, its own browser profile): the submit block is installed before the page loads and also stops application requests at the network layer. This is the strongest path.
- Claude in Chrome (your real Chrome): the agent runs the guard script in the page. It blocks submit clicks, Enter, form submit calls and requests to known application endpoints in that page. It cannot see the network layer, it must be re-run after every page change, and it does not block requests to other sites. The agent's never-click-Submit rule is still the main safeguard.
- Codex's Chrome extension: its page scripts are read-only, so it cannot install the guard. Codex users use `jobhunt fill`.

```sh
.venv/bin/jobhunt --home .jobhunt fill JOB_ID
```

The filler checks the posting, opens Chromium, fills profile-backed fields, and prints a report.
The browser uses a dedicated persistent directory under the jobhunt home. Use `--profile-dir DIR`
for another directory under that home, `--url URL` for a verified application URL, or
`--dry-run` to inspect and plan the current page without filling, uploading, or advancing.
A local MCP client can call the same operation with `fill_form`.

Review the outlined `ASK_USER` fields. Use the Jobhunt review tab to take control of
Chromium when you are ready to submit manually. If Chromium opens a same-origin sign-in
page, complete sign-in yourself. Keep your browser profile directory local.

Run the offline fixture benchmark with `python scripts/form_benchmark.py` or
`pytest -m benchmark -s` using the environment where you installed jobhunt and Chromium.

## Command line

Use `source .venv/bin/activate` if you prefer invoking `jobhunt` directly. The global `--home PATH` option comes before the subcommand and defaults to `~/.jobhunt`.

```sh
.venv/bin/jobhunt --home .jobhunt answers fields.json
.venv/bin/jobhunt --home .jobhunt applied JOB_ID --confirmed
.venv/bin/jobhunt --home .jobhunt outcome JOB_ID phone_screen
.venv/bin/jobhunt --home .jobhunt stats
.venv/bin/python -m pytest -q
```

The answer planner accepts a JSON array of fields with `label`, `type`, optional `group_label`, `help_text`, `role`, `field_id`, and `options` entries with `id`, `text`, and `disabled`. Filled choices cite one enabled option ID. GPA, essays, signatures, attestations and consent stay with you.

The packaged catalog has 3,421 public Greenhouse, Lever, Ashby and Workday boards. Boards rotate across runs, starting with those searched least recently in each ATS. `refresh_hours` or `find --refresh-hours N` skips recent boards. `full` bypasses the freshness check and targets the whole eligible Workday catalog, within the run budget. Workday prioritizes deferred boards and profile favorites. Add company names or Workday tenant IDs to `preferences.favorite_companies` to prioritize them.

In chat, `find_jobs` starts one background run and returns its ID. The run survives MCP server restarts and saves each completed board to the local tracker. Call `search_status` with the ID, or omit it to see the latest run. Ask “How is the search going?” to see progress per ATS, jobs found, and the top 10 ranked new jobs after completion. Follow `next` to page through results. MCP job listings show up to 25 rows per page and may show fewer to fit the response size limit.

The background run defaults to 900 seconds. Set `time_budget` on `find_jobs` to override it. During a background run, Workday averages a request every two to three seconds, with jitter and bounded backoff for 429 and 503 responses. Deferred boards remain in the next rotation. Terminal `jobhunt find` runs in the foreground and defaults to 300 seconds, with up to 180 seconds for Workday. Set `find --time-budget SECONDS` to change the foreground budget. Doctor prints a full foreground command using your installed interpreter and home folder.

The default board deadline is 60 seconds for Lever and 15 seconds for other ATSs, subject to the remaining run budget. Use `--ats`, `--limit-boards`, `--workers`, `--board-timeout` or a custom list via `--boards` to size a refresh. Custom lists put entries like `{ats: workday, company: Acme Robotics, tenant: acme, wd: wd1, site: Careers, favorite: true}` under the `boards` key.

Discovery records boards whose initial listings return HTTP 404 locally and skips them on later runs. Workday boards on the profile's favorites list remain eligible. Use `jobhunt boards --gone` to see recorded 404s when pruning a custom catalog.

`find --search "robotics intern" --since-hours 48` sends the search to Workday on every page and keeps listings in the age window, including overlapping day labels and unknown dates. Workday reads up to two pages of 20 per search, or five for boards marked `favorite: true`. A profile targeting `new grad` adds a second Workday search. Details load when a person opens a posting, ranks with LLM review, tailors a resume, or fills an application. Other ATSs still filter titles locally. Only complete unfiltered refreshes retire missing postings from the active queue. Ledger history persists.

`find` reports ok, partial and failed board counts for each ATS and how many catalog Workday boards succeeded in the last 24 hours. `jobhunt boards --coverage` shows the latest run's counts and recalculates the rolling coverage locally. Append `--boards PATH` to calculate coverage for a custom catalog.

`jobhunt queue` shows up to 50 entries and prints the full count. Use `jobhunt queue --limit N` to change how many entries it displays.

Ranking normalizes titles such as “Software Engineering Intern” and “Software Engineer Intern” and gives related role families partial credit. The queue and completed search results require a matching title or family, a matching level, no veto, and a score at or above `preferences.min_score`. Their `hidden_below_bar` counts cover postings scored for the current preferences. When a posting has a known location outside every entry in `preferences.locations`, it earns zero location points. Set `preferences.locations_strict: true` to exclude that posting. Include `Remote` to accept postings labeled remote. Results show the ATS posting date when supplied and the date Jobhunt first saw it. Postings with a source date over 180 days old are down-ranked and labeled “possibly reposted or stale: check it is open”.

MCP `rank_jobs` lists saved scores. It reports `scores_stale` and the `unscored` count when saved scores are missing or were computed for earlier preferences. The next background `find_jobs` refreshes them. The CLI `rank` command can refresh scores immediately, and MCP `rank_jobs` with a job ID ranks that job on demand.

### Discovery benchmark

Run `.venv/bin/python scripts/benchmark_discovery.py` for the synthetic offline benchmark. To measure one default `intern` run against public boards, opt in with `.venv/bin/python scripts/benchmark_discovery.py --live` outside CI when no other scanner may be running. It reports elapsed time, Workday rotation slice size, and ok, partial and failed board counts for each ATS. The live target is under five minutes with fewer than 5% of attempted boards failing.

## Tailor a resume

Chat profile setup can resume from its local draft and offers to preview and import your configured résumé PDF. After confirmation, review and edit the skills suggested from the résumé. You can also import a PDF, DOCX or UTF-8 text file with `jobhunt import-resume PATH` or the MCP tool `import_resume`. Confirm the preview to save `resume.md` in the jobhunt home directory. Imports extract text locally and label bullets. Review any text under `## Unsorted` and fix the sections before tailoring. Scanned PDFs need a text layer or a text copy. In noninteractive CLI use, rerun with the preview’s `--confirm-token` to save it. Text shown in chat can be processed by your chat provider.

You can also write `resume.md` yourself or set a custom source with `resume.source` in your profile. Start with your name on a `# Name` line and at least an email address or phone number below it. Use unique `## Section` headings, including `## Education` with its contents. Keep each bullet ID unique and stable. [Synthetic resume example](examples/resume.example.md)

```sh
.venv/bin/jobhunt --home .jobhunt tailor JOB_ID
.venv/bin/jobhunt --home .jobhunt tailor JOB_ID --out .jobhunt/drafts
```

Tailoring defaults to local rules and writes `tailored_resume.md`, `tailored_resume.html` and `tailor_report.md` under `.jobhunt/tailored/JOB_ID` when using that home. Jobhunt uses its local Chromium to render `tailored_resume.pdf`. If Tectonic is on PATH, jobhunt also writes LaTeX and can use cached resources to compile a PDF when Chromium cannot. The HTML draft is available for review if PDF generation fails. Each run replaces the previous draft bundle in that output directory. Review the report for each bullet's source, keyword coverage and every rejected edit. Keyword statuses are `covered` for wording in the checked draft, `missing` for supported wording left out and `skipped-as-unsupported` for wording without evidence.

Imports put Education first for degrees in progress. Tailoring follows the section order in the saved Markdown and can prioritize entries and bullets within Experience and Projects. Bullet IDs appear in Markdown and the report. The PDF uses a compact Letter layout and retries with tighter spacing if it runs past one page. If it still overflows, the report suggests low-relevance bullets you can remove. With Poppler installed, run `.venv/bin/python scripts/render_check.py PATH_TO_PDF` to render a PNG of the first page.

`tailor JOB_ID --backend claude` or `--backend codex` explicitly opts in to model edit proposals. The checker accepts source-grounded edits using supported wording and retains the source bullet when a proposed rewrite fails. Review eligibility and the finished draft before you use it. The MCP tool is `tailor_resume`.

## Track outreach

Request your connections export yourself in LinkedIn under **Settings & Privacy → Data privacy → Get a copy of your data**. Select **Connections** if it is offered, or request the larger archive that includes it. Unzip the download and use the path to `Connections.csv`. The import reads the file locally and reports how many contacts were imported and how many match companies in the queue. The CSV and imported email addresses stay on your computer. [LinkedIn export instructions](https://www.linkedin.com/help/linkedin/answer/a566336/exporting-connections-from-linkedin)

```sh
.venv/bin/jobhunt --home .jobhunt contacts import-linkedin /path/to/Connections.csv
.venv/bin/jobhunt --home .jobhunt contacts add --name "Jordan Rivera" --company "Acme Robotics" --kind connection
.venv/bin/jobhunt --home .jobhunt contacts for JOB_ID
.venv/bin/jobhunt --home .jobhunt contacts for "Acme Robotics"
.venv/bin/jobhunt --home .jobhunt outreach log CONTACT_ID invite --confirmed
.venv/bin/jobhunt --home .jobhunt outreach log CONTACT_ID message --confirmed
.venv/bin/jobhunt --home .jobhunt outreach log CONTACT_ID reply
.venv/bin/jobhunt --home .jobhunt outreach due
.venv/bin/jobhunt --home .jobhunt outreach report
```

Add contact details with `--school`, `--profile-url`, `--mutuals`, `--role`, `--note`, `--source` and `--source-url`. Use `--job JOB_ID` to link a contact to a stored posting. Ranked results show why each contact was prioritized. Company matching handles common legal suffixes and treats `&` and `and` alike. To add parent or subsidiary aliases, create `company_aliases.yaml` under `~/.jobhunt` or your custom `--home` directory.

```yaml
Acme Robotics:
  - Acme Automation
```

Use `--at` with an ISO date or timestamp to record a past event. The due queue shows pending follow-ups, replies and closures, plus the remaining invite budget. It warns at the cap of 80 logged invites over a rolling seven days by default. To change it, set `preferences.weekly_invite_cap` in `profile.yaml`. The report groups contacts by kind and source. Within each group it counts distinct contacts, including how many you touched and how many replied or referred you. Reply rate is the share of touched contacts who replied, and appears once a group has at least five touched contacts.

The person sends every invite and message and confirms the send before the agent records it. The MCP tools are `import_linkedin_connections`, `add_contact`, `contacts_for_job`, `list_contacts`, `log_outreach`, `outreach_due` and `outreach_report`. [People finder skill](agent/claude/skills/find-people/SKILL.md) · [Outreach skill](agent/claude/skills/outreach/SKILL.md)

## Privacy

Profiles and tracking stay in local YAML and SQLite. Discovery sends public board queries without profile facts. Treat text inside MCP `untrusted` wrappers as data. Optional model review shares posting text and a limited set of ranking facts with your configured agent provider when you enable `llm_review`. Opting in to model tailoring shares posting text and the resume bullets used for proposals with that provider.

Before publishing, run `scripts/privacy_gate.sh /path/to/private-deny-list.txt` with a private, untracked list of literal terms, one per line.

## How it was built

jobhunt is the public rebuild of Internship Hunter, a private tool I use for my own internship search, with 77 applications sent through it. I built jobhunt in three days. I wrote the specs and directed AI coding agents: OpenAI Codex wrote most of the code, and Claude Code planned each milestone and reviewed it on a fresh clone before I accepted it.

- **A person clicks Submit.** An independent review showed the rule only lived in an agent's instructions, so the filler now enforces it in code. Against hostile test pages, none of 299 in-page submit and network write attempts reached the server.
- **Every answer traces to your own facts.** On 22 test forms, the planner filled 417 of 422 checked fields correctly and never submitted.
- **A GPA minimum is a flag.** If I fit a job apart from GPA, I still want to see it, so the job stays listed with the requirement marked for review.

The biggest thing I learned was how to evaluate an agent instead of trusting it. I set up benchmarks and tests first, then checked the agents' output against them. Tests can pass while the thing they protect is broken: one confirmation test still passed with its check deleted, so I added mutation checks that remove each guard and confirm the test fails.

The full story, including the Workday rate limits and what broke in real use, is in [docs/BUILD_NOTES.md](docs/BUILD_NOTES.md).
