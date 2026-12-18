"""Generate a ROS Wiki -> Repository documentation migration Sankey infographic.

Combines the pipeline YAML files (current_pages.yaml, export_pages.yaml,
extend_pages.yaml, submitted_pages.yaml) with saved JSON output from
`check_pr_status.py --json` to produce a clean, ROS-branded SVG infographic
(plus high-DPI PNG and optional interactive HTML).

Usage:
    python3 check_pr_status.py --json > pr_status.json
    python3 generate_infographic.py --pr-status pr_status.json
"""
import argparse
import datetime
import html
import json
import math
import os
import shutil
import subprocess
import sys

import yaml

from count_results import STANDARD_KEYS

# Canvas geometry (widescreen, crisp for Discourse, slides, and social media)
CANVAS_W = 1400
CANVAS_H = 912
FONT_STACK = "'Lato', 'Roboto', 'DejaVu Sans', system-ui, -apple-system, sans-serif"

DEFAULT_DISCOURSE_URL = (
    "https://discourse.openrobotics.org/t/ros-wiki-content-migration-effort/59926"
)
DEFAULT_REPO_URL = "https://github.com/tfoote/wiki_migration"
DEFAULT_TIMELINE_TITLE = "ROS Wiki Migration — Merge Progress & Contributors"

# Distinct palette for top organizations stacked bar in timeline view
ORG_PALETTE = [
    "#059669",  # emerald
    "#0284C7",  # sky/teal
    "#2563EB",  # ROS blue
    "#6366F1",  # indigo
    "#8B5CF6",  # violet
    "#D97706",  # amber
    "#0D9488",  # deep teal
    "#E11D48",  # rose
    "#94A3B8",  # slate (remaining orgs)
]

# ROS-branded clean light theme palette
COLORS = {
    "bg": "#F8FAFC",
    "card": "#FFFFFF",
    "border": "#E2E8F0",
    "navy": "#22314E",
    "navy_light": "#2C426B",
    "text": "#0F172A",
    "text_muted": "#475569",
    "text_subtle": "#64748B",
    "matched": "#22314E",
    "no_readme": "#2563EB",
    "has_readme": "#6366F1",
    "archived": "#94A3B8",
    "submitted": "#0284C7",
    "ready": "#0EA5E9",
    "pending": "#818CF8",
    "skipped": "#CBD5E1",
    "merged": "#059669",
    "merged_fu": "#10B981",
    "open": "#D97706",
    "open_fu": "#F59E0B",
    "closed": "#E11D48",
    "unchecked": "#94A3B8",
}


def _select_review_key(group_data, explicit_key=None):
    """Choose the review key to inspect for a queue YAML dict.

    If explicit_key is provided, uses it directly. Otherwise chooses the
    non-standard review key with the most reviewed entries (breaking ties by
    reverse alphabetical name so e.g. 'tully2' wins over 'tully1').
    """
    if explicit_key:
        return explicit_key
    detected = set()
    for info in group_data.values():
        if isinstance(info, dict):
            for k in info:
                if k not in STANDARD_KEYS:
                    detected.add(k)
    if not detected:
        return None

    def score(rk):
        reviewed = sum(
            1 for info in group_data.values()
            if isinstance(info, dict) and info.get(rk) is not None
        )
        return (reviewed, rk)

    return max(detected, key=score)


def _count_file_lines(path, base_dirs=()):
    """Return line count of path (checking base_dirs if relative), or 0 if absent."""
    if not path:
        return 0
    candidates = [path]
    if not os.path.isabs(path):
        for d in base_dirs:
            if d:
                candidates.append(os.path.join(d, path))
    for cand in candidates:
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8", errors="replace") as f:
                    return sum(1 for _ in f)
            except OSError:
                return 0
    return 0


def _classify_queue_reviews(group_data, pkg_lines_map, review_key=None):
    """Return counts and line totals for ready/skipped/pending in a queue dict."""
    rk = _select_review_key(group_data, explicit_key=review_key)
    ready = skipped = pending = 0
    ready_lines = skipped_lines = pending_lines = 0
    for pkg, info in group_data.items():
        lines = pkg_lines_map.get(pkg, 0)
        if not isinstance(info, dict) or not rk or info.get(rk) is None:
            pending += 1
            pending_lines += lines
            continue
        val = str(info[rk]).strip().lower()
        if val == "ready":
            ready += 1
            ready_lines += lines
        else:
            skipped += 1
            skipped_lines += lines
    return {
        "ready": ready,
        "skipped": skipped,
        "pending": pending,
        "ready_lines": ready_lines,
        "skipped_lines": skipped_lines,
        "pending_lines": pending_lines,
        "review_key": rk,
    }


def _parse_repo_owner_name(repo_str):
    """Extract 'owner/repo' from either 'owner/repo' or a GitHub repo URL."""
    if not repo_str:
        return None
    s = repo_str.strip().rstrip("/")
    if s.endswith(".git"):
        s = s[:-4]
    if "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    parts = [p for p in s.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return None


def load_migration_data(
    pr_status_file,
    current_file="current_pages.yaml",
    export_file="export_pages.yaml",
    extend_file="extend_pages.yaml",
    submitted_file="submitted_pages.yaml",
    review_key=None,
):
    """Load YAML pipeline state + check_pr_status.py JSON and compute all metrics."""
    with open(pr_status_file, "r", encoding="utf-8") as f:
        pr_rows = json.load(f)
    if not isinstance(pr_rows, list):
        raise ValueError(f"Expected a JSON list of PR rows in {pr_status_file}")

    current = {}
    if current_file and os.path.exists(current_file):
        with open(current_file, "r", encoding="utf-8") as f:
            current = yaml.safe_load(f) or {}

    export_disk = {}
    if export_file and os.path.exists(export_file):
        with open(export_file, "r", encoding="utf-8") as f:
            export_disk = yaml.safe_load(f) or {}

    extend_disk = {}
    if extend_file and os.path.exists(extend_file):
        with open(extend_file, "r", encoding="utf-8") as f:
            extend_disk = yaml.safe_load(f) or {}

    submitted = {}
    if submitted_file and os.path.exists(submitted_file):
        with open(submitted_file, "r", encoding="utf-8") as f:
            submitted = yaml.safe_load(f) or {}

    # 1. Pipeline correlation counts (matching count_results.py semantics)
    base_dirs = [
        os.path.dirname(os.path.abspath(p))
        for p in (current_file, export_file, extend_file, submitted_file)
        if p and os.path.exists(p)
    ]

    total_wiki_pages = len(current)
    matched_count = 0
    unmatched_count = 0
    archived_pkgs = []
    export_data = {}
    extend_data = {}

    for k, v in current.items():
        if not isinstance(v, dict):
            continue
        is_unmatched = bool(v.get("unmatched", False))
        is_archived = bool(v.get("repository_archived", False))
        if is_unmatched:
            unmatched_count += 1
        elif "repository" in v:
            matched_count += 1
            if is_archived:
                archived_pkgs.append(k)
        if not is_unmatched and not is_archived and "repository" in v:
            if v.get("readme_exists") is True:
                extend_data[k] = dict(v)
            else:
                export_data[k] = dict(v)

    archived_count = len(archived_pkgs)

    for k, v in export_disk.items():
        if isinstance(v, dict):
            export_data.setdefault(k, {}).update(v)
    for k, v in extend_disk.items():
        if isinstance(v, dict):
            extend_data.setdefault(k, {}).update(v)

    for k in submitted:
        export_data.pop(k, None)
        extend_data.pop(k, None)

    # 2. PR-level & package-level status from check_pr_status.py --json
    ok_rows = [r for r in pr_rows if isinstance(r, dict) and r.get("state") != "ERROR"]
    error_rows = [r for r in pr_rows if isinstance(r, dict) and r.get("state") == "ERROR"]

    by_pkg = {}
    for r in ok_rows:
        pkg = r.get("package")
        if pkg:
            by_pkg.setdefault(pkg, []).append(r)

    submitted_pkgs = set(submitted.keys()) if submitted else set(by_pkg.keys())

    # Resolve canonical line count per package so line totals conserve across every Sankey stage:
    # - Submitted packages with checked PRs use their main PR's additions (avoiding default-branch caveat inflation)
    # - All other packages use their converted markdown_output/<pkg>.md file if available
    pkg_lines_map = {}
    all_pkg_infos = {}
    for src_dict in (current, export_data, extend_data, submitted):
        for pkg, info in src_dict.items():
            if isinstance(info, dict):
                all_pkg_infos.setdefault(pkg, {}).update(info)

    def _canonical_pkg_lines(pkg):
        if pkg in pkg_lines_map:
            return pkg_lines_map[pkg]
        rs = by_pkg.get(pkg) or []
        if rs:
            main_rs = [r for r in rs if r.get("kind") == "main"]
            chosen = main_rs[0] if main_rs else max(rs, key=lambda r: int(r.get("additions", 0) or 0))
            val = int(chosen.get("additions", 0) or 0)
            if val > 0:
                pkg_lines_map[pkg] = val
                return val
        info = all_pkg_infos.get(pkg) or {}
        mf = info.get("markdown_file") or f"markdown_output/{pkg}.md"
        val = _count_file_lines(mf, base_dirs=base_dirs)
        pkg_lines_map[pkg] = val
        return val

    for pkg in set(archived_pkgs) | set(export_data) | set(extend_data) | submitted_pkgs:
        _canonical_pkg_lines(pkg)

    # Split submitted packages by whether they originally lacked a README
    sub_from_export = 0
    sub_from_extend = 0
    sub_from_export_lines = 0
    sub_from_extend_lines = 0
    for k, info in submitted.items():
        if not isinstance(info, dict):
            continue
        q = info.get("source_queue", "")
        pl = pkg_lines_map.get(k, 0)
        if q == "extend_pages.yaml" or (not q and info.get("readme_exists") is True):
            sub_from_extend += 1
            sub_from_extend_lines += pl
        else:
            sub_from_export += 1
            sub_from_export_lines += pl

    if not submitted:
        sub_from_export = len(submitted_pkgs)
        sub_from_export_lines = sum(pkg_lines_map.get(k, 0) for k in submitted_pkgs)

    export_reviews = _classify_queue_reviews(export_data, pkg_lines_map, review_key=review_key)
    extend_reviews = _classify_queue_reviews(extend_data, pkg_lines_map, review_key=review_key)

    no_readme_total = sub_from_export + len(export_data)
    has_readme_total = sub_from_extend + len(extend_data)
    active_total = no_readme_total + has_readme_total
    if not current:
        matched_count = active_total + archived_count
        total_wiki_pages = matched_count

    archived_lines = sum(pkg_lines_map.get(k, 0) for k in archived_pkgs)
    export_queue_lines = sum(pkg_lines_map.get(k, 0) for k in export_data)
    extend_queue_lines = sum(pkg_lines_map.get(k, 0) for k in extend_data)
    no_readme_lines = sub_from_export_lines + export_queue_lines
    has_readme_lines = sub_from_extend_lines + extend_queue_lines
    matched_lines = no_readme_lines + has_readme_lines + archived_lines

    pkg_merged_direct = 0
    pkg_merged_via_fu = 0
    pkg_open_direct = 0
    pkg_open_via_fu = 0
    pkg_closed = 0
    pkg_unchecked = 0

    lines_unique_submitted = 0
    lines_unique_merged = 0
    lines_unique_open = 0
    lines_unique_closed = 0
    lines_unique_unchecked = 0

    for pkg in sorted(submitted_pkgs):
        rs = by_pkg.get(pkg) or []
        pkg_lines = pkg_lines_map.get(pkg, 0)
        lines_unique_submitted += pkg_lines
        if not rs:
            pkg_unchecked += 1
            lines_unique_unchecked += pkg_lines
            continue

        merged_rs = [r for r in rs if r.get("state") == "MERGED"]
        open_rs = [r for r in rs if r.get("state") in ("OPEN", "DRAFT")]

        if merged_rs:
            lines_unique_merged += pkg_lines
            if any(r.get("original_state") != "CLOSED" for r in merged_rs):
                pkg_merged_direct += 1
            else:
                pkg_merged_via_fu += 1
        elif open_rs:
            lines_unique_open += pkg_lines
            if any(r.get("original_state") != "CLOSED" for r in open_rs):
                pkg_open_direct += 1
            else:
                pkg_open_via_fu += 1
        else:
            lines_unique_closed += pkg_lines
            pkg_closed += 1

    # PR-level aggregates
    prs_merged_direct = sum(
        1 for r in ok_rows if r.get("state") == "MERGED" and r.get("original_state") != "CLOSED"
    )
    prs_merged_via_fu = sum(
        1 for r in ok_rows if r.get("state") == "MERGED" and r.get("original_state") == "CLOSED"
    )
    prs_open_direct = sum(
        1 for r in ok_rows
        if r.get("state") in ("OPEN", "DRAFT") and r.get("original_state") != "CLOSED"
    )
    prs_open_via_fu = sum(
        1 for r in ok_rows
        if r.get("state") == "OPEN" and r.get("original_state") == "CLOSED"
    )
    prs_closed = sum(1 for r in ok_rows if r.get("state") == "CLOSED")
    prs_main = sum(1 for r in ok_rows if r.get("kind") == "main")
    prs_default = sum(1 for r in ok_rows if r.get("kind") == "default-branch")

    lines_merged_prs = sum(
        int(r.get("additions", 0) or 0) for r in ok_rows if r.get("state") == "MERGED"
    )
    lines_all_prs = sum(int(r.get("additions", 0) or 0) for r in ok_rows)
    files_merged_prs = sum(
        int(r.get("changed_files", 0) or 0) for r in ok_rows if r.get("state") == "MERGED"
    )
    files_all_prs = sum(int(r.get("changed_files", 0) or 0) for r in ok_rows)

    # Distinct repos and organizations across submitted packages/PRs
    repos = set()
    for info in submitted.values():
        if isinstance(info, dict):
            rn = _parse_repo_owner_name(info.get("repository"))
            if rn:
                repos.add(rn.lower())
    for r in ok_rows:
        rn = _parse_repo_owner_name(r.get("repo"))
        if rn:
            repos.add(rn.lower())
    orgs = {r.split("/", 1)[0] for r in repos if "/" in r}

    merged_repos = set()
    for r in ok_rows:
        if r.get("state") == "MERGED":
            rn = _parse_repo_owner_name(r.get("repo"))
            if rn:
                merged_repos.add(rn.lower())

    attachments_submitted = sum(
        len(info.get("attachments") or [])
        for info in submitted.values()
        if isinstance(info, dict)
    )

    return {
        "wiki": {
            "total": total_wiki_pages,
            "matched": matched_count,
            "unmatched": unmatched_count,
            "archived": archived_count,
            "active": active_total,
            "no_readme": no_readme_total,
            "has_readme": has_readme_total,
        },
        "queues": {
            "sub_from_export": sub_from_export,
            "sub_from_extend": sub_from_extend,
            "export_ready": export_reviews["ready"],
            "export_skipped": export_reviews["skipped"],
            "export_pending": export_reviews["pending"],
            "extend_ready": extend_reviews["ready"],
            "extend_skipped": extend_reviews["skipped"],
            "extend_pending": extend_reviews["pending"],
        },
        "packages": {
            "submitted": len(submitted_pkgs),
            "ready": export_reviews["ready"] + extend_reviews["ready"],
            "skipped": export_reviews["skipped"] + extend_reviews["skipped"],
            "pending": export_reviews["pending"] + extend_reviews["pending"],
            "merged": pkg_merged_direct + pkg_merged_via_fu,
            "merged_direct": pkg_merged_direct,
            "merged_via_followup": pkg_merged_via_fu,
            "open": pkg_open_direct + pkg_open_via_fu,
            "open_direct": pkg_open_direct,
            "open_via_followup": pkg_open_via_fu,
            "closed": pkg_closed,
            "unchecked": pkg_unchecked,
        },
        "prs": {
            "total": len(pr_rows),
            "ok": len(ok_rows),
            "error": len(error_rows),
            "main": prs_main,
            "default": prs_default,
            "merged": prs_merged_direct + prs_merged_via_fu,
            "merged_direct": prs_merged_direct,
            "merged_via_followup": prs_merged_via_fu,
            "open": prs_open_direct + prs_open_via_fu,
            "open_direct": prs_open_direct,
            "open_via_followup": prs_open_via_fu,
            "closed": prs_closed,
        },
        "volume": {
            "lines_matched": matched_lines,
            "lines_no_readme": no_readme_lines,
            "lines_has_readme": has_readme_lines,
            "lines_archived": archived_lines,
            "lines_ready": export_reviews["ready_lines"] + extend_reviews["ready_lines"],
            "lines_skipped": export_reviews["skipped_lines"] + extend_reviews["skipped_lines"],
            "lines_pending": export_reviews["pending_lines"] + extend_reviews["pending_lines"],
            "lines_unique_submitted": lines_unique_submitted,
            "lines_unique_merged": lines_unique_merged,
            "lines_unique_open": lines_unique_open,
            "lines_unique_closed": lines_unique_closed,
            "lines_unique_unchecked": lines_unique_unchecked,
            "lines_all_prs": lines_all_prs,
            "lines_merged_prs": lines_merged_prs,
            "files_all_prs": files_all_prs,
            "files_merged_prs": files_merged_prs,
            "attachments_submitted": attachments_submitted,
            "unique_repos": len(repos),
            "merged_repos": len(merged_repos),
            "unique_orgs": len(orgs),
        },
        "timeline": _build_timeline_stats(ok_rows, pkg_lines_map),
    }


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


