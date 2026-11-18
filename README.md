# jobhunt

**jobhunt never submits an application. You review and submit it yourself.**

jobhunt finds public ATS postings, ranks them against your local profile, and plans form answers you can trace to your own facts. A browser-enabled agent can use those answers on a verified ATS form and hand the tab back before the final review action.

## Quickstart

Run these commands from the repository in a POSIX shell such as bash or zsh.

- [ ] **Install with Python 3.11 or later.**

  ```sh
  python3 -m venv .venv
  .venv/bin/python -m pip install -e '.[dev]'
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
    levels: []  # intern, new grad, or experienced.
    locations: []  # Cities and/or Remote.
  resume: {}  # Set pdf to the filename or absolute path of your existing PDF.
  ```

  For scripted setup, use `init --non-interactive` with repeatable `--role-family` and `--location`, plus `--level`, `--remote`, `--degree-in-progress`, and `--graduation-date`. Init preserves an existing profile. [The synthetic demo](examples/demo_profile.yaml) is for trying discovery and ranking with invented facts.

- [ ] **Check discovery and the queue.**

  ```sh
  .venv/bin/jobhunt --home .jobhunt find --ats greenhouse --limit-boards 10 --search intern
  .venv/bin/jobhunt --home .jobhunt rank
  .venv/bin/jobhunt --home .jobhunt queue --limit 10
  ```

  Discovery shows progress on stderr and reports partial and failed boards in its JSON output. If there are no matches, check those outcomes and widen the board limit or search term. An incomplete profile gets **Recent postings (setup incomplete)** in date order. Run `rank` again after changing preferences.

### Claude Code

- [ ] **Install and connect the client.** Set up Claude Code and complete its login yourself. Install Claude in Chrome, then run `claude --version` and start `claude --chrome`. In the session, run `/chrome` to check extension pairing and site permissions. [Claude in Chrome setup](https://code.claude.com/docs/en/chrome)

- [ ] **Register the server and load the skills for this checkout.**

  ```sh
  claude mcp add --scope local jobhunt -- "$(pwd)/.venv/bin/jobhunt" --home "$(pwd)/.jobhunt" mcp
  claude mcp get jobhunt
  mkdir -p .claude/skills
  cp -R agent/claude/skills/apply agent/claude/skills/find .claude/skills/
  test -f .claude/skills/find/SKILL.md && test -f .claude/skills/apply/SKILL.md
  ```

  Open a new `claude --chrome` session from this checkout. Run `/mcp` and confirm jobhunt is connected. Check that `/find` and `/apply` appear. Approve the local server and browser actions only for your selected posting. Test browser access by asking Claude to open `https://example.com` and report the title. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp)

- [ ] **Try one posting.** Run `/find`, verify that it returns a queue heading, and choose one ID for `/apply JOB_ID`. Verify the agent stops before the final review action and lists unanswered fields.

### Codex

- [ ] **Register from the Codex CLI, then open a local browser-enabled Codex app session for this checkout.** Run `codex --version` and use the same local user and Codex configuration for the CLI and app. Trust this checkout if the client prompts you to do so. [Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

  ```sh
  codex mcp add jobhunt -- "$(pwd)/.venv/bin/jobhunt" --home "$(pwd)/.jobhunt" mcp
  codex mcp get jobhunt
  ```

- [ ] **Verify the active session.** Start a fresh session after registration. Ask it to call the jobhunt `get_stats` tool and report the count, then ask it to open `https://example.com` and report the title. If the server is missing, check that the app and CLI share the configuration used above, then restart the session. Approve the local server and browser actions only for the selected posting. [Codex browser setup](https://learn.chatgpt.com/docs/browser?surface=app)

- [ ] **Try one posting.** Use the prompts below. Verify that discovery returns a queue heading and that the apply session hands back the form before the final review action.

  > Read AGENTS.md and agent/claude/skills/find/SKILL.md. Use jobhunt to find intern postings across up to 10 Greenhouse boards, rank them, and show the queue.

  > Read AGENTS.md and agent/claude/skills/apply/SKILL.md. Use jobhunt for JOB_ID and hand me the form before the final review action.

### Handoff checklist

- [ ] If the session has no browser, supply the visible form fields and ask for an answer plan. If the browser cannot access your PDF, upload it yourself. A successful `doctor` PDF check verifies local readability only.
- [ ] If the site requires authentication or a CAPTCHA, complete that step yourself. Ask the agent to resume only when the form is visible. It checks the destination again before editing. Custom employer domains and other unverified destinations stay with you.
- [ ] Review the filled form, resolve any `ASK_USER` fields, and submit it yourself. Tell the agent after the site confirms receipt. Verify the ledger with `.venv/bin/jobhunt --home .jobhunt stats`.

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

The packaged catalog has 3,421 public Greenhouse, Lever, Ashby and Workday boards. Discovery uses eight workers and a 15-second per-board deadline by default. Use `--ats`, `--limit-boards`, `--workers`, `--board-timeout` or a custom list via `--boards` to size a refresh. Custom lists put entries like `{ats: workday, company: Acme Robotics, tenant: acme, wd: wd1, site: Careers}` under the `boards` key. A complete unfiltered board refresh retires missing postings from the active queue and retains ledger history.

## Privacy

Profiles and tracking stay in local YAML and SQLite. Discovery sends public board queries without profile facts. Treat text inside MCP `untrusted` wrappers as web data. Optional model review shares posting text and a limited set of ranking facts with your configured agent provider when you enable `llm_review`.

Before publishing, run `scripts/privacy_gate.sh /path/to/private-deny-list.txt` with a private, untracked list of literal terms, one per line.

## How it was built

[Author to add the build story.]
