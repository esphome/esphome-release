# ESPHome Release Scripts

This repo contains ESPHome's 90% automated release scripts.

See [NOTES.md](NOTES.md) for more information on the release process.

To install use the command `uv sync`, then run the tool with `uv run esphomerelease` (or the shorter alias `uv run espr`). Lint with `uv run ruff check`, format with `uv run ruff format`, type check with `uv run ty check` and test with `uv run pytest`.

The scripts use a configuration file with the local paths to the various repos in the `config.json` file.

`config.json` is checked in with relative paths to the sibling checkouts of the other repos, so it works as is when they sit next to this folder. If your checkouts live elsewhere, edit the `*_path` values to point at them. It must never contain secrets (see below), as it is committed. It is read from the current directory; if `espr` is run from another directory it switches to its own install folder automatically when that holds a `config.json`. If that cannot be found it lists nearby folders (parent, sibling or child) holding a `config.json` and exits.

## Secrets check

`config.json` is committed, so a [prek](https://github.com/j178/prek) hook (configured in `prek.toml`) rejects it if it contains a GitHub token or a private key. Enable it once with:

```bash
uv run prek install
```

## GitHub authentication

The GitHub API calls authenticate with the token stored by the [GitHub CLI](https://cli.github.com/), which is read at runtime with `gh auth token`. Nothing needs to be added to `config.json`, so no GitHub secret is kept in a plaintext file in this folder and access is revoked centrally through `gh`.

Authenticate once with:

```bash
gh auth login
```

The token needs the `repo` scope to create releases and pull requests. If it is missing, the API answers with a 403 rather than anything obvious, so grant it with:

```bash
gh auth refresh -s repo
```

### Acting as the GitHub App

Instead of acting as you, the tool can act as the `esphome[bot]` GitHub App installation. The checked-in `config.json` already has a `github_app` key:

```json
"github_app": {
  "app_id": 247347,
  "installation_id": 30173410,
  "private_key": "op://ESPHome/tb3zhfnk7dtpc6u7boqcos57aq/esphome.2026-11-24.private-key.pem"
}
```

`private_key` is a 1Password secret reference to the app's PEM private key. It is read once per run with `op read`, so this needs the [1Password CLI](https://developer.1password.com/docs/cli/) (`op`) with the desktop app integration enabled. The key is kept in memory only and never written to disk.

With `github_app` set, every API call uses an installation token that is refreshed automatically before it expires, and every git command the tool runs commits as the bot (`<slug>[bot]` with its `users.noreply.github.com` address, signing disabled) and pushes and fetches over HTTPS with that token. The token is passed through git's environment config, never stored in `.git/config` or the remote URL, and SSH `github.com` remotes are rewritten to HTTPS for those commands. Remove the `github_app` block from `config.json` and the tool acts as you via `gh`, exactly as above.

The app must be a bypass actor on the protected-branch rulesets of the repositories, or its merges and pushes to those branches are rejected.