def _is_bot_login(login):
    low = (login or "").strip().lower()
    if not low:
        return False
    return low.endswith("[bot]") or low in _KNOWN_BOT_LOGINS


def _extract_iso_date(ts):
    if not ts or len(ts) < 10:
        return None
    try:
        return datetime.date.fromisoformat(ts[:10])
    except ValueError:
        return None


def _build_timeline_stats(ok_rows, pkg_lines_map):
    """Compute daily cumulative merge progress, maintainer/reviewer leaderboard, and orgs."""
    created_dates = sorted(
        d for d in (_extract_iso_date(r.get("created_at")) for r in ok_rows) if d is not None
    )

    merge_events = []
    by_who = {}
    by_bot = {}
    comment_counts = {}
    canonical_names = {}
    bot_canonical = {}
    by_org = {}
    pkg_first_merge = {}
    open_fu_authors_map = {}

    def _norm_human(login):
        clean = (login or "").strip()
        if not clean or _is_bot_login(clean):
            return None
        low = clean.lower()
        canonical_names.setdefault(low, clean)
        return low

    def _get_person(low):
        return by_who.setdefault(low, {
            "login": canonical_names[low],
            "direct_prs": 0,
            "followup_prs": 0,
            "review_contrib_prs": 0,
            "reviews_given": 0,
            "contributed_prs": 0,
            "commented_prs": 0,
            "pkgs": set(),
            "merged_pkgs": set(),
            "repos": set(),
            "pr_lines": 0,
        })

    def _record_bot_merge(login, is_followup, pkg, repo, pr_lines):
        clean = (login or "").strip()
        if not clean:
            return
        low = clean.lower()
        bot_canonical.setdefault(low, clean)
        entry = by_bot.setdefault(low, {
            "login": bot_canonical[low],
            "direct_prs": 0,
            "followup_prs": 0,
            "pkgs": set(),
            "repos": set(),
            "pr_lines": 0,
        })
        if is_followup:
            entry["followup_prs"] += 1
        else:
            entry["direct_prs"] += 1
        if pkg:
            entry["pkgs"].add(pkg)
        if repo:
            entry["repos"].add(repo.lower())
        entry["pr_lines"] += pr_lines

    for r in ok_rows:
        pkg = r.get("package") or ""
        repo = _parse_repo_owner_name(r.get("repo")) or (r.get("repo") or "")
        org = repo.split("/", 1)[0] if "/" in repo else (repo or "unknown")
        pr_lines = int(r.get("additions", 0) or 0)
        pr_author_low = (r.get("author") or "").strip().lower()
        state = r.get("state")
        is_merged = state == "MERGED"
        is_followup = is_merged and r.get("original_state") == "CLOSED"
        follow_ups = [fu for fu in (r.get("follow_ups") or []) if isinstance(fu, dict)]

        row_direct = set()
        row_followup = set()
        row_contribs = set()
        row_reviewers = set()
        row_commenters = set()

        # Direct PR merge attribution
        if is_merged and not is_followup:
            mb = (r.get("merged_by") or "").strip()
            if mb:
                if _is_bot_login(mb):
                    _record_bot_merge(mb, False, pkg, repo, pr_lines)
                else:
                    low = _norm_human(mb)
                    if low:
                        row_direct.add(low)

        # Submitted PR commit contributors (excluding the PR submitter)
        for login in r.get("contributors") or []:
            low = _norm_human(login)
            if low and low != pr_author_low:
                row_contribs.add(low)

        # Submitted PR reviewers (excluding the PR submitter)
        for login in r.get("reviewers") or []:
            low = _norm_human(login)
            if low and low != pr_author_low:
                row_reviewers.add(low)

        # Submitted PR commenters (excluding the PR submitter)
        for login in r.get("commenters") or []:
            low = _norm_human(login)
            if low and low != pr_author_low:
                row_commenters.add(low)

        # Follow-up PRs and any collapsed backports
        merged_fus = [fu for fu in follow_ups if fu.get("state") == "MERGED"]
        if is_followup and not merged_fus and follow_ups:
            merged_fus = follow_ups[:1]

        def _collect_fu_participants(item, counts_as_merged_fu):
            fu_author = (item.get("author") or "").strip()
            fu_author_low = fu_author.lower()
            if fu_author:
                low = _norm_human(fu_author)
                if low:
                    row_contribs.add(low)
                    if counts_as_merged_fu:
                        row_followup.add(low)
            fu_mb = (item.get("merged_by") or "").strip()
            if fu_mb and not _is_bot_login(fu_mb):
                low = _norm_human(fu_mb)
                if low:
                    if counts_as_merged_fu:
                        row_followup.add(low)
                    else:
                        row_contribs.add(low)
            for login in item.get("contributors") or []:
                low = _norm_human(login)
                if low:
                    row_contribs.add(low)
                    if counts_as_merged_fu:
                        row_followup.add(low)
            for login in item.get("reviewers") or []:
                low = _norm_human(login)
                if low and low != fu_author_low:
                    row_reviewers.add(low)
            for login in item.get("commenters") or []:
                low = _norm_human(login)
                if low and low != fu_author_low:
                    row_commenters.add(low)

        for fu in follow_ups:
            fu_is_merged = is_followup and (fu in merged_fus)
            _collect_fu_participants(fu, fu_is_merged)
            if state == "OPEN" and r.get("original_state") == "CLOSED":
                low = _norm_human(fu.get("author"))
                if low:
                    open_fu_authors_map[low] = canonical_names[low]
            for bp in fu.get("backports") or []:
                if isinstance(bp, dict):
                    bp_merged = is_followup and bp.get("state") == "MERGED"
                    _collect_fu_participants(bp, bp_merged)

        # Record merge timeline event & org breakdown for MERGED PRs
        if is_merged:
            if is_followup:
                primary_fu = merged_fus[0] if merged_fus else {}
                merge_date = _extract_iso_date(primary_fu.get("closed_at") or r.get("closed_at"))
            else:
                merge_date = _extract_iso_date(r.get("closed_at"))

            event_people = sorted(
                {canonical_names[low] for low in (row_direct | row_followup | row_contribs | row_reviewers)},
                key=str.lower,
            )
            merge_events.append({
                "date": merge_date,
                "package": pkg,
                "repo": repo,
                "org": org,
                "people": event_people,
                "is_followup": is_followup,
                "pr_lines": pr_lines,
            })

            if pkg and merge_date is not None:
                prev = pkg_first_merge.get(pkg)
                if prev is None or merge_date < prev:
                    pkg_first_merge[pkg] = merge_date

            org_entry = by_org.setdefault(org, {"org": org, "prs": 0, "repos": set(), "pkgs": set()})
            org_entry["prs"] += 1
            if repo:
                org_entry["repos"].add(repo.lower())
            if pkg:
                org_entry["pkgs"].add(pkg)

        # Credit each person at most once per PR row across the stacked bar segments
        row_active = row_direct | row_followup | row_contribs | row_reviewers
        for low in row_active:
            entry = _get_person(low)
            if low in row_direct:
                entry["direct_prs"] += 1
            elif low in row_followup:
                entry["followup_prs"] += 1
            else:
                entry["review_contrib_prs"] += 1

            if low in row_reviewers:
                entry["reviews_given"] += 1
            if low in row_contribs:
                entry["contributed_prs"] += 1
            if low in row_commenters:
                entry["commented_prs"] += 1

            if pkg:
                entry["pkgs"].add(pkg)
                if is_merged:
                    entry["merged_pkgs"].add(pkg)
            if repo:
                entry["repos"].add(repo.lower())
            if is_merged:
                entry["pr_lines"] += pr_lines

        for low in row_commenters:
            comment_counts[low] = comment_counts.get(low, 0) + 1
            if low in by_who and low not in row_active:
                by_who[low]["commented_prs"] += 1

    # Build daily cumulative series
    dated_events = [ev for ev in merge_events if ev["date"] is not None]
    series = []
    merge_start = None
    merge_end = None
    active_days = 0
    prs_per_week = 0.0

    if dated_events:
        merge_start = min(ev["date"] for ev in dated_events)
        merge_end = max(ev["date"] for ev in dated_events)
        events_by_day = {}
        for ev in dated_events:
            events_by_day.setdefault(ev["date"], []).append(ev)
        active_days = len(events_by_day)

        pkgs_by_day = {}
        for pkg, dt in pkg_first_merge.items():
            pkgs_by_day.setdefault(dt, []).append(pkg)

        span_days = max(1, (merge_end - merge_start).days + 1)
        prs_per_week = len(dated_events) / max(1.0, span_days / 7.0)

        cum_direct = 0
        cum_fu = 0
        cum_pkgs = 0
        cum_lines = 0
        cur = merge_start
        while cur <= merge_end:
            day_evs = events_by_day.get(cur, [])
            d_direct = sum(1 for ev in day_evs if not ev["is_followup"])
            d_fu = sum(1 for ev in day_evs if ev["is_followup"])
            cum_direct += d_direct
            cum_fu += d_fu

            day_pkgs = pkgs_by_day.get(cur, [])
            cum_pkgs += len(day_pkgs)
            cum_lines += sum(pkg_lines_map.get(pkg, 0) for pkg in day_pkgs)

            day_contribs = sorted(
                {u for ev in day_evs for u in ev["people"]},
                key=str.lower,
            )
            series.append({
                "date": cur.isoformat(),
                "daily_direct": d_direct,
                "daily_followup": d_fu,
                "daily_total": d_direct + d_fu,
                "cum_direct": cum_direct,
                "cum_followup": cum_fu,
                "cum_total": cum_direct + cum_fu,
                "cum_pkgs": cum_pkgs,
                "cum_unique_lines": cum_lines,
                "contributors": day_contribs,
            })
            cur += datetime.timedelta(days=1)

    human_contributors = []
    for low, d in by_who.items():
        unique_lines = sum(pkg_lines_map.get(pkg, 0) for pkg in d["merged_pkgs"])
        merged_prs = d["direct_prs"] + d["followup_prs"]
        total_prs = merged_prs + d["review_contrib_prs"]
        human_contributors.append({
            "login": d["login"],
            "direct_prs": d["direct_prs"],
            "followup_prs": d["followup_prs"],
            "review_contrib_prs": d["review_contrib_prs"],
            "merged_prs": merged_prs,
            "total_prs": total_prs,
            "reviews_given": d["reviews_given"],
            "contributed_prs": d["contributed_prs"],
            "commented_prs": comment_counts.get(low, d["commented_prs"]),
            "packages": len(d["pkgs"]),
            "repos": len(d["repos"]),
            "unique_lines": unique_lines,
            "pr_lines": d["pr_lines"],
        })

    bot_contributors = []
    for d in by_bot.values():
        unique_lines = sum(pkg_lines_map.get(pkg, 0) for pkg in d["pkgs"])
        bot_contributors.append({
            "login": d["login"],
            "direct_prs": d["direct_prs"],
            "followup_prs": d["followup_prs"],
            "total_prs": d["direct_prs"] + d["followup_prs"],
            "packages": len(d["pkgs"]),
            "repos": len(d["repos"]),
            "unique_lines": unique_lines,
            "pr_lines": d["pr_lines"],
        })

    human_contributors.sort(
        key=lambda c: (-c["total_prs"], -c["merged_prs"], -c["unique_lines"], c["login"].lower())
    )
    bot_contributors.sort(key=lambda c: (-c["total_prs"], c["login"].lower()))

    landed_logins = {c["login"].lower() for c in human_contributors if c["merged_prs"] > 0}
    open_only_authors = sorted(
        (name for low, name in open_fu_authors_map.items() if low not in landed_logins),
        key=str.lower,
    )

    active_logins = {c["login"].lower() for c in human_contributors}
    commenters_only = [
        {"login": canonical_names[low], "comments": count}
        for low, count in comment_counts.items()
        if low not in active_logins
    ]
    commenters_only.sort(key=lambda c: (-c["comments"], c["login"].lower()))

    all_handles = sorted(
        {c["login"] for c in human_contributors} | {c["login"] for c in commenters_only},
        key=str.lower,
    )

    orgs = [
        {
            "org": o["org"],
            "prs": o["prs"],
            "repos": len(o["repos"]),
            "packages": len(o["pkgs"]),
        }
        for o in by_org.values()
    ]
    orgs.sort(key=lambda o: (-o["prs"], -o["packages"], o["org"].lower()))

    return {
        "pr_created_start": created_dates[0].isoformat() if created_dates else "",
        "pr_created_end": created_dates[-1].isoformat() if created_dates else "",
        "merge_start": merge_start.isoformat() if merge_start else "",
        "merge_end": merge_end.isoformat() if merge_end else "",
        "active_merge_days": active_days,
        "prs_per_week": round(prs_per_week, 1),
        "series": series,
        "contributors": human_contributors,
        "commenters": commenters_only,
        "all_handles": all_handles,
        "bot_contributors": bot_contributors,
        "open_followup_authors": open_only_authors,
        "orgs": orgs,
    }


