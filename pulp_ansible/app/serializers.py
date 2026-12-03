import json
import typing as t
from gettext import gettext as _

from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema_field
from galaxy_importer.constants import NAME_REGEXP
from jsonschema import Draft7Validator
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from pulpcore.plugin.exceptions import DigestValidationError
from pulpcore.plugin.models import Artifact, Content, ContentArtifact, SigningService
from pulpcore.plugin.serializers import (
    ContentChecksumSerializer,
    DetailRelatedField,
    DistributionSerializer,
    ModelSerializer,
    NoArtifactContentSerializer,
    NoArtifactContentUploadSerializer,
    RelatedField,
    RemoteSerializer,
    RepositorySerializer,
    RepositorySyncURLSerializer,
    RepositoryVersionRelatedField,
    SingleArtifactContentSerializer,
    SingleArtifactContentUploadSerializer,
    validate_unknown_fields,
)
from pulpcore.plugin.util import get_domain, get_domain_pk, get_url

from pulp_ansible.app import fields
from pulp_ansible.app.schema import COPY_CONFIG_SCHEMA
from pulp_ansible.app.tasks.signature import verify_signature_upload
from pulp_ansible.app.tasks.upload import process_collection_artifact
from pulp_ansible.app.tasks.utils import (
    parse_collection_filename,
    parse_collections_requirements_file,
)
from pulp_ansible.app.utils import COLLECTION_VERSION_LARGE_FIELDS

from .models import (
    AnsibleCollectionDeprecated,
    AnsibleDistribution,
    AnsibleNamespace,
    AnsibleNamespaceMetadata,
    AnsibleRepository,
    Collection,
    CollectionImport,
    CollectionRemote,
    CollectionVersion,
    CollectionVersionMark,
    CollectionVersionSignature,
    GitRemote,
    Role,
    RoleRemote,
)


class DomainUniqueTogetherValidator(serializers.UniqueTogetherValidator):
    def filter_queryset(self, *args, **kwargs):
        domain_pk = get_domain_pk()
        assert domain_pk is not None
        qs = super().filter_queryset(*args, **kwargs).filter(_pulp_domain=domain_pk)
        return qs


class RoleSerializer(SingleArtifactContentSerializer):
    """
    A serializer for Role versions.
    """

    name = serializers.CharField()
    namespace = serializers.CharField()
    version = serializers.CharField()

    def validate(self, data):
        """
        Validates data.

        Args:
            data (dict): User data to validate

        Returns:
            dict: Validated data

        Raises:
            rest_framework.serializers.ValidationError: If invalid data

        """
        data = super().validate(data)
        relative_path = "{namespace}/{name}/{version}.tar.gz".format(
            namespace=data["namespace"], name=data["name"], version=data["version"]
        )
        data["relative_path"] = relative_path
        return data

    class Meta:
        fields = tuple(set(SingleArtifactContentSerializer.Meta.fields) - {"relative_path"}) + (
            "version",
            "name",
            "namespace",
        )
        model = Role
        validators = [
            DomainUniqueTogetherValidator(
                queryset=Role.objects.all(),
                fields=["namespace", "name", "version"],
            )
        ]


class RoleRemoteSerializer(RemoteSerializer):
    """
    A serializer for Ansible Remotes.
    """

    class Meta:
        fields = RemoteSerializer.Meta.fields
        model = RoleRemote


class GitRemoteSerializer(RemoteSerializer):
    """
    A serializer for Git Collection Remotes.
    """

    metadata_only = serializers.BooleanField(
        help_text=_(
            "If True, only metadata about the content will be stored in Pulp. Clients will "
            "retrieve content from the remote URL."
        ),
        required=False,
    )
    git_ref = serializers.CharField(
        help_text=_("A git ref. e.g.: branch, tag, or commit sha."),
        required=False,
    )

    class Meta:
        model = GitRemote
        fields = tuple(set(RemoteSerializer.Meta.fields) - {"policy"}) + (
            "metadata_only",
            "git_ref",
        )


