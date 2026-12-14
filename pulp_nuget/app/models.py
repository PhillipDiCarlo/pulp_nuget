"""Models for the pulp_nuget plugin."""

from gettext import gettext as _
from logging import getLogger

from django.conf import settings
from django.db import models

from pulpcore.plugin.models import (
    AlternateContentSource,
    AutoAddObjPermsMixin,
    Content,
    ContentArtifact,
    ContentGuard,
    Distribution,
    ProgressReport,
    Remote,
    Repository,
    Task,
)
from pulpcore.plugin.util import get_domain_pk

from pulp_nuget.app.nuspec import (
    parse_nupkg,
    parse_package_filters,
    version_sort_key,
    version_wanted,
)

logger = getLogger(__name__)


def retention_surplus(rows, retain):
    """
    The pks of content exceeding a package retention limit.

    rows is an iterable of (pk, package_id_lower, version_normalized) tuples of packages
    and symbol packages alike. For each package id, the ``retain`` highest versions (by
    NuGet/SemVer2 precedence, so prereleases rank just below their release) are kept and
    every row of another version is surplus — a symbol package goes with its package.
    """
    by_id = {}
    for pk, package_id_lower, version in rows:
        by_id.setdefault(package_id_lower, {}).setdefault(version, []).append(pk)
    surplus = []
    for versions in by_id.values():
        if len(versions) <= retain:
            continue
        ranked = sorted(versions, key=version_sort_key, reverse=True)
        for version in ranked[retain:]:
            surplus.extend(versions[version])
    return surplus


def stored_file_differs(model, package_id_lower, version_normalized, sha256):
    """
    Whether a content unit with this id and version already stores a different file.

    A unit is identified by package id and version alone, so such a file could never
    replace the stored one: creating the content would silently keep the old file.
    """
    existing = model.objects.filter(
        package_id_lower=package_id_lower,
        version_normalized=version_normalized,
        _pulp_domain=get_domain_pk(),
    )
    return (
        ContentArtifact.objects.filter(content__in=existing, artifact__isnull=False)
        .exclude(artifact__sha256=sha256)
        .exists()
    )


class NugetPackageContent(Content):
    """
    A NuGet package (.nupkg), the "nuget" content type.

    The natural key is (package_id_lower, version_normalized): the lowercase package id
    and the lowercase NuGet-normalized SemVer2 version, as used in v3 API URLs.
    Metadata is parsed from the .nuspec manifest inside the package.
    """

    TYPE = "package"

    # Natural key (canonical, lowercase).
    package_id_lower = models.CharField(max_length=128)
    version_normalized = models.CharField(max_length=128)

    # Original casing/form, for display and metadata resources.
    package_id = models.CharField(max_length=128)
    version = models.CharField(max_length=128)

    authors = models.TextField(default="", blank=True)
    description = models.TextField(default="", blank=True)
    title = models.TextField(default="", blank=True)
    summary = models.TextField(default="", blank=True)
    tags = models.TextField(default="", blank=True)
    project_url = models.TextField(default="", blank=True)
    icon_url = models.TextField(default="", blank=True)
    # Paths of embedded asset files inside the .nupkg (empty when not declared).
    icon_file = models.TextField(default="", blank=True)
    readme_file = models.TextField(default="", blank=True)
    license_expression = models.TextField(default="", blank=True)
    license_file = models.TextField(default="", blank=True)
    license_url = models.TextField(default="", blank=True)
    require_license_acceptance = models.BooleanField(default=False)
    min_client_version = models.CharField(max_length=64, default="", blank=True)
    # List of dependency groups: [{"targetFramework": str|None, "dependencies": [...]}]
    dependency_groups = models.JSONField(default=list, blank=True)
    # List of declared package types: [{"name": str, "version": str?}]; empty means the
    # implicit "Dependency" type.
    package_types = models.JSONField(default=list, blank=True)
    # Unlisted packages stay downloadable by exact version but are hidden from search
    # and marked listed=false in registrations. Mutable; global per content unit.
    listed = models.BooleanField(default=True)

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def relative_path(self):
        """The flat-container relative path of the .nupkg within a repository."""
        return (
            f"{self.package_id_lower}/{self.version_normalized}/"
            f"{self.package_id_lower}.{self.version_normalized}.nupkg"
        )

    @staticmethod
    def init_from_artifact_and_relative_path(artifact, relative_path):
        """An unsaved package parsed from a .nupkg fetched by pull-through caching."""
        with artifact.file.open("rb") as fp:
            metadata = parse_nupkg(fp)
        package = NugetPackageContent(
            package_id_lower=metadata["package_id"].lower(),
            pulp_domain_id=artifact.pulp_domain_id,
            _pulp_domain_id=artifact.pulp_domain_id,
            **metadata,
        )
        # The upstream must not store a package under another id or version.
        if not relative_path.lower().endswith("/" + package.relative_path):
            raise ValueError(
                _("The package at {} is {} {}.").format(
                    relative_path, package.package_id, package.version
                )
            )
        return package

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("package_id_lower", "version_normalized", "_pulp_domain")


