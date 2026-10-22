import json
import logging
import re
from collections import namedtuple
from gettext import gettext as _
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import yaml
from galaxy_importer.schema import MAX_LENGTH_NAME, MAX_LENGTH_VERSION
from rest_framework.serializers import ValidationError
from yaml.error import YAMLError

from pulp_ansible.app.constants import PAGE_SIZE
from pulp_ansible.exceptions import (
    APIVersionNotFoundError,
    CollectionFieldTooLongError,
    CollectionFileNotFoundError,
    InvalidCollectionFilenameError,
    InvalidCollectionVersionError,
    UnsupportedStorageBackendError,
)

log = logging.getLogger(__name__)

CollectionFilename = namedtuple("CollectionFilename", ["namespace", "name", "version"])
FILENAME_REGEXP = re.compile(
    r"^(?P<namespace>\w+)-(?P<name>\w+)-" r"(?P<version>[0-9a-zA-Z.+-]+)\.tar\.gz$"
)
VERSION_REGEXP = re.compile(
    r"""
^
(?P<major>0|[1-9][0-9]*)
\.
(?P<minor>0|[1-9][0-9]*)
\.
(?P<patch>0|[1-9][0-9]*)
(?:
    -(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)
)?
(?:
    \+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)
)?
$
""",
    re.VERBOSE | re.ASCII,
)


try:
    from pulpcore.plugin.util import get_direct_storage_url
except ImportError:
    from pulpcore.plugin.util import get_domain

    def get_direct_storage_url(artifact_file, **kwargs):
        """Get artifact url from pulp backend storage."""
        domain = get_domain()
        if (
            domain.storage_class == "pulpcore.app.models.storage.FileSystem"
            or not domain.redirect_to_object_storage
        ):
            url = None
        elif domain.storage_class == "storages.backends.s3boto3.S3Boto3Storage":
            parameters = {"ResponseContentDisposition": "attachment%3Bfilename=archive.tar.gz"}
            url = artifact_file.storage.url(artifact_file.name, parameters=parameters)
        elif domain.storage_class == "storages.backends.azure_storage.AzureStorage":
            url = artifact_file.storage.url(artifact_file.name)
        else:
            raise UnsupportedStorageBackendError(storage_class=domain.storage_class)
        return url


def get_collection_import_url(artifact_file):
    """Return a direct collection URL"""
    return get_direct_storage_url(
        artifact_file,
        headers={"Content-Disposition": "attachment;filename=archive.tar.gz"},
    )


def parse_collection_filename(filename):
    """
    Parses collection filename. (Copied from GalaxyNG)
    Parses and validates collection filename. Returns CollectionFilename named tuple.
    Raises ValueError if filename is not a valid collection filename.
    """
    match = FILENAME_REGEXP.match(filename)

    if not match:
        raise InvalidCollectionFilenameError(filename)

    namespace, name, version = match.groups()

    match = VERSION_REGEXP.match(version)
    if not match:
        raise InvalidCollectionVersionError(version, filename)

    if len(namespace) > MAX_LENGTH_NAME:
        raise CollectionFieldTooLongError("namespace", MAX_LENGTH_NAME)
    if len(name) > MAX_LENGTH_NAME:
        raise CollectionFieldTooLongError("name", MAX_LENGTH_NAME)
    if len(version) > MAX_LENGTH_VERSION:
        raise CollectionFieldTooLongError("version", MAX_LENGTH_VERSION)

    return CollectionFilename(namespace, name, version)


def get_api_version(url):
    """Get API version."""
    result = re.findall(r"/v(\d)/", url)
    if len(result) == 0:
        raise APIVersionNotFoundError(url)
    return int(result[0])


def get_page_url(url, api_version, page=1):
    """Get URL page."""
    parsed_url = urlparse(url)
    new_query = parse_qs(parsed_url.query)

    if api_version < 3:
        new_query["page"] = page
        new_query["page_size"] = PAGE_SIZE
    else:
        new_query["offset"] = (page - 1) * PAGE_SIZE
        new_query["limit"] = PAGE_SIZE

    return urlunparse(parsed_url._replace(query=urlencode(new_query, doseq=True)))


def parse_metadata(download_result):
    """Parses JSON file."""
    with open(download_result.path) as fd:
        return json.load(fd)


RequirementsFileEntry = namedtuple("RequirementsFileEntry", ["name", "version", "source"])


def parse_collections_requirements_file(requirements_file_string):
    """
    Parses an Ansible requirement.yml file and returns all the collections defined in it.

    The requirements file is in the form:
        ---
        collections:
        - namespace.collection
        - name: namespace.collection
            version: version identifier, multiple identifiers are separated by ','
            source: the URL or prededefined source name in ~/.ansible_galaxy
                    to pull the collection from

    Args:
        requirements_file_string (str): The string of the requirements file.

    Returns:
        list: A list of RequirementsFileEntry objects, each containing `name`, `version`, and
            `source`.

    Raises:
            rest_framework.serializers.ValidationError: if requirements is not a valid yaml.

    """
    collection_info = []

    if requirements_file_string:
        if isinstance(requirements_file_string, str):
            try:
                requirements = yaml.safe_load(requirements_file_string)
            except YAMLError as err:
                raise ValidationError(
                    _(
                        "Failed to parse the collection requirements yml: {file} with error {error}"
                    ).format(file=requirements_file_string, error=str(err))
                )
        else:
            requirements = requirements_file_string

        if not isinstance(requirements, dict) or "collections" not in requirements:
            raise ValidationError(
                _(
                    "Expecting collections requirements file to be a dict with the key "
                    "collections that contains a list of collections to install."
                )
            )

        if not isinstance(requirements["collections"], list):
            raise ValidationError(
                _(
                    "Expecting collections requirements file to be a dict with the key "
                    "collections that contains a list of collections to install."
                )
            )

        for collection_req in requirements["collections"]:
            if isinstance(collection_req, dict):
                req_name = collection_req.get("name", None)
                if req_name is None:
                    raise ValidationError(
                        _("Collections requirement entry should contain the key name.")
                    )

                req_version = collection_req.get("version", "*")
                req_source = collection_req.get("source", None)

                entry = RequirementsFileEntry(name=req_name, version=req_version, source=req_source)
            else:
                entry = RequirementsFileEntry(name=collection_req, version="*", source=None)
            if "." not in entry.name:
                raise ValidationError(
                    _(
                        "Collections requirement entry should contain the collection name "
                        "in the format <namespace>.<name>."
                    )
                )
            collection_info.append(entry)

    return collection_info


def get_file_obj_from_tarball(tar, file_path, artifact_path, raise_exc=True):
    """
    Get file obj from tarball.

    Args:
        tar(tarfile): The tarball.
        file_path(str): The desired file.
        artifact_path(str): The artifact path.

    Keyword Args:
        raise_exc(bool): Whether or not raise exception.

    """
    log.info(
        _("Reading {file_path} from {artifact_path}").format(
            file_path=file_path, artifact_path=artifact_path
        )
    )

    for path in [file_path, f"./{file_path}"]:
        try:
            file_obj = tar.extractfile(path)
        except KeyError:
            file_obj = None
        else:
            break

    if not file_obj and raise_exc:
        raise CollectionFileNotFoundError(file_path=file_path)

    return file_obj