class AnsibleRepositorySerializer(RepositorySerializer):
    """
    Serializer for Ansible Repositories.
    """

    last_synced_metadata_time = serializers.DateTimeField(
        help_text=_("Last synced metadata time."), allow_null=True, required=False
    )
    gpgkey = serializers.CharField(
        help_text="Gpg public key to verify collection signatures against",
        required=False,
        allow_null=True,
    )

    last_sync_task = serializers.SerializerMethodField()

    class Meta:
        fields = RepositorySerializer.Meta.fields + (
            "last_synced_metadata_time",
            "gpgkey",
            "last_sync_task",
            "private",
        )
        model = AnsibleRepository

    def get_last_sync_task(self, obj: AnsibleRepository) -> t.Any:
        if hasattr(obj, "last_sync_task"):
            return obj.last_sync_task

        return None


class AnsibleRepositorySyncURLSerializer(RepositorySyncURLSerializer):
    """
    Serializer for Ansible Repository Sync URL.
    """

    optimize = serializers.BooleanField(
        help_text=_("Whether to optimize sync or not."), default=True
    )

    class Meta:
        fields = RepositorySerializer.Meta.fields + ("optimize",)
        model = AnsibleRepository


class AnsibleRepositoryRebuildSerializer(serializers.Serializer):
    """
    Serializer for Ansible Repository Rebuild.
    """

    namespace = serializers.CharField(
        required=False,
        allow_null=True,
    )
    name = serializers.CharField(
        required=False,
        allow_null=True,
    )
    version = serializers.CharField(
        required=False,
        allow_null=True,
    )


class CollectionRemoteSerializer(RemoteSerializer):
    """
    A serializer for Collection Remotes.
    """

    requirements_file = serializers.CharField(
        help_text=_("The string version of Collection requirements yaml."),
        required=False,
        allow_null=True,
    )
    auth_url = serializers.CharField(
        help_text=_("The URL to receive a session token from, e.g. used with Automation Hub."),
        allow_null=True,
        required=False,
        max_length=255,
    )
    token = serializers.CharField(
        help_text=_(
            "The token key to use for authentication. See https://docs.ansible.com/ansible/"
            "latest/user_guide/collections_using.html#configuring-the-ansible-galaxy-client"
            "for more details"
        ),
        allow_null=True,
        required=False,
        max_length=2000,
        write_only=True,
    )

    sync_dependencies = serializers.BooleanField(
        help_text=_("Sync dependencies for collections specified via requirements file"),
        required=False,
    )

    signed_only = serializers.BooleanField(
        help_text=_("Sync only collections that have a signature"),
        required=False,
    )

    sync_highest_versions = serializers.IntegerField(
        help_text=_(
            "The number of highest versions of each collection to sync. "
            "Unset or null syncs all versions. 1 syncs only the highest version."
        ),
        allow_null=True,
        min_value=1,
        required=False,
    )

    last_sync_task = serializers.SerializerMethodField()

    def validate(self, data):
        """
        Validate collection remote data.

            - url: to ensure it ends with slashes.
            - requirements_file: to ensure it is a valid yaml file.

        Args:
            data (dict): User data to validate

        Returns:
            dict: Validated data

        Raises:
            rest_framework.serializers.ValidationError: If the url or requirements_file is invalid

        """

        def _validate_url(url):
            """Based on https://git.io/JTMAA."""
            if not url.endswith("/") and url != "https://galaxy.ansible.com":
                raise serializers.ValidationError(
                    _("Invalid URL {url}. Ensure the URL ends '/'.").format(url=url)
                )

        data = super().validate(data)

        if data.get("url"):
            _validate_url(data["url"])

        if data.get("requirements_file"):
            collections = parse_collections_requirements_file(data["requirements_file"])
            for collection in collections:
                if collection[2]:
                    _validate_url(collection[2])

        has_token = "token" in data or getattr(self.instance, "token", False)
        if data.get("auth_url") and not has_token:
            raise serializers.ValidationError(
                _("When specifying 'auth_url' you must also specify 'token'.")
            )

        return data

    def get_last_sync_task(self, obj):
        if hasattr(obj, "last_sync_task"):
            return obj.last_sync_task

        return None

    class Meta:
        fields = RemoteSerializer.Meta.fields + (
            "requirements_file",
            "auth_url",
            "token",
            "sync_dependencies",
            "signed_only",
            "sync_highest_versions",
            "last_sync_task",
        )
        model = CollectionRemote


