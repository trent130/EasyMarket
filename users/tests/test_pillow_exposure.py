"""Guards for the accepted-risk decision on CVE-2026-137940 (Pillow ImageMath).

The advisory is only reachable when ImageMath integer divide/modulo runs on a
crafted image. These checks fail if that exposure assumption stops holding:
project code starts using ImageMath, or the upload serializers stop rejecting
the image formats outside their allowlists. See
docs/security/dependency-advisories.md.
"""

import ast
import io
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from products.serializers import ImageUploadSerializer
from users.serializers import AvatarUploadSerializer

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SCAN_EXCLUDED_DIRS = {
    '.git',
    '.venv',
    'venv',
    'node_modules',
    'worktrees',
    '__pycache__',
    'media',
    'staticfiles',
}


def _project_python_files():
    for path in PROJECT_ROOT.rglob('*.py'):
        if any(part in _SCAN_EXCLUDED_DIRS for part in path.relative_to(PROJECT_ROOT).parts):
            continue
        # The guard itself names ImageMath in its AST checks.
        if path.resolve() == Path(__file__).resolve():
            continue
        yield path


def _imagemath_uses(path):
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {'ImageMath', 'PIL.ImageMath'}:
                    yield node.lineno
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            names = {alias.name for alias in node.names}
            if module in {'ImageMath', 'PIL.ImageMath'} or 'ImageMath' in names:
                yield node.lineno
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            # ImageMath.divide(...) / ImageMath.modulo(...)
            if node.value.id == 'ImageMath':
                yield node.lineno


def test_project_code_does_not_use_imagemath():
    offenders = [
        f'{path.relative_to(PROJECT_ROOT)}:{line}'
        for path in _project_python_files()
        for line in _imagemath_uses(path)
    ]

    assert offenders == [], (
        'CVE-2026-137940 becomes reachable once ImageMath runs on user images; '
        f'require Pillow >= 13.1.0 first. Found: {", ".join(offenders)}'
    )


def _image_bytes(image_format):
    buffer = io.BytesIO()
    Image.new('RGB', (16, 16)).save(buffer, format=image_format)
    return buffer.getvalue()


def test_avatar_serializer_rejects_tiff():
    upload = SimpleUploadedFile('avatar.tiff', _image_bytes('TIFF'), content_type='image/tiff')

    serializer = AvatarUploadSerializer(data={'avatar': upload})

    assert not serializer.is_valid()
    assert 'avatar' in serializer.errors


def test_product_image_serializer_rejects_tiff_mime_type():
    upload = SimpleUploadedFile('product.tiff', _image_bytes('TIFF'), content_type='image/tiff')

    serializer = ImageUploadSerializer(data={'image': upload})

    assert not serializer.is_valid()
    assert 'image' in serializer.errors
