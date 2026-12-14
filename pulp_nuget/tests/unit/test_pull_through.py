"""Unit tests for pull-through caching: remote filters, upstream URLs, and package parsing."""

import os
from types import SimpleNamespace

import pytest

from pulp_nuget.app import pull_through
from pulp_nuget.app.models import NugetPackageContent, NugetRemote

NEWTONSOFT_NUPKG = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "assets", "newtonsoft.json.13.0.3.nupkg"
)
NEWTONSOFT_PATH = "v3-flatcontainer/newtonsoft.json/13.0.3/newtonsoft.json.13.0.3.nupkg"


def _remote(**fields):
    # An explicit domain keeps the model from querying the default one.
    return NugetRemote(pulp_domain_id=None, **fields)


def test_allows_applies_includes_and_excludes():
    remote = _remote(includes=["*"], excludes=["Bad.Pkg", "Old.Pkg (,2.0)"])
    assert remote.allows("any.pkg", "1.0.0")
    assert not remote.allows("bad.pkg", "1.0.0")
    assert not remote.allows("old.pkg", "1.5.0")
    assert remote.allows("old.pkg", "2.0.0")

    remote = _remote(includes=["Serilog [2.0,3.0)"], excludes=[])
    assert remote.allows("serilog", "2.1.0")
    assert not remote.allows("serilog", "3.0.0")
    assert not remote.allows("serilog", "2.1.0-beta")
    assert not remote.allows("other.pkg", "2.1.0")


def test_get_remote_artifact_url(monkeypatch):
    monkeypatch.setattr(
        pull_through, "cached_package_base_address", lambda remote: "https://up/flat/"
    )
    remote = _remote(includes=["*"], excludes=["Bad.Pkg"])

    assert remote.get_remote_artifact_url(NEWTONSOFT_PATH) == (
        "https://up/flat/newtonsoft.json/13.0.3/newtonsoft.json.13.0.3.nupkg"
    )
    # Only .nupkg files whose name matches their id and version are fetched.
    assert remote.get_remote_artifact_url("v3-flatcontainer/newtonsoft.json/index.json") is None
    assert remote.get_remote_artifact_url(NEWTONSOFT_PATH.replace(".nupkg", ".snupkg")) is None
    assert remote.get_remote_artifact_url("v3-flatcontainer/a/1.0.0/b.1.0.0.nupkg") is None
    assert (
        remote.get_remote_artifact_url("v3-flatcontainer/bad.pkg/1.0.0/bad.pkg.1.0.0.nupkg") is None
    )


def test_get_remote_artifact_url_without_base_address(monkeypatch):
    monkeypatch.setattr(pull_through, "cached_package_base_address", lambda remote: None)
    assert _remote(includes=["*"]).get_remote_artifact_url(NEWTONSOFT_PATH) is None


def test_get_remote_artifact_content_type():
    remote = _remote()
    assert remote.get_remote_artifact_content_type(NEWTONSOFT_PATH) is NugetPackageContent
    assert remote.get_remote_artifact_content_type("v3-flatcontainer/a/index.json") is None


def _artifact():
    return SimpleNamespace(
        file=SimpleNamespace(open=lambda mode: open(NEWTONSOFT_NUPKG, mode)), pulp_domain_id=None
    )


def test_init_from_artifact_and_relative_path():
    package = NugetPackageContent.init_from_artifact_and_relative_path(_artifact(), NEWTONSOFT_PATH)
    assert package.package_id == "Newtonsoft.Json"
    assert package.package_id_lower == "newtonsoft.json"
    assert package.version_normalized == "13.0.3"


def test_init_from_artifact_rejects_another_package():
    with pytest.raises(ValueError):
        NugetPackageContent.init_from_artifact_and_relative_path(
            _artifact(), "v3-flatcontainer/serilog/13.0.3/serilog.13.0.3.nupkg"
        )
