"""Acting as a GitHub App installation instead of the human running espr.

With a `github_app` block in config.json the app's private key is read from
1Password with `op read`, exchanged for installation tokens that are refreshed
before they expire, and every git command run through ``Project.run_git``
commits and authenticates as the app's bot user.

Only the process boundary (`op`, and `git push` where a network is needed) and
the HTTP transport are faked. JWTs are signed with a throwaway RSA key and
decoded with its public key, and local git commands run for real.
"""

import base64
import importlib
import json
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import jwt
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import esphomerelease.github as github_mod
from esphomerelease.exceptions import EsphomeReleaseError

APP_ID = 247347
INSTALLATION_ID = 30173410
REFERENCE = "op://vault/item/private key"
TOKEN_URL = f"https://api.github.com/app/installations/{INSTALLATION_ID}/access_tokens"
APP_URL = "https://api.github.com/app"
BOT_USER_URL = "https://api.github.com/users/esphome%5Bbot%5D"
BOT_NAME = "esphome[bot]"
BOT_EMAIL = "115708604+esphome[bot]@users.noreply.github.com"

_REAL_RUN = subprocess.run


class FakeCompletedProcess:
    def __init__(self, returncode: int = 0, stdout: Any = "", stderr: Any = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def pem(rsa_key: rsa.RSAPrivateKey) -> str:
    return rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def app_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Configure github_app and start from empty process-lifetime caches."""
    monkeypatch.setitem(
        github_mod.CONFIG,
        "github_app",
        {"app_id": APP_ID, "installation_id": INSTALLATION_ID, "private_key": REFERENCE},
    )
    monkeypatch.setattr(github_mod, "_app_private_key", None)
    monkeypatch.setattr(github_mod, "_app_token", None)
    monkeypatch.setattr(github_mod, "_bot_identity", None)
    github_mod._user_token.cache_clear()
    github_mod.get_session.cache_clear()
    yield
    github_mod._user_token.cache_clear()
    github_mod.get_session.cache_clear()


class Processes:
    """Fakes `op` (and optionally `git push`); every other command runs for real."""

    def __init__(self, pem: str) -> None:
        self.op_results: list[Any] = [FakeCompletedProcess(stdout=pem + "\n")]
        self.op_calls: list[list[str]] = []
        self.pushes: list[tuple[list[str], dict[str, Any]]] = []
        self.fake_push = False

    def run(self, args: Any, **kwargs: Any) -> Any:
        args = list(args)
        if args[0] == "op":
            self.op_calls.append(args)
            result = self.op_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        if self.fake_push and args[:2] == ["git", "push"]:
            self.pushes.append((args, kwargs))
            return FakeCompletedProcess(stdout=b"", stderr=b"")
        return _REAL_RUN(args, **kwargs)


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch, pem: str) -> Processes:
    procs = Processes(pem)
    monkeypatch.setattr(subprocess, "run", procs.run)
    return procs


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def json_response(request: requests.PreparedRequest, status: int, body: Any) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp.reason = {200: "OK", 201: "Created", 401: "Unauthorized", 502: "Bad Gateway"}[status]
    resp.url = str(request.url)
    resp.request = request
    if isinstance(body, str):
        resp._content = body.encode()
        resp.headers["Content-Type"] = "text/html"
    else:
        resp._content = json.dumps(body).encode()
        resp.headers["Content-Type"] = "application/json"
    return resp


class Api:
    """Fake GitHub HTTP transport recording every request it sees."""

    def __init__(self) -> None:
        self.requests: list[requests.PreparedRequest] = []
        self.tokens_minted = 0
        self.token_lifetime = timedelta(hours=1)
        self.token_failure: tuple[int, Any] | None = None

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.requests.append(request)
        key = (request.method, request.url)
        if key == ("POST", TOKEN_URL):
            if self.token_failure is not None:
                return json_response(request, *self.token_failure)
            self.tokens_minted += 1
            body = {
                "token": f"ghs_minted{self.tokens_minted}",
                "expires_at": iso(datetime.now(UTC) + self.token_lifetime),
            }
            return json_response(request, 201, body)
        if key == ("GET", APP_URL):
            return json_response(request, 200, {"slug": "esphome", "id": APP_ID})
        if key == ("GET", BOT_USER_URL):
            return json_response(request, 200, {"login": BOT_NAME, "id": 115708604})
        if key == ("GET", "https://api.github.com/rate_limit"):
            return json_response(request, 200, {"rate": {"limit": 5000, "remaining": 4999, "reset": 0}})
        raise AssertionError(f"unexpected request {key}")

    def to(self, url: str) -> list[requests.PreparedRequest]:
        return [r for r in self.requests if r.url == url]


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Api:
    fake = Api()

    def send(session: requests.Session, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        return fake.send(request, **kwargs)

    monkeypatch.setattr(requests.Session, "send", send)
    return fake


def bearer(request: requests.PreparedRequest) -> str:
    header = str(request.headers["Authorization"])
    assert header.startswith("Bearer ")
    return header.removeprefix("Bearer ")


# --- installation tokens ---------------------------------------------------


@pytest.mark.usefixtures("app_mode")
def test_app_token_minted_with_verifiable_jwt(processes: Processes, api: Api, rsa_key: rsa.RSAPrivateKey) -> None:
    """The installation token comes from a JWT signed with the 1Password key."""
    before = int(time.time())

    assert github_mod.get_token() == "ghs_minted1"

    assert processes.op_calls == [["op", "read", REFERENCE]]
    (mint,) = api.to(TOKEN_URL)
    assert mint.method == "POST"
    assert mint.headers["Accept"] == "application/vnd.github+json"
    claims = jwt.decode(bearer(mint), rsa_key.public_key(), algorithms=["RS256"])
    assert claims["iss"] == str(APP_ID)
    assert before - 61 <= claims["iat"] <= int(time.time()) - 60
    assert claims["exp"] - claims["iat"] == 10 * 60
    assert claims["exp"] < int(time.time()) + 10 * 60


@pytest.mark.usefixtures("app_mode")
def test_valid_token_is_reused(processes: Processes, api: Api) -> None:
    """A token with plenty of life left is not re-minted."""
    assert github_mod.get_token() == "ghs_minted1"
    assert github_mod.get_token() == "ghs_minted1"
    assert api.tokens_minted == 1


@pytest.mark.usefixtures("app_mode")
def test_token_near_expiry_is_refreshed(processes: Processes, api: Api) -> None:
    """Within the refresh margin a new token is minted; op still prompts once."""
    api.token_lifetime = timedelta(minutes=4)

    assert github_mod.get_token() == "ghs_minted1"
    assert github_mod.get_token() == "ghs_minted2"
    assert api.tokens_minted == 2
    assert len(processes.op_calls) == 1


@pytest.mark.usefixtures("app_mode")
def test_op_not_installed(processes: Processes, api: Api) -> None:
    processes.op_results = [FileNotFoundError("op")]

    with pytest.raises(EsphomeReleaseError) as err:
        github_mod.get_token()

    message = str(err.value)
    assert "1Password CLI (op) is not installed" in message
    assert "desktop app integration" in message
    assert api.requests == []


@pytest.mark.usefixtures("app_mode")
def test_op_failure_reports_stderr(processes: Processes, api: Api) -> None:
    processes.op_results = [FakeCompletedProcess(returncode=1, stderr="[ERROR] could not find item\n")]

    with pytest.raises(EsphomeReleaseError) as err:
        github_mod.get_token()

    message = str(err.value)
    assert "`op read` of the GitHub App private key failed ([ERROR] could not find item)." in message
    assert "Unlock 1Password" in message


@pytest.mark.usefixtures("app_mode")
def test_op_failure_without_detail(processes: Processes, api: Api) -> None:
    processes.op_results = [FakeCompletedProcess(returncode=1)]

    with pytest.raises(EsphomeReleaseError) as err:
        github_mod.get_token()

    assert "`op read` of the GitHub App private key failed. Unlock" in str(err.value)


@pytest.mark.usefixtures("app_mode")
def test_op_empty_output(processes: Processes, api: Api) -> None:
    processes.op_results = [FakeCompletedProcess(stdout="\n")]

    with pytest.raises(EsphomeReleaseError) as err:
        github_mod.get_token()

    assert "returned an empty GitHub App private key" in str(err.value)
    assert api.requests == []


@pytest.mark.usefixtures("app_mode")
def test_token_mint_failure_reports_status_and_message(processes: Processes, api: Api, pem: str) -> None:
    api.token_failure = (401, {"message": "A JSON web token could not be decoded"})

    with pytest.raises(EsphomeReleaseError) as err:
        github_mod.get_token()

    message = str(err.value)
    assert f"POST {TOKEN_URL} failed with HTTP 401: A JSON web token could not be decoded" in message
    assert "PRIVATE KEY" not in message


@pytest.mark.usefixtures("app_mode")
def test_token_mint_failure_without_json_body(processes: Processes, api: Api) -> None:
    api.token_failure = (502, "<html>bad gateway</html>")

    with pytest.raises(EsphomeReleaseError, match="failed with HTTP 502: Bad Gateway"):
        github_mod.get_token()


@pytest.mark.usefixtures("app_mode")
def test_token_mint_failure_json_without_message(processes: Processes, api: Api) -> None:
    api.token_failure = (401, {})

    with pytest.raises(EsphomeReleaseError, match="failed with HTTP 401: Unauthorized"):
        github_mod.get_token()


def test_app_mode_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without github_app the human's token is used, as before."""
    github_mod._user_token.cache_clear()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **kwargs: FakeCompletedProcess(stdout="gho_human\n"),
    )

    assert not github_mod.app_mode_enabled()
    assert github_mod.get_token() == "gho_human"
    github_mod._user_token.cache_clear()


