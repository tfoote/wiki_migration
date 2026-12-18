import io
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import check_pr_status as cps

cps.MERGEABLE_RETRY_DELAY = 0

PRS = {
    "ros/angles/pulls/50": {"state": "closed", "merged_at": "2026-10-20T10:00:00Z",
                            "merged_by": {"login": "maint"}, "comments": 1,
                            "additions": 120, "deletions": 0, "changed_files": 3,
                            "review_comments": 0, "base": {"ref": "noetic-devel"},
                            "created_at": "2026-10-14T10:00:00Z",
                            "updated_at": "2026-10-20T10:00:00Z"},
    "ros/bond_core/pulls/118": {"state": "open", "draft": False, "comments": 2,
                                "additions": 40, "deletions": 2, "changed_files": 1,
                                "review_comments": 3, "base": {"ref": "noetic-devel"},
                                "created_at": "2026-10-21T10:00:00Z",
                                "updated_at": "2026-10-25T10:00:00Z"},
    "ros/bond_core/pulls/119": {"state": "closed", "merged_at": None,
                                "closed_at": "2026-10-22T10:00:00Z", "comments": 0,
                                "review_comments": 0, "base": {"ref": "ros2"},
                                "created_at": "2026-10-21T10:00:00Z",
                                "updated_at": "2026-10-22T10:00:00Z"},
}
REVIEWS = {
    "ros/bond_core/pulls/118": [
        {"state": "COMMENTED", "user": {"login": "a"}},
        {"state": "CHANGES_REQUESTED", "user": {"login": "b"}},
    ],
}

COMMITS = {}
COMMENTS = {}
TIMELINES = {}


def fake_api(url, method="GET", data=None, token=None, accept_statuses=None):
    path = url.replace("https://api.github.com/repos/", "")
    if "/reviews?" in path:
        return REVIEWS.get(path.split("/reviews")[0], [])
    if "/commits?" in path:
        return COMMITS.get(path.split("/commits")[0], [])
    if "/comments?" in path:
        return COMMENTS.get(path.split("/comments")[0], [])
    if "/timeline?" in path:
        return TIMELINES.get(path.split("/timeline")[0], [])
    if path == "ros/missing/pulls/1":
        import urllib.error
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    return PRS[path]


SUBMITTED = {
    "angles": {"pr_url": "https://github.com/ros/angles/pull/50",
               "source_queue": "export_pages.yaml"},
    "bond": {"pr_url": "https://github.com/ros/bond_core/pull/118",
             "default_branch_pr_url": "https://github.com/ros/bond_core/pull/119"},
    "gone": {"pr_url": "https://github.com/ros/missing/pull/1"},
}


def row(state="OPEN", review="", merge="clean", **kw):
    r = {"state": state, "review": review, "mergeable_state": merge}
    r.update(kw)
    return r


class TestNextStep(unittest.TestCase):
    def test_classification(self):
        cases = [
            (row(review="APPROVED", merge="clean"), "READY"),
            (row(review="APPROVED", merge="unstable"), "READY"),
            (row(review="APPROVED", merge="unknown"), "READY"),
            (row(review="APPROVED", merge="behind"), "BEHIND"),
            (row(review="APPROVED", merge="blocked"), "BLOCKED"),
            (row(review="APPROVED", merge="dirty"), "CONFLICT"),
            (row(review="", merge="clean"), "REVIEW"),
            (row(review="COMMENTED", merge="blocked"), "REVIEW"),
            (row(review="", merge="dirty"), "CONFLICT"),
            (row(review="CHANGES_REQUESTED", merge="dirty"), "CHANGES"),
            (row(state="DRAFT", review="APPROVED"), "DRAFT"),
            (row(state="OPEN", original_state="CLOSED"), "FOLLOWUP"),
            (row(state="MERGED", review="APPROVED"), ""),
            (row(state="CLOSED"), ""),
        ]
        for r, expected in cases:
            self.assertEqual(cps.next_step(r), expected, r)

    def test_summary_groups_ready_and_review(self):
        base = {"comments": 0, "additions": 1, "deletions": 0, "changed_files": 1,
                "created_at": "2026-10-01T00:00:00Z", "updated_at": "2026-10-02T00:00:00Z",
                "closed_at": "", "kind": "main", "base": "main", "number": 1, "repo": "o/r"}
        rows = [
            dict(base, package="ready_pkg", url="https://github.com/o/r/pull/1", state="OPEN",
                 review="APPROVED", mergeable_state="unstable", next="READY"),
            dict(base, package="review_pkg", url="https://github.com/o/r/pull/2", state="OPEN",
                 review="", mergeable_state="clean", next="REVIEW",
                 requested_reviewers=["maint"]),
        ]
        out = io.StringIO()
        cps.print_summary(rows, {"ready_pkg": {}, "review_pkg": {}}, out)
        text = out.getvalue()
        self.assertIn("Ready to merge:     1", text)
        self.assertIn("Needs review:       1", text)
        self.assertIn("Ready to merge (approved and mergeable):\n  ready_pkg: "
                      "https://github.com/o/r/pull/1", text)
        self.assertIn("some checks failing", text)
        self.assertIn("Needs review (no approving review yet):\n  review_pkg:", text)
        self.assertIn("requested: maint", text)

    def test_mergeability_refetched_when_not_computed(self):
        calls = []
        responses = [{"state": "open", "mergeable": None, "mergeable_state": "unknown"},
                     {"state": "open", "mergeable": True, "mergeable_state": "clean"}]

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            calls.append(url)
            if url.endswith("/reviews?per_page=100"):
                return [{"state": "APPROVED", "user": {"login": "m"}}]
            if "/timeline?" in url:
                return []
            return responses.pop(0)

        with patch("check_pr_status.github_api_request", side_effect=api), \
             patch("check_pr_status.MERGEABLE_RETRY_DELAY", 0.01), \
             patch("check_pr_status.time.sleep"):
            r = cps.fetch_pr_status("https://github.com/o/r/pull/5")
        self.assertEqual(r["mergeable_state"], "clean")
        self.assertEqual(r["next"], "READY")
        self.assertEqual(len([c for c in calls if c.endswith("/pulls/5")]), 2)


