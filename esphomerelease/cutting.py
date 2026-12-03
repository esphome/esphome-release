"""Logic for cutting releases."""

import datetime
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit, urlunsplit

import click
from github3.pulls import PullRequest

from . import changelog, docs
from .changelog_url import (
    changelog_too_long,
    changelog_website_url,
    use_website_link_for_release,
)
from .claude_progress import ClaudeProgress
from .docs_pr_links import extract_docs_pr_numbers, is_confirmed_pair
from .exceptions import EsphomeReleaseError
from .model import MONTHS_PER_YEAR, Branch, BranchType, Version
from .project import EsphomeDocsProject, EsphomeProject, Project
from .util import (
    ask_prompt,
    confirm,
    feature_freeze_date,
    gprint,
    milestone_due_on,
    open_vscode,
    propagate_docs_current_branch,
    release_date,
    require_interactive,
    update_local_copies,
)

METADATA_MD = """
<details>
<summary>Metadata</summary>

@coderabbitai ignore
</details>
"""


def _bump_branch_name(version: Version) -> str:
    return f"bump-{version}"


def _cycle_milestone_title(version: Version) -> str:
    """Title of the single milestone shared by a whole release cycle.

    Every beta and the final release of e.g. 2026.6.0 use the ``2026.6.0``
    milestone; patch releases keep their own (``2026.6.1`` etc.).
    """
    return str(version.replace(beta=0, dev=False))


def _move_open_prs_to_next_patch_milestone(version: Version):
    """Punt the PRs still open on this patch milestone to the next patch.

    Chosen from the open-PR gate when the cut should go ahead without them:
    the milestone being cut is closed at the end of the cut, so leaving the
    PRs on it would lose track of them. They move to the next patch milestone
    (created if it does not exist yet) instead.
    """
    milestone_title = _cycle_milestone_title(version)
    next_title = str(version.next_patch_version)
    for proj in [EsphomeProject, EsphomeDocsProject]:
        milestone = proj.get_milestone_by_title(milestone_title)
        for issue in proj.move_open_prs_to_milestone(milestone, next_title):
            gprint(f"Moved [{proj.shortname}] #{issue.number} to the {next_title} milestone")


def _check_open_milestone_prs(version: Version, *, block: bool):
    """Check for open PRs on the cycle milestone.

    Open PRs are always reported. When ``block`` is True (full releases) the
    user must clear the milestone or abort; for betas this only warns and
    continues.

    A patch release additionally offers "ignore": the open PRs are moved to
    the next patch milestone and the cut carries on. Nothing is lost - the
    PRs just miss this patch - whereas on a ``.0`` cut the open PRs belong to
    the cycle being wrapped up and there is no equivalent obvious target.
    """
    milestone_title = _cycle_milestone_title(version)
    can_ignore = block and not version.beta and not version.dev and version.patch > 0
    while True:
        open_prs = []
        for proj in [EsphomeProject, EsphomeDocsProject]:
            milestone = proj.get_milestone_by_title(milestone_title)
            if milestone is None:
                continue
            open_prs.extend((proj, pr) for pr in proj.get_open_prs_for_milestone(milestone))

        if not open_prs:
            return

        gprint(
            click.style(
                f"Warning: Found {len(open_prs)} open PR(s) on the {milestone_title} milestone:",
                fg="yellow",
            )
        )
        for proj, pr in open_prs:
            gprint(f"  - [{proj.shortname}] #{pr.number}: {pr.title} ({pr.html_url})")

        if not block:
            return

        require_interactive(f"open PRs on the {milestone_title} milestone must be merged or moved first")
        if not can_ignore:
            if not click.confirm(
                click.style("Check again?", fg="yellow"),
                default=True,
            ):
                raise EsphomeReleaseError("Aborted: open PRs on milestone")
            continue

        next_title = str(version.next_patch_version)
        choice = click.prompt(
            click.style(
                f"[y] check again, [i] ignore (move to the {next_title} milestone and cut anyway), [n] abort",
                fg="yellow",
            ),
            type=click.Choice(["y", "i", "n"]),
            default="y",
            show_default=True,
        )
        if choice == "n":
            raise EsphomeReleaseError("Aborted: open PRs on milestone")
        if choice == "i":
            _move_open_prs_to_next_patch_milestone(version)
            return


DocsPRPair = tuple[PullRequest, PullRequest]


class DocsPRFindings(NamedTuple):
    """Result of :func:`_find_docs_pr_pairs`, each a list of ``(code_pr, docs_pr)``."""

    unmerged: list[DocsPRPair]
    unconfirmed: list[DocsPRPair]
    unmilestoned: list[DocsPRPair]


def _docs_branches_in_cut(version: Version) -> set[str]:
    """Names of the docs branches whose merged PRs a cut of ``version`` includes.

    The stable branch always counts (``propagate_docs_current_branch`` merges it
    into the others before every cut). Betas and the x.y.0 final also take the
    beta branch, and beta 1 additionally merges the dev branch.
    """
    branches = {EsphomeDocsProject.lookup_branch(Branch.STABLE)}
    if version.beta or version.patch == 0:
        branches.add(EsphomeDocsProject.lookup_branch(Branch.BETA))
    if version.beta == 1:
        branches.add(EsphomeDocsProject.lookup_branch(Branch.DEV))
    return branches


def _find_docs_pr_pairs(version: Version) -> DocsPRFindings:
    """Pair the code PRs going into this cut with the docs PRs they link to.

    Returns :class:`DocsPRFindings` of ``(code_pr, docs_pr)`` tuples:
    confirmed pairs whose docs PR has not merged yet (``unmerged``), one-way
    references where the docs PR does not link back (``unconfirmed``,
    informational only), and confirmed pairs whose docs PR is merged but is
    neither on the cycle milestone, labelled ``cherry-picked`` nor based on a
    branch the cut already includes (``unmilestoned``), so the cut would leave
    the documentation behind.

    :func:`_check_open_milestone_prs` only sees PRs that carry the milestone,
    and docs PRs frequently have none at all, so nothing else in the cut notices
    a code PR whose documentation is still open.
    """
    milestone = EsphomeProject.get_milestone_by_title(_cycle_milestone_title(version))
    if milestone is None:
        return DocsPRFindings([], [], [])

    # Every pass re-fetches: the user is expected to merge docs PRs while the
    # "Check again?" loop runs, so cached PR payloads would report stale state.
    EsphomeProject.pr_cache.clear()
    EsphomeDocsProject.pr_cache.clear()

    references: list[tuple[PullRequest, int]] = []
    for code_pr in EsphomeProject.get_next_beta_prs_for_milestone(milestone):
        references.extend((code_pr, docs_number) for docs_number in extract_docs_pr_numbers(code_pr.body))

    if not references:
        return DocsPRFindings([], [], [])

    docs_numbers = sorted({number for _, number in references})
    docs_prs = dict(zip(docs_numbers, EsphomeDocsProject.get_prs(docs_numbers), strict=True))

    unmerged: list[DocsPRPair] = []
    unconfirmed: list[DocsPRPair] = []
    unmilestoned: list[DocsPRPair] = []
    cut_branches = _docs_branches_in_cut(version)
    for code_pr, docs_number in references:
        docs_pr = docs_prs[docs_number]
        if not is_confirmed_pair(
            docs_body=docs_pr.body,
            docs_number=docs_number,
            code_body=code_pr.body,
            code_number=code_pr.number,
        ):
            unconfirmed.append((code_pr, docs_pr))
        elif docs_pr.merged_at is None:
            unmerged.append((code_pr, docs_pr))
        elif not _docs_pr_in_cut(docs_pr, milestone.title, cut_branches):
            unmilestoned.append((code_pr, docs_pr))
    return DocsPRFindings(unmerged, unconfirmed, unmilestoned)


