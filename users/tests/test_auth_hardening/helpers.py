"""Regression tests for the hardened authentication / 2FA flows."""

import pyotp
from rest_framework_simplejwt.tokens import AccessToken

from users.models import CustomUser, Student

PASSWORD = 'StrongPass1!'


def make_student(email='student@example.com', username='student', enable_2fa=False, secret=None):
    user = CustomUser.objects.create_user(
        email=email, username=username, first_name='Stu', password=PASSWORD,
        user_type='student',
    )
    student = Student.objects.get(user=user)
    if secret or enable_2fa:
        secret = secret or pyotp.random_base32()
        user.set_totp_secret(secret)
        user.two_factor_enabled = enable_2fa
        user.save()
    return student

def access_for(user, two_factor=False):
    token = AccessToken.for_user(user)
    token['token_version'] = user.token_version
    token['2fa'] = two_factor
    return str(token)

def auth_headers(user, two_factor=False):
    return {'HTTP_AUTHORIZATION': f'Bearer {access_for(user, two_factor)}'}

def wrong_totp(secret):
    totp = pyotp.TOTP(secret)
    candidate = '000000'
    while totp.verify(candidate, valid_window=1):
        candidate = f'{int(candidate) + 1:06d}'
    return candidate

def challenge_for(client, student):
    resp = client.post(
        '/api/users/auth/signin/',
        {'username_or_email': student.user.username, 'password': PASSWORD},
        content_type='application/json',
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data['requires_2fa'] is True
    return data['challenge_token']

def race_next_user_save(monkeypatch, callback):
    """Run ``callback`` just before the next ``CustomUser.save`` commits."""
    real_save = CustomUser.save
    state = {'armed': True}

    def save(self, *args, **kwargs):
        if state['armed']:
            state['armed'] = False
            callback()
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(CustomUser, 'save', save)