def _pct(part, whole):
    if not whole:
        return "0%"
    val = 100.0 * part / whole
    if 0 < val < 1:
        return "<1%"
    return f"{round(val)}%"


def _lines_detail(lines, suffix=""):
    """Format a callout detail string pairing line count with an optional note."""
    parts = []
    if lines > 0:
        parts.append(f"{lines:,} lines")
    if suffix:
        parts.append(suffix)
    return " · ".join(parts)


def build_sankey_graph(stats):
    """Construct the 4-column Sankey nodes and links for the Noetic migration funnel."""
    w = stats["wiki"]
    q = stats["queues"]
    p = stats["packages"]
    v = stats["volume"]

    matched = w["matched"]
    submitted = p["submitted"]

    # Build sub-labels cleanly with line counts on every callout
    merged_note = f"{p['merged_via_followup']} via follow-up" if p["merged_via_followup"] else ""
    open_note = f"{p['open_via_followup']} open follow-up" if p["open_via_followup"] else ""
    matched_detail = _lines_detail(
        v["lines_matched"],
        "" if v["lines_matched"] else (f"of {w['total']:,} wiki pages" if w["total"] > matched else ""),
    )

    raw_nodes = [
        # Column 0: Source
        {
            "id": "matched",
            "col": 0,
            "value": matched,
            "lines": v["lines_matched"],
            "label": "Matched Noetic",
            "sub": f"{matched:,} packages",
            "detail": matched_detail,
            "color": COLORS["matched"],
            "label_side": "left",
        },
        # Column 1: Repo audit
        {
            "id": "no_readme",
            "col": 1,
            "value": w["no_readme"],
            "lines": v["lines_no_readme"],
            "label": "No README",
            "sub": f"{w['no_readme']:,} pkgs ({_pct(w['no_readme'], matched)})",
            "detail": _lines_detail(v["lines_no_readme"], "active repos"),
            "color": COLORS["no_readme"],
            "label_side": "right",
        },
        {
            "id": "has_readme",
            "col": 1,
            "value": w["has_readme"],
            "lines": v["lines_has_readme"],
            "label": "Has README",
            "sub": f"{w['has_readme']:,} pkgs ({_pct(w['has_readme'], matched)})",
            "detail": _lines_detail(v["lines_has_readme"], "active repos"),
            "color": COLORS["has_readme"],
            "label_side": "right",
        },
        {
            "id": "archived",
            "col": 1,
            "value": w["archived"],
            "lines": v["lines_archived"],
            "label": "Archived Repos",
            "sub": f"{w['archived']:,} pkgs ({_pct(w['archived'], matched)})",
            "detail": _lines_detail(v["lines_archived"], "read-only"),
            "color": COLORS["archived"],
            "label_side": "right",
        },
        # Column 2: Review & submission
        {
            "id": "submitted",
            "col": 2,
            "value": submitted,
            "lines": v["lines_unique_submitted"],
            "label": "PRs Submitted",
            "sub": f"{submitted:,} pkgs ({_pct(submitted, matched)})",
            "detail": _lines_detail(v["lines_unique_submitted"], f"{stats['prs']['total']:,} PRs"),
            "color": COLORS["submitted"],
            "label_side": "right",
        },
        {
            "id": "ready",
            "col": 2,
            "value": p["ready"],
            "lines": v["lines_ready"],
            "label": "Ready to Submit",
            "sub": f"{p['ready']:,} pkgs ({_pct(p['ready'], matched)})",
            "detail": _lines_detail(v["lines_ready"], "queued"),
            "color": COLORS["ready"],
            "label_side": "right",
        },
        {
            "id": "skipped",
            "col": 2,
            "value": p["skipped"],
            "lines": v["lines_skipped"],
            "label": "Reviewed & Skipped",
            "sub": f"{p['skipped']:,} pkgs ({_pct(p['skipped'], matched)})",
            "detail": _lines_detail(v["lines_skipped"], "not needed"),
            "color": COLORS["skipped"],
            "label_side": "right",
        },
        {
            "id": "pending",
            "col": 2,
            "value": p["pending"],
            "lines": v["lines_pending"],
            "label": "Pending Review",
            "sub": f"{p['pending']:,} pkgs ({_pct(p['pending'], matched)})",
            "detail": _lines_detail(v["lines_pending"], "has README"),
            "color": COLORS["pending"],
            "label_side": "right",
        },
        # Column 3: PR outcomes (for submitted packages)
        {
            "id": "merged",
            "col": 3,
            "value": p["merged"],
            "lines": v["lines_unique_merged"],
            "label": "Merged into Repos",
            "sub": f"{p['merged']:,} pkgs ({_pct(p['merged'], submitted)} of PRs)",
            "detail": _lines_detail(v["lines_unique_merged"], merged_note),
            "color": COLORS["merged"],
            "label_side": "right",
            "highlight": True,
        },
        {
            "id": "open",
            "col": 3,
            "value": p["open"],
            "lines": v["lines_unique_open"],
            "label": "Open / In Review",
            "sub": f"{p['open']:,} pkgs ({_pct(p['open'], submitted)} of PRs)",
            "detail": _lines_detail(v["lines_unique_open"], open_note),
            "color": COLORS["open"],
            "label_side": "right",
        },
        {
            "id": "closed",
            "col": 3,
            "value": p["closed"],
            "lines": v["lines_unique_closed"],
            "label": "Closed (Won't Fix)",
            "sub": f"{p['closed']:,} pkgs ({_pct(p['closed'], submitted)} of PRs)",
            "detail": _lines_detail(v["lines_unique_closed"], "no follow-up"),
            "color": COLORS["closed"],
            "label_side": "right",
        },
        {
            "id": "unchecked",
            "col": 3,
            "value": p["unchecked"],
            "lines": v["lines_unique_unchecked"],
            "label": "Unchecked",
            "sub": f"{p['unchecked']:,} pkgs",
            "detail": _lines_detail(v["lines_unique_unchecked"], "missing / error"),
            "color": COLORS["unchecked"],
            "label_side": "right",
        },
    ]

    nodes = [n for n in raw_nodes if n["value"] > 0]
    present = {n["id"] for n in nodes}

    raw_links = [
        ("matched", "no_readme", w["no_readme"]),
        ("matched", "has_readme", w["has_readme"]),
        ("matched", "archived", w["archived"]),
        ("no_readme", "submitted", q["sub_from_export"]),
        ("no_readme", "ready", q["export_ready"]),
        ("no_readme", "skipped", q["export_skipped"]),
        ("no_readme", "pending", q["export_pending"]),
        ("has_readme", "submitted", q["sub_from_extend"]),
        ("has_readme", "ready", q["extend_ready"]),
        ("has_readme", "skipped", q["extend_skipped"]),
        ("has_readme", "pending", q["extend_pending"]),
        ("submitted", "merged", p["merged"]),
        ("submitted", "open", p["open"]),
        ("submitted", "closed", p["closed"]),
        ("submitted", "unchecked", p["unchecked"]),
    ]
    links = [
        {"source": s, "target": t, "value": val}
        for s, t, val in raw_links
        if val > 0 and s in present and t in present
    ]
    return nodes, links


def _resolve_label_positions(items, y_min, y_max, min_gap=8.0):
    """Resolve vertical label centers so adjacent label blocks never overlap.

    items: list of dicts with 'ideal_y' and 'height'. Returns list of center y.
    """
    if not items:
        return []
    centers = [it["ideal_y"] for it in items]
    heights = [it["height"] for it in items]

    # Clamp first item inside top bound
    centers[0] = max(y_min + heights[0] / 2.0, centers[0])
    # Forward pass: push overlapping labels downward
    for i in range(1, len(items)):
        min_center = centers[i - 1] + (heights[i - 1] + heights[i]) / 2.0 + min_gap
        if centers[i] < min_center:
            centers[i] = min_center

    # Backward pass: pull upward if bottom label overflowed y_max
    overflow = (centers[-1] + heights[-1] / 2.0) - y_max
    if overflow > 0:
        centers[-1] -= overflow
        for i in range(len(items) - 2, -1, -1):
            max_center = centers[i + 1] - (heights[i] + heights[i + 1]) / 2.0 - min_gap
            if centers[i] > max_center:
                centers[i] = max_center
        # Final clamp to top bound
        underflow = (y_min + heights[0] / 2.0) - centers[0]
        if underflow > 0:
            for i in range(len(items)):
                centers[i] += underflow

    return centers


def layout_sankey(
    nodes,
    links,
    x_cols=(200.0, 498.0, 796.0, 1080.0),
    y_top=300.0,
    y_bottom=726.0,
    node_width=18.0,
    node_gap=18.0,
    min_node_height=8.0,
):
    """Compute geometric coordinates for all Sankey nodes, links, and labels."""
    by_col = {}
    for n in nodes:
        by_col.setdefault(n["col"], []).append(n)

    avail_h = y_bottom - y_top
    # Compute shared unit scale from columns 0..2 so heights stay comparable
    scale = float("inf")
    for col in sorted(by_col):
        col_nodes = by_col[col]
        total_val = sum(n["value"] for n in col_nodes)
        if total_val <= 0:
            continue
        extra_gap = 18.0 if col == 2 and any(n["id"] == "submitted" for n in col_nodes) and len(col_nodes) > 1 else 0.0
        gaps = node_gap * max(0, len(col_nodes) - 1) + extra_gap
        usable = max(40.0, avail_h - gaps)
        col_scale = usable / total_val
        if col_scale < scale:
            scale = col_scale
    if scale == float("inf"):
        scale = 1.0

    # Place columns 0..2 first, then align column 3 cleanly opposite 'submitted'
    node_map = {}
    for col in sorted(by_col):
        col_nodes = by_col[col]
        heights = [max(min_node_height, n["value"] * scale) for n in col_nodes]
        gaps_between = [node_gap] * max(0, len(col_nodes) - 1)
        if col == 2 and len(col_nodes) > 1 and col_nodes[0]["id"] == "submitted":
            # Extra breathing room below PRs Submitted so Col 3's bottom ribbon clears Col 2 labels
            gaps_between[0] = node_gap + 22.0
        elif col == 3 and len(col_nodes) > 1:
            gaps_between = [22.0] * (len(col_nodes) - 1)

        total_gaps = sum(gaps_between)
        total_h = sum(heights) + total_gaps
        if total_h > avail_h and sum(heights) > 0:
            shrink = (avail_h - total_gaps) / sum(heights)
            heights = [max(4.0, h * shrink) for h in heights]
            total_h = sum(heights) + total_gaps

        if col == 3 and "submitted" in node_map:
            sub = node_map["submitted"]
            start_y = max(y_top - 4.0, min(y_bottom - total_h, sub["y"] - 4.0))
        else:
            start_y = y_top + max(0.0, (avail_h - total_h) / 2.0)

        y = start_y
        x = x_cols[col]
        for idx, (n, h) in enumerate(zip(col_nodes, heights)):
            placed = dict(n)
            placed["x"] = x
            placed["y"] = y
            placed["w"] = node_width
            placed["h"] = h
            node_map[n["id"]] = placed
            y += h + (gaps_between[idx] if idx < len(gaps_between) else 0.0)

    # Compute link bands flush against each source and target node bar
    out_totals = {}
    in_totals = {}
    for lk in links:
        out_totals[lk["source"]] = out_totals.get(lk["source"], 0) + lk["value"]
        in_totals[lk["target"]] = in_totals.get(lk["target"], 0) + lk["value"]

    src_offset = {nid: node_map[nid]["y"] for nid in node_map}
    tgt_offset = {nid: node_map[nid]["y"] for nid in node_map}

    # Sort links consistently by source y then target y to avoid crossings
    sorted_links = sorted(
        links,
        key=lambda lk: (node_map[lk["source"]]["y"], node_map[lk["target"]]["y"]),
    )
    placed_links = []
    for idx, lk in enumerate(sorted_links):
        s = node_map[lk["source"]]
        t = node_map[lk["target"]]
        sh = s["h"] * (lk["value"] / out_totals[lk["source"]])
        th = t["h"] * (lk["value"] / in_totals[lk["target"]])
        sy0 = src_offset[lk["source"]]
        sy1 = sy0 + sh
        src_offset[lk["source"]] = sy1

        ty0 = tgt_offset[lk["target"]]
        ty1 = ty0 + th
        tgt_offset[lk["target"]] = ty1

        placed_links.append({
            "id": f"link-{idx}",
            "source": lk["source"],
            "target": lk["target"],
            "value": lk["value"],
            "source_label": s["label"],
            "target_label": t["label"],
            "source_color": s["color"],
            "target_color": t["color"],
            "x0": s["x"] + s["w"],
            "x1": t["x"],
            "sy0": sy0,
            "sy1": sy1,
            "ty0": ty0,
            "ty1": ty1,
        })

    # Resolve label positions per column so labels never overlap
    for col in sorted(by_col):
        col_placed = [node_map[n["id"]] for n in by_col[col]]
        label_items = []
        for n in col_placed:
            lines = 3 if n.get("detail") else 2
            lh = 50.0 if lines == 3 else 36.0
            label_items.append({"ideal_y": n["y"] + n["h"] / 2.0, "height": lh})
        centers = _resolve_label_positions(
            label_items, y_min=y_top - 4.0, y_max=y_bottom + 14.0, min_gap=10.0
        )
        for n, cy, it in zip(col_placed, centers, label_items):
            n["label_y"] = cy
            n["label_h"] = it["height"]

    return list(node_map.values()), placed_links


