# Leaked GitHub token remediation

A GitHub personal access token was committed to `README.md` in commit
`370c842` and removed in `a021ceb`. The repository is public and the value is
still reachable in history (it was also added on non-main refs by `ee5970e`,
and the remove commit `cecf978` only rewrites one ref), so deleting it from
`HEAD` is not enough. Anyone who can clone the repository can read it.

Never paste the token into an issue, chat, log or this document. Refer to the
commit hashes instead.

## 1. Revoke the token first

Do this before any cleanup; history rewrites do not invalidate a live token.

1. GitHub -> Settings -> Developer settings -> Personal access tokens
   (classic or fine-grained) -> delete/revoke the token.
2. Rotate anything that consumed it (CI secrets, deployment configs, local
   `.env` files) and update the consumers.
3. If it belonged to another account or organization, ask that owner to
   revoke it as well.

## 2. Audit what it could have been used for

- Security log: <https://github.com/settings/security-log>
- Account settings: active sessions, SSH/GPG keys, OAuth apps, other tokens.
- Organization audit log, if the token had org access.
- Repositories the token could reach: look for unexpected pushes, releases,
  workflow runs, packages or settings changes.
- GitHub emails about new sign-ins or token activity.

## 3. Rewrite history

Coordinate before pushing: every clone and fork keeps the old history until
it is updated or discarded. Announce a short freeze on the repository.

```bash
# Fresh mirror clone (do not reuse a working clone).
git clone --mirror https://github.com/<owner>/EasyMarket.git easymarket.git
cd easymarket.git

# Replace every GitHub token shape, without ever copying the value.
cat > expressions.txt <<'EOF'
regex:ghp_[A-Za-z0-9]{36}==>REDACTED
regex:github_pat_[A-Za-z0-9_]{22,}==>REDACTED
EOF

git filter-repo --replace-text expressions.txt
```

`git filter-repo` rewrites all refs and tags in a mirror. Verify before
pushing that the history is clean, for example with the repository's
gitleaks config:

```bash
gitleaks git --redact --verbose .
```

Then force-push every ref and ask everyone to re-clone:

```bash
git push --force --mirror origin
```

Delete any saved reflogs or backup branches on other machines that still
contain the old commits.

## 4. Forks and clones

- List the forks of the repository and ask their owners to delete them or
  repeat the rewrite. A push to the parent does not update forks.
- Contributors with old clones still have the token locally; ask them to
  re-clone rather than pull.
- Check CI caches, build artifacts, release assets and package registries for
  copies of the value.

## 5. Ask GitHub Support to purge cached views

Even after a force-push, GitHub can keep unreachable commits reachable by
their SHA through the web UI and API for some time. Open a private ticket at
<https://support.github.com/contact> referencing the repository and the
commit hashes (`370c842`, `a021ceb`, `ee5970e`, `cecf978`) and ask for the
cached/unreachable objects to be purged. Do not include the token itself.

## 6. Prevent recurrence

- Enable **Secret scanning** and **Push protection** in the repository's
  Settings -> Code security and analysis. Both are free for public
  repositories, and push protection blocks new tokens before they land.
- Keep `.env` out of git (it is already in `.gitignore`); commit
  `.env.example` with empty values instead.
- Treat any token pasted into chat, tickets or logs as leaked and rotate it.

## 7. Tooling in this repository

| File | Purpose |
| --- | --- |
| `.gitleaks.toml` | Rules for GitHub PATs, AWS keys, private keys and generic API keys. |
| `.github/workflows/secret-scan.yml` | Scans the full history on push/PR and fails on findings. |
| `.pre-commit-config.yaml` | Runs the same scan on staged changes before each commit. |

Local setup:

```bash
pip install pre-commit
pre-commit install
```

Full-history scan by hand:

```bash
gitleaks git --redact --verbose .
```

The CI job will keep flagging the historical token until the history is
rewritten. That is intentional: it tracks the open issue rather than hiding
it.
