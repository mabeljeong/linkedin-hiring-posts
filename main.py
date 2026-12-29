"""Orchestrator: search LinkedIn posts -> filter -> diff -> email -> save state.

One-time login (opens a Chrome window; log in by hand):
    python main.py --login

Run:
    python main.py

Dry run (no email, no state write), only the first company batch:
    python main.py --dry-run --limit-batches 1
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from datetime import datetime
import traceback
from dataclasses import replace
from pathlib import Path

from config import (
    AGENCIES,
    AGENCY_BATCH_SIZE,
    AGENCY_QUERY_TEMPLATES,
    COMPANY_QUERY_TEMPLATES,
    GENERIC_QUERIES,
    company_batches,
    company_keyword,
    validate_queries,
)
from location import classify_location
from relevance import reject_reason
from notify import MissingCredentialsError, send_alert_email, send_new_posts_email
from scraper import (
    NotAuthenticatedError,
    Post,
    check_auth,
    interactive_login,
    is_job_seeker,
    is_person_post,
    is_promoted,
    is_staffing,
    launch_browser,
    search_posts,
    works_at_or_hiring_for,
)

STATE_PATH = Path(__file__).parent / "state" / "seen_posts.json"
PROFILE_DIR = os.environ.get(
    "LINKEDIN_PROFILE_DIR", str(Path.home() / ".config" / "linkedin-posts-profile")
)
MIN_DELAY_MS = int(os.environ.get("LINKEDIN_MIN_DELAY_MS", "20000"))
MAX_DELAY_MS = int(os.environ.get("LINKEDIN_MAX_DELAY_MS", "45000"))
# "soft": drop posts that mention only non-US places; keep ones with no location.
# "strict": keep only posts that explicitly mention a US location.
# "off": no location filtering.
US_FILTER = os.environ.get("US_FILTER", "soft").strip().lower()


def load_seen_ids() -> set[str]:
    if not STATE_PATH.exists():
        return set()
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8") or "[]")
    except json.JSONDecodeError:
        print(f"[state] WARNING: could not parse {STATE_PATH}, starting fresh")
        return set()
    if isinstance(raw, list):
        return set(raw)
    return set()


def save_seen_ids(ids: set[str]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(sorted(ids), indent=2) + "\n", encoding="utf-8")


def _pause(page) -> None:
    page.wait_for_timeout(random.randint(MIN_DELAY_MS, MAX_DELAY_MS))


def _region_allowed(region: str) -> bool:
    if US_FILTER == "off":
        return True
    if US_FILTER == "strict":
        return region == "us"
    return region in ("us", "unknown")


def collect_posts(
    page,
    batches: list[dict[str, tuple[str, ...]]],
    parts: list[str],
    skip_generic: bool,
    seen_ids: set[str],
    agency_batches: list[dict[str, tuple[str, ...]]] = (),
) -> tuple[set[str], list[Post]]:
    """Return (ids of every post seen, new posts that passed the filters).

    Company searches run first, then agency searches, then generic ones, so a
    post found by more than one keeps the most specific label.
    """
    all_ids: set[str] = set()
    run_keys: set[str] = set()  # keys of posts already kept in this run
    found: dict[str, Post] = {}
    # (query, log tag, section, companies the post must belong to)
    searches: list[tuple[str, str, str, dict[str, tuple[str, ...]]]] = []
    for i, batch in enumerate(batches, 1):
        for label in parts:
            template = COMPANY_QUERY_TEMPLATES[label]
            searches.append((template.format(company=company_keyword(batch)), f"batch{i}/{label}", "company", batch))
    for i, batch in enumerate(agency_batches, 1):
        for label in parts:
            template = AGENCY_QUERY_TEMPLATES[label]
            searches.append((template.format(company=company_keyword(batch)), f"agency{i}/{label}", "agency", batch))
    if not skip_generic:
        searches += [(q, "generic", "generic", {}) for q in GENERIC_QUERIES]

    for n, (query, tag, section, batch) in enumerate(searches, 1):
        if n > 1:
            _pause(page)

        stats: Counter[str] = Counter()

        def select(p: Post, batch=batch, stats=stats, agency=section == "agency") -> Post | None:
            stats["read"] += 1
            keys = p.dedup_keys
            if any(k in seen_ids or k in run_keys for k in keys):
                stats["already seen"] += 1
                return None
            if not is_person_post(p) or is_promoted(p):
                stats["company page/ad/job seeker/staffing"] += 1
                return None
            # Agency recruiters write "contract, W2" and "looking for a new role?";
            # for their posts those don't mean staffing spam or a job seeker.
            if not agency and (is_job_seeker(p) or is_staffing(p)):
                stats["company page/ad/job seeker/staffing"] += 1
                return None
            reason = reject_reason(p, agency=agency)
            if reason:
                stats[reason] += 1
                return None
            region = classify_location(f"{p.headline} {p.card_text}")
            if not _region_allowed(region):
                stats["non-US"] += 1
                return None
            company = ""
            if batch:
                company = next((name for name, aliases in batch.items() if works_at_or_hiring_for(p, aliases)), "")
                if not company:
                    stats["not a target agency" if agency else "not a target company"] += 1
                    return None
            return replace(p, company=company, region=region)

        try:
            ids, kept = search_posts(page, query, section=section, select=select)
        except NotAuthenticatedError:
            raise
        except Exception as exc:
            print(f"[{n}/{len(searches)} {tag}] ERROR: {exc}")
            continue

        all_ids.update(ids)
        sent = 0
        for p in kept:
            # The link identifies a post even if its text changed since last time.
            keys = p.dedup_keys + p.link_keys
            if any(k in seen_ids or k in run_keys for k in keys):
                stats["already seen"] += 1
                all_ids.update(keys)
                continue
            found[p.post_id] = p
            run_keys.update(keys)
            all_ids.update(keys)
            sent += 1
        read = stats.pop("read", 0)
        skipped = ", ".join(f"{v} {k}" for k, v in stats.most_common())
        print(f"[{n}/{len(searches)} {tag}] {read:>3} posts, {sent:>3} new + matched"
              f"{' (skipped: ' + skipped + ')' if skipped else ''}")

    return all_ids, list(found.values())


def _alert(subject: str, body: str) -> None:
    try:
        send_alert_email(subject, body)
    except MissingCredentialsError as exc:
        print(f"[notify] SKIPPED alert: {exc}")
    except Exception as exc:
        print(f"[notify] ERROR sending alert: {exc}")


def login(profile_dir: str) -> int:
    with launch_browser(profile_dir, headless=False) as page:
        return 0 if interactive_login(page) else 1


def resolve_parts(part: str) -> list[str]:
    """"auto": data searches in morning runs, ai searches in afternoon runs."""
    if part == "all":
        return list(COMPANY_QUERY_TEMPLATES)
    if part == "auto":
        return ["data"] if datetime.now().hour < 12 else ["ai"]
    return [part]


def run(
    dry_run: bool,
    headed: bool,
    part: str,
    limit_batches: int | None,
    skip_generic: bool,
    skip_companies: bool,
    skip_agencies: bool = False,
) -> int:
    seen_ids = load_seen_ids()
    print(f"[state] Loaded {len(seen_ids)} previously-seen post ids")

    validate_queries()
    batches = [] if skip_companies else company_batches()[:limit_batches]
    agency_batches = [] if skip_agencies else company_batches(AGENCIES, AGENCY_BATCH_SIZE)
    parts = resolve_parts(part)
    print(f"[plan] company searches: {', '.join(parts)} x {len(batches)} batches"
          f"{f' + agencies ({len(AGENCIES)})' if agency_batches else ''}"
          f"{'' if skip_generic else ' + generic'}")

    with launch_browser(PROFILE_DIR, headless=not headed) as page:
        try:
            check_auth(page)
            all_ids, new_posts = collect_posts(page, batches, parts, skip_generic, seen_ids, agency_batches)
        except NotAuthenticatedError as exc:
            print(f"[linkedin] ERROR: {exc}")
            if not dry_run:
                _alert(
                    "LinkedIn login needed",
                    f"{exc}\n\nRun `python main.py --login` and log in again.",
                )
            return 1

    print(f"[scrape] {len(new_posts)} new posts after all filters")
    for p in new_posts:
        tag = p.company or "generic"
        print(f"  + [{tag}|{p.region}] {p.author} | {p.headline[:60]}\n      {p.url}")

    if dry_run:
        print("[dry-run] Skipping email + state save")
        return 0

    if new_posts:
        try:
            send_new_posts_email(new_posts)
        except MissingCredentialsError as exc:
            # Don't save state, or these posts would never be emailed.
            print(f"[notify] ERROR: {exc} Not saving state.")
            return 1
        except Exception as exc:
            print(f"[notify] ERROR: {exc}")
            return 1

    # Record filtered-out posts too, so they aren't re-checked every run.
    updated = seen_ids | all_ids
    save_seen_ids(updated)
    print(f"[state] Saved {len(updated)} post ids to {STATE_PATH}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Find LinkedIn posts from people hiring for data/AI roles."
    )
    ap.add_argument("--login", action="store_true", help="Open Chrome to log in by hand, then exit.")
    ap.add_argument("--headed", action="store_true", help="Show the browser window while searching.")
    ap.add_argument("--dry-run", action="store_true", help="Print results; don't email or update state.")
    ap.add_argument(
        "--part",
        choices=["auto", "data", "ai", "all"],
        default="auto",
        help="Which company searches to run. auto = data before noon, ai after.",
    )
    ap.add_argument("--limit-batches", type=int, default=None, help="Only search the first N company batches.")
    ap.add_argument("--skip-generic", action="store_true", help="Skip the generic (no-company) searches.")
    ap.add_argument("--skip-companies", action="store_true", help="Skip the per-company searches.")
    ap.add_argument("--skip-agencies", action="store_true", help="Skip the recruiting-agency searches.")
    args = ap.parse_args()
    if args.login:
        return login(PROFILE_DIR)
    try:
        return run(
            args.dry_run, args.headed, args.part, args.limit_batches,
            args.skip_generic, args.skip_companies, args.skip_agencies,
        )
    except Exception:
        err = traceback.format_exc()
        print(err)
        if not args.dry_run:
            _alert("Run failed", f"The scraper crashed:\n\n{err[-3000:]}\n\nLog: logs/run.log")
        return 1


if __name__ == "__main__":
    sys.exit(main())