def _docs_pr_in_cut(docs_pr: PullRequest, milestone_title: str, cut_branches: set[str]) -> bool:
    """Whether a merged docs PR will be part of the cut without further action."""
    if any(label["name"] == "cherry-picked" for label in docs_pr.labels):
        return True
    if docs_pr.milestone is not None and docs_pr.milestone["title"] == milestone_title:
        return True
    return docs_pr.base.ref in cut_branches


def _check_linked_docs_prs(version: Version):
    """Block the cut while a confirmed docs PR for this release is unmerged.

    Shipping the code without its documentation is the failure this guards
    against, so the user merges the docs PR(s) and checks again, or aborts the
    cut. "Ignore" is the escape hatch for when the docs are knowingly going to
    land later: unlike the open-PR gate there is nothing to move (the code PR
    is already merged and docs PRs rarely carry a milestone), so it just
    reports what ships undocumented and lets the cut through.

    Once the unmerged check is settled (nothing unmerged, or "ignore"), merged
    docs PRs that the cut would not pick up are offered for the docs milestone
    by :func:`_offer_docs_milestone`. "Abort" at either prompt raises.
    """
    while True:
        findings = _find_docs_pr_pairs(version)
        unmerged, unconfirmed = findings.unmerged, findings.unconfirmed

        if unconfirmed:
            gprint(
                f"Note: {len(unconfirmed)} one-way docs PR reference(s) (no back-link, so not treated as a pair):",
                fg="yellow",
            )
            for code_pr, docs_pr in unconfirmed:
                gprint(
                    f"  - esphome#{code_pr.number} mentions docs#{docs_pr.number}: "
                    f"{docs_pr.title} ({docs_pr.html_url})",
                    fg="yellow",
                )

        if not unmerged:
            break

        # Several code PRs can share one docs PR, so count the docs PRs and the
        # code PRs separately rather than the pairs.
        docs_count = len({docs_pr.number for _, docs_pr in unmerged})
        code_count = len({code_pr.number for code_pr, _ in unmerged})
        gprint(
            click.style(
                f"Error: Found {docs_count} unmerged docs PR(s) for {code_count} PR(s) in this release:",
                fg="red",
            )
        )
        for code_pr, docs_pr in unmerged:
            gprint(
                f"  - esphome#{code_pr.number} {code_pr.title}\n"
                f"      needs docs#{docs_pr.number}: {docs_pr.title} ({docs_pr.html_url})"
            )

        require_interactive("merge the unmerged docs PRs listed above first")
        choice = click.prompt(
            click.style(
                "[y] check again, [i] ignore (cut anyway, docs land later), [n] abort",
                fg="yellow",
            ),
            type=click.Choice(["y", "i", "n"]),
            default="y",
            show_default=True,
        )
        if choice == "n":
            raise EsphomeReleaseError("Aborted: unmerged docs PRs for this release")
        if choice == "i":
            # One code PR can reference several docs PRs, so dedupe the
            # numbers while keeping the order they were reported in.
            numbers = ", ".join(dict.fromkeys(f"esphome#{code_pr.number}" for code_pr, _ in unmerged))
            gprint(
                f"Ignoring {docs_count} unmerged docs PR(s); shipping {numbers} undocumented",
                fg="yellow",
            )
            break

    _offer_docs_milestone(version, findings.unmilestoned)


def _offer_docs_milestone(version: Version, unmilestoned: list[DocsPRPair]) -> None:
    """Offer to put merged docs PRs the cut would miss on the docs cycle milestone."""
    if not unmilestoned:
        return

    title = _cycle_milestone_title(version)
    docs_count = len({docs_pr.number for _, docs_pr in unmilestoned})
    gprint(
        f"Warning: Found {docs_count} merged docs PR(s) not on the {title} milestone; the cut will not include them:",
        fg="yellow",
    )
    for code_pr, docs_pr in unmilestoned:
        current = docs_pr.milestone["title"] if docs_pr.milestone is not None else "none"
        gprint(
            f"  - esphome#{code_pr.number} {code_pr.title}\n"
            f"      docs#{docs_pr.number}: {docs_pr.title} ({docs_pr.html_url}) "
            f"[base: {docs_pr.base.ref}, milestone: {current}]"
        )

    require_interactive(f"merged docs PRs listed above are not on the {title} docs milestone")
    choice = click.prompt(
        click.style(
            f"[a] add them to the {title} milestone, [i] ignore (cut without them), [n] abort",
            fg="yellow",
        ),
        type=click.Choice(["a", "i", "n"]),
        default="a",
        show_default=True,
    )
    if choice == "n":
        raise EsphomeReleaseError("Aborted: merged docs PRs missing from the milestone")
    if choice == "i":
        gprint(f"Ignoring {docs_count} merged docs PR(s); the cut leaves them out", fg="yellow")
        return

    numbers = list(dict.fromkeys(docs_pr.number for _, docs_pr in unmilestoned))
    EsphomeDocsProject.add_prs_to_milestone(numbers, title)
    gprint(f"Added docs PR(s) {', '.join(f'#{n}' for n in numbers)} to the {title} milestone", fg="yellow")


def _strategy_merge(project: Project, version: Version, *, base: Branch, head: Branch):
    branch_name = _bump_branch_name(version)

    project.checkout(base)
    project.checkout_new_branch(branch_name)
    project.merge(head, strategy_option="theirs")
    project.bump_version(version)


def _strategy_cherry_pick(project: Project, version: Version, *, base: Branch):
    branch_name = _bump_branch_name(version)
    milestone = project.get_milestone_by_title(_cycle_milestone_title(version))

    project.checkout(base)
    project.checkout_new_branch(branch_name)
    ret = project.cherry_pick_from_milestone(milestone, target_branch=project.lookup_branch(base))
    project.bump_version(version)
    return ret


def _strategy_merge_then_cherry_pick(project: Project, version: Version, *, base: Branch, head: Branch):
    """Merge ``head`` into a fresh bump branch, then cherry-pick milestone stragglers.

    Used for the first full release: the merge brings in everything already on
    the beta branch, and the cherry-pick catches milestone PRs that were merged
    but never cherry-picked into a beta (e.g. last-minute additions straight to
    the final release). PRs already in via a beta are skipped by their
    ``cherry-picked`` label.
    """
    branch_name = _bump_branch_name(version)
    milestone = project.get_milestone_by_title(_cycle_milestone_title(version))

    project.checkout(base)
    project.checkout_new_branch(branch_name)
    project.merge(head, strategy_option="theirs")
    ret = project.cherry_pick_from_milestone(milestone, target_branch=project.lookup_branch(base))
    project.bump_version(version)
    return ret


