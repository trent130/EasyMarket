"""Re-encrypt stored 2FA secrets with the current primary encryption key."""
from cryptography.fernet import InvalidToken
from django.core.management.base import BaseCommand

from users.models import CustomUser
from users.utils.crypto import decrypt_secret, encrypt_secret


class Command(BaseCommand):
    help = (
        'Re-encrypt every stored 2FA secret with the first '
        'TWO_FACTOR_ENCRYPTION_KEY. Run after prepending a new key and before '
        'removing the old one (see docs/operations.md).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report what would be re-encrypted without writing.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        reencrypted = skipped = 0
        users = CustomUser.objects.exclude(two_factor_secret__isnull=True).exclude(two_factor_secret='')
        for user in users.iterator():
            try:
                plaintext = decrypt_secret(user.two_factor_secret)
            except InvalidToken:
                skipped += 1
                self.stderr.write(
                    f'Skipping user {user.pk}: secret cannot be decrypted '
                    'with any configured key'
                )
                continue
            if not dry_run:
                CustomUser.objects.filter(pk=user.pk).update(
                    two_factor_secret=encrypt_secret(plaintext)
                )
            reencrypted += 1
        verb = 'Would re-encrypt' if dry_run else 'Re-encrypted'
        self.stdout.write(f'{verb} {reencrypted} secret(s), skipped {skipped}.')
