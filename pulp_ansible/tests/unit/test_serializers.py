import hashlib
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.test import TestCase

from pulpcore.plugin.models import Artifact
from pulpcore.plugin.util import get_url

from pulp_ansible.app.serializers import CollectionVersionSerializer, RoleSerializer
from pulp_ansible.app.utils import COLLECTION_VERSION_LARGE_FIELDS


class TestRoleSerializer(TestCase):
    """Test RoleSerializer."""

    def setUp(self):
        """Set up the RoleSerializer tests."""
        rawbin = b"test content"
        self.artifact = Artifact.objects.create(
            size=len(rawbin),
            file=SimpleUploadedFile("test_filename", rawbin),
            **{
                algorithm: hashlib.new(algorithm, rawbin).hexdigest()
                for algorithm in Artifact.DIGEST_FIELDS
            },
        )
        self.data = {
            "artifact": get_url(self.artifact),
            "version": "0.1.2.3",
            "name": "test1",
            "namespace": "testns",
        }

    def test_valid_data(self):
        """Test that the RoleSerializer accepts valid data."""
        view = mock.Mock()
        serializer = RoleSerializer(data=self.data, context={"view": view})
        self.assertTrue(serializer.is_valid(raise_exception=True))

    def test_duplicate_data(self):
        """Test that the RoleSerializer does not accept data."""
        view = mock.Mock()
        serializer = RoleSerializer(data=self.data, context={"view": view})
        self.assertTrue(serializer.is_valid())
        serializer.save()
        serializer = RoleSerializer(data=self.data, context={"view": view})
        self.assertFalse(serializer.is_valid())


@pytest.mark.parametrize(
    "method, query_string, expected",
    (
        ("GET", "", set()),
        ("GET", "fields=docs_blob", {"docs_blob"}),
        ("HEAD", "", set()),
        ("POST", "", set(COLLECTION_VERSION_LARGE_FIELDS)),
    ),
)
def test_collection_version_serializer_redaction(method, query_string, expected):
    """GET and HEAD redact the large fields; other methods keep them."""
    request = mock.Mock(method=method, query_params=QueryDict(query_string))
    fields = set(CollectionVersionSerializer(context={"request": request}).fields)
    assert set(COLLECTION_VERSION_LARGE_FIELDS) & fields == expected
