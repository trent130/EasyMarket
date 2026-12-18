
import pytest

from tests.factories import (
    CustomUserFactory,
    ProductFactory,
    StudentFactory,
)

pytestmark = pytest.mark.django_db

pytestmark = pytest.mark.django_db


def _png_upload(name='product.png'):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('RGB', (2, 2), 'red').save(buffer, format='PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


def _oversized_png_upload(name='huge.png', size=(10000, 10000)):
    """A tiny-on-disk PNG that decodes to 100 megapixels (the audit's case)."""
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = io.BytesIO()
    Image.new('1', size).save(buffer, format='PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


class TestProductImageRoundtrip:
    def test_upload_rejects_oversized_pixel_count(self, client, jwt_client_factory):
        student = StudentFactory()
        client = jwt_client_factory(student.user)

        resp = client.post(
            '/api/products/products/my-products/upload-image/',
            {'image': _oversized_png_upload()},
        )

        assert resp.status_code == 400
        assert 'image' in resp.json()

    def test_upload_then_delete_removes_the_file(
        self, client, jwt_client_factory, settings, tmp_path
    ):
        from django.core.files.storage import default_storage

        settings.MEDIA_ROOT = tmp_path
        student = StudentFactory()
        product = ProductFactory(student=student)
        client = jwt_client_factory(student.user)

        upload = client.post(
            '/api/products/products/my-products/upload-image/',
            {'image': _png_upload()},
        )

        assert upload.status_code == 201
        url = upload.json()['url']
        file_path = url.split('/media/', 1)[-1]
        assert default_storage.exists(file_path)

        # delete-image only removes files referenced by the seller's product.
        product.image = file_path
        product.save(update_fields=['image'])

        delete = client.delete(
            '/api/products/products/my-products/delete-image/',
            {'image_url': url},
            content_type='application/json',
        )

        assert delete.status_code == 204
        assert not default_storage.exists(file_path)

    def test_upload_requires_a_student_profile(self, api_client, jwt_client_factory):
        customer = CustomUserFactory(user_type='customer')

        resp = jwt_client_factory(customer).post(
            '/api/products/products/my-products/upload-image/',
            {'image': _png_upload()},
        )

        assert resp.status_code == 403