class NugetSymbolPackageContent(Content):
    """
    A NuGet symbol package (.snupkg), the "nuget.symbol_package" content type.

    It uses the same (package_id_lower, version_normalized) natural key convention as
    NugetPackageContent: a symbol package carries the portable PDBs for the package of
    the same id and version. pdb_files records each PDB's SSQP identity so the
    distribution can serve it to debuggers.
    """

    TYPE = "symbol_package"

    # Natural key (canonical, lowercase).
    package_id_lower = models.CharField(max_length=128)
    version_normalized = models.CharField(max_length=128)

    # Original casing/form, for display.
    package_id = models.CharField(max_length=128)
    version = models.CharField(max_length=128)

    # [{"path": archive member, "name": lowercased basename, "signature": SSQP signature}]
    pdb_files = models.JSONField(default=list, blank=True)

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)

    @property
    def relative_path(self):
        """The flat-container relative path of the .snupkg within a repository."""
        return (
            f"{self.package_id_lower}/{self.version_normalized}/"
            f"{self.package_id_lower}.{self.version_normalized}.snupkg"
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("package_id_lower", "version_normalized", "_pulp_domain")


class NugetRemote(Remote, AutoAddObjPermsMixin):
    """
    A Remote for syncing from an upstream NuGet v3 feed.

    The url must point to a v3 service index (e.g. https://api.nuget.org/v3/index.json).
    Only packages listed in ``includes`` are synced; ``excludes`` filters them further.
    Entries are package ids, optionally followed by a NuGet version range, e.g.
    ``"Serilog"`` or ``"Serilog [2.0,3.0)"``.
    """

    TYPE = "nuget"

    # Package ids (case-insensitive) to mirror, each optionally "<id> <version-range>".
    includes = models.JSONField(default=list)
    # Same syntax; matching packages are skipped even when includes matches them.
    excludes = models.JSONField(default=list)

    def allows(self, package_id_lower, version):
        """Whether includes and excludes let pull-through caching fetch a package version."""
        includes = parse_package_filters(self.includes)
        include_ranges = [None] if "*" in includes else includes.get(package_id_lower, [])
        exclude_ranges = parse_package_filters(self.excludes).get(package_id_lower, [])
        return version_wanted(include_ranges, exclude_ranges, version)

    def get_remote_artifact_url(self, relative_path=None, request=None):
        """The upstream URL of a flat-container .nupkg the filters allow, or None."""
        from pulp_nuget.app import pull_through, v3_api

        match = v3_api.FLATCONTAINER_RE.match(relative_path or "")
        if match is None or match["version"] is None:
            return None
        package_id, version = match["package_id"].lower(), match["version"].lower()
        if match["filename"].lower() != f"{package_id}.{version}.nupkg":
            return None
        if not self.allows(package_id, version):
            return None
        base = pull_through.cached_package_base_address(self)
        if base is None:
            return None
        return f"{base}{package_id}/{version}/{package_id}.{version}.nupkg"

    def get_remote_artifact_content_type(self, relative_path=None):
        """Packages are saved; nothing else is fetched through the remote."""
        if relative_path and relative_path.lower().endswith(".nupkg"):
            return NugetPackageContent
        return None

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("manage_roles_nugetremote", "Can manage roles on nuget remotes"),
        ]


