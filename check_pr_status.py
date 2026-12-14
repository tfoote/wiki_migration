"""Check the status of submitted wiki-migration pull requests.

Reads submitted_pages.yaml, queries GitHub for every recorded PR (the main
`pr_url` and, if present, the `default_branch_pr_url`), inspects CLOSED PRs for
follow-up PRs (via GitHub cross-reference timeline events and PR links/references
in comments and reviews) to triage them into MERGED or OPEN when a follow-up PR
merged or is open, and prints a listing and a summary.

Usage:
    python3 check_pr_status.py [--submitted-file submitted_pages.yaml] [--json] [--no-follow-ups]

Set GITHUB_TOKEN for higher API rate limits (read-only access is enough).
"""
import argparse
import contextlib
import datetime
import json
import math
import os
import re
import sys
import time
import urllib.error
from collections import Counter

import yaml

from submit_prs import github_api_request, rate_limit_wait_hook

PR_URL = re.compile(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)")
PR_URL_IN_TEXT = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)(?![A-Za-z0-9_-])"
)
CROSS_REPO_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)\b"
)
SAME_REPO_REF_RE = re.compile(r"(?<![A-Za-z0-9_/#&])#(\d+)\b")
BACKPORT_RE = re.compile(r"\(backport #(\d+)\)", re.IGNORECASE)

_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_QUOTED_LINE_RE = re.compile(r"(?m)^\s*>.*$")
_ANY_URL_RE = re.compile(r"https?://\S+")

MAX_TIMELINE_PAGES = 5
_FOLLOW_UP_STATE_RANK = {"MERGED": 0, "OPEN": 1, "DRAFT": 2, "CLOSED": 3}


def parse_pr_url(url):
    m = PR_URL.match(url or "")
    if not m:
        raise ValueError(f"Not a GitHub pull request URL: {url}")
    return m.group(1), m.group(2), int(m.group(3))


def _pr_key(owner, repo, number):
    return (owner.lower(), repo.lower(), int(number))


def known_pr_keys(submitted):
    """Return normalized (owner, repo, number) keys for all PRs in submitted."""
    keys = set()
    for info in (submitted or {}).values():
        if not isinstance(info, dict):
            continue
        for key in ("pr_url", "default_branch_pr_url"):
            url = info.get(key)
            if not url:
                continue
            try:
                keys.add(_pr_key(*parse_pr_url(url)))
            except ValueError:
                continue
    return keys


def _pr_state(state, merged_at, draft=False):
    if merged_at:
        return "MERGED"
    if state == "closed":
        return "CLOSED"
    if draft:
        return "DRAFT"
    return "OPEN"


def _is_bot_user(user):
    if not isinstance(user, dict):
        return False
    if user.get("type") == "Bot":
        return True
    login = (user.get("login") or "").lower()
    return login.endswith("[bot]")


def extract_pr_refs_from_text(text, default_owner, default_repo):
    """Extract candidate (owner, repo, number) PR references from comment text.

    Matches full GitHub /pull/<n> URLs, cross-repo owner/repo#<n> shorthand,
    and same-repo #<n> shorthand while ignoring code blocks, HTML comments,
    quoted lines, and non-PR URL fragments.
    """
    if not text:
        return []
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _HTML_COMMENT_RE.sub(" ", cleaned)
    cleaned = _QUOTED_LINE_RE.sub(" ", cleaned)

    refs = []
    seen = set()

    def add(owner, repo, num_str):
        num = int(num_str)
        if num <= 0:
            return
        k = _pr_key(owner, repo, num)
        if k not in seen:
            seen.add(k)
            refs.append((owner, repo, num))

    for m in PR_URL_IN_TEXT.finditer(cleaned):
        add(m.group(1), m.group(2), m.group(3))

    # Remove all URLs before scanning shorthand refs so URL anchors (#123) don't match.
    no_urls = _ANY_URL_RE.sub(" ", cleaned)

    for m in CROSS_REPO_REF_RE.finditer(no_urls):
        add(m.group(1), m.group(2), m.group(3))
    no_cross = CROSS_REPO_REF_RE.sub(" ", no_urls)

    for m in SAME_REPO_REF_RE.finditer(no_cross):
        add(default_owner, default_repo, m.group(1))

    return refs


