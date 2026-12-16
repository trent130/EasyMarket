# Rotating the leaked email and M-Pesa credentials

The Gmail SMTP sender address and its plaintext password were committed to
`students/settings.py` and `.env` in commits `1856ab4`, `f7c9a30`, `a7065ee`,
`9d035aa` and `fede10c5`, and they remain in the public git history. One
password variant was also reused as the M-Pesa initiator security credential.
Treat every value from those commits as compromised: rewriting history does
not un-leak them, so rotation is the only remediation.

No credential value is recorded in this document.

## What the code does now

`students/settings.py` reads `EMAIL_HOST_USER` and `EMAIL_HOST_PASSWORD` from
the environment only. When either is missing or empty it selects Django's
console email backend instead of SMTP with empty credentials.
`.env.example` and `.env.production.example` keep both values empty, and
`students/tests/test_settings.py` fails if a literal assignment comes back.

## Rotation checklist

1. **Rotate the mailbox password.** Sign in to the Gmail account that owns the
   sender address and change its password. Do not reuse the old value
   anywhere.
2. **Revoke sessions and app passwords.** Sign out all sessions and delete
   every app password and OAuth grant for the mailbox. Create a new app
   password only if SMTP is still needed temporarily.
3. **Audit sent mail.** Review Sent, Trash, forwarding rules and filters for
   the mailbox, plus recent security activity, for unauthorized use. Remove
   anything an attacker added.
4. **Rotate the M-Pesa initiator credential.** The same password variant was
   used as the initiator security credential (`MPESA_INITIATOR_USERNAME` /
   `MPESA_INITIATOR_SECURITY_CREDENTIALS`). Regenerate it with Safaricom/the
   Daraja portal, update the deployment secret, and review recent
   transactions for that initiator.
5. **Replace the personal mailbox with a scoped transactional sender.** Use a
   dedicated sending account or domain (for example a transactional email
   provider) restricted to sending only. Store the credential in the
   deployment's secret manager or environment variables, never in the repo,
   and set `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` and `DEFAULT_FROM_EMAIL`
   there.

After rotating, update the deployed environment and restart the app.

History rewriting and force-pushing are intentionally out of scope; the
exposed values must be assumed public forever. Switching away from Gmail may
also require making `EMAIL_HOST`/`EMAIL_PORT` configurable, which is a
separate settings change.
