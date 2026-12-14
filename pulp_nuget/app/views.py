"""Extra API views for pulp_nuget (the NuGet push protocol)."""

from gettext import gettext as _

from django.conf import settings
from django.db import DatabaseError, IntegrityError
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from pulpcore.plugin.models import Artifact
from pulpcore.plugin.tasking import dispatch, general_create
from pulpcore.plugin.util import get_domain, get_url, set_domain

from pulp_nuget.app import v3_api
from pulp_nuget.app.models import (
    NugetDistribution,
    NugetPackageContent,
    NugetSymbolPackageContent,
    stored_file_differs,
)
from pulp_nuget.app.nuspec import (
    InvalidNupkgError,
    InvalidNuspecError,
    canonical_version,
    parse_nupkg,
)


def _get_distribution(base_path):
    """Resolve a NugetDistribution from a (domain-prefixed) base path, or raise NotFound."""
    lookup = {"base_path": base_path}
    if settings.DOMAIN_ENABLED:
        domain_name, _sep, real_base_path = base_path.partition("/")
        lookup = {"pulp_domain__name": domain_name, "base_path": real_base_path}
    distribution = NugetDistribution.objects.filter(**lookup).first()
    if distribution is None:
        raise NotFound(_("No NuGet distribution exists at '{}'.").format(base_path))
    if settings.DOMAIN_ENABLED:
        # The publish URL is not served under a domain-prefixed API path, so the request
        # runs in the default-domain context. Everything downstream (artifact dedup and
        # creation, task dispatch, general_create validation) must use the distribution's
        # domain instead.
        set_domain(distribution.pulp_domain)
    return distribution


def _has_perm(user, permission, obj):
    """Whether the user holds a permission at the model, object, or domain level."""
    if user.has_perm(permission) or user.has_perm(permission, obj=obj):
        return True
    return settings.DOMAIN_ENABLED and user.has_perm(permission, obj=obj.pulp_domain)


def _check_publish_permission(user, distribution):
    """
    Require nuget.publish_nugetdistribution on the distribution and
    nuget.modify_nugetrepository on the repository it serves.

    Publishing writes to the repository. A distribution can be created with only view
    access to its repository and its creator owns it, so the distribution's permission
    alone would let a viewer write.
    """
    if not _has_perm(user, "nuget.publish_nugetdistribution", distribution):
        raise PermissionDenied(
            _("You do not have permission to publish to the distribution at '{}'.").format(
                distribution.base_path
            )
        )
    repository = distribution.repository
    if repository is None and distribution.repository_version is not None:
        repository = distribution.repository_version.repository
    if repository is not None and not _has_perm(
        user, "nuget.modify_nugetrepository", repository.cast()
    ):
        raise PermissionDenied(
            _(
                "You do not have permission to modify the repository of the distribution at '{}'."
            ).format(distribution.base_path)
        )


def _conflicting_package(model, uploaded_file, sha256):
    """
    The "<id> <version>" of the pushed file if a different file is already stored for it.

    A content unit is identified by package id and version alone, so the pushed file
    could never replace the stored one; the task would succeed and keep the old file.
    """
    try:
        uploaded_file.seek(0)
        metadata = parse_nupkg(uploaded_file)
    except InvalidNupkgError:
        # The dispatched task reports invalid packages.
        return None
    if stored_file_differs(
        model, metadata["package_id"].lower(), metadata["version_normalized"], sha256
    ):
        return f"{metadata['package_id']} {metadata['version']}"
    return None


def _dispatch_push(request, base_path, serializer_name, model):
    """Receive a pushed package file and dispatch a task adding it to the repository."""
    # NuGet clients PUT the advertised URL with a trailing slash appended.
    base_path = base_path.strip("/")
    distribution = _get_distribution(base_path)
    _check_publish_permission(request.user, distribution)
    if distribution.repository is None:
        raise ValidationError(
            _(
                "The distribution at '{}' has no repository; packages cannot be pushed to it."
            ).format(base_path)
        )
    if distribution.remote_id is not None:
        # Otherwise a version published upstream could shadow a pushed package.
        raise ValidationError(
            _(
                "The distribution at '{}' has a remote (pull-through caching); push private "
                "packages to a separate distribution."
            ).format(base_path)
        )
    repository = distribution.repository.cast()

    files = list(request.FILES.values())
    if len(files) != 1:
        raise ValidationError(_("Exactly one package file must be provided."))

    artifact = Artifact.init_and_validate(files[0])
    conflict = _conflicting_package(model, files[0], artifact.sha256)
    if conflict:
        # 409 is what NuGet clients expect here (and what --skip-duplicate tolerates).
        return Response(
            {
                "detail": _(
                    "A different file is already stored for {}; a published package "
                    "version cannot be replaced."
                ).format(conflict)
            },
            status=status.HTTP_409_CONFLICT,
        )
    try:
        existing = Artifact.objects.get(sha256=artifact.sha256, pulp_domain=get_domain())
        existing.touch()
        artifact = existing
    except (Artifact.DoesNotExist, DatabaseError):
        try:
            artifact.save()
        except IntegrityError:
            artifact = Artifact.objects.get(sha256=artifact.sha256, pulp_domain=get_domain())

    task = dispatch(
        general_create,
        exclusive_resources=[repository],
        args=("nuget", serializer_name),
        kwargs={
            "data": {"artifact": get_url(artifact), "repository": get_url(repository)},
            "context": {},
        },
    )
    # NuGet clients only need the 202; the task href is for API consumers and tests.
    return Response({"task": get_url(task)}, status=status.HTTP_202_ACCEPTED)