def fetch_timeline(owner, repo, number, token=None):
    """Fetch issue/PR timeline events (cross-references, comments, etc.)."""
    events = []
    base = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/timeline?per_page=100"
    for page in range(1, MAX_TIMELINE_PAGES + 1):
        url = base if page == 1 else f"{base}&page={page}"
        try:
            batch = github_api_request(url, token=token)
        except (urllib.error.HTTPError, urllib.error.URLError):
            break
        if not isinstance(batch, list):
            break
        events.extend(batch)
        if len(batch) < 100:
            break
    return events


def collapse_backports(follow_ups):
    """Attach '(backport #N)' PRs to their parent follow-up PR when present."""
    by_repo_num = {(fu["repo"].lower(), fu["number"]): fu for fu in follow_ups}
    attached = set()
    for fu in follow_ups:
        m = BACKPORT_RE.search(fu.get("title") or "")
        if not m:
            continue
        parent_key = (fu["repo"].lower(), int(m.group(1)))
        parent = by_repo_num.get(parent_key)
        if parent is None or parent is fu:
            continue
        bp_list = parent.setdefault("backports", [])
        if not any(b["number"] == fu["number"] for b in bp_list):
            bp_list.append({
                "url": fu["url"],
                "number": fu["number"],
                "state": fu["state"],
            })
        attached.add((fu["repo"].lower(), fu["number"]))
    result = []
    for fu in follow_ups:
        if (fu["repo"].lower(), fu["number"]) in attached:
            continue
        if fu.get("backports"):
            fu["backports"].sort(key=lambda b: b["number"])
        result.append(fu)
    return result


