# Supply-chain evidence

DUGRES's own source is licensed under MIT. The source policy audit checks a
Syft CycloneDX inventory and an actual ScanCode report. The inventory adds hashes
for first-party files and identifies their declared project license. This
declaration is explicit in `policy/source-license.json`; it is not presented as
a scanner finding. License findings take precedence over declarations; exact
reviewed references to license names in policy data are handled as described below.
The gate matches every declared source file and its SHA-256 hash against
ScanCode's independent `--info` inventory; missing files and differing hashes fail.

Syft detects the two pinned GitHub Actions used by CI but does not provide their
licenses. `policy/dependency-licenses.json` records MIT evidence for those exact
repository commits, with the upstream `LICENSE` URLs and an included copy of
the license text. The inventory verifies both its SHA-256 and Git blob hash
before filling missing package license metadata. Different commits remain
unknown, and existing package findings are never overwritten.

ScanCode also reports license-name strings in the policy checker, its negative
test fixtures, documentation, and build arguments as licenses. These are
reviewed individually in `policy/source-references.json`, using the complete
source file hash and a fingerprint of the exact scanner rule, expression, line
span, matcher, token count, origin path, and duplicate occurrence index. The manifest contains fingerprints;
the audit report prints the corresponding rules and expressions for review.
Every record must be consumed, and changed files or stale signatures fail.
An unreviewed finding remains subject to the allowlist. Explicit license
headers and full license texts cannot be treated as references. Exceptions are
limited to project policy, documentation, build, and test files and cannot be
applied to the product's kernel source directories or to runtime package audits.

The source scanner also checks every hashed inventory file that ScanCode's
directory traversal skips, including `.gitignore`, through a separate explicit
file scan. Both scanner invocations and their evidence remain in the combined
report. Skipped files are not silently removed from the inventory.

The Docker `sbom` stage runs the source gate before the `runtime` target can be
assembled. Its reports are copied into
`/opt/dugres/share/reports/source-audit/`. The `test` stage runs the policy
unit tests, including rejected unknown licenses and malformed evidence.

```sh
python3 tools/ci/license_gate.py source-sbom.json source-scan.json \
  policy/allowed-licenses.txt --source-manifest policy/source-license.json \
  --reference-manifest policy/source-references.json \
  --scope project --report license-report.txt
```

The input must use SPDX identifiers. A package without license evidence fails. An
unknown license fails. Every scanned file must have either a detected license
or an explicit project declaration; declarations require ScanCode to recognize
the root `LICENSE` file. Files outside the declared first-party paths fail.
ScanCode must be invoked with `--strip-root` for these relative paths.

SPDX `AND` requires every operand to pass. `OR` selects an allowed branch and
records that choice in the report. Bare exceptions fail. The only admitted
exception is `GPL-3.0-only WITH GCC-exception-3.1` or
`GPL-3.0-or-later WITH GCC-exception-3.1`, covering the GCC runtime exception.
Ordinary GPL, LGPL, AGPL, SSPL, BUSL, and unknown identifiers fail. This tooling
checks declared license evidence; it does not determine whether a particular
distribution complies with all legal obligations.

## Runtime policy is a separate requirement

A passing project-source audit does **not** certify the complete Docker image.
The Ubuntu runtime includes operating-system packages and libraries, including
glibc under LGPL and other GPL/LGPL components. That conflicts with the attached
design's strict whole-image exclusion policy. PostgreSQL and the project code
having permissive licenses does not remove those transitive dependencies.

The `release-check` Docker target uses Syft to inventory packages in the actual
assembled runtime and applies the same strict allowlist. It reuses the
first-party ScanCode evidence already validated by the `sbom` stage; it does not
run ScanCode over the complete runtime filesystem. The runtime's known GPL/LGPL
packages already conflict with the requested policy, so this target is expected
to fail until the dependency policy and image contents are reconciled. A full
runtime source and file audit remains a release requirement even after package
license checks pass.

The development `runtime` target is therefore a tested foundation, not an
approved release satisfying the whole-image permissive-license requirement.
No scope flag suppresses a license failure; `--scope` labels the report only.

The base image digest, PostgreSQL source checksum, Syft archive checksum, and
ScanCode version are pinned in `versions.lock` and the Docker build arguments.
Ubuntu repository packages and Python scanner transitive dependencies are not
fully locked. Upgrading dependencies requires fresh SBOMs and license evidence;
reproducible package snapshots and a complete runtime release audit remain
release requirements.
