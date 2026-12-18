import io
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import yaml

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import generate_infographic as gi


def _write_fixture(tmp):
    current = {
        "unmatched_pkg": {"unmatched": True},
        "arch_pkg": {"repository": "https://github.com/org/arch.git", "repository_archived": True},
        "pkg_merged_direct": {
            "repository": "https://github.com/org1/repo1.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_merged_fu": {
            "repository": "https://github.com/org1/repo1.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_open": {
            "repository": "https://github.com/org2/repo2.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_open_fu": {
            "repository": "https://github.com/org2/repo3.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_closed": {
            "repository": "https://github.com/org3/repo4.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_ready": {
            "repository": "https://github.com/org3/repo5.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_skipped": {
            "repository": "https://github.com/org3/repo6.git",
            "repository_archived": False,
            "readme_exists": False,
        },
        "pkg_extend_pending": {
            "repository": "https://github.com/org4/repo7.git",
            "repository_archived": False,
            "readme_exists": True,
        },
        "pkg_extend_submitted": {
            "repository": "https://github.com/org4/repo7.git",
            "repository_archived": False,
            "readme_exists": True,
        },
    }
    export_q = {
        "pkg_ready": {"tully1": None, "tully2": "ready"},
        "pkg_skipped": {"tully1": "ignored", "tully2": "ignored"},
    }
    extend_q = {
        "pkg_extend_pending": {},
    }
    submitted = {
        "pkg_merged_direct": {
            "repository": "https://github.com/org1/repo1.git",
            "source_queue": "export_pages.yaml",
            "attachments": ["a.png", "b.png"],
        },
        "pkg_merged_fu": {
            "repository": "https://github.com/org1/repo1.git",
            "source_queue": "export_pages.yaml",
        },
        "pkg_open": {
            "repository": "https://github.com/org2/repo2.git",
            "source_queue": "export_pages.yaml",
        },
        "pkg_open_fu": {
            "repository": "https://github.com/org2/repo3.git",
            "source_queue": "export_pages.yaml",
        },
        "pkg_closed": {
            "repository": "https://github.com/org3/repo4.git",
            "source_queue": "export_pages.yaml",
        },
        "pkg_extend_submitted": {
            "repository": "https://github.com/org4/repo7.git",
            "source_queue": "extend_pages.yaml",
            "readme_exists": True,
        },
    }
    pr_rows = [
        # Dual-branch PRs for pkg_merged_direct (should not double-count unique lines!)
        {
            "package": "pkg_merged_direct",
            "kind": "main",
            "repo": "org1/repo1",
            "state": "MERGED",
            "original_state": "MERGED",
            "additions": 200,
            "changed_files": 3,
            "created_at": "2026-11-01T10:00:00Z",
            "closed_at": "2026-11-10T12:00:00Z",
            "merged_by": "alice",
        },
        {
            "package": "pkg_merged_direct",
            "kind": "default-branch",
            "repo": "org1/repo1",
            "state": "MERGED",
            "original_state": "CLOSED",
            "additions": 201,
            "changed_files": 3,
            "created_at": "2026-11-01T10:05:00Z",
            "closed_at": "2026-11-11T12:00:00Z",
            "follow_ups": [
                {
                    "url": "https://github.com/org1/repo1/pull/99",
                    "state": "MERGED",
                    "author": "alice",
                    "closed_at": "2026-11-12T15:00:00Z",
                }
            ],
        },
        # Merged purely via follow-up PR
        {
            "package": "pkg_merged_fu",
            "kind": "main",
            "repo": "org1/repo1",
            "state": "MERGED",
            "original_state": "CLOSED",
            "additions": 150,
            "changed_files": 1,
            "created_at": "2026-11-02T10:00:00Z",
            "closed_at": "2026-11-14T10:00:00Z",
            "follow_ups": [
                {
                    "url": "https://github.com/org1/repo1/pull/100",
                    "state": "MERGED",
                    "author": "bob",
                    "closed_at": "2026-11-15T10:00:00Z",
                }
            ],
        },
        # Open PR directly
        {
            "package": "pkg_open",
            "kind": "main",
            "repo": "org2/repo2",
            "state": "OPEN",
            "original_state": "OPEN",
            "additions": 80,
            "changed_files": 1,
            "created_at": "2026-11-03T10:00:00Z",
        },
        # Open via follow-up PR
        {
            "package": "pkg_open_fu",
            "kind": "main",
            "repo": "org2/repo3",
            "state": "OPEN",
            "original_state": "CLOSED",
            "additions": 50,
            "changed_files": 1,
            "created_at": "2026-11-04T10:00:00Z",
            "follow_ups": [
                {
                    "url": "https://github.com/org2/repo3/pull/51",
                    "state": "OPEN",
                    "author": "carol",
                }
            ],
        },
        # Closed won't fix
        {
            "package": "pkg_closed",
            "kind": "main",
            "repo": "org3/repo4",
            "state": "CLOSED",
            "original_state": "CLOSED",
            "additions": 30,
            "changed_files": 1,
            "created_at": "2026-11-05T10:00:00Z",
            "closed_at": "2026-11-08T10:00:00Z",
        },
        # Submitted from extend_pages.yaml and merged via bot
        {
            "package": "pkg_extend_submitted",
            "kind": "main",
            "repo": "org4/repo7",
            "state": "MERGED",
            "original_state": "MERGED",
            "additions": 100,
            "changed_files": 1,
            "created_at": "2026-11-06T10:00:00Z",
            "closed_at": "2026-11-15T18:00:00Z",
            "merged_by": "mergify[bot]",
        },
    ]

    # Write dummy markdown_output files for non-submitted packages so line counts can be verified
    md_dir = os.path.join(tmp, "markdown_output")
    os.makedirs(md_dir, exist_ok=True)
    for pkg, nlines in (
        ("arch_pkg", 40),
        ("pkg_ready", 60),
        ("pkg_skipped", 15),
        ("pkg_extend_pending", 90),
    ):
        with open(os.path.join(md_dir, f"{pkg}.md"), "w", encoding="utf-8") as f:
            f.write("line\n" * nlines)

    paths = {}
    for name, obj in (
        ("current", current),
        ("export", export_q),
        ("extend", extend_q),
        ("submitted", submitted),
    ):
        p = os.path.join(tmp, f"{name}.yaml")
        with open(p, "w", encoding="utf-8") as f:
            yaml.dump(obj, f)
        paths[name] = p
    pr_path = os.path.join(tmp, "pr_status.json")
    with open(pr_path, "w", encoding="utf-8") as f:
        json.dump(pr_rows, f)
    paths["pr_status"] = pr_path
    return paths


class TestGenerateInfographic(unittest.TestCase):
    def test_load_migration_data_counts_and_deduplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            stats = gi.load_migration_data(
                pr_status_file=p["pr_status"],
                current_file=p["current"],
                export_file=p["export"],
                extend_file=p["extend"],
                submitted_file=p["submitted"],
            )

        self.assertEqual(stats["wiki"]["total"], 11)
        self.assertEqual(stats["wiki"]["matched"], 10)
        self.assertEqual(stats["wiki"]["unmatched"], 1)
        self.assertEqual(stats["wiki"]["archived"], 1)
        self.assertEqual(stats["wiki"]["no_readme"], 7)
        self.assertEqual(stats["wiki"]["has_readme"], 2)

        self.assertEqual(stats["queues"]["sub_from_export"], 5)
        self.assertEqual(stats["queues"]["sub_from_extend"], 1)
        self.assertEqual(stats["packages"]["submitted"], 6)
        self.assertEqual(stats["packages"]["ready"], 1)
        self.assertEqual(stats["packages"]["skipped"], 1)
        self.assertEqual(stats["packages"]["pending"], 1)

        self.assertEqual(stats["packages"]["merged"], 3)
        self.assertEqual(stats["packages"]["merged_direct"], 2)
        self.assertEqual(stats["packages"]["merged_via_followup"], 1)
        self.assertEqual(stats["packages"]["open"], 2)
        self.assertEqual(stats["packages"]["open_direct"], 1)
        self.assertEqual(stats["packages"]["open_via_followup"], 1)
        self.assertEqual(stats["packages"]["closed"], 1)
        self.assertEqual(stats["packages"]["unchecked"], 0)

        # Unique lines take main PR additions (200) for dual-branch pkg_merged_direct
        self.assertEqual(stats["volume"]["lines_unique_merged"], 200 + 150 + 100)
        self.assertEqual(stats["volume"]["lines_unique_submitted"], 200 + 150 + 80 + 50 + 30 + 100)
        self.assertEqual(stats["volume"]["lines_archived"], 40)
        self.assertEqual(stats["volume"]["lines_ready"], 60)
        self.assertEqual(stats["volume"]["lines_skipped"], 15)
        self.assertEqual(stats["volume"]["lines_pending"], 90)
        self.assertEqual(stats["volume"]["lines_no_readme"], (200 + 150 + 80 + 50 + 30) + 60 + 15)
        self.assertEqual(stats["volume"]["lines_has_readme"], 100 + 90)
        self.assertEqual(
            stats["volume"]["lines_matched"],
            stats["volume"]["lines_no_readme"]
            + stats["volume"]["lines_has_readme"]
            + stats["volume"]["lines_archived"],
        )
        self.assertEqual(stats["volume"]["attachments_submitted"], 2)
        self.assertEqual(stats["volume"]["unique_repos"], 5)
        self.assertEqual(stats["volume"]["unique_orgs"], 4)
        self.assertEqual(stats["volume"]["merged_repos"], 2)

    def test_sankey_flow_conservation_and_no_label_overlaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            stats = gi.load_migration_data(
                pr_status_file=p["pr_status"],
                current_file=p["current"],
                export_file=p["export"],
                extend_file=p["extend"],
                submitted_file=p["submitted"],
            )
        nodes, links = gi.build_sankey_graph(stats)
        node_vals = {n["id"]: n["value"] for n in nodes}

        # Every internal node's incoming total == value, outgoing total == value
        in_sum = {}
        out_sum = {}
        for lk in links:
            out_sum[lk["source"]] = out_sum.get(lk["source"], 0) + lk["value"]
            in_sum[lk["target"]] = in_sum.get(lk["target"], 0) + lk["value"]
        for nid, val in node_vals.items():
            if nid in in_sum:
                self.assertEqual(in_sum[nid], val, f"inflow mismatch on {nid}")
            if nid in out_sum:
                self.assertEqual(out_sum[nid], val, f"outflow mismatch on {nid}")

        placed_nodes, placed_links = gi.layout_sankey(nodes, links)
        self.assertEqual(len(placed_links), len(links))

        # Verify no two labels in the same column overlap vertically
        by_col = {}
        for n in placed_nodes:
            by_col.setdefault(n["col"], []).append(n)
        for col, col_nodes in by_col.items():
            col_nodes.sort(key=lambda x: x["label_y"])
            for a, b in zip(col_nodes, col_nodes[1:]):
                a_bot = a["label_y"] + a["label_h"] / 2.0
                b_top = b["label_y"] - b["label_h"] / 2.0
                self.assertLessEqual(a_bot, b_top + 0.01, f"Overlap in col {col}: {a['id']} vs {b['id']}")

    def test_render_svg_valid_xml_and_html_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            stats = gi.load_migration_data(
                pr_status_file=p["pr_status"],
                current_file=p["current"],
                export_file=p["export"],
                extend_file=p["extend"],
                submitted_file=p["submitted"],
            )
        svg = gi.render_svg(stats, date_str="2026-12-14")
        # Must parse as valid XML
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertIn("Updated 2026-12-14", svg)
        self.assertIn("3 pkgs", svg)
        self.assertIn("450 lines", svg)   # lines_unique_merged
        self.assertIn("815 lines", svg)   # lines_matched (585 + 190 + 40)
        self.assertIn("585 lines", svg)   # lines_no_readme
        self.assertIn("190 lines", svg)   # lines_has_readme
        self.assertIn("40 lines", svg)    # lines_archived
        self.assertIn("610 lines", svg)   # lines_unique_submitted
        self.assertIn("60 lines", svg)    # lines_ready
        self.assertIn("15 lines", svg)    # lines_skipped
        self.assertIn("90 lines", svg)    # lines_pending
        self.assertIn("30 lines", svg)    # lines_unique_closed
        self.assertIn("Merged into Repos", svg)
        self.assertIn(
            'href="https://discourse.openrobotics.org/t/ros-wiki-content-migration-effort/59926"',
            svg,
        )
        self.assertIn('href="https://github.com/tfoote/wiki_migration"', svg)

        html_doc = gi.render_html(svg, stats)
        self.assertIn("Download PNG (2x)", html_doc)
        self.assertIn("<svg", html_doc)

    def test_cli_missing_pr_status_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "nope.json")
            with patch("sys.stderr", new_callable=io.StringIO) as err:
                rc = gi.main(["--pr-status", missing])
            self.assertEqual(rc, 1)
            self.assertIn("check_pr_status.py --json", err.getvalue())

    def test_cli_generates_svg_png_and_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            svg_out = os.path.join(tmp, "out.svg")
            png_out = os.path.join(tmp, "out.png")
            html_out = os.path.join(tmp, "out.html")
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                rc = gi.main([
                    "--pr-status", p["pr_status"],
                    "--current-file", p["current"],
                    "--export-file", p["export"],
                    "--extend-file", p["extend"],
                    "--submitted-file", p["submitted"],
                    "--svg", svg_out,
                    "--png", png_out,
                    "--html", html_out,
                    "--scale", "1.0",
                    "--date", "2026-12-14",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(svg_out))
            self.assertTrue(os.path.exists(html_out))
            self.assertIn("Wrote SVG:", out.getvalue())
            if os.path.exists(png_out):
                self.assertGreater(os.path.getsize(png_out), 1000)

    def test_timeline_stats_and_svg_rendering(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            stats = gi.load_migration_data(
                pr_status_file=p["pr_status"],
                current_file=p["current"],
                export_file=p["export"],
                extend_file=p["extend"],
                submitted_file=p["submitted"],
            )

        tl = stats["timeline"]
        self.assertEqual(tl["merge_start"], "2026-11-10")
        self.assertEqual(tl["merge_end"], "2026-11-15")
        self.assertEqual(tl["active_merge_days"], 3)
        self.assertEqual(len(tl["series"]), 6)
        self.assertEqual(tl["series"][-1]["cum_total"], 4)
        self.assertEqual(tl["series"][-1]["cum_direct"], 2)
        self.assertEqual(tl["series"][-1]["cum_followup"], 2)
        self.assertEqual(tl["series"][-1]["cum_unique_lines"], 450)

        # Human contributors exclude mergify[bot] and include open follow-up authors
        self.assertEqual([c["login"] for c in tl["contributors"]], ["alice", "bob", "carol"])
        self.assertEqual(tl["contributors"][0]["direct_prs"], 1)
        self.assertEqual(tl["contributors"][0]["followup_prs"], 1)
        self.assertEqual(tl["contributors"][0]["review_contrib_prs"], 0)
        self.assertEqual(tl["contributors"][2]["review_contrib_prs"], 1)
        self.assertEqual(tl["all_handles"], ["alice", "bob", "carol"])
        self.assertEqual([b["login"] for b in tl["bot_contributors"]], ["mergify[bot]"])
        self.assertEqual(tl["open_followup_authors"], ["carol"])
        self.assertEqual([o["org"] for o in tl["orgs"]], ["org1", "org4"])

        svg = gi.render_timeline_svg(stats, date_str="2026-12-14")
        root = ET.fromstring(svg)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertIn("@alice", svg)
        self.assertIn("@bob", svg)
        self.assertIn("@carol", svg)
        self.assertIn("mergify[bot]", svg)
        self.assertIn("org1: 3", svg)
        self.assertIn("450 lines", svg)
        self.assertIn(
            'href="https://discourse.openrobotics.org/t/ros-wiki-content-migration-effort/59926"',
            svg,
        )
        self.assertIn('href="https://github.com/tfoote/wiki_migration"', svg)

    def test_timeline_empty_and_single_day_edge_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Zero merged PRs
            empty_json = os.path.join(tmp, "empty.json")
            with open(empty_json, "w", encoding="utf-8") as f:
                json.dump([{"package": "a", "kind": "main", "repo": "o/r", "state": "OPEN"}], f)
            stats_empty = gi.load_migration_data(
                pr_status_file=empty_json,
                current_file=None,
                export_file=None,
                extend_file=None,
                submitted_file=None,
            )
            svg_empty = gi.render_timeline_svg(stats_empty, date_str="2026-12-14")
            ET.fromstring(svg_empty)
            self.assertIn("No dated merge events", svg_empty)

            # Single merge day
            one_json = os.path.join(tmp, "one.json")
            with open(one_json, "w", encoding="utf-8") as f:
                json.dump([{
                    "package": "a",
                    "kind": "main",
                    "repo": "o/r",
                    "state": "MERGED",
                    "original_state": "MERGED",
                    "additions": 42,
                    "closed_at": "2026-12-01T10:00:00Z",
                    "merged_by": "maint",
                }], f)
            stats_one = gi.load_migration_data(
                pr_status_file=one_json,
                current_file=None,
                export_file=None,
                extend_file=None,
                submitted_file=None,
            )
            svg_one = gi.render_timeline_svg(stats_one, date_str="2026-12-14")
            ET.fromstring(svg_one)
            self.assertIn("@maint", svg_one)

    def test_cli_view_timeline_and_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write_fixture(tmp)
            # --view timeline
            tl_svg = os.path.join(tmp, "tl.svg")
            tl_html = os.path.join(tmp, "tl.html")
            with patch("sys.stdout", new_callable=io.StringIO):
                rc = gi.main([
                    "--view", "timeline",
                    "--pr-status", p["pr_status"],
                    "--current-file", p["current"],
                    "--export-file", p["export"],
                    "--extend-file", p["extend"],
                    "--submitted-file", p["submitted"],
                    "--svg", tl_svg,
                    "--no-png",
                    "--html", tl_html,
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(tl_svg))
            self.assertTrue(os.path.exists(tl_html))
            with open(tl_svg, encoding="utf-8") as f_tl:
                self.assertIn("@alice", f_tl.read())

            # --view timeline also accepts --timeline-svg / --timeline-html / --timeline-title
            tl_svg2 = os.path.join(tmp, "tl2.svg")
            tl_html2 = os.path.join(tmp, "tl2.html")
            with patch("sys.stdout", new_callable=io.StringIO):
                rc = gi.main([
                    "--view", "timeline",
                    "--pr-status", p["pr_status"],
                    "--current-file", p["current"],
                    "--export-file", p["export"],
                    "--extend-file", p["extend"],
                    "--submitted-file", p["submitted"],
                    "--timeline-svg", tl_svg2,
                    "--no-png",
                    "--timeline-html", tl_html2,
                    "--timeline-title", "Custom Timeline",
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(tl_svg2))
            self.assertTrue(os.path.exists(tl_html2))
            with open(tl_svg2, encoding="utf-8") as f_tl2:
                self.assertIn("Custom Timeline", f_tl2.read())

            # --view both derives timeline paths automatically
            both_svg = os.path.join(tmp, "infog.svg")
            both_html = os.path.join(tmp, "infog.html")
            with patch("sys.stdout", new_callable=io.StringIO):
                rc = gi.main([
                    "--view", "both",
                    "--pr-status", p["pr_status"],
                    "--current-file", p["current"],
                    "--export-file", p["export"],
                    "--extend-file", p["extend"],
                    "--submitted-file", p["submitted"],
                    "--svg", both_svg,
                    "--no-png",
                    "--html", both_html,
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(both_svg))
            self.assertTrue(os.path.exists(os.path.join(tmp, "infog_timeline.svg")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "infog_timeline.html")))

    def test_timeline_tracks_all_contributors_reviewers_and_followup_handles(self):
        with tempfile.TemporaryDirectory() as tmp:
            pr_rows = [
                # Direct merge by alice (who also reviewed -> must not double count!)
                # plus extra commit contributor helper_a and reviewer rev_a and commenter cmt_only
                {
                    "package": "pkg1",
                    "kind": "main",
                    "repo": "org1/repo1",
                    "state": "MERGED",
                    "original_state": "MERGED",
                    "author": "tfoote",
                    "merged_by": "alice",
                    "contributors": ["tfoote", "helper_a"],
                    "reviewers": ["alice", "rev_a"],
                    "commenters": ["cmt_only"],
                    "additions": 100,
                    "changed_files": 1,
                    "created_at": "2026-11-01T10:00:00Z",
                    "closed_at": "2026-11-10T10:00:00Z",
                },
                # Bot-merged PR approved/reviewed by bot_pr_reviewer
                {
                    "package": "pkg2",
                    "kind": "main",
                    "repo": "org1/repo1",
                    "state": "MERGED",
                    "original_state": "MERGED",
                    "author": "tfoote",
                    "merged_by": "mergify[bot]",
                    "contributors": ["tfoote"],
                    "reviewers": ["bot_pr_reviewer"],
                    "additions": 50,
                    "changed_files": 1,
                    "created_at": "2026-11-01T10:00:00Z",
                    "closed_at": "2026-11-11T10:00:00Z",
                },
                # Open PR reviewed by open_reviewer (and same user with different casing on another role)
                {
                    "package": "pkg3",
                    "kind": "main",
                    "repo": "org2/repo2",
                    "state": "OPEN",
                    "original_state": "OPEN",
                    "author": "tfoote",
                    "contributors": ["tfoote"],
                    "reviewers": ["OpenReviewer"],
                    "additions": 75,
                    "changed_files": 1,
                    "created_at": "2026-11-02T10:00:00Z",
                },
                # Closed PR merged via follow-up with distinct author, merger, coauthor, reviewer,
                # commenter, and backport reviewer
                {
                    "package": "pkg4",
                    "kind": "main",
                    "repo": "org3/repo3",
                    "state": "MERGED",
                    "original_state": "CLOSED",
                    "author": "tfoote",
                    "contributors": ["tfoote"],
                    "commenters": ["openreviewer"],  # case-insensitive match with OpenReviewer
                    "additions": 120,
                    "changed_files": 1,
                    "created_at": "2026-11-02T10:00:00Z",
                    "closed_at": "2026-11-12T10:00:00Z",
                    "follow_ups": [
                        {
                            "url": "https://github.com/org3/repo3/pull/99",
                            "state": "MERGED",
                            "author": "fu_author",
                            "merged_by": "fu_merger",
                            "contributors": ["fu_author", "fu_coauthor"],
                            "reviewers": ["fu_reviewer"],
                            "commenters": ["fu_cmt_only"],
                            "closed_at": "2026-11-12T12:00:00Z",
                            "backports": [
                                {
                                    "url": "https://github.com/org3/repo3/pull/100",
                                    "number": 100,
                                    "state": "MERGED",
                                    "author": "mergify[bot]",
                                    "merged_by": "mergify[bot]",
                                    "reviewers": ["bp_reviewer"],
                                }
                            ],
                        }
                    ],
                },
            ]
            pr_path = os.path.join(tmp, "pr_status.json")
            with open(pr_path, "w", encoding="utf-8") as f:
                json.dump(pr_rows, f)

            stats = gi.load_migration_data(
                pr_status_file=pr_path,
                current_file=None,
                export_file=None,
                extend_file=None,
                submitted_file=None,
            )

        tl = stats["timeline"]
        by_login = {c["login"]: c for c in tl["contributors"]}
        # PR submitter tfoote is NOT erroneously credited for simply opening submitted PRs
        self.assertNotIn("tfoote", by_login)
        # alice both reviewed and merged pkg1 -> 1 direct_prs, 0 review_contrib_prs, 1 reviews_given
        self.assertEqual(by_login["alice"]["direct_prs"], 1)
        self.assertEqual(by_login["alice"]["review_contrib_prs"], 0)
        self.assertEqual(by_login["alice"]["reviews_given"], 1)
        # Every contributor/reviewer from PRs, bot-merged PRs, open PRs, follow-ups, and backports is tracked
        for expected in (
            "alice",
            "helper_a",
            "rev_a",
            "bot_pr_reviewer",
            "OpenReviewer",
            "fu_author",
            "fu_merger",
            "fu_coauthor",
            "fu_reviewer",
            "bp_reviewer",
        ):
            self.assertIn(expected, by_login, f"Missing contributor/reviewer {expected}")

        # Case-insensitive dedup kept OpenReviewer once and did not duplicate into commenters-only
        self.assertEqual([c["login"] for c in tl["commenters"]], ["cmt_only", "fu_cmt_only"])
        self.assertEqual(
            tl["all_handles"],
            sorted(
                [
                    "alice",
                    "bot_pr_reviewer",
                    "bp_reviewer",
                    "cmt_only",
                    "fu_author",
                    "fu_cmt_only",
                    "fu_coauthor",
                    "fu_merger",
                    "fu_reviewer",
                    "helper_a",
                    "OpenReviewer",
                    "rev_a",
                ],
                key=str.lower,
            ),
        )
        # Timeline curve still counts 3 merged PRs (not inflated by extra reviewers/contributors)
        self.assertEqual(tl["series"][-1]["cum_total"], 3)

        svg = gi.render_timeline_svg(stats, date_str="2026-12-17")
        ET.fromstring(svg)
        for handle in tl["all_handles"]:
            self.assertIn(f"@{handle}", svg, f"Handle @{handle} missing from SVG")
        self.assertIn("Review / contrib", svg)
        self.assertIn("mergify[bot]", svg)

    def test_timeline_never_truncates_large_handle_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 105 distinct human handles across mergers, reviewers, and commenters
            pr_rows = []
            for i in range(95):
                pr_rows.append({
                    "package": f"pkg_{i}",
                    "kind": "main",
                    "repo": f"org{i % 5}/repo{i % 10}",
                    "state": "MERGED",
                    "original_state": "MERGED",
                    "author": "tfoote",
                    "merged_by": f"user_{i:03d}",
                    "reviewers": [f"rev_{i:03d}"] if i < 10 else [],
                    "commenters": [f"cmt_{i:03d}"] if i < 5 else [],
                    "additions": 20,
                    "changed_files": 1,
                    "created_at": "2026-11-01T10:00:00Z",
                    "closed_at": "2026-11-15T10:00:00Z",
                })
            pr_path = os.path.join(tmp, "pr_status.json")
            with open(pr_path, "w", encoding="utf-8") as f:
                json.dump(pr_rows, f)
            stats = gi.load_migration_data(
                pr_status_file=pr_path,
                current_file=None,
                export_file=None,
                extend_file=None,
                submitted_file=None,
            )

        tl = stats["timeline"]
        self.assertEqual(len(tl["all_handles"]), 110)
        svg = gi.render_timeline_svg(stats, date_str="2026-12-17")
        root = ET.fromstring(svg)
        # Canvas grew cleanly to fit all 110 handles without truncation
        self.assertGreater(int(root.attrib["height"]), gi.CANVAS_H)
        for handle in tl["all_handles"]:
            self.assertIn(f"@{handle}", svg, f"Truncated handle @{handle}")


if __name__ == "__main__":
    unittest.main()
