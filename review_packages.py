import argparse
import os
import random
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import yaml


PREVIEW_LINES = 25
HEADER_BAR = "=" * 20
TRUNCATE_BAR = "V" * 20
DIVIDER_WIDTH = 80
DIVIDER_TOP = ">" * DIVIDER_WIDTH
DIVIDER_LABEL = (
    f">>> {'EXISTING README ABOVE  |  PROPOSED NEW CONTENT BELOW (APPENDED)':^{DIVIDER_WIDTH - 8}} <<<"
)
DIVIDER_BOTTOM = "<" * DIVIDER_WIDTH
FETCH_TIMEOUT = 15


def get_readme_path(subdirectory):
    """Return the repository-relative path to README.md for a package."""
    subdir = (subdirectory or "").strip("/")
    return f"{subdir}/README.md" if subdir else "README.md"


def build_existing_readme_url(repo_url, branch, subdirectory=""):
    """Build the raw.githubusercontent.com URL for an existing README.md."""
    if not repo_url:
        return None
    parsed = urllib.parse.urlparse(repo_url.strip())
    if parsed.netloc.lower() not in ("github.com", "www.github.com"):
        return None
    path_parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(path_parts) < 2:
        return None
    owner, repo = path_parts[0], path_parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo:
        return None
    branch_clean = (branch or "noetic").strip("/")
    readme_path = get_readme_path(subdirectory)
    quoted_branch = urllib.parse.quote(branch_clean, safe="/")
    quoted_path = urllib.parse.quote(readme_path, safe="/")
    return (
        f"https://raw.githubusercontent.com/{owner}/{repo}"
        f"/{quoted_branch}/{quoted_path}"
    )


def fetch_existing_readme(repo_url, branch, subdirectory="", timeout=FETCH_TIMEOUT):
    """Fetch the existing README.md from GitHub.

    Returns (content, url, error_message). On success, error_message is None.
    On failure, content is None and error_message describes the failure.
    """
    url = build_existing_readme_url(repo_url, branch, subdirectory)
    if not url:
        return None, None, "Unsupported or non-GitHub repository URL"

    def _download(token=None):
        headers = {"User-Agent": "ros-wiki-migration"}
        if token:
            headers["Authorization"] = f"token {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    try:
        return _download(), url, None
    except urllib.error.HTTPError as e:
        token = os.environ.get("GITHUB_TOKEN")
        if token and e.code in (401, 403, 404):
            try:
                return _download(token=token), url, None
            except Exception as retry_err:
                return None, url, str(retry_err)
        return None, url, f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return None, url, str(e)


def _print_lines(lines, max_lines=None):
    """Print lines, truncating with TRUNCATE_BAR if max_lines is exceeded."""
    shown = lines if max_lines is None else lines[:max_lines]
    for line in shown:
        print(line.rstrip(), flush=True)
    remaining = len(lines) - len(shown)
    if remaining > 0:
        print(
            f"{TRUNCATE_BAR} Truncated {remaining} Lines {TRUNCATE_BAR}",
            flush=True,
        )


def print_divider():
    """Print a clear visual divider between existing and proposed content."""
    print(flush=True)
    print(DIVIDER_TOP, flush=True)
    print(DIVIDER_LABEL, flush=True)
    print(DIVIDER_BOTTOM, flush=True)
    print(flush=True)


