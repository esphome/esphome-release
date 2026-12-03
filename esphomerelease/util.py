import datetime
import os
import queue
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, cast

import click
import requests

from .config import CONFIG
from .exceptions import EsphomeReleaseError
from .model import Branch, Version

# Set by the ``--non-interactive`` CLI flag: no prompts, so every site that
# would ask either proceeds with a logged assumption or raises.
_NON_INTERACTIVE = False


def set_non_interactive(value: bool) -> None:
    global _NON_INTERACTIVE  # noqa: PLW0603 - process-wide CLI mode
    _NON_INTERACTIVE = value


def is_non_interactive() -> bool:
    return _NON_INTERACTIVE


def require_interactive(message: str) -> None:
    """Raise when running non-interactively, because ``message`` needs a human."""
    if _NON_INTERACTIVE:
        raise EsphomeReleaseError(f"Non-interactive mode cannot continue: {message}")


def ask_prompt(text: str, *, default: str) -> str:
    """``click.prompt`` that takes ``default`` (and says so) when non-interactive."""
    if _NON_INTERACTIVE:
        gprint(f"Non-interactive: {text}: using {default}")
        return default
    return click.prompt(text, default=default)


def copy_clipboard(text):
    """Copy some text to clipboard.

    Used for inserting changelog to clipboard.
    """
    if subprocess.run("pbcopy", input=text.encode(), check=False).returncode != 0:
        print("---------- START COPY ----------")
        print(text)
        print("---------- STOP COPY ----------")


