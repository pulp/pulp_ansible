from types import SimpleNamespace

import pytest

from pulp_ansible.app.tasks.collections import _get_backend_storage_url
from pulp_ansible.exceptions import UnsupportedStorageBackendError


@pytest.mark.parametrize(
    "storage_class, backend, expected",
    [
        ("pulpcore.vendor.storages.backends.s3.S3Storage", "s3", "s3"),
        ("pulpcore.vendor.storages.backends.azure_storage.AzureStorage", "azure", "azure"),
        ("storages.backends.s3boto3.S3Boto3Storage", None, "s3"),
        ("storages.backends.s3.S3Storage", None, "s3"),
        ("storages.backends.azure_storage.AzureStorage", None, "azure"),
        ("pulpcore.app.models.storage.FileSystem", None, None),
    ],
)
def test_collection_url_supports_new_and_legacy_backends(
    monkeypatch, storage_class, backend, expected
):
    """Use the appropriate URL parameters across supported pulpcore releases."""
    domain = SimpleNamespace(storage_class=storage_class, redirect_to_object_storage=True)
    if backend is not None:
        domain.storage_backend = backend
    monkeypatch.setattr("pulp_ansible.app.tasks.collections.get_domain", lambda: domain)
    calls = []

    class Storage:
        def url(self, name, **kwargs):
            calls.append((name, kwargs))
            return "https://example.test/archive"

    file = SimpleNamespace(name="archive", storage=Storage())
    url = _get_backend_storage_url(file)
    if expected is None:
        assert url is None
        assert calls == []
    else:
        assert url == "https://example.test/archive"
        parameters = (
            {"parameters": {"ResponseContentDisposition": "attachment%3Bfilename=archive.tar.gz"}}
            if expected == "s3"
            else {}
        )
        assert calls == [("archive", parameters)]


def test_collection_url_respects_domain_redirect_setting(monkeypatch):
    """Pulp serves collections when object-storage redirects are disabled."""
    domain = SimpleNamespace(storage_class="unrecognized", redirect_to_object_storage=False)
    monkeypatch.setattr("pulp_ansible.app.tasks.collections.get_domain", lambda: domain)
    assert _get_backend_storage_url(None) is None


def test_collection_url_rejects_unknown_redirect_backend(monkeypatch):
    """An unknown backend is not treated as a supported storage service."""
    domain = SimpleNamespace(storage_class="unrecognized", redirect_to_object_storage=True)
    monkeypatch.setattr("pulp_ansible.app.tasks.collections.get_domain", lambda: domain)
    with pytest.raises(UnsupportedStorageBackendError):
        _get_backend_storage_url(None)
