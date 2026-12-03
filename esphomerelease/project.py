import contextlib
import functools
import os
import re
import sys
import time
from pathlib import Path

import click
import github3.exceptions
import pexpect
from github3.issues.issue import Issue
from github3.issues.milestone import Milestone
from github3.pulls import PullRequest
from github3.repos.repo import Repository

from . import util
from .cherry_pick_override import (
    CherryPickOverride,
    mentions_unstructured_override,
    override_for_branch,
    parse_overrides,
)
from .config import CONFIG
from .exceptions import EsphomeReleaseError
from .github import app_git_env, app_mode_enabled, get_session
from .model import Branch, BranchType, Version
from .util import confirm, execute_command, gprint, process_asynchronously, require_interactive


def _issue_pr_merged_at(issue: Issue) -> str | None:
    """Merge timestamp of the PR behind an issue, from the issue payload.

    The issues listing embeds a ``pull_request`` block (with ``merged_at``)
    for issues that are pull requests, so both "is this a PR" and "is it
    merged" can be answered without any extra API request. Returns ``None``
    for plain issues and for unmerged PRs.
    """
    urls = issue.pull_request_urls or {}
    return urls.get("merged_at")


def _issue_is_pr(issue: Issue) -> bool:
    """Whether an issue from a listing is a pull request (no API call)."""
    return issue.pull_request_urls is not None


def _issue_is_cherry_picked(issue: Issue) -> bool:
    """Whether the issue carries the ``cherry-picked`` label (no API call).

    Uses the labels embedded in the issue listing payload instead of the
    ``issue.labels()`` method, which hits the API once per issue.
    """
    return any(label.name == "cherry-picked" for label in issue.original_labels)


