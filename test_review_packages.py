import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch
import yaml

import review_packages


class TestReviewPackages(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_file = os.path.join(self.temp_dir.name, "extend_pages_test.yaml")
        self.review_key = "test_review"
        self.initial_content = {
            "abb_irb1200_support": {
                "branch": "noetic-devel",
                "markdown_file": "markdown_output/abb_irb1200_support.md",
                "package_xml_match": True,
                "readme_exists": False,
                "repository": "https://github.com/ros-industrial/abb.git",
                "repository_archived": False,
                "source_file": "pages/abb_irb1200_support/revisions/00000002",
                "subdirectory": "abb_irb1200_support",
            },
            "abb_irb120_support": {
                "branch": "noetic-devel",
                "markdown_file": "markdown_output/abb_irb120_support.md",
                "package_xml_match": True,
                "readme_exists": False,
                "repository": "https://github.com/ros-industrial/abb.git",
                "repository_archived": False,
                "source_file": "pages/abb_irb120_support/revisions/00000004",
                "subdirectory": "abb_irb120_support",
            },
        }
        with open(self.test_file, "w", encoding="utf-8") as f:
            yaml.dump(self.initial_content, f)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _run_cli(self, user_input, extra_args=None, env=None):
        cmd = [
            sys.executable,
            "review_packages.py",
            "--review-key",
            self.review_key,
            *(extra_args or []),
            self.test_file,
        ]
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        out, err = p.communicate(input=user_input)
        self.assertEqual(p.returncode, 0, msg=f"STDERR: {err}\nSTDOUT: {out}")
        return out, err

    @staticmethod
    def _presented_packages(stdout_text):
        return re.findall(r"^Package: (.+)$", stdout_text, flags=re.MULTILINE)

    def test_skip(self):
        self._run_cli("S\nQ\n")

        with open(self.test_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        for pkg in self.initial_content:
            self.assertNotIn(self.review_key, data[pkg])

    def test_ready(self):
        out, _ = self._run_cli("R\nQ\n")
        first_pkg = self._presented_packages(out)[0]

        with open(self.test_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        self.assertEqual(data[first_pkg].get(self.review_key), "ready")
        other_pkgs = set(self.initial_content) - {first_pkg}
        for pkg in other_pkgs:
            self.assertNotIn(self.review_key, data[pkg])

    def test_ignore(self):
        out, _ = self._run_cli("I\nQ\n")
        first_pkg = self._presented_packages(out)[0]

        with open(self.test_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        self.assertEqual(data[first_pkg].get(self.review_key), "ignored")
        other_pkgs = set(self.initial_content) - {first_pkg}
        for pkg in other_pkgs:
            self.assertNotIn(self.review_key, data[pkg])

    def test_edit(self):
        env = os.environ.copy()
        env["EDITOR"] = "echo"

        out, _ = self._run_cli("E\nQ\n", env=env)
        first_pkg = self._presented_packages(out)[0]

        with open(self.test_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        self.assertTrue(data[first_pkg].get("edited"))

    def test_random_order_by_default_and_preserves_sorted_yaml(self):
        many_packages = {
            f"pkg_{i:02d}": {
                "branch": "noetic-devel",
                "markdown_file": "markdown_output/abb_irb1200_support.md",
                "repository": f"https://github.com/example/repo_{i:02d}.git",
                "subdirectory": f"pkg_{i:02d}",
            }
            for i in range(25)
        }
        with open(self.test_file, "w", encoding="utf-8") as f:
            yaml.dump(many_packages, f)

        # Mark the first presented package ready, skip the remaining 24.
        out, _ = self._run_cli("R\n" + "S\n" * 24)
        presented = self._presented_packages(out)

        expected_sorted = sorted(many_packages.keys())
        self.assertEqual(sorted(presented), expected_sorted)
        self.assertNotEqual(presented, expected_sorted)

        # Ensure saved YAML keeps keys sorted cleanly rather than shuffled.
        with open(self.test_file, "r", encoding="utf-8") as f:
            raw_lines = [
                line.rstrip(":\n")
                for line in f
                if line and not line[0].isspace()
            ]
        self.assertEqual(raw_lines, expected_sorted)

    def test_sequential_flag_preserves_file_order(self):
        many_packages = {
            f"pkg_{i:02d}": {
                "branch": "noetic-devel",
                "markdown_file": "markdown_output/abb_irb1200_support.md",
                "repository": f"https://github.com/example/repo_{i:02d}.git",
                "subdirectory": f"pkg_{i:02d}",
            }
            for i in range(10)
        }
        with open(self.test_file, "w", encoding="utf-8") as f:
            yaml.dump(many_packages, f)

        out, _ = self._run_cli("S\n" * 10, extra_args=["--sequential"])
        presented = self._presented_packages(out)
        self.assertEqual(presented, sorted(many_packages.keys()))

    def test_skips_already_reviewed_packages(self):
        content = dict(self.initial_content)
        content["abb_irb1200_support"] = dict(
            content["abb_irb1200_support"], **{self.review_key: "ignored"}
        )
        with open(self.test_file, "w", encoding="utf-8") as f:
            yaml.dump(content, f)

        out, _ = self._run_cli("S\n")
        self.assertIn(
            f"Skipping 1 package(s) already processed for {self.review_key} (1 remaining).",
            out,
        )
        self.assertEqual(self._presented_packages(out), ["abb_irb120_support"])

    def test_all_packages_already_reviewed(self):
        content = {
            pkg: dict(info, **{self.review_key: "ready"})
            for pkg, info in self.initial_content.items()
        }
        with open(self.test_file, "w", encoding="utf-8") as f:
            yaml.dump(content, f)

        out, _ = self._run_cli("")
        self.assertIn("No unreviewed packages remaining.", out)
        self.assertEqual(self._presented_packages(out), [])

    def test_default_input_file_is_extend_pages(self):
        script_path = os.path.abspath("review_packages.py")
        md_path = os.path.join(self.temp_dir.name, "pkg.md")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write("# Example Package\n")

        export_path = os.path.join(self.temp_dir.name, "export_pages.yaml")
        extend_path = os.path.join(self.temp_dir.name, "extend_pages.yaml")
        with open(export_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "export_only_pkg": {
                        "branch": "noetic-devel",
                        "markdown_file": md_path,
                        "readme_exists": False,
                        "repository": "https://github.com/example/export_repo.git",
                        "subdirectory": "",
                    }
                },
                f,
            )
        with open(extend_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "extend_only_pkg": {
                        "branch": "noetic-devel",
                        "markdown_file": md_path,
                        "readme_exists": False,
                        "repository": "https://github.com/example/extend_repo.git",
                        "subdirectory": "",
                    }
                },
                f,
            )

        p = subprocess.Popen(
            [sys.executable, script_path, "--review-key", self.review_key],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.temp_dir.name,
        )
        out, err = p.communicate(input="R\nQ\n")
        self.assertEqual(p.returncode, 0, msg=f"STDERR: {err}\nSTDOUT: {out}")
        self.assertEqual(self._presented_packages(out), ["extend_only_pkg"])

        with open(extend_path, "r", encoding="utf-8") as f:
            extend_data = yaml.safe_load(f)
        with open(export_path, "r", encoding="utf-8") as f:
            export_data = yaml.safe_load(f)

        self.assertEqual(
            extend_data["extend_only_pkg"].get(self.review_key), "ready"
        )
        self.assertNotIn(self.review_key, export_data["export_only_pkg"])


class _FakeHTTPResponse:
    def __init__(self, body_bytes):
        self._body = body_bytes

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestExistingReadmePreview(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.md_file = os.path.join(self.temp_dir.name, "sample_pkg.md")
        with open(self.md_file, "w", encoding="utf-8") as f:
            f.write("\n".join(f"Proposed line {i}" for i in range(1, 35)) + "\n")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_build_existing_readme_url(self):
        self.assertEqual(
            review_packages.build_existing_readme_url(
                "https://github.com/ros-industrial/abb_driver.git",
                "kinetic-devel",
                "",
            ),
            "https://raw.githubusercontent.com/ros-industrial/abb_driver/kinetic-devel/README.md",
        )
        self.assertEqual(
            review_packages.build_existing_readme_url(
                "https://github.com/ros-industrial/abb.git",
                "noetic-devel",
                "abb_irb2600_support",
            ),
            "https://raw.githubusercontent.com/ros-industrial/abb/noetic-devel/abb_irb2600_support/README.md",
        )
        self.assertEqual(
            review_packages.build_existing_readme_url(
                "https://github.com/mavlink/mavlink-gbp-release.git",
                "release/noetic/mavlink",
                "",
            ),
            "https://raw.githubusercontent.com/mavlink/mavlink-gbp-release/release/noetic/mavlink/README.md",
        )
        self.assertEqual(
            review_packages.build_existing_readme_url(
                "https://github.com/owner/my.github.io.git",
                "main",
                "",
            ),
            "https://raw.githubusercontent.com/owner/my.github.io/main/README.md",
        )
        self.assertIsNone(
            review_packages.build_existing_readme_url(
                "https://bitbucket.org/owner/repo.git",
                "main",
                "",
            )
        )
        self.assertIsNone(review_packages.build_existing_readme_url("", "main", ""))

    def test_fetch_existing_readme_success(self):
        fake_resp = _FakeHTTPResponse(b"# Existing README\n\nDetails here.\n")
        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
            content, url, err = review_packages.fetch_existing_readme(
                "https://github.com/example/repo.git", "noetic-devel", "pkg"
            )
        self.assertIsNone(err)
        self.assertEqual(content, "# Existing README\n\nDetails here.\n")
        self.assertEqual(
            url,
            "https://raw.githubusercontent.com/example/repo/noetic-devel/pkg/README.md",
        )
        self.assertEqual(mock_open.call_count, 1)

    def test_fetch_existing_readme_retries_with_token_on_http_error(self):
        http_err = urllib.error.HTTPError(
            "https://raw.githubusercontent.com/example/repo/main/README.md",
            404,
            "Not Found",
            hdrs={},
            fp=None,
        )
        fake_resp = _FakeHTTPResponse(b"# Private README\n")
        with patch.dict(os.environ, {"GITHUB_TOKEN": "secret-token"}), patch(
            "urllib.request.urlopen", side_effect=[http_err, fake_resp]
        ) as mock_open:
            content, url, err = review_packages.fetch_existing_readme(
                "https://github.com/example/repo.git", "main", ""
            )
        self.assertIsNone(err)
        self.assertEqual(content, "# Private README\n")
        self.assertEqual(mock_open.call_count, 2)
        second_req = mock_open.call_args_list[1][0][0]
        self.assertEqual(
            second_req.get_header("Authorization"), "token secret-token"
        )

    def test_fetch_existing_readme_failure(self):
        http_err = urllib.error.HTTPError(
            "https://raw.githubusercontent.com/example/repo/main/README.md",
            404,
            "Not Found",
            hdrs={},
            fp=None,
        )
        env = os.environ.copy()
        env.pop("GITHUB_TOKEN", None)
        with patch.dict(os.environ, env, clear=True), patch(
            "urllib.request.urlopen", side_effect=http_err
        ):
            content, url, err = review_packages.fetch_existing_readme(
                "https://github.com/example/repo.git", "main", ""
            )
        self.assertIsNone(content)
        self.assertEqual(
            url, "https://raw.githubusercontent.com/example/repo/main/README.md"
        )
        self.assertIn("404", err)

    def test_print_markdown_prepends_existing_readme_with_divider_and_truncation(self):
        existing = "\n".join(f"Existing line {i}" for i in range(1, 31)) + "\n"
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            review_packages.print_markdown(
                self.md_file, max_lines=5, existing_readme=existing
            )
        output = buf.getvalue()

        self.assertIn("BEGIN Markdown Preview (Append):", output)
        self.assertIn("END  Markdown Preview (Append):", output)
        self.assertIn("Existing line 1", output)
        self.assertIn("Existing line 5", output)
        self.assertNotIn("Existing line 6", output)
        self.assertIn("Truncated 25 Lines", output)
        self.assertIn(review_packages.DIVIDER_LABEL, output)
        self.assertIn("Proposed line 1", output)
        self.assertIn("Proposed line 5", output)
        self.assertNotIn("Proposed line 6", output)
        self.assertIn("Truncated 29 Lines", output)

        # Ensure ordering: existing content -> divider -> proposed content
        self.assertLess(
            output.index("Existing line 5"),
            output.index(review_packages.DIVIDER_LABEL),
        )
        self.assertLess(
            output.index(review_packages.DIVIDER_LABEL),
            output.index("Proposed line 1"),
        )

    def test_print_markdown_full_view_shows_all_existing_and_proposed(self):
        existing = "\n".join(f"Existing line {i}" for i in range(1, 31)) + "\n"
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            review_packages.print_markdown(
                self.md_file, max_lines=None, existing_readme=existing
            )
        output = buf.getvalue()

        self.assertIn("BEGIN Markdown Full View (Append):", output)
        self.assertIn("Existing line 30", output)
        self.assertIn("Proposed line 34", output)
        self.assertNotIn("Truncated", output)
        self.assertLess(
            output.index("Existing line 30"),
            output.index(review_packages.DIVIDER_LABEL),
        )
        self.assertLess(
            output.index(review_packages.DIVIDER_LABEL),
            output.index("Proposed line 1"),
        )

    def test_print_markdown_empty_existing_readme(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            review_packages.print_markdown(
                self.md_file, max_lines=3, existing_readme=""
            )
        output = buf.getvalue()
        self.assertIn("(Existing README is empty)", output)
        self.assertIn(review_packages.DIVIDER_LABEL, output)
        self.assertIn("Proposed line 1", output)

    def test_main_shows_existing_readme_caches_fetch_across_view_all(self):
        yaml_path = os.path.join(self.temp_dir.name, "extend_pages.yaml")
        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "sample_pkg": {
                        "branch": "noetic-devel",
                        "markdown_file": self.md_file,
                        "readme_exists": True,
                        "repository": "https://github.com/example/sample_repo.git",
                        "subdirectory": "sample_pkg",
                    }
                },
                f,
            )

        existing_bytes = (
            "\n".join(f"Upstream line {i}" for i in range(1, 31)) + "\n"
        ).encode("utf-8")
        out_buf = io.StringIO()
        in_buf = io.StringIO("V\nR\n")
        with patch(
            "urllib.request.urlopen",
            return_value=_FakeHTTPResponse(existing_bytes),
        ) as mock_open, patch("sys.stdout", out_buf), patch(
            "sys.stdin", in_buf
        ):
            review_packages.main(
                ["--review-key", "test_review", "--sequential", yaml_path]
            )

        output = out_buf.getvalue()
        # Fetched only once despite displaying both preview and [V]iew All
        self.assertEqual(mock_open.call_count, 1)
        self.assertIn(
            "Existing README: https://raw.githubusercontent.com/example/sample_repo/noetic-devel/sample_pkg/README.md",
            output,
        )
        self.assertIn("BEGIN Markdown Preview (Append):", output)
        self.assertIn("BEGIN Markdown Full View (Append):", output)
        self.assertIn("Upstream line 1", output)
        self.assertIn("Upstream line 30", output)
        self.assertIn("Proposed line 34", output)
        self.assertEqual(output.count(review_packages.DIVIDER_LABEL), 2)

        with open(yaml_path, "r", encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["sample_pkg"]["test_review"], "ready")

    def test_main_warns_and_continues_when_existing_readme_fetch_fails(self):
        yaml_path = os.path.join(self.temp_dir.name, "extend_pages.yaml")
        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "sample_pkg": {
                        "branch": "noetic-devel",
                        "markdown_file": self.md_file,
                        "readme_exists": True,
                        "repository": "https://github.com/example/sample_repo.git",
                        "subdirectory": "",
                    }
                },
                f,
            )

        out_buf = io.StringIO()
        in_buf = io.StringIO("I\n")
        with patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("offline"),
        ), patch("sys.stdout", out_buf), patch("sys.stdin", in_buf):
            review_packages.main(
                ["--review-key", "test_review", "--sequential", yaml_path]
            )

        output = out_buf.getvalue()
        self.assertIn("Warning: Could not fetch existing README", output)
        self.assertIn("offline", output)
        self.assertIn("BEGIN Markdown Preview:", output)
        self.assertIn("Proposed line 1", output)
        self.assertNotIn(review_packages.DIVIDER_LABEL, output)

        with open(yaml_path, "r", encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["sample_pkg"]["test_review"], "ignored")

    def test_main_skips_fetch_when_readme_does_not_exist(self):
        yaml_path = os.path.join(self.temp_dir.name, "export_pages.yaml")
        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump(
                {
                    "sample_pkg": {
                        "branch": "noetic-devel",
                        "markdown_file": self.md_file,
                        "readme_exists": False,
                        "repository": "https://github.com/example/sample_repo.git",
                        "subdirectory": "",
                    }
                },
                f,
            )

        out_buf = io.StringIO()
        in_buf = io.StringIO("S\n")
        with patch("urllib.request.urlopen") as mock_open, patch(
            "sys.stdout", out_buf
        ), patch("sys.stdin", in_buf):
            review_packages.main(
                ["--review-key", "test_review", "--sequential", yaml_path]
            )

        mock_open.assert_not_called()
        output = out_buf.getvalue()
        self.assertIn("BEGIN Markdown Preview:", output)
        self.assertNotIn(review_packages.DIVIDER_LABEL, output)


if __name__ == "__main__":
    unittest.main()
