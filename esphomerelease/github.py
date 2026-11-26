import base64
import functools
import os
import subprocess
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import click
import github3.session
import jwt
import requests
import requests.auth
from github3 import GitHub

from .config import CONFIG
from .exceptions import EsphomeReleaseError

# The gh OAuth token needs the `repo` scope to create releases and pull
# requests. Without it the API answers 403 instead of anything descriptive.
SCOPE_HINT = "Make sure the token carries the `repo` scope, adding it with `gh auth refresh -s repo` if needed."


def _token_from_gh_cli() -> str:
    """Return the OAuth token the GitHub CLI has stored.

    Raises EsphomeReleaseError with an actionable message when gh is missing,
    unauthenticated, or hands back nothing.
    """
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise EsphomeReleaseError(
            "The GitHub CLI (gh) is not installed, so no GitHub token could be "
            "resolved. Install it from https://cli.github.com/ and run "
            f"`gh auth login`. {SCOPE_HINT}"
        ) from None

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        suffix = f" ({detail})" if detail else ""
        raise EsphomeReleaseError(
            f"`gh auth token` failed{suffix}. Run `gh auth login` to authenticate the GitHub CLI. {SCOPE_HINT}"
        )

    token = proc.stdout.strip()
    if not token:
        raise EsphomeReleaseError(
            f"`gh auth token` returned an empty token. Run `gh auth login` to authenticate the GitHub CLI. {SCOPE_HINT}"
        )
    return token


@functools.cache
def _user_token() -> str:
    """Return the human's GitHub token, resolving it once.

    Prefers the token held by the GitHub CLI so that no secret has to live in
    the plaintext config.json, and revoking access stays a `gh` concern. Falls
    back to the optional `github_token` config key when gh cannot supply one.
    """
    try:
        return _token_from_gh_cli()
    except EsphomeReleaseError:
        token = CONFIG.get("github_token") or ""
        if not token:
            raise
        return token


GITHUB_API: str = "https://api.github.com"
# Seconds before expiry at which a cached installation token is replaced.
TOKEN_REFRESH_MARGIN: timedelta = timedelta(minutes=5)
# Timeout in seconds for the requests that mint app credentials.
APP_REQUEST_TIMEOUT: float = 30.0
OP_HINT: str = (
    "The `github_app.private_key` config value must be a 1Password secret reference "
    "(op://vault/item/field) readable with the 1Password CLI (`op`) and its desktop app integration."
)

# Requests run in parallel threads, so only one may mint a token at a time.
_APP_LOCK: threading.Lock = threading.Lock()
# The app's PEM private key, kept only in memory so `op` prompts once per run.
_app_private_key: str | None = None
# The current installation token and when GitHub says it expires.
_app_token: tuple[str, datetime] | None = None
# The bot's git (name, email), derived from the API once per run.
_bot_identity: tuple[str, str] | None = None


def _app_config() -> dict[str, Any] | None:
    """The `github_app` config block, or None when acting as the human."""
    return CONFIG.get("github_app") or None


def app_mode_enabled() -> bool:
    """Whether the tool acts as the configured GitHub App installation."""
    return _app_config() is not None