class NugetRepository(Repository, AutoAddObjPermsMixin):
    """
    A Repository for NuGet packages and symbol packages.

    When retain_package_versions is set, every new repository version keeps only that
    many versions of each package id (newest by NuGet precedence); older ones are
    removed from the new version regardless of how content was added (sync, push,
    upload, or modify).
    """

    TYPE = "nuget"
    PULL_THROUGH_SUPPORTED = True

    CONTENT_TYPES = [NugetPackageContent, NugetSymbolPackageContent]
    REMOTE_TYPES = [NugetRemote]

    # State of the last sync, used to skip syncs when nothing changed (like pulp_file).
    last_sync_details = models.JSONField(default=dict)
    # Keep only this many versions of each package id per repository version (0 = all).
    retain_package_versions = models.PositiveIntegerField(default=0)

    def finalize_new_version(self, new_version):
        """Apply the package retention policy to a repository version being created."""
        if not self.retain_package_versions:
            return
        rows = []
        for content_model in self.CONTENT_TYPES:
            rows.extend(
                content_model.objects.filter(pk__in=new_version.content).values_list(
                    "pk", "package_id_lower", "version_normalized"
                )
            )
        surplus_pks = retention_surplus(rows, self.retain_package_versions)
        if not surplus_pks:
            return
        new_version.remove_content(Content.objects.filter(pk__in=surplus_pks))
        # Content that was just added can be among the trimmed (an older version than
        # the retained ones), so say what happened instead of dropping it silently.
        if Task.current():
            with ProgressReport(
                message="Removing versions beyond retain_package_versions",
                code="retention.trimmed",
                total=len(surplus_pks),
            ) as progress:
                progress.done = len(surplus_pks)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("sync_nugetrepository", "Can start a sync task"),
            ("modify_nugetrepository", "Can modify content of the repository"),
            ("manage_roles_nugetrepository", "Can manage roles on nuget repositories"),
            ("repair_nugetrepository", "Can repair repository versions"),
        ]


class NugetAlternateContentSource(AlternateContentSource, AutoAddObjPermsMixin):
    """
    An alternate content source for NuGet packages.

    Refreshing indexes the packages of each path's feed into a hidden on_demand
    repository. Syncs then download a package from an alternate source that has the same
    package id and version before falling back to the remote, and on_demand content is
    streamed from an alternate source first. NuGet feeds publish no checksums before a
    package is downloaded, so copies are matched by identity: a published id and version
    can never change.
    """

    TYPE = "nuget"
    REMOTE_TYPES = [NugetRemote]

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("refresh_nugetalternatecontentsource", "Can refresh ACS metadata"),
            ("manage_roles_nugetalternatecontentsource", "Can manage roles on nuget ACS"),
        ]


class NugetContentGuard(ContentGuard, AutoAddObjPermsMixin):
    """
    A content guard for private NuGet feeds.

    Works like pulpcore's RBAC content guard (download permission at the model, domain,
    or object level), but challenges unauthenticated requests with a 401 and
    ``WWW-Authenticate: Basic`` instead of a plain 403. NuGet clients (dotnet, nuget.exe,
    MSBuild) only send the credentials configured in nuget.config after such a
    challenge, so the stock RBAC guard cannot protect a feed they can restore from.
    """

    TYPE = "nuget"

    def permit(self, request):
        """Permit users with the download permission; challenge anonymous clients."""
        drf_request = request.get("drf_request", None)
        user = getattr(drf_request, "user", None)
        if user is None or not user.is_authenticated:
            # Not PermissionError: pulpcore would turn that into a 403, and NuGet
            # clients only retry with credentials after a 401 Basic challenge.
            from aiohttp.web_exceptions import HTTPUnauthorized

            raise HTTPUnauthorized(
                headers={"WWW-Authenticate": 'Basic realm="pulp_nuget", charset="UTF-8"'}
            )
        permission = "nuget.download_nugetcontentguard"
        if user.has_perm(permission) or user.has_perm(permission, obj=self):
            return
        if settings.DOMAIN_ENABLED and user.has_perm(permission, obj=self.pulp_domain):
            return
        raise PermissionError("User is not authorized to download from this feed.")

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            ("download_nugetcontentguard", "Can download content protected by this guard"),
            ("manage_roles_nugetcontentguard", "Can manage roles on nuget content guards"),
        ]


class NugetDistribution(Distribution, AutoAddObjPermsMixin):
    """
    A Distribution that serves a live NuGet v3 API for a repository.

    Content is served directly from the latest (or specified) repository version by a
    custom content handler; no publications are involved.
    """

    TYPE = "nuget"

    def content_handler(self, path):
        """Serve the NuGet v3 API (service index, flatcontainer, registrations)."""
        from pulp_nuget.app import v3_api

        return v3_api.handle(self, path)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [
            (
                "publish_nugetdistribution",
                "Can push, unlist, and relist packages via the distribution's publish endpoint",
            ),
            ("manage_roles_nugetdistribution", "Can manage roles on nuget distributions"),
        ]
