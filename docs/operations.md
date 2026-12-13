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