# --- API session -----------------------------------------------------------


@pytest.mark.usefixtures("app_mode")
def test_session_sends_current_token_per_request(processes: Processes, api: Api, capsys: Any) -> None:
    """The real github3 session asks for a current token on every request."""
    api.token_lifetime = timedelta(minutes=4)

    gh = github_mod.get_session()
    assert isinstance(gh.session.auth, github_mod.AppTokenAuth)
    gh.rate_limit()

    rate_calls = api.to("https://api.github.com/rate_limit")
    assert [r.headers["Authorization"] for r in rate_calls] == ["token ghs_minted1", "token ghs_minted2"]
    assert "ghs_minted" not in capsys.readouterr().out


# --- bot identity ----------------------------------------------------------


@pytest.mark.usefixtures("app_mode")
def test_bot_identity_derived_once(processes: Processes, api: Api, rsa_key: rsa.RSAPrivateKey) -> None:
    assert github_mod.bot_identity() == (BOT_NAME, BOT_EMAIL)
    assert github_mod.bot_identity() == (BOT_NAME, BOT_EMAIL)

    (app_req,) = api.to(APP_URL)
    jwt.decode(bearer(app_req), rsa_key.public_key(), algorithms=["RS256"])
    (user_req,) = api.to(BOT_USER_URL)
    assert bearer(user_req) == "ghs_minted1"


