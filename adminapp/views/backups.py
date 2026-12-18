import re
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from users.permissions import IsAppAdmin, TwoFactorVerified

from ..models import AuditLog

_BACKUP_ID_RE = re.compile(r'^[0-9A-Za-z_]+$')

# A full database dump contains every user's data, so backups live under the
# private media prefix: they are never served publicly and only the admin API
# can read them back.
def _backup_dir():
    return Path(settings.MEDIA_ROOT) / settings.MEDIA_PRIVATE_PREFIX / 'backups'


def _backup_path(backup_id):
    """Resolve a backup id, rejecting anything that could escape the dir."""
    if not _BACKUP_ID_RE.fullmatch(backup_id or ''):
        raise Http404
    return _backup_dir() / f'{backup_id}.json'


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def create_backup(request):
    """Write a JSON dump of the database into the private media storage."""
    backup_id = f"backup_{timezone.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    backup_dir = _backup_dir()
    path = backup_dir / f'{backup_id}.json'
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with path.open('w', encoding='utf-8') as dump:
            call_command(
                'dumpdata',
                # Recreated by migrate/post_migrate on restore; dumping them
                # would collide with the rows already in the database.
                exclude=['contenttypes', 'auth.permission', 'sessions', 'admin.logentry'],
                indent=2,
                stdout=dump,
            )
    except Exception as e:
        path.unlink(missing_ok=True)
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    AuditLog.objects.create(
        user=request.user,
        action='create',
        model_name='Backup',
        object_id=backup_id,
        object_repr=f"System Backup {backup_id}",
        changes={'created_by': request.user.username},
        ip_address=request.META.get('REMOTE_ADDR')
    )

    return Response({
        'message': 'Backup created successfully',
        'backup_id': backup_id,
        'created_at': timezone.now().isoformat(),
        'size': path.stat().st_size,
    })


@api_view(['POST'])
@permission_classes([IsAppAdmin, TwoFactorVerified])
def restore_backup(request, backup_id):
    """Restore a backup written by create_backup (JSON dumpdata fixture)."""
    path = _backup_path(backup_id)
    if not path.is_file():
        return Response(
            {'error': f'Backup {backup_id} not found'},
            status=status.HTTP_404_NOT_FOUND
        )

    try:
        call_command('loaddata', str(path), verbosity=0)
    except Exception as e:
        return Response(
            {'error': str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    AuditLog.objects.create(
        user=request.user,
        action='import',
        model_name='Backup',
        object_id=backup_id,
        object_repr=f"System Backup Restore {backup_id}",
        changes={'restored_by': request.user.username},
        ip_address=request.META.get('REMOTE_ADDR')
    )

    return Response({
        'message': f'Backup {backup_id} restored successfully',
        'restored_at': timezone.now().isoformat()
    })