def detect_follow_up_prs(
    owner,
    repo,
    number,
    pr_created_at="",
    reviews=None,
    token=None,
    known_keys=None,
    pr_cache=None,
):
    """Detect follow-up PRs via timeline cross-references and comment/review PR refs."""
    self_key = _pr_key(owner, repo, number)
    excluded = set(known_keys or ()) | {self_key}
    events = fetch_timeline(owner, repo, number, token=token)
    candidates = {}

    # 1. Inbound GitHub cross-reference events from other PRs.
    for ev in events:
        if not isinstance(ev, dict) or ev.get("event") != "cross-referenced":
            continue
        src = (ev.get("source") or {}).get("issue") or {}
        pr_meta = src.get("pull_request")
        if not isinstance(pr_meta, dict):
            continue
        src_url = pr_meta.get("html_url") or src.get("html_url") or ""
        try:
            so, sr, sn = parse_pr_url(src_url)
        except ValueError:
            continue
        key = _pr_key(so, sr, sn)
        if key in excluded:
            continue
        st = _pr_state(src.get("state"), pr_meta.get("merged_at"), src.get("draft"))
        ref_closed = pr_meta.get("merged_at") or src.get("closed_at") or ""
        if st in ("MERGED", "CLOSED") and pr_created_at and ref_closed and ref_closed < pr_created_at:
            continue
        existing = candidates.get(key)
        if existing:
            if "cross-reference" not in existing["via"]:
                existing["via"].append("cross-reference")
        else:
            candidates[key] = {
                "url": src_url,
                "repo": f"{so}/{sr}",
                "number": sn,
                "state": st,
                "title": src.get("title") or "",
                "author": (src.get("user") or {}).get("login", ""),
                "created_at": src.get("created_at") or "",
                "closed_at": ref_closed,
                "via": ["cross-reference"],
            }

    # 2. Outbound PR references mentioned in non-bot comments or review bodies.
    comment_texts = []
    for ev in events:
        if not isinstance(ev, dict) or ev.get("event") != "commented":
            continue
        if _is_bot_user(ev.get("user") or ev.get("actor")):
            continue
        if ev.get("body"):
            comment_texts.append(ev["body"])
    for rev in reviews or []:
        if not isinstance(rev, dict) or _is_bot_user(rev.get("user")):
            continue
        if rev.get("body"):
            comment_texts.append(rev["body"])

    seen_refs = set()
    for text in comment_texts:
        for ro, rr, rn in extract_pr_refs_from_text(text, owner, repo):
            key = _pr_key(ro, rr, rn)
            if key in excluded or key in seen_refs:
                continue
            seen_refs.add(key)
            if key in candidates:
                if "comment" not in candidates[key]["via"]:
                    candidates[key]["via"].append("comment")
                continue
            if pr_cache is not None and key in pr_cache:
                ref_pr = pr_cache[key]
            else:
                try:
                    ref_pr = github_api_request(
                        f"https://api.github.com/repos/{ro}/{rr}/pulls/{rn}",
                        token=token,
                    )
                except (urllib.error.HTTPError, urllib.error.URLError):
                    ref_pr = None
                if pr_cache is not None:
                    pr_cache[key] = ref_pr
            if not isinstance(ref_pr, dict) or not ref_pr.get("html_url"):
                continue
            st = _pr_state(ref_pr.get("state"), ref_pr.get("merged_at"), ref_pr.get("draft"))
            ref_closed = ref_pr.get("merged_at") or ref_pr.get("closed_at") or ""
            if st in ("MERGED", "CLOSED") and pr_created_at and ref_closed and ref_closed < pr_created_at:
                continue
            candidates[key] = {
                "url": ref_pr["html_url"],
                "repo": f"{ro}/{rr}",
                "number": rn,
                "state": st,
                "title": ref_pr.get("title") or "",
                "author": (ref_pr.get("user") or {}).get("login", ""),
                "created_at": ref_pr.get("created_at") or "",
                "closed_at": ref_closed,
                "via": ["comment"],
            }

    collapsed = collapse_backports(list(candidates.values()))
    repo_lower = f"{owner}/{repo}".lower()
    collapsed.sort(
        key=lambda fu: (
            _FOLLOW_UP_STATE_RANK.get(fu["state"], 99),
            0 if fu["repo"].lower() == repo_lower else 1,
            0 if "comment" in fu.get("via", []) else 1,
            fu["number"],
        )
    )
    return collapsed


def follow_up_status(row):
    """Aggregate state of detected follow-up PRs ('MERGED', 'OPEN', 'CLOSED', or '')."""
    follow_ups = row.get("follow_ups") or []
    if not follow_ups:
        return ""
    states = {fu.get("state") for fu in follow_ups}
    if "MERGED" in states:
        return "MERGED"
    if "OPEN" in states or "DRAFT" in states:
        return "OPEN"
    return "CLOSED"


def latest_review_state(reviews):
    """Most recent decisive review per reviewer, then the overall verdict."""
    per_user = {}
    for r in reviews:
        state = r.get("state")
        user = (r.get("user") or {}).get("login")
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            per_user[user] = state
        elif state == "COMMENTED":
            per_user.setdefault(user, state)
    states = set(per_user.values())
    if "CHANGES_REQUESTED" in states:
        return "CHANGES_REQUESTED"
    if "APPROVED" in states:
        return "APPROVED"
    if "COMMENTED" in states:
        return "COMMENTED"
    return ""


