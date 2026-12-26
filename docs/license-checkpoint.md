# Licensing checkpoint

The current source-built DUGRES runtime has **not passed the complete licensing
gate**. [The machine-readable inventory](../reports/components/license-checkpoint.json)
records a limited read-only review of existing evidence. This review did not run
a new Syft or ScanCode scan and did not change policy or reference approvals.

## Current evidence

The acquisition report at `/workspace/dependencies/acquisition.json` records
61 acquired roots or requested components and 57 sources complete including
their reported submodules. AFL, Arrow, gRPC and OpenSSL have incomplete nested
acquisition. These counts describe acquisition evidence, rather than compiled,
integrated or license-approved components. Some acquired sources are verified
archives instead of populated Git checkouts. LLVM is a scoped source selection.

Two retained first-party source audits passed for earlier source snapshots:
`/workspace/scratch/scanner-validation-final/license-report.txt` and
`/workspace/scratch/dugres-package/artifacts/audit/reports/license-report.txt`.
Their scans contain 56 and 57 files respectively. Each now has 29 files whose
bytes differ from the working tree and one missing historical path. They do
not cover the many sources added since those snapshots.

Five of the six exact file hashes in `policy/source-references.json` still
match. The Dockerfile approval is stale. A replacement hash alone cannot
approve changed scanner findings: new evidence needs review against the exact
current file and match fingerprints.

Selected actual notices identify Apache-2.0 for the main Velox, Arrow and
postgres_exporter licenses; ISC for the installed PgBouncer notice; BSD-3-Clause
for the principal libevent and libedit notices; and MIT for the principal
c-ares notice. These observations do not classify every file or transitive
dependency. The native PostgreSQL installation examined here does not contain
the Docker recipe's separate `share/LICENSE.postgresql` file; notice retention
for the final image still requires verification.

The ELF collector retains discovered package and source notices and explicitly
sets `license_audit_complete` to false. A static Go executable still needs an
audit of its compiled modules. Copying notices, successful linkage, and passing
license-policy unit tests do not establish distribution approval.

## Concrete open gates

The earlier complete-image package audit in
`/workspace/scratch/dugres-runtime-audit-2.log` failed after checking 119
components. It reported a disallowed `GFDL-1.3-only` expression for libc6 and
a missing SPDX identifier for bash. That earlier image predates the current
source-built Arrow and Velox integration.

The current Debian native host's actual libc6 copyright file identifies
`LGPL-2.1+` for its principal files; bash identifies `GPL-3+`. These are host
notices, not a substitute for inspecting the Ubuntu image. Both expressions
are rejected by the current strict allowlist. The Ubuntu runtime recipe still
depends on system runtime libraries, so its complete final inventory requires
an explicit compatibility decision. The allowlist accepts the specified GCC
runtime exception together with its GPL expression; that exception does not
approve unrelated GPL or LGPL components.

`MIT-0` is also outside the allowlist. This limited audit did not re-establish
a current copied-file attribution for that identifier, so earlier checkpoint
notes are not presented as a new scanner finding.

Completion requires a current hashed first-party inventory and independent
scan; reviewed current reference matches; the full source and transitive
dependency audit, including Go, JavaScript and Python wheel contents; and the
complete built Docker runtime's package and file audit. Required attribution
and distribution conditions must be checked against those actual artifacts.
No policy exception or licensing approval is granted by this checkpoint.


A subsequent native Prometheus scan inventories **244 components** from the
actual source-built ELF and its local Go module notices. The raw result is
`reports/components/prometheus-native-sbom.json`; its separate checkpoint
retains thirteen module-level expressions outside the allowlist. Eleven are
MPL-2.0 notices, including the HashiCorp Consul/Nomad clients and supporting
libraries. Those default upstream discovery dependencies remain a concrete
policy conflict requiring implementation changes or an explicit policy
resolution; they are not approved by the successful runtime tests.

Two findings need narrower attribution. Oracle OCI SDK v65.132.0 explicitly
offers UPL-1.0 **or** Apache-2.0; `versions.lock` records the permitted Apache-2.0
choice and the actual notice hash. The go-digest CC-BY-SA-4.0 finding comes
from `LICENSE.docs`, while its software notice is Apache-2.0. This is not
proof of CC-BY-SA code in the executable. The raw SBOM remains unchanged;
precise file-scope and selected-license correlation are still required by
the complete gate. This scan covers one native program, not the whole image.
