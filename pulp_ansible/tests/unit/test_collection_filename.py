import pytest

from pulp_ansible.app.tasks.utils import parse_collection_filename
from pulp_ansible.exceptions import InvalidCollectionFilenameError


def test_parse_collection_filename_allows_semver_build_metadata():
    parsed = parse_collection_filename("redhat-satellite-3.13.0+1.tar.gz")
    assert parsed.namespace == "redhat"
    assert parsed.name == "satellite"
    assert parsed.version == "3.13.0+1"


def test_parse_collection_filename_allows_plain_and_prerelease_versions():
    assert parse_collection_filename("ns-name-1.2.3.tar.gz").version == "1.2.3"
    assert parse_collection_filename("ns-name-1.2.3-rc1.tar.gz").version == "1.2.3-rc1"


def test_parse_collection_filename_rejects_invalid_names():
    for filename in (
        "bad",
        "redhat_satellite-3.13.0.tar.gz",
        "redhat-satellite-3.13.0+1.tar.gz.extra",
    ):
        with pytest.raises(InvalidCollectionFilenameError):
            parse_collection_filename(filename)