def format_wait_duration(seconds):
    """Format a wait duration in seconds as a compact human-readable string."""
    if seconds <= 0:
        return "0s"
    total_secs = max(1, int(math.ceil(seconds)))
    hours, rem = divmod(total_secs, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


class ProgressReporter:
    """Displays PR checking progress and rate-limit wait countdowns on stderr."""

    def __init__(self, stream=None, tty_interval=1.0, non_tty_interval=60.0):
        self.stream = stream
        self.tty_interval = tty_interval
        self.non_tty_interval = non_tty_interval
        self.is_tty = bool(
            stream is not None and hasattr(stream, "isatty") and stream.isatty()
        )
        self._current_index = 0
        self._total = 0
        self._current_label = ""
        self._line_active = False

    def _write_inline(self, text):
        if self.stream is None:
            return
        if self.is_tty:
            self.stream.write(f"\r{text}\x1b[K")
            self.stream.flush()
            self._line_active = True
        else:
            self.stream.write(f"{text}\n")
            self.stream.flush()

    def _break_inline(self):
        if self.stream is not None and self.is_tty and self._line_active:
            self.stream.write("\n")
            self.stream.flush()
            self._line_active = False

    def start_pr(self, index, total, package, kind, url):
        self._current_index = index
        self._total = total
        pkg_label = package + (" (default)" if kind == "default-branch" else "")
        try:
            owner, repo, number = parse_pr_url(url)
            pr_ref = f"{owner}/{repo}#{number}"
        except ValueError:
            pr_ref = url
        self._current_label = f"{pkg_label} ({pr_ref})"
        self._write_inline(f"Checking PR [{index} of {total}] {self._current_label}...")

    def checking_follow_ups(self):
        if self.stream is None:
            return
        if self.is_tty:
            self._write_inline(
                f"Checking PR [{self._current_index} of {self._total}] "
                f"{self._current_label} (checking follow-ups)..."
            )
        else:
            self.stream.write(
                f"  PR [{self._current_index} of {self._total}] closed; checking for follow-up PRs...\n"
            )
            self.stream.flush()

    def on_rate_limit(
        self,
        sleep_time,
        kind,
        desc,
        message,
        wake_dt,
        retry=None,
        max_retries=None,
    ):
        wake_str = wake_dt.strftime("%H:%M:%S %Z")
        wait_str = format_wait_duration(sleep_time)
        ctx = (
            f" on PR [{self._current_index} of {self._total}]"
            if self._total
            else ""
        )
        retry_str = (
            f" (retry {retry}/{max_retries})"
            if retry is not None and max_retries is not None
            else ""
        )
        msg_str = f": {message}" if message else ""
        if self.stream is not None:
            self._break_inline()
            self.stream.write(
                f"Rate limit hit{ctx}: {desc}{msg_str}{retry_str}\n"
                f"  Waiting {wait_str} for rate limit reset (until {wake_str})...\n"
            )
            self.stream.flush()

        interval = self.tty_interval if self.is_tty else self.non_tty_interval
        remaining = max(0.0, float(sleep_time))
        first_tick = True
        while remaining > 0:
            if self.stream is not None:
                if self.is_tty:
                    self._write_inline(
                        f"  Rate limit timeout: {format_wait_duration(remaining)} remaining "
                        f"(resumes at {wake_str})..."
                    )
                elif not first_tick:
                    self.stream.write(
                        f"  Rate limit timeout: {format_wait_duration(remaining)} remaining "
                        f"(resumes at {wake_str})...\n"
                    )
                    self.stream.flush()
            first_tick = False
            chunk = min(interval, remaining) if interval > 0 else remaining
            before = time.monotonic()
            time.sleep(chunk)
            elapsed = time.monotonic() - before
            remaining -= max(chunk, elapsed)

        if self.stream is not None:
            if self.is_tty:
                self.stream.write("\r\x1b[K")
                self.stream.flush()
                self._line_active = False
                if self._total:
                    self._write_inline(
                        f"Checking PR [{self._current_index} of {self._total}] "
                        f"{self._current_label}..."
                    )
            else:
                self.stream.write(f"  Rate limit wait complete; resuming{ctx}...\n")
                self.stream.flush()

    def finish(self):
        if self.stream is None:
            return
        if self.is_tty and self._line_active:
            self.stream.write("\r\x1b[K")
            self.stream.flush()
            self._line_active = False


def fetch_pr_status(
    url,
    token=None,
    check_follow_ups=True,
    known_keys=None,
    pr_cache=None,
    progress=None,
):
    owner, repo, number = parse_pr_url(url)
    api = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}"
    pr = github_api_request(api, token=token)
    if pr.get("state") == "open" and pr.get("mergeable") is None and MERGEABLE_RETRY_DELAY:
        # GitHub computes mergeability lazily; ask again once it's had a moment.
        time.sleep(MERGEABLE_RETRY_DELAY)
        pr = github_api_request(api, token=token)
    try:
        reviews = github_api_request(f"{api}/reviews?per_page=100", token=token)
    except urllib.error.HTTPError:
        reviews = []
    reviews_list = reviews if isinstance(reviews, list) else []
    raw_state = _pr_state(pr.get("state"), pr.get("merged_at"), pr.get("draft"))
    created_at = pr.get("created_at", "")
    follow_ups = []
    if check_follow_ups and raw_state == "CLOSED":
        if progress is not None:
            progress.checking_follow_ups()
        follow_ups = detect_follow_up_prs(
            owner,
            repo,
            number,
            pr_created_at=created_at,
            reviews=reviews_list,
            token=token,
            known_keys=known_keys,
            pr_cache=pr_cache,
        )
    state = raw_state
    fu_status = follow_up_status({"follow_ups": follow_ups})
    if raw_state == "CLOSED" and fu_status in ("MERGED", "OPEN"):
        state = fu_status
    row = {
        "url": url,
        "repo": f"{owner}/{repo}",
        "number": number,
        "state": state,
        "original_state": raw_state,
        "review": latest_review_state(reviews_list),
        "requested_reviewers": [u.get("login", "") for u in pr.get("requested_reviewers") or []]
        + [t.get("slug", "") for t in pr.get("requested_teams") or []],
        "mergeable_state": pr.get("mergeable_state") or "unknown",
        "comments": int(pr.get("comments", 0)) + int(pr.get("review_comments", 0)),
        "additions": int(pr.get("additions", 0) or 0),
        "deletions": int(pr.get("deletions", 0) or 0),
        "changed_files": int(pr.get("changed_files", 0) or 0),
        "base": (pr.get("base") or {}).get("ref", ""),
        "created_at": created_at,
        "updated_at": pr.get("updated_at", ""),
        "closed_at": pr.get("merged_at") or pr.get("closed_at") or "",
        "merged_by": (pr.get("merged_by") or {}).get("login", ""),
        "follow_ups": follow_ups,
    }
    row["next"] = next_step(row)
    return row