# The docs repo's CI lint job, step for step (.github/workflows/ci.yml). Run
# before anything is pushed so a cut never opens a docs PR that fails CI.
# markdownlint and eslint walk the filesystem rather than git, so each gets the
# gitignored paths appended (see _docs_lint_commands) to skip local-only content
# CI's clean checkout never has: the companion-summary cache, Claude worktrees,
# venvs and build output.
DOCS_LINT_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("npx", "markdownlint", "--config", ".markdownlintrc", "."),
    ("npm", "run", "format:check"),
    ("npm", "run", "lint:js"),
    ("npm", "run", "lint"),
    ("npm", "run", "check:images"),
)


def _docs_ignored_paths() -> list[str]:
    """Return the docs checkout's gitignored paths, outermost directories only.

    ``--directory`` collapses a fully ignored directory to one entry, but git
    still lists the contents of one holding its own ``.gitignore`` (e.g.
    ``.pytest_cache/``), so entries under an already listed directory are
    dropped.
    """
    out = EsphomeDocsProject.run_git(
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
        silent=True,
    )
    paths: list[str] = []
    for path in out.decode().splitlines():
        if not any(path != p and path.startswith(p) for p in paths if p.endswith("/")):
            paths.append(path)
    return paths


def _docs_lint_commands() -> list[tuple[str, ...]]:
    """Build :data:`DOCS_LINT_COMMANDS` with the gitignored paths excluded."""
    ignored = _docs_ignored_paths()
    markdownlint, format_check, lint_js, *rest = DOCS_LINT_COMMANDS
    md_ignores = tuple(arg for path in ignored for arg in ("--ignore", path))
    js_ignores = tuple(arg for path in ignored for arg in ("--ignore-pattern", path))
    return [
        (*markdownlint[:-1], *md_ignores, markdownlint[-1]),
        format_check,
        (*lint_js, "--", *js_ignores) if js_ignores else lint_js,
        *rest,
    ]


def _docs_lint_failures() -> list[str]:
    """Run every docs lint step, returning the ones that failed.

    All steps run even after a failure, so one pass shows every problem
    instead of CI's one-step-at-a-time view. Each step prints one line naming
    its base command (without the appended ignore arguments) and its result;
    the step's output is only shown when it fails. Failures are reported by
    the base command.
    """
    failed: list[str] = []
    for base, command in zip(DOCS_LINT_COMMANDS, _docs_lint_commands(), strict=True):
        label = " ".join(base)

        def on_fail(output: bytes, label: str = label) -> bytes:
            failed.append(label)
            click.secho("FAILED", fg="red")
            click.echo(output.decode(errors="replace"))
            return output

        click.echo(f"  {label} ... ", nl=False)
        EsphomeDocsProject.run_command(*command, silent=True, stderr=subprocess.STDOUT, on_fail=on_fail)
        if label not in failed:
            click.secho("ok", fg="green")
    return failed


def _lint_docs(version: Version) -> None:
    """Gate the cut on the docs repo's CI lint passing on the bump branch.

    On failure the user fixes the reported problems in the docs checkout and
    the fixes are committed before lint re-runs; declining to retry aborts the
    cut before anything is pushed.
    """
    branch_name = _bump_branch_name(version)
    with EsphomeDocsProject.workon(branch_name):
        gprint("Linting the docs repo")
        EsphomeDocsProject.run_command("npm", "ci", live=True)
        while failed := _docs_lint_failures():
            gprint(f"Docs lint failed: {', '.join(failed)}", fg="red")
            require_interactive(f"docs lint failed ({', '.join(failed)}); fix it on the docs branch")
            if not click.confirm(
                f"Fix the problems in {EsphomeDocsProject.path} and re-run the docs lint?",
                default=True,
            ):
                raise EsphomeReleaseError("Docs lint failed, not creating the PRs")
            EsphomeDocsProject.commit(f"Fix docs lint for {version}", ignore_empty=True)
        gprint("Docs lint passed")


def _create_prs(*, version: Version, base: Version, target_branch: BranchType):
    _lint_docs(version)
    branch_name = _bump_branch_name(version)

    for proj in [EsphomeProject, EsphomeDocsProject]:
        # For first beta or first main release, use link instead of generating changelog for EsphomeProject
        if use_website_link_for_release(version, is_primary_project=proj == EsphomeProject):
            gprint(f"Using website link for {proj.shortname} changelog (first beta/main release)")
            changelog_md = changelog_website_url(version)
        else:
            changelog_md = changelog.generate(
                project=proj,
                base=f"{base}",
                base_version=base,
                head=branch_name,
                head_version=version,
                prerelease=target_branch == Branch.BETA,
                gh_release=True,
                with_sections=False,
                # Don't include author to not spam everybody for release PRs
                include_author=False,
            )

            # If changelog is too long, replace with a link to website
            if changelog_too_long(changelog_md):
                gprint(f"Changelog too long ({len(changelog_md)} chars), replacing with website link")
                changelog_md = changelog_website_url(version)

        body = "**Do not merge, release script will automatically merge**\n" + changelog_md + METADATA_MD
        with proj.workon(branch_name):
            proj.create_pr(title=str(version), target_branch=target_branch, body=body)


def _ensure_cycle_milestone(version: Version):
    """Make sure the shared cycle milestone exists.

    The milestone is normally opened when the previous cycle's first beta is
    cut (see :func:`_open_next_cycle_milestone`). This idempotent guard runs at
    the first beta to cover the very first cycle or a milestone that went
    missing.
    """
    title = _cycle_milestone_title(version)
    for proj in [EsphomeProject, EsphomeDocsProject]:
        proj.ensure_milestone(title)


def _open_next_cycle_milestone(version: Version):
    """Open the ``.0`` cycle milestone for the month after ``version``.

    Runs as soon as the first beta is cut — from that moment ``dev`` is the
    next cycle, so PRs can immediately be marked for it (prioritized for
    review/merge). Its due date is set to the new-component/feature merge
    deadline (the Monday before the first Wednesday of that month).

    Idempotent: a milestone that already exists (e.g. created manually) is
    reused, with its due date corrected if it doesn't match.
    """
    next_year, next_month = _next_cycle_year_month(version)
    title = f"{next_year}.{next_month}.0"
    due_on = milestone_due_on(feature_freeze_date(next_year, next_month))
    for proj in [EsphomeProject, EsphomeDocsProject]:
        proj.ensure_milestone(title, due_on=due_on)


def _next_cycle_year_month(version: Version) -> tuple[int, int]:
    """Year and month of the cycle that follows ``version`` (handles December)."""
    year, month = version.major, version.minor + 1
    if month > MONTHS_PER_YEAR:
        year, month = year + 1, 1
    return year, month


