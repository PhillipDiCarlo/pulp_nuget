import os
import struct
import uuid
import zipfile

import pytest
import requests
from aiohttp import web

from pulpcore.tests.functional.utils import BindingsNamespace

ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets")
NEWTONSOFT_NUPKG = os.path.join(ASSETS_DIR, "newtonsoft.json.13.0.3.nupkg")


@pytest.fixture(scope="session")
def nuget_bindings(_api_client_set, bindings_cfg):
    """
    A namespace providing preconfigured pulp_nuget api clients.

    e.g. `nuget_bindings.RepositoriesNugetApi.list()`.
    """
    from pulpcore.client import pulp_nuget as nuget_bindings_module

    api_client = nuget_bindings_module.ApiClient(bindings_cfg)
    _api_client_set.add(api_client)
    yield BindingsNamespace(nuget_bindings_module, api_client)
    _api_client_set.remove(api_client)


@pytest.fixture
def nuget_repo(nuget_bindings, gen_object_with_cleanup):
    return gen_object_with_cleanup(nuget_bindings.RepositoriesNugetApi, {"name": str(uuid.uuid4())})


@pytest.fixture
def nuget_distribution_factory(nuget_bindings, gen_object_with_cleanup):
    def _nuget_distribution_factory(**body):
        data = {"base_path": str(uuid.uuid4()), "name": str(uuid.uuid4())}
        data.update(body)
        return gen_object_with_cleanup(nuget_bindings.DistributionsNugetApi, data)

    return _nuget_distribution_factory


@pytest.fixture
def newtonsoft_nupkg_path():
    """Filesystem path of the Newtonsoft.Json fixture package."""
    return NEWTONSOFT_NUPKG


@pytest.fixture
def remote_factory(nuget_bindings, gen_object_with_cleanup):
    """Create a NugetRemote pointed at nuget.org (override any field via kwargs)."""

    def _remote_factory(**body):
        data = {
            "name": str(uuid.uuid4()),
            "url": "https://api.nuget.org/v3/index.json",
            "policy": "on_demand",
        }
        data.update(body)
        return gen_object_with_cleanup(nuget_bindings.RemotesNugetApi, data)

    return _remote_factory


@pytest.fixture
def sync(nuget_bindings, monitor_task):
    """Run a sync to completion and return the finished task (with progress reports)."""

    def _sync(repository, remote, **body):
        data = {"remote": remote.pulp_href, **body}
        response = nuget_bindings.RepositoriesNugetApi.sync(repository.pulp_href, data)
        return monitor_task(response.task)

    return _sync


@pytest.fixture
def anon_session():
    """
    A requests session that ignores ~/.netrc.

    CI writes admin credentials to .netrc for the pulp host so pulp-cli and the
    bindings can authenticate without extra config; plain ``requests`` calls pick
    those up too unless trust_env is disabled, silently defeating anonymous-access
    checks.
    """
    session = requests.Session()
    session.trust_env = False
    return session


@pytest.fixture
def distribution_url_factory(pulp_content_url):
    """Build an absolute URL under a distribution's base path."""

    def _distribution_url(distribution, path):
        return f"{pulp_content_url}{distribution.base_path}/{path}"

    return _distribution_url


@pytest.fixture
def nupkg_factory(tmp_path):
    """Build a minimal synthetic .nupkg on disk and return its path."""

    def _nupkg_factory(package_id, version, package_type=None, icon=None, readme=None):
        extra_elements = ""
        if package_type:
            extra_elements += f'<packageTypes><packageType name="{package_type}" /></packageTypes>'
        if icon:
            extra_elements += f"<icon>{icon[0]}</icon>"
        if readme:
            extra_elements += f"<readme>{readme[0]}</readme>"
        nuspec = f"""<?xml version="1.0"?>
        <package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">
          <metadata>
            <id>{package_id}</id>
            <version>{version}</version>
            <authors>pulp_nuget tests</authors>
            <description>A synthetic test package.</description>
            {extra_elements}
          </metadata>
        </package>"""
        path = tmp_path / f"{package_id}.{version}.nupkg"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{package_id}.nuspec", nuspec)
            # icon/readme are ("path/in/package", b"content") pairs.
            if icon:
                archive.writestr(icon[0], icon[1])
            if readme:
                archive.writestr(readme[0], readme[1])
        return str(path)

    return _nupkg_factory


@pytest.fixture
def portable_pdb_factory():
    """Build a minimal portable PDB; returns (pdb_bytes, ssqp_signature)."""

    def _portable_pdb_factory(guid=None):
        guid = guid or uuid.uuid4()
        pdb_id = guid.bytes_le + b"\x01\x00\x00\x00"
        # An ECMA-335 metadata root with a single #Pdb stream holding the PDB id.
        version = b"PDB v1.0" + b"\0" * 4
        prefix = (
            b"BSJB"
            + struct.pack("<HH", 1, 1)
            + b"\0" * 4
            + struct.pack("<I", len(version))
            + version
        )
        header_tail = struct.pack("<HH", 0, 1)
        name_bytes = b"#Pdb\0" + b"\0" * 3
        data_offset = len(prefix) + len(header_tail) + 8 + len(name_bytes)
        headers = struct.pack("<II", data_offset, len(pdb_id)) + name_bytes
        return prefix + header_tail + headers + pdb_id, guid.hex + "ffffffff"

    return _portable_pdb_factory