class CollectionOneShotSerializer(serializers.Serializer):
    """
    A serializer for the Collection One Shot Upload API.
    """

    file = serializers.FileField(help_text=_("The Collection tarball."), required=True)

    sha256 = serializers.CharField(
        help_text=_("An optional sha256 checksum of the uploaded file."),
        required=False,
        default=None,
    )

    expected_namespace = serializers.CharField(
        help_text=_(
            "The expected 'namespace' of the Collection to be verified against the "
            "metadata during import."
        ),
        required=False,
        default=None,
    )

    expected_name = serializers.CharField(
        help_text=_(
            "The expected 'name' of the Collection to be verified against the metadata during "
            "import."
        ),
        required=False,
        default=None,
    )

    expected_version = serializers.CharField(
        help_text=_(
            "The expected version of the Collection to be verified against the metadata during "
            "import."
        ),
        required=False,
        default=None,
    )


class AnsibleDistributionSerializer(DistributionSerializer):
    """
    Serializer for Ansible Distributions.
    """

    client_url = serializers.SerializerMethodField(
        read_only=True, help_text=_("The URL of a Collection content source.")
    )
    repository_version = RepositoryVersionRelatedField(
        required=False, help_text=_("RepositoryVersion to be served"), allow_null=True
    )

    def get_client_url(self, obj) -> str:
        hostname = settings.ANSIBLE_API_HOSTNAME
        api_root = settings.GALAXY_API_ROOT.replace("/<path:path>/api/", "")
        base_path = obj.base_path
        domain = (get_domain().name + "/") if settings.DOMAIN_ENABLED else ""
        return f"{hostname}/{api_root}/{domain}{base_path}/"

    class Meta:
        # "repository_version" is listed explicitly for compatibility with pulpcore < 3.106
        # where DistributionSerializer.Meta.fields does not include it
        fields = tuple(f for f in DistributionSerializer.Meta.fields if f != "base_url") + (
            "client_url",
            "repository_version",
        )
        model = AnsibleDistribution


class TagSerializer(serializers.Serializer):
    """
    A serializer for the Tags on  CollectionVersions.
    """

    name = serializers.CharField(help_text=_("The name of the Tag."), read_only=True)
    count = serializers.IntegerField(read_only=True)

    class Meta:
        fields = ["name", "count"]


@extend_schema_field({"type": "object", "properties": {"name": {"type": "string"}}})
class NestedTagField(serializers.Field):
    def to_representation(self, value):
        return {"name": value}


class CollectionSerializer(ModelSerializer):
    """
    A serializer for Ansible Collections.
    """

    name = serializers.CharField(help_text=_("The name of the Collection."))
    namespace = serializers.CharField(help_text=_("The namespace of the Collection."))

    class Meta:
        model = Collection
        fields = ("name", "namespace")


class CollectionDeprecatedSerializer(NoArtifactContentSerializer):
    """
    A serializer for Ansible Collection Deprecations.
    """

    name = serializers.CharField(help_text=_("The name of the Collection."))
    namespace = serializers.CharField(help_text=_("The namespace of the Collection."))

    class Meta:
        model = AnsibleCollectionDeprecated
        fields = NoArtifactContentSerializer.Meta.fields + ("name", "namespace")