def _ribbon_path(lk):
    x0, x1 = lk["x0"], lk["x1"]
    xm = (x0 + x1) / 2.0
    return (
        f"M {x0:.1f},{lk['sy0']:.1f} "
        f"C {xm:.1f},{lk['sy0']:.1f} {xm:.1f},{lk['ty0']:.1f} {x1:.1f},{lk['ty0']:.1f} "
        f"L {x1:.1f},{lk['ty1']:.1f} "
        f"C {xm:.1f},{lk['ty1']:.1f} {xm:.1f},{lk['sy1']:.1f} {x0:.1f},{lk['sy1']:.1f} Z"
    )


def _ros_logo_svg(x, y, dot_r=4.2, spacing=13.0):
    """Draw the iconic 3x3 ROS nine-dots emblem."""
    parts = []
    for row in range(3):
        for col in range(3):
            cx = x + col * spacing
            cy = y + row * spacing
            fill = "#38BDF8" if (row == 1 and col == 1) else "#FFFFFF"
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{dot_r:.1f}" fill="{fill}"/>')
    return "\n    ".join(parts)


def render_svg(
    stats,
    title="ROS Wiki → Repository Documentation Migration",
    date_str=None,
    discourse_url=DEFAULT_DISCOURSE_URL,
    repo_url=DEFAULT_REPO_URL,
):
    """Render the complete ROS-branded Sankey infographic as a standalone SVG string."""
    date_str = date_str or datetime.date.today().isoformat()
    w = stats["wiki"]
    p = stats["packages"]
    prs = stats["prs"]
    v = stats["volume"]

    nodes, links = build_sankey_graph(stats)
    placed_nodes, placed_links = layout_sankey(nodes, links)

    esc = html.escape
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{CANVAS_W}" height="{CANVAS_H}" '
        f'viewBox="0 0 {CANVAS_W} {CANVAS_H}" role="img" aria-label="{esc(title)}">',
        f'  <style>text {{ font-family: {FONT_STACK}; }} '
        f'a.footer-link {{ text-decoration: none; cursor: pointer; }} '
        f'a.footer-link:hover text {{ text-decoration: underline; }}</style>',
        # Outer canvas background
        f'  <rect width="{CANVAS_W}" height="{CANVAS_H}" fill="{COLORS["bg"]}"/>',
        # Header banner (solid ROS Navy + geometric accent for universal SVG/PNG fidelity)
        f'  <rect x="0" y="0" width="{CANVAS_W}" height="104" fill="{COLORS["navy"]}"/>',
        f'  <polygon points="{CANVAS_W - 440},0 {CANVAS_W},0 {CANVAS_W},104 {CANVAS_W - 360},104" '
        f'fill="{COLORS["navy_light"]}" fill-opacity="0.65"/>',
        f'  <rect x="0" y="100" width="{CANVAS_W}" height="4" fill="#38BDF8"/>',
        "  <!-- ROS 9-dot emblem -->",
        "  <g>",
        f"    {_ros_logo_svg(44, 38)}",
        "  </g>",
        f'  <text x="98" y="50" font-size="28" font-weight="800" fill="#FFFFFF" '
        f'letter-spacing="-0.3">{esc(title)}</text>',
        f'  <text x="98" y="79" font-size="14.5" font-weight="400" fill="#CBD5E1">'
        f'Migrating {w["matched"]:,} matched ROS Noetic packages (from {w["total"]:,} wiki.ros.org package pages) '
        f'into upstream GitHub READMEs</text>',
        # Date badge on right of header
        f'  <rect x="{CANVAS_W - 196}" y="34" width="156" height="34" rx="17" '
        f'fill="#FFFFFF" fill-opacity="0.12" stroke="#FFFFFF" stroke-opacity="0.24"/>',
        f'  <text x="{CANVAS_W - 118}" y="56" text-anchor="middle" font-size="13" '
        f'font-weight="600" fill="#E2E8F0">Updated {esc(date_str)}</text>',
    ]

    # Top KPI banner (5 crisp cards)
    merged_sub = f'{prs["merged"]:,} PRs merged'
    if prs["merged_via_followup"]:
        merged_sub += f' ({prs["merged_direct"]} direct · {prs["merged_via_followup"]} follow-up)'
    open_sub = f'{prs["open"]:,} open PRs'
    if p["ready"]:
        open_sub += f' · {p["ready"]} ready'

    kpi_cards = [
        {
            "label": "MERGED INTO REPOS",
            "value": f'{p["merged"]:,} pkgs',
            "sub": merged_sub,
            "accent": COLORS["merged"],
            "bg": "#ECFDF5",
            "border": "#A7F3D0",
        },
        {
            "label": "DOCS LINES MERGED",
            "value": f'{v["lines_unique_merged"]:,} lines',
            "sub": f'{v["lines_unique_submitted"]:,} unique lines submitted',
            "accent": COLORS["submitted"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "PULL REQUESTS OPENED",
            "value": f'{prs["total"]:,} PRs',
            "sub": f'{prs["main"]:,} ROS 1 · {prs["default"]:,} default branch',
            "accent": COLORS["no_readme"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "ECOSYSTEM REACH",
            "value": f'{v["unique_repos"]:,} repos',
            "sub": f'across {v["unique_orgs"]:,} orgs · {v["merged_repos"]} merged',
            "accent": COLORS["has_readme"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "OPEN / IN REVIEW",
            "value": f'{p["open"]:,} pkgs',
            "sub": open_sub,
            "accent": COLORS["open"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
    ]

    margin_x = 36
    card_gap = 16
    card_w = (CANVAS_W - 2 * margin_x - card_gap * (len(kpi_cards) - 1)) / len(kpi_cards)
    card_y = 122
    card_h = 98

    for idx, card in enumerate(kpi_cards):
        cx = margin_x + idx * (card_w + card_gap)
        svg.append("  <g>")
        svg.append(
            f'    <rect x="{cx:.1f}" y="{card_y}" width="{card_w:.1f}" height="{card_h}" '
            f'rx="10" fill="{card["bg"]}" stroke="{card["border"]}" stroke-width="1"/>'
        )
        svg.append(
            f'    <rect x="{cx + 12:.1f}" y="{card_y}" width="{card_w - 24:.1f}" height="4" '
            f'rx="2" fill="{card["accent"]}"/>'
        )
        lbl_fs = "10.3" if len(card["label"]) > 22 else "11"
        lbl_ls = "0.25" if len(card["label"]) > 22 else "0.8"
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 27}" font-size="{lbl_fs}" font-weight="700" '
            f'fill="{COLORS["text_subtle"]}" letter-spacing="{lbl_ls}">{esc(card["label"])}</text>'
        )
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 60}" font-size="25" font-weight="800" '
            f'fill="{card["accent"] if idx == 0 else COLORS["text"]}">{esc(card["value"])}</text>'
        )
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 82}" font-size="11.5" font-weight="500" '
            f'fill="{COLORS["text_muted"]}">{esc(card["sub"])}</text>'
        )
        svg.append("  </g>")

    # Main Sankey card container
    sankey_y = 238
    sankey_h = 520
    card_right = CANVAS_W - margin_x
    svg.append(
        f'  <rect x="{margin_x}" y="{sankey_y}" width="{CANVAS_W - 2 * margin_x}" '
        f'height="{sankey_h}" rx="12" fill="{COLORS["card"]}" '
        f'stroke="{COLORS["border"]}" stroke-width="1"/>'
    )

    # Column stage headers
    stage_headers = [
        (209, "1. CORRELATION"),
        (507, "2. REPO AUDIT"),
        (805, "3. REVIEW & SUBMISSION"),
        (1089, "4. PR OUTCOME"),
    ]
    for sx, label in stage_headers:
        svg.append(
            f'  <text x="{sx}" y="{sankey_y + 28}" text-anchor="middle" font-size="11.5" '
            f'font-weight="700" fill="{COLORS["text_subtle"]}" letter-spacing="0.9">'
            f'{esc(label)}</text>'
        )
    svg.append(
        f'  <line x1="{margin_x + 20}" y1="{sankey_y + 40}" '
        f'x2="{card_right - 20}" y2="{sankey_y + 40}" '
        f'stroke="#E2E8F0" stroke-width="1"/>'
    )

    # Sankey ribbons (clean target-colored fills for crisp rendering in all SVG/PNG engines)
    svg.append('  <g class="sankey-links">')
    for lk in placed_links:
        tip = f'{lk["source_label"]} → {lk["target_label"]}: {lk["value"]:,} packages'
        path_d = _ribbon_path(lk)
        if lk["target"] == "merged":
            opacity = "0.42"
        elif lk["target"] in ("skipped", "archived"):
            opacity = "0.38"
        else:
            opacity = "0.28"
        svg.append(
            f'    <path class="sankey-link" data-source="{lk["source"]}" '
            f'data-target="{lk["target"]}" data-value="{lk["value"]}" '
            f'data-base-opacity="{opacity}" data-tip="{esc(tip)}" '
            f'd="{path_d}" fill="{lk["target_color"]}" '
            f'fill-opacity="{opacity}"><title>{esc(tip)}</title></path>'
        )
    svg.append("  </g>")

    # Sankey nodes & labels
    svg.append('  <g class="sankey-nodes">')
    for n in placed_nodes:
        nid = n["id"]
        tip = f'{n["label"]}: {n["value"]:,} packages'
        if n.get("detail"):
            tip += f' ({n["detail"]})'
        svg.append(
            f'    <g class="sankey-node" data-id="{nid}" data-value="{n["value"]}" '
            f'data-tip="{esc(tip)}">'
        )
        svg.append(
            f'      <rect x="{n["x"]:.1f}" y="{n["y"]:.1f}" width="{n["w"]:.1f}" '
            f'height="{n["h"]:.1f}" rx="3" fill="{n["color"]}">'
            f'<title>{esc(tip)}</title></rect>'
        )

        # Connector hairline if label center shifted away from node center
        node_cy = n["y"] + n["h"] / 2.0
        lbl_cy = n["label_y"]
        side = n["label_side"]
        if side == "left":
            lx = n["x"] - 12.0
            anchor = "end"
            if abs(lbl_cy - node_cy) > 6.0:
                svg.append(
                    f'      <path d="M {n["x"]:.1f},{node_cy:.1f} '
                    f'L {n["x"] - 5:.1f},{node_cy:.1f} '
                    f'L {n["x"] - 9:.1f},{lbl_cy:.1f}" '
                    f'fill="none" stroke="#CBD5E1" stroke-width="1.2"/>'
                )
        else:
            lx = n["x"] + n["w"] + 12.0
            anchor = "start"
            if abs(lbl_cy - node_cy) > 6.0:
                svg.append(
                    f'      <path d="M {n["x"] + n["w"]:.1f},{node_cy:.1f} '
                    f'L {n["x"] + n["w"] + 5:.1f},{node_cy:.1f} '
                    f'L {n["x"] + n["w"] + 9:.1f},{lbl_cy:.1f}" '
                    f'fill="none" stroke="#CBD5E1" stroke-width="1.2"/>'
                )

        # Crisp label backdrop for readability (and highlight badge for Merged into Repos)
        lines = [n["label"], n["sub"]]
        if n.get("detail"):
            lines.append(n["detail"])
        max_chars = max(len(s) for s in lines)
        est_w = max_chars * 6.2 + 16.0
        pill_h = n["label_h"] + 4.0
        pill_y = lbl_cy - pill_h / 2.0

        if n.get("highlight"):
            pill_x = lx - 7.0
            pill_w = min(max_chars * 6.6 + 18.0, card_right - 14.0 - pill_x)
            svg.append(
                f'      <rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" '
                f'height="{pill_h:.1f}" rx="6" fill="#ECFDF5" stroke="#A7F3D0" stroke-width="1"/>'
            )
        elif side == "right" and n["col"] in (1, 2):
            pill_x = lx - 6.0
            pill_w = min(est_w, 196.0)
            svg.append(
                f'      <rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" '
                f'height="{pill_h:.1f}" rx="6" fill="#FFFFFF" fill-opacity="0.90"/>'
            )

        if len(lines) == 3:
            y1 = lbl_cy - 12.0
            y2 = lbl_cy + 4.0
            y3 = lbl_cy + 19.0
        else:
            y1 = lbl_cy - 4.0
            y2 = lbl_cy + 12.0
            y3 = None

        title_color = COLORS["merged"] if n.get("highlight") else COLORS["text"]
        svg.append(
            f'      <text x="{lx:.1f}" y="{y1:.1f}" text-anchor="{anchor}" '
            f'font-size="13.5" font-weight="700" fill="{title_color}">{esc(n["label"])}</text>'
        )
        svg.append(
            f'      <text x="{lx:.1f}" y="{y2:.1f}" text-anchor="{anchor}" '
            f'font-size="12.5" font-weight="600" fill="{COLORS["text_muted"]}">'
            f'{esc(n["sub"])}</text>'
        )
        if y3 is not None:
            svg.append(
                f'      <text x="{lx:.1f}" y="{y3:.1f}" text-anchor="{anchor}" '
                f'font-size="11.5" font-weight="400" fill="{COLORS["text_subtle"]}">'
                f'{esc(n["detail"])}</text>'
            )
        svg.append("    </g>")
    svg.append("  </g>")

    # Bottom PR-level breakdown bar + footer
    bar_card_y = 774
    bar_card_h = 84
    svg.append(
        f'  <rect x="{margin_x}" y="{bar_card_y}" width="{CANVAS_W - 2 * margin_x}" '
        f'height="{bar_card_h}" rx="10" fill="{COLORS["card"]}" '
        f'stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    svg.append(
        f'  <text x="{margin_x + 18}" y="{bar_card_y + 25}" font-size="12" font-weight="700" '
        f'fill="{COLORS["text"]}" letter-spacing="0.4">'
        f'ALL PULL REQUESTS ({prs["ok"]:,} checked · {prs["main"]:,} ROS 1 + {prs["default"]:,} default branch)'
        f'</text>'
    )
    svg.append(
        f'  <text x="{CANVAS_W - margin_x - 18}" y="{bar_card_y + 25}" text-anchor="end" '
        f'font-size="11.5" font-weight="500" fill="{COLORS["text_subtle"]}">'
        f'{v["attachments_submitted"]:,} images/attachments · {v["files_merged_prs"]:,} files merged · '
        f'source: wiki.ros.org</text>'
    )

    segments = [
        ("Merged direct", prs["merged_direct"], COLORS["merged"]),
        ("Merged via follow-up", prs["merged_via_followup"], COLORS["merged_fu"]),
        ("Open / Draft", prs["open_direct"], COLORS["open"]),
        ("Open follow-up", prs["open_via_followup"], COLORS["open_fu"]),
        ("Closed (won't fix)", prs["closed"], COLORS["closed"]),
    ]
    active_segments = [(lbl, val, col) for lbl, val, col in segments if val > 0]
    bar_x = margin_x + 18
    bar_y = bar_card_y + 36
    bar_w = CANVAS_W - 2 * margin_x - 36
    bar_h = 14
    seg_total = sum(val for _, val, _ in active_segments) or 1

    # Clip rounded pill bar
    svg.append(
        f'  <clipPath id="pr-bar-clip"><rect x="{bar_x}" y="{bar_y}" '
        f'width="{bar_w}" height="{bar_h}" rx="7"/></clipPath>'
    )
    svg.append('  <g clip-path="url(#pr-bar-clip)">')
    cur_x = float(bar_x)
    for lbl, val, col in active_segments:
        sw = bar_w * (val / seg_total)
        tip = f"{lbl}: {val:,} PRs ({_pct(val, seg_total)})"
        svg.append(
            f'    <rect x="{cur_x:.1f}" y="{bar_y}" width="{max(2.0, sw):.1f}" '
            f'height="{bar_h}" fill="{col}"><title>{esc(tip)}</title></rect>'
        )
        cur_x += sw
    svg.append("  </g>")

    # Legend row below bar
    leg_x = float(bar_x)
    leg_y = bar_card_y + 70
    for lbl, val, col in active_segments:
        item_text = f"{lbl}: {val:,} ({_pct(val, seg_total)})"
        svg.append(f'  <circle cx="{leg_x + 5:.1f}" cy="{leg_y - 4:.1f}" r="4.5" fill="{col}"/>')
        svg.append(
            f'  <text x="{leg_x + 15:.1f}" y="{leg_y:.1f}" font-size="12" font-weight="500" '
            f'fill="{COLORS["text_muted"]}">{esc(item_text)}</text>'
        )
        leg_x += len(item_text) * 6.8 + 34.0

    # Dedicated footer attribution & clickable links strip
    footer_y = bar_card_y + bar_card_h + 30
    if discourse_url:
        svg.append(
            f'  <a class="footer-link" href="{esc(discourse_url)}" target="_blank" '
            f'rel="noopener noreferrer">'
        )
        svg.append(
            f'    <text x="{margin_x + 4}" y="{footer_y}" font-size="12.5" font-weight="600" '
            f'fill="{COLORS["no_readme"]}">Discussion: {esc(discourse_url)}</text>'
        )
        svg.append("  </a>")
    if repo_url:
        svg.append(
            f'  <a class="footer-link" href="{esc(repo_url)}" target="_blank" '
            f'rel="noopener noreferrer">'
        )
        svg.append(
            f'    <text x="{CANVAS_W - margin_x - 4}" y="{footer_y}" text-anchor="end" '
            f'font-size="12.5" font-weight="600" fill="{COLORS["no_readme"]}">'
            f'Source &amp; tools: {esc(repo_url)}</text>'
        )
        svg.append("  </a>")

    svg.append("</svg>")
    return "\n".join(svg)