# Seconds to wait before re-fetching a PR whose mergeability isn't computed yet.
MERGEABLE_RETRY_DELAY = 2

# Next step for an open PR, in the order shown in the summary.
NEXT_STEPS = [
    ("READY", "Ready to merge", "approved and mergeable"),
    ("REVIEW", "Needs review", "no approving review yet"),
    ("CHANGES", "Changes requested", "a reviewer requested changes"),
    ("CONFLICT", "Merge conflicts", "branch conflicts with the base branch"),
    ("BEHIND", "Behind base", "approved, but must be updated with the base branch"),
    ("BLOCKED", "Blocked", "approved, but blocked by required checks or reviews"),
    ("DRAFT", "Draft", "marked as draft"),
    ("FOLLOWUP", "Open follow-up", "original PR closed; follow-up PR is open"),
]


def next_step(row):
    """Classify what an open PR is waiting on ('' for merged/closed PRs).

    Uses the review verdict plus GitHub's mergeable_state: clean (mergeable),
    unstable (mergeable, non-required checks failing), has_hooks, dirty
    (conflicts), behind (needs update), blocked (required checks/reviews
    missing), unknown (not computed). Closed PRs triaged into OPEN via an open
    follow-up PR are classified as FOLLOWUP.
    """
    if row["state"] in ("MERGED", "CLOSED", "ERROR"):
        return ""
    if row["state"] == "OPEN" and row.get("original_state") == "CLOSED":
        return "FOLLOWUP"
    if row["state"] == "DRAFT":
        return "DRAFT"
    if row["review"] == "CHANGES_REQUESTED":
        return "CHANGES"
    merge = row.get("mergeable_state", "unknown")
    if merge == "dirty":
        return "CONFLICT"
    if row["review"] != "APPROVED":
        return "REVIEW"
    if merge == "behind":
        return "BEHIND"
    if merge == "blocked":
        return "BLOCKED"
    # clean / unstable / has_hooks are mergeable; "unknown" after an approval
    # is treated as ready (GitHub hadn't computed it yet).
    return "READY"


