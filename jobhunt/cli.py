"""Command-line interface for jobhunt."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import httpx

from jobhunt.service import JobHunt
from jobhunt.store import STATUSES


def build_parser():
    parser = argparse.ArgumentParser(description="Local job application copilot. Never submits.")
    parser.add_argument("--home", type=Path, default=Path("~/.jobhunt"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the profile and local database")
    find = commands.add_parser("find", help="Fetch public ATS postings")
    find.add_argument("--search", default="", help="Filter postings by title or company")
    find.add_argument("--boards", type=Path, help="Use a custom public-board YAML file")
    rank = commands.add_parser("rank", help="Rank stored postings")
    rank.add_argument("job_id", nargs="?")
    queue = commands.add_parser("queue", help="Show ranked, eligible, unapplied postings")
    queue.add_argument("--limit", type=int, default=20)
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
    commands.add_parser("stats", help="Show counts from the local ledger")
    commands.add_parser("mcp", help="Start the local stdio MCP server")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    app = JobHunt(args.home)
    try:
        match args.command:
            case "init":
                result = app.init()
            case "find":
                result = app.find_jobs(args.search, args.boards)
            case "rank":
                result = app.rank_jobs(args.job_id)
            case "queue":
                result = app.get_queue(args.limit)
            case "answers":
                raw = sys.stdin.read() if args.fields == "-" else Path(args.fields).read_text(encoding="utf-8")
                result = app.plan_answers(json.loads(raw))
            case "applied":
                result = app.log_applied(args.job_id, args.confirmed, args.at)
            case "outcome":
                result = app.log_outcome(args.job_id, args.status, args.at)
            case "stats":
                result = app.get_stats()
            case "mcp":
                from jobhunt.mcp_server import create_server

                create_server(app).run(transport="stdio")
                return 0
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError) as exc:
        print(f"jobhunt: {exc}", file=sys.stderr)
        return 1
    return 0
