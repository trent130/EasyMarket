# Operations

## Rotating the 2FA encryption key

TOTP secrets are encrypted at rest with Fernet (see `users/utils/crypto.py`).
The key material comes from `TWO_FACTOR_ENCRYPTION_KEY`:

- Comma-separated list of high-entropy strings: `TWO_FACTOR_ENCRYPTION_KEY="<new>,<old>"`.
- The **first** entry encrypts new values.
- **Every** entry is tried when decrypting, so old ciphertext keeps working
  while a rotation is in progress.
- When unset, a key derived from `SECRET_KEY` is used. It is always accepted
  as the last fallback, because data written before `TWO_FACTOR_ENCRYPTION_KEY`
  existed (including the rows handled by users migration 0007) was encrypted
  with it.

If no configured key can decrypt a stored secret, `consume_totp` logs a
warning and returns `False` instead of raising: the user is not locked out,
they can still sign in with a backup code and re-enroll their authenticator.

### Procedure (no user lockout)

1. Generate a new key:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(50))"
   ```

2. Prepend it to the list and deploy:

   ```dotenv
   TWO_FACTOR_ENCRYPTION_KEY="<new>,<old>"
   ```

   New writes use `<new>`; existing secrets still decrypt with `<old>`.

3. Re-encrypt stored secrets with the new primary key (check first, then apply):

   ```bash
   python manage.py reencrypt_2fa_secrets --dry-run
   python manage.py reencrypt_2fa_secrets
   ```

   The command reports secrets it cannot decrypt (they will keep working only
   while their key stays configured).

4. Drop the old key and deploy again:

   ```dotenv
   TWO_FACTOR_ENCRYPTION_KEY="<new>"
   ```

5. Keep the old key in a secret manager until step 4 has been verified: without
   it, users whose secrets were not re-encrypted fall back to backup codes.

Set `TWO_FACTOR_ENCRYPTION_KEY` **before** rotating `SECRET_KEY`: rotating
`SECRET_KEY` invalidates the derived fallback for any secret that was never
re-encrypted with a dedicated key.

## Redis outage

Redis backs several things with different failure policies:

| Use | Alias / setting | Policy on outage |
| --- | --- | --- |
| Sessions | `SESSION_ENGINE` = database | Unaffected: sessions live in the database. |
| General caching (listings, throttles, M-Pesa token) | `CACHES['default']`, `IGNORE_EXCEPTIONS=True` | Best effort: reads miss, writes are dropped. |
| Lockout counters, 2FA challenges, TOTP replay guard | `CACHES['security']`, no `IGNORE_EXCEPTIONS` | Fail closed: the API returns 503. |
| WebSocket channel layer | `CHANNEL_LAYERS` | WebSockets are unavailable until Redis returns. |

Trade-off: failing closed means nobody can sign in - or complete a 2FA
challenge, even with a backup code - while the security cache is down. But the
alternative is worse: treating a cache miss as "not locked" would silently
disable lockout and 2FA replay protection exactly when they matter, and every
request would still pay a Redis timeout. With the policy above, a Redis outage
degrades browsing but never weakens authentication, and it never signs anyone
out (sessions are in the database).

Operationally: keep Redis highly available, monitor it, and do **not** add
`IGNORE_EXCEPTIONS` to the `security` alias - a silent miss is
indistinguishable from a clean state.

## In-memory channel layer and cache (development only)

`DEBUG=False` refuses to boot without Redis unless
`ALLOW_IN_MEMORY_CHANNEL_LAYER=1` is set. That escape hatch switches
`CHANNEL_LAYERS` and both `CACHES` aliases to per-process in-memory backends
(`InMemoryChannelLayer`, `LocMemCache`).

LocMem state lives inside each worker process. With more than one worker
(gunicorn/uvicorn workers, several containers) it is not shared:

- Lockout counters are per worker, so an attacker gets a fresh set of
  attempts on every worker.
- A 2FA challenge created by one worker is invisible to the others, so
  completing sign-in can fail at random.
- The TOTP replay guard is per worker, so the same code can be accepted
  twice on different workers.

Use it only for a single-process development or test setup. Production
requires Redis (`REDIS_HOST`), which keeps this state shared across workers.

## Third-party migration drift (django-daraja)

`django-daraja==1.3.0` ships migrations generated for an older Django. Under
the current Django its `accesstoken.id` field no longer matches the model, so
a global `python manage.py makemigrations --check` wants to create
`0003_alter_accesstoken_id` inside site-packages (confirm with
`python manage.py makemigrations django_daraja --check --dry-run`).

Scope the check to this project's apps instead:

```bash
python manage.py makemigrations --check --dry-run <project-app-labels>
```

If a truly global check is needed, run it with a settings override that
disables that app's migrations for the check only:

```python
MIGRATION_MODULES = {'django_daraja': None}
```

Do not put that override in the production settings: it stops `migrate` from
applying the package's migrations. Do not vendor or patch the package.