def days_since(timestamp, now=None):
    if not timestamp:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc)
    then = datetime.datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
    return (now - then).days


def collect(submitted, token=None, check_follow_ups=True, progress=None):
    """Return a list of status rows, one per PR."""
    known_keys = known_pr_keys(submitted) if check_follow_ups else None
    pr_cache = {}
    items = []
    for package, info in sorted(submitted.items()):
        for kind, key in (("main", "pr_url"), ("default-branch", "default_branch_pr_url")):
            url = info.get(key)
            if url:
                items.append((package, kind, info, url))

    reporter = (
        progress
        if isinstance(progress, ProgressReporter)
        else (ProgressReporter(progress) if progress is not None else None)
    )
    total = len(items)
    rows = []

    hook_ctx = (
        rate_limit_wait_hook(reporter.on_rate_limit)
        if reporter is not None
        else contextlib.nullcontext()
    )
    with hook_ctx:
        try:
            for idx, (package, kind, info, url) in enumerate(items, 1):
                if reporter is not None:
                    reporter.start_pr(idx, total, package, kind, url)
                row = {"package": package, "kind": kind, "queue": info.get("source_queue", "")}
                try:
                    row.update(
                        fetch_pr_status(
                            url,
                            token=token,
                            check_follow_ups=check_follow_ups,
                            known_keys=known_keys,
                            pr_cache=pr_cache,
                            progress=reporter,
                        )
                    )
                except (ValueError, urllib.error.HTTPError, urllib.error.URLError) as e:
                    row.update({"url": url, "state": "ERROR", "error": str(e)})
                rows.append(row)
        finally:
            if reporter is not None:
                reporter.finish()
    return rows


def format_follow_up_cell(row):
    follow_ups = row.get("follow_ups") or []
    if not follow_ups:
        return "-"
    primary = follow_ups[0]
    if primary["repo"].lower() == (row.get("repo") or "").lower():
        ref = f"#{primary['number']}"
    else:
        ref = f"{primary['repo']}#{primary['number']}"
    text = f"{ref} ({primary['state'].lower()})"
    more = len(follow_ups) - 1
    if more:
        text += f" +{more}"
    else:
        bp = len([b for b in primary.get("backports") or [] if b.get("state") != "CLOSED"])
        if bp:
            text += f" (+{bp} bp)"
    return text


def _format_follow_up_detail(fu):
    title = f" {fu['title']}" if fu.get("title") else ""
    bp = [b for b in fu.get("backports") or [] if b.get("state") != "CLOSED"]
    bp_note = f" (+{len(bp)} backport{'s' if len(bp) != 1 else ''})" if bp else ""
    via = ", ".join(fu.get("via") or [])
    via_note = f" [via {via}]" if via else ""
    return f"{fu['url']} [{fu['state']}]{title}{bp_note}{via_note}"