@pytest.fixture
def snupkg_factory(tmp_path):
    """Build a minimal synthetic .snupkg on disk and return its path."""

    def _snupkg_factory(package_id, version, pdbs):
        # pdbs is a list of ("path/in/package", pdb_bytes) pairs.
        nuspec = f"""<?xml version="1.0"?>
        <package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">
          <metadata>
            <id>{package_id}</id>
            <version>{version}</version>
            <authors>pulp_nuget tests</authors>
            <description>A synthetic symbol package.</description>
            <packageTypes><packageType name="SymbolsPackage" /></packageTypes>
          </metadata>
        </package>"""
        path = tmp_path / f"{package_id}.{version}.snupkg"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{package_id}.nuspec", nuspec)
            for inner_path, data in pdbs:
                archive.writestr(inner_path, data)
        return str(path)

    return _snupkg_factory


@pytest.fixture
def package_upload_factory(nuget_bindings, monitor_task):
    """Upload a .nupkg by path, optionally into a repository, and return the content unit."""

    def _package_upload_factory(path, **kwargs):
        response = nuget_bindings.ContentPackagesApi.create(file=path, **kwargs)
        task = monitor_task(response.task)
        package_href = next(
            resource for resource in task.created_resources if "content/nuget/packages/" in resource
        )
        return nuget_bindings.ContentPackagesApi.read(package_href)

    return _package_upload_factory


@pytest.fixture
def newtonsoft_package_factory(nuget_bindings, monitor_task):
    """Upload the Newtonsoft.Json fixture .nupkg, optionally into a repository."""

    def _newtonsoft_package_factory(**kwargs):
        response = nuget_bindings.ContentPackagesApi.create(file=NEWTONSOFT_NUPKG, **kwargs)
        task = monitor_task(response.task)
        package_href = next(
            resource for resource in task.created_resources if "content/nuget/packages/" in resource
        )
        return nuget_bindings.ContentPackagesApi.read(package_href)

    return _newtonsoft_package_factory


@pytest.fixture
def local_feed(gen_threaded_aiohttp_server):
    """
    Serve a minimal NuGet v3 feed from the test process.

    Returns a function registering a package file (id, version, bytes) on the feed, and
    the server (``make_url("/v3/index.json")`` is the service index). Registrations list
    the last version added for an id; the flat container lists every version.
    """
    packages = {}
    flat_packages = {}

    async def service_index(request):
        return web.json_response(
            {
                "version": "3.0.0",
                "resources": [
                    {
                        "@id": server.make_url("/registrations/"),
                        "@type": "RegistrationsBaseUrl/3.6.0",
                    },
                    {"@id": server.make_url("/flat/"), "@type": "PackageBaseAddress/3.0.0"},
                ],
            }
        )

    async def registration(request):
        package_id = request.match_info["package_id"]
        if package_id not in packages:
            raise web.HTTPNotFound()
        version, _data = packages[package_id]
        leaf = {
            "catalogEntry": {"id": package_id, "version": version},
            "packageContent": server.make_url(f"/packages/{package_id}.nupkg"),
        }
        page = {"lower": version, "upper": version, "items": [leaf]}
        return web.json_response({"count": 1, "items": [page]})

    async def package(request):
        package_id = request.match_info["package_id"]
        if package_id not in packages:
            raise web.HTTPNotFound()
        return web.Response(body=packages[package_id][1])

    async def flat_versions(request):
        package_id = request.match_info["package_id"]
        if package_id not in flat_packages:
            raise web.HTTPNotFound()
        return web.json_response({"versions": list(flat_packages[package_id])})

    async def flat_package(request):
        versions = flat_packages.get(request.match_info["package_id"], {})
        if request.match_info["version"] not in versions:
            raise web.HTTPNotFound()
        return web.Response(body=versions[request.match_info["version"]])

    app = web.Application()
    app.add_routes(
        [
            web.get("/v3/index.json", service_index),
            web.get("/registrations/{package_id}/index.json", registration),
            web.get("/packages/{package_id}.nupkg", package),
            web.get("/flat/{package_id}/index.json", flat_versions),
            web.get("/flat/{package_id}/{version}/{filename}", flat_package),
        ]
    )
    server = gen_threaded_aiohttp_server(app, None, [])

    def _add_package(package_id, version, data):
        packages[package_id.lower()] = (version, data)
        flat_packages.setdefault(package_id.lower(), {})[version.lower()] = data

    return _add_package, server