class CollectionVersionUploadSerializer(SingleArtifactContentUploadSerializer):
    """
    A serializer with the logic necessary to upload a CollectionVersion.

    Used in ``.viewsets.CollectionVersionViewSet`` and ``.galaxy.v3.views.CollectionUploadViewSet``
    to perform the creation and validation of a CollectionVersion and add to repository if
    necessary. This serializer is meant to be compliant with
    ``pulpcore.plugin.viewsets.SingleArtifactContentUploadViewSet`` and thus follows these steps on
    creation:

    1. ``SingleArtifactContentUploadViewSet.create()`` calls ``validate()`` with request in context
    2. Task payload is created, converting uploaded-file (if present) to an artifact
    3. ``pulpcore.plugin.tasks.general_create`` is dispatched with this serializer, the task payload
        and a deferred context determine by the viewset (default an empty context).
    4. ``general_create`` calls ``validate()`` again with deferred context now.
        ``deferred_validate()`` is now called and the upload object (if present) is converted to an
        artifact.
    5. ``general_create`` calls ``save()`` which will call ``create()``. ``create`` uses the
        validated data to create and save the CollectionVersion. If repository is specified the
        CollectionVersion is then added to the repository.
    """

    sha256 = serializers.CharField(
        help_text=_("An optional sha256 checksum of the uploaded file."),
        required=False,
        write_only=True,
    )

    expected_name = serializers.CharField(
        help_text=_("The name of the collection."),
        max_length=64,
        required=False,
        write_only=True,
    )

    expected_namespace = serializers.CharField(
        help_text=_("The namespace of the collection."),
        max_length=64,
        required=False,
        write_only=True,
    )

    expected_version = serializers.CharField(
        help_text=_("The version of the collection."),
        max_length=128,
        required=False,
        write_only=True,
    )

    def validate(self, data):
        """Check and set the namespace, name & version."""
        fields = ("namespace", "name", "version")
        if not all((f"expected_{x}" in data for x in fields)):
            if not ("file" in data or "filename" in self.context):
                raise serializers.ValidationError(
                    _(
                        "expected_namespace, expected_name, and expected_version must be "
                        "specified when using artifact or upload objects"
                    )
                )
            filename = self.context.get("filename") or data["file"].name
            try:
                collection = parse_collection_filename(filename)
            except ValueError:
                raise serializers.ValidationError(
                    _("Failed to parse Collection file upload '{filename}'").format(
                        filename=filename
                    )
                )
            data["expected_namespace"] = collection.namespace
            data["expected_name"] = collection.name
            data["expected_version"] = collection.version

        # Super will call deferred_validate on second call in task context
        return super().validate(data)

    def deferred_validate(self, data):
        """Import the CollectionVersion extracting the metadata from its artifact."""
        # Call super to ensure that data contains artifact
        data = super().deferred_validate(data)
        artifact = data.get("artifact")

        if (sha256 := data.get("sha256")) and sha256 != artifact.sha256:
            raise DigestValidationError(actual=artifact.sha256, expected=sha256)

        collection_info = process_collection_artifact(
            artifact=artifact,
            namespace=data.pop("expected_namespace"),
            name=data.pop("expected_name"),
            version=data.pop("expected_version"),
        )
        # repository field clashes
        collection_info["origin_repository"] = collection_info.pop("repository", None)
        data.update(collection_info)

        return data

    def retrieve(self, validated_data):
        """Reuse existing CollectionVersion if provided artifact matches."""
        return CollectionVersion.objects.filter(
            sha256=validated_data["sha256"], pulp_domain=get_domain()
        ).first()

    def create(self, validated_data):
        """Final step in creating the CollectionVersion."""
        origin_repository = validated_data.pop("origin_repository")

        # Create CollectionVersion from its metadata and adds to repository if specified
        content = super().create(validated_data)

        # Workaround for CollectionVersion's `repository` field name clashing with the upload
        # serializer's field
        if origin_repository is not None:
            content.repository = origin_repository
            content.save()

        return content

    class Meta:
        fields = tuple(
            set(SingleArtifactContentUploadSerializer.Meta.fields) - {"relative_path"}
        ) + (
            "sha256",
            "expected_name",
            "expected_namespace",
            "expected_version",
        )
        model = CollectionVersion
        # There was an autogenerated validator rendering sha256 required.
        validators = []