class TestCheckPrStatus(unittest.TestCase):
    def test_parse_pr_url(self):
        self.assertEqual(cps.parse_pr_url("https://github.com/ros/angles/pull/50"),
                         ("ros", "angles", 50))
        with self.assertRaises(ValueError):
            cps.parse_pr_url("https://example.com/x")

    def test_review_state_latest_per_reviewer(self):
        self.assertEqual(cps.latest_review_state([
            {"state": "CHANGES_REQUESTED", "user": {"login": "a"}},
            {"state": "APPROVED", "user": {"login": "a"}},
        ]), "APPROVED")
        self.assertEqual(cps.latest_review_state([]), "")

    def test_collect_states(self):
        with patch("check_pr_status.github_api_request", side_effect=fake_api):
            rows = cps.collect(SUBMITTED)
        states = {(r["package"], r["kind"]): r["state"] for r in rows}
        self.assertEqual(states, {
            ("angles", "main"): "MERGED",
            ("bond", "main"): "OPEN",
            ("bond", "default-branch"): "CLOSED",
            ("gone", "main"): "ERROR",
        })
        bond = [r for r in rows if r["package"] == "bond" and r["kind"] == "main"][0]
        self.assertEqual(bond["review"], "CHANGES_REQUESTED")
        self.assertEqual(bond["reviewers"], ["a", "b"])
        self.assertEqual(bond["approvers"], [])
        self.assertEqual(bond["comments"], 5)

    def test_listing_and_summary_output(self):
        with patch("check_pr_status.github_api_request", side_effect=fake_api):
            rows = cps.collect(SUBMITTED)
        out = io.StringIO()
        cps.print_listing(rows, out)
        cps.print_summary(rows, SUBMITTED, out)
        text = out.getvalue()
        self.assertIn("ros/angles#50", text)
        self.assertIn("bond (default)", text)
        self.assertIn("changes requested", text)
        self.assertIn("Merged:", text)
        self.assertIn("Packages with a merged PR:          1", text)
        self.assertIn("Changes requested (a reviewer requested changes):", text)
        self.assertIn("Next steps for open PRs:", text)
        self.assertIn("CHANGES", text)  # Next column
        self.assertIn("Could not check:", text)
        self.assertIn("(1 could not be checked)", text)
        # lines changed: per PR in the listing, totals by state in the summary
        self.assertIn("+120/-0", text)
        self.assertIn("+40/-2", text)
        self.assertIn("Lines changed:", text)
        self.assertIn("All PRs:            +160/-2 in 4 file(s)", text)
        self.assertIn("Merged:             +120/-0 in 3 file(s)", text)
        self.assertIn("Open/draft:         +40/-2 in 1 file(s)", text)
        self.assertIn("Closed:             +0/-0 in 0 file(s)", text)
        self.assertIn("Maintainers & contributors (3):", text)
        self.assertIn("@maint (1)", text)
        self.assertIn("@a (1), @b (1)", text)
        self.assertIn("All handles:", text)

    def test_main_does_not_modify_submitted_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "submitted.yaml")
            with open(path, "w") as f:
                yaml.dump(SUBMITTED, f)
            before = open(path).read()
            with patch("check_pr_status.github_api_request", side_effect=fake_api), \
                 patch("sys.stdout", new_callable=io.StringIO) as out, \
                 patch("sys.stderr", new_callable=io.StringIO):
                cps.main(["--submitted-file", path])
            self.assertIn("Summary", out.getvalue())
            self.assertEqual(open(path).read(), before)