def _previous_cycle_year_month(version: Version) -> tuple[int, int]:
    """Year and month of the cycle before ``version`` (handles January)."""
    year, month = version.major, version.minor - 1
    if month < 1:
        year, month = year - 1, 12
    return year, month


def _clear_merged_prs_from_cycle_milestone(version: Version):
    """Drop already-merged PRs from the cycle milestone after the first beta.

    The first beta merges ``dev`` into ``beta``, so every merged milestone PR is
    now in the release. Removing them from the milestone keeps later beta cuts
    from cherry-picking them a second time; open PRs keep their milestone.
    """
    title = _cycle_milestone_title(version)
    for proj in [EsphomeProject, EsphomeDocsProject]:
        milestone = proj.get_milestone_by_title(title)
        for issue in proj.remove_merged_prs_from_milestone(milestone):
            gprint(f"Removed merged #{issue.number} from {title} ({proj.shortname})")


def _close_previous_month_patch_milestones(version: Version):
    """Close leftover open patch milestones from the previous month.

    When the first beta of a new cycle is cut, the previous month's patch line
    is done; close any of its patch milestones (e.g. ``2026.6.1``) still open —
    typically the unused "next patch" milestone left behind by the last patch
    release.
    """
    prev_year, prev_month = _previous_cycle_year_month(version)
    for proj in [EsphomeProject, EsphomeDocsProject]:
        for milestone in proj.get_open_milestones():
            try:
                ms_version = Version.parse(milestone.title)
            except ValueError:
                continue
            if (
                ms_version.major == prev_year
                and ms_version.minor == prev_month
                and ms_version.patch >= 1
                and ms_version.beta == 0
                and not ms_version.dev
            ):
                gprint(f"Closing leftover patch milestone {milestone.title} for {proj.shortname}")
                milestone.update(state="closed")


def _set_cycle_milestone_due(version: Version, due: datetime.date):
    """Set the due date on the cycle milestone across all projects."""
    title = _cycle_milestone_title(version)
    due_on = milestone_due_on(due)
    for proj in [EsphomeProject, EsphomeDocsProject]:
        milestone = proj.get_milestone_by_title(title)
        if milestone is not None:
            milestone.update(due_on=due_on)


def _close_cycle_milestone(*, version: Version, next_version: Version):
    """Close the current cycle milestone and open the next patch milestone.

    When a ``.0`` release goes out, also make sure the next month's ``.0``
    cycle milestone exists. It is normally opened when the first beta is cut
    (see :func:`_open_next_cycle_milestone`); this is just a safety net.
    """
    if version.patch == 0:
        _open_next_cycle_milestone(version)

    for proj in [EsphomeProject, EsphomeDocsProject]:
        proj.ensure_milestone(str(next_version))

        old_milestone = proj.get_milestone_by_title(_cycle_milestone_title(version))
        if old_milestone is not None:
            old_milestone.update(state="closed")


def _mark_cherry_picked(cherry_picked):
    for picked in cherry_picked:
        picked.add_labels("cherry-picked")


def _default_base_version(version: Version) -> Version:
    """Best guess of the previously published version to diff against.

    Derived from the version being released so no GitHub API pagination is
    needed: a later beta follows the previous beta, a patch release follows
    the previous patch. Only the first beta and the first full release of a
    cycle (where the previous stable patch number is unknowable) ask GitHub,
    and that is a single ``releases/latest`` request.
    """
    if version.beta > 1:
        return version.previous_beta_version
    if version.beta == 0 and version.patch > 0:
        return version.previous_patch_version
    return EsphomeProject.latest_release(include_prereleases=False)


def _prompt_base_version(version: Version) -> Version:
    base_str = ask_prompt(
        "Please enter base (what release to compare with for changelog)",
        default=str(_default_base_version(version)),
    )
    return Version.parse(base_str)


BETA_NOTICE = (
    "> [!NOTE]\n> This is a beta release. Details on this page may change before the stable release is published."
)


def _with_beta_notice(content: str) -> str:
    """Return ``content`` with the beta notice inserted (no-op if present).

    The notice goes right after the frontmatter, before the ``import ...``
    lines, separated by blank lines. MDX hoists ESM imports, so content
    before an import is fine.
    """
    if BETA_NOTICE in content:
        return content
    lines = content.split("\n")
    insert_at = 0
    if lines[0] == "---":
        insert_at = lines.index("---", 1) + 1
    lines[insert_at:insert_at] = ["", *BETA_NOTICE.split("\n")]
    return "\n".join(lines)


def _without_beta_notice(content: str) -> str:
    """Return ``content`` with the beta notice removed (no-op if absent).

    The surrounding newlines are consumed so the neighbours keep a single
    blank line between them.
    """
    return content.replace(f"\n{BETA_NOTICE}\n", "", 1)


FULL_CHANGES_HEADING = "## Full list of changes"
BETA_CHANGES_START = "{/* BETA_CHANGES_START */}"
BETA_CHANGES_END = "{/* BETA_CHANGES_END */}"
ALL_CHANGES_END = "{/* ALL_CHANGES_END */}"
DEPENDENCY_CHANGES_END = "{/* DEPENDENCY_CHANGES_END */}"


class _DocsChange(NamedTuple):
    """One changelog line for the docs page."""

    labels: list[str]
    ref: str
    msg: str

    @property
    def is_dependency(self) -> bool:
        return any(label in self.labels for label in changelog.DEPENDENCY_LABELS)


def _docs_changes(*, version: Version, base: Version) -> list[_DocsChange]:
    """The formatted changelog entries since ``base``, oldest first."""
    entries = changelog.collect(
        project=EsphomeProject,
        base=f"{base}",
        base_version=base,
        head=_bump_branch_name(version),
        head_version=version,
    )
    return [
        _DocsChange(
            labels=labels,
            ref=f"[{EsphomeProject.shortname}#{pr.number}]",
            msg=changelog.format_change(project=EsphomeProject, pr=pr, labels=labels),
        )
        for pr, labels in entries
    ]


def _render_full_changes_block(changes: list[_DocsChange]) -> str:
    """The generated tail of a fresh changelog page, with merge markers.

    Mirrors the layout of :func:`changelog.generate` with sections, plus the
    marker comments later cuts use to merge new lines in: the Beta Changes
    block between the label sections and All changes, the end of the All
    changes list, and the end of the dependency list.
    """
    out: list[str] = [
        "{/* markdownlint-disable MD013 */}",
        "",
        FULL_CHANGES_HEADING,
        "",
    ]
    for label, title in changelog.LABEL_HEADERS.items():
        if label == "cherry-picked":
            # Beta changes get their own marker-delimited block below.
            continue
        msgs = [c.msg for c in changes if label in c.labels]
        if not msgs:
            continue
        out += [f"### {title}", "", *msgs, ""]
    out += [
        BETA_CHANGES_START,
        BETA_CHANGES_END,
        "",
        "### All changes",
        "",
        *[c.msg for c in changes if not c.is_dependency],
        ALL_CHANGES_END,
        "",
        "### Dependency Changes",
        "",
        *[c.msg for c in changes if c.is_dependency],
        DEPENDENCY_CHANGES_END,
    ]
    return "\n".join(out) + "\n"


