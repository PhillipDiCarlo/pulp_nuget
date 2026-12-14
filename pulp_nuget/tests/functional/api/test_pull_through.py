"""Functional tests for pull-through caching through a distribution's remote."""

import time
import uuid

import pytest
import requests


@pytest.fixture
def feed_package(local_feed, nupkg_factory):
    """Publish a synthetic package on the local feed and return its bytes."""
    add_package, _feed = local_feed

    def _feed_package(package_id, version, **kwargs):
        with open(nupkg_factory(package_id, version, **kwargs), "rb") as fp:
            data = fp.read()
        add_package(package_id, version, data)
        return data

    return _feed_package


@pytest.fixture
def pull_through_distribution(local_feed, remote_factory, nuget_distribution_factory):
    """A distribution serving a repository with a remote pointed at the local feed."""
    _add_package, feed = local_feed

    def _pull_through_distribution(repository, **remote_fields):
        fields = {"url": str(feed.make_url("/v3/index.json")), "includes": ["*"]}
        fields.update(remote_fields)
        remote = remote_factory(**fields)
        return nuget_distribution_factory(repository=repository.pulp_href, remote=remote.pulp_href)

    return _pull_through_distribution


def _repo_versions(nuget_bindings, repository):
    repository = nuget_bindings.RepositoriesNugetApi.read(repository.pulp_href)
    packages = nuget_bindings.ContentPackagesApi.list(
        repository_version=repository.latest_version_href, limit=100
    )
    return {package.version_normalized for package in packages.results}


def _wait_for_repo_versions(nuget_bindings, repository, expected):
    """The repository's package versions once they match, as pull-through adds them in a task."""
    for _ in range(20):
        versions = _repo_versions(nuget_bindings, repository)
        if versions == expected:
            break
        time.sleep(0.5)
    return versions


def test_pull_through_caches_packages(
    nuget_bindings, nuget_repo, feed_package, pull_through_distribution, distribution_url_factory
):
    """Upstream versions are listed, and a downloaded package is saved into the repository."""
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    feed_package(package_id, "1.0.0")
    data = feed_package(package_id, "2.0.0")
    distribution = pull_through_distribution(nuget_repo)
    flat = f"v3-flatcontainer/{package_id.lower()}"

    response = requests.get(distribution_url_factory(distribution, f"{flat}/index.json"))
    assert response.json() == {"versions": ["1.0.0", "2.0.0"]}

    response = requests.get(
        distribution_url_factory(distribution, f"{flat}/2.0.0/{package_id.lower()}.2.0.0.nupkg")
    )
    assert response.status_code == 200
    assert response.content == data
    assert _wait_for_repo_versions(nuget_bindings, nuget_repo, {"2.0.0"}) == {"2.0.0"}


def test_pull_through_applies_filters(
    nuget_repo, feed_package, pull_through_distribution, distribution_url_factory
):
    """Versions the remote's filters reject are neither listed nor downloaded."""
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    feed_package(package_id, "1.0.0")
    feed_package(package_id, "2.0.0")
    distribution = pull_through_distribution(nuget_repo, excludes=[f"{package_id} [1.0.0]"])
    flat = f"v3-flatcontainer/{package_id.lower()}"

    response = requests.get(distribution_url_factory(distribution, f"{flat}/index.json"))
    assert response.json() == {"versions": ["2.0.0"]}

    # Clients can request the package URL without reading the version list first.
    response = requests.get(
        distribution_url_factory(distribution, f"{flat}/1.0.0/{package_id.lower()}.1.0.0.nupkg")
    )
    assert response.status_code == 404


def test_pull_through_serves_the_stored_file(
    nuget_bindings,
    nuget_repo,
    feed_package,
    nupkg_factory,
    package_upload_factory,
    pull_through_distribution,
    distribution_url_factory,
):
    """A package version already stored in the domain is served instead of upstream bytes."""
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    path = nupkg_factory(package_id, "1.0.0")
    with open(path, "rb") as fp:
        stored = fp.read()
    package_upload_factory(path)
    upstream = feed_package(package_id, "1.0.0", readme=("README.md", b"upstream"))
    assert upstream != stored
    distribution = pull_through_distribution(nuget_repo)

    response = requests.get(
        distribution_url_factory(
            distribution,
            f"v3-flatcontainer/{package_id.lower()}/1.0.0/{package_id.lower()}.1.0.0.nupkg",
        )
    )
    assert response.content == stored
    assert _wait_for_repo_versions(nuget_bindings, nuget_repo, {"1.0.0"}) == {"1.0.0"}


def test_pull_through_lists_local_versions_when_upstream_is_down(
    nuget_repo,
    nupkg_factory,
    package_upload_factory,
    pull_through_distribution,
    distribution_url_factory,
):
    """The version list falls back to the repository's versions when the remote fails."""
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    package_upload_factory(nupkg_factory(package_id, "1.0.0"), repository=nuget_repo.pulp_href)
    # Nothing listens on port 1.
    distribution = pull_through_distribution(nuget_repo, url="http://127.0.0.1:1/v3/index.json")

    response = requests.get(
        distribution_url_factory(distribution, f"v3-flatcontainer/{package_id.lower()}/index.json")
    )
    assert response.json() == {"versions": ["1.0.0"]}


def test_pull_through_rejects_push_and_upload(
    nuget_bindings,
    nuget_repo,
    nupkg_factory,
    pull_through_distribution,
    distribution_url_factory,
    bindings_cfg,
):
    """Private packages cannot be added where upstream versions could shadow them."""
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    path = nupkg_factory(package_id, "1.0.0")
    distribution = pull_through_distribution(nuget_repo)

    index = requests.get(distribution_url_factory(distribution, "v3/index.json")).json()
    publish_url = next(
        resource["@id"]
        for resource in index["resources"]
        if resource["@type"] == "PackagePublish/2.0.0"
    )
    with open(path, "rb") as fp:
        response = requests.put(
            publish_url + "/",
            files={"package": fp},
            auth=(bindings_cfg.username, bindings_cfg.password),
        )
    assert response.status_code == 400

    with pytest.raises(nuget_bindings.module.ApiException) as exc:
        nuget_bindings.ContentPackagesApi.create(file=path, repository=nuget_repo.pulp_href)
    assert exc.value.status == 400


def test_pull_through_retention(
    nuget_bindings,
    gen_object_with_cleanup,
    feed_package,
    pull_through_distribution,
    distribution_url_factory,
):
    """
    A version older than retain_package_versions is served but not kept.

    It is added to the repository and trimmed by the same new version, so every request
    for it starts another task.
    """
    repository = gen_object_with_cleanup(
        nuget_bindings.RepositoriesNugetApi,
        {"name": str(uuid.uuid4()), "retain_package_versions": 1},
    )
    package_id = f"Pulp.PullThrough.{uuid.uuid4().hex[:8]}"
    old = feed_package(package_id, "1.0.0")
    feed_package(package_id, "2.0.0")
    distribution = pull_through_distribution(repository)
    flat = f"v3-flatcontainer/{package_id.lower()}"

    requests.get(
        distribution_url_factory(distribution, f"{flat}/2.0.0/{package_id.lower()}.2.0.0.nupkg")
    )
    assert _wait_for_repo_versions(nuget_bindings, repository, {"2.0.0"}) == {"2.0.0"}

    for _ in range(2):
        response = requests.get(
            distribution_url_factory(distribution, f"{flat}/1.0.0/{package_id.lower()}.1.0.0.nupkg")
        )
        assert response.content == old
        assert _repo_versions(nuget_bindings, repository) == {"2.0.0"}