class CollectionVersionSerializer(ContentChecksumSerializer, CollectionVersionUploadSerializer):
    """
    A serializer for CollectionVersion Content.
    """

    id = serializers.UUIDField(source="pk", help_text="A collection identifier.", read_only=True)

    authors = serializers.ListField(
        help_text=_("A list of the CollectionVersion content's authors."),
        child=serializers.CharField(max_length=64),
        read_only=True,
    )

    contents = fields.JSONListField(
        help_text=_("A JSON field with data about the contents."), read_only=True
    )

    dependencies = fields.JSONDictField(
        help_text=_(
            "A dict declaring Collections that this collection requires to be installed for it to "
            "be usable."
        ),
        read_only=True,
    )

    description = serializers.CharField(
        help_text=_("A short summary description of the collection."),
        allow_blank=True,
        read_only=True,
    )

    docs_blob = fields.JSONDictField(
        help_text=_("A JSON field holding the various documentation blobs in the collection."),
        read_only=True,
    )

    manifest = fields.JSONDictField(
        help_text=_("A JSON field holding MANIFEST.json data."), read_only=True
    )

    files = fields.JSONDictField(
        help_text=_("A JSON field holding FILES.json data."), read_only=True
    )

    documentation = serializers.CharField(
        help_text=_("The URL to any online docs."),
        allow_blank=True,
        max_length=2000,
        read_only=True,
    )

    homepage = serializers.CharField(
        help_text=_("The URL to the homepage of the collection/project."),
        allow_blank=True,
        max_length=2000,
        read_only=True,
    )

    issues = serializers.CharField(
        help_text=_("The URL to the collection issue tracker."),
        allow_blank=True,
        max_length=2000,
        read_only=True,
    )

    license = serializers.ListField(
        help_text=_("A list of licenses for content inside of a collection."),
        child=serializers.CharField(max_length=32),
        read_only=True,
    )

    name = serializers.CharField(
        help_text=_("The name of the collection."), max_length=64, read_only=True
    )

    namespace = serializers.CharField(
        help_text=_("The namespace of the collection."), max_length=64, read_only=True
    )

    origin_repository = serializers.CharField(
        help_text=_("The URL of the originating SCM repository."),
        source="repository",
        allow_blank=True,
        max_length=2000,
        read_only=True,
    )

    tags = serializers.ListField(child=NestedTagField(read_only=True), read_only=True)

    version = serializers.CharField(
        help_text=_("The version of the collection."), max_length=128, read_only=True
    )

    requires_ansible = serializers.CharField(
        help_text=_(
            "The version of Ansible required to use the collection. "
            "Multiple versions can be separated with a comma."
        ),
        allow_null=True,
        read_only=True,
        max_length=255,
    )

    creating = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            request = self.context["request"]
            if request.method not in ("GET", "HEAD"):
                return
        except (AttributeError, TypeError, KeyError):
            # The serializer was not initialized with request context.
            return
        query_params = request.query_params
        if self.include_arg_name in query_params or self.exclude_arg_name in query_params:
            return
        for fieldname in COLLECTION_VERSION_LARGE_FIELDS:
            # Redact these fields by default as they have no size limit.
            self.fields.pop(fieldname)

    def validate(self, data):
        """Run super() validate if creating, else return data."""
        # This validation is for creating CollectionVersions
        if not self.creating or self.instance:
            return data
        return super().validate(data)

    def is_valid(self, raise_exception=False):
        """
        Allow this serializer to be used for validating before saving a model.

        See Validating Models:
            https://docs.pulpproject.org/pulpcore/plugins/plugin-writer/concepts/index.html
        """
        if hasattr(self, "initial_data"):
            if any((x in self.initial_data for x in self.Meta.read_fields)):
                # Pop shared fields: artifact & repository
                artifact = self.initial_data.pop("artifact", None)
                repository = self.initial_data.pop("repository", None)
                if any((x in self.initial_data for x in self.Meta.write_fields)):
                    if raise_exception:
                        raise ValidationError(
                            _("Read and write fields can not be used at the same time")
                        )
                    return False
                # Only read fields set, change each one from read_only so they are validated
                for name, field in self.fields.items():
                    if name in self.Meta.read_fields:
                        field.read_only = False
                # Put back in shared fields
                if artifact is not None:
                    self.initial_data["artifact"] = artifact
                if repository is not None:
                    self.initial_data["origin_repository"] = repository
                self.creating = False

        return super().is_valid(raise_exception=raise_exception)

    class Meta:
        read_fields = (
            "id",
            "authors",
            "contents",
            "dependencies",
            "description",
            "docs_blob",
            "manifest",
            "files",
            "documentation",
            "homepage",
            "issues",
            "license",
            "name",
            "namespace",
            "origin_repository",
            "tags",
            "version",
            "requires_ansible",
        )
        fields = (
            CollectionVersionUploadSerializer.Meta.fields
            + ContentChecksumSerializer.Meta.fields
            + read_fields
        )
        write_fields = set(CollectionVersionUploadSerializer.Meta.fields) - {
            "pulp_created",
            "pulp_last_updated",
            "sha256",
            "pulp_labels",
        }
        model = CollectionVersion


