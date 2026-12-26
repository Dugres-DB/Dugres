<!-- SPDX-License-Identifier: MIT -->
# Windows startup command flows

`start.bat` invokes `tools/windows-start.ps1` with Windows PowerShell 5.1 or
later. Docker Desktop must be running in Linux-container mode with Docker
Compose v2 that supports `up --wait --wait-timeout`. The runtime still needs
the CPU capabilities recorded in [the development manual](user-manual.md).
Clean Windows installation and a complete product image have not yet passed
acceptance; the command-flow work below does not establish those results.

## Source builds

Run from a terminal in the source directory:

```bat
start.bat
```

The helper checks the Docker daemon and Compose capabilities, creates `.env`
from `.env.example` if needed, and creates a cryptographically random password
file only when it is absent. Existing environment files and passwords are not
replaced. Password contents are never printed. An existing invalid password
causes an explicit error, rather than an automatic credential change.

Before compiling, the helper explains that PostgreSQL, Arrow, Velox,
GoogleTest and extension builds can take hours and consume substantial space
for sources, intermediates and images. It displays source-drive free space and
`docker system df`; Docker Desktop can store its disk image on a different
drive. [Capacity guidance](docker-capacity-check.md) is provisioning advice,
not a measured clean-build minimum or a promised build time.

`docker compose build` must succeed before the helper starts a service.
Build failure has an explicit message and returns a nonzero exit code. After a
successful build, `compose up` uses `--no-build --pull never --wait`; it cannot
silently switch to a registry image. The default health deadline is 180 seconds:

```bat
start.bat --wait-timeout 300
```

On startup/health failure, the message names `docker compose ps` and
`docker compose logs --tail 100`. The helper retains volumes, `.env` and
credentials and performs no destructive cleanup. A passed service health check
does not replace `test/runtime_smoke.py` against the same complete image.

## Prebuilt images

The helper supports an actual prebuilt pull, separate from source compilation:

```text
start.bat --prebuilt IMAGE_REFERENCE
```

Replace `IMAGE_REFERENCE` with a published reference that you control or have
chosen to trust. A digest reference can identify exact image bytes. An existing
`DUGRES_IMAGE` environment variable or customized `.env`/Compose image can also
select the reference for `start.bat --prebuilt`. `--image IMAGE_REFERENCE` is an
equivalent explicit override and is also available for source-build naming.

The helper reads the resolved Compose `db.image`, calls `docker compose pull`,
and requires a successful pull before starting with `--no-build --pull never`.
Build, pull and up retain the caller's configured Compose files/profiles and
apply to their enabled services, matching the existing launcher behavior.
A pull failure cannot fall back to compilation or start a stale local tag.
There is currently no verified published DUGRES registry image or digest in
this checkout. The unmodified `dugres/db:development` default is a local build
tag and is rejected by implicit prebuilt mode; the script does not invent a
public download path. Publication and real pull/start acceptance remain open.

An image override is scoped to the startup command. The helper restores the
caller's process environment and working directory when it returns or fails.
`start.bat --help` has no Docker, configuration or secret-file side effects.

## Verification scope

`test/windows_startup_test.ps1` executes the actual PowerShell helper with
controlled Docker command responses. Nineteen cases check build-before-up,
pull-before-up, no build fallback, health waiting, argument validation, secret
preservation/non-disclosure, failure exit handling and environment restoration.
The fixtures use a directory with spaces and real file creation/randomness.
Two cases launch a real native PowerShell child that emits stderr and exits
with zero/nonzero status, checking that stderr progress does not cause a false
build failure and that actual failures retain command context.
These tests exercise orchestration, not a product image or registry service.

The checked temporary Microsoft-hosted PowerShell 7.4.19 runtime executes all
19 cases on this Linux runner in `reports/windows-startup-helper`. Its helper
and harness hashes are recorded, and the report explicitly leaves the Windows
batch wrapper and PowerShell 5.1 verification false. A separate immutable-action
Windows workflow runs the same suite on Windows PowerShell and additionally
invokes the actual batch wrapper for help/error forwarding. That GitHub job is
configured but has not been observed running. Docker Desktop, clean Windows
installation, actual prebuilt pull and complete runtime smoke remain separate
unrun acceptance requirements.