def open_url(url: str) -> None:
    """Open a URL in the browser without letting it write to the terminal.

    ``click.launch`` hands ``xdg-open`` the terminal's stdout/stderr, so a browser such
    as Chrome prints its own session and zygote warnings into the release output.
    """
    if _NON_INTERACTIVE:
        return
    xdg_open = shutil.which("xdg-open") if sys.platform.startswith("linux") else None
    if xdg_open is None:
        click.launch(url)
        return
    subprocess.Popen(
        [xdg_open, url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def open_vscode(*paths):
    if _NON_INTERACTIVE:
        return
    subprocess.run([CONFIG.get("editor", "code"), *paths], check=False)


def gprint(s, *args, fg="green"):
    """Print with green text.

    Only formatted when args are passed, so that literal braces in a plain
    message (like the ``{TAGLINE}`` placeholders) don't blow up.
    """
    click.secho(s.format(*args) if args else s, fg=fg)


def wait_for_netlify(version: Version):
    """Wait for netlify release build to be live."""
    gprint("Waiting for netlify build!")
    start = time.time()
    while True:
        url = f"https://{'beta.' if version.beta else ''}esphome.io/_static/version"
        req = requests.get(url)
        if req.content.decode() == str(version):
            break
        print(f"Waiting for netlify: {req.content} != {version}")
        time.sleep(30)

    gprint(f"Netlify build took {(time.time() - start) / 60:.0f} minutes")


def purge_cloudflare_cache():
    """Purge cloudflare cache.

    Used after netlify release build finishes so that users
    see new release immediately and don't have to wait for the cache to clear
    """
    if "cloudflare_email" not in CONFIG:
        gprint("Skipping purging cloudflare cache")
        return

    gprint("Purging cloudflare cache!")
    headers = {
        "X-Auth-Email": CONFIG["cloudflare_email"],
        "X-Auth-Key": CONFIG["cloudflare_auth_key"],
        "Content-Type": "application/json",
    }
    zone = CONFIG["cloudflare_zone"]
    requests.post(
        f"https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache",
        headers=headers,
        data='{"purge_everything": true}',
    )


def process_asynchronously(jobs, heading: str | None = None, num_threads: int = os.cpu_count() or 1) -> list:
    """Run a list of function objects asynchronously in a thread pool and return the result as a list."""
    if not jobs:
        return []

    result = {}
    errors: dict = {}
    q = queue.Queue(maxsize=num_threads)

    def worker():
        while True:
            item = q.get()
            if item is None:
                q.task_done()
                break

            num, job = item
            # A raised job must not kill the worker before task_done(),
            # otherwise q.join() blocks forever.
            try:
                result[num] = job()
            except Exception as exc:  # pylint: disable=broad-except
                errors[num] = exc
            finally:
                q.task_done()

    threads = []
    for _ in range(num_threads):
        t = threading.Thread(target=worker)
        t.start()
        threads.append(t)

    job_list = list(enumerate(jobs)) + [None] * num_threads
    with click.progressbar(job_list, label=heading) as bar:
        for item in bar:
            q.put(item)
        q.join()

    for t in threads:
        t.join()

    if errors:
        raise errors[min(errors)]

    return [result[i] for i, job in enumerate(jobs)]


def _discard_local_changes():
    """Reset uncommitted work and untracked files in the code and docs repos, after asking."""
    from .project import EsphomeDocsProject, EsphomeProject  # noqa: PLC0415 - project imports util

    for project in (EsphomeProject, EsphomeDocsProject):
        if not project.has_local_changes:
            continue
        require_interactive(f"local changes or untracked files in the {project.shortname} repository at {project.path}")
        if not click.confirm(
            click.style(
                f"Local changes or untracked files in {project.shortname} repository! "
                "Discard them with `git reset --hard` and `git clean -fd`?",
                fg="yellow",
            ),
            default=True,
        ):
            raise EsphomeReleaseError(f"Aborted: local changes or untracked files in {project.shortname} repository")
        project.run_git("reset", "--hard", "HEAD")
        project.run_git("clean", "-fd")


def update_local_copies():
    """Update the local repos to be up to date with their remotes.

    Read-only as far as the remotes are concerned: it only discards local
    work and pulls. Branch-to-branch merges belong in
    :func:`propagate_docs_current_branch`, which pushes what it creates.
    """
    from .project import EsphomeDocsProject, EsphomeHassioProject, EsphomeProject  # noqa: PLC0415 - project imports util

    _discard_local_changes()

    gprint("Updating local repo copies")
    for branch in ["release", "dev", "beta"]:
        EsphomeProject.checkout_pull(branch)
    for branch in ["current", "next", "beta"]:
        EsphomeDocsProject.checkout_pull(branch)

    EsphomeHassioProject.checkout_pull("main")


def propagate_docs_current_branch():
    """Merge the docs ``current`` branch into ``next`` and ``beta``, and push.

    Docs fixes for the released version land on ``current``, and every cut
    expects the other docs branches to already carry them. The merge is pushed
    immediately: a merge left sitting locally makes the next ``git pull`` on
    that branch fail to fast-forward, which blocks the following cut.

    Pushes only when the branch is actually ahead of the remote, so a run with
    nothing to propagate is a no-op - and a branch left ahead by an earlier
    interrupted run gets pushed here.
    """
    from .project import EsphomeDocsProject  # noqa: PLC0415 - project imports util

    gprint("Propagating docs current branch")
    for branch in (Branch.DEV, Branch.BETA):
        with EsphomeDocsProject.workon(branch):
            EsphomeDocsProject.merge(Branch.STABLE)
            if EsphomeDocsProject.has_unpushed_commits:
                EsphomeDocsProject.push()


def checkout_dev():
    from .project import EsphomeDocsProject, EsphomeProject  # noqa: PLC0415 - project imports util

    gprint("Checking out dev again...")
    EsphomeProject.checkout("dev")
    EsphomeDocsProject.checkout("next")


def nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """Return the date of the nth ``weekday`` (Mon=0..Sun=6) in a month."""
    first = datetime.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return datetime.date(year, month, 1 + offset + (n - 1) * 7)


def feature_freeze_date(year: int, month: int) -> datetime.date:
    """Soft deadline for merging new components/large features into a release:
    the Monday before the first Wednesday of the month (the beta runs two weeks,
    so the first beta is cut on the first Wednesday).

    New components and big features merged by this date are eligible for that
    month's release; after it they are generally held to the next release, while
    bug fixes still go in.
    """
    first_wednesday = nth_weekday(year, month, 2, 1)
    return first_wednesday - datetime.timedelta(days=2)


def release_date(year: int, month: int) -> datetime.date:
    """Release day: the third Wednesday of the month."""
    return nth_weekday(year, month, 2, 3)


def milestone_due_on(date: datetime.date) -> str:
    """Format a date as the ISO 8601 timestamp GitHub expects for a milestone.

    Noon UTC keeps the due date on the intended day regardless of timezone.
    """
    return f"{date.isoformat()}T12:00:00Z"


def confirm(text):
    """Ask until the user says yes; non-interactive, assume yes (logged).

    Sites where assuming yes is unsafe call :func:`require_interactive` first.
    """
    if _NON_INTERACTIVE:
        gprint(f"Non-interactive: assuming yes for: {click.unstyle(text)}")
        return
    while not click.confirm(text):
        pass


def execute_command(*args: str, **kwargs: Any) -> bytes:
    """Execute an external program given by `args` and return the result stdout.

    show: Show the stdout output
    live: Directly print all command output to stdout
    on_line: With live, called with each decoded output line instead of printing it
    on_fail: Optional callback to call when returncode is non-zero
    fail_ok: If the command is allowed to fail, else notifies the user
    silent: Don't print anything about this command.
    other kwargs passed to subprocess.run
    """
    silent = kwargs.pop("silent", False)
    full_cmd = " ".join(shlex.quote(x) for x in args)
    if not silent:
        if "cwd" in kwargs:
            cwd = kwargs["cwd"]
            print(f"Running: {full_cmd} (cwd={cwd})")
        else:
            print(f"Running: {full_cmd}")

        if CONFIG["step"]:
            while not click.confirm("Run command?"):
                continue

    show = kwargs.pop("show", False)
    live = kwargs.pop("live", False)
    on_line = kwargs.pop("on_line", None)
    on_fail = kwargs.pop("on_fail", None)
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    fail_ok = kwargs.pop("fail_ok", False)

    if live:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.STDOUT
        # Popen (live) or CompletedProcess; the **kwargs overloads cannot be resolved statically.
        process = cast("Any", subprocess.Popen(args, **kwargs))
        for raw in iter(process.stdout.readline, b""):
            out = raw.decode()
            if on_line is not None:
                on_line(out)
            else:
                sys.stdout.write(out)
                sys.stdout.flush()
        process.wait()
    else:
        process = cast("Any", subprocess.run(args, check=False, **kwargs))

        if show:
            print(process.stdout.decode())

    if process.returncode != 0:
        # ``live=True`` (or any caller merging stderr into stdout) leaves
        # ``process.stderr`` as None. Only the stderr *printing* depends on
        # that — the fail_ok / on_fail / retry handling below must run
        # regardless. Raising here unconditionally would bypass an on_fail
        # recovery callback (e.g. the cherry-pick conflict subshell) and abort
        # the release even when the caller asked to handle the failure itself.
        if process.stderr is not None:
            if not silent or not fail_ok:
                print("stderr: ")
            click.secho(process.stderr.decode(), fg="red")

        if not fail_ok:
            if on_fail is not None:
                return on_fail(process.stdout)
            print(f"Failed running command {full_cmd}")
            require_interactive(f"command failed: {full_cmd}")
            print("Please try running it again")
            if click.confirm(click.style("If it passes, you press y", fg="red")):
                return process.stdout

        raise EsphomeReleaseError("Failed running command!")

    return process.stdout