def _nice_axis_max(value, steps=5):
    """Round an axis maximum up to a clean multiple of steps."""
    if value <= 0:
        return steps
    raw_step = value / float(steps)
    mag = 10 ** math.floor(math.log10(raw_step))
    norm = raw_step / mag
    if norm <= 1.0:
        step = 1.0 * mag
    elif norm <= 2.0:
        step = 2.0 * mag
    elif norm <= 2.5:
        step = 2.5 * mag
    elif norm <= 4.0:
        step = 4.0 * mag
    elif norm <= 5.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag
    return int(math.ceil(step * steps))


def _polyline_ribbon_svg(pts, width, color, dashed=False, dash_len=8.0, gap_len=4.5):
    """Render a polyline as pure filled SVG geometry (universal across browsers & ImageMagick)."""
    if len(pts) < 2:
        return []
    half = width / 2.0
    out = []

    def emit_seg(x0, y0, x1, y1):
        dx = x1 - x0
        dy = y1 - y0
        length = math.hypot(dx, dy)
        if length < 1e-6:
            return
        nx = -dy / length * half
        ny = dx / length * half
        poly = (
            f"{x0 + nx:.1f},{y0 + ny:.1f} {x1 + nx:.1f},{y1 + ny:.1f} "
            f"{x1 - nx:.1f},{y1 - ny:.1f} {x0 - nx:.1f},{y0 - ny:.1f}"
        )
        out.append(f'    <polygon points="{poly}" fill="{color}"/>')

    if not dashed:
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            emit_seg(x0, y0, x1, y1)
            out.append(f'    <circle cx="{x1:.1f}" cy="{y1:.1f}" r="{half:.2f}" fill="{color}"/>')
        out.append(f'    <circle cx="{pts[0][0]:.1f}" cy="{pts[0][1]:.1f}" r="{half:.2f}" fill="{color}"/>')
        return out

    # Uniform arc-length dashing along the polyline
    drawing = True
    rem_phase = dash_len
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        dx = x1 - x0
        dy = y1 - y0
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-6:
            continue
        pos = 0.0
        while pos < seg_len - 1e-6:
            step = min(rem_phase, seg_len - pos)
            if drawing:
                t0 = pos / seg_len
                t1 = (pos + step) / seg_len
                emit_seg(x0 + dx * t0, y0 + dy * t0, x0 + dx * t1, y0 + dy * t1)
            pos += step
            rem_phase -= step
            if rem_phase <= 1e-6:
                drawing = not drawing
                rem_phase = dash_len if drawing else gap_len
    return out


def _wrap_text(text, max_chars):
    """Word-wrap text into lines of at most max_chars characters."""
    words = text.split()
    if not words:
        return []
    lines = []
    cur = words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) <= max_chars:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _fmt_short_date(iso_str):
    if not iso_str:
        return ""
    try:
        dt = datetime.date.fromisoformat(iso_str[:10])
        return f"{dt.strftime('%b')} {dt.day}"
    except ValueError:
        return iso_str


def _fmt_compact_lines(n):
    if n >= 10000:
        return f"{n / 1000.0:.1f}k"
    return f"{n:,}"


def _render_footer_links(svg, bar_card_y, bar_card_h, margin_x, discourse_url, repo_url):
    esc = html.escape
    footer_y = bar_card_y + bar_card_h + 30
    if discourse_url:
        svg.append(
            f'  <a class="footer-link" href="{esc(discourse_url)}" target="_blank" '
            f'rel="noopener noreferrer">'
        )
        svg.append(
            f'    <text x="{margin_x + 4}" y="{footer_y}" font-size="12.5" font-weight="600" '
            f'fill="{COLORS["no_readme"]}">Discussion: {esc(discourse_url)}</text>'
        )
        svg.append("  </a>")
    if repo_url:
        svg.append(
            f'  <a class="footer-link" href="{esc(repo_url)}" target="_blank" '
            f'rel="noopener noreferrer">'
        )
        svg.append(
            f'    <text x="{CANVAS_W - margin_x - 4}" y="{footer_y}" text-anchor="end" '
            f'font-size="12.5" font-weight="600" fill="{COLORS["no_readme"]}">'
            f'Source &amp; tools: {esc(repo_url)}</text>'
        )
        svg.append("  </a>")


def _wrap_items(prefix, items, max_chars):
    """Wrap comma-separated items with a prefix without breaking inside an item."""
    if not items:
        return []
    lines = []
    cur = prefix + items[0]
    if len(cur) > max_chars and prefix.strip():
        lines.append(prefix.rstrip())
        cur = items[0]
    for item in items[1:]:
        candidate = cur + ", " + item
        if len(candidate) <= max_chars:
            cur = candidate
        else:
            lines.append(cur + ",")
            cur = item
    lines.append(cur)
    return lines


def _build_contributor_shout_lines(
    rest_contribs,
    commenters_only,
    bot_contributors,
    wrap_chars=76,
):
    """Build wrapped shout-out lines listing every remaining contributor, commenter, and bot."""
    shout_lines = []
    if rest_contribs:
        names = [
            f'@{c["login"]}' + (f' ({c["total_prs"]})' if c["total_prs"] > 1 else "")
            for c in rest_contribs
        ]
        for wl in _wrap_items(
            f"Also contributed / reviewed (+{len(rest_contribs)}): ", names, wrap_chars
        ):
            shout_lines.append((wl, "600", COLORS["text_muted"]))
    if commenters_only:
        c_names = [
            f'@{c["login"]}' + (f' ({c["comments"]})' if c["comments"] > 1 else "")
            for c in commenters_only
        ]
        for wl in _wrap_items(
            f"Also commented (+{len(commenters_only)}): ", c_names, wrap_chars
        ):
            shout_lines.append((wl, "500", COLORS["text_subtle"]))
    if bot_contributors:
        b_names = [f'{b["login"]} ({b["total_prs"]})' for b in bot_contributors]
        for wl in _wrap_items("Auto-merged: ", b_names, wrap_chars):
            shout_lines.append((wl, "500", COLORS["text_subtle"]))
    return shout_lines


def _plan_contributors_panel(
    contributors,
    commenters_only,
    bot_contributors,
    default_panel_h=520,
    row_offset_y=88.0,
    wrap_chars=76,
    line_h=15.5,
):
    """Choose bar count, row spacing, and panel height so all handles fit without truncation."""
    n_total = len(contributors)
    avail_default = float(default_panel_h) - row_offset_y - 12.0

    for cand_k in (12, 11, 10, 9, 8):
        k = min(n_total, cand_k)
        shout_lines = _build_contributor_shout_lines(
            contributors[k:], commenters_only, bot_contributors, wrap_chars=wrap_chars
        )
        box_h = (14.0 + len(shout_lines) * line_h) if shout_lines else 0.0
        gap = 10.0 if (shout_lines and k > 0) else 0.0
        if k == 0:
            if box_h <= avail_default:
                return 0, 28.0, shout_lines, box_h, default_panel_h
            continue
        bars_avail = avail_default - box_h - gap
        step = min(28.0, bars_avail / float(k))
        if step >= 24.0:
            return k, step, shout_lines, box_h, default_panel_h

    # Large handle list: keep 8 bar rows at 24px and grow panel height cleanly
    k = min(n_total, 8)
    row_step = 24.0
    shout_lines = _build_contributor_shout_lines(
        contributors[k:], commenters_only, bot_contributors, wrap_chars=wrap_chars
    )
    box_h = (14.0 + len(shout_lines) * line_h) if shout_lines else 0.0
    gap = 10.0 if (shout_lines and k > 0) else 0.0
    needed_h = row_offset_y + k * row_step + gap + box_h + 12.0
    panel_h = int(math.ceil(max(float(default_panel_h), needed_h)))
    return k, row_step, shout_lines, box_h, panel_h