def print_markdown(md_file, max_lines=None, existing_readme=None):
    """Print markdown content between matching headers, optionally truncated.

    When existing_readme is provided, it is prepended above a clear divider
    before the proposed new content from md_file.
    """
    with open(md_file, "r", encoding="utf-8") as f_md:
        lines = f_md.readlines()

    mode = "Preview" if max_lines is not None else "Full View"
    if existing_readme is None:
        label = f"Markdown {mode}"
        print(f"{HEADER_BAR} BEGIN {label}: {md_file} {HEADER_BAR}", flush=True)
        _print_lines(lines, max_lines=max_lines)
        print(f"{HEADER_BAR}  END  {label}: {md_file} {HEADER_BAR}", flush=True)
        return

    label = f"Markdown {mode} (Append)"
    print(f"{HEADER_BAR} BEGIN {label}: {md_file} {HEADER_BAR}", flush=True)
    existing_lines = existing_readme.splitlines()
    if existing_lines:
        _print_lines(existing_lines, max_lines=max_lines)
    else:
        print("(Existing README is empty)", flush=True)
    print_divider()
    _print_lines(lines, max_lines=max_lines)
    print(f"{HEADER_BAR}  END  {label}: {md_file} {HEADER_BAR}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Review and edit extend pages."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        default="extend_pages.yaml",
        help="Input YAML file (default: extend_pages.yaml)",
    )
    parser.add_argument(
        "--review-key", required=True, help="Key to record review status under"
    )
    parser.add_argument(
        "--sequential",
        action="store_true",
        help="Present pages in file order instead of random order",
    )
    args = parser.parse_args(argv)

    if not os.path.exists(args.input_file):
        print(f"Error: File {args.input_file} not found.", flush=True)
        sys.exit(1)

    with open(args.input_file, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not data:
        print("No data in YAML file.", flush=True)
        return

    pending = [
        (package, info)
        for package, info in data.items()
        if args.review_key not in info
    ]
    skipped_count = len(data) - len(pending)
    if skipped_count:
        print(
            f"Skipping {skipped_count} package(s) already processed for {args.review_key} "
            f"({len(pending)} remaining).",
            flush=True,
        )

    if not pending:
        print("No unreviewed packages remaining.", flush=True)
        return

    if not args.sequential:
        random.shuffle(pending)

    updated = False
    editor = os.environ.get("EDITOR", "nano")

    try:
        for package, info in pending:
            repo = info.get("repository")
            branch = info.get("branch")
            subdir = info.get("subdirectory")
            md_file = info.get("markdown_file")

            existing_readme = None
            existing_readme_url = None
            existing_readme_error = None
            if info.get("readme_exists"):
                existing_readme, existing_readme_url, existing_readme_error = (
                    fetch_existing_readme(repo, branch, subdir)
                )

            show_details = True
            while True:
                if show_details:
                    print("\n" + "=" * 40, flush=True)
                    print(f"Package: {package}", flush=True)
                    print(f"Repository: {repo}", flush=True)
                    print(f"Branch: {branch}", flush=True)
                    print(f"Relative Path: {subdir}", flush=True)
                    if existing_readme_url:
                        print(
                            f"Existing README: {existing_readme_url}",
                            flush=True,
                        )
                    print("-" * 20, flush=True)

                    if existing_readme_error:
                        print(
                            f"Warning: Could not fetch existing README "
                            f"({existing_readme_url or repo}): {existing_readme_error}",
                            flush=True,
                        )

                    if md_file and os.path.exists(md_file):
                        print_markdown(
                            md_file,
                            max_lines=PREVIEW_LINES,
                            existing_readme=existing_readme,
                        )
                    else:
                        if existing_readme is not None:
                            print(
                                f"{HEADER_BAR} BEGIN Existing README Preview: "
                                f"{get_readme_path(subdir)} {HEADER_BAR}",
                                flush=True,
                            )
                            existing_lines = existing_readme.splitlines()
                            if existing_lines:
                                _print_lines(
                                    existing_lines, max_lines=PREVIEW_LINES
                                )
                            else:
                                print("(Existing README is empty)", flush=True)
                            print_divider()
                        print(
                            f"Warning: Markdown file {md_file} not found or not specified.",
                            flush=True,
                        )
                show_details = True

                print(
                    "\nAction: [R]eady / [S]kip / [I]gnore / [E]dit / [V]iew All / [Q]uit: ",
                    end="",
                    flush=True,
                )
                choice = sys.stdin.readline().strip().upper()

                if choice == "Q":
                    print("Quitting.", flush=True)
                    raise StopIteration  # Easy way to break out of outer loop too
                elif choice == "S":
                    print("Skipping.", flush=True)
                    break
                elif choice == "I":
                    print(f"Ignoring {package}.", flush=True)
                    info[args.review_key] = "ignored"
                    updated = True
                    break
                elif choice == "R":
                    print(f"Marking {package} as ready.", flush=True)
                    info[args.review_key] = "ready"
                    updated = True
                    break
                elif choice == "E":
                    print(f"Opening editor {editor} for {md_file}...", flush=True)
                    if md_file and os.path.exists(md_file):
                        result = subprocess.call([editor, md_file])
                        if result == 0:
                            print("Editor returned successfully.", flush=True)
                            info["edited"] = True
                            updated = True
                        else:
                            print(
                                f"Editor returned non-zero exit code: {result}",
                                flush=True,
                            )
                    else:
                        print("Error: Markdown file not found.", flush=True)
                    # Continue in the loop to show preview and prompt again
                elif choice == "V":
                    if existing_readme_error:
                        print(
                            f"Warning: Could not fetch existing README "
                            f"({existing_readme_url or repo}): {existing_readme_error}",
                            flush=True,
                        )
                    if md_file and os.path.exists(md_file):
                        print(flush=True)
                        print_markdown(
                            md_file, existing_readme=existing_readme
                        )
                    else:
                        print("Error: Markdown file not found.", flush=True)
                    # Return directly to the Action prompt
                    show_details = False
                else:
                    print(
                        "Invalid choice. Please choose R, S, I, E, V, or Q.",
                        flush=True,
                    )

    except StopIteration:
        pass
    except KeyboardInterrupt:
        print("\nInterrupted by user.", flush=True)

    if updated:
        print(f"\nSaving updates to {args.input_file}...", flush=True)
        with open(args.input_file, "w", encoding="utf-8") as f:
            yaml.dump(data, f, default_flow_style=False)
        print("Saved.", flush=True)
    else:
        print("\nNo updates to save.", flush=True)


if __name__ == "__main__":
    main()
