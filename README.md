# ROS Wiki to Markdown Migration Tools

This repository contains scripts and data for migrating ROS 1 Wiki (`wiki.ros.org`) MoinMoin package pages into Markdown (`README.md`) files and correlating them with their upstream GitHub repositories in ROS Noetic.

## Overview

Many ROS packages historically maintained their primary documentation on the MoinMoin-based ROS Wiki rather than in their source repositories. This project provides an automated pipeline and interactive review workflow to:

1. **Discover** active package pages (`CategoryPackage`) from a local dump of the ROS Wiki.
2. **Convert** MoinMoin wiki syntax into clean GitHub-flavored Markdown using custom preprocessing/postprocessing and [Pandoc](https://pandoc.org/).
3. **Correlate** wiki pages with upstream source repositories, branches, and package subdirectories via `rosdistro` (targeting ROS Noetic) and the GitHub API.
4. **Classify** matched, non-archived packages into repositories missing a `README.md` (`export_pages.yaml`) and repositories that already have one (`extend_pages.yaml`).
5. **Review and edit** converted Markdown files interactively before submitting upstream pull requests.

---

## Prerequisites

### System Dependencies

- **Python 3** (3.8+)
- **Pandoc** (required by `convert_to_markdown.py` for Creole-to-Markdown conversion)
  ```bash
  sudo apt-get install pandoc
  ```

### Python Dependencies

Install the required Python libraries (`PyYAML` and `rosdistro`):

```bash
pip install pyyaml rosdistro
```

### GitHub Authentication (`GITHUB_TOKEN`)

Two scripts interact with the GitHub REST API and read the `GITHUB_TOKEN` environment variable:

1. **`correlate_packages.py` (Read-Only)**:
   - Queries public repository metadata, file trees, `package.xml`, and `README.md` files.
   - **Required scope**: None (any valid Personal Access Token with read access to public repositories increases the GitHub API rate limit from 60 to 5,000 requests/hour).
2. **`submit_prs.py` (Fork, Commit, and Pull Request Creation)**:
   - Forks upstream repositories into the `tfoote-ros-wiki-migration-forks` organization, creates branches, commits `README.md` changes to the fork, and opens pull requests on upstream repositories.
   - **Recommended Token Type**: **Personal Access Token (Classic)** (`ghp_...`). *(Fine-grained tokens are restricted to a single resource owner and cannot both write to an organization fork and open pull requests on arbitrary external repositories.)*
   - **Required Scopes (Classic PAT)**:
     - **`public_repo`** *(or full `repo`)* — Required to fork public repositories, create/update branch refs, commit `README.md` updates via the Contents API, and open pull requests against upstream public repositories.
     - **`read:org`** — Recommended so GitHub can verify your membership and permissions when creating forks inside the `tfoote-ros-wiki-migration-forks` organization.
   - **Organization Membership**: Your GitHub user account must be a member or owner of `tfoote-ros-wiki-migration-forks` (or the organization passed via `--fork-org`) with permission to create/fork repositories.

### Wiki Dump Data (`pages/`)

The initial discovery and conversion scripts expect a local MoinMoin wiki pages directory at `./pages/` (ignored by Git). Each page directory follows the standard MoinMoin on-disk layout:

```text
pages/
└── <PageName>/
    ├── current              # Plain-text file containing the active revision number (e.g., 00000014)
    └── revisions/
        └── 00000014         # Raw MoinMoin markup for that revision
```

> **Note:** Pre-generated `current_pages.yaml`, `export_pages.yaml`, `extend_pages.yaml`, and converted Markdown files in `markdown_output/` are already checked into this repository. You only need the `pages/` directory if you are re-running page discovery (`find_current_pages.py`) or reconverting from raw wiki source (`convert_to_markdown.py`).

---

## Repository Structure

| File / Directory | Description |
| :--- | :--- |
| `find_current_pages.py` | Scans `pages/` for top-level pages tagged with `CategoryPackage` and generates `current_pages.yaml`. |
| `find_macros.py` | Utility script that scans `current_pages.yaml` source files and reports MoinMoin `<<Macro>>` prevalence. |
| `fetch_index_packages.py` | Builds `index_packages.yaml` (every released package, i.e. everything on index.ros.org) from the rosdistro index and distribution caches. Requires network access. |
| `fetch_tagged_code.py` | Downloads the source files referenced by `<<GetTaggedCode(...)>>` in exported pages into `tagged_code_cache/`. Requires network access. |
| `tagged_code_cache/` | Cached source files used to embed `GetTaggedCode` snippets offline. |
| `index_packages.yaml` | Package name → distros list used by `convert_to_markdown.py` to rewrite wiki package links to `https://index.ros.org/p/<package>`. |
| `convert_to_markdown.py` | Preprocesses MoinMoin syntax, runs `pandoc`, postprocesses output, and writes `markdown_output/<pkg>.md` for entries in the review queues, skipping submitted and manually edited pages. |
| `correlate_packages.py` | Matches packages in a YAML file against the ROS Noetic `rosdistro` index and queries GitHub for `package.xml`, `README.md`, and archive status. |
| `count_results.py` | Read-only analysis script that summarizes correlation, review, and submission statistics across `current_pages.yaml`, `export_pages.yaml`, `extend_pages.yaml`, and `submitted_pages.yaml`. |
| `review_packages.py` | Interactive CLI tool for reviewing, editing, and tagging converted Markdown files (defaults to `extend_pages.yaml`). |
| `submit_prs.py` | Iterates through `export_pages.yaml` and `extend_pages.yaml` for `ready` packages, previews planned changes, forks into `tfoote-ros-wiki-migration-forks`, commits `README.md`, opens a PR, and moves entries to `submitted_pages.yaml`. |
| `check_pr_status.py` | Queries GitHub for every PR recorded in `submitted_pages.yaml` and prints a status table and summary. |
| `generate_infographic.py` | Generates a ROS-branded Sankey infographic (SVG, PNG, and optional interactive HTML) from the pipeline YAMLs and `check_pr_status.py --json` output. |
| `check_rate_limit.py` | Queries GitHub's zero-cost `/rate_limit` endpoint to display remaining `GITHUB_TOKEN` quota and reset countdowns. |
| `current_pages.yaml` | Master dataset mapping all discovered package pages to their source revision, converted Markdown path, and upstream repository metadata. |
| `export_pages.yaml` | Active (matched, non-archived) packages that **do not** yet have a `README.md` in their upstream repository. |
| `extend_pages.yaml` | Active (matched, non-archived) packages that **already** have a `README.md` in their upstream repository. |
| `submitted_pages.yaml` | Tracks packages whose migration pull requests have been submitted via `submit_prs.py`. |
| `test_current_pages.yaml` | Small 3-package fixture (`amcl`, `roscpp`, `tf2`) for testing `correlate_packages.py`. |
| `markdown_output/` | Directory containing the converted `<package>.md` files, plus `<package>.attachments.yaml` manifests for pages that reference wiki attachments. |
| `test_*.py` | Unit and integration test suites for conversion and review scripts. |

---

## Workflow & Usage

### 1. Discover Package Pages

If starting from a fresh `pages/` dump, generate the initial `current_pages.yaml` index:

```bash
python3 find_current_pages.py
```

- Skips subpages (directories containing `(2f)`).
- Reads `pages/<pkg>/current` to locate the latest revision file.
- Filters for pages containing `CategoryPackage`.

*(Optional)* Inspect macro usage across all discovered pages:

```bash
python3 find_macros.py
```

### 2. Convert Wiki Pages to Markdown

Convert wiki pages into `markdown_output/<package>.md`:

```bash
python3 convert_to_markdown.py --dry-run          # list files that would change
python3 convert_to_markdown.py                    # convert the review queues
python3 convert_to_markdown.py --only bond tf2    # convert specific packages
```

**What gets (re)converted:**
- If `export_pages.yaml` and/or `extend_pages.yaml` exist, only their entries are converted (or the YAML files given as positional arguments). Otherwise it bootstraps from `current_pages.yaml` and records `markdown_file` there.
- These are never overwritten, so in-progress reviews are safe:
  - packages listed in `submitted_pages.yaml`
  - entries marked `edited: true` (set by `review_packages.py`)
  - Markdown files with uncommitted git changes that aren't simply this script's own output. The converter records a hash of every file it writes in `markdown_output/.generated_hashes.yaml`, so uncommitted output from an earlier run is still regenerated, but a file edited by hand afterwards is skipped. Skipped files are listed at the end of the run.
- `--force-edited` overrides the last two (submitted packages are still skipped).

**Links and attachments:**
- Wiki links to packages listed in `index_packages.yaml` become `https://index.ros.org/p/<package>` links. Refresh the list with `python3 fetch_index_packages.py` (needs network). Links to subpages of *other* indexed packages (e.g. `rviz/DisplayTypes/Map`) go to the owning package's index page. Links to other wiki pages are currently left unchanged.
- **Subpages are appended:** when a page links to one of its own subpages (e.g. `[[/Tutorials]]`, `[[mypkg/MeanFilter]]`), that subpage is converted and appended to the same README as a `## <subpage>` section. Its headings are demoted, and a tutorial's `## title =` is used as the section heading when it has one. Subpages linked from appended subpages are appended too (no limit by default; `convert_file(..., max_subpages=N)` can cap it). Tutorial listings that MoinMoin generates at view time (`<<FullSearch*(title:"pkg/Tutorials/" SomeCategory)>>`, `<<TutorialChain(...)>>`) are expanded into static link lists with descriptions, so the listed tutorials get appended too.
- **Standard subpages are always considered:** MoinMoin's `<<PackageHeader>>` linked `pkg/Tutorials`, `pkg/Troubleshooting` and `pkg/FAQ` automatically. These are appended even when the page doesn't link them, but only if they have real content (a tutorial listing that finds tutorials, or more than headings, macros and the "No troubleshooting tips have been added…" boilerplate).
- **Never appended:** `Reviews` (API/doc reviews), `ChangeList`/`ChangeLog`, and old-distro pages (`cturtle` … `melodic`). Links to them go to the package's index.ros.org page. Translated pages (`ja/pkg`, `cn/pkg`, …) are not exported.

**ClearSilver content:**
- **Tutorial header:** `<<IncludeCSTemplate(TutorialCSHeaderTemplate)>>` is rendered from the tutorial's `## note.N = …`, `## description = …`, `## keywords = …`, `## level = …` and `## next.N.link = …` comment lines as a short list: **Note** (prerequisite tutorials), **Description**, **Keywords**, **Tutorial Level**, **Next Tutorial**. The title is already the section heading. The obsolete answers.ros.org box is dropped.
- **ROS API blocks:** `{{{#!clearsilver CS/NodeAPI}}}` (and `CS/ActionAPI`) blocks are parsed as ClearSilver HDF (including `node.N { … }`, dotted keys and `desc << EOM` blocks) and rendered the way the wiki template did. Each node gets a heading, each list gets a sub-heading in the template's order (Action Goal/Result/Feedback, Actions Called, Subscribed/Published Topics, Services, Services Called, Parameters, Parameters Set, Required/Provided tf Transforms), named groups get their own heading, and each entry is a bullet: `` `name` (type link): description ``, parameters as `` `name` (`type`, default: `value`) ``, and tf as `` `from` → `to` ``. Message and service types link to docs.ros.org via `MsgLink`/`SrvLink`. `no_header` is honoured.
- Padding inside links (`[[ target | label ]]`) is removed so the Markdown link works.

**Embedded code (`GetTaggedCode`):**
- `<<GetTaggedCode(url, lang, TAG, options)>>` is replaced with the code between `%Tag(TAG)%` and `%EndTag(TAG)%` in the cached source file (`FULLTEXT` = whole file), as a fenced code block. Lines holding tag markers are removed. `unindent` dedents the snippet, and `show_uri` adds a `Source:` link to the file on github.com. `cplusplus` maps to `cpp` and `launch` to `xml`. Line numbers (`global_lines`) aren't reproduced.
- A mismatched `%EndTag(...)%` or a repeated `%Tag(TAG)%` closes a snippet (some upstream files have such typos).
- Run `python3 fetch_tagged_code.py` (needs network) to fill `tagged_code_cache/` before converting. A macro whose file isn't cached becomes `(See <link>)`.
- **Same-document links become Markdown anchors:** links to sections of the same page (`[[#Usage]]`, `[[mypkg#Usage]]`, MoinMoin `head-<sha1>` or UTF-7-encoded ids) and to appended subpages are resolved to GitHub heading anchors (`#usage`). `<<Anchor(name)>>` becomes `<a id="name"></a>`. A link to the page itself with no section, or to a section that can't be found, is reduced to its text.
- `{{attachment:file}}` images and `[[attachment:file|...]]` links whose file exists in `pages/<page>/attachments/` become relative `doc/<file>` links (spaces become `_`). The mapping is written to `markdown_output/<package>.attachments.yaml`, and `submit_prs.py` commits those files into `<package>/doc/`. Attachments of included pages are resolved against the included page.
- Files are only rewritten when the content changes, and the queue YAML files are never modified, so it is safe to run alongside `review_packages.py`.

**What the converter does:**
- **Preprocessing (`preprocess`)**:
  - Recursively resolves `<<Include(PageName)>>` macros (up to depth 5) from `pages/`, mapping page names to MoinMoin's encoded directory names (e.g. `bond/Overview` → `pages/bond(2f)Overview`) and supporting relative (`/Sub`, `../Sibling`) names and extra macro arguments.
  - Filters conditional `{{{#!wiki version ...}}}` blocks, keeping only blocks targeting `noetic` or ending in `_and_newer`.
  - Strips MoinMoin comments (`##`), `AUTOGENERATED` / `CategoryPackage` lines, and obsolete wiki macros (`PackageHeader`, `TOC`, `MsgSrvDoc`, `CodeRef`, `Markdown`, `GitHubIssues`, etc.).
  - Extracts multiline `{{{ ... }}}` code blocks into placeholders so Pandoc does not alter their contents.
  - Rewrites `<<Youtube(...)>>` to YouTube links and `<<MsgLink(pkg/Msg)>>` / `<<SrvLink(pkg/Srv)>>` to `docs.ros.org` links.
  - Translates MoinMoin bold/italic/monospace quote combinations (`''`, `'''`, `''''`, `'''''`) into Creole syntax.
- **Pandoc Conversion**:
  - Converts preprocessed text via `pandoc -f creole -t markdown`.
- **Postprocessing (`postprocess`)**:
  - Unescapes unnecessary backslash escapes (`\'`, `\"`, `\_`, `` \` ``, `\<`, `\>`) in prose.
  - Restores multiline code blocks as fenced Markdown code blocks (preserving `#!<lang>` syntax highlighting hints).
  - Normalizes remaining indented `#!wiki` blocks into blockquotes or fenced code blocks.

### 3. Correlate Packages with `rosdistro` and GitHub

Enrich a pages YAML file with upstream repository metadata from the ROS Noetic distribution and GitHub:

```bash
export GITHUB_TOKEN="ghp_your_personal_access_token"
python3 correlate_packages.py current_pages.yaml
```

> **Tip:** Set `GITHUB_TOKEN` in your environment before running `correlate_packages.py`. The script queries the GitHub API to check repository archive status and search file trees when a package subdirectory cannot be guessed directly; unauthenticated requests will hit GitHub rate limits quickly. For quick testing, run against `test_current_pages.yaml`:
> ```bash
> python3 correlate_packages.py test_current_pages.yaml
> ```

For each package, `correlate_packages.py` records:
- `repository`: Upstream Git URL from `rosdistro`.
- `branch`: Target branch (from `source_repository.version`, defaulting to `noetic`).
- `subdirectory`: Package path within the repository (verified by checking `<name>` in `package.xml`, falling back to a recursive GitHub tree search if needed).
- `package_xml_match`: Whether a matching `package.xml` was verified on GitHub.
- `readme_exists`: Whether `README.md` already exists in the package's subdirectory.
- `repository_archived`: Whether the GitHub repository is archived.
- `unmatched`: Set to `true` if the package is not present in the ROS Noetic `rosdistro` index.

### 4. Count and Summarize Results

Run the read-only summary script to inspect correlation counts, review progress, and submitted PR counts across the exported (`export_pages.yaml`), extended (`extend_pages.yaml`), and submitted (`submitted_pages.yaml`) groupings:

```bash
python3 count_results.py
```

By default, `count_results.py` reports a top-level `Submitted` count from `submitted_pages.yaml` and auto-detects any review keys recorded by `review_packages.py` to report `Ready`, `Ignored`, `Unreviewed`, and `Edited` counts for the remaining `Exported` and `Extended` queues. You can also filter by a specific review key:

```bash
python3 count_results.py --review-key <your_review_key>
```

### 5. Review and Edit Converted Pages

Use the interactive review script to inspect, edit, and mark converted Markdown files:

```bash
python3 review_packages.py extend_pages.yaml --review-key <your_review_key>
```

- `input_file` defaults to `extend_pages.yaml` if omitted.
- `--review-key` (required) specifies the YAML key under each package entry where your review decision is stored (allowing multiple review passes or reviewers).
- Unreviewed packages are presented in random order by default (pass `--sequential` to review in file order) so batches of reviewed pages spread across repositories and maintainers.
- For each unreviewed package, the CLI displays the repository details and a preview of the generated Markdown file (for entries with `readme_exists: true`, such as in `extend_pages.yaml`, it fetches the existing upstream `README.md` from GitHub and displays it prepended above a clear divider before the proposed new content), then prompts for an action:
  - `[R]eady` — Marks `<review_key>: ready`.
  - `[S]kip` — Leaves the package unmarked and moves to the next entry.
  - `[I]gnore` — Marks `<review_key>: ignored`.
  - `[E]dit` — Opens the Markdown file in `$EDITOR` (defaults to `nano`) and sets `edited: true` upon saving.
  - `[V]iew All` — Displays the full Markdown content (including the full existing README and divider when appending) without truncation.
  - `[Q]uit` — Saves all updates back to the YAML file and exits.

### 6. Submit Pull Requests

Once packages are marked `ready` under a review key, run `submit_prs.py` to preview and submit upstream pull requests (requires a Classic PAT with `public_repo` and `read:org` scopes; see [GitHub Authentication](#github-authentication-github_token)):

```bash
export GITHUB_TOKEN="ghp_your_personal_access_token"
python3 submit_prs.py --review-key <your_review_key>            # interactive per-package preview
python3 submit_prs.py --review-key <your_review_key> --batch 10  # confirm a batch of 10 upfront, then submit unattended
```

- **Batch mode (`--batch N`):** Lists up to `N` ready packages across `export_pages.yaml` and `extend_pages.yaml`, asks for a single `[Y]es / [N]o` confirmation upfront, then submits all confirmed packages non-interactively and exits.

For each package in `export_pages.yaml` and `extend_pages.yaml` with `<your_review_key>: ready` (in interactive mode):
1. Displays a preview of the fork target, branch name, target `README.md` path, commit message, PR details, and Markdown content, then prompts `[Y]es / [S]kip / [Q]uit`.
2. Upon confirmation (`Y`):
   - Reuses the organization's existing fork of the repository, or creates one in the `tfoote-ros-wiki-migration-forks` organization (parameterized via `FORK_ORG` / `--fork-org`), and syncs it with upstream. Asking GitHub to fork a repo that's already forked into the organization creates duplicates (`<repo>-1`, …), so the existing fork is looked up first. PRs name the head repository explicitly.
   - Creates a new branch `ros-wiki-migration-<package>` off the declared branch in the YAML file.
   - Creates `README.md` in the package subdirectory if it does not exist, or appends the converted Markdown content to the existing `README.md`.
   - If `markdown_output/<package>.attachments.yaml` exists, commits the listed attachment files into `<package subdirectory>/doc/` in one additional commit (existing files with the same path are not overwritten).
   - Commits the change with a message explaining the ROS Wiki origin.
   - Opens a pull request against the upstream repository's declared branch explaining the migration goal and noting that maintainers may merge, edit, or close it as *won't fix*.
   - If the declared branch differs from the repository's default branch, creates a second branch off the default branch (`ros-wiki-migration-<package>-<default_branch>`), applies the `README.md` change, and opens a second pull request against the default branch with a warning caveat at the top linking to the original PR and noting that the content is not confirmed up to date.
   - Removes the package entry from `export_pages.yaml` or `extend_pages.yaml` and records it in `submitted_pages.yaml` alongside the created PR URL(s).
   - Mutating API calls (`POST`/`PUT`/`PATCH`/`DELETE`) are paced with a 1.5s minimum gap (configurable via `--mutation-delay`), and `403`/`429` responses distinguish primary quota exhaustion (`X-RateLimit-Remaining == 0`) from secondary throttling (`Retry-After` header, wait times in the error body, or exponential backoff).

### 7. Check Pull Request Status

Check every PR recorded in `submitted_pages.yaml` (both `pr_url` and `default_branch_pr_url`):

```bash
python3 check_pr_status.py                  # listing + summary (including follow-up PR detection)
python3 check_pr_status.py --json           # machine-readable rows
python3 check_pr_status.py --no-follow-ups  # skip timeline/comment follow-up PR checks
```

- **Listing:** one line per PR with the package, repo#number, base branch, triaged state (`OPEN`, `DRAFT`, `MERGED`, `CLOSED`), the latest review verdict (approved / changes requested / commented), the next step (see below), comment count, lines added/removed and files changed, age, days since the last update (or since merge/close), and any detected follow-up PR.
- **Progress & rate-limit feedback:** prints `Checking PR [N of M] ...` progress (and closed-PR follow-up checks) to `stderr` (updating in place on a TTY so `stdout` / `--json` stays clean). If GitHub returns a primary or secondary rate limit, displays the reason, reset time, and a live countdown until requests resume.
- **Follow-up PR triage (for `CLOSED` PRs):** for closed unmerged PRs, queries the PR's timeline for inbound GitHub `cross-referenced` PR events and scans non-bot comments and review bodies for outbound PR links/shorthand (`#N`, `owner/repo#N`, or `/pull/N` URLs). Sibling PRs already tracked in `submitted_pages.yaml`, non-PR issues, and older PRs finished before our PR was opened are filtered out, and automated `(backport #N)` PRs are grouped onto their parent follow-up PR. Closed PRs with a merged follow-up PR are triaged into the `MERGED` bucket; closed PRs with an open/draft follow-up PR are triaged into the `OPEN` bucket (with next step `FOLLOWUP`). Closed PRs with no active/merged follow-up remain `CLOSED`. The original GitHub state is preserved in `original_state` in `--json` output.
- **Contributor & reviewer handle collection:** records non-bot GitHub handles across every PR and every detected follow-up PR (including backports): `author`, `merged_by`, commit `contributors` (commit authors, committers excluding `web-flow`, and GitHub noreply `Co-authored-by` trailers), formal PR `reviewers` and `approvers` (excluding bots, pending reviews, and the PR author's own inline replies), and issue `commenters`. Untouched single-commit open PRs skip the extra commits/comments API calls, and follow-up PR lookups are cached across PRs.
- **Next step** for each open PR, from its reviews and GitHub's mergeability: `READY` (approved and mergeable, including when only non-required checks fail), `REVIEW` (no approving review yet), `CHANGES` (changes requested), `CONFLICT` (merge conflicts), `BEHIND` (approved but must be updated with the base branch), `BLOCKED` (approved but blocked by required checks or reviews), `DRAFT`, `FOLLOWUP` (original PR closed, triaged into `OPEN` because a follow-up PR is open).
- **Summary:** totals and percentages per state (splitting `Merged` and `Open` into direct vs. via follow-up PR when any closed PRs were triaged), lines changed (overall, merged, open/draft, closed), packages with a merged PR (noting direct vs. via follow-up PR), packages whose PRs were all closed without an active/merged follow-up (won't fix), a list of PRs merged via follow-up PR, counts per next step with the PRs in each group (ready to merge and needs review first, oldest first, with requested reviewers, failing checks, and open follow-up PR links noted), the oldest open PR, a **Maintainers & contributors** breakdown listing all collected handles by role plus a deduplicated handle list, and any PRs that couldn't be checked.
- `GITHUB_TOKEN` is optional (read-only access is enough). Without it, unauthenticated requests are limited to 60 per hour; each PR uses 2 base requests (plus commits/comments lookups when modified or commented, 1 timeline request for `CLOSED` PRs when follow-up triage is enabled, and cached PR/review/commit/comment lookups per unique follow-up PR).
- To inspect remaining `GITHUB_TOKEN` quota and reset times (costs 0 API requests):
  ```bash
  python3 check_rate_limit.py          # table of active buckets + reset countdowns
  python3 check_rate_limit.py --all    # include all GitHub rate-limit buckets
  ```

### 8. Generate Migration Infographics

Build shareable ROS-branded infographics from saved `check_pr_status.py --json` results — either the active ROS Noetic package Sankey funnel (`--view funnel`, default), the cumulative merged progress & contributors spotlight (`--view timeline`), or both (`--view both`):

```bash
python3 check_pr_status.py --json > pr_status.json
python3 generate_infographic.py --pr-status pr_status.json --view both --html wiki_migration_infographic.html
```

- **Outputs:** writes pure vector SVG (zero extra Python dependencies) and renders 2x PNG (`2800x1824`) via `rsvg-convert` or ImageMagick (`magick`/`convert`, configurable with `--scale` or disabled via `--no-png`). Pass `--html <path>` to also generate self-contained interactive HTML pages with hover tooltips and one-click SVG/PNG export buttons. Default filenames are `wiki_migration_infographic.*` (funnel) and `wiki_migration_timeline.*` (timeline).
- **Funnel view (`--view funnel`):** `Matched Noetic` → `No README` / `Has README` / `Archived Repos` → `PRs Submitted` / `Ready to Submit` / `Reviewed & Skipped` / `Pending Review` → `Merged into Repos` / `Open / In Review` / `Closed (Won't Fix)`, showing both package counts and conserved documentation line counts on every callout.
- **Timeline & contributors view (`--view timeline`):** cumulative PRs merged (stacked by direct merges vs. follow-up PRs) alongside unique documentation lines merged over time, a **Maintainers & Contributors** spotlight tracking every contributor, merger, follow-up author/merger/co-author, reviewer, and commenter across PRs and follow-ups (with stacked Direct merge / Follow-up PR / Review & contrib bars and a full, untruncated shout-out list of all remaining handles), and top GitHub organizations landing docs.

---

## Development & Testing

Unit and integration tests are implemented with Python's built-in `unittest` module:

- `test_convert_markup.py` — Tests MoinMoin bold, italic, nested quotes, and code block placeholder extraction.
- `test_convert_include.py` — Tests `<<Include(...)>>` resolution, missing page fallbacks, nested includes, and recursion depth limits.
- `test_convert_main.py` — Tests which pages `convert_to_markdown.py` regenerates (queue-only, skips submitted/edited/dirty files, `--dry-run`, `--only`, `--force-edited`).
- `test_links_attachments.py` — Tests index.ros.org link rewriting, attachment → `doc/` rewriting and manifests, the attachment commit in `submit_prs.py`, same-page anchor resolution, subpage appending (including tutorial listing expansion and the subpage limit).
- `test_convert_clearsilver.py` — Tests the HDF parser, CS/NodeAPI rendering (single/multiple nodes, groups, tf, `no_header`, multi-line descriptions) and the tutorial header.
- `test_check_pr_status.py` — Tests PR status collection (merged/open/closed/errors, review verdicts, follow-up triage, progress/rate-limit feedback) and the listing/summary output, against a mocked GitHub API.
- `test_generate_infographic.py` — Tests migration funnel aggregation, unique line deduplication, Sankey flow conservation, non-overlapping label placement, and SVG/PNG/HTML generation.
- `test_check_rate_limit.py` — Tests GitHub rate-limit formatting, bucket selection, JSON output, and error handling.
- `test_convert_advanced.py` — Tests 4-quote bold monospace, postprocess unescaping, code block spacing, and `Youtube` / `MsgLink` / `SrvLink` macros.
- `test_review_packages.py` — End-to-end CLI tests for `review_packages.py` (`Skip`, `Ready`, `Ignore`, and `Edit` flows).
- `test_count_results.py` — Tests for `count_results.py` review status aggregation, `--review-key` filtering, and read-only behavior.
- `test_submit_prs.py` — Tests for `submit_prs.py` preview/confirmation flow, creating vs. appending `README.md`, PR creation, and moving submitted entries to `submitted_pages.yaml`.

Run the full test suite with:

```bash
python3 -m unittest discover -s . -p "test_*.py"
```

---

## License

This project is licensed under the [Apache License 2.0](LICENSE).
