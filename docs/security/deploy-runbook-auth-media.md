# Deploy runbook: auth and media findings (vuln-0004, 0006, 0009, 0010, 0011)

All five reports describe the same root cause: a deployed build that predates
the fixes already merged on `main`. There is nothing to re-fix here - the job
is to deploy the current build, prove the holes are closed, and rotate what the
exposure may have leaked.

| Finding | Severity | Fix on `main` | Regression test |
| --- | --- | --- | --- |
| vuln-0004 | HIGH | `students/urls.py::serve_media` resolves the path against `MEDIA_ROOT` | `students/tests/test_media_serving.py` |
| vuln-0006 | MEDIUM | global `2fa` claim check in `TokenVersionJWTAuthentication` + revocation on enrolment | `users/tests/test_2fa_enforcement.py` |
| vuln-0009 | CRITICAL | `SECRET_KEY`/`JWT_SIGNING_KEY` validation, dedicated `SIMPLE_JWT['SIGNING_KEY']` | `students/tests/test_settings.py` |
| vuln-0010 | MEDIUM | reset-token state cleared in the same UPDATE as the password | `users/tests/test_auth_hardening.py` (password-reset cases) |
| vuln-0011 | LOW | lockout-protected `/admin/login/` view | `users/tests/test_admin_login_lockout.py` |

## 0. Common preconditions

- [ ] Deploy `main` - it contains every fix in the table above.
- [ ] `DEBUG=False` in production. With `DEBUG=True`, Django serves `/media/`
      itself, leaks settings (including `MEDIA_ROOT`) in error pages, and
      exposes the vuln-0004/0008 class of issues; never run production with it.
- [ ] Real secrets in the environment (never in the repo): `SECRET_KEY`,
      `JWT_SIGNING_KEY` (distinct, see vuln-0009), `ALLOWED_HOSTS`,
      `TWO_FACTOR_ENCRYPTION_KEY` (see `docs/operations.md`).
- [ ] Redis reachable - the `security` cache fails closed on lockout, 2FA
      challenges and replay guards.
- [ ] `python manage.py migrate`
- [ ] `python manage.py collectstatic --noinput`
- [ ] Restart **every** API/worker process (a stale worker keeps the old code).

Offline verification before touching the deployment:

```bash
SECRET_KEY=ci-only-not-for-deployment \
JWT_SIGNING_KEY=ci-only-jwt-signing-key-0123456789-abcdefghijklmnopqrstuvwxyz \
DEBUG=True \
python -m pytest -q \
  students/tests/test_media_serving.py \
  students/tests/test_settings.py \
  users/tests/test_2fa_enforcement.py \
  users/tests/test_admin_login_lockout.py \
  users/tests/test_auth_hardening.py
```

Expected: exit code 0, no failures. The live probes below then confirm the
same behaviour on the deployed process.

## 1. vuln-0004 - private media via encoded-slash traversal

**Preconditions:** common checklist; no migration. The PoC only reaches the
view because `%2F` separators are unquoted after URL resolution, so it is
`DEBUG=True` exposure through Django's media route - in production
(`DEBUG=False`) every `/media/` request through Django must be 404 and the
fronting web server serves only the public subtree.

**Verify (regression):** `pytest -q students/tests/test_media_serving.py`.
`test_encoded_slash_traversal_poc_is_closed` sends
`/media/%2e%2e%2fmedia%2fprivate%2fsecret.txt`, asserts the request still
resolves to `serve_media` with the intact `../media/private/...` path, and
asserts it is not served.

**Verify (live, DEBUG=True staging only):**

```bash
BASE=http://<host>:8000
# private file, direct path
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/media/private/probe-secret.txt"
# expected 404
# the vuln-0004 PoC: encoded dots and separators
curl -s -o /dev/null -w '%{http_code}\n' --path-as-is \
  "$BASE/media/%2e%2e%2fmedia%2fprivate%2fprobe-secret.txt"
# expected 404 (never 200)
# containment: escaping MEDIA_ROOT
curl -s -o /dev/null -w '%{http_code}\n' --path-as-is "$BASE/media/%2e%2e%2fdb.sqlite3"
# expected 404 (or 400 from safe_join)
# control: public media still served
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/media/avatars/default.jpg"
# expected 200
```