class Project:
    # Safety bound on the closed-PR scan used to recover milestone PRs GitHub's
    # index dropped (see _recover_drifted_milestone_prs). A cycle's milestone
    # PRs cluster within days, so a few hundred recent closed PRs always covers
    # a patch/beta window; the cap just stops a runaway scan.
    MILESTONE_SCAN_LIMIT = 500

    def __init__(
        self,
        *,
        path: str,
        shortname: str,
        repo_name: str | None = None,
        stable_branch: str | None = None,
        beta_branch: str | None = None,
        dev_branch: str | None = None,
        back_merge_paths: tuple[str, ...] = (),
    ):
        # Repo-relative files or directories whose release-branch version the dev back-merge carries
        self.back_merge_paths: tuple[str, ...] = back_merge_paths

        # The name on the remote
        self._repo_name: str | None = repo_name
        self.shortname: str = shortname
        self._repo: Repository | None = None

        # A cache or
        self.pr_cache: dict[int, PullRequest] = {}

        # The current branch so we don't have to go through git
        self.branch: str | None = None

        # Path of the repo
        self.path: Path = Path(path)
        assert self.path.is_dir(), f"Project dir {self.path} does not exist"

        # The branch we have frozen on with .workon()
        self._freeze_branch: str | None = None

        self._branch_lookup: dict[Branch, str] = {}
        if stable_branch is not None:
            self._branch_lookup[Branch.STABLE] = stable_branch
        if beta_branch is not None:
            self._branch_lookup[Branch.BETA] = beta_branch
        if dev_branch is not None:
            self._branch_lookup[Branch.DEV] = dev_branch

    @property
    def name(self) -> str | None:
        return self._repo_name

    def lookup_branch(self, branch: str | Branch) -> str:
        if isinstance(branch, Branch):
            return self._branch_lookup[branch]
        return branch

    @property
    def repo(self) -> Repository:
        """Return the repository as a git object"""
        # Load lazily
        if self._repo is None:
            self._repo = get_session().repository("esphome", self._repo_name)
        return self._repo

    def get_pr(self, pr: int) -> PullRequest:
        """Get a PR by number (and cache it)."""
        if pr not in self.pr_cache:
            self.pr_cache[pr] = self.repo.pull_request(pr)
        return self.pr_cache[pr]

    def get_prs(self, numbers: list[int]) -> list[PullRequest]:
        """Get multiple PRs by number, fetching uncached ones in parallel."""
        missing = list(dict.fromkeys(n for n in numbers if n not in self.pr_cache))
        if missing:
            jobs = [functools.partial(self.repo.pull_request, n) for n in missing]
            for pull in process_asynchronously(jobs, "Fetching PRs"):
                self.pr_cache[pull.number] = pull
        return [self.pr_cache[n] for n in numbers]

    def _milestone_pr_issues(self, milestone: Milestone, state: str) -> list[Issue]:
        """List the issues on a milestone that are pull requests.

        Judged from the listing payload alone — no per-issue API requests.
        """
        return [issue for issue in self.repo.issues(milestone=milestone.number, state=state) if _issue_is_pr(issue)]

    def get_pr_by_title(
        self,
        *,
        title: str,
        head: BranchType | None = None,
        base: BranchType | None = None,
    ) -> list[PullRequest]:
        if head is not None:
            head = self.lookup_branch(head)
        if base is not None:
            base = self.lookup_branch(base)

        res = []
        for pr in self.repo.pull_requests(head=head, base=base):
            self.pr_cache[pr.number] = pr
            if pr.title == title:
                res.append(pr)
        return res

    def get_milestone_by_title(self, title: str) -> Milestone | None:
        """Get a milestone by title."""
        seen = []
        for ms in self.repo.milestones(state="open"):
            if ms.title == title:
                return ms

            seen.append(ms.title)

        return None

    def get_open_milestones(self) -> list[Milestone]:
        """Get all open milestones."""
        return list(self.repo.milestones(state="open"))

    def create_milestone(self, title: str, *, due_on: str | None = None) -> Milestone:
        return self.repo.create_milestone(title, due_on=due_on)

    def ensure_milestone(self, title: str, *, due_on: str | None = None) -> Milestone:
        """Get the open milestone with ``title``, creating it if missing.

        GitHub rejects duplicate milestone titles with a 422, so a milestone
        that was already created (e.g. manually) must be looked up, not
        re-created. If ``due_on`` is given and the existing milestone is due on
        a different day (or has no due date), it is corrected.
        """
        milestone = self.get_milestone_by_title(title)
        if milestone is None:
            return self.create_milestone(title, due_on=due_on)
        if due_on is not None:
            # GitHub normalizes due_on to midnight US/Pacific, so the returned
            # timestamp never matches the one sent; compare calendar days only.
            wanted_day = due_on.split("T", 1)[0]
            actual_day = milestone.due_on.date().isoformat() if milestone.due_on is not None else None
            if actual_day != wanted_day:
                milestone.update(due_on=due_on)
        return milestone

    def add_prs_to_milestone(self, numbers: list[int], title: str) -> Milestone:
        """Put the PRs/issues ``numbers`` on the milestone ``title``, creating it if missing."""
        target = self.ensure_milestone(title)
        for number in numbers:
            self.repo.issue(number).edit(milestone=target.number)
        return target

    def get_open_prs_for_milestone(self, milestone: Milestone) -> list[PullRequest]:
        """Get all open PRs assigned to a milestone."""
        if milestone is None:
            return []

        issues = self._milestone_pr_issues(milestone, "open")
        return self.get_prs([issue.number for issue in issues])

    def move_open_prs_to_milestone(self, milestone: Milestone | None, target_title: str) -> list[Issue]:
        """Move every open PR on ``milestone`` onto the ``target_title`` milestone.

        Used when a cut goes ahead with PRs still open on the milestone it is
        about to close: parking them on the next milestone keeps them on the
        board instead of losing them behind a closed one. The target is only
        created when there is something to move.
        """
        if milestone is None:
            return []

        issues = self._milestone_pr_issues(milestone, "open")
        if not issues:
            return []

        target = self.ensure_milestone(target_title)
        for issue in issues:
            issue.edit(milestone=target.number)
        return issues

    def get_next_beta_prs_for_milestone(self, milestone: Milestone) -> list[PullRequest]:
        """Get merged PRs in a milestone that haven't been cherry-picked yet.

        These are the PRs :meth:`cherry_pick_from_milestone` would pick at the
        next beta cut, sorted by merge time (the order they would be applied).
        """
        if milestone is None:
            return []

        numbers = [
            issue.number
            for issue in self._milestone_pr_issues(milestone, "closed")
            if _issue_pr_merged_at(issue) is not None and not _issue_is_cherry_picked(issue)
        ]
        return sorted(self.get_prs(numbers), key=lambda pr: pr.merged_at)

    def _find_drifted_milestone_prs(self, milestone: Milestone, known: set) -> list[Issue]:
        """Identify milestone PRs GitHub's issues index silently dropped.

        ``repo.issues(milestone=...)`` — and the search API — can omit PRs whose
        own ``milestone`` field points here, an index that lags the PR record
        (observed 2026-07: the 2026.7.1 listing returned 35 of the 39 PRs
        actually on the milestone, silently dropping 4 merged patch PRs from the
        cut). The milestone's own counters stay correct, so a shortfall of the
        closed listing against ``closed_issues`` triggers a bounded scan of
        closed PRs that trusts each PR's own milestone (the reliable source) to
        find the ones the index dropped. ``known`` is the set of PR numbers the
        index already returned. Returns the missing PRs as issues (may be fewer
        than the shortfall if the scan hits its cap — the caller warns).
        """
        missing = milestone.closed_issues - len(known)
        if missing <= 0:
            return []

        found: list[Issue] = []
        scanned = 0
        for pull in self.repo.pull_requests(state="closed", sort="updated", direction="desc"):
            if len(found) >= missing or scanned >= self.MILESTONE_SCAN_LIMIT:
                break
            scanned += 1
            if pull.number in known:
                continue
            # github3 leaves a pull's milestone as the raw JSON dict.
            pull_milestone = pull.milestone
            if pull_milestone is None or pull_milestone["number"] != milestone.number:
                continue
            # pull_requests() only yields PRs, so this number is always a PR.
            found.append(self.repo.issue(pull.number))
        return found

    def _resolve_milestone_index_drift(self, milestone: Milestone) -> list[Issue]:
        """Hand milestone PRs the index dropped to the user to cherry-pick.

        On a shortfall (see :meth:`_find_drifted_milestone_prs`), print the
        missing PRs with ready-to-run ``git cherry-pick`` commands and drop into
        a subshell so the user applies them, resolves any conflicts and confirms
        — the same manual flow used when a cherry-pick or merge conflicts,
        rather than hard-aborting the cut. Returns the identified PRs as issues
        so the caller labels them cherry-picked alongside the auto-picked ones.
        """
        # Count all closed issues the index returned (PRs and plain issues) so a
        # plain issue on the milestone isn't mistaken for a dropped PR.
        known = {issue.number for issue in self.repo.issues(milestone=milestone.number, state="closed")}
        missing = milestone.closed_issues - len(known)
        if missing <= 0:
            return []

        drifted = self._find_drifted_milestone_prs(milestone, known)
        pulls = self.get_prs([issue.number for issue in drifted])
        indexed = milestone.closed_issues - missing
        lines = [
            (
                f"Milestone '{milestone.title}' reports {milestone.closed_issues} "
                f"closed PR(s) but GitHub's milestone index only listed {indexed}."
            ),
            (
                f"{missing} PR(s) are missing from the cut due to milestone index "
                "drift (the PRs carry the milestone but the index dropped them)."
            ),
            "",
            "Cherry-pick the missing PR(s) into this branch:",
        ]
        lines.extend(f"    git cherry-pick {pull.merge_commit_sha}    # #{pull.number} {pull.title}" for pull in pulls)
        if len(drifted) < missing:
            lines.append("")
            lines.append(
                f"WARNING: only identified {len(drifted)} of {missing} missing "
                f"PR(s); open the '{milestone.title}' milestone on GitHub, find "
                "any others (their own milestone is set) and cherry-pick them too."
            )
        require_interactive("milestone index drift needs manual cherry-picks\n" + "\n".join(lines))
        lines += [
            "",
            " - resolve any conflicts, then git add . && git commit",
            " - confirm every missing PR is now cherry-picked in",
            " - exit the shell with Ctrl+D",
        ]
        self._spawn_subshell(run="git log --oneline -15", print_lines=lines)
        return drifted

    def cherry_pick_from_milestone(self, milestone: Milestone | None, target_branch: str | None = None) -> list[Issue]:
        """Cherry-pick all PRs in a milestone to the current branch.

        ``target_branch`` is the release branch the picks land on; it selects
        which ``release-cherry-pick`` override (if any) in a PR body applies.

        Returns a list of the found PRs (as Issue objects)
        """
        if milestone is None:
            return []

        listed = self._milestone_pr_issues(milestone, "closed")
        pick_issues: list[Issue] = []

        for issue in listed:
            # Merged state and labels come from the issue listing payload;
            # only the PRs that will actually be picked are fetched (in
            # parallel, for their merge_commit_sha) below.
            if _issue_pr_merged_at(issue) is None:
                log = click.style(
                    f"Not merged yet: {issue.title}\nIf you want to add it please merge it manually then confirm.",
                    fg="yellow",
                )
                require_interactive(f"merge '{issue.title}' (#{issue.number}) or take it off the milestone")
                while not click.confirm(log):
                    pass
                continue

            if _issue_is_cherry_picked(issue):
                # Expected for every PR already in an earlier beta of the
                # cycle, so it is not worth reporting.
                continue

            pick_issues.append(issue)

        pulls = self.get_prs([issue.number for issue in pick_issues])
        to_pick = sorted(zip(pulls, pick_issues, strict=True), key=lambda obj: obj[0].merged_at)

        # Resolve (and confirm) every override up front so the picks themselves
        # run unattended, apart from conflict subshells.
        resolved = [self._resolve_pick_sha(pull, target_branch) for pull, _ in to_pick]

        for (pull, _), sha in zip(to_pick, resolved, strict=True):
            note = " (override from PR body)" if sha != pull.merge_commit_sha else ""
            gprint(f"Cherry picking {pull.title}: {sha}{note}")

        # A conflicting PR can be dropped from the milestone instead of fixed;
        # it is then left out of the cut (and not labelled cherry-picked).
        picked = [
            issue
            for (pull, issue), sha in zip(to_pick, resolved, strict=True)
            if self.cherry_pick(sha, pull=pull, issue=issue)
        ]
        # Any PRs the milestone index silently dropped are handled by hand in a
        # subshell (they land after the auto-picked ones, before the version bump).
        drifted = self._resolve_milestone_index_drift(milestone)
        return picked + drifted

    def _resolve_pick_sha(self, pull: PullRequest, target_branch: str | None) -> str:
        """Pick the commit to cherry-pick for ``pull``.

        This is the PR's merge commit unless its body carries a
        ``release-cherry-pick`` override for ``target_branch`` that passes
        :meth:`_verify_override` and is confirmed by the release manager.
        """
        merge_sha = pull.merge_commit_sha
        body = pull.body
        what = f"#{pull.number} {pull.title} ({pull.html_url})"
        parsed = parse_overrides(body)

        if parsed.errors:
            lines = "\n".join(f" - {error}" for error in parsed.errors)
            gprint(
                f"Invalid release-cherry-pick block in {what}:\n{lines}\n"
                "All overrides in this PR are ignored; the merge commit will be used.",
                fg="red",
            )
            require_interactive(f"invalid release-cherry-pick block in {what}:\n{lines}")
            confirm("Acknowledge?")
            return merge_sha

        if target_branch is None and parsed.overrides:
            gprint(
                f"{what} has a release-cherry-pick override but no target branch is known, so it is ignored.",
                fg="yellow",
            )
            require_interactive(f"{what} has an override but no target branch is known")
            confirm("Acknowledge?")
            return merge_sha

        override = override_for_branch(parsed, target_branch) if target_branch is not None else None
        if override is None:
            if mentions_unstructured_override(body):
                gprint(
                    f"{what}: the body mentions a replacement commit in prose; use a "
                    "release-cherry-pick block, see NOTES.md; check the PR body before continuing.",
                    fg="yellow",
                )
                require_interactive(f"{what} mentions a replacement commit in prose; check the PR body")
                confirm("Acknowledge?")
            return merge_sha

        return override.commit if self._verify_override(pull, override) else merge_sha

    def _git_ok(self, *args: str) -> bool:
        """Run a git command that is allowed to fail; True when it succeeded."""
        try:
            self.run_git(*args, fail_ok=True, silent=True)
        except EsphomeReleaseError:
            return False
        return True

    def _verify_override(self, pull: PullRequest, override: CherryPickOverride) -> bool:
        """Check an override commit and ask the release manager to accept it.

        The SHA comes from an editable PR body, so it is untrusted: it is
        fetched, shape-checked, and shown next to the PR's merged change before
        a default-No confirmation. Returns True only if the override is accepted.
        """
        commit = override.commit
        merge_sha = pull.merge_commit_sha

        # A failed fetch is fine if the commit is already present locally.
        self._git_ok("fetch", "origin", commit)
        if not self._git_ok("cat-file", "-e", f"{commit}^{{commit}}"):
            gprint(f"Override commit {commit} for #{pull.number} could not be found locally or on origin.", fg="red")
            require_interactive(f"override commit {commit} for #{pull.number} not found")
            confirm("Acknowledge?")
            return False

        parents = self.run_git("rev-list", "--parents", "-n", "1", commit, silent=True).decode().split()[1:]
        if len(parents) != 1:
            gprint(f"Override commit {commit} for #{pull.number} is not a single non-merge commit.", fg="red")
            require_interactive(f"override commit {commit} for #{pull.number} is not a single non-merge commit")
            confirm("Acknowledge?")
            return False

        if not self._git_ok("merge-base", "--is-ancestor", f"{commit}^", "HEAD"):
            gprint(
                f"Override commit {commit} is not based on the current branch (prepared on another base).",
                fg="yellow",
            )

        merged_by = getattr(getattr(pull, "merged_by", None), "login", None)
        gprint(f"Release-cherry-pick override for #{pull.number}: {pull.title}")
        print(f"  PR:             {pull.html_url}")
        print(f"  Author:         {pull.user.login}")
        if merged_by:
            print(f"  Merged by:      {merged_by}")
        print(f"  Branch:         {override.branch}")
        print(f"  Override:       {commit}")
        print(f"  Merge commit:   {merge_sha}")
        self.run_git("log", "-1", "--format=fuller", commit, show=True, silent=True)
        self.run_git("show", "--stat", "--format=", commit, show=True, silent=True)
        print(
            "Range-diff of the PR's merged change against the override: any difference "
            "beyond conflict resolution is suspicious."
        )
        self.run_git("range-diff", f"{merge_sha}^..{merge_sha}", f"{commit}^..{commit}", show=True, silent=True)

        # An override SHA comes from an editable PR body, so never auto-accept it.
        require_interactive(
            f"#{pull.number} ({pull.html_url}) has a release-cherry-pick override {commit} for "
            f"{merge_sha}; review the diff above and cut interactively to accept it"
        )
        if click.confirm(f"Cherry-pick {commit} instead of {merge_sha} for #{pull.number}?", default=False):
            return True
        gprint(f"Using the original merge commit {merge_sha} for #{pull.number}.")
        return False

    def mark_pulls_cherry_picked(self, to_pick: list[Issue]):
        """Mark all PRs cherry-picked by adding a label."""
        for issue in to_pick:
            issue.add_labels("cherry-picked")

    def remove_merged_prs_from_milestone(self, milestone: Milestone | None) -> list[Issue]:
        """Remove already-merged PRs from a milestone.

        Used at the first beta cut: those PRs are brought into the release by the
        dev->beta merge, so clearing their milestone stops later beta cuts from
        cherry-picking them again. Open PRs keep their milestone.
        """
        if milestone is None:
            return []

        removed = []
        for issue in self._milestone_pr_issues(milestone, "closed"):
            if _issue_pr_merged_at(issue) is None:
                continue
            issue.edit(milestone=0)  # 0 clears the milestone in github3
            removed.append(issue)
        return removed

    # GitHub lists releases newest-first, so the highest version is always
    # within the most recently created ones — one API page is enough instead
    # of paginating the repo's entire release history.
    RECENT_RELEASES_TO_CHECK = 30

    def latest_release(self, *, include_prereleases: bool = True) -> Version:
        """Get the latest release"""
        if not include_prereleases:
            return Version.parse(self.repo.latest_release().tag_name)
        found_versions = []
        for release in self.repo.releases(number=self.RECENT_RELEASES_TO_CHECK):
            with contextlib.suppress(ValueError):
                found_versions.append(Version.parse(release.tag_name))
        return max(found_versions)

    # The release PR of a cut is always among the newest PRs against the beta
    # and stable branches, which see little other traffic — one short page per
    # branch is enough.
    RECENT_RELEASE_PRS_TO_CHECK = 10

    def pending_release_versions(self) -> list[Version]:
        """Versions that have been cut but not published yet, newest first.

        A cut opens a ``bump-<version>`` PR against the beta or stable branch,
        so any such PR newer than the latest published release is a release
        still waiting to be published. Merged release PRs count too: publishing
        merges the PR before creating the release, and it may also have been
        merged by hand.
        """
        latest = self.latest_release()
        found: set[Version] = set()
        for branch in (Branch.BETA, Branch.STABLE):
            for pr in self.repo.pull_requests(
                base=self.lookup_branch(branch),
                state="all",
                number=self.RECENT_RELEASE_PRS_TO_CHECK,
            ):
                if pr.state == "closed" and pr.merged_at is None:
                    # Cut abandoned or superseded.
                    continue
                match = re.fullmatch(r"bump-(.+)", pr.head.ref)
                if match is None:
                    continue
                try:
                    version = Version.parse(match[1])
                except ValueError:
                    continue
                if version > latest:
                    found.add(version)
        return sorted(found, reverse=True)

    @staticmethod
    def _ask_fix_and_retry(action: str, exc: Exception) -> None:
        """Show the error and let the user fix it on GitHub, or give up."""
        click.secho(f"GitHub rejected {action}: {exc}", fg="red")
        require_interactive(f"GitHub rejected {action}: {exc}")
        if not click.confirm(f"Fix the problem on GitHub, then retry {action}?", default=True):
            raise EsphomeReleaseError(f"GitHub rejected {action}: {exc}") from exc

    def create_pr(self, *, title: str, target_branch: BranchType, body: str | None = None) -> PullRequest:
        target_branch = self.lookup_branch(target_branch)
        self.push(set_upstream=True)
        # Wait a bit for push to get to GitHub
        time.sleep(1.0)
        while True:
            try:
                pr = self.repo.create_pull(title, target_branch, self.branch, body=body)
                break
            except github3.exceptions.UnprocessableEntity as exc:
                # A retried request may have succeeded the first time.
                existing = self.get_pr_by_title(title=title, head=f"esphome:{self.branch}", base=target_branch)
                if existing:
                    pr = existing[0]
                    gprint(f"Pull Request #{pr.number} already exists")
                    break
                self._ask_fix_and_retry("creating the PR", exc)
        gprint(f"Created Pull Request #{pr.number} from {self.branch} against {target_branch}")
        util.open_url(pr.html_url)
        return pr

    def create_release(
        self,
        version: Version,
        body: str | None = None,
        prerelease: bool = False,
        draft: bool = False,
    ):
        """Create a release from the current branch on the remote.

        name: The title of the release.
        body: The body of text describing the release.
        prerelease: Whether it should be marked as a prerelease.
        draft: Whether the release should be created as a draft and the user must
          confirm it in the webinterface themself (safer)
        """
        self.push()
        # Wait a bit for push to get to GitHub
        time.sleep(1.0)
        tag = f"{version}"
        while True:
            try:
                rel = self.repo.create_release(
                    tag,
                    target_commitish=self.branch,
                    name=f"{version}",
                    body=body,
                    prerelease=prerelease,
                    draft=draft,
                )
                break
            except github3.exceptions.UnprocessableEntity as exc:
                # A retried request may have succeeded the first time.
                try:
                    rel = self.repo.release_from_tag(tag)
                except github3.exceptions.NotFoundError:
                    rel = None
                if rel is not None:
                    gprint(f"Release {tag} already exists")
                    break
                self._ask_fix_and_retry("creating the release", exc)

        if draft:
            url = rel.html_url.replace("/tag/", "/edit/")
            util.open_url(url)
            log = click.style(f"Please go to {url} and publish the draft.", fg="green")
            require_interactive(f"publish the draft release at {url}")
            confirm(log)
        else:
            time.sleep(1.0)
            gprint(f"Created Release {tag} from {self.branch}")
            util.open_url(rel.html_url)

        self.pull()

    def run_git(self, *args, **kwargs):
        """Run a git command given by args."""
        if app_mode_enabled():
            # Commit and authenticate as the GitHub App bot, without signing.
            kwargs["env"] = app_git_env(kwargs.get("env"))
        return self.run_command("git", *args, **kwargs)

    def run_command(self, *args, **kwargs):
        """Run a command in the repository working directory."""
        return execute_command(*args, cwd=str(self.path), **kwargs)

    def checkout(self, branch: BranchType):
        """Checkout a branch."""
        branch = self.lookup_branch(branch)
        # Check if we have frozen to a branch with .workon()
        if self._freeze_branch is not None and self._freeze_branch != branch:
            raise EsphomeReleaseError(f"Branch is frozen to {self._freeze_branch} ({branch})")
        self.run_git("checkout", branch)
        self.branch = branch

    def reset(self, target: str, hard: bool = False):
        """Reset the local repo to the given target ref."""
        target = self.lookup_branch(target)
        command = ["reset"]
        if hard:
            command.append("--hard")
        command.append(target)
        self.run_git(*command)

    def reset_hard_remote(self, branch: BranchType, remote: str = "origin"):
        """Reset hard to a remote branch."""
        branch = self.lookup_branch(branch)
        with self.workon(branch):
            self.reset(f"{remote}/{branch}", hard=True)

    @contextlib.contextmanager
    def workon(self, branch: BranchType):
        """Checkout a directory and make sure the branch is not changed in the meantime."""
        branch = self.lookup_branch(branch)
        if self._freeze_branch is not None:
            raise EsphomeReleaseError
        self._freeze_branch = branch
        self.checkout(branch)
        yield None
        self._freeze_branch = None

    def pull(self, remote: str | None = None):
        """Pull the current branch from a remote."""
        if remote is not None:
            self.run_git("pull", remote, self.branch)
        else:
            self.run_git("pull")

    def _give_up_if_non_interactive(self, lines: list[str]) -> None:
        """Non-interactive mode has no shell to fix a conflict in.

        Abort the half-done merge or cherry-pick so the checkout is clean,
        then fail with ``lines`` (which carry the PR link) as the reason.
        """
        if not util.is_non_interactive():
            return
        for operation in ("merge", "cherry-pick"):
            if self._git_ok(operation, "--abort"):
                break
        require_interactive("manual conflict resolution needed\n" + "\n".join(lines))

    def _spawn_subshell(self, *, run: str, print_lines: list[str], ask: bool = True):
        """Spawn a shell in the repo to fix a problem by hand.

        ``ask=False`` skips the "spawn a shell?" confirmation, for callers that
        already asked.
        """
        self._give_up_if_non_interactive(print_lines)
        if ask and not click.confirm("Spawn a shell to fix the problem?", default=True):
            return
        old_cwd = Path.cwd()
        try:
            os.chdir(str(self.path))
            out = pexpect.run(run)
            sys.stdout.write(out.decode())
            for line in print_lines:
                gprint(line)
            os.system(os.getenv("SHELL", "/bin/bash"))
        except Exception as exc:  # pylint: disable=broad-except
            print(exc)
        finally:
            os.chdir(old_cwd)
        confirm("Confirm the problem has been fixed")

    def merge(self, branch: BranchType, strategy_option: str | None = None, *, ff_only: bool = False):
        """Merge the branch `branch` into the current branch with an optional explicit strategy.

        With `ff_only`, pass `--ff-only` so a divergence fails instead of creating a merge commit.
        """
        branch = self.lookup_branch(branch)
        command = ["merge"]
        if strategy_option is not None:
            command += ["-X", strategy_option]
        if ff_only:
            command.append("--ff-only")
        command.append(branch)

        def on_fail(stdout):
            gprint("===== MERGE FAILED ====")
            self._spawn_subshell(
                run="git status",
                print_lines=[
                    f"{self._repo_name} Merging {branch} into {self.branch} failed!",
                    "To fix, run in the shell that will be spawned:",
                    " - look at `git status` output",
                    " - resolve merge conflicts",
                    " - git add .",
                    " - git commit",
                    " - Then exit the shell with Ctrl+D",
                ],
            )
            return stdout

        self.run_git(*command, on_fail=on_fail)

    def _is_back_merge_path(self, path: str) -> bool:
        """Whether `path` is one of, or under one of, the `back_merge_paths`."""
        return any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.back_merge_paths)

    def merge_keeping_tree(self, branch: BranchType) -> None:
        """Merge `branch` into the current branch as history only, keeping the current tree.

        ``-s ours`` rather than ``-X ours``: the latter only settles conflicting hunks, so a
        pick made from an alternate release-cherry-pick commit leaks its non-conflicting
        hunks into the current branch. Whatever a normal merge would have changed is listed
        first so the release manager knows what is being dropped. The exception is
        ``back_merge_paths``: release-generated content that is taken from `branch` wholesale.
        """
        branch = self.lookup_branch(branch)
        # merge-tree exits 1 on unresolvable conflicts but still prints the tree OID first.
        out = self.run_git(
            "merge-tree", "--write-tree", "-X", "ours", "HEAD", branch, silent=True, on_fail=lambda stdout: stdout
        )
        tree = out.decode().splitlines()[0]
        changed = self.run_git("diff", "--name-only", "HEAD", tree, silent=True).decode().splitlines()
        carried = [p for p in changed if self._is_back_merge_path(p)]
        dropped = [p for p in changed if not self._is_back_merge_path(p)]
        if dropped:
            stat = self.run_git("diff", "--stat", "HEAD", tree, "--", *dropped, silent=True).decode().strip()
            gprint(
                f"Merging {branch} into {self.branch} would change these files:\n{stat}\n"
                f"They are not being merged: {self.branch} keeps its current code. This is typically "
                "caused by a pick made from an alternate release-cherry-pick commit. Anything "
                "genuinely needed must be ported with a PR.",
                fg="yellow",
            )
            util.confirm(f"Keep {self.branch} as is and drop these changes?")
        if not carried:
            self.run_git("merge", "-s", "ours", "--no-edit", branch)
            return
        gprint(f"Taking these files from {branch}:\n" + "\n".join(carried))
        self.run_git("merge", "-s", "ours", "--no-commit", branch)
        self.run_git("restore", f"--source={branch}", "--staged", "--worktree", "--", *carried)
        # git merge never runs pre-commit hooks, and the docs repo's hook rejects direct commits
        # to the dev branch, so the concluding commit must skip them too.
        self.run_git("commit", "--no-edit", "--no-verify")

    # pylint: disable=redefined-outer-name
    def commit(
        self,
        message: str,
        ignore_empty: bool = False,
        confirm: bool = False,
        no_verify: bool = False,
    ):
        """Create a commit with the given message.

        ignore_empty: If the diff is empty, don't create a commit instead of failing.
        """
        self.run_git("add", ".")
        if ignore_empty and not self._has_staged_changes():
            return
        if confirm:
            gprint("=============== DIFF START ===============")
            self.run_git("diff", "--color", "--cached", show=True)
            util.confirm(click.style("==== Please verify the diff is correct ====", fg="green"))
        cmd = [
            "commit",
            "-m",
            message,
        ]
        if no_verify:
            cmd.append("--no-verify")
        self.run_git(*cmd)

    def push(self, set_upstream: bool = False):
        """Push the current ref to the given remote."""
        if set_upstream:
            self.run_git("push", "--set-upstream", "origin", self.branch)
        else:
            self.run_git("push")

    def checkout_pull(self, branch: BranchType):
        """Checkout a branch, then pull on that branch."""
        with self.workon(branch):
            self.pull()

    def checkout_merge(self, target: BranchType, base: BranchType):
        """Checkout `target` branch, then merge `base` into `target`."""
        with self.workon(target):
            self.merge(base)

    @property
    def has_unpushed_commits(self) -> bool:
        """Whether the current branch is ahead of its remote-tracking branch.

        Used to keep merges from being left behind locally; the caller has
        just pulled, so ``origin/<branch>`` is up to date.
        """
        count = (
            self.run_git(
                "rev-list",
                "--count",
                f"origin/{self.branch}..{self.branch}",
                silent=True,
            )
            .decode()
            .strip()
        )
        return count != "0"

    @property
    def has_local_changes(self) -> bool:
        """Whether ``reset --hard`` + ``clean -fd`` would remove anything.

        True for modified, staged and untracked files. Gitignored files do not
        count: ``clean -fd`` leaves them alone.
        """
        return bool(self.run_git("status", "--porcelain", silent=True).strip())

    def _has_staged_changes(self) -> bool:
        try:
            self.run_git("diff", "--cached", "--quiet", fail_ok=True, silent=True)
            return False
        except EsphomeReleaseError:
            return True

    def does_branch_exist(self, branch: BranchType) -> bool:
        branch = self.lookup_branch(branch)
        out = self.run_git("branch", "--list", branch, fail_ok=True, silent=True)
        return bool(out)

    def checkout_new_branch(self, branch: BranchType):
        branch = self.lookup_branch(branch)

        if self.does_branch_exist(branch):
            self.run_git("branch", "-D", branch)
        self.run_git("checkout", "-b", branch)

    def checkout_push(self, branch: BranchType):
        """Checkout `branch`, then push."""
        with self.workon(branch):
            self.push()

    def cherry_pick(self, sha: str, pull: PullRequest | None = None, issue: Issue | None = None) -> bool:
        """Cherry-pick a commit by SHA.

        ``pull`` is the PR the commit belongs to; when given, its URL is shown
        on failure so the conflicting PR can be opened directly. With its milestone
        ``issue`` as well, a failed pick can instead be aborted and the PR dropped
        from the milestone.

        Returns False when the PR was dropped, True otherwise.
        """
        pr_line = [f"PR #{pull.number}: {pull.title} - {pull.html_url}"] if pull is not None else []
        dropped = False

        def on_fail(stdout):
            nonlocal dropped
            gprint("===== CHERRY PICK FAILED ====")
            for line in pr_line:
                gprint(line)
            self._give_up_if_non_interactive(
                [f"{self._repo_name} Cherry-picking {sha} into {self.branch} failed!", *pr_line]
            )
            if pull is not None and issue is not None:
                choice = click.prompt(
                    f"Spawn a shell to fix it, or drop PR #{pull.number} from the milestone?",
                    type=click.Choice(["shell", "drop"]),
                    default="shell",
                )
                if choice == "drop":
                    self.run_git("cherry-pick", "--abort")
                    issue.edit(milestone=0)  # 0 clears the milestone in github3
                    gprint(f"Dropped PR #{pull.number} from the milestone")
                    dropped = True
                    return stdout
            self._spawn_subshell(
                run="git status",
                print_lines=[
                    f"{self._repo_name} Cherry-picking {sha} into {self.branch} failed!",
                    *pr_line,
                    "To fix, run in the shell that will be spawned:",
                    " - look at `git status` output",
                    " - resolve merge conflicts",
                    " - git add .",
                    " - git commit",
                    " - Then exit the shell with Ctrl+D",
                ],
                ask=issue is None,
            )
            return stdout

        self.run_git("cherry-pick", sha, on_fail=on_fail)
        return not dropped

    def bump_version(self, version: Version):
        self.run_command("script/bump-version.py", str(version))
        self.commit(f"Bump version to {version}", no_verify=True, ignore_empty=True)

    def prs_between(self, base: BranchType, head: BranchType) -> list[int]:
        base = self.lookup_branch(base)
        head = self.lookup_branch(head)

        stdout = self.run_git("log", f"{base}..{head}", "--pretty=format:%s").decode()
        last = None

        prs = []
        for line in stdout.splitlines(False):
            if line == last:
                continue
            last = line
            match = re.match(r"^.+\(\#(\d+)\)$", line)
            if match is not None:
                prs.append(int(match.group(1)))

        return prs