def _append_full_changes_block(content: str, changes: list[_DocsChange]) -> str:
    """Append the generated changes block to a page that has none yet."""
    return content.rstrip("\n") + "\n\n" + _render_full_changes_block(changes)


# The current template spelling is sentence case; the title-case spelling is
# for posts created before the template moved to sentence case and must keep
# working for those cycles' patch releases.
BLOG_FULL_CHANGES_HEADINGS = ("## Full list of changes", "## Full List of Changes")
MD013_DISABLE = "{/* markdownlint-disable MD013 */}"
MD013_ENABLE = "{/* markdownlint-enable MD013 */}"


def _insert_patch_section(content: str, *, version: Version, changes: list[_DocsChange]) -> str:
    """Insert a patch release section into the cycle's blog post.

    Patch sections sit in a markdownlint-disabled region right before the
    Full list of changes heading (either spelling - see
    ``BLOG_FULL_CHANGES_HEADINGS``): the first patch of a cycle creates the
    region, later patches append inside it (before its closing marker, i.e.
    after the earlier patch sections). Idempotent: a section for ``version``
    that is already on the post is left alone.
    """
    if f"## Release {version} " in content:
        return content
    now = datetime.datetime.now()
    section = "\n".join(
        [
            f"## Release {version} - {now:%B} {now.day}",
            "",
            *[c.msg for c in changes],
        ]
    )
    if MD013_ENABLE in content:
        return content.replace(MD013_ENABLE, f"{section}\n\n{MD013_ENABLE}", 1)
    heading = next((h for h in BLOG_FULL_CHANGES_HEADINGS if h in content), None)
    if heading is None:
        raise EsphomeReleaseError(f"Cannot find '{BLOG_FULL_CHANGES_HEADINGS[0]}' in the blog post")
    return content.replace(
        heading,
        f"{MD013_DISABLE}\n\n{section}\n\n{MD013_ENABLE}\n\n{heading}",
        1,
    )


def _merge_changes(content: str, changes: list[_DocsChange], *, beta: bool) -> str:
    """Merge new changelog lines into an existing page.

    Lines already on the page (matched by PR reference) are skipped, so the
    merge is idempotent. New non-dependency lines go into the Beta Changes
    block (created on demand; beta cuts only) and the All changes block;
    dependency lines go into the dependency block.
    """
    fresh = [c for c in changes if c.ref not in content]
    normal = [c.msg for c in fresh if not c.is_dependency]
    deps = [c.msg for c in fresh if c.is_dependency]

    def insert_before(marker: str, msgs: list[str], text: str) -> str:
        if marker not in text:
            raise EsphomeReleaseError(f"Cannot find '{marker}' in the changelog page")
        return text.replace(marker, "\n".join(msgs) + f"\n{marker}", 1)

    if normal and beta:
        empty_block = f"{BETA_CHANGES_START}\n{BETA_CHANGES_END}"
        if empty_block in content:
            content = content.replace(
                empty_block,
                f"{BETA_CHANGES_START}\n### Beta Changes\n\n{BETA_CHANGES_END}",
                1,
            )
        content = insert_before(BETA_CHANGES_END, normal, content)
    if normal:
        content = insert_before(ALL_CHANGES_END, normal, content)
    if deps:
        content = insert_before(DEPENDENCY_CHANGES_END, deps, content)
    return content


_BETA_CHANGES_BLOCK_RE = re.compile(
    re.escape(BETA_CHANGES_START) + r"(?s:.*?)" + re.escape(BETA_CHANGES_END) + r"\n\n?"
)


def _remove_beta_changes_block(content: str) -> str:
    """Drop the Beta Changes block at the stable release (no-op when absent)."""
    return _BETA_CHANGES_BLOCK_RE.sub("", content, count=1)


COMPONENTS_INDEX = "src/content/docs/components/index.mdx"

# An ImgTable row in the components index: ["Name", "/components/.../", ...],
_IMG_TABLE_ROW_RE = re.compile(r'^\["[^"]+"\s*,\s*"(?P<url>[^"]+)"')


def _index_rows(content: str) -> list[tuple[str, str]]:
    """``(page, row)`` pairs for every ImgTable row in a components index.

    ``page`` is the row's URL without its ``?query`` and ``#fragment`` and
    with one trailing slash, so rows that link to a platform section of an
    existing component page, or that dropped the slash, share its page.
    """
    rows = []
    for line in content.split("\n"):
        row = line.strip()
        match = _IMG_TABLE_ROW_RE.match(row)
        if match is not None:
            url = urlsplit(match.group("url"))
            page = urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") + "/", "", ""))
            rows.append((page, row))
    return rows


def _new_component_table_lines(base: Version) -> list[str]:
    """ImgTable rows for component pages added to the docs since ``base``.

    Compares the docs components index at the ``base`` release tag with the
    checked-out bump branch: a row whose page is not linked anywhere in the
    base index documents a component new this cycle, so it drafts the
    changelog's featured table. Comparing pages, not row text, skips rows that
    were only re-badged, renamed or moved, and rows that add a ``#platform``
    anchor on an already documented page. Rows are deduplicated by page (one
    component can be listed in several categories). A component whose URL
    changed still slips through, so the MANUAL marker stays on the page and
    the block gets curated by hand.
    """
    indexes: dict[str, str] = {}
    for ref in (str(base), "HEAD"):
        try:
            indexes[ref] = EsphomeDocsProject.run_git("show", f"{ref}:{COMPONENTS_INDEX}", fail_ok=True).decode()
        except EsphomeReleaseError:
            gprint(f"Could not read {COMPONENTS_INDEX} at {ref}, please fill in the featured components manually")
            return []

    seen = {page for page, _ in _index_rows(indexes[str(base)])}
    rows: list[str] = []
    for page, row in _index_rows(indexes["HEAD"]):
        if page in seen:
            continue
        seen.add(page)
        rows.append(row)
    return rows


BLOG_DIR = Path("src/content/docs/blog")


def _blog_slug(version: Version) -> str:
    """File stem of the cycle's release notes blog post (no patch component)."""
    return f"esphome-{version.major}-{version.minor}"


def _blog_post_url(path: Path) -> str:
    """Site-absolute URL of a blog post, derived from its path in the docs repo.

    Using the file's actual location (rather than recomputing the release
    date) means the link can never point somewhere the post is not, even if
    the post's date was adjusted by hand.
    """
    rel = path.relative_to(EsphomeDocsProject.path / BLOG_DIR)
    return "/blog/" + "/".join([*rel.parts[:-1], rel.stem]) + "/"


def _find_blog_post(version: Version) -> Path | None:
    """Locate the cycle's release notes blog post, whatever date it carries.

    Should the slug somehow exist under several dates, the newest wins,
    mirroring the docs repo's ``generate_release_notes.py``.
    """
    matches = sorted((EsphomeDocsProject.path / BLOG_DIR).glob(f"*/*/*/{_blog_slug(version)}.mdx"))
    return matches[-1] if matches else None


