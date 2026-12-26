# Dependency acquisition evidence

`sources.lock.json` contains immutable public upstream Git pins for the planned
components. It records acquisition, not successful builds, ABI compatibility,
or license approval. `license_verified: false` remains intentional. PostgreSQL
matches the `REL_18_7` tag and the source version in `versions.lock`; pgAudit uses
its PostgreSQL 18 line. Arrow uses the release tag matching the installed Arrow
runtime. Their previous acquisition pins and reasons are retained in the lock.
`source-archives.lock.json` separately pins the authoritative portable libedit
source archive by SHA-256. The missing protobuf-c source is also acquired.

`resolve_sources.py` is an explicit maintenance command for resolving public
HEADs. Running it replaces reviewed acquisition pins; do not run it merely to
fetch the existing lock. Both Git tools disable credentials, token environment
variables, system/global Git configuration, custom Git environment overrides,
and interactive authentication. They never use a GitHub account. pg8000's
current authoritative public repository is on Codeberg.

Acquire selected sources as shallow, populated, detached checkouts:

```sh
python3 tools/dependencies/fetch_sources.py --name protobuf-c --name libedit
python3 tools/dependencies/fetch_sources.py --name boost --submodules --jobs 1
```

The default destination is `/workspace/dependencies`, with a durable
`acquisition.json` report. At most two repository downloads run concurrently.
A 256 MiB free-space reserve is checked before acquisitions and while Git is
running. Individual failures are reported without discarding completed sources.
The report distinguishes actual HEAD, populated root files, sparse component
scope, recursive submodule state, and complete acquisition. A complete root
checkout can coexist with missing optional test or interoperability submodules;
that is reported explicitly and does not claim recursive completion.

On constrained storage, preserve verified acquired files as compressed Git
checkout archives. `--archive-completed` verifies the archive before removing
the redundant expanded copy. `--keep-worktree` retains both. The explicit
`--archive-root-completed` option also permits an archive with incomplete
submodules, while preserving that incomplete status in the report.

```sh
python3 tools/dependencies/fetch_sources.py --name scancode --jobs 1 --archive-completed
python3 tools/dependencies/fetch_sources.py --name arrow --inspect-only --archive-completed --archive-root-completed --keep-worktree
python3 tools/dependencies/fetch_sources.py --name scancode --restore-archives
```

Existing validated archives are reused unless `--restore-archives` is supplied.
Source archive SHA-256 values and per-component manifests accompany them. LLVM
acquisition in this workspace covers real checked-out `llvm`, `compiler-rt`,
and shared `cmake` sources; its manifest explicitly identifies this sparse
component scope instead of claiming a full LLVM monorepo checkout. No upstream
build or setup script is run by acquisition. License and compatibility review
remain required before integration.

`python-clients.lock.json` and `requirements-clients.lock` independently record
PyPI runtime artifact hashes. PyArrow's source distribution omits its license
text, so its license and notice evidence come from the upstream release tag,
with separately recorded SHA-256 values. These declarations and copied texts
do not replace a full binary and runtime license audit.
