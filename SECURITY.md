# Security

## Committed database file (vuln-0015, CWE-256)

`db.sqlite3` was committed 28 times between 2024-04-07 and 2024-09-27 and is
still reachable in public git history. The current tree is clean and
`.gitignore` lists it, but anyone can check out an old commit and read the
database: it contained real account rows (including two superusers at one
point), PBKDF2 password hashes, emails, session keys and a stored Daraja
OAuth token.

### What to do

1. Reset the password of every account that appeared in the committed
   database, and sign those accounts out everywhere (invalidate sessions and
   JWTs, re-enroll 2FA where it was enabled):
   `admin@essy.com`, `gheor@easymarket.com`, `larrymax@gmail.com`,
   `gifted@gmail.com` - the addresses already published in the report.
   Account owners have to do this themselves; a deployment cannot reset
   their passwords for them.
2. Those addresses may reuse the same password on other services. For each
   one, reset it wherever that password was used - the email provider first,
   since it is the recovery channel - and revoke active sessions and app
   passwords there.
3. Rotate every secret that may have been in the database or its environment:
   `SECRET_KEY` (this also invalidates old sessions), the Daraja consumer
   secret and passkey, and any email or payment credentials.
4. Confirm whether this was ever a production database: check deployment and
   backup records, the settings it was created with, and who could read the
   repository. Until that is confirmed, treat every row as production data -
   the accounts above are certainly real.

### Removing it from history

The file appears in 28 commits from `fede10c5` (2024-04-07) to `85bd3af`
(2024-09-27), so deleting it in a new commit is not enough: the old blobs stay
reachable. Rewrite every branch and tag that contains those commits:

```bash
# Work on a fresh mirror; never rewrite the shared checkout in place.
git clone --mirror <repository> easymarket-rewrite.git
cd easymarket-rewrite.git
git filter-repo --invert-paths --path db.sqlite3 --path-glob '*.sqlite3'
git push --force --all
git push --force --tags
```

(`filter-repo` is the maintained replacement for `git filter-branch`; BFG
works too.) Then:

- Tell every collaborator to re-clone - their old clones still contain the
  blobs.
- Ask the hosting provider to garbage-collect and purge cached views of the
  old commits (GitHub Support does this for sensitive data).
- Invalidate forks and any CI caches that copied the repository.
- Verify from a fresh clone: `git log --all --oneline -- db.sqlite3` must
  print nothing and `git cat-file -e 85bd3af:db.sqlite3` must fail.
- Rotate the secrets listed above even after the rewrite: nobody can prove the
  blobs were not fetched while they were public.

Prevention is handled by `scripts/check_no_db_files.py`,
`scripts/db_file_allowlist.txt`, `.github/workflows/db-file-guard.yml` and the
database patterns in `.gitignore`.
