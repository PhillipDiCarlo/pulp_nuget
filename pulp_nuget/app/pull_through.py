"""
Upstream metadata for pull-through caching from a distribution's remote.

pulpcore calls Remote.get_remote_artifact_url() on the content app's event loop, where
nothing may block, so the distribution's content_handler (run in a worker thread) fetches
the upstream PackageBaseAddress first and get_remote_artifact_url() reads it from the
cache. Metadata is fetched with the remote's own downloader, so its proxy, TLS,
authentication and timeout settings apply.
"""

import asyncio
import json
import logging
import os
import time
from urllib.parse import urlsplit

from asgiref.sync import async_to_sync
from django.core.cache import cache

from pulpcore.plugin.download import DownloaderFactory

log = logging.getLogger(__name__)

PACKAGE_BASE_ADDRESS_TYPE = "PackageBaseAddress/3.0.0"
# Seconds upstream metadata is reused: one restore requests index.json for every package.
METADATA_CACHE_TTL = 60
# Seconds to wait for upstream metadata before falling back to the local versions.
METADATA_TIMEOUT = 10


def _cache_key(remote, name):
    # Editing the remote (url, credentials, filters) moves pulp_last_updated.
    return f"pulp_nuget:{remote.pk}:{remote.pulp_last_updated.timestamp()}:{name}"


def _fetch_json(remote, url):
    """The JSON document at url, or None if the upstream cannot provide it."""

    async def download():
        # Its own factory: closing the remote's shared session would break later fetches.
        downloader = remote.get_downloader(url=url, download_factory=DownloaderFactory(remote))
        try:
            return await asyncio.wait_for(downloader.run(), METADATA_TIMEOUT)
        finally:
            if hasattr(downloader, "session"):
                await downloader.session.close()

    try:
        result = async_to_sync(download)()
    except Exception as exc:
        log.warning("Could not fetch %s from remote %s: %s", url, remote.name, exc)
        return None
    try:
        with open(result.path, "rb") as fp:
            return json.load(fp)
    except ValueError:
        log.warning("Remote %s returned invalid JSON at %s", remote.name, url)
        return None
    finally:
        os.unlink(result.path)


def cached_package_base_address(remote):
    """The upstream PackageBaseAddress URL last fetched for the remote, or None."""
    cached = cache.get(_cache_key(remote, "base"))
    return cached[0] if cached else None


def package_base_address(remote):
    """The upstream PackageBaseAddress URL (with a trailing slash), or None."""
    key = _cache_key(remote, "base")
    cached = cache.get(key)
    if cached and time.time() - cached[1] < METADATA_CACHE_TTL:
        return cached[0]
    service_index = _fetch_json(remote, remote.url) or {}
    for resource in service_index.get("resources", []):
        address = resource.get("@id", "")
        # The remote's downloaders also open file:// URLs; only follow http(s).
        if resource.get("@type") == PACKAGE_BASE_ADDRESS_TYPE and urlsplit(address).scheme in (
            "http",
            "https",
        ):
            address = address.rstrip("/") + "/"
            # Kept twice as long as it is reused, so the lookup that follows a refresh in
            # get_remote_artifact_url() cannot miss it.
            cache.set(key, (address, time.time()), 2 * METADATA_CACHE_TTL)
            return address
    return cached[0] if cached else None


def upstream_versions(remote, package_id_lower):
    """The normalized versions the upstream lists for a package id, or None on failure."""
    key = _cache_key(remote, f"versions:{package_id_lower}")
    versions = cache.get(key)
    if versions is None:
        base = package_base_address(remote)
        data = _fetch_json(remote, f"{base}{package_id_lower}/index.json") if base else None
        if data is None:
            return None
        versions = [version.lower() for version in data.get("versions", [])]
        cache.set(key, versions, METADATA_CACHE_TTL)
    return versions