class CollectionVersionSignatureSerializer(NoArtifactContentUploadSerializer):
    """
    A serializer for signature models.
    """

    signed_collection = DetailRelatedField(
        help_text=_("The content this signature is pointing to."),
        view_name_pattern=r"content(-.*/.*)-detail",
        queryset=CollectionVersion.objects.all(),
    )
    pubkey_fingerprint = serializers.CharField(
        help_text=_("The fingerprint of the public key."),
        read_only=True,
    )
    signing_service = RelatedField(
        help_text=_("The signing service used to create the signature."),
        view_name="signing-services-detail",
        read_only=True,
        allow_null=True,
    )

    def deferred_validate(self, data):
        """
        Verify the signature is valid before creating it.
        """
        data = super().deferred_validate(data)
        data = verify_signature_upload(data)

        return data

    class Meta:
        model = CollectionVersionSignature
        fields = NoArtifactContentUploadSerializer.Meta.fields + (
            "signed_collection",
            "pubkey_fingerprint",
            "signing_service",
        )


class NamespaceLinkSerializer(serializers.Serializer):
    """
    Provides backwards compatible interface for links with the legacy
    GalaxyNG API.
    """

    url = serializers.URLField(max_length=256, allow_blank=False)
    name = serializers.CharField(max_length=256, allow_blank=False)


@extend_schema_field(NamespaceLinkSerializer(many=True))
class NamespaceLinkField(serializers.HStoreField):
    """
    Provides backwards compatible interface for links with the legacy
    GalaxyNG API.
    """

    def get_value(self, dictionary):
        data = dictionary.get(self.field_name, [])

        # The open api client sends data as a form request rather than json
        # because of the avatar URL. It converts a list like
        # [{"foo": "bar"}, {"bar": "foo"}] into "{'foo': 'bar'}, {'bar': 'foo'}"
        # This is a best effort attempt to capture that data and convert it into
        # valid JSON and then transform it into a list that the API can understand
        if isinstance(data, str):
            try:
                data = f"[{data}]".replace("'", '"')
                return json.loads(data)
            except json.decoder.JSONDecodeError:
                raise ValidationError(detail={"links": "Must be valid JSON"})

        return super().get_value(dictionary)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            transformed = data
        else:
            transformed = {x["name"]: x["url"] for x in data}
        return super().to_internal_value(transformed)

    def to_representation(self, value):
        return [{"name": x, "url": value[x]} for x in value]