def print_listing(rows, out=None):
    out = out or sys.stdout
    headers = ["Package", "PR", "Base", "State", "Review", "Next", "Cmts", "Lines", "Files",
               "Age", "Idle", "Follow-up"]
    table = []
    for r in rows:
        if r["state"] == "ERROR":
            table.append([r["package"], r["url"], "", "ERROR", r.get("error", "")[:40],
                          "", "", "", "", "", "", ""])
            continue
        age = days_since(r["created_at"])
        idle = days_since(r["closed_at"] or r["updated_at"])
        table.append([
            r["package"] + (" (default)" if r["kind"] == "default-branch" else ""),
            f"{r['repo']}#{r['number']}",
            r["base"],
            r["state"],
            r["review"].replace("_", " ").lower() or "-",
            r.get("next") or "-",
            str(r["comments"]),
            f"+{r['additions']}/-{r['deletions']}",
            str(r["changed_files"]),
            f"{age}d" if age is not None else "",
            f"{idle}d" if idle is not None else "",
            format_follow_up_cell(r),
        ])
    widths = [max(len(h), *(len(row[i]) for row in table)) if table else len(h)
              for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers), file=out)
    print(fmt.format(*("-" * w for w in widths)), file=out)
    for row in table:
        print(fmt.format(*row), file=out)
    print("\nAge = days since opened; Idle = days since last update (or since merge/close);\n"
          "Lines = lines added/removed; Files = files changed;\n"
          "Follow-up = follow-up PR detected on a closed PR (triages CLOSED into MERGED or OPEN; bp = backports);\n"
          "Next = " + ", ".join(f"{key} ({desc})" for key, _, desc in NEXT_STEPS) + ".",
          file=out)