def _prompt_blog_date(version: Version) -> datetime.date:
    """The blog post's date: the release Wednesday, confirmed by the user."""
    default = release_date(version.major, version.minor)
    while True:
        raw = click.prompt("Blog post date (the release Wednesday)", default=default.isoformat())
        try:
            return datetime.date.fromisoformat(raw)
        except ValueError:
            gprint(f"Invalid date {raw!r}, expected YYYY-MM-DD")


BLOG_TEMPLATE = Path("script/blog_post_template.mdx")

# The line rows are inserted after when drafting the featured components table.
_IMG_TABLE_OPEN = "<ImgTable items={[\n"


def _render_blog_post(version: Version, *, date: datetime.date, featured: list[str]) -> str:
    """Fill the docs repo's blog post template for this cycle.

    The template (``script/blog_post_template.mdx`` in the docs checkout)
    carries the frontmatter and marker-delimited narrative sections; here only
    the version, date and path placeholders are filled, plus the featured
    components table drafted from the index diff. The narrative sections,
    ``{TAGLINE}`` and ``{DESCRIPTION}`` are filled straight afterwards by
    :func:`_generate_release_notes`.
    """
    template_path = EsphomeDocsProject.path / BLOG_TEMPLATE
    if not template_path.exists():
        raise EsphomeReleaseError(f"Blog post template {BLOG_TEMPLATE} not found in the docs checkout")
    stable = version.replace(patch=0, beta=0, dev=False)
    content = template_path.read_text()
    tokens = {
        "{VERSION}": str(stable),
        "{DATE}": date.isoformat(),
        "{BLOG_PATH}": f"blog/{date:%Y/%m/%d}/{_blog_slug(version)}",
    }
    for token, value in tokens.items():
        content = content.replace(token, value)
    if featured:
        if _IMG_TABLE_OPEN in content:
            rows = "".join(f"  {row}\n" for row in featured)
            content = content.replace(_IMG_TABLE_OPEN, _IMG_TABLE_OPEN + rows, 1)
        else:
            gprint(
                "Featured components table not found in the blog post template, please add the drafted rows manually"
            )
    return content


# The docs repo's release notes generator. Run without arguments beyond the
# version it discovers the cycle's PRs and writes the AI prompts; with
# ``--assemble`` it fills the blog post's narrative sections from the AI's
# responses. ``--blog-only`` keeps it off the changelog page, which the cut
# writes itself (see :func:`_docs_insert_changelog`).
RELEASE_NOTES_SCRIPT = "script/generate_release_notes.py"

# The prompt files the generator writes, answered in this order. Missing ones
# are skipped: not every cycle has, say, undocumented API changes to describe.
# The companion summary comes last because it summarises the other prompts'
# responses for newcomers, so it must stay last.
RELEASE_NOTES_PROMPTS = (
    "overview_and_highlights.txt",
    "breaking_changes.txt",
    "contributors.txt",
    "companion_summary.txt",
)

# The CLI that answers the generated prompts, writing its responses into the
# generator's cache directory for ``--assemble`` to pick up.
CLAUDE_CLI = "claude"

# The read-only shell commands (plus mkdir for the response directory) the CLI
# may run while answering a prompt. They are passed explicitly so the run does
# not depend on the allow rules in the personal Claude settings of whoever cuts
# the release. ``find`` is deliberately left out: ``-delete`` and ``-exec``
# make it more than read-only.
CLAUDE_ALLOWED_TOOLS: tuple[str, ...] = (
    "Bash(ls:*)",
    "Bash(grep:*)",
    "Bash(cat:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
    "Bash(wc:*)",
    "Bash(jq:*)",
    "Bash(mkdir:*)",
)


def _run_docs_command(*args: str, on_line: Callable[[str], None] | None = None) -> bool:
    """Run a command in the docs checkout; report a failure instead of raising.

    The release notes pass is best effort - the prompts, the AI and the
    assembly can each fail on their own, and the CLI answering the prompts may
    not even be installed - and none of it is worth aborting a cut over, since
    the post can always be written by hand.
    """
    extra = {} if on_line is None else {"on_line": on_line}
    try:
        EsphomeDocsProject.run_command(*args, live=True, fail_ok=True, **extra)
    except (EsphomeReleaseError, OSError) as err:
        gprint(f"Running {args[0]} failed: {err}", fg="red")
        return False
    return True


def _generate_release_notes(version: Version) -> None:
    """Fill the new blog post's narrative sections, tagline and description.

    Runs the four steps documented in the docs repo's
    ``generate_release_notes.py``: discover the cycle's PRs and write the AI
    prompts, answer the content prompts with the Claude CLI, answer the
    companion summary prompt (which turns those responses into a short
    newcomer-friendly summary placed at the top of the post), then assemble
    everything into the blog post created just before this. Doing it here
    means the post is complete - not a skeleton of markers - by the time the
    cut asks whether it looks correct.

    Stops at the first failing step, leaving the post's markers and
    placeholders in place for a manual pass.
    """
    stable = version.replace(patch=0, beta=0, dev=False)
    gprint(f"Generating the release notes for {stable}")
    if not _run_docs_command(sys.executable, RELEASE_NOTES_SCRIPT, str(stable)):
        return
    prompts_dir = Path("script") / "cache" / str(stable) / "prompts"
    for name in RELEASE_NOTES_PROMPTS:
        prompt = prompts_dir / name
        if not (EsphomeDocsProject.path / prompt).exists():
            gprint(f"No {name} prompt was generated, skipping it")
            continue
        gprint(f"Answering {name} with {CLAUDE_CLI}")
        # stream-json (which needs --verbose with -p) makes the CLI emit events
        # as it works, where plain -p stays silent until done; ClaudeProgress
        # renders them so the cut visibly makes progress.
        with ClaudeProgress() as progress:
            answered = _run_docs_command(
                CLAUDE_CLI,
                "--permission-mode",
                "acceptEdits",
                "--allowedTools",
                ",".join(CLAUDE_ALLOWED_TOOLS),
                "--output-format",
                "stream-json",
                "--verbose",
                "--include-partial-messages",
                "-p",
                f"Read {prompt} and follow the instructions in it.",
                on_line=progress.feed,
            )
        if not answered:
            return
    _run_docs_command(sys.executable, RELEASE_NOTES_SCRIPT, str(stable), "--assemble", "--blog-only")