class TestFollowUpDetection(unittest.TestCase):
    def test_extract_pr_refs_from_text(self):
        text = (
            "Replaced by https://github.com/ros/angles/pull/51. "
            "Also see [#51](https://github.com/ros/angles/pull/51), #52, "
            "and other-org/other_repo#99.\n"
            "Not PRs: https://github.com/ros/angles/issues/77, "
            "https://github.com/ros/angles/blob/main/README.md#123, "
            "https://github.com/ros/angles/tree/ros2/pkg#pkg, "
            "C#12, &#123;, `#88`, ```\n#89\n```, <!-- #90 -->\n"
            "> Quoted #91\n"
        )
        refs = cps.extract_pr_refs_from_text(text, "ros", "angles")
        self.assertEqual(
            refs,
            [
                ("ros", "angles", 51),
                ("other-org", "other_repo", 99),
                ("ros", "angles", 52),
            ],
        )

    def test_cross_reference_and_backport_collapsing(self):
        submitted = {
            "cv_bridge": {
                "pr_url": "https://github.com/ros-perception/vision_opencv/pull/576",
                "default_branch_pr_url": "https://github.com/ros-perception/vision_opencv/pull/577",
            }
        }
        prs = {
            "ros-perception/vision_opencv/pulls/576": {
                "state": "closed",
                "merged_at": "2026-11-20T10:00:00Z",
                "created_at": "2026-11-10T10:00:00Z",
                "updated_at": "2026-11-20T10:00:00Z",
                "base": {"ref": "noetic"},
            },
            "ros-perception/vision_opencv/pulls/577": {
                "state": "closed",
                "merged_at": None,
                "closed_at": "2026-11-26T22:00:00Z",
                "created_at": "2026-11-10T10:01:00Z",
                "updated_at": "2026-11-26T22:00:00Z",
                "base": {"ref": "rolling"},
            },
            "ros-perception/vision_opencv/pulls/593": {
                "html_url": "https://github.com/ros-perception/vision_opencv/pull/593",
                "state": "closed",
                "merged_at": "2026-11-26T22:05:00Z",
                "user": {"login": "ahcorde"},
                "merged_by": {"login": "mjcarroll"},
                "comments": 1,
            },
            "ros-perception/vision_opencv/pulls/659": {
                "html_url": "https://github.com/ros-perception/vision_opencv/pull/659",
                "state": "closed",
                "merged_at": "2026-11-26T22:20:00Z",
                "user": {"login": "mergify[bot]", "type": "Bot"},
                "merged_by": {"login": "mergify[bot]", "type": "Bot"},
            },
        }
        fu_reviews = {
            "ros-perception/vision_opencv/pulls/593": [
                {"state": "APPROVED", "user": {"login": "mjcarroll"}},
                {"state": "COMMENTED", "user": {"login": "sloretz"}},
                {"state": "COMMENTED", "user": {"login": "ahcorde"}},  # author reply ignored
            ],
            "ros-perception/vision_opencv/pulls/659": [
                {"state": "APPROVED", "user": {"login": "bp_reviewer"}},
            ],
        }
        fu_commits = {
            "ros-perception/vision_opencv/pulls/593": [
                {
                    "author": {"login": "ahcorde", "type": "User"},
                    "committer": {"login": "web-flow", "type": "User"},
                    "commit": {
                        "message": "Docs\n\nCo-authored-by: Helper <1234+coauthor_dev@users.noreply.github.com>"
                    },
                },
            ],
        }
        fu_comments = {
            "ros-perception/vision_opencv/issues/593": [
                {"user": {"login": "doc_commenter", "type": "User"}, "body": "Nice!"},
                {"user": {"login": "mergify[bot]", "type": "Bot"}, "body": "Backport queued"},
            ],
        }
        timelines = {
            "ros-perception/vision_opencv/issues/577": [
                # Issue cross-reference (not a PR) -> must be ignored
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/tfoote/wiki_migration/issues/1",
                            "state": "open",
                            "title": "Some issue",
                        }
                    },
                },
                # Known sibling PR -> must be ignored
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/ros-perception/vision_opencv/pull/576",
                            "state": "closed",
                            "title": "Sibling PR",
                            "pull_request": {
                                "html_url": "https://github.com/ros-perception/vision_opencv/pull/576",
                                "merged_at": "2026-11-20T10:00:00Z",
                            },
                        }
                    },
                },
                # Real follow-up PR
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/ros-perception/vision_opencv/pull/593",
                            "state": "closed",
                            "title": "Migrate and improve cv_bridge docs",
                            "user": {"login": "ahcorde"},
                            "created_at": "2026-11-25T10:00:00Z",
                            "closed_at": "2026-11-26T22:05:00Z",
                            "pull_request": {
                                "html_url": "https://github.com/ros-perception/vision_opencv/pull/593",
                                "merged_at": "2026-11-26T22:05:00Z",
                            },
                        }
                    },
                },
                # Mergify backports of #593 (2 merged, 1 closed)
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/ros-perception/vision_opencv/pull/659",
                            "state": "closed",
                            "title": "Migrate and improve cv_bridge docs (backport #593)",
                            "user": {"login": "mergify[bot]", "type": "Bot"},
                            "pull_request": {
                                "html_url": "https://github.com/ros-perception/vision_opencv/pull/659",
                                "merged_at": "2026-11-26T22:20:00Z",
                            },
                        }
                    },
                },
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/ros-perception/vision_opencv/pull/660",
                            "state": "closed",
                            "title": "Migrate and improve cv_bridge docs (backport #593)",
                            "user": {"login": "mergify[bot]", "type": "Bot"},
                            "pull_request": {
                                "html_url": "https://github.com/ros-perception/vision_opencv/pull/660",
                                "merged_at": "2026-11-26T22:21:00Z",
                            },
                        }
                    },
                },
                {
                    "event": "cross-referenced",
                    "source": {
                        "issue": {
                            "html_url": "https://github.com/ros-perception/vision_opencv/pull/661",
                            "state": "closed",
                            "title": "Migrate and improve cv_bridge docs (backport #593)",
                            "user": {"login": "mergify[bot]", "type": "Bot"},
                            "closed_at": "2026-11-26T22:22:00Z",
                            "pull_request": {
                                "html_url": "https://github.com/ros-perception/vision_opencv/pull/661",
                                "merged_at": None,
                            },
                        }
                    },
                },
                # Human comment mentioning the same PR -> deduplicated with via=['cross-reference', 'comment']
                {
                    "event": "commented",
                    "user": {"login": "ahcorde", "type": "User"},
                    "body": "Closing in favour of https://github.com/ros-perception/vision_opencv/pull/593",
                },
                # Bot comment mentioning #999 -> must be ignored
                {
                    "event": "commented",
                    "user": {"login": "mergify[bot]", "type": "Bot"},
                    "body": "See #999",
                },
            ]
        }
        calls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            import urllib.error

            calls.append(url)
            path = url.replace("https://api.github.com/repos/", "")
            if "/reviews?" in path:
                return fu_reviews.get(path.split("/reviews")[0], [])
            if "/commits?" in path:
                return fu_commits.get(path.split("/commits")[0], [])
            if "/comments?" in path:
                return fu_comments.get(path.split("/comments")[0], [])
            if "/timeline?" in path:
                return timelines.get(path.split("/timeline")[0], [])
            if path not in prs:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return prs[path]

        with patch("check_pr_status.github_api_request", side_effect=api):
            rows = cps.collect(submitted)

        # Timeline should NOT be queried for the already-merged PR #576
        self.assertFalse(any("576/timeline" in c for c in calls))
        # Bot comment #999 should NOT trigger a PR fetch
        self.assertFalse(any("pulls/999" in c for c in calls))

        default_row = [r for r in rows if r["kind"] == "default-branch"][0]
        self.assertEqual(default_row["state"], "MERGED")
        self.assertEqual(default_row["original_state"], "CLOSED")
        self.assertEqual(default_row["next"], "")
        self.assertEqual(default_row["commenters"], ["ahcorde"])
        self.assertEqual(len(default_row["follow_ups"]), 1)
        fu = default_row["follow_ups"][0]
        self.assertEqual(fu["number"], 593)
        self.assertEqual(fu["state"], "MERGED")
        self.assertEqual(fu["via"], ["cross-reference", "comment"])
        self.assertEqual(fu["author"], "ahcorde")
        self.assertEqual(fu["merged_by"], "mjcarroll")
        self.assertEqual(fu["contributors"], ["ahcorde", "coauthor_dev"])
        self.assertEqual(fu["reviewers"], ["mjcarroll", "sloretz"])
        self.assertEqual(fu["approvers"], ["mjcarroll"])
        self.assertEqual(fu["commenters"], ["doc_commenter"])
        self.assertEqual([b["number"] for b in fu["backports"]], [659, 660, 661])
        self.assertEqual(fu["backports"][0]["reviewers"], ["bp_reviewer"])
        # Display cell counts only non-closed backports (+2 bp)
        self.assertEqual(cps.format_follow_up_cell(default_row), "#593 (merged) (+2 bp)")

    def test_outbound_comment_and_review_refs_and_caching(self):
        import urllib.error

        submitted = {
            "mapviz": {
                "pr_url": "https://github.com/swri-robotics/mapviz/pull/1035",
                "default_branch_pr_url": "https://github.com/swri-robotics/mapviz/pull/1036",
            },
            "angles": {
                "pr_url": "https://github.com/ros/angles/pull/50",
            },
            "wontfix": {
                "pr_url": "https://github.com/org/repo/pull/10",
            },
        }
        prs = {
            "swri-robotics/mapviz/pulls/1035": {
                "state": "closed",
                "closed_at": "2026-12-13T05:00:00Z",
                "created_at": "2026-11-10T10:00:00Z",
                "updated_at": "2026-12-13T05:00:00Z",
                "base": {"ref": "noetic-devel"},
            },
            "swri-robotics/mapviz/pulls/1036": {
                "state": "closed",
                "closed_at": "2026-12-13T05:00:00Z",
                "created_at": "2026-11-10T10:01:00Z",
                "updated_at": "2026-12-13T05:00:00Z",
                "base": {"ref": "ros2-devel"},
            },
            "swri-robotics/mapviz/pulls/1080": {
                "html_url": "https://github.com/swri-robotics/mapviz/pull/1080",
                "state": "closed",
                "merged_at": "2026-12-13T04:36:00Z",
                "created_at": "2026-12-12T10:00:00Z",
                "title": "Fixing and adding documentation",
                "user": {"login": "danthony06"},
            },
            # Ancient PR merged long before #1035 -> should be filtered out
            "swri-robotics/mapviz/pulls/12": {
                "html_url": "https://github.com/swri-robotics/mapviz/pull/12",
                "state": "closed",
                "merged_at": "2020-01-01T00:00:00Z",
                "created_at": "2019-12-01T00:00:00Z",
                "title": "Old PR",
                "user": {"login": "old"},
            },
            "ros/angles/pulls/50": {
                "state": "closed",
                "closed_at": "2026-11-05T10:00:00Z",
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-11-05T10:00:00Z",
                "base": {"ref": "noetic-devel"},
            },
            "ros/angles/pulls/51": {
                "html_url": "https://github.com/ros/angles/pull/51",
                "state": "open",
                "draft": False,
                "created_at": "2026-11-01T10:00:00Z",
                "title": "Update README.md",
                "user": {"login": "DLu"},
            },
            "org/repo/pulls/10": {
                "state": "closed",
                "closed_at": "2026-11-05T10:00:00Z",
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-11-05T10:00:00Z",
                "base": {"ref": "main"},
            },
        }
        timelines = {
            "swri-robotics/mapviz/issues/1035": [
                {
                    "event": "commented",
                    "user": {"login": "danthony06", "type": "User"},
                    "body": "Fixed via https://github.com/swri-robotics/mapviz/pull/1080. (Also #12 and #999)",
                }
            ],
            "swri-robotics/mapviz/issues/1036": [
                {
                    "event": "commented",
                    "user": {"login": "danthony06", "type": "User"},
                    "body": "Fixed via https://github.com/swri-robotics/mapviz/pull/1080.",
                }
            ],
            "ros/angles/issues/50": [],
            "org/repo/issues/10": [
                {
                    "event": "commented",
                    "user": {"login": "maint", "type": "User"},
                    "body": "Closing as won't fix.",
                }
            ],
        }
        reviews = {
            # Reference in a review body (instead of an issue comment)
            "ros/angles/pulls/50": [
                {"state": "COMMENTED", "user": {"login": "tfoote"}, "body": "Closing in favor of #51"}
            ]
        }
        calls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            calls.append(url)
            path = url.replace("https://api.github.com/repos/", "")
            if "/reviews?" in path:
                return reviews.get(path.split("/reviews")[0], [])
            if "/commits?" in path:
                return []
            if "/comments?" in path:
                return []
            if "/timeline?" in path:
                return timelines.get(path.split("/timeline")[0], [])
            if path not in prs:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return prs[path]

        with patch("check_pr_status.github_api_request", side_effect=api):
            rows = cps.collect(submitted)

        # #1080 referenced by both #1035 and #1036 should be fetched only once via pr_cache/participant_cache
        self.assertEqual(len([c for c in calls if c.endswith("/pulls/1080")]), 1)
        self.assertEqual(len([c for c in calls if "/pulls/1080/reviews" in c]), 1)
        self.assertEqual(len([c for c in calls if "/pulls/1080/commits" in c]), 1)

        mapviz_main = [r for r in rows if r["package"] == "mapviz" and r["kind"] == "main"][0]
        self.assertEqual(mapviz_main["state"], "MERGED")
        self.assertEqual(mapviz_main["original_state"], "CLOSED")
        self.assertEqual([fu["number"] for fu in mapviz_main["follow_ups"]], [1080])
        self.assertEqual(mapviz_main["follow_ups"][0]["state"], "MERGED")

        angles = [r for r in rows if r["package"] == "angles"][0]
        self.assertEqual(angles["state"], "OPEN")
        self.assertEqual(angles["original_state"], "CLOSED")
        self.assertEqual(angles["next"], "FOLLOWUP")
        self.assertEqual([fu["number"] for fu in angles["follow_ups"]], [51])
        self.assertEqual(angles["follow_ups"][0]["state"], "OPEN")

        wontfix = [r for r in rows if r["package"] == "wontfix"][0]
        self.assertEqual(wontfix["state"], "CLOSED")
        self.assertEqual(wontfix["original_state"], "CLOSED")

        out = io.StringIO()
        cps.print_listing(rows, out)
        cps.print_summary(rows, submitted, out)
        text = out.getvalue()

        self.assertIn("#1080 (merged)", text)
        self.assertIn("#51 (open)", text)
        self.assertIn("FOLLOWUP", text)
        self.assertIn("Merged:             2 (50%)", text)
        self.assertIn("Open:               1 (25%)", text)
        self.assertIn("Closed:             1 (25%)", text)
        self.assertIn("Via follow-up PR: 2", text)
        self.assertIn("Via follow-up PR: 1", text)
        self.assertIn("Packages with a merged PR:          1 (0 direct, 1 via follow-up PR)", text)
        self.assertIn("Packages with all PRs closed (won't fix): 1: wontfix", text)
        self.assertIn("Merged via follow-up PR (2):", text)
        self.assertIn("Open follow-up:     1", text)
        self.assertIn("Open follow-up (original PR closed; follow-up PR is open):", text)
        self.assertIn("-> https://github.com/ros/angles/pull/51 [OPEN]", text)
        self.assertIn("(follow-up: https://github.com/ros/angles/pull/51)", text)

    def test_only_closed_prs_query_timeline(self):
        calls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            calls.append(url)
            return fake_api(url, method, data, token, accept_statuses)

        with patch("check_pr_status.github_api_request", side_effect=api):
            cps.collect(SUBMITTED)
        timeline_calls = [c for c in calls if "/timeline" in c]
        # angles#50 is MERGED, bond#118 is OPEN, bond#119 is CLOSED -> only #119 queries timeline
        self.assertEqual(
            timeline_calls,
            ["https://api.github.com/repos/ros/bond_core/issues/119/timeline?per_page=100"],
        )

    def test_closed_follow_up_keeps_pr_closed(self):
        submitted = {"pkg": {"pr_url": "https://github.com/o/r/pull/10"}}
        prs = {
            "o/r/pulls/10": {
                "state": "closed",
                "merged_at": None,
                "closed_at": "2026-11-05T10:00:00Z",
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-11-05T10:00:00Z",
                "base": {"ref": "main"},
            }
        }
        timeline = [
            {
                "event": "cross-referenced",
                "source": {
                    "issue": {
                        "html_url": "https://github.com/o/r/pull/11",
                        "state": "closed",
                        "closed_at": "2026-11-06T10:00:00Z",
                        "title": "Abandoned follow-up",
                        "pull_request": {
                            "html_url": "https://github.com/o/r/pull/11",
                            "merged_at": None,
                        },
                    }
                },
            }
        ]

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            import urllib.error

            path = url.replace("https://api.github.com/repos/", "")
            if "/reviews?" in path or "/commits?" in path or "/comments?" in path:
                return []
            if "/timeline?" in path:
                return timeline
            if path not in prs:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return prs[path]

        with patch("check_pr_status.github_api_request", side_effect=api):
            rows = cps.collect(submitted)
        self.assertEqual(rows[0]["state"], "CLOSED")
        self.assertEqual(rows[0]["original_state"], "CLOSED")
        self.assertEqual(rows[0]["next"], "")
        self.assertEqual(rows[0]["follow_ups"][0]["number"], 11)

    def test_no_follow_ups_flag_skips_timeline(self):
        calls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            calls.append(url)
            return fake_api(url, method, data, token, accept_statuses)

        with patch("check_pr_status.github_api_request", side_effect=api):
            rows = cps.collect(SUBMITTED, check_follow_ups=False)
        self.assertFalse(any("/timeline" in c for c in calls))
        for r in rows:
            if r["state"] != "ERROR":
                self.assertEqual(r["follow_ups"], [])

    def test_timeline_pagination(self):
        page1 = [{"event": "committed"} for _ in range(100)]
        page2 = [
            {
                "event": "cross-referenced",
                "source": {
                    "issue": {
                        "html_url": "https://github.com/o/r/pull/2",
                        "state": "open",
                        "title": "Follow-up",
                        "pull_request": {
                            "html_url": "https://github.com/o/r/pull/2",
                            "merged_at": None,
                        },
                    }
                },
            }
        ]
        seen_urls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            import urllib.error

            seen_urls.append(url)
            if "/timeline?" in url:
                if "page=2" in url:
                    return page2
                return page1
            if "/reviews?" in url or "/commits?" in url or "/comments?" in url:
                return []
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        with patch("check_pr_status.github_api_request", side_effect=api):
            fus = cps.detect_follow_up_prs("o", "r", 1)
        timeline_urls = [u for u in seen_urls if "/timeline?" in u]
        self.assertEqual(len(timeline_urls), 2)
        self.assertEqual([fu["number"] for fu in fus], [2])

    def test_main_json_and_no_follow_ups_cli(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "submitted.yaml")
            with open(path, "w") as f:
                yaml.dump(SUBMITTED, f)
            calls = []

            def api(url, method="GET", data=None, token=None, accept_statuses=None):
                calls.append(url)
                return fake_api(url, method, data, token, accept_statuses)

            with patch("check_pr_status.github_api_request", side_effect=api), \
                 patch("sys.stdout", new_callable=io.StringIO) as out, \
                 patch("sys.stderr", new_callable=io.StringIO) as err:
                rc = cps.main(["--submitted-file", path, "--json", "--no-follow-ups"])
            self.assertEqual(rc, 0)
            self.assertFalse(any("/timeline" in c for c in calls))
            parsed = _json.loads(out.getvalue())
            self.assertTrue(all("follow_ups" in r for r in parsed if r["state"] != "ERROR"))
            self.assertIn("Checking PR [1 of 4]", err.getvalue())
            self.assertIn("Checking PR [4 of 4]", err.getvalue())