def _private_key_from_op(reference: str) -> str:
    """Read the app's PEM private key from 1Password with `op read`.

    The key is never written to disk or included in any message.
    """
    try:
        proc = subprocess.run(
            ["op", "read", reference],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        raise EsphomeReleaseError(
            "The 1Password CLI (op) is not installed, so the GitHub App private key could not be read. "
            f"Install it from https://developer.1password.com/docs/cli/ and enable the desktop app integration. "
            f"{OP_HINT}"
        ) from None

    if proc.returncode != 0:
        detail = proc.stderr.strip()
        suffix = f" ({detail})" if detail else ""
        raise EsphomeReleaseError(
            f"`op read` of the GitHub App private key failed{suffix}. "
            f"Unlock 1Password and check the secret reference. {OP_HINT}"
        )

    key = proc.stdout.strip()
    if not key:
        raise EsphomeReleaseError(f"`op read` returned an empty GitHub App private key. {OP_HINT}")
    return key


def _app_private_key_pem(app: dict[str, Any]) -> str:
    """The app's private key, read from 1Password on first use. Call with _APP_LOCK held."""
    global _app_private_key  # noqa: PLW0603 - process-lifetime in-memory cache
    if _app_private_key is None:
        _app_private_key = _private_key_from_op(app["private_key"])
    return _app_private_key


def _app_jwt(app: dict[str, Any]) -> str:
    """A short-lived JWT identifying the app itself. Call with _APP_LOCK held."""
    now = int(time.time())
    payload = {
        # Backdated to allow for clock drift, as GitHub recommends.
        "iat": now - 60,
        # GitHub rejects JWTs that live longer than 10 minutes.
        "exp": now + 9 * 60,
        "iss": str(app["app_id"]),
    }
    return jwt.encode(payload, _app_private_key_pem(app), algorithm="RS256")


def _app_request(method: str, url: str, bearer: str) -> dict[str, Any]:
    """Make one app credential request, raising EsphomeReleaseError on a non-2xx answer."""
    response = requests.request(
        method,
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
        },
        timeout=APP_REQUEST_TIMEOUT,
    )
    if not response.ok:
        try:
            message = response.json().get("message") or response.reason
        except ValueError:
            message = response.reason
        raise EsphomeReleaseError(
            f"GitHub App request {method} {url} failed with HTTP {response.status_code}: {message}"
        )
    return response.json()


def _mint_installation_token(app: dict[str, Any]) -> tuple[str, datetime]:
    """Exchange an app JWT for an installation token and its expiry. Call with _APP_LOCK held."""
    data = _app_request(
        "POST",
        f"{GITHUB_API}/app/installations/{app['installation_id']}/access_tokens",
        _app_jwt(app),
    )
    return data["token"], datetime.fromisoformat(data["expires_at"])


def _installation_token(app: dict[str, Any]) -> str:
    """A currently valid installation token, minting a new one near expiry."""
    global _app_token  # noqa: PLW0603 - process-lifetime token cache
    with _APP_LOCK:
        if _app_token is None or _app_token[1] - datetime.now(UTC) <= TOKEN_REFRESH_MARGIN:
            _app_token = _mint_installation_token(app)
        return _app_token[0]


def get_token() -> str:
    """Return a currently valid GitHub token to authenticate with.

    With `github_app` configured this is the app installation token,
    refreshed transparently before it expires. Otherwise it is the human's
    token from gh or the `github_token` config key, resolved once.
    """
    app = _app_config()
    if app is not None:
        return _installation_token(app)
    return _user_token()


def bot_identity() -> tuple[str, str]:
    """The app bot's git (name, email), derived from the API once per run."""
    global _bot_identity  # noqa: PLW0603 - process-lifetime cache
    app = _app_config()
    assert app is not None, "bot_identity() needs github_app configured"
    token = get_token()
    with _APP_LOCK:
        if _bot_identity is None:
            slug = _app_request("GET", f"{GITHUB_API}/app", _app_jwt(app))["slug"]
            name = f"{slug}[bot]"
            user = _app_request("GET", f"{GITHUB_API}/users/{quote(name)}", token)
            _bot_identity = (name, f"{user['id']}+{name}@users.noreply.github.com")
        return _bot_identity