class PackagePublishView(APIView):
    """
    The PackagePublish/2.0.0 resource.

    - PUT <base_path>: ``dotnet nuget push``. NuGet clients PUT a multipart/form-data
      body containing one .nupkg to the URL advertised in the service index. The package
      is added to the repository backing the distribution; validation (nuspec parsing)
      happens in the dispatched task, mirroring nuget.org's asynchronous 202 semantics.
    - DELETE <base_path>/{id}/{version}: ``dotnet nuget delete``. Unlists the package
      (nuget.org semantics): it stays downloadable by exact version but is hidden from
      search and marked listed=false in registrations.
    - POST <base_path>/{id}/{version}: relist a previously unlisted package.

    Authentication is HTTP basic; the X-NuGet-ApiKey header is deliberately ignored
    (clients require --api-key, any value works — credentials belong in nuget.config).
    All three actions require the nuget.publish_nugetdistribution permission (model,
    domain, or object level — e.g. via the nuget.nugetdistribution_publisher role) and
    nuget.modify_nugetrepository on the distribution's repository.
    """

    parser_classes = [MultiPartParser]
    permission_classes = [IsAuthenticated]

    @extend_schema(exclude=True)
    def put(self, request, base_path):
        """Receive a pushed .nupkg and add it to the distribution's repository."""
        return _dispatch_push(request, base_path, "NugetPackageSerializer", NugetPackageContent)

    def _find_package(self, request, base_path):
        """Resolve <base_path>/{id}/{version} to a package served by the distribution."""
        parts = base_path.strip("/").rsplit("/", 2)
        if len(parts) != 3:
            raise NotFound(
                _("Expected a '<base_path>/{{id}}/{{version}}' path, got '{}'.").format(base_path)
            )
        base_path, package_id, version = parts
        distribution = _get_distribution(base_path)
        _check_publish_permission(request.user, distribution)
        try:
            version_normalized = canonical_version(version)
        except InvalidNuspecError:
            raise NotFound(_("Invalid package version '{}'.").format(version))
        package = (
            v3_api.get_packages(distribution)
            .filter(package_id_lower=package_id.lower(), version_normalized=version_normalized)
            .first()
        )
        if package is None:
            raise NotFound(
                _("The distribution at '{}' does not serve {} {}.").format(
                    base_path, package_id, version
                )
            )
        return package

    @extend_schema(exclude=True)
    def delete(self, request, base_path):
        """Unlist a package version (``dotnet nuget delete``)."""
        package = self._find_package(request, base_path)
        if package.listed:
            package.listed = False
            package.save(update_fields=["listed"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(exclude=True)
    def post(self, request, base_path):
        """Relist a previously unlisted package version."""
        package = self._find_package(request, base_path)
        if not package.listed:
            package.listed = True
            package.save(update_fields=["listed"])
        return Response(status=status.HTTP_200_OK)


class SymbolPackagePublishView(APIView):
    """
    The SymbolPackagePublish/4.9.0 resource.

    PUT <base_path>: ``dotnet nuget push`` for .snupkg files. Clients that find this
    resource in the service index push symbol packages here (a bare ``dotnet nuget
    push My.Package.1.0.0.snupkg`` and the automatic symbol push that follows a
    .nupkg push when a matching .snupkg sits next to it). Validation — the manifest,
    the SymbolsPackage package type, and portable-PDB parsing — happens in the
    dispatched task, mirroring the asynchronous 202 semantics of the package push.

    Authentication and permissions match PackagePublishView: HTTP basic plus the
    nuget.publish_nugetdistribution and nuget.modify_nugetrepository permissions.
    """

    parser_classes = [MultiPartParser]
    permission_classes = [IsAuthenticated]

    @extend_schema(exclude=True)
    def put(self, request, base_path):
        """Receive a pushed .snupkg and add it to the distribution's repository."""
        return _dispatch_push(
            request, base_path, "NugetSymbolPackageSerializer", NugetSymbolPackageContent
        )