In production (`DEBUG=False`) the control is also 404 through Django; check
the file server instead: `curl -I $PUBLIC_URL/media/avatars/default.jpg` -> 200
and `curl -I $PUBLIC_URL/media/private/anything` -> 404.

**Post-exposure:** while the stale build ran, everything under
`MEDIA_ROOT/private` (verification documents, database backups) was readable
anonymously. Treat those files as disclosed: review them per the data
protection policy, rotate what can be rotated, and move database backups out
of any web-served `MEDIA_ROOT`.

## 2. vuln-0006 - pre-2FA tokens survive enrolment

**Preconditions:** common checklist; no migration. The fix is two controls:
the `2fa` claim is enforced in `TokenVersionJWTAuthentication` for every
non-exempt path, and `verify_2fa` calls `revoke_user_tokens(user)` (refresh
tokens blacklisted, `token_version` bumped).

**Verify (regression):** `pytest -q users/tests/test_2fa_enforcement.py`.
It pins the pre-enrolment access token (401), its refresh token (401), the
replacement pair, the authentication-layer check on a view that overrides
`permission_classes`, and that the challenge/management endpoints stay
reachable.

**Verify (live):** sign in a probe account while 2FA is off, enrol with a valid
TOTP, then replay the old tokens:

```python
# python3 probe_2fa.py  (needs requests, pyotp)
import pyotp, requests

BASE = 'http://<host>:8000'
tokens = requests.post(f'{BASE}/api/users/auth/signin/', json={
    'username_or_email': '<probe-user>', 'password': '<probe-password>',
}).json()
pre_access, pre_refresh = tokens['access'], tokens['refresh']

secret = requests.post(
    f'{BASE}/api/users/auth/2fa/enable/',
    headers={'Authorization': f'Bearer {pre_access}'},
).json()['secret']
requests.post(
    f'{BASE}/api/users/auth/2fa/verify/',
    headers={'Authorization': f'Bearer {pre_access}'},
    json={'token': pyotp.TOTP(secret).now()},
)

for path in ('/api/users/auth/sessions/', '/api/marketplace/cart/',
             '/api/users/auth/me/'):
    print(path, requests.get(
        BASE + path, headers={'Authorization': f'Bearer {pre_access}'},
    ).status_code)
print('refresh', requests.post(
    f'{BASE}/api/users/auth/token/refresh/', json={'refresh': pre_refresh},
).status_code)
```

Expected: every line `401` - the pre-enrolment access token is dead and its
refresh token is blacklisted. Any `200` means the old build is still running.

## 3. vuln-0009 - JWT signed with the known default key

This is the critical one: anyone who knows `change_me` can forge an admin
token. Rotate first, deploy, then invalidate.

**Preconditions:**

1. Generate two **distinct** high-entropy values and store them in the secret
   manager:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(64))"  # SECRET_KEY
   python -c "import secrets; print(secrets.token_urlsafe(64))"  # JWT_SIGNING_KEY
   ```

2. If `TWO_FACTOR_ENCRYPTION_KEY` is unset, set a dedicated one **before**
   rotating `SECRET_KEY`, or stored TOTP secrets encrypted with the
   `SECRET_KEY`-derived fallback become undecryptable (see
   `docs/operations.md`).
3. Set `SECRET_KEY`, `JWT_SIGNING_KEY`, `DEBUG=False`, deploy, `migrate`,
   restart.

**Verify (boot guard):**

```bash
SECRET_KEY=change_me JWT_SIGNING_KEY=<strong-key> python manage.py check
# expected: non-zero exit, "SECRET_KEY must not be a known default value"
SECRET_KEY=<strong-key> python manage.py check
# expected: non-zero exit, "JWT_SIGNING_KEY must be set"
python manage.py check --deploy   # expected: exit 0 with the real env
```

**Verify (live):** forge a token with the old key and send it:

```python
# python3 probe_forged_jwt.py
import base64, hashlib, hmac, json, time, uuid, requests

def b64(data):
    return base64.urlsafe_b64encode(
        json.dumps(data, separators=(',', ':')).encode()
    ).rstrip(b'=').decode()

payload = {'token_type': 'access', 'exp': int(time.time()) + 3600,
           'iat': int(time.time()), 'jti': uuid.uuid4().hex,
           'user_id': '<any-user-uuid>', 'token_version': 0, '2fa': True}