def app_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for a git command that acts as the app bot.

    Merges ``env`` over os.environ, then sets the bot as author and committer
    and passes the installation token, the SSH to HTTPS rewrite and disabled
    signing through git's environment config, appended after any
    GIT_CONFIG_COUNT entries already present. The token never reaches
    .git/config, the remote URL or the argument list.
    """
    result = {**os.environ, **(env or {})}
    name, email = bot_identity()
    result["GIT_AUTHOR_NAME"] = name
    result["GIT_COMMITTER_NAME"] = name
    result["GIT_AUTHOR_EMAIL"] = email
    result["GIT_COMMITTER_EMAIL"] = email

    basic = base64.b64encode(f"x-access-token:{get_token()}".encode()).decode()
    entries = [
        ("http.https://github.com/.extraheader", f"Authorization: Basic {basic}"),
        # An empty value resets the helper list, so the human's stored credentials are not used.
        ("credential.helper", ""),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
    ]
    start = int(result.get("GIT_CONFIG_COUNT", "0"))
    for offset, (key, value) in enumerate(entries):
        result[f"GIT_CONFIG_KEY_{start + offset}"] = key
        result[f"GIT_CONFIG_VALUE_{start + offset}"] = value
    result["GIT_CONFIG_COUNT"] = str(start + len(entries))
    return result


class AppTokenAuth(requests.auth.AuthBase):
    """Sets a currently valid installation token on every request."""

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        r.headers["Authorization"] = f"token {get_token()}"
        return r


# Methods that are safe to repeat because they do not change anything on GitHub.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Gateway style failures that are usually gone a moment later.
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
# Automatic retries of an idempotent request before the user is asked.
AUTO_RETRIES = 3
# Seconds to wait per attempt number between automatic retries.
RETRY_BACKOFF = 2.0

# Requests run in parallel threads, so only one prompt may be on screen at once.
_PROMPT_LOCK = threading.Lock()


class RetryingGitHubSession(github3.session.GitHubSession):
    """GitHub session that retries transient failures instead of crashing.

    Idempotent requests are retried a few times automatically. Whatever still
    fails, and every failed non-idempotent request (which might have reached
    GitHub despite the error), is handed to the user to retry or give up.
    """

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> requests.Response:
        method_upper = str(method).upper()
        idempotent = method_upper in IDEMPOTENT_METHODS
        attempt = 0
        while True:
            response: requests.Response | None = None
            exc: Exception | None = None
            try:
                response = super().request(method, url, *args, **kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
                exc = err
                problem = f"{type(err).__name__}: {err}"
            else:
                if response.status_code not in TRANSIENT_STATUSES:
                    return response
                problem = f"HTTP {response.status_code}"

            if idempotent and attempt < AUTO_RETRIES:
                attempt += 1
                time.sleep(RETRY_BACKOFF * attempt)
                continue

            if self._ask_retry(method_upper, url, problem, idempotent):
                attempt = 0
                continue
            if response is not None:
                # Let github3 raise its usual error for the response.
                return response
            raise EsphomeReleaseError(f"GitHub request {method_upper} {url} failed: {exc}") from exc

    @staticmethod
    def _ask_retry(method: str, url: str, problem: str, idempotent: bool) -> bool:
        from .util import is_non_interactive  # noqa: PLC0415 - util reads config.json at import

        if is_non_interactive():
            raise EsphomeReleaseError(f"GitHub request {method} {url} failed: {problem}")
        with _PROMPT_LOCK:
            click.secho(f"GitHub request failed: {method} {url}: {problem}", fg="red")
            if not idempotent:
                click.secho(
                    "This request may still have reached GitHub, so check there before retrying.",
                    fg="red",
                )
            return click.confirm("Retry the GitHub request?", default=True)


@functools.cache
def get_session() -> GitHub:
    # Increase read timeout for creating PRs with long bodies.
    sess = RetryingGitHubSession(default_read_timeout=30)
    if app_mode_enabled():
        # Installation tokens expire, so each request asks for a current one.
        gh = GitHub(session=sess)
        sess.auth = AppTokenAuth()
    else:
        gh = GitHub(token=get_token(), session=sess)
    rate_limit = gh.rate_limit()["rate"]
    limit = rate_limit["limit"]
    remaining = rate_limit["remaining"]
    reset = datetime.fromtimestamp(rate_limit["reset"], tz=UTC)
    print(f"{remaining}/{limit} rate limit remaining")
    print(f"Reset at {reset} UTC (in {reset - datetime.now(UTC)})")
    return gh
