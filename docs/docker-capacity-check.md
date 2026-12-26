<!-- SPDX-License-Identifier: MIT -->
# Full-image build capacity checkpoint

`reports/docker-mvp-current-capacity.json` records the current measured local
Docker capacity separately from native acceptance. The managed socket responds
with Docker 29.9.2, rootless mode and the `vfs` storage driver. The daemon reports
three CPUs and about 10.45 GB of memory. It has no verified DUGRES runtime image.

A bounded, already-present official BusyBox probe ran with networking disabled,
a read-only root, all capabilities dropped, no new privileges, `--pull=never`
and automatic removal. Its `df` output reports the same 8,417,406,976-byte overlay
used by the workspace. Available space was 271,556,608 bytes while the probe
existed and 280,756,224 bytes after its removal. The 256 MiB persistent reserve
remained intact. No new image was downloaded and no existing artifact was
deleted.

Only about 11.7 MiB is available above that reserve. For scale, the current
native Velox build occupies 1,578,102,784 allocated bytes and its daemon alone
is 133,642,648 bytes. Native PostgreSQL and Arrow installation prefixes occupy
another 53,137,408 and 28,327,936 allocated bytes. These are native measurements,
not a Docker image-size forecast, but establish why the complete source recipe
cannot safely run with the remaining writable-layer budget. Free shared memory
does not increase the existing daemon's writable-layer capacity. Starting a
second daemon or relocating the managed daemon is not an established solution.

The recipe still compiles PostgreSQL, real Arrow and Velox, actual GoogleTest,
six PostgreSQL extensions and the retained operations/client programs. The
test-only locked Go SDK survives operations cleanup; the runtime excludes the
build toolchain. Six build/entrypoint scripts pass shell syntax checks and four
Docker toolchain guards pass. Inspection did not reproduce a new recipe defect.
These checks do not execute the Ubuntu compilation, Compose or runtime smoke.

Use a build machine with AVX2, serial `BUILD_JOBS=1`, and enough writable Docker
storage for source trees, objects, Go/Node caches, scanners and intermediate
layers. A conservative starting allocation is 50 GiB free Docker storage and
16 GiB RAM, especially with `vfs` layer copies. This is a provisioning
recommendation, not a measured minimum or a promise that the unrun build passes.

On a sufficiently provisioned machine, retain the exact built image identity
and logs, then execute the actual runtime smoke against that same image:

```sh
tools/build.sh runtime
python3 test/runtime_smoke.py --image dugres/db:development
```

`DUGRES_IMAGE` can select the image reference consistently. A prebuilt option
still requires an actually built, tested and published image; no registry URL,
digest or pull/start timing is asserted by this capacity checkpoint. The
complete Docker build, Compose connection, runtime smoke, clean Windows start
and prebuilt pull acceptance all retain separate unverified statuses.