class AnsibleNamespaceMetadataSerializer(NoArtifactContentSerializer):
    """
    A serializer for Namespaces.
    """

    name = serializers.RegexField(
        NAME_REGEXP,
        min_length=3,
        max_length=64,
        allow_blank=False,
        help_text=_("Required named, only accepts lowercase, numbers and underscores."),
    )
    company = serializers.CharField(
        max_length=64,
        allow_blank=True,
        required=False,
        help_text=_("Optional namespace company owner."),
    )
    email = serializers.CharField(
        max_length=256,
        allow_blank=True,
        required=False,
        help_text=_("Optional namespace contact email."),
    )
    description = serializers.CharField(
        max_length=256, allow_blank=True, required=False, help_text=_("Optional short description.")
    )
    resources = serializers.CharField(
        allow_blank=True, required=False, help_text=_("Optional resource page in markdown format.")
    )
    links = NamespaceLinkField(
        child=serializers.URLField(max_length=256),
        required=False,
        help_text=_("Labeled related links."),
    )
    avatar = serializers.ImageField(
        write_only=True, required=False, help_text=_("Optional avatar image for Namespace")
    )
    avatar_sha256 = serializers.CharField(
        max_length=64, read_only=True, help_text=_("SHA256 digest of avatar image if present.")
    )
    avatar_url = serializers.SerializerMethodField(
        help_text=_("Download link for avatar image if present.")
    )
    metadata_sha256 = serializers.CharField(read_only=True)

    def get_avatar_url(self, obj):
        """Return the avatar url"""
        if obj.avatar_sha256:
            return settings.ANSIBLE_API_HOSTNAME + get_url(obj) + "avatar/"
        else:
            return None

    def validate(self, data):
        if self.instance:
            if (name := data.get("name", None)) and name != self.instance.name:
                raise serializers.ValidationError(_("Name can not be changed in an update"))

        # Check that avatar_sha256 is set if avatar was present in upload.
        if "artifact" in self.context:
            avatar_artifact = Artifact.objects.get(pk=self.context["artifact"])
            if data.get("avatar_sha256") is None:
                data["avatar_sha256"] = avatar_artifact.sha256
            elif data["avatar_sha256"] != avatar_artifact.sha256:
                raise serializers.ValidationError(_("Avatar does not match expected digest."))

        return super().validate(data)

    @transaction.atomic
    def create(self, validated_data):
        """Create the Namespace and add it to the Repository if present."""
        namespace, created = AnsibleNamespace.objects.get_or_create(
            name=validated_data["name"], pulp_domain=get_domain()
        )
        metadata = AnsibleNamespaceMetadata(namespace=namespace, **validated_data)
        metadata.calculate_metadata_sha256()
        try:
            metadata = AnsibleNamespaceMetadata.objects.filter(
                pulp_domain=get_domain_pk(), metadata_sha256=metadata.metadata_sha256
            ).get()
            metadata.touch()
        except AnsibleNamespaceMetadata.DoesNotExist:
            metadata.save()
            if metadata.avatar_sha256:
                ContentArtifact.objects.create(
                    artifact_id=self.context["artifact"],
                    content=metadata,
                    relative_path=f"{metadata.name}-avatar",
                )

        repository = self.context.pop("repository", None)
        if repository:
            repository = AnsibleRepository.objects.get(pk=repository)

            with repository.new_version() as new_version:
                new_version.add_content(Content.objects.filter(pk=metadata.pk))
        return metadata

    class Meta:
        model = AnsibleNamespaceMetadata
        fields = (
            "pulp_href",
            "name",
            "company",
            "email",
            "description",
            "resources",
            "links",
            "avatar",
            "avatar_sha256",
            "avatar_url",
            "metadata_sha256",
        )


class CollectionVersionMarkSerializer(NoArtifactContentSerializer):
    """
    A serializer for mark models.
    """

    marked_collection = DetailRelatedField(
        help_text=_("The content this mark is pointing to."),
        view_name_pattern=r"content(-.*/.*)-detail",
        queryset=CollectionVersion.objects.all(),
    )
    value = serializers.SlugField(
        help_text=_("The string value of this mark."),
        allow_null=False,
    )

    class Meta:
        model = CollectionVersionMark
        fields = ["pulp_created", "pulp_href", "marked_collection", "value"]