class _FakeTTY(io.StringIO):
    def isatty(self):
        return True


class _FakeHTTPResponse:
    def __init__(self, payload, status=200):
        import json as _json
        self._body = _json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestProgressAndRateLimitFeedback(unittest.TestCase):
    def test_format_wait_duration(self):
        self.assertEqual(cps.format_wait_duration(0), "0s")
        self.assertEqual(cps.format_wait_duration(0.2), "1s")
        self.assertEqual(cps.format_wait_duration(45), "45s")
        self.assertEqual(cps.format_wait_duration(120), "2m 00s")
        self.assertEqual(cps.format_wait_duration(3665), "1h 01m 05s")

    def test_collect_progress_non_tty(self):
        buf = io.StringIO()
        with patch("check_pr_status.github_api_request", side_effect=fake_api):
            cps.collect(SUBMITTED, progress=buf)
        text = buf.getvalue()
        self.assertIn("Checking PR [1 of 4] angles (ros/angles#50)...", text)
        self.assertIn("Checking PR [2 of 4] bond (ros/bond_core#118)...", text)
        self.assertIn("Checking PR [3 of 4] bond (default) (ros/bond_core#119)...", text)
        self.assertIn("PR [3 of 4] closed; checking for follow-up PRs...", text)
        self.assertIn("Checking PR [4 of 4] gone (ros/missing#1)...", text)
        self.assertNotIn("\r", text)

    def test_progress_reporter_tty_countdown(self):
        import datetime

        tty = _FakeTTY()
        reporter = cps.ProgressReporter(tty, tty_interval=1.0)
        reporter.start_pr(2, 10, "angles", "main", "https://github.com/ros/angles/pull/50")
        reporter.checking_follow_ups()
        wake_dt = datetime.datetime(2026, 12, 14, 19, 30, 0, tzinfo=datetime.timezone.utc)
        with patch("check_pr_status.time.sleep") as mock_sleep:
            reporter.on_rate_limit(
                sleep_time=3.0,
                kind="secondary",
                desc="Secondary rate limit hit (Retry-After: 3s)",
                message="Please wait",
                wake_dt=wake_dt,
                retry=1,
                max_retries=5,
            )
        reporter.finish()
        self.assertEqual(mock_sleep.call_count, 3)
        text = tty.getvalue()
        self.assertIn("Checking PR [2 of 10] angles (ros/angles#50) (checking follow-ups)...", text)
        self.assertIn("Rate limit hit on PR [2 of 10]: Secondary rate limit hit", text)
        self.assertIn("(retry 1/5)", text)
        self.assertIn("Waiting 3s for rate limit reset (until 19:30:00 UTC)...", text)
        self.assertIn("Rate limit timeout: 3s remaining", text)
        self.assertIn("Rate limit timeout: 2s remaining", text)
        self.assertIn("Rate limit timeout: 1s remaining", text)

    def test_collect_displays_rate_limit_wait_on_progress_stream_not_stdout(self):
        import urllib.error
        import submit_prs

        submitted = {"angles": {"pr_url": "https://github.com/ros/angles/pull/50"}}
        rate_err = urllib.error.HTTPError(
            "https://api.github.com/repos/ros/angles/pulls/50",
            403,
            "Forbidden",
            {"Retry-After": "125"},
            io.BytesIO(b'{"message": "API rate limit exceeded"}'),
        )
        ok_pr = _FakeHTTPResponse(
            {
                "state": "closed",
                "merged_at": "2026-10-20T10:00:00Z",
                "base": {"ref": "noetic-devel"},
                "created_at": "2026-10-14T10:00:00Z",
                "updated_at": "2026-10-20T10:00:00Z",
            }
        )
        ok_reviews = _FakeHTTPResponse([])
        ok_commits = _FakeHTTPResponse([])

        progress_buf = io.StringIO()
        stdout_buf = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=[rate_err, ok_pr, ok_reviews, ok_commits]), \
             patch("check_pr_status.time.sleep") as mock_sleep, \
             patch("sys.stdout", stdout_buf):
            rows = cps.collect(submitted, token="tok", progress=progress_buf)

        # Hook must be cleanly restored after collect()
        self.assertIsNone(submit_prs._rate_limit_wait_callback)
        self.assertEqual(rows[0]["state"], "MERGED")
        # stdout must remain completely untouched
        self.assertEqual(stdout_buf.getvalue(), "")
        # 125s wait with default 60s non-TTY heartbeat -> 3 sleep chunks (60, 60, 5)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [60.0, 60.0, 5.0])
        prog_text = progress_buf.getvalue()
        self.assertIn("Checking PR [1 of 1] angles (ros/angles#50)...", prog_text)
        self.assertIn("Rate limit hit on PR [1 of 1]:", prog_text)
        self.assertIn("API rate limit exceeded", prog_text)
        self.assertIn("Waiting 2m 05s for rate limit reset", prog_text)
        self.assertIn("Rate limit timeout: 1m 05s remaining", prog_text)
        self.assertIn("Rate limit timeout: 5s remaining", prog_text)
        self.assertIn("Rate limit wait complete; resuming on PR [1 of 1]...", prog_text)