def print_summary(rows, submitted, out=None):
    out = out or sys.stdout
    ok = [r for r in rows if r["state"] != "ERROR"]
    states = Counter(r["state"] for r in ok)
    total = len(ok)
    print("\nSummary", file=out)
    print("=======", file=out)
    print(f"Packages submitted:   {len(submitted)}", file=out)
    print(f"Pull requests:        {len(rows)}"
          + (f" ({len(rows) - total} could not be checked)" if len(rows) != total else ""),
          file=out)
    for state in ("MERGED", "OPEN", "DRAFT", "CLOSED"):
        n = states.get(state, 0)
        pct = f" ({100 * n / total:.0f}%)" if total else ""
        print(f"  {state.capitalize() + ':':<20}{n}{pct}", file=out)
        if state in ("MERGED", "OPEN") and n:
            via_fu = sum(
                1 for r in ok
                if r["state"] == state and r.get("original_state") == "CLOSED"
            )
            if via_fu:
                print(f"    {'Direct:':<18}{n - via_fu}", file=out)
                print(f"    {'Via follow-up PR:':<18}{via_fu}", file=out)

    def line_totals(selected):
        return (sum(r["additions"] for r in selected), sum(r["deletions"] for r in selected),
                sum(r["changed_files"] for r in selected))

    print("Lines changed:", file=out)
    for label, selected in (
        ("All PRs:", ok),
        ("Merged:", [r for r in ok if r["state"] == "MERGED"]),
        ("Open/draft:", [r for r in ok if r["state"] in ("OPEN", "DRAFT")]),
        ("Closed:", [r for r in ok if r["state"] == "CLOSED"]),
    ):
        added, removed, files = line_totals(selected)
        print(f"  {label:<20}+{added}/-{removed} in {files} file(s)", file=out)

    by_pkg = {}
    for r in ok:
        by_pkg.setdefault(r["package"], []).append(r)
    merged_pkgs = sorted(
        p for p, rs in by_pkg.items() if any(r["state"] == "MERGED" for r in rs)
    )
    direct_merged_pkgs = {
        p for p, rs in by_pkg.items()
        if any(r["state"] == "MERGED" and r.get("original_state") != "CLOSED" for r in rs)
    }
    via_fu_merged_pkgs = [p for p in merged_pkgs if p not in direct_merged_pkgs]
    closed_pkgs = sorted(
        p for p, rs in by_pkg.items()
        if rs and all(r["state"] == "CLOSED" for r in rs)
    )
    merged_note = (
        f" ({len(direct_merged_pkgs)} direct, {len(via_fu_merged_pkgs)} via follow-up PR)"
        if via_fu_merged_pkgs
        else ""
    )
    print(f"Packages with a merged PR:          {len(merged_pkgs)}{merged_note}", file=out)
    print(f"Packages with all PRs closed (won't fix): {len(closed_pkgs)}"
          + (f": {', '.join(closed_pkgs)}" if closed_pkgs else ""), file=out)

    merged_via_fu = [
        r for r in ok if r["state"] == "MERGED" and r.get("original_state") == "CLOSED"
    ]
    if merged_via_fu:
        print(f"\nMerged via follow-up PR ({len(merged_via_fu)}):", file=out)
        for r in merged_via_fu:
            pkg_label = r["package"] + (" (default)" if r["kind"] == "default-branch" else "")
            print(f"  {pkg_label}: {r['url']}", file=out)
            for fu in r.get("follow_ups") or []:
                print(f"    -> {_format_follow_up_detail(fu)}", file=out)
        print(file=out)

    open_rows = [r for r in ok if r["state"] in ("OPEN", "DRAFT")]
    if open_rows:
        print("Next steps for open PRs:", file=out)
        steps = Counter(r.get("next") for r in open_rows)
        for key, label, _ in NEXT_STEPS:
            print(f"  {label + ':':<20}{steps.get(key, 0)}", file=out)
        for key, label, desc in NEXT_STEPS:
            group = [r for r in open_rows if r.get("next") == key]
            if not group:
                continue
            print(f"\n{label} ({desc}):", file=out)
            for r in sorted(group, key=lambda r: -(days_since(r["created_at"]) or 0)):
                extras = [f"{days_since(r['created_at'])}d old"]
                if key == "FOLLOWUP":
                    pkg_label = r["package"] + (" (default)" if r["kind"] == "default-branch" else "")
                    print(f"  {pkg_label}: {r['url']} ({'; '.join(extras)})", file=out)
                    for fu in r.get("follow_ups") or []:
                        print(f"    -> {_format_follow_up_detail(fu)}", file=out)
                else:
                    if r["comments"]:
                        extras.append(f"{r['comments']} comments")
                    if key == "REVIEW" and r.get("requested_reviewers"):
                        extras.append("requested: " + ", ".join(r["requested_reviewers"]))
                    if r.get("mergeable_state") == "unstable":
                        extras.append("some checks failing")
                    print(f"  {r['package']}: {r['url']} ({'; '.join(extras)})", file=out)
        oldest = max(open_rows, key=lambda r: days_since(r["created_at"]) or 0)
        oldest_fu = ""
        if oldest.get("original_state") == "CLOSED" and oldest.get("follow_ups"):
            oldest_fu = f" (follow-up: {oldest['follow_ups'][0]['url']})"
        print(f"\nOldest open PR: {oldest['package']} "
              f"({days_since(oldest['created_at'])}d) {oldest['url']}{oldest_fu}", file=out)
    errors = [r for r in rows if r["state"] == "ERROR"]
    if errors:
        print("Could not check:", file=out)
        for r in errors:
            print(f"  {r['package']}: {r['url']} ({r.get('error', '')})", file=out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--submitted-file", default="submitted_pages.yaml")
    parser.add_argument("--json", action="store_true", help="Print rows as JSON instead of a table.")
    parser.add_argument(
        "--no-follow-ups",
        action="store_true",
        help="Skip querying CLOSED PR timelines/comments for follow-up PRs.",
    )
    args = parser.parse_args(argv)

    if not os.path.exists(args.submitted_file):
        print(f"Error: {args.submitted_file} not found.")
        return 1
    with open(args.submitted_file, "r", encoding="utf-8") as f:
        submitted = yaml.safe_load(f) or {}
    if not submitted:
        print("No submitted packages.")
        return 0

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print("Note: GITHUB_TOKEN not set; using unauthenticated GitHub API "
              "requests (60/hour).", file=sys.stderr)

    rows = collect(
        submitted,
        token,
        check_follow_ups=not args.no_follow_ups,
        progress=sys.stderr,
    )
    if args.json:
        print(json.dumps(rows, indent=1))
    else:
        print_listing(rows)
        print_summary(rows, submitted)
    return 0


if __name__ == "__main__":
    sys.exit(main())