signing_input = b64({'alg': 'HS256', 'typ': 'JWT'}) + '.' + b64(payload)
sig = hmac.new(b'change_me', signing_input.encode(), hashlib.sha256).digest()
token = signing_input + '.' + base64.urlsafe_b64encode(sig).rstrip(b'=').decode()

print(requests.get('http://<host>:8000/api/users/auth/me/',
                   headers={'Authorization': f'Bearer {token}'}).status_code)
```

Expected: `401`. A `200` means the old signing key is still in use.

**Rotate + invalidate outstanding tokens:**

1. Rotate `SECRET_KEY` and `JWT_SIGNING_KEY` (done above) and treat the old
   values as compromised. This alone invalidates every old JWT at signature
   verification, every Django session cookie and every `django.core.signing`
   token (2FA challenge, `default_token_generator` password-reset links).
2. Deploy, migrate, restart.
3. Bump every user's `token_version` and blacklist outstanding refresh tokens
   (defence in depth; also covers tokens that were still valid after the
   deploy):

   ```bash
   python manage.py shell -c "
   from django.contrib.auth import get_user_model
   from users.utils.sessions import revoke_user_tokens
   for user in get_user_model().objects.iterator():
       revoke_user_tokens(user)
   "
   ```

4. Verify: an access token captured before the rotation returns `401` on
   `/api/users/auth/me/`, and `/admin/` asks everyone to sign in again.
5. Consequences to communicate: all users must sign in again; outstanding
   password-reset links must be re-requested; 2FA challenges in flight are
   invalid and the sign-in has to be retried.

## 4. vuln-0010 - stale password-reset token after a password change

**Preconditions:** common checklist; no migration. The fix clears
`reset_token`/`reset_token_expiry` in the same UPDATE that writes the new
password (and on 2FA disable), and redemption returns one generic error.

**Verify (regression):**

```bash
pytest -q users/tests/test_auth_hardening.py -k \
  "change_password_invalidates_outstanding_token or 2fa_disable_invalidates_outstanding_token or token_issued_after_password_change_still_works"
```

**Verify (live):**

1. Sign in as a probe account and keep the access token.
2. `POST /api/users/auth/forgot-password/ {"email": "<probe-email>"}`.
3. Read the issued token from the account row (console e-mail backend):
   `python manage.py shell -c "from users.models import CustomUser as U; print(U.objects.get(email='<probe-email>').reset_token)"`.
4. `POST /api/users/auth/change-password/` with the current and a new
   password (authenticated).
5. `POST /api/users/auth/reset-password/` with the token from step 3.

Expected: step 5 returns `400 {"error": "Invalid or expired reset token"}` -
the same body as a never-issued token - and the password is still the one set
in step 4. A `200` means the old build is running.

## 5. vuln-0011 - no throttle on the Django admin login

**Preconditions:** common checklist; no migration. `/admin/login/` is routed
to the lockout-protected view before `admin.site.urls`, sharing the account and
IP buckets with the API. The `security` cache must be reachable.

**Verify (regression):** `pytest -q users/tests/test_admin_login_lockout.py`.
It covers account and IP buckets, the shared counter with the API, and the
fail-closed `503` when the security cache is unavailable.

**Verify (live):** five wrong admin logins for the same username (browser or a
CSRF-aware script), then:

```bash
# 6th attempt, even with the correct password -> expected 429
# and the API for the same account -> expected 429
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  "$BASE/api/users/auth/signin/" -H 'Content-Type: application/json' \
  -d '{"username_or_email": "<probe-user>", "password": "<correct>"}'
```

Expected: the admin login is refused with the lockout message (`429`) and the
API sign-in for the same account is `429` too. If the security cache is down,
the admin login returns `503` (fail closed) - restore Redis rather than
bypassing it.

## 6. Post-deploy checklist

- [ ] Regression suite above: all pass.
- [ ] 0004 PoC URL returns 404; public media still 200 (or served by the web
      server when `DEBUG=False`).
- [ ] 0006 pre-enrolment access and refresh tokens return 401 after enrolment.
- [ ] 0009 forged `change_me` token returns 401; secrets rotated;
      `token_version` bumped for all users; everyone re-authenticated.
- [ ] 0010 pre-change reset token returns the generic 400 after a password
      change.
- [ ] 0011 admin login locks out after five failures, account- and IP-scoped.
- [ ] `DEBUG=False` confirmed in the deployed settings.