class TestContributorAndReviewerCollection(unittest.TestCase):
    def test_extract_reviewers_and_approvers(self):
        reviews = [
            {"state": "COMMENTED", "user": {"login": "tfoote", "type": "User"}},  # PR author reply
            {"state": "APPROVED", "user": {"login": "alice", "type": "User"}},
            {"state": "COMMENTED", "user": {"login": "alice", "type": "User"}},  # keeps APPROVED
            {"state": "APPROVED", "user": {"login": "bob", "type": "User"}},
            {"state": "DISMISSED", "user": {"login": "bob", "type": "User"}},  # dismissed approval
            {"state": "CHANGES_REQUESTED", "user": {"login": "Carol", "type": "User"}},
            {"state": "PENDING", "user": {"login": "pending_user", "type": "User"}},
            {"state": "COMMENTED", "user": {"login": "copilot-pull-request-reviewer[bot]", "type": "Bot"}},
            {"state": "APPROVED", "user": {"login": "mergify", "type": "User"}},
        ]
        reviewers, approvers = cps.extract_reviewers(reviews, author="tfoote")
        self.assertEqual(reviewers, ["alice", "bob", "Carol"])
        self.assertEqual(approvers, ["alice"])

    def test_extract_commit_contributors_including_coauthors(self):
        commits = [
            {
                "author": {"login": "tfoote", "type": "User"},
                "committer": {"login": "web-flow", "type": "User"},
                "commit": {"message": "Initial README"},
            },
            {
                "author": {"login": "MaintainerA", "type": "User"},
                "committer": {"login": "HelperB", "type": "User"},
                "commit": {
                    "message": (
                        "Fix formatting\n\n"
                        "Co-authored-by: CoDev <98765+co_dev@users.noreply.github.com>\n"
                        "Co-authored-by: Simple <simple-user@users.noreply.github.com>\n"
                        "Co-authored-by: External <notahandle@example.com>\n"
                        "Co-authored-by: Bot <1+dependabot[bot]@users.noreply.github.com>\n"
                    )
                },
            },
            {
                "author": {"login": "pre-commit-ci[bot]", "type": "Bot"},
                "committer": {"login": "pre-commit-ci[bot]", "type": "Bot"},
                "commit": {"message": "style"},
            },
        ]
        contribs = cps.extract_commit_contributors(commits, fallback_author="tfoote")
        self.assertEqual(contribs, ["co_dev", "HelperB", "MaintainerA", "simple-user", "tfoote"])
        # Fallback when commits have no linked GitHub users
        self.assertEqual(
            cps.extract_commit_contributors([{"author": None, "committer": None}], fallback_author="DLu"),
            ["DLu"],
        )

    def test_collect_handles_across_prs_and_followups(self):
        submitted = {
            "untouched_pkg": {"pr_url": "https://github.com/org/repo/pull/1"},
            "bot_merged_pkg": {"pr_url": "https://github.com/org/repo/pull/2"},
            "followup_pkg": {"pr_url": "https://github.com/org/repo/pull/3"},
        }
        prs = {
            # Untouched open PR (1 commit, updated_at == created_at, 0 comments) -> skips /commits & /comments
            "org/repo/pulls/1": {
                "state": "open",
                "user": {"login": "tfoote"},
                "commits": 1,
                "comments": 0,
                "review_comments": 0,
                "created_at": "2026-12-01T10:00:00Z",
                "updated_at": "2026-12-01T10:00:00Z",
                "base": {"ref": "noetic-devel"},
            },
            # Bot-merged PR with human reviewer, commit contributor, and commenter
            "org/repo/pulls/2": {
                "state": "closed",
                "merged_at": "2026-12-05T10:00:00Z",
                "user": {"login": "tfoote"},
                "merged_by": {"login": "mergify[bot]", "type": "Bot"},
                "commits": 2,
                "comments": 1,
                "review_comments": 0,
                "created_at": "2026-12-01T10:00:00Z",
                "updated_at": "2026-12-05T10:00:00Z",
                "base": {"ref": "noetic-devel"},
            },
            # Closed PR replaced by follow-up PR #10 (with merger, reviewer, co-author, commenter)
            "org/repo/pulls/3": {
                "state": "closed",
                "merged_at": None,
                "closed_at": "2026-12-06T10:00:00Z",
                "user": {"login": "tfoote"},
                "commits": 1,
                "comments": 1,
                "review_comments": 0,
                "created_at": "2026-12-01T10:00:00Z",
                "updated_at": "2026-12-06T10:00:00Z",
                "base": {"ref": "rolling"},
            },
            "org/repo/pulls/10": {
                "html_url": "https://github.com/org/repo/pull/10",
                "state": "closed",
                "merged_at": "2026-12-06T12:00:00Z",
                "created_at": "2026-12-06T09:00:00Z",
                "title": "Modernized README",
                "user": {"login": "fu_author"},
                "merged_by": {"login": "fu_merger"},
                "comments": 1,
            },
        }
        reviews = {
            "org/repo/pulls/2": [
                {"state": "APPROVED", "user": {"login": "pr_approver"}},
                {"state": "COMMENTED", "user": {"login": "tfoote"}},  # self-reply excluded
            ],
            "org/repo/pulls/10": [
                {"state": "APPROVED", "user": {"login": "fu_reviewer"}},
            ],
        }
        commits = {
            "org/repo/pulls/2": [
                {"author": {"login": "tfoote"}, "committer": {"login": "web-flow"}, "commit": {"message": "init"}},
                {"author": {"login": "pr_helper"}, "committer": {"login": "pr_helper"}, "commit": {"message": "fix"}},
            ],
            "org/repo/pulls/10": [
                {
                    "author": {"login": "fu_author"},
                    "committer": {"login": "web-flow"},
                    "commit": {"message": "docs\n\nCo-authored-by: X <42+fu_coauthor@users.noreply.github.com>"},
                },
            ],
        }
        comments = {
            "org/repo/issues/2": [
                {"user": {"login": "pr_commenter"}, "body": "LGTM!"},
                {"user": {"login": "mergify[bot]", "type": "Bot"}, "body": "Queued"},
            ],
            "org/repo/issues/10": [
                {"user": {"login": "fu_commenter"}, "body": "Great docs!"},
            ],
        }
        timelines = {
            "org/repo/issues/3": [
                {
                    "event": "commented",
                    "user": {"login": "triage_commenter", "type": "User"},
                    "body": "Superseded by #10",
                },
            ],
        }
        calls = []

        def api(url, method="GET", data=None, token=None, accept_statuses=None):
            calls.append(url)
            path = url.replace("https://api.github.com/repos/", "")
            if "/reviews?" in path:
                return reviews.get(path.split("/reviews")[0], [])
            if "/commits?" in path:
                return commits.get(path.split("/commits")[0], [])
            if "/comments?" in path:
                return comments.get(path.split("/comments")[0], [])
            if "/timeline?" in path:
                return timelines.get(path.split("/timeline")[0], [])
            return prs[path]

        with patch("check_pr_status.github_api_request", side_effect=api):
            rows = cps.collect(submitted)

        # Untouched open PR #1 should skip /commits and /comments calls
        self.assertFalse(any("pulls/1/commits" in c for c in calls))
        self.assertFalse(any("issues/1/comments" in c for c in calls))

        by_pkg = {r["package"]: r for r in rows}
        self.assertEqual(by_pkg["untouched_pkg"]["author"], "tfoote")
        self.assertEqual(by_pkg["untouched_pkg"]["contributors"], ["tfoote"])
        self.assertEqual(by_pkg["bot_merged_pkg"]["reviewers"], ["pr_approver"])
        self.assertEqual(by_pkg["bot_merged_pkg"]["approvers"], ["pr_approver"])
        self.assertEqual(by_pkg["bot_merged_pkg"]["contributors"], ["pr_helper", "tfoote"])
        self.assertEqual(by_pkg["bot_merged_pkg"]["commenters"], ["pr_commenter"])

        fu = by_pkg["followup_pkg"]["follow_ups"][0]
        self.assertEqual(fu["author"], "fu_author")
        self.assertEqual(fu["merged_by"], "fu_merger")
        self.assertEqual(fu["contributors"], ["fu_author", "fu_coauthor"])
        self.assertEqual(fu["reviewers"], ["fu_reviewer"])
        self.assertEqual(fu["commenters"], ["fu_commenter"])

        participants = cps.collect_participants(rows)
        self.assertEqual(
            participants["all_handles"],
            [
                "fu_author",
                "fu_coauthor",
                "fu_commenter",
                "fu_merger",
                "fu_reviewer",
                "pr_approver",
                "pr_commenter",
                "pr_helper",
                "triage_commenter",
            ],
        )
        self.assertEqual(participants["bots"], [("mergify[bot]", 1)])

        out = io.StringIO()
        cps.print_summary(rows, submitted, out)
        text = out.getvalue()
        self.assertIn("Maintainers & contributors (9):", text)
        for handle in participants["all_handles"]:
            self.assertIn(f"@{handle}", text)
        self.assertIn("mergify[bot] (1)", text)


if __name__ == "__main__":
    unittest.main()
