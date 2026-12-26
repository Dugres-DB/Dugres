<!-- SPDX-License-Identifier: MIT -->
# CI layers and cache boundaries

The workflow separates four diagnostic lanes while retaining the complete
native and image acceptance gates:

| Lane | Trigger | Actual command and scope |
| --- | --- | --- |
| Fast | Push, pull request, nightly and manual | Parse Python, check Bash syntax, reject known stale active documentation/image references, and execute CI/policy/provenance plus client unit tests. It does not start a database. |
| Native kernel | After fast | Build the real source environment, then run tools/ci/run-native-layer.py kernel as its PostgreSQL OS user. This executes the implemented kernel/extension/SQL/storage/recovery and protocol suites. |
| Three-engine differential | After fast, independent of kernel result | Use the same source build environment and run 44 actual PostgreSQL/Velox/DuckDB comparisons through the differential layer. Matrix fail-fast is disabled so both diagnostic results survive. |
| Full image | Nightly or manual, after native lanes | Build runtime, run the single six-stage native profile inside the image build, source audit, runtime smoke and strict whole-runtime license gate. A native subset cannot replace these gates. |

The nightly cron is 06:00 UTC: 1 a.m. Toronto during standard time and 2 a.m.
during daylight time. Manual workflow dispatch runs the same expensive chain.
Pull-request updates can cancel an obsolete run; mainline work is not cancelled
by that policy. Workflow permissions are read-only and there is no image or
repository publication step. Checkout does not persist account credentials.

Checkout, artifact upload and cache actions use immutable commits. The BuildKit
worker image is content-pinned. An optional `DUGRES_BUILDKIT_CACHE` path makes
`tools/build.sh` use a selected Buildx worker, load the requested image locally,
restore a local layer cache and export to a separate `-next` directory. Without
that setting the existing Docker build path remains. Cache keys include platform,
dependency-lock inputs, lane and commit; restore prefixes can reuse compatible
stages across lanes. BuildKit's own input checks still decide reuse.

PostgreSQL/Arrow/engine source stages can be shared without treating an old test
result as a new one. Native lane commands always run in fresh containers after
the build. Each layer records the real PostgreSQL executable, extension and
daemon hashes plus the tested source inventory, and rejects changed inputs.
It explicitly sets complete-native-profile and complete-image acceptance false.
The full image still invokes the complete profile and license gates. No cached
source build changes the license allowlist or converts an audit failure to success.

Successful cache exports replace the old cache path only after an index exists;
the previous directory remains on the temporary runner until cleanup. The cache
save step can retain successful compiled layers when later acceptance fails.
Build/container logs and reports upload on failure, and each container's actual
exit status determines its test result. The local image ID is recorded separately
from any registry publication or pullable digest.

`reports/ci-layout-dec13.json` verifies YAML structure, immutable action references
and embedded Bash syntax. The latest fast lane runs locally with 96 CI tests and
16 passing client unit cases. Its discovery also lists five online cases as
skipped because that lane starts no database; the complete profile executes
those five separately in its actual ECPG/Flight client stage. Both new native layer runners execute locally with real
artifacts; the differential runner's initial hash-normalization failure is
retained rather than relabelled as passed. The corrected layer and kernel
reports have their own matching input hashes.

GitHub runner execution, Docker layer-cache export/restore, complete-image
extraction and the scheduled chain have not run in this workspace. These remain
acceptance work, and whole-stage caching does not establish a fine-grained
compiler-object cache or the complete nightly performance matrix.

The active-guide guard rejects a small set of unambiguously obsolete claims.
It is not a semantic proof of all documentation. Its named historical
verification exclusion requires an explicit scope banner; retained report
archives remain outside active-guide scanning. The current feature map remains
the authoritative implementation boundary.
