"""Helpers for credential-derived state that must not outlive a change."""

RESET_STATE_FIELDS = ('reset_token', 'reset_token_expiry')


def clear_password_reset_state(user, update_fields=None):
    """Invalidate any outstanding password reset token for ``user``.

    Only mutates the instance; the caller persists it. When ``update_fields``
    is given, it is returned extended with the reset fields so that the reset
    state is cleared in the same UPDATE as the credential change (and can
    never be left behind by a partial save).
    """
    user.reset_token = ''
    user.reset_token_expiry = None
    if update_fields is None:
        return list(RESET_STATE_FIELDS)
    fields = list(update_fields)
    fields.extend(field for field in RESET_STATE_FIELDS if field not in fields)
    return fields