def render_timeline_svg(
    stats,
    title=DEFAULT_TIMELINE_TITLE,
    date_str=None,
    discourse_url=DEFAULT_DISCOURSE_URL,
    repo_url=DEFAULT_REPO_URL,
):
    """Render View 2: Merged progress over time + maintainers & contributors spotlight."""
    date_str = date_str or datetime.date.today().isoformat()
    p = stats["packages"]
    prs = stats["prs"]
    v = stats["volume"]
    tl = stats["timeline"]

    series = tl["series"]
    contributors = tl["contributors"]
    commenters_only = tl.get("commenters") or []
    all_handles = tl.get("all_handles") or [c["login"] for c in contributors]
    bot_contributors = tl["bot_contributors"]
    orgs = tl["orgs"]

    shout_line_h = 15.5
    max_rows, row_step, shout_lines, shout_box_h, panel_h = _plan_contributors_panel(
        contributors,
        commenters_only,
        bot_contributors,
        default_panel_h=520,
        row_offset_y=88.0,
        wrap_chars=76,
        line_h=shout_line_h,
    )
    canvas_h = CANVAS_H + (panel_h - 520)

    esc = html.escape
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{CANVAS_W}" height="{canvas_h}" '
        f'viewBox="0 0 {CANVAS_W} {canvas_h}" role="img" aria-label="{esc(title)}">',
        f'  <style>text {{ font-family: {FONT_STACK}; }} '
        f'a.footer-link {{ text-decoration: none; cursor: pointer; }} '
        f'a.footer-link:hover text {{ text-decoration: underline; }} '
        f'.hover-tip {{ cursor: pointer; }}</style>',
        f'  <rect width="{CANVAS_W}" height="{canvas_h}" fill="{COLORS["bg"]}"/>',
        # Header banner
        f'  <rect x="0" y="0" width="{CANVAS_W}" height="104" fill="{COLORS["navy"]}"/>',
        f'  <polygon points="{CANVAS_W - 440},0 {CANVAS_W},0 {CANVAS_W},104 {CANVAS_W - 360},104" '
        f'fill="{COLORS["navy_light"]}" fill-opacity="0.65"/>',
        f'  <rect x="0" y="100" width="{CANVAS_W}" height="4" fill="#38BDF8"/>',
        "  <!-- ROS 9-dot emblem -->",
        "  <g>",
        f"    {_ros_logo_svg(44, 38)}",
        "  </g>",
        f'  <text x="98" y="50" font-size="28" font-weight="800" fill="#FFFFFF" '
        f'letter-spacing="-0.3">{esc(title)}</text>',
        f'  <text x="98" y="79" font-size="14.5" font-weight="400" fill="#CBD5E1">'
        f'Cumulative documentation landed across {len(orgs):,} GitHub organizations '
        f'and {v["merged_repos"]:,} repositories by ROS maintainers, reviewers &amp; contributors</text>',
        f'  <rect x="{CANVAS_W - 196}" y="34" width="156" height="34" rx="17" '
        f'fill="#FFFFFF" fill-opacity="0.12" stroke="#FFFFFF" stroke-opacity="0.24"/>',
        f'  <text x="{CANVAS_W - 118}" y="56" text-anchor="middle" font-size="13" '
        f'font-weight="600" fill="#E2E8F0">Updated {esc(date_str)}</text>',
    ]

    # Top KPI cards (5 cards)
    since_note = f'since {_fmt_short_date(tl["merge_start"])}' if tl["merge_start"] else "so far"
    pace_val = (
        f'{tl["prs_per_week"]:.0f} PRs / wk'
        if tl["prs_per_week"] >= 10
        else f'{tl["prs_per_week"]:.1f} PRs / wk'
    )
    total_people = len(all_handles)
    contrib_label = "contributor" if total_people == 1 else "contributors"
    n_landed = sum(1 for c in contributors if c.get("merged_prs", c["total_prs"]) > 0)
    n_reviewers = sum(1 for c in contributors if c.get("reviews_given", 0) > 0)
    if n_reviewers > 0:
        contrib_sub = f'{n_landed:,} landed · {n_reviewers:,} reviewed'
    else:
        contrib_sub = f'across {len(orgs):,} orgs · {v["merged_repos"]:,} repos'
    fu_sub = (
        f'{prs["open_via_followup"]} more open follow-up'
        + ("s" if prs["open_via_followup"] != 1 else "")
        if prs["open_via_followup"]
        else "reimplemented & upgraded"
    )

    kpi_cards = [
        {
            "label": "PULL REQUESTS MERGED",
            "value": f'{prs["merged"]:,} PRs',
            "sub": f'{prs["merged_direct"]:,} direct · {prs["merged_via_followup"]:,} via follow-up',
            "accent": COLORS["merged"],
            "bg": "#ECFDF5",
            "border": "#A7F3D0",
        },
        {
            "label": "PACKAGES LANDED",
            "value": f'{p["merged"]:,} pkgs',
            "sub": f'{v["lines_unique_merged"]:,} unique lines · {v["lines_merged_prs"]:,} PR lines',
            "accent": COLORS["submitted"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "MAINTAINERS & CONTRIBUTORS",
            "value": f'{total_people:,} {contrib_label}',
            "sub": contrib_sub,
            "accent": COLORS["has_readme"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "MERGE PACE",
            "value": pace_val,
            "sub": f'{tl["active_merge_days"]} active merge days {since_note}',
            "accent": COLORS["no_readme"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
        {
            "label": "FOLLOW-UP UPGRADES",
            "value": f'{prs["merged_via_followup"]:,} PRs',
            "sub": fu_sub,
            "accent": COLORS["open"],
            "bg": "#FFFFFF",
            "border": COLORS["border"],
        },
    ]

    margin_x = 36
    card_gap = 16
    card_w = (CANVAS_W - 2 * margin_x - card_gap * (len(kpi_cards) - 1)) / len(kpi_cards)
    card_y = 122
    card_h = 98

    for idx, card in enumerate(kpi_cards):
        cx = margin_x + idx * (card_w + card_gap)
        svg.append("  <g>")
        svg.append(
            f'    <rect x="{cx:.1f}" y="{card_y}" width="{card_w:.1f}" height="{card_h}" '
            f'rx="10" fill="{card["bg"]}" stroke="{card["border"]}" stroke-width="1"/>'
        )
        svg.append(
            f'    <rect x="{cx + 12:.1f}" y="{card_y}" width="{card_w - 24:.1f}" height="4" '
            f'rx="2" fill="{card["accent"]}"/>'
        )
        lbl_fs = "10.3" if len(card["label"]) > 22 else "11"
        lbl_ls = "0.25" if len(card["label"]) > 22 else "0.8"
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 27}" font-size="{lbl_fs}" font-weight="700" '
            f'fill="{COLORS["text_subtle"]}" letter-spacing="{lbl_ls}">{esc(card["label"])}</text>'
        )
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 60}" font-size="24" font-weight="800" '
            f'fill="{card["accent"] if idx == 0 else COLORS["text"]}">{esc(card["value"])}</text>'
        )
        svg.append(
            f'    <text x="{cx + 16:.1f}" y="{card_y + 82}" font-size="11.5" font-weight="500" '
            f'fill="{COLORS["text_muted"]}">{esc(card["sub"])}</text>'
        )
        svg.append("  </g>")

    # =========================================================================
    # LEFT PANEL: Cumulative Merged Progress Over Time
    # =========================================================================
    panel_y = 238
    left_x = margin_x
    left_w = 776
    right_x = left_x + left_w + 16
    right_w = CANVAS_W - margin_x - right_x

    svg.append(
        f'  <rect x="{left_x}" y="{panel_y}" width="{left_w}" height="{panel_h}" '
        f'rx="12" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    svg.append(
        f'  <text x="{left_x + 22}" y="{panel_y + 28}" font-size="12" font-weight="700" '
        f'fill="{COLORS["text"]}" letter-spacing="0.8">CUMULATIVE MERGED PROGRESS OVER TIME</text>'
    )
    range_desc = (
        f'{_fmt_short_date(tl["merge_start"])} – {_fmt_short_date(tl["merge_end"])} · '
        f'stacked by direct merges vs. follow-up PRs'
        if tl["merge_start"]
        else "No merged PRs recorded yet"
    )
    svg.append(
        f'  <text x="{left_x + 22}" y="{panel_y + 47}" font-size="12" font-weight="400" '
        f'fill="{COLORS["text_subtle"]}">{esc(range_desc)}</text>'
    )

    # Chart legend row (pure filled geometry so ImageMagick & browsers match identically)
    cleg_y = panel_y + 70
    svg.append(f'  <rect x="{left_x + 22}" y="{cleg_y - 9}" width="12" height="10" rx="2" fill="{COLORS["merged"]}"/>')
    svg.append(f'  <text x="{left_x + 40}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">Direct merges</text>')
    svg.append(f'  <rect x="{left_x + 140}" y="{cleg_y - 9}" width="12" height="10" rx="2" fill="{COLORS["merged_fu"]}"/>')
    svg.append(f'  <text x="{left_x + 158}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">Follow-up PRs</text>')
    svg.append(f'  <rect x="{left_x + 264}" y="{cleg_y - 5.5}" width="7" height="2.6" rx="1" fill="{COLORS["has_readme"]}"/>')
    svg.append(f'  <rect x="{left_x + 274}" y="{cleg_y - 5.5}" width="7" height="2.6" rx="1" fill="{COLORS["has_readme"]}"/>')
    svg.append(f'  <text x="{left_x + 287}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["has_readme"]}">Unique lines merged (right axis)</text>')
    svg.append(f'  <rect x="{left_x + 496}" y="{cleg_y - 9}" width="7" height="10" rx="1.5" fill="{COLORS["merged"]}" fill-opacity="0.32"/>')
    svg.append(f'  <text x="{left_x + 509}" y="{cleg_y}" font-size="11.5" font-weight="500" fill="{COLORS["text_subtle"]}">Daily merges</text>')

    plot_x0 = float(left_x + 56)
    plot_x1 = float(left_x + left_w - 66)
    plot_y0 = float(panel_y + 98)
    plot_y1 = float(panel_y + panel_h - 72)
    plot_w = plot_x1 - plot_x0
    plot_h = plot_y1 - plot_y0

    if not series:
        svg.append(
            f'  <text x="{(plot_x0 + plot_x1) / 2:.1f}" y="{(plot_y0 + plot_y1) / 2:.1f}" '
            f'text-anchor="middle" font-size="14" font-weight="500" '
            f'fill="{COLORS["text_subtle"]}">No dated merge events available in pr_status.json</text>'
        )
    else:
        # Pad 1-day series with a zero day before it so a nice ramp renders cleanly
        plot_series = list(series)
        if len(plot_series) == 1:
            d0 = datetime.date.fromisoformat(plot_series[0]["date"]) - datetime.timedelta(days=1)
            plot_series.insert(0, {
                "date": d0.isoformat(),
                "daily_direct": 0,
                "daily_followup": 0,
                "daily_total": 0,
                "cum_direct": 0,
                "cum_followup": 0,
                "cum_total": 0,
                "cum_pkgs": 0,
                "cum_unique_lines": 0,
                "contributors": [],
            })

        n_pts = len(plot_series)
        max_prs = max(pt["cum_total"] for pt in plot_series)
        max_lines = max(pt["cum_unique_lines"] for pt in plot_series)
        max_daily = max((pt["daily_total"] for pt in plot_series), default=1) or 1

        y_steps = 5
        pr_axis_max = _nice_axis_max(max_prs, steps=y_steps)
        lines_axis_max = _nice_axis_max(max(max_lines, 100), steps=y_steps)

        def px(i):
            return plot_x0 + (plot_w * i / max(1, n_pts - 1))

        def py_pr(val):
            return plot_y1 - (plot_h * val / pr_axis_max)

        def py_lines(val):
            return plot_y1 - (plot_h * val / lines_axis_max)

        # Axis titles
        svg.append(
            f'  <text x="{plot_x0 - 10:.1f}" y="{plot_y0 - 10:.1f}" text-anchor="end" '
            f'font-size="10.5" font-weight="700" fill="{COLORS["merged"]}">PRs</text>'
        )
        svg.append(
            f'  <text x="{plot_x1 + 10:.1f}" y="{plot_y0 - 10:.1f}" text-anchor="start" '
            f'font-size="10.5" font-weight="700" fill="{COLORS["has_readme"]}">Lines</text>'
        )

        # Horizontal gridlines (pure filled rects for crisp rendering everywhere) and Y ticks
        for s_idx in range(y_steps + 1):
            frac = s_idx / float(y_steps)
            gy = plot_y1 - plot_h * frac
            pr_tick = int(round(pr_axis_max * frac))
            ln_tick = int(round(lines_axis_max * frac))
            grid_c = "#CBD5E1" if s_idx == 0 else "#E2E8F0"
            grid_h = "1.2" if s_idx == 0 else "0.9"
            svg.append(
                f'  <rect x="{plot_x0:.1f}" y="{gy:.1f}" width="{plot_w:.1f}" height="{grid_h}" '
                f'fill="{grid_c}"/>'
            )
            svg.append(
                f'  <text x="{plot_x0 - 10:.1f}" y="{gy + 4:.1f}" text-anchor="end" '
                f'font-size="11" font-weight="500" fill="{COLORS["text_subtle"]}">{pr_tick:,}</text>'
            )
            ln_lbl = f"{ln_tick // 1000}k" if ln_tick >= 1000 and ln_tick % 1000 == 0 else (
                f"{ln_tick / 1000:.1f}k" if ln_tick >= 1000 else str(ln_tick)
            )
            svg.append(
                f'  <text x="{plot_x1 + 10:.1f}" y="{gy + 4:.1f}" text-anchor="start" '
                f'font-size="11" font-weight="500" fill="{COLORS["has_readme"]}">{ln_lbl}</text>'
            )

        # Daily merge burst mini-bars along baseline
        bar_max_h = 46.0
        bar_w = max(3.0, min(11.0, (plot_w / max(1, n_pts)) * 0.58))
        for i, pt in enumerate(plot_series):
            if pt["daily_total"] <= 0:
                continue
            bh = max(3.0, bar_max_h * (pt["daily_total"] / max_daily))
            bx = px(i) - bar_w / 2.0
            by = plot_y1 - bh
            svg.append(
                f'  <rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" '
                f'rx="1.5" fill="{COLORS["merged"]}" fill-opacity="0.22"/>'
            )

        # Stacked area: Direct merges (bottom) and Follow-up PRs (top band)
        direct_pts = [(px(i), py_pr(pt["cum_direct"])) for i, pt in enumerate(plot_series)]
        total_pts = [(px(i), py_pr(pt["cum_total"])) for i, pt in enumerate(plot_series)]
        line_pts = [(px(i), py_lines(pt["cum_unique_lines"])) for i, pt in enumerate(plot_series)]

        direct_poly = (
            f"{plot_x0:.1f},{plot_y1:.1f} "
            + " ".join(f"{x:.1f},{y:.1f}" for x, y in direct_pts)
            + f" {plot_x1:.1f},{plot_y1:.1f}"
        )
        svg.append(
            f'  <polygon points="{direct_poly}" fill="{COLORS["merged"]}" fill-opacity="0.16"/>'
        )

        if any(pt["cum_followup"] > 0 for pt in plot_series):
            fu_poly = (
                " ".join(f"{x:.1f},{y:.1f}" for x, y in total_pts)
                + " "
                + " ".join(f"{x:.1f},{y:.1f}" for x, y in reversed(direct_pts))
            )
            svg.append(
                f'  <polygon points="{fu_poly}" fill="{COLORS["merged_fu"]}" fill-opacity="0.30"/>'
            )

        # Curves rendered as pure filled geometry so browsers and ImageMagick match 100%
        svg.append("  <g>")
        svg.extend(_polyline_ribbon_svg(direct_pts, width=2.0, color=COLORS["merged"]))
        svg.extend(_polyline_ribbon_svg(total_pts, width=2.8, color="#047857"))
        if max_lines > 0:
            svg.extend(
                _polyline_ribbon_svg(
                    line_pts, width=2.4, color=COLORS["has_readme"], dashed=True
                )
            )
        svg.append("  </g>")

        # Data point markers on active merge days (double circles for crisp white halo + tooltip)
        for i, pt in enumerate(plot_series):
            if pt["daily_total"] <= 0 and i != n_pts - 1:
                continue
            cx = px(i)
            cy = py_pr(pt["cum_total"])
            who_str = ", ".join(f"@{u}" for u in pt["contributors"][:4])
            if len(pt["contributors"]) > 4:
                who_str += f" +{len(pt['contributors']) - 4}"
            d_pr_unit = "PR" if pt["daily_total"] == 1 else "PRs"
            t_pr_unit = "PR" if pt["cum_total"] == 1 else "PRs"
            t_pkg_unit = "pkg" if pt["cum_pkgs"] == 1 else "pkgs"
            tip = (
                f'{pt["date"]}: +{pt["daily_total"]} {d_pr_unit} merged '
                f'(total: {pt["cum_total"]} {t_pr_unit} · {pt["cum_pkgs"]} {t_pkg_unit} · '
                f'{pt["cum_unique_lines"]:,} lines)'
            )
            if who_str:
                tip += f" — {who_str}"
            r_outer = "5.5" if i == n_pts - 1 else "4.4"
            r_inner = "3.8" if i == n_pts - 1 else "2.9"
            svg.append(f'  <g class="hover-tip" data-tip="{esc(tip)}">')
            svg.append(f'    <title>{esc(tip)}</title>')
            svg.append(f'    <circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r_outer}" fill="#FFFFFF"/>')
            svg.append(f'    <circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r_inner}" fill="#047857"/>')
            svg.append("  </g>")

        # Endpoint pill callouts inside chart right side (collision-free)
        last_pt = plot_series[-1]
        end_items = [
            {
                "ideal_y": py_pr(last_pt["cum_total"]) - 16.0,
                "height": 22.0,
                "text": f'{last_pt["cum_total"]:,} PRs',
                "bg": "#ECFDF5",
                "border": "#A7F3D0",
                "fg": "#047857",
            }
        ]
        if max_lines > 0:
            end_items.append({
                "ideal_y": py_lines(last_pt["cum_unique_lines"]) + 18.0,
                "height": 22.0,
                "text": f'{last_pt["cum_unique_lines"]:,} lines',
                "bg": "#EEF2FF",
                "border": "#C7D2FE",
                "fg": COLORS["has_readme"],
            })
        end_items.sort(key=lambda it: it["ideal_y"])
        end_ys = _resolve_label_positions(
            end_items, y_min=plot_y0 + 4.0, y_max=plot_y1 - 8.0, min_gap=6.0
        )
        for it, ey in zip(end_items, end_ys):
            pw = len(it["text"]) * 6.8 + 16.0
            px_box = plot_x1 - pw - 8.0
            svg.append(
                f'  <rect x="{px_box:.1f}" y="{ey - 11:.1f}" width="{pw:.1f}" height="22" '
                f'rx="6" fill="{it["bg"]}" stroke="{it["border"]}" stroke-width="1"/>'
            )
            svg.append(
                f'  <text x="{px_box + pw / 2:.1f}" y="{ey + 4:.1f}" text-anchor="middle" '
                f'font-size="11.5" font-weight="700" fill="{it["fg"]}">{esc(it["text"])}</text>'
            )

        # X-axis date ticks (up to 7 evenly spaced dates, always including start and end)
        max_ticks = min(7, n_pts)
        if max_ticks <= 1:
            tick_indices = [0]
        else:
            tick_indices = sorted({
                int(round(k * (n_pts - 1) / float(max_ticks - 1)))
                for k in range(max_ticks)
            })
        for ti in tick_indices:
            tx = px(ti)
            svg.append(
                f'  <rect x="{tx - 0.5:.1f}" y="{plot_y1:.1f}" width="1" height="5" '
                f'fill="#94A3B8"/>'
            )
            anchor = "start" if ti == 0 else ("end" if ti == n_pts - 1 else "middle")
            svg.append(
                f'  <text x="{tx:.1f}" y="{plot_y1 + 20:.1f}" text-anchor="{anchor}" '
                f'font-size="11" font-weight="500" fill="{COLORS["text_subtle"]}">'
                f'{esc(_fmt_short_date(plot_series[ti]["date"]))}</text>'
            )

    # Bottom submission context note inside Left Panel
    sub_window = (
        f'{_fmt_short_date(tl["pr_created_start"])} – {_fmt_short_date(tl["pr_created_end"])}'
        if tl["pr_created_start"]
        else "ongoing"
    )
    svg.append(
        f'  <text x="{left_x + 22}" y="{panel_y + panel_h - 18}" font-size="11.5" '
        f'font-weight="500" fill="{COLORS["text_subtle"]}">'
        f'Submission window: {prs["total"]:,} PRs opened ({sub_window}) · '
        f'{_pct(prs["merged"], prs["ok"])} merged so far</text>'
    )

    # =========================================================================
    # RIGHT PANEL: Maintainers & Contributors Spotlight
    # =========================================================================
    svg.append(
        f'  <rect x="{right_x}" y="{panel_y}" width="{right_w}" height="{panel_h}" '
        f'rx="12" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    svg.append(
        f'  <text x="{right_x + 20}" y="{panel_y + 28}" font-size="12" font-weight="700" '
        f'fill="{COLORS["text"]}" letter-spacing="0.8">MAINTAINERS &amp; CONTRIBUTORS</text>'
    )
    svg.append(
        f'  <text x="{right_x + 20}" y="{panel_y + 47}" font-size="12" font-weight="400" '
        f'fill="{COLORS["text_subtle"]}">Ranked by PRs merged, authored, contributed &amp; reviewed</text>'
    )

    # Compact legend inside right panel
    svg.append(f'  <rect x="{right_x + 20}" y="{cleg_y - 9}" width="11" height="10" rx="2" fill="{COLORS["merged"]}"/>')
    svg.append(f'  <text x="{right_x + 36}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">Direct merge</text>')
    svg.append(f'  <rect x="{right_x + 124}" y="{cleg_y - 9}" width="11" height="10" rx="2" fill="{COLORS["merged_fu"]}"/>')
    svg.append(f'  <text x="{right_x + 140}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">Follow-up PR</text>')
    svg.append(f'  <rect x="{right_x + 230}" y="{cleg_y - 9}" width="11" height="10" rx="2" fill="{COLORS["has_readme"]}"/>')
    svg.append(f'  <text x="{right_x + 246}" y="{cleg_y}" font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">Review / contrib</text>')

    top_contribs = contributors[:max_rows]

    if not top_contribs and not shout_lines:
        svg.append(
            f'  <text x="{right_x + right_w / 2:.1f}" y="{panel_y + panel_h / 2:.1f}" '
            f'text-anchor="middle" font-size="13.5" fill="{COLORS["text_subtle"]}">'
            f'No contributor data available</text>'
        )
    else:
        if top_contribs:
            max_c_prs = max(c["total_prs"] for c in top_contribs) or 1
            handle_x = float(right_x + 148)
            bar_start_x = float(right_x + 158)
            bar_max_w = 178.0
            stat_x = float(right_x + right_w - 18)
            row_y0 = float(panel_y + 88)
            bh = min(15.0, max(11.0, row_step - 11.0))

            for idx, c in enumerate(top_contribs):
                ry = row_y0 + idx * row_step
                row_bg_h = row_step - 3.0
                row_mid_y = ry - 3.0 + row_bg_h / 2.0
                text_y = row_mid_y + 4.2
                by = row_mid_y - bh / 2.0

                # Subtle zebra highlight on alternating rows
                if idx % 2 == 0:
                    svg.append(
                        f'  <rect x="{right_x + 12}" y="{ry - 3:.1f}" width="{right_w - 24}" '
                        f'height="{row_bg_h:.1f}" rx="5" fill="#F8FAFC"/>'
                    )

                tot_w = max(6.0, bar_max_w * (c["total_prs"] / float(max_c_prs)))
                rev_cnt = c.get("review_contrib_prs", 0)
                segs = []
                if c["direct_prs"] > 0:
                    segs.append((c["direct_prs"], COLORS["merged"]))
                if c["followup_prs"] > 0:
                    segs.append((c["followup_prs"], COLORS["merged_fu"]))
                if rev_cnt > 0:
                    segs.append((rev_cnt, COLORS["has_readme"]))

                pr_unit = "PR" if c["total_prs"] == 1 else "PRs"
                pkg_unit = "pkg" if c["packages"] == 1 else "pkgs"
                repo_unit = "repo" if c["repos"] == 1 else "repos"
                role_parts = []
                if c["direct_prs"]:
                    role_parts.append(f'{c["direct_prs"]} direct')
                if c["followup_prs"]:
                    role_parts.append(f'{c["followup_prs"]} follow-up')
                if rev_cnt:
                    role_parts.append(f'{rev_cnt} reviewed/contributed')
                role_str = ", ".join(role_parts)
                tip_parts = [f'@{c["login"]}: {c["total_prs"]} {pr_unit} ({role_str})']
                if c.get("reviews_given", 0) and c["reviews_given"] != rev_cnt:
                    tip_parts.append(f'{c["reviews_given"]} reviewed total')
                tip_parts.append(f'{c["packages"]} {pkg_unit}')
                tip_parts.append(f'{c["repos"]} {repo_unit}')
                if c["unique_lines"] > 0:
                    tip_parts.append(f'{c["unique_lines"]:,} unique lines')
                tip = " · ".join(tip_parts)

                svg.append(f'  <g class="hover-tip" data-tip="{esc(tip)}">')
                svg.append(f'    <title>{esc(tip)}</title>')
                # GitHub handle
                handle_disp = f'@{c["login"]}'
                if len(handle_disp) > 19:
                    handle_disp = handle_disp[:18] + "…"
                svg.append(
                    f'    <text x="{handle_x:.1f}" y="{text_y:.1f}" text-anchor="end" '
                    f'font-size="12" font-weight="700" fill="{COLORS["text"]}">{esc(handle_disp)}</text>'
                )
                # Stacked horizontal bar
                seg_rx = "3" if len(segs) == 1 else "2"
                seg_x = bar_start_x
                seg_sum = float(c["total_prs"]) or 1.0
                for s_idx, (s_val, s_col) in enumerate(segs):
                    if s_idx == len(segs) - 1:
                        sw = max(1.0, (bar_start_x + tot_w) - seg_x)
                    else:
                        sw = tot_w * (s_val / seg_sum)
                    svg.append(
                        f'    <rect x="{seg_x:.1f}" y="{by:.1f}" width="{sw:.1f}" '
                        f'height="{bh:.1f}" rx="{seg_rx}" fill="{s_col}"/>'
                    )
                    seg_x += sw

                # Compact stat readout on right
                line_part = (
                    f' · {_fmt_compact_lines(c["unique_lines"])} ln'
                    if c["unique_lines"] > 0
                    else ""
                )
                stat_txt = f'{c["total_prs"]} {pr_unit} · {c["packages"]} {pkg_unit}{line_part}'
                svg.append(
                    f'    <text x="{stat_x:.1f}" y="{text_y:.1f}" text-anchor="end" '
                    f'font-size="11.5" font-weight="600" fill="{COLORS["text_muted"]}">'
                    f'{esc(stat_txt)}</text>'
                )
                svg.append("  </g>")

        # Community shout-out box for ALL remaining contributors, reviewers, commenters, and bots
        if shout_lines:
            box_y = panel_y + panel_h - shout_box_h - 12
            svg.append(
                f'  <rect x="{right_x + 16}" y="{box_y:.1f}" width="{right_w - 32}" '
                f'height="{shout_box_h:.1f}" rx="8" fill="#F8FAFC" stroke="{COLORS["border"]}" stroke-width="1"/>'
            )
            for s_idx, (s_txt, weight, color) in enumerate(shout_lines):
                sy = box_y + 18.0 + s_idx * shout_line_h
                svg.append(
                    f'  <text x="{right_x + 26}" y="{sy:.1f}" font-size="10.5" font-weight="{weight}" '
                    f'fill="{color}">{esc(s_txt)}</text>'
                )

    # =========================================================================
    # BOTTOM CARD: Top Organizations Landing Documentation
    # =========================================================================
    bar_card_y = panel_y + panel_h + 16
    bar_card_h = 84
    svg.append(
        f'  <rect x="{margin_x}" y="{bar_card_y}" width="{CANVAS_W - 2 * margin_x}" '
        f'height="{bar_card_h}" rx="10" fill="{COLORS["card"]}" '
        f'stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    svg.append(
        f'  <text x="{margin_x + 18}" y="{bar_card_y + 25}" font-size="12" font-weight="700" '
        f'fill="{COLORS["text"]}" letter-spacing="0.4">'
        f'TOP ORGANIZATIONS LANDING DOCS ({len(orgs):,} GitHub orgs · {v["merged_repos"]:,} repos merged)'
        f'</text>'
    )
    svg.append(
        f'  <text x="{CANVAS_W - margin_x - 18}" y="{bar_card_y + 25}" text-anchor="end" '
        f'font-size="11.5" font-weight="500" fill="{COLORS["text_subtle"]}">'
        f'{prs["merged"]:,} PRs · {v["files_merged_prs"]:,} files merged · '
        f'{v["lines_merged_prs"]:,} PR lines</text>'
    )

    # Group into top 7 orgs + "N other orgs" so legend fits cleanly on a single row
    top_n_orgs = 7
    org_segments = []
    for idx, o in enumerate(orgs[:top_n_orgs]):
        org_segments.append((o["org"], o["prs"], ORG_PALETTE[idx % (len(ORG_PALETTE) - 1)]))
    if len(orgs) > top_n_orgs:
        rest_orgs = orgs[top_n_orgs:]
        other_prs = sum(o["prs"] for o in rest_orgs)
        org_segments.append((f"{len(rest_orgs)} other orgs", other_prs, ORG_PALETTE[-1]))

    bar_x = margin_x + 18
    bar_y = bar_card_y + 36
    bar_w = CANVAS_W - 2 * margin_x - 36
    bar_h = 14
    seg_total = sum(val for _, val, _ in org_segments) or 1

    svg.append(
        f'  <clipPath id="org-bar-clip"><rect x="{bar_x}" y="{bar_y}" '
        f'width="{bar_w}" height="{bar_h}" rx="7"/></clipPath>'
    )
    svg.append('  <g clip-path="url(#org-bar-clip)">')
    cur_x = float(bar_x)
    for lbl, val, col in org_segments:
        sw = bar_w * (val / seg_total)
        tip = f"{lbl}: {val:,} merged PRs ({_pct(val, seg_total)})"
        svg.append(
            f'    <rect class="hover-tip" data-tip="{esc(tip)}" x="{cur_x:.1f}" '
            f'y="{bar_y}" width="{max(2.0, sw):.1f}" height="{bar_h}" fill="{col}">'
            f'<title>{esc(tip)}</title></rect>'
        )
        cur_x += sw
    svg.append("  </g>")

    leg_x = float(bar_x)
    leg_y = bar_card_y + 70
    for lbl, val, col in org_segments:
        item_text = f"{lbl}: {val:,}"
        svg.append(f'  <circle cx="{leg_x + 5:.1f}" cy="{leg_y - 4:.1f}" r="4.5" fill="{col}"/>')
        svg.append(
            f'  <text x="{leg_x + 15:.1f}" y="{leg_y:.1f}" font-size="12" font-weight="500" '
            f'fill="{COLORS["text_muted"]}">{esc(item_text)}</text>'
        )
        leg_x += len(item_text) * 6.8 + 30.0

    _render_footer_links(svg, bar_card_y, bar_card_h, margin_x, discourse_url, repo_url)
    svg.append("</svg>")
    return "\n".join(svg)


