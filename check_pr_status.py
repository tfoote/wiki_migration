"""Check the status of submitted wiki-migration pull requests.

Reads submitted_pages.yaml, queries GitHub for every recorded PR (the main
`pr_url` and, if present, the `default_branch_pr_url`), collects all non-bot
contributor, reviewer, approver, merger, and commenter handles across PRs and
any detected follow-up PRs (via GitHub cross-reference timeline events and PR
links/references in comments and reviews), triages CLOSED PRs into MERGED or
OPEN when a follow-up PR merged or is open, and prints a listing and a summary.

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
CO_AUTHOR_NOREPLY_RE = re.compile(
    r"(?im)^\s*Co-authored-by:\s*.*?<(?:(\d+)\+)?([A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?)@users\.noreply\.github\.com>\s*$"
)

MAX_TIMELINE_PAGES = 5
MAX_LIST_PAGES = 5
_FOLLOW_UP_STATE_RANK = {"MERGED": 0, "OPEN": 1, "DRAFT": 2, "CLOSED": 3}

_KNOWN_BOT_LOGINS = frozenset({
    "mergify",
    "dependabot",
    "renovate",
    "web-flow",
    "ghost",
    "github-actions",
    "pre-commit-ci",
    "codecov-commenter",
    "cla-assistant",
    "claassistant",
    "coveralls",
    "bors",
    "ros-pull-request-builder",
    "osrf-jenkins",
})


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


def _is_bot_login(login):
    low = (login or "").strip().lower()
    if not low:
        return False
    return low.endswith("[bot]") or low in _KNOWN_BOT_LOGINS


def _is_bot_user(user):
    if not isinstance(user, dict):
        return False
    if user.get("type") == "Bot":
        return True
    return _is_bot_login(user.get("login"))


def _add_login(seen_map, login):
    """Record a non-bot GitHub login in seen_map (lowercase key -> canonical login)."""
    clean = (login or "").strip()
    if not clean or _is_bot_login(clean):
        return
    low = clean.lower()
    if low not in seen_map:
        seen_map[low] = clean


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


def _fetch_paginated_list(base_url, token=None, max_pages=MAX_LIST_PAGES):
    """Fetch a paginated GitHub REST list endpoint (per_page=100)."""
    items = []
    for page in range(1, max_pages + 1):
        url = base_url if page == 1 else f"{base_url}&page={page}"
        try:
            batch = github_api_request(url, token=token)
        except (urllib.error.HTTPError, urllib.error.URLError):
            break
        if not isinstance(batch, list):
            break
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


def fetch_timeline(owner, repo, number, token=None):
    """Fetch issue/PR timeline events (cross-references, comments, etc.)."""
    base = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/timeline?per_page=100"
    return _fetch_paginated_list(base, token=token, max_pages=MAX_TIMELINE_PAGES)


def fetch_pr_reviews(owner, repo, number, token=None):
    """Fetch PR review objects."""
    base = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}/reviews?per_page=100"
    return _fetch_paginated_list(base, token=token, max_pages=MAX_LIST_PAGES)


def fetch_pr_commits(owner, repo, number, token=None):
    """Fetch PR commit objects."""
    base = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}/commits?per_page=100"
    return _fetch_paginated_list(base, token=token, max_pages=MAX_LIST_PAGES)


def fetch_issue_comments(owner, repo, number, token=None):
    """Fetch issue-level comments on a PR."""
    base = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}/comments?per_page=100"
    return _fetch_paginated_list(base, token=token, max_pages=MAX_LIST_PAGES)


def extract_reviewers(reviews, author=""):
    """Return (reviewers, approvers) of unique non-bot human reviewer handles.

    Excludes bots, PENDING reviews, and the PR's own author (whose replies to
    inline review threads appear as COMMENTED reviews in GitHub's API).
    """
    author_low = (author or "").strip().lower()
    reviewers = {}
    per_user_state = {}
    for r in reviews or []:
        if not isinstance(r, dict):
            continue
        state = (r.get("state") or "").upper()
        if state == "PENDING":
            continue
        user = r.get("user")
        if _is_bot_user(user):
            continue
        login = ((user or {}).get("login") or "").strip()
        if not login or _is_bot_login(login):
            continue
        low = login.lower()
        if author_low and low == author_low:
            continue
        reviewers.setdefault(low, login)
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            per_user_state[low] = state
        elif state == "COMMENTED":
            per_user_state.setdefault(low, state)
    approvers = [
        reviewers[low]
        for low, st in per_user_state.items()
        if st == "APPROVED" and low in reviewers
    ]
    return (
        sorted(reviewers.values(), key=str.lower),
        sorted(approvers, key=str.lower),
    )


def extract_commit_contributors(commits, fallback_author=""):
    """Return sorted unique non-bot GitHub handles from PR commit objects.

    Collects commit author logins, committer logins (excluding bots and
    GitHub's web-flow committer), and GitHub noreply Co-authored-by handles.
    Falls back to fallback_author when no handles can be extracted from commits.
    """
    seen = {}
    for c in commits or []:
        if not isinstance(c, dict):
            continue
        for field in ("author", "committer"):
            user = c.get(field)
            if isinstance(user, dict) and not _is_bot_user(user):
                _add_login(seen, user.get("login"))
        msg = (c.get("commit") or {}).get("message") or ""
        for m in CO_AUTHOR_NOREPLY_RE.finditer(msg):
            _add_login(seen, m.group(2))
    if not seen and fallback_author:
        _add_login(seen, fallback_author)
    return sorted(seen.values(), key=str.lower)


def extract_commenters(comments, author=""):
    """Return sorted unique non-bot GitHub handles from issue comments or timeline events."""
    author_low = (author or "").strip().lower()
    seen = {}
    for c in comments or []:
        if not isinstance(c, dict):
            continue
        if "event" in c and c.get("event") != "commented":
            continue
        user = c.get("user") or c.get("actor")
        if _is_bot_user(user):
            continue
        login = ((user or {}).get("login") or "").strip()
        if not login or _is_bot_login(login):
            continue
        if author_low and login.lower() == author_low:
            continue
        _add_login(seen, login)
    return sorted(seen.values(), key=str.lower)


def _fetch_pr_cached(owner, repo, number, token=None, pr_cache=None):
    key = _pr_key(owner, repo, number)
    if pr_cache is not None and key in pr_cache:
        return pr_cache[key]
    try:
        ref_pr = github_api_request(
            f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
            token=token,
        )
    except (urllib.error.HTTPError, urllib.error.URLError):
        ref_pr = None
    if pr_cache is not None:
        pr_cache[key] = ref_pr
    return ref_pr


def _enrich_follow_up_candidate(
    fu,
    token=None,
    pr_cache=None,
    participant_cache=None,
):
    """Fetch merged_by, contributors, reviewers, approvers, and commenters for a follow-up PR."""
    try:
        so, sr, sn = parse_pr_url(fu["url"])
    except ValueError:
        return
    key = _pr_key(so, sr, sn)
    if participant_cache is not None and key in participant_cache:
        cached = participant_cache[key]
    else:
        ref_pr = _fetch_pr_cached(so, sr, sn, token=token, pr_cache=pr_cache)
        author = fu.get("author") or ""
        merged_by = ""
        issue_comment_count = 0
        if isinstance(ref_pr, dict):
            author = (ref_pr.get("user") or {}).get("login") or author
            merged_by = (ref_pr.get("merged_by") or {}).get("login") or ""
            issue_comment_count = int(ref_pr.get("comments", 0) or 0)
        fu_reviews = fetch_pr_reviews(so, sr, sn, token=token)
        reviewers, approvers = extract_reviewers(fu_reviews, author=author)
        fu_commits = fetch_pr_commits(so, sr, sn, token=token)
        contributors = extract_commit_contributors(fu_commits, fallback_author=author)
        if issue_comment_count > 0:
            fu_comments = fetch_issue_comments(so, sr, sn, token=token)
            commenters = extract_commenters(fu_comments, author=author)
        else:
            commenters = []
        cached = {
            "author": author,
            "merged_by": merged_by,
            "contributors": contributors,
            "reviewers": reviewers,
            "approvers": approvers,
            "commenters": commenters,
        }
        if participant_cache is not None:
            participant_cache[key] = cached

    fu["author"] = cached["author"] or fu.get("author") or ""
    fu["merged_by"] = cached["merged_by"]
    fu["contributors"] = list(cached["contributors"])
    fu["reviewers"] = list(cached["reviewers"])
    fu["approvers"] = list(cached["approvers"])
    fu["commenters"] = list(cached["commenters"])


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
            bp_entry = {
                "url": fu["url"],
                "number": fu["number"],
                "state": fu["state"],
            }
            for field in ("author", "merged_by", "contributors", "reviewers", "approvers", "commenters"):
                if field in fu:
                    val = fu[field]
                    bp_entry[field] = list(val) if isinstance(val, list) else val
            bp_list.append(bp_entry)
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
    timeline_events=None,
    participant_cache=None,
):
    """Detect follow-up PRs via timeline cross-references and comment/review PR refs."""
    self_key = _pr_key(owner, repo, number)
    excluded = set(known_keys or ()) | {self_key}
    events = (
        timeline_events
        if timeline_events is not None
        else fetch_timeline(owner, repo, number, token=token)
    )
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
            ref_pr = _fetch_pr_cached(ro, rr, rn, token=token, pr_cache=pr_cache)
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

    for fu in candidates.values():
        _enrich_follow_up_candidate(
            fu,
            token=token,
            pr_cache=pr_cache,
            participant_cache=participant_cache,
        )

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
    participant_cache=None,
):
    owner, repo, number = parse_pr_url(url)
    api = f"https://api.github.com/repos/{owner}/{repo}/pulls/{number}"
    pr = github_api_request(api, token=token)
    if pr.get("state") == "open" and pr.get("mergeable") is None and MERGEABLE_RETRY_DELAY:
        # GitHub computes mergeability lazily; ask again once it's had a moment.
        time.sleep(MERGEABLE_RETRY_DELAY)
        pr = github_api_request(api, token=token)
    reviews_list = fetch_pr_reviews(owner, repo, number, token=token)
    pr_author = ((pr.get("user") or {}).get("login") or "").strip()
    reviewers, approvers = extract_reviewers(reviews_list, author=pr_author)
    raw_state = _pr_state(pr.get("state"), pr.get("merged_at"), pr.get("draft"))
    created_at = pr.get("created_at", "")
    updated_at = pr.get("updated_at", "")

    should_fetch_commits = (
        raw_state == "MERGED"
        or int(pr.get("commits") or 0) > 1
        or (bool(created_at) and bool(updated_at) and updated_at != created_at)
    )
    commits_list = (
        fetch_pr_commits(owner, repo, number, token=token)
        if should_fetch_commits
        else []
    )
    contributors = extract_commit_contributors(commits_list, fallback_author=pr_author)

    timeline_events = None
    follow_ups = []
    if check_follow_ups and raw_state == "CLOSED":
        if progress is not None:
            progress.checking_follow_ups()
        timeline_events = fetch_timeline(owner, repo, number, token=token)
        follow_ups = detect_follow_up_prs(
            owner,
            repo,
            number,
            pr_created_at=created_at,
            reviews=reviews_list,
            token=token,
            known_keys=known_keys,
            pr_cache=pr_cache,
            timeline_events=timeline_events,
            participant_cache=participant_cache,
        )

    issue_comment_count = int(pr.get("comments", 0) or 0)
    if timeline_events is not None:
        commenters = extract_commenters(timeline_events, author=pr_author)
    elif issue_comment_count > 0:
        issue_comments = fetch_issue_comments(owner, repo, number, token=token)
        commenters = extract_commenters(issue_comments, author=pr_author)
    else:
        commenters = []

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
        "author": pr_author,
        "review": latest_review_state(reviews_list),
        "reviewers": reviewers,
        "approvers": approvers,
        "contributors": contributors,
        "commenters": commenters,
        "requested_reviewers": [u.get("login", "") for u in pr.get("requested_reviewers") or []]
        + [t.get("slug", "") for t in pr.get("requested_teams") or []],
        "mergeable_state": pr.get("mergeable_state") or "unknown",
        "comments": int(pr.get("comments", 0)) + int(pr.get("review_comments", 0)),
        "additions": int(pr.get("additions", 0) or 0),
        "deletions": int(pr.get("deletions", 0) or 0),
        "changed_files": int(pr.get("changed_files", 0) or 0),
        "base": (pr.get("base") or {}).get("ref", ""),
        "created_at": created_at,
        "updated_at": updated_at,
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
    participant_cache = {}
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
                            participant_cache=participant_cache,
                        )
                    )
                except (ValueError, urllib.error.HTTPError, urllib.error.URLError) as e:
                    row.update({"url": url, "state": "ERROR", "error": str(e)})
                rows.append(row)
        finally:
            if reporter is not None:
                reporter.finish()
    return rows


def collect_participants(rows):
    """Aggregate all non-bot contributor, reviewer, merger, and commenter handles across PRs and follow-ups."""
    canonical = {}
    bot_canonical = {}
    merged_direct = Counter()
    follow_ups = Counter()
    contributors = Counter()
    reviewers = Counter()
    commenters = Counter()
    bots = Counter()

    def record_human(target_set, login):
        clean = (login or "").strip()
        if not clean or _is_bot_login(clean):
            return
        low = clean.lower()
        canonical.setdefault(low, clean)
        target_set.add(low)

    def record_bot(login):
        clean = (login or "").strip()
        if not clean:
            return
        low = clean.lower()
        bot_canonical.setdefault(low, clean)
        bots[low] += 1

    for r in rows or []:
        if not isinstance(r, dict) or r.get("state") == "ERROR":
            continue
        pr_author_low = (r.get("author") or "").strip().lower()
        row_direct = set()
        row_fu = set()
        row_contrib = set()
        row_rev = set()
        row_cmt = set()

        if r.get("state") == "MERGED" and r.get("original_state") != "CLOSED":
            mb = (r.get("merged_by") or "").strip()
            if mb:
                if _is_bot_login(mb):
                    record_bot(mb)
                else:
                    record_human(row_direct, mb)

        for login in r.get("contributors") or []:
            if (login or "").strip().lower() != pr_author_low:
                record_human(row_contrib, login)
        for login in r.get("reviewers") or []:
            if (login or "").strip().lower() != pr_author_low:
                record_human(row_rev, login)
        for login in r.get("commenters") or []:
            if (login or "").strip().lower() != pr_author_low:
                record_human(row_cmt, login)

        def collect_fu_item(item):
            fu_author = (item.get("author") or "").strip()
            fu_author_low = fu_author.lower()
            if fu_author:
                record_human(row_fu, fu_author)
            fu_mb = (item.get("merged_by") or "").strip()
            if fu_mb:
                record_human(row_fu, fu_mb)
            for login in item.get("contributors") or []:
                record_human(row_fu, login)
                record_human(row_contrib, login)
            for login in item.get("reviewers") or []:
                if (login or "").strip().lower() != fu_author_low:
                    record_human(row_rev, login)
            for login in item.get("commenters") or []:
                if (login or "").strip().lower() != fu_author_low:
                    record_human(row_cmt, login)

        for fu in r.get("follow_ups") or []:
            if not isinstance(fu, dict):
                continue
            collect_fu_item(fu)
            for bp in fu.get("backports") or []:
                if isinstance(bp, dict):
                    collect_fu_item(bp)

        for low in row_direct:
            merged_direct[low] += 1
        for low in row_fu:
            follow_ups[low] += 1
        for low in row_contrib:
            contributors[low] += 1
        for low in row_rev:
            reviewers[low] += 1
        for low in row_cmt:
            commenters[low] += 1

    def ranked(counter, names):
        return [
            (names[k], count)
            for k, count in sorted(counter.items(), key=lambda kv: (-kv[1], names[kv[0]].lower()))
        ]

    return {
        "all_handles": sorted(canonical.values(), key=str.lower),
        "merged_direct": ranked(merged_direct, canonical),
        "follow_ups": ranked(follow_ups, canonical),
        "contributors": ranked(contributors, canonical),
        "reviewers": ranked(reviewers, canonical),
        "commenters": ranked(commenters, canonical),
        "bots": ranked(bots, bot_canonical),
    }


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
    participants = collect_participants(ok)
    if participants["all_handles"] or participants["bots"]:
        print(f"\nMaintainers & contributors ({len(participants['all_handles'])}):", file=out)
        for label, entries in (
            ("Merged PRs (direct):", participants["merged_direct"]),
            ("Follow-up PRs:", participants["follow_ups"]),
            ("Contributors:", participants["contributors"]),
            ("Reviewers:", participants["reviewers"]),
            ("Commenters:", participants["commenters"]),
        ):
            if entries:
                formatted = ", ".join(f"@{login} ({n})" for login, n in entries)
                print(f"  {label:<22}{formatted}", file=out)
        if participants["bots"]:
            bots_fmt = ", ".join(f"{login} ({n})" for login, n in participants["bots"])
            print(f"  {'Auto-merged (bots):':<22}{bots_fmt}", file=out)
        if participants["all_handles"]:
            all_fmt = ", ".join(f"@{h}" for h in participants["all_handles"])
            print(f"  {'All handles:':<22}{all_fmt}", file=out)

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