def _docs_update_blog_post(*, version: Version, base: Version) -> tuple[str | None, Path | None]:
    """Create or refresh the cycle's release notes blog post.

    The first beta creates the skeleton (the date defaults to the release
    Wednesday and is confirmed by the user) and hands it to
    :func:`_generate_release_notes` to be written; later cuts find the post
    already in the tree via the merge/branch they were cut from. Any
    placeholder the generator left behind is called out before the post is
    reviewed. Betas carry the beta notice, the stable release removes it, and
    patch releases append their "Release x.y.z" section to the post (see
    :func:`_insert_patch_section`).
    Afterwards ``script/bump-version.py`` is re-run so the docs repo rewrites
    ``data/version.json`` with the post's URL as ``blog_url`` (the version
    bump itself ran before this post existed).

    Returns ``(url, path to review)``: the post's URL, and its path when the
    cut wrote something a human should look at (a post created this cut, or a
    patch section just inserted) - ``None`` when there is nothing new to read.
    Nothing is committed here: :func:`_docs_insert_changelog` shows the post
    and the changelog page together and commits once the user is happy, so a
    post nobody has read yet can never end up in the release.

    The URL is ``None``, with nothing touched, when no post exists and this
    isn't a first-beta cut (cycles from before release notes moved to the
    blog), leaving ``blog_url`` pointing at the newest published post.
    """
    branch_name = _bump_branch_name(version)
    with EsphomeDocsProject.workon(branch_name):
        path = _find_blog_post(version)
        created = False
        if path is None:
            if version.beta != 1:
                gprint(f"No release notes blog post for {version}, skipping")
                return None, None
            date = _prompt_blog_date(version)
            path = EsphomeDocsProject.path / BLOG_DIR / f"{date:%Y/%m/%d}" / f"{_blog_slug(version)}.mdx"
            path.parent.mkdir(parents=True, exist_ok=True)
            featured = _new_component_table_lines(base)
            path.write_text(_render_blog_post(version, date=date, featured=featured))
            created = True
            gprint(f"Created release notes blog post {path.name}")
            _generate_release_notes(version)

        content = path.read_text()
        if "{TAGLINE}" in content or "{DESCRIPTION}" in content:
            gprint(
                "Fill in the {TAGLINE} and {DESCRIPTION} placeholders manually",
                fg="red",
            )
            gprint(
                "Keep the tagline plain language with no jargon or abbreviations, "
                'e.g. "Faster builds and encrypted updates", not '
                '"Faster builds and encrypted OTA"',
                fg="red",
            )
        review = created
        if version.patch > 0 and not version.beta:
            changes = _docs_changes(version=version, base=base)
            patched = _insert_patch_section(content, version=version, changes=changes)
            review = review or patched != content
            content = patched
        content = _with_beta_notice(content) if version.beta else _without_beta_notice(content)
        path.write_text(content)

        # The docs repo derives blog_url in data/version.json from the newest
        # post in the tree; re-run the bump so it sees the post just written.
        EsphomeDocsProject.run_command("script/bump-version.py", str(version))

        return _blog_post_url(path), (path if review else None)


def _render_changelog_page(changelog_version: Version, blog_url: str) -> str:
    """The skeleton of a fresh changelog page: header and a link to the blog.

    The narrative release notes live in the blog post; this page only carries
    the generated full list of changes appended by the cut.
    """
    month = f"{datetime.date(changelog_version.major, changelog_version.minor, 1):%B}"
    return (
        "---\n"
        f'description: "Changelog for ESPHome {changelog_version}."\n'
        f'title: "ESPHome {changelog_version} - {month} {changelog_version.major}"\n'
        "pagefind: false\n"
        f'slug: "changelog/{changelog_version}"\n'
        "---\n"
        "\n"
        f"Read the [ESPHome {changelog_version} release notes]({blog_url}) on the blog for the release\n"
        "overview, feature highlights, upgrade checklist, and breaking changes.\n"
    )


def _changelog_page_path(version: Version) -> Path:
    """Path of the cycle's changelog page (always the ``.0`` stable name)."""
    changelog_version = version.replace(patch=0, beta=0, dev=False)
    return EsphomeDocsProject.path / "src" / "content" / "docs" / "changelog" / f"{changelog_version}.mdx"


def _ensure_changelog_page(*, version: Version, blog_url: str | None) -> bool:
    """Create the cycle's changelog page skeleton if it doesn't exist yet.

    Only the first beta actually creates the page; later betas, the stable
    release and patch releases find it already present and leave it alone.
    Returns whether the page was created.
    """
    path = _changelog_page_path(version)
    if path.exists():
        return False
    if blog_url is None:
        raise EsphomeReleaseError("Cannot create the changelog page without a release notes blog post")
    changelog_version = version.replace(patch=0, beta=0, dev=False)
    path.write_text(_render_changelog_page(changelog_version, blog_url))
    return True


def _docs_insert_changelog(*, version: Version, base: Version):
    """Write the cycle's release notes and changelog page, review, then commit.

    Both pages are written before anything is shown, so the user reviews the
    finished pair in one pass and nothing reaches a commit unread.
    """
    blog_url, blog_review = _docs_update_blog_post(version=version, base=base)
    branch_name = _bump_branch_name(version)
    if version.patch > 0 and not version.beta:
        # A patch's release notes go onto the cycle's blog post (handled
        # above); the changelog page only carries the .0 release's full list.
        with EsphomeDocsProject.workon(branch_name):
            if blog_review is not None:
                open_vscode(str(blog_review))
                confirm("Does the release notes blog post look correct?")
            EsphomeDocsProject.commit(f"Update release notes blog post for {version}", ignore_empty=True)
        return
    with EsphomeDocsProject.workon(branch_name):
        changelog_path = _changelog_page_path(version)
        if _ensure_changelog_page(version=version, blog_url=blog_url):
            gprint(f"Created changelog page {changelog_path.name}")

        content = changelog_path.read_text()
        changes = _docs_changes(version=version, base=base)

        if FULL_CHANGES_HEADING not in content:
            content = _append_full_changes_block(content, changes)
        else:
            content = _merge_changes(content, changes, beta=version.beta > 0)

        if version.beta:
            content = _with_beta_notice(content)
        else:
            content = _remove_beta_changes_block(content)
            content = _without_beta_notice(content)

        changelog_path.write_text(content)
        gprint(f"Changelog written to {changelog_path.name}")

        if blog_review is not None:
            open_vscode(str(blog_review), str(changelog_path))
            confirm("Do the release notes and changelog page look correct?")
        else:
            open_vscode(str(changelog_path))
            confirm("Does the changelog page look correct?")
        # One commit: ``commit`` stages the whole tree, so splitting the post
        # and the page apart here would only produce an empty second commit.
        if blog_url is None:
            EsphomeDocsProject.commit(f"Update changelog for {version}")
        else:
            EsphomeDocsProject.commit(f"Update release notes for {version}")


def _docs_update_supporters(*, version: Version):
    branch_name = _bump_branch_name(version)
    gprint("Updating supporters")
    with EsphomeDocsProject.workon(branch_name):
        docs.gen_supporters()
        EsphomeDocsProject.commit(f"Update supporters for {version}", ignore_empty=True)