class AnsibleRepositoryMarkSerializer(serializers.Serializer):
    """
    A serializer for the mark action.
    """

    content_units = serializers.ListField(
        required=True,
        help_text=_(
            "List of collection version hrefs to mark, use * to mark all content in repository"
        ),
    )
    value = serializers.SlugField(
        required=True,
        help_text=_("The string value of this mark."),
    )

    def validate_content_units(self, value):
        """Make sure the list is correctly formatted."""
        if len(value) > 1 and "*" in value:
            raise serializers.ValidationError("Cannot supply content units and '*'.")
        return value


class AnsibleRepositorySignatureSerializer(serializers.Serializer):
    """
    A serializer for the signing action.
    """

    content_units = serializers.ListField(
        required=True,
        help_text=_(
            "List of collection version hrefs to sign, use * to sign all content in repository"
        ),
    )
    signing_service = RelatedField(
        required=True,
        view_name="signing-services-detail",
        queryset=SigningService.objects.all(),
        help_text=_("A signing service to use to sign the collections"),
    )

    def validate_content_units(self, value):
        """Make sure the list is correctly formatted."""
        if len(value) > 1 and "*" in value:
            raise serializers.ValidationError("Cannot supply content units and '*'.")
        return value


class CollectionImportListSerializer(serializers.ModelSerializer):
    """
    A serializer for a CollectionImport list view.
    """

    id = serializers.UUIDField(source="pk")
    state = serializers.CharField(source="task.state")
    created_at = serializers.DateTimeField(source="task.pulp_created")
    updated_at = serializers.DateTimeField(source="task.pulp_last_updated")
    started_at = serializers.DateTimeField(source="task.started_at")
    finished_at = serializers.DateTimeField(source="task.finished_at", required=False)

    class Meta:
        model = CollectionImport
        fields = ("id", "state", "created_at", "updated_at", "started_at", "finished_at")


class CollectionImportDetailSerializer(CollectionImportListSerializer):
    """
    A serializer for a CollectionImport detail view.
    """

    error = fields.JSONDictField(source="task.error", required=False)
    messages = fields.JSONDictField()

    class Meta(CollectionImportListSerializer.Meta):
        fields = CollectionImportListSerializer.Meta.fields + ("error", "messages")


class CollectionVersionCopyMoveSerializer(serializers.Serializer):
    """
    Copy or move collections from a source repository into one or more destinations.

    This will carry associated content like Signatures and Marks along.
    """

    collection_versions = DetailRelatedField(
        required=True,
        view_name=r"content-ansible/collection_versions-detail",
        queryset=CollectionVersion.objects.all(),
        help_text=_("A list of collection versions to move or copy."),
        many=True,
    )

    destination_repositories = DetailRelatedField(
        required=True,
        view_name="repositories-ansible/ansible-detail",
        queryset=AnsibleRepository.objects.all(),
        help_text=_("List of repository HREFs to put content in."),
        many=True,
    )

    signing_service = RelatedField(
        required=False,
        view_name="signing-services-detail",
        queryset=SigningService.objects.all(),
        help_text=_(
            "HREF for a signing service. This will be used to sign the collection "
            "before moving putting it in any new repositories."
        ),
    )


class CopySerializer(serializers.Serializer):
    """
    A serializer for Content Copy API.
    """

    config = fields.JSONDictField(
        help_text=_("A JSON document describing sources, destinations, and content to be copied"),
    )

    def validate(self, data):
        """
        Validate that the Serializer contains valid data.

        Set the AnsibleRepository based on the RepositoryVersion if only the latter is provided.
        Set the RepositoryVersion based on the AnsibleRepository if only the latter is provided.
        Convert the human-friendly names of the content types into what Pulp needs to query on.
        """
        super().validate(data)

        if hasattr(self, "initial_data"):
            validate_unknown_fields(self.initial_data, self.fields)

        if "config" in data:
            validator = Draft7Validator(COPY_CONFIG_SCHEMA)

            err = []
            for error in sorted(validator.iter_errors(data["config"]), key=str):
                err.append(error.message)
            if err:
                raise serializers.ValidationError(
                    _("Provided copy criteria is invalid:'{}'").format(err)
                )

        return data
