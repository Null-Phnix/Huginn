#!/usr/bin/env python3
"""
A command-line client for a running Huginn server. It needs only httpx.

Usage:
  python huginn_cli.py probe <url>                 Scrape a single URL
  python huginn_cli.py sweep <url> [--depth N] [--max-pages N] [--wait]
  python huginn_cli.py chart <url> [--search TEXT]  List the URLs of a site
  python huginn_cli.py distill <url> <prompt> [--schema JSON] [--wait]
  python huginn_cli.py seek <query> [--recency-days N]
  python huginn_cli.py flock <url> [url ...]       Batch scrape several URLs
  python huginn_cli.py jobs [job_id]               List the jobs, or show one
  python huginn_cli.py schedule list
  python huginn_cli.py schedule create <name> <job_type> <request JSON> --cron "0 9 * * *"
  python huginn_cli.py schedule delete <schedule_id>

Every answer is printed as JSON. The exit code is 1 when the server reports a failure.

Environment:
  HUGINN_BASE_URL  API base URL (default: http://localhost:7432)
  HUGINN_API_KEY   API key for authentication
  HUGINN_TIMEOUT   Seconds to wait for an answer (default: 60)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

FORMATS = ["markdown", "html", "raw_html", "screenshot", "links", "metadata"]


def _call(client: httpx.Client, method: str, path: str, **data) -> dict | list:
    """The answer of the server. Options that were not given are left out."""
    body = {name: value for name, value in data.items() if value is not None}
    response = client.request(method, path, **({"json": body} if method == "POST" else {}))
    if response.is_error:
        raise SystemExit(f"Error: HTTP {response.status_code}: {response.text[:1000]}")
    return response.json()


def _started(client: httpx.Client, path: str, args: argparse.Namespace, **data) -> dict:
    """Start a job, and with --wait return how it ended."""
    job = _call(client, "POST", path, **data)
    until = time.monotonic() + args.timeout
    while args.wait:
        job = _call(client, "GET", f"{path}/{job['id']}") | {"id": job["id"]}
        if job["status"] in ("completed", "failed", "cancelled"):
            break
        if time.monotonic() > until:
            raise SystemExit(f"Error: job {job['id']} is still {job['status']} after {args.timeout} s")
        time.sleep(1)
    return job


def _comma_list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def probe(client, args):
    return _call(
        client, "POST", "/v1/probe", url=args.url, formats=args.formats, only_main_content=not args.no_filter,
        include_tags=args.include_tags, exclude_tags=args.exclude_tags,
    )


def sweep(client, args):
    return _started(
        client, "/v1/sweep", args, url=args.url, max_depth=args.depth, limit=args.max_pages,
        max_concurrency=args.concurrency, scrape_options={"formats": ["markdown"]},
    )


def chart(client, args):
    return _call(client, "POST", "/v1/chart", url=args.url, search=args.search)


def distill(client, args):
    return _started(
        client, "/v1/distill", args, urls=[args.url], prompt=args.prompt, schema=args.schema, format=args.format
    )


def seek(client, args):
    options = None
    if args.recency_days:
        options = {"tbs": f"{date.today() - timedelta(days=args.recency_days)}..{date.today()}"}
    return _call(client, "POST", "/v1/seek", query=args.query, search_options=options)


def flock(client, args):
    return _call(client, "POST", "/v1/flock", urls=args.urls, formats=args.formats)


def jobs(client, args):
    found = _call(client, "GET", "/v1/jobs?limit=200")
    if not args.job_id:
        return found
    for job in found["jobs"]:
        if job["id"] == args.job_id:
            return job
    raise SystemExit(f"Error: job {args.job_id} is not among the last 200")


def list_schedules(client, args):
    return _call(client, "GET", "/v1/schedule")


def create_schedule(client, args):
    return _call(
        client, "POST", "/v1/schedule", name=args.name, job_type=args.job_type, request=args.request,
        cron=args.cron, interval_seconds=args.interval, webhook_url=args.webhook,
    )


def delete_schedule(client, args):
    return _call(client, "DELETE", f"/v1/schedule/{args.schedule_id}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Command-line client for a running Huginn server")
    parser.add_argument("--base-url", default=os.getenv("HUGINN_BASE_URL", "http://localhost:7432"))
    parser.add_argument("--api-key", default=os.getenv("HUGINN_API_KEY", ""))
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name, run, text, *, group=commands, waits=False):
        sub = group.add_parser(name, help=text)
        sub.set_defaults(run=run)
        if waits:
            sub.add_argument("--wait", action="store_true", help="Wait for the job to end")
            sub.add_argument("--timeout", type=int, default=300, help="Longest wait in seconds")
        return sub

    sub = command("probe", probe, "Scrape a single URL")
    sub.add_argument("url")
    sub.add_argument("--formats", nargs="+", choices=FORMATS)
    sub.add_argument("--no-filter", action="store_true", help="Keep menus and footers")
    sub.add_argument("--include-tags", type=_comma_list, help="Tags or selectors to keep, with commas")
    sub.add_argument("--exclude-tags", type=_comma_list, help="Tags or selectors to leave out, with commas")

    sub = command("sweep", sweep, "Crawl a site", waits=True)
    sub.add_argument("url")
    sub.add_argument("--depth", type=int)
    sub.add_argument("--max-pages", type=int)
    sub.add_argument("--concurrency", type=int, help="Pages read at the same time")

    sub = command("chart", chart, "List the URLs of a site")
    sub.add_argument("url")
    sub.add_argument("--search", help="Only URLs that contain this text")

    sub = command("distill", distill, "Extract structured data with a model", waits=True)
    sub.add_argument("url")
    sub.add_argument("prompt")
    sub.add_argument("--format", choices=["text", "markdown", "json"])
    sub.add_argument("--schema", type=json.loads, help="JSON schema of the answer")

    sub = command("seek", seek, "Search the web")
    sub.add_argument("query")
    sub.add_argument("--recency-days", type=int, help="Only results of the last days")

    sub = command("flock", flock, "Batch scrape several URLs")
    sub.add_argument("urls", nargs="+")
    sub.add_argument("--formats", nargs="+", choices=FORMATS)

    command("jobs", jobs, "List the jobs, or show one").add_argument("job_id", nargs="?")

    schedules = commands.add_parser("schedule", help="Manage scheduled jobs").add_subparsers(
        required=True, metavar="action"
    )
    command("list", list_schedules, "List the schedules", group=schedules)
    command("delete", delete_schedule, "Delete a schedule", group=schedules).add_argument("schedule_id")
    sub = command("create", create_schedule, "Create a schedule", group=schedules)
    sub.add_argument("name")
    sub.add_argument("job_type", choices=["sweep", "crawl", "distill", "flock"])
    source = sub.add_mutually_exclusive_group(required=True)
    source.add_argument("request", nargs="?", type=json.loads, help="Request of the job as JSON")
    source.add_argument("--file", dest="request", type=lambda path: json.loads(Path(path).read_text()))
    when = sub.add_mutually_exclusive_group(required=True)
    when.add_argument("--cron", help="Cron expression, such as '0 9 * * *'")
    when.add_argument("--interval", type=int, help="Seconds between two runs")
    sub.add_argument("--webhook", help="URL that is told about each run")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    headers = {"Authorization": f"Bearer {args.api_key}"} if args.api_key else {}
    timeout = float(os.getenv("HUGINN_TIMEOUT", "60"))
    try:
        with httpx.Client(base_url=args.base_url, headers=headers, timeout=timeout) as client:
            answer = args.run(client, args)
    except httpx.HTTPError as exc:
        raise SystemExit(f"Error: no answer from {args.base_url}: {type(exc).__name__}") from exc
    print(json.dumps(answer, indent=2, ensure_ascii=False))
    return 1 if isinstance(answer, dict) and answer.get("success") is False else 0


if __name__ == "__main__":
    sys.exit(main())
