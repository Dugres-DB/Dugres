<!-- SPDX-License-Identifier: MIT -->
# Source and evidence in one bundle

`tools/ci/package-checkpoint.py` creates a single development ZIP containing
committed first-party source, `reports/`, and `DUGRES-CHECKPOINT.json`. Every report
named by that checkpoint is included in the same ZIP and has a SHA-256 in its
file inventory. The user does not need a second download to inspect a passing
claim. Third-party source archives, installed binaries and Git history are not
copied into this source/evidence bundle.

Create a bundle after committing the tested source and completing a fresh full
native profile. For an installation under `/opt/pg`:

```sh
python3 tools/ci/package-checkpoint.py create \
  --checkpoint reports/full-regression/checkpoint.json \
  --kernel /opt/pg/lib/postgresql/dugres.so \
  --output /tmp/DUGRES-checkpoint.zip
python3 tools/ci/package-checkpoint.py verify /tmp/DUGRES-checkpoint.zip
```

Development paths can be supplied explicitly. The output must be outside the
source checkout. Creation refuses uncommitted source, a stale source inventory,
missing or changed native binary inputs, an incomplete six-stage profile,
changed stage logs, failed current evidence and current reports bound to another
kernel. It also compares the archived committed source with the exact source
inventory recorded by the native profile. The source commit, native inputs and
source inventory are checked again before the ZIP replaces an existing output.
A failed creation leaves the previous ZIP intact.

The ZIP preserves the exact source bytes that were tested. Git may store a
batch file as LF while a committed `text eol=crlf` rule produces a tested CRLF
checkout, or `git archive` may apply that conversion when the tested checkout
still contains canonical LF. The packager reads actual committed blobs rather
than treating archive output as canonical source, so either tested form remains
exact. For a tested CRLF checkout it resolves
committed `.gitattributes` in an isolated Git tree, excluding local/global
attributes and external filters. Only the exact reversible LF-to-CRLF conversion
is allowed. Its proof records the canonical blob hash/OID, declared attributes
and attribute-file hashes. Raw tested hashes are not normalized or weakened;
ordinary edits, undeclared conversions and custom filters remain errors.
Offline verification checks those exact CRLF bytes and the canonical reversal
proof. It does not rerun Git's attribute resolver or authenticate the commit's
origin. Current reports still marked running or otherwise incomplete are not
accepted, and offline verification rejects inflated stage counts or claims of
Docker/publication/release acceptance outside the bundle's native scope.

The ZIP's ordering, modes, timestamps and JSON serialization are deterministic
for the same commit and evidence bytes. Its timestamp comes from the source
commit; its recorded test time comes from the native checkpoint. The ZIP digest
is written beside it as `DUGRES-checkpoint.zip.sha256`. A product release number
is not assigned by either the filename or the bundle metadata.

## Current results and historical evidence

The checkpoint separates these roles:

* `current_acceptance.reports` contains reports that explicitly identify the
  selected current kernel. Before/after kernel fields must agree.
* `current_acceptance.supporting_reports` contains evidence from the selected
  profile without an explicit kernel hash. It does not invent a kernel match
  or independently establish that the report is a fresh kernel test. Copied
  source-build reports can retain relative links from their original location;
  `identical_historical_report_origins` lists byte-identical originals when
  present, preserving the location of those companion logs.
* `historical_evidence.reports` contains every report outside the chosen
  profile, including earlier passing runs, failures, interrupted JSON and
  different kernels. It explicitly contributes no current acceptance. An old
  program or Node result never becomes current by being copied into a bundle.

All retained reports are included by default. `--history none` produces a
smaller bundle containing only the selected profile and omits historical report
claims and origin links. Historical references in source documentation can then
refer to evidence outside that deliberately reduced download.

Results are counted according to their actual schema. Boolean `checks` become
named check groups; explicit per-case statuses become cases; the native
checkpoint's six `steps` become regression stages. A compact-decimal report with
19 case records but no individual statuses reports 19 records without inventing
a per-case pass count. A major-version guard whose check values are dictionaries
likewise reports records, since an expected compiler rejection is successful
acceptance. Reports without countable outcomes keep their explicit overall
status and make no count claim. The misleading `check_groups_passed: 0` field is
not emitted.

The current complete native profile is
`reports/full-native-mvp-pending2/checkpoint.json`, with the WAL-pending, projection/pruning and operator-fixed kernel
SHA-256 `7e48170872dbc804aaf474bc1f2425d636b91b762b4cbb93b285924c7d5b8003`.
It passes all six stages and 99 CI/policy tests, including 18 focused packaging
tests. The concrete batch-file rejection is retained in
`reports/bundle-eol-rejection.json`; Git archive emitted CRLF while the tested
checkout and committed canonical blobs were LF. Another historical run failed
its source-inventory check after a late test addition. Those attempts do not
contribute current acceptance and are not relabelled as passing.

## Verification and privacy boundaries

Offline `verify` checks ZIP CRCs, every listed file digest and byte size,
included report summaries, source hashes, stage log hashes and classification.
It needs no installed PostgreSQL binary. It does not rerun SQL, execute packaged
code, authenticate the origin of a self-reported test result, or recheck native
binaries that are absent on the reader's machine. Creation checks installed
native hashes separately; neither operation certifies Docker, licensing,
benchmark targets, GitHub publication or the full engineering map.

Credential-bearing paths, unsafe archive paths, symlinks, common access-token
patterns and actual private-key blocks are rejected. User-specific private
identifiers can be kept in a local newline-delimited regex file outside the
checkout and supplied using `--deny-pattern-file /private/exclusions.txt` to
both commands. That file, its expressions and matching content are never
bundled or echoed in an exclusion error. This is a scoped exclusion check,
not an assertion that arbitrary historical logs have passed a complete privacy
or secret audit. No GitHub identity lookup or authentication operation is used.