def render_html(
    svg_content,
    stats,
    title="ROS Wiki → Repository Documentation Migration",
    download_name="wiki_migration_infographic",
):
    """Wrap the SVG infographic in a self-contained interactive HTML page."""
    esc_title = html.escape(title)
    safe_dl = html.escape(download_name)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc_title}</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px;
      background: #F1F5F9;
      color: #0F172A;
      font-family: {FONT_STACK};
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 14px;
    }}
    .toolbar {{
      width: 100%;
      max-width: {CANVAS_W}px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .hint {{ font-size: 13px; color: #475569; }}
    .actions {{ display: flex; gap: 8px; }}
    button {{
      appearance: none;
      border: 1px solid #CBD5E1;
      background: #FFFFFF;
      color: #0F172A;
      font-size: 13px;
      font-weight: 600;
      padding: 7px 14px;
      border-radius: 8px;
      cursor: pointer;
    }}
    button:hover {{ background: #F8FAFC; border-color: #94A3B8; }}
    button.primary {{
      background: #22314E;
      color: #FFFFFF;
      border-color: #22314E;
    }}
    button.primary:hover {{ background: #2C426B; }}
    .stage {{
      width: 100%;
      max-width: {CANVAS_W}px;
      background: #FFFFFF;
      border-radius: 14px;
      box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08);
      overflow: hidden;
    }}
    .stage svg {{
      display: block;
      width: 100%;
      height: auto;
    }}
    .sankey-link {{ transition: fill-opacity 150ms ease; cursor: pointer; }}
    .sankey-node, .hover-tip {{ cursor: pointer; }}
    #tooltip {{
      position: fixed;
      pointer-events: none;
      background: rgba(15, 23, 42, 0.94);
      color: #F8FAFC;
      padding: 8px 12px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 500;
      box-shadow: 0 6px 18px rgba(15, 23, 42, 0.22);
      opacity: 0;
      transition: opacity 120ms ease;
      z-index: 100;
    }}
  </style>
</head>
<body>
  <div class="toolbar">
    <div class="hint">Hover any bar, point, or ribbon to inspect details · Export high-res SVG or 2x PNG</div>
    <div class="actions">
      <button onclick="downloadSVG()">Download SVG</button>
      <button class="primary" onclick="downloadPNG()">Download PNG (2x)</button>
    </div>
  </div>
  <div class="stage" id="stage">
    {svg_content}
  </div>
  <div id="tooltip"></div>
  <script>
    const links = Array.from(document.querySelectorAll('.sankey-link'));
    const nodes = Array.from(document.querySelectorAll('.sankey-node'));
    const hoverTips = Array.from(document.querySelectorAll('.hover-tip'));
    const tip = document.getElementById('tooltip');

    function showTip(evt, text) {{
      tip.textContent = text;
      tip.style.left = Math.min(window.innerWidth - 320, evt.clientX + 14) + 'px';
      tip.style.top = Math.max(12, evt.clientY - 38) + 'px';
      tip.style.opacity = '1';
    }}
    function hideTip() {{ tip.style.opacity = '0'; }}
    function resetLinks() {{
      links.forEach(el => {{
        el.style.fillOpacity = el.dataset.baseOpacity || '0.30';
      }});
    }}

    links.forEach(el => {{
      el.addEventListener('mousemove', e => {{
        links.forEach(o => o.style.fillOpacity = o === el ? '0.68' : '0.10');
        showTip(e, el.dataset.tip);
      }});
      el.addEventListener('mouseleave', () => {{ resetLinks(); hideTip(); }});
    }});

    nodes.forEach(el => {{
      const id = el.dataset.id;
      el.addEventListener('mousemove', e => {{
        links.forEach(o => {{
          const hit = o.dataset.source === id || o.dataset.target === id;
          o.style.fillOpacity = hit ? '0.62' : '0.09';
        }});
        showTip(e, el.dataset.tip);
      }});
      el.addEventListener('mouseleave', () => {{ resetLinks(); hideTip(); }});
    }});

    hoverTips.forEach(el => {{
      el.addEventListener('mousemove', e => showTip(e, el.dataset.tip));
      el.addEventListener('mouseleave', hideTip);
    }});

    function downloadSVG() {{
      const svgEl = document.querySelector('#stage svg');
      const blob = new Blob([svgEl.outerHTML], {{ type: 'image/svg+xml;charset=utf-8' }});
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = '{safe_dl}.svg';
      a.click();
    }}

    function downloadPNG() {{
      const svgEl = document.querySelector('#stage svg');
      const xml = new XMLSerializer().serializeToString(svgEl);
      const img = new Image();
      img.onload = () => {{
        const canvas = document.createElement('canvas');
        const svgW = parseFloat(svgEl.getAttribute('width')) || {CANVAS_W};
        const svgH = parseFloat(svgEl.getAttribute('height')) || {CANVAS_H};
        canvas.width = Math.round(svgW * 2);
        canvas.height = Math.round(svgH * 2);
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
        const a = document.createElement('a');
        a.href = canvas.toDataURL('image/png');
        a.download = '{safe_dl}.png';
        a.click();
      }};
      img.src = 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(xml)));
    }}
  </script>
</body>
</html>
"""


def export_png(svg_path, png_path, scale=2.0):
    """Render an SVG file to PNG using rsvg-convert or ImageMagick (magick/convert)."""
    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        cmd = [rsvg, "-z", str(scale), "-o", png_path, svg_path]
    else:
        magick = shutil.which("magick") or shutil.which("convert")
        if not magick:
            raise RuntimeError(
                "Could not find 'rsvg-convert', 'magick', or 'convert' on PATH to render PNG."
            )
        density = str(max(72, int(round(96 * scale))))
        cmd = [magick, "-density", density, svg_path, png_path]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"PNG export failed ({' '.join(cmd)}): {res.stderr.strip()}")


def _write_outputs(svg_content, stats, title, svg_path, png_path, html_path, no_png, scale):
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg_content)
    print(f"Wrote SVG:  {svg_path}")

    if not no_png and png_path:
        try:
            export_png(svg_path, png_path, scale=scale)
            print(f"Wrote PNG:  {png_path}")
        except RuntimeError as e:
            print(f"Warning: {e}", file=sys.stderr)

    if html_path:
        dl_name = os.path.splitext(os.path.basename(svg_path))[0] or "wiki_migration_infographic"
        html_content = render_html(svg_content, stats, title=title, download_name=dl_name)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        print(f"Wrote HTML: {html_path}")


def _derive_timeline_path(base_path, default_name):
    if not base_path:
        return None
    base_dir = os.path.dirname(base_path)
    stem, ext = os.path.splitext(os.path.basename(base_path))
    if stem == "wiki_migration_infographic":
        return os.path.join(base_dir, default_name) if base_dir else default_name
    return os.path.join(base_dir, f"{stem}_timeline{ext}") if base_dir else f"{stem}_timeline{ext}"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate ROS Wiki migration infographics (Sankey funnel and/or merge timeline)."
    )
    parser.add_argument(
        "--view",
        choices=("funnel", "timeline", "both"),
        default="funnel",
        help="Which infographic view to generate: 'funnel' (Sankey), 'timeline' (merged over time & contributors), or 'both' (default: funnel).",
    )
    parser.add_argument(
        "--pr-status",
        default="pr_status.json",
        help="Path to JSON file produced by `python3 check_pr_status.py --json` (default: pr_status.json).",
    )
    parser.add_argument("--current-file", default="current_pages.yaml")
    parser.add_argument("--export-file", default="export_pages.yaml")
    parser.add_argument("--extend-file", default="extend_pages.yaml")
    parser.add_argument("--submitted-file", default="submitted_pages.yaml")
    parser.add_argument(
        "--review-key",
        default=None,
        help="Review key to summarize (auto-detects the most complete key per queue if omitted).",
    )
    parser.add_argument(
        "--svg",
        default=None,
        help="Output SVG path (default: wiki_migration_infographic.svg, or wiki_migration_timeline.svg for --view timeline).",
    )
    parser.add_argument(
        "--png",
        default=None,
        help="Output PNG path (default: wiki_migration_infographic.png, or wiki_migration_timeline.png for --view timeline).",
    )
    parser.add_argument(
        "--no-png",
        action="store_true",
        help="Skip rendering a PNG alongside the SVG.",
    )
    parser.add_argument(
        "--html",
        default=None,
        help="Optional output path for a self-contained interactive HTML version.",
    )
    parser.add_argument(
        "--timeline-svg",
        default=None,
        help="Output SVG path for the timeline view (when using --view timeline or --view both).",
    )
    parser.add_argument(
        "--timeline-png",
        default=None,
        help="Output PNG path for the timeline view (when using --view timeline or --view both).",
    )
    parser.add_argument(
        "--timeline-html",
        default=None,
        help="Optional interactive HTML path for the timeline view (when using --view timeline or --view both).",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=2.0,
        help="PNG rendering scale factor relative to 1400x912 (default: 2.0 -> 2800x1824).",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="Header title text override (for the selected view).",
    )
    parser.add_argument(
        "--timeline-title",
        default=None,
        help="Header title text override for the timeline view.",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Date string shown in the header badge (default: today YYYY-MM-DD).",
    )
    parser.add_argument(
        "--discourse-url",
        default=DEFAULT_DISCOURSE_URL,
        help="ROS Discourse discussion URL shown in the footer.",
    )
    parser.add_argument(
        "--repo-url",
        default=DEFAULT_REPO_URL,
        help="Migration repository URL shown in the footer.",
    )
    args = parser.parse_args(argv)

    if not os.path.exists(args.pr_status):
        print(
            f"Error: {args.pr_status} not found.\n"
            f"Generate it first with: python3 check_pr_status.py --json > {args.pr_status}",
            file=sys.stderr,
        )
        return 1

    stats = load_migration_data(
        pr_status_file=args.pr_status,
        current_file=args.current_file,
        export_file=args.export_file,
        extend_file=args.extend_file,
        submitted_file=args.submitted_file,
        review_key=args.review_key,
    )

    if args.view in ("funnel", "both"):
        funnel_title = args.title or "ROS Wiki → Repository Documentation Migration"
        funnel_svg = args.svg or "wiki_migration_infographic.svg"
        funnel_png = args.png if args.png is not None else "wiki_migration_infographic.png"
        svg_content = render_svg(
            stats,
            title=funnel_title,
            date_str=args.date,
            discourse_url=args.discourse_url,
            repo_url=args.repo_url,
        )
        _write_outputs(
            svg_content,
            stats,
            funnel_title,
            funnel_svg,
            funnel_png,
            args.html,
            args.no_png,
            args.scale,
        )

    if args.view in ("timeline", "both"):
        if args.view == "timeline":
            tl_title = args.title or args.timeline_title or DEFAULT_TIMELINE_TITLE
            tl_svg = args.svg or args.timeline_svg or "wiki_migration_timeline.svg"
            tl_png = (
                args.png
                if args.png is not None
                else (
                    args.timeline_png
                    if args.timeline_png is not None
                    else "wiki_migration_timeline.png"
                )
            )
            tl_html = args.html or args.timeline_html
        else:
            tl_title = args.timeline_title or DEFAULT_TIMELINE_TITLE
            tl_svg = args.timeline_svg or _derive_timeline_path(
                args.svg or "wiki_migration_infographic.svg", "wiki_migration_timeline.svg"
            )
            tl_png = args.timeline_png or _derive_timeline_path(
                args.png if args.png is not None else "wiki_migration_infographic.png",
                "wiki_migration_timeline.png",
            )
            tl_html = args.timeline_html or (
                _derive_timeline_path(args.html, "wiki_migration_timeline.html")
                if args.html
                else None
            )
        tl_svg_content = render_timeline_svg(
            stats,
            title=tl_title,
            date_str=args.date,
            discourse_url=args.discourse_url,
            repo_url=args.repo_url,
        )
        _write_outputs(
            tl_svg_content,
            stats,
            tl_title,
            tl_svg,
            tl_png,
            tl_html,
            args.no_png,
            args.scale,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
