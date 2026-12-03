from unittest import mock

import pytest
from django.http import QueryDict

from pulpcore.plugin.util import get_domain

from pulp_ansible.app.utils import COLLECTION_VERSION_LARGE_FIELDS
from pulp_ansible.app.viewsets import CollectionVersionViewSet


def _queryset(method="GET", query_string=""):
    view = CollectionVersionViewSet()
    view.action = "list"
    view.format_kwarg = None
    view.request = mock.Mock(
        method=method, query_params=QueryDict(query_string), pulp_domain=get_domain()
    )
    return view.get_queryset()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "method, query_string, expected",
    (
        ("GET", "", set(COLLECTION_VERSION_LARGE_FIELDS)),
        ("GET", "fields=docs_blob", set(COLLECTION_VERSION_LARGE_FIELDS) - {"docs_blob"}),
        ("HEAD", "", set(COLLECTION_VERSION_LARGE_FIELDS)),
        ("POST", "", set()),
    ),
)
def test_deferred_fields(method, query_string, expected):
    """The large JSON fields are deferred unless they are rendered."""
    deferred, defer = _queryset(method, query_string).query.deferred_loading
    assert defer
    assert set(deferred) == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query_string, expected",
    (
        ("", True),
        ("fields=sha256", True),
        ("fields=pulp_href", False),
    ),
)
def test_artifact_prefetch(query_string, expected):
    """Artifacts are prefetched only when a field backed by them is rendered."""
    queryset = _queryset(query_string=query_string)
    assert ("_artifacts" in queryset._prefetch_related_lookups) is expected