EsphomeProject = Project(
    repo_name="esphome",
    path=CONFIG["esphome_path"],
    shortname="esphome",
    stable_branch="release",
    beta_branch="beta",
    dev_branch="dev",
)
EsphomeDocsProject = Project(
    repo_name="esphome.io",
    path=CONFIG.get("esphome_io_path", CONFIG.get("esphome_docs_path")),
    shortname="docs",
    stable_branch="current",
    beta_branch="beta",
    dev_branch="next",
    back_merge_paths=(
        "src/content/docs/changelog",
        "src/content/docs/guides/supporters.mdx",
        "src/content/docs/blog",
    ),
)
EsphomeHassioProject = Project(repo_name="hassio", path=CONFIG["esphome_hassio_path"], shortname="hassio")
EsphomeIssuesProject = Project(repo_name="issues", path=CONFIG["esphome_issues_path"], shortname="issues")
EsphomeFeatureRequestsProject = Project(
    repo_name="feature-requests",
    path=CONFIG["esphome_feature_requests_path"],
    shortname="feature-requests",
)


ALL_PROJECTS: list[Project] = [
    EsphomeProject,
    EsphomeDocsProject,
    EsphomeHassioProject,
    EsphomeIssuesProject,
    EsphomeFeatureRequestsProject,
]
