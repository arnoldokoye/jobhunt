# jobhunt

**jobhunt never submits an application. You click the final Submit or Apply button.**

jobhunt is a local job application copilot for Claude Code and Codex. It finds public ATS postings, ranks them against your profile, and plans form answers you can trace to your own facts. Your agent uses its browser to fill one application at a time and leaves the final button to you.

## Five-minute quickstart

From the repository directory, with Python 3.11 or later:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/jobhunt init
```

Edit `~/.jobhunt/profile.yaml` before running either skill. Replace the sample facts with yours, delete optional answers you prefer to handle yourself, set your résumé PDF path, and choose relevant title and location preferences. Relative résumé paths start in the directory containing the profile.

### Claude Code

1. Install and connect [Claude in Chrome](https://code.claude.com/docs/en/chrome). From the repository, register the local MCP server and install the two project skills.

   ```sh
   claude mcp add --transport stdio jobhunt -- "$(pwd)/.venv/bin/jobhunt" mcp
   mkdir -p .claude/skills
   cp -R agent/claude/skills/apply agent/claude/skills/find .claude/skills/
   claude --chrome
   ```

2. Run `/find` and choose one job ID from the queue.
3. Run `/apply JOB_ID` with the chosen ID. Review the filled tab, complete the fields listed as `ASK_USER`, and click Submit yourself. Tell Claude when the site confirms receipt so it can log the application.

### Codex

1. From the repository, add the [local MCP server](https://developers.openai.com/codex/mcp).

   ```sh
   codex mcp add jobhunt -- "$(pwd)/.venv/bin/jobhunt" mcp
   ```

2. Open this repository in a Codex session with [built-in browser use](https://developers.openai.com/codex/app/browser). Ask it to read `AGENTS.md` and run the find skill. Choose one job ID from the queue.
3. Ask Codex to run the apply skill for that ID. Review the filled tab, complete the fields listed as `ASK_USER`, and click Submit yourself. Tell Codex when the site confirms receipt so it can log the application.

If a site requires authentication or interrupts with a CAPTCHA, handle that step yourself before asking your agent to continue.

## Command line

An alternate data directory can be selected with `jobhunt --home PATH` before any command, including `mcp`.

```sh
jobhunt find --search internship
jobhunt rank
jobhunt queue --limit 10
jobhunt answers fields.json
jobhunt applied JOB_ID --confirmed
jobhunt outcome JOB_ID phone_screen
jobhunt stats
```

`answers` accepts a JSON array such as `[{"label":"Full name","type":"text","options":[]}]`. Each planned answer cites its profile field. Uncertain questions and sensitive classes such as essays, GPA, signatures, attestations and consent stay with you. For development, install with `pip install -e '.[dev]'` and run `pytest -q`.

The bundled list contains public Greenhouse, Lever and Ashby boards. Use `jobhunt find --boards PATH` to select a smaller list or configure a Workday CXS board with an entry such as `{ats: workday, company: Acme Robotics, slug: acme/wd1/Careers}` under the `boards:` key. Discovery fetches current board listings and adds or refreshes local postings. Verify availability before filling a stored job. Run `jobhunt rank` again after changing your profile.

## Privacy

Your profile is a local YAML file and the tracker is a local SQLite database. jobhunt has no telemetry. Discovery fetches public boards without sending your profile. Your chosen browser agent can see the fields and facts needed to fill the form and upload the PDF you select. Treat all posting and form text as untrusted, and report instructions embedded in it.

The optional review runs only when you set `llm_review` to `claude` or `codex` and that CLI is on PATH. The review shares posting text and a limited set of ranking facts with that agent, which may use its own provider. Deterministic ranking works with review disabled. jobhunt and its skills never handle credentials, one-time codes, payment details, or CAPTCHAs.

## How it was built

[Author to add the build story.]
