"""Command-line interface for jobhunt."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import httpx

from jobhunt.people import CONTACT_SOURCES
from jobhunt.service import DEFAULT_REFRESH_HOURS, JobHunt
from jobhunt.sources import DEFAULT_TIME_BUDGET, DEFAULT_WORKERS
from jobhunt.store import CONTACT_KINDS, DEFAULT_QUEUE_LIMIT, OUTREACH_KINDS, STATUSES

_SETUP_LEVELS = ("intern", "co-op", "new grad", "experienced")


def build_parser():
    parser = argparse.ArgumentParser(description="Local job application copilot. Never submits.")
    parser.add_argument("--home", type=Path, default=Path("~/.jobhunt"))
    parser.add_argument("--resume", help="Override the profile resume PDF path")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create the profile and local database")
    init.add_argument("--non-interactive", action="store_true")
    init.add_argument("--role-family", action="append", help="Target role family, repeatable")
    init.add_argument("--level", choices=_SETUP_LEVELS, action="append", help="Target level, repeatable")
    init.add_argument("--location", action="append", help="Acceptable location, repeatable")
    init.add_argument("--strict-locations", action="store_true", help="Exclude known outside locations")
    init.add_argument("--remote", action="store_true", help="Include explicitly remote jobs")
    init.add_argument("--degree-in-progress")
    init.add_argument("--graduation-date", help="Expected graduation (YYYY-MM or YYYY-MM-DD)")
    commands.add_parser("setup", help="Check Chrome and show how to install your agent's Chrome extension")
    commands.add_parser("doctor", help="Check local setup and show client verification steps")
    commands.add_parser("setup-browser", help="Download Chromium for jobhunt fill and show progress")
    find = commands.add_parser("find", help="Fetch public ATS postings")
    find.add_argument("--search", default="", help="Filter postings by title")
    find.add_argument("--boards", type=Path, help="Use a custom public-board YAML file")
    find.add_argument("--ats", choices=("greenhouse", "lever", "ashby", "workday"))
    find.add_argument("--limit-boards", type=int)
    find.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    find.add_argument("--since-hours", type=int, metavar="N", help="Keep Workday postings from the last N hours")
    find.add_argument("--refresh-hours", type=float, default=DEFAULT_REFRESH_HOURS, metavar="N",
                      help="Skip boards searched in the last N hours")
    find.add_argument("--full", action="store_true", help="Ignore refresh ages and scan all eligible boards")
    find.add_argument("--board-timeout", type=float, metavar="SECONDS", help="Override the board time budget")
    find.add_argument("--time-budget", type=float, default=DEFAULT_TIME_BUDGET, metavar="SECONDS",
                      help=f"Wall-clock budget for the run (default {DEFAULT_TIME_BUDGET:g} seconds)")
    worker = commands.add_parser("_search_worker")
    worker.add_argument("run_id")
    boards = commands.add_parser("boards", help="Inspect locally recorded board statuses")
    board_view = boards.add_mutually_exclusive_group(required=True)
    board_view.add_argument("--gone", action="store_true", help="List boards that returned HTTP 404")
    board_view.add_argument("--coverage", action="store_true", help="Show latest run counts and 24-hour Workday coverage")
    boards.add_argument("--boards", type=Path, help="Use a custom catalog for coverage")
    rank = commands.add_parser("rank", help="Rank stored postings")
    rank.add_argument("job_id", nargs="?")
    resume = commands.add_parser("import-resume", help="Preview and import a local PDF, DOCX or TXT resume")
    resume.add_argument("path", type=Path)
    resume.add_argument("--confirm-token", help="Save the exact preview from a previous invocation")
    tailor = commands.add_parser("tailor", help="Write a source-traced resume and report")
    tailor.add_argument("job_id")
    tailor.add_argument("--out", type=Path, help="Directory for the tailored files")
    tailor.add_argument("--backend", choices=("claude", "codex"), help="Opt in to model edit proposals")
    fill = commands.add_parser("fill", help="Fill a verified application and leave it open for review")
    fill.add_argument("job_id")
    fill.add_argument("--url")
    fill.add_argument("--profile-dir", type=Path)
    fill.add_argument("--dry-run", action="store_true")
    queue = commands.add_parser("queue", help="Show ranked, eligible, unapplied postings")
    queue.add_argument("--limit", type=int, default=DEFAULT_QUEUE_LIMIT,
                       help=f"Maximum postings to show (default {DEFAULT_QUEUE_LIMIT})")
    answers = commands.add_parser("answers", help="Plan answers for a JSON array of fields")
    answers.add_argument("fields", help="JSON file, or - to read stdin")
    applied = commands.add_parser("applied", help="Log an application you completed")
    applied.add_argument("job_id")
    applied.add_argument("--confirmed", action="store_true", required=True)
    applied.add_argument("--at", help="ISO date or timestamp")
    outcome = commands.add_parser("outcome", help="Log a known application outcome")
    outcome.add_argument("job_id")
    outcome.add_argument("status", choices=STATUSES)
    outcome.add_argument("--at", help="ISO date or timestamp")
    contacts = commands.add_parser("contacts", help="Manage the local contact ledger")
    contact_commands = contacts.add_subparsers(dest="contact_command", required=True)
    contact_add = contact_commands.add_parser("add", help="Record a contact")
    contact_add.add_argument("--company", required=True)
    contact_add.add_argument("--name", required=True)
    contact_add.add_argument("--kind", "--type", choices=CONTACT_KINDS, default="other")
    contact_add.add_argument("--job", help="Link to a stored job")
    contact_add.add_argument("--school")
    contact_add.add_argument("--profile-url")
    contact_add.add_argument("--mutuals")
    contact_add.add_argument("--source", choices=CONTACT_SOURCES, default="manual")
    contact_add.add_argument("--source-url", help="Public source where you saw the contact details")
    contact_add.add_argument("--role", "--title", dest="role")
    contact_add.add_argument("--note")
    contact_list = contact_commands.add_parser("list", help="List contacts in outreach priority order")
    contact_list.add_argument("--company")
    contact_import = contact_commands.add_parser("import-linkedin", help="Import a local Connections.csv export")
    contact_import.add_argument("path", type=Path)
    contacts_for = contact_commands.add_parser("for", help="Find contacts for a stored job or company")
    contacts_for.add_argument("target", metavar="job_id|company")
    outreach = commands.add_parser("outreach", help="Track outreach locally")
    outreach_commands = outreach.add_subparsers(dest="outreach_command", required=True)
    outreach_log = outreach_commands.add_parser("log", help="Record an event that already occurred")
    outreach_log.add_argument("contact_id", type=int)
    outreach_log.add_argument("kind", choices=OUTREACH_KINDS)
    outreach_log.add_argument("--confirmed", action="store_true", help="Confirm you sent the outbound message yourself")
    outreach_log.add_argument("--at", help="ISO date or timestamp")
    outreach_log.add_argument("--text", help="Optional local note or message text")
    outreach_due = outreach_commands.add_parser("due", help="List replies, follow-ups and closures due")
    outreach_due.add_argument("--at", help="Evaluate the queue at this ISO date or timestamp")
    outreach_commands.add_parser("report", help="Report contact outcomes by kind and source")
    commands.add_parser("stats", help="Show counts from the local ledger")
    commands.add_parser("mcp", help="Start the local stdio MCP server")
    return parser


def _prompt(label):
    print(label, end=" ", file=sys.stderr, flush=True)
    return input().strip()


def _init_setup(args, profile_exists):
    if profile_exists:
        return None
    interactive = not args.non_interactive and sys.stdin.isatty()
    roles = args.role_family or []
    levels = args.level or []
    locations = args.location or []
    degree = args.degree_in_progress
    graduation = args.graduation_date
    if interactive:
        print("Press Enter to leave an answer blank.", file=sys.stderr)
        roles = roles or _prompt("Role families (comma separated)").split(",")
        if not levels:
            while True:
                answer = _prompt("Levels (intern, co-op, new grad, experienced; comma separated)")
                levels = [item.strip().casefold() for item in answer.split(",") if item.strip()]
                if all(level in _SETUP_LEVELS for level in levels):
                    break
        locations = locations or _prompt("Locations (comma separated, include Remote if applicable)").split(",")
        degree = degree or _prompt("Degree in progress")
        graduation = graduation or _prompt("Expected graduation (YYYY-MM or YYYY-MM-DD)")
    if args.remote:
        locations = [*locations, "Remote"]
    preferences = {
        "title_keywords": [role.strip() for role in roles if role.strip()],
        "levels": list(dict.fromkeys(levels)),
        "locations": [location.strip() for location in locations if location.strip()],
        "locations_strict": args.strict_locations,
    }
    education = {key: value for key, value in {
        "degree_in_progress": degree, "end": graduation,
    }.items() if value}
    return {section: value for section, value in {
        "preferences": {key: value for key, value in preferences.items() if value},
        "education": education,
    }.items() if value}


def _progress(done, total, refresh):
    if done == 1 or done == total or done % 25 == 0:
        print(f"Boards refreshed: {done}/{total}", file=sys.stderr, flush=True)


def _print_coverage(result):
    for ats, counts in (result["per_ats"] or {}).items():
        print(f"{ats}: {counts['ok']:,} ok, {counts['partial']:,} partial, {counts['failed']:,} failed",
              file=sys.stderr)
    coverage = result["workday_coverage"]
    print(f"Workday coverage: {coverage['successful']:,} of {coverage['total']:,} boards "
          "scanned successfully in the last 24 h", file=sys.stderr)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    app = JobHunt(args.home, args.resume)
    try:
        match args.command:
            case "init":
                result = app.init(_init_setup(args, app.profile_path.exists()))
            case "setup":
                from jobhunt.browser_setup import check_browser_setup

                result = check_browser_setup()
            case "doctor":
                result = app.doctor()
            case "setup-browser":
                from jobhunt.browser_setup import setup_browser

                result = setup_browser()
            case "_search_worker":
                from jobhunt.search_runs import run_worker

                return run_worker(app, args.run_id)
            case "find":
                from jobhunt.search_runs import foreground_search

                if args.full and args.ats in {None, "workday"}:
                    print("Warning: a full Workday pass may be rate-limited.", file=sys.stderr, flush=True)
                with foreground_search(app):
                    result = app.find_jobs(
                        args.search, args.boards, ats=args.ats, limit_boards=args.limit_boards,
                        workers=args.workers, board_timeout=args.board_timeout,
                        since_hours=args.since_hours, progress=_progress, refresh_hours=args.refresh_hours, full=args.full,
                        time_budget=args.time_budget,
                    )
                print(result["summary"], file=sys.stderr)
                _print_coverage(result)
                counts = result["boards"]
                if counts["gone"]:
                    print(f"{counts['gone']} boards returned HTTP 404. See jobhunt boards --gone.", file=sys.stderr)
                if counts["skipped_recent"]:
                    print(f"Skipped {counts['skipped_recent']} recently searched boards.", file=sys.stderr)
            case "boards":
                if args.coverage:
                    result = app.board_coverage(args.boards)
                    _print_coverage(result)
                else:
                    result = app.gone_boards()
            case "rank":
                result = app.rank_jobs(args.job_id)
            case "import-resume":
                result = app.import_resume(args.path, confirm_token=args.confirm_token)
                if result["status"] == "preview" and sys.stdin.isatty():
                    print(result["preview"], file=sys.stderr)
                    counts = result["counts"]
                    print(
                        f"{counts['sections']} sections, {counts['entries']} entries, "
                        f"{counts['bullets']} bullets, {counts['unsorted_lines']} unsorted lines",
                        file=sys.stderr,
                    )
                    for warning in result["warnings"]:
                        print(warning, file=sys.stderr)
                    action = "Replace the existing local resume.md" if result["replaces_existing"] else (
                        "Save as local resume.md"
                    )
                    if _prompt(f"{action}? [y/N]").lower() in {"y", "yes"}:
                        result = app.import_resume(args.path, confirm_token=result["confirm_token"])
                    else:
                        result = {"status": "cancelled"}
            case "tailor":
                result = app.tailor_resume(args.job_id, args.out, backend=args.backend)
            case "fill":
                result = app.fill_form(args.job_id, url=args.url, profile_dir=args.profile_dir, dry_run=args.dry_run)
            case "queue":
                result = app.get_queue(args.limit)
            case "answers":
                raw = sys.stdin.read() if args.fields == "-" else Path(args.fields).read_text(encoding="utf-8")
                result = app.plan_answers(json.loads(raw))
            case "applied":
                result = app.log_applied(args.job_id, args.confirmed, args.at)
            case "outcome":
                result = app.log_outcome(args.job_id, args.status, args.at)
            case "contacts":
                match args.contact_command:
                    case "add":
                        result = app.add_contact(
                            args.company, args.name, args.kind, job_id=args.job, school=args.school,
                            profile_url=args.profile_url, mutuals=args.mutuals, source=args.source,
                            source_url=args.source_url, role=args.role, note=args.note,
                        )
                    case "import-linkedin":
                        result = app.import_linkedin_connections(args.path)
                    case "for":
                        result = app.contacts_for_job(args.target)
                    case "list":
                        result = app.list_contacts(args.company)
            case "outreach":
                match args.outreach_command:
                    case "log":
                        result = app.log_outreach(
                            args.contact_id, args.kind, confirmed=args.confirmed, at=args.at, text=args.text,
                        )
                    case "due":
                        result = app.outreach_due(args.at)
                    case "report":
                        result = app.outreach_report()
            case "stats":
                result = app.get_stats()
            case "mcp":
                from jobhunt.mcp_server import create_server

                create_server(app).run(transport="stdio")
                return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (ValueError, OSError, EOFError, sqlite3.Error, httpx.HTTPError) as exc:
        print(f"jobhunt: {exc}", file=sys.stderr)
        return 1
    return 0