def cut_beta_release(version: Version) -> Version:
    if not version.beta:
        raise EsphomeReleaseError("Must be beta release!")

    base = _prompt_base_version(version)
    _check_open_milestone_prs(version, block=False)
    _check_linked_docs_prs(version)
    update_local_copies()
    propagate_docs_current_branch()

    # Commits that were cherry-picked
    cherry_picked = []

    if version.beta == 1:
        gprint("Creating first beta version using merge")
        dev_str = click.prompt(
            "Please enter next dev version (what will be seen on dev branches after release)",
            default=str(version.next_dev_version),
        )
        dev = Version.parse(dev_str)

        for proj in [EsphomeProject, EsphomeDocsProject]:
            _strategy_merge(proj, version, base=Branch.BETA, head=Branch.DEV)

            gprint(f"Updating dev version number to {dev}")
            with proj.workon(Branch.DEV):
                proj.bump_version(dev)
    else:
        gprint("Creating next beta version using cherry-pick")
        for proj in [EsphomeProject, EsphomeDocsProject]:
            cherry_picked.extend(_strategy_cherry_pick(proj, version, base=Branch.BETA))
    _docs_insert_changelog(version=version, base=base)
    _docs_update_supporters(version=version)

    _confirm_correct()
    _create_prs(version=version, base=base, target_branch=Branch.BETA)
    _ensure_cycle_milestone(version)
    if version.beta == 1:
        # Beta is now being cut, so the milestone is due on release day: the
        # third Wednesday of the month.
        _set_cycle_milestone_due(version, release_date(version.major, version.minor))
        # dev is now the next cycle, so open its milestone right away.
        _open_next_cycle_milestone(version)
        # The previous month's patch line is done; close its leftover milestones.
        _close_previous_month_patch_milestones(version)
        # The merge already brought every merged milestone PR into the release;
        # drop them from the milestone so later betas don't re-cherry-pick them.
        _clear_merged_prs_from_cycle_milestone(version)
    _mark_cherry_picked(cherry_picked)

    if version.beta == 1:
        for proj in [EsphomeProject, EsphomeDocsProject]:
            with proj.workon(Branch.DEV):
                proj.push()
    return base


def cut_release(version: Version) -> Version:
    if version.beta or version.dev:
        raise EsphomeReleaseError("Must be full release!")

    base = _prompt_base_version(version)
    _check_open_milestone_prs(version, block=True)
    _check_linked_docs_prs(version)
    update_local_copies()
    propagate_docs_current_branch()

    # Commits that were cherry-picked
    cherry_picked = []

    if version.patch == 0:
        gprint("Creating first release version using merge + cherry-pick")
        for proj in [EsphomeProject, EsphomeDocsProject]:
            cherry_picked.extend(_strategy_merge_then_cherry_pick(proj, version, base=Branch.STABLE, head=Branch.BETA))
    else:
        gprint("Creating next full release using cherry-pick")
        for proj in [EsphomeProject, EsphomeDocsProject]:
            cherry_picked.extend(_strategy_cherry_pick(proj, version, base=Branch.STABLE))
    _docs_insert_changelog(version=version, base=base)
    _docs_update_supporters(version=version)

    _confirm_correct()
    _create_prs(version=version, base=base, target_branch=Branch.STABLE)
    _close_cycle_milestone(version=version, next_version=version.next_patch_version)
    _mark_cherry_picked(cherry_picked)
    return base


def _merge_release_pr(*, proj: Project, version: Version, head_branch: BranchType):
    prs = proj.get_pr_by_title(title=str(version), head=_bump_branch_name(version), base=head_branch)
    release_pr = None
    if not prs:
        require_interactive(f"no release PR found for {proj.shortname} {version}")
        confirm(f"No release PRs found for {proj.shortname}, please verify it has been merged.")
    elif len(prs) == 1:
        release_pr = prs[0]
    else:
        require_interactive(
            f"multiple release PRs found for {proj.shortname} {version}: " + ", ".join(pr.html_url for pr in prs)
        )
        gprint("Found multiple release PRs. Please select the matchin one")
        for i, pr in enumerate(prs, start=1):
            gprint(f" [{i}] #{pr.number} by @{pr.user.login} ({pr.html_url})")
        gprint(f" [{len(prs) + 1}] Auto-merge none")
        num = (
            int(
                click.prompt(
                    f"Please select release PR for {proj.shortname}",
                    type=click.Choice([str(i + 1) for i in range(len(prs) + 1)]),
                )
            )
            - 1
        )
        release_pr = None if num == len(prs) else prs[num]

    if release_pr is not None and release_pr.state == "open":
        success = release_pr.merge(merge_method="merge")
        if not success:
            require_interactive(f"merging the {proj.shortname} release PR failed: {release_pr.html_url}")
            confirm("Merging failed, please check and confirm when ready")


def _publish_release(
    *,
    version: Version,
    base: Version,
    head_branch: BranchType,
    prerelease: bool,
    projects: list[Project],
    confirmed: bool = False,
):
    update_local_copies()
    if not confirmed:
        confirm(f"Publish version {version}?")
    for proj in projects:
        # For first beta or first main release, use link instead of generating changelog for EsphomeProject
        if use_website_link_for_release(version, is_primary_project=proj == EsphomeProject):
            gprint(f"Using website link for {proj.shortname} changelog (first beta/main release)")
            changelog_md = changelog_website_url(version)
        else:
            changelog_md = changelog.generate(
                project=proj,
                base=f"{base}",
                base_version=base,
                head=_bump_branch_name(version),
                head_version=version,
                prerelease=prerelease,
                gh_release=True,
                with_sections=False,
            )

            # If changelog is too long, replace with a link to website
            if changelog_too_long(changelog_md):
                gprint(f"Changelog too long ({len(changelog_md)} chars), replacing with website link")
                changelog_md = changelog_website_url(version)

        _merge_release_pr(proj=proj, version=version, head_branch=head_branch)
        with proj.workon(head_branch):
            proj.pull()
            proj.create_release(version, prerelease=prerelease, body=changelog_md)


def publish_beta_release(
    version: Version,
    projects: list[Project],
    *,
    base: Version | None = None,
    confirmed: bool = False,
):
    if not version.beta:
        raise EsphomeReleaseError("Must be beta release!")

    if base is None:
        base = _prompt_base_version(version)
    _publish_release(
        version=version,
        base=base,
        head_branch=Branch.BETA,
        prerelease=True,
        projects=projects,
        confirmed=confirmed,
    )
    for proj in projects:
        with proj.workon(Branch.DEV):
            proj.pull()
            proj.merge_keeping_tree(Branch.BETA)
            proj.push()


def publish_release(
    version: Version,
    projects: list[Project],
    *,
    base: Version | None = None,
    confirmed: bool = False,
):
    if version.beta or version.dev:
        raise EsphomeReleaseError("Must be full release!")

    if base is None:
        base = _prompt_base_version(version)
    _publish_release(
        version=version,
        base=base,
        head_branch=Branch.STABLE,
        prerelease=False,
        projects=projects,
        confirmed=confirmed,
    )
    for proj in projects:
        with proj.workon(Branch.BETA):
            proj.pull()
            proj.merge(Branch.STABLE, ff_only=True)
            proj.push()
        with proj.workon(Branch.DEV):
            proj.pull()
            proj.merge_keeping_tree(Branch.STABLE)
            proj.push()


def _confirm_correct():
    confirm(click.style("Please confirm everything is correct", fg="red"))
