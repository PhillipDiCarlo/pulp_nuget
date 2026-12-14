# Cache an Upstream Feed (Pull-Through)

A distribution with a `remote` serves any package of the upstream feed, not only an
allowlist: `dotnet restore` resolves every dependency through Pulp, and keeps restoring
the packages already cached when the upstream is unavailable.

## Create a remote, a repository, and a distribution

The remote's `url` is the upstream **service index**. `includes` selects what may be
fetched, with the same syntax as for [syncing](sync.md); the single entry `*` allows every
package:

```bash
http --auth admin:password POST :5001/pulp/api/v3/remotes/nuget/nuget/ \
    name=nugetorg url=https://api.nuget.org/v3/index.json policy=on_demand \
    includes:='["*"]'
http --auth admin:password POST :5001/pulp/api/v3/repositories/nuget/nuget/ \
    name=nugetorg-cache
http --auth admin:password POST :5001/pulp/api/v3/distributions/nuget/nuget/ \
    name=nugetorg-cache base_path=nugetorg-cache \
    repository=<repo_href> remote=<remote_href>
```

Point clients at the distribution's service index, e.g.
`http://<host>:<port>/pulp/content/nugetorg-cache/v3/index.json`.

## What the distribution serves

- `v3-flatcontainer/{id}/index.json` lists the repository's versions of the package and
  the upstream versions that `includes` and `excludes` allow. The upstream lists are cached
  for a minute; when the upstream cannot be reached, only the repository's versions are
  listed.
- A `.nupkg` missing from the repository is downloaded from the upstream, streamed to the
  client, and added to the repository in a new repository version, so it is served from Pulp
  from then on. A version the filters reject is not downloaded, even when a client requests
  its URL directly.
- A package version Pulp already stores (uploaded, pushed, or synced into another
  repository of the same domain) is served from that stored file rather than downloaded
  again, as long as the upstream lists that version: a published package version cannot be
  replaced.
- Registrations and search only cover the repository's packages. `dotnet restore` does not
  need them.

`retain_package_versions` applies to the repository as usual. A version older than the
retained ones is still served, but the repository version that adds it drops it again, so
each request for it starts a new task.

## Keep private packages in a separate feed

Packages cannot be pushed to a distribution that has a remote, nor uploaded into a
repository that such a distribution serves. Otherwise a version of the same id published on
the upstream (say `Acme.Internal 99.0.0` on nuget.org) would be listed next to your private
package and could replace it in a restore: a dependency confusion attack.

Host private packages in their own repository and distribution, and tell clients which feed
serves which ids with
[Package Source Mapping](https://learn.microsoft.com/nuget/consume-packages/package-source-mapping):

```xml
<configuration>
  <packageSources>
    <clear />
    <add key="nugetorg-cache" value="http://<host>:<port>/pulp/content/nugetorg-cache/v3/index.json" />
    <add key="private" value="http://<host>:<port>/pulp/content/private/v3/index.json" />
  </packageSources>
  <packageSourceMapping>
    <packageSource key="private">
      <package pattern="Acme.*" />
    </packageSource>
    <packageSource key="nugetorg-cache">
      <package pattern="*" />
    </packageSource>
  </packageSourceMapping>
</configuration>
```

## Restrict who can fill the cache

Anyone who can read a distribution with a remote can make Pulp download and store any
package the remote's `includes` and `excludes` allow. Content guards are checked before the
download starts, so protect the distribution with a
[content guard](site:pulp_nuget/docs/admin/guides/private-feeds/) to limit that to known clients, and
narrow `includes` if the whole upstream is not needed.