# --- git through Project ---------------------------------------------------


@pytest.fixture
def project(cutting: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A Project on a real git repo whose own config would sign commits if allowed."""
    project_mod: ModuleType = importlib.import_module("esphomerelease.project")
    repo = tmp_path / "repo"
    # Keep the human's global git config (and its signing setup) out of the test.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Human"),
        ("config", "user.email", "human@example.com"),
        ("config", "commit.gpgsign", "true"),
        ("config", "gpg.program", "false"),
        ("config", "credential.helper", "store"),
        ("remote", "add", "origin", "git@github.com:esphome/esphome.git"),
    ):
        _REAL_RUN(["git", *args], cwd=repo, check=True, capture_output=True)
    return project_mod.Project(path=str(repo), shortname="esphome")


def expected_basic(token: str) -> str:
    return "Authorization: Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


@pytest.mark.usefixtures("app_mode", "api")
def test_commit_as_bot_without_signing(project: Any, processes: Processes) -> None:
    """A real commit through Project.commit is authored by the bot and unsigned."""
    (project.path / "file.txt").write_text("hello")

    project.commit("Bump version")

    out = project.run_git("log", "-1", "--format=%an|%ae|%cn|%ce|%G?", silent=True).decode().strip()
    assert out == f"{BOT_NAME}|{BOT_EMAIL}|{BOT_NAME}|{BOT_EMAIL}|N"


@pytest.mark.usefixtures("app_mode", "api")
def test_git_sees_token_and_rewrites_without_persisting(project: Any, processes: Processes) -> None:
    git_config_before = (project.path / ".git" / "config").read_text()

    def get(*args: str) -> str:
        return project.run_git("config", *args, silent=True).decode()

    assert get("--get", "http.https://github.com/.extraheader").strip() == expected_basic("ghs_minted1")
    assert get("--get-all", "credential.helper").splitlines() == ["store", ""]
    assert get("--get", "commit.gpgsign").strip() == "false"
    assert get("--get", "tag.gpgsign").strip() == "false"
    url = project.run_git("remote", "get-url", "--push", "origin", silent=True).decode().strip()
    assert url == "https://github.com/esphome/esphome.git"
    url = project.run_git("ls-remote", "--get-url", "ssh://git@github.com/esphome/esphome.git", silent=True)
    assert url.decode().strip() == "https://github.com/esphome/esphome.git"

    assert (project.path / ".git" / "config").read_text() == git_config_before


@pytest.mark.usefixtures("app_mode", "api")
def test_push_gets_token_env_but_never_shows_it(project: Any, processes: Processes, capsys: Any) -> None:
    processes.fake_push = True
    project.branch = "bump-2026.12.0"

    project.push(set_upstream=True)

    ((args, kwargs),) = processes.pushes
    assert args == ["git", "push", "--set-upstream", "origin", "bump-2026.12.0"]
    env = kwargs["env"]
    assert env["GIT_COMMITTER_NAME"] == BOT_NAME
    assert env["PATH"]
    values = [env[f"GIT_CONFIG_VALUE_{n}"] for n in range(int(env["GIT_CONFIG_COUNT"]))]
    assert expected_basic("ghs_minted1") in values
    out = capsys.readouterr().out
    assert "Running: git push --set-upstream origin bump-2026.12.0" in out
    assert "ghs_minted" not in out
    assert base64.b64encode(b"x-access-token:ghs_minted1").decode() not in out


@pytest.mark.usefixtures("app_mode", "api")
def test_existing_git_config_env_is_appended_to(
    project: Any, processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.espr-test")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "kept")

    assert project.run_git("config", "--get", "core.espr-test", silent=True).decode().strip() == "kept"
    assert project.run_git("config", "--get", "tag.gpgsign", silent=True).decode().strip() == "false"


@pytest.mark.usefixtures("app_mode", "api")
def test_caller_env_is_respected(project: Any, processes: Processes) -> None:
    processes.fake_push = True
    caller_env = {
        "ESPR_CALLER": "yes",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "a.b",
        "GIT_CONFIG_VALUE_0": "1",
        "GIT_CONFIG_KEY_1": "c.d",
        "GIT_CONFIG_VALUE_1": "2",
    }

    project.run_git("push", env=caller_env)

    ((_, kwargs),) = processes.pushes
    env = kwargs["env"]
    assert env["ESPR_CALLER"] == "yes"
    assert env["PATH"]
    assert env["GIT_CONFIG_KEY_1"] == "c.d"
    assert env["GIT_CONFIG_KEY_2"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_COUNT"] == "8"
    assert caller_env["GIT_CONFIG_COUNT"] == "2"


def test_human_mode_git_gets_no_env(cutting: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without github_app, run_git passes no env, leaving git as the human."""
    project_mod = importlib.import_module("esphomerelease.project")
    seen: list[dict[str, Any]] = []

    def fake_run(args: Any, **kwargs: Any) -> FakeCompletedProcess:
        seen.append(kwargs)
        return FakeCompletedProcess(stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    proj = project_mod.Project(path=str(tmp_path / "repo"), shortname="esphome")

    proj.push()

    assert "env" not in seen[0]
