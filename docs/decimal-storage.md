<!-- SPDX-License-Identifier: MIT -->
# Exact decimal coefficient storage

Base PostgreSQL `NUMERIC(p,s)` columns with precision from 1 through 18 can now
store finite values as exact signed integer coefficients. The mathematical
value is `coefficient × 10^(-scale)`. All PostgreSQL declared scales from -1000
through 1000 are supported, including negative scales and scales larger than
precision. Conversion uses PostgreSQL's external binary NUMERIC interface and
exact integer arithmetic, without decimal text or floating point.
The reconstructed value retains its declared text display scale and binary
numeric representation.

Internal column encoding tags 3 and 4 distinguish plain and run-length encoded
decimal coefficients from existing integer/DATE tags. The column's stored
PostgreSQL typmod carries precision and scale; readers validate its canonical
layout and require it to match the relation attribute. Min/max metadata for
these tags contains **integer coefficients at the typmod scale**, rather than
unscaled decimal values. Width is the smallest signed one-, two-, four-, or
eight-byte representation covering the actual non-NULL coefficients. NULL
bitmaps, run encoding, Zstandard, checksums and optional AES-GCM remain active.
All-NULL decimal blocks use the same canonical zero placeholders and NULL zone
metadata as narrowed integer blocks.

A batch containing NaN or another value that cannot be represented exactly uses
the existing PostgreSQL binary layout for that entire column block. Unconstrained
numeric columns, precision above 18, and domains also keep that layout. This
preserves arbitrary precision, special values and domain checks. Actual older
binary NUMERIC anchors are retained in `test/fixtures/legacy-numeric-segments.json`
with hashes identifying their original writer. Their bytes remain readable;
older binaries do not understand the new tags and must not be used to downgrade
a database containing them.

`test/decimal_storage.py` compares heap and real colstore numeric text, binary
wire representations and aggregate results. It exercises width boundaries,
NULLs/RLE, precision limits, typmod rounding and carry-over rejection, scales
-1000 and 1000, indexed updates/deletes,
rollback, binary fallbacks, domain errors, typmod ALTER rejection with data and
catalog preservation, old writer anchors, CRC-correct
corruption and encrypted restart. It requires an OS-owned disposable PostgreSQL
cluster, and disables automatic Velox offloading. Its retained report establishes
only checks that actually ran. The current native run passes nine groups
against the hashed installed extension, with both text and PostgreSQL binary
numeric values equal to heap before and after restart. Its disposable database
was stopped and removed. A complete Docker build and full F06 acceptance
remain separate requirements. This internal codec change assigns no product
release number.

## Binary conversion and compatibility

The current writer obtains PostgreSQL's public `numeric_send` representation:
network-order digit count, signed weight, sign, display scale and base-10000
digits. Exact bounded integer arithmetic removes up to three group-alignment
zeroes and checks coefficient precision before choosing compact storage.
Unexpected forms and special values keep binary fallback. Reconstruction forms
at most six base-10000 groups in a fixed buffer and invokes `numeric_recv` with
the declared typmod, preserving PostgreSQL's display-scale behavior. It accesses
no private packed NumericData fields. `numeric_out`/`numeric_in` are no longer in
this coefficient conversion path.

The API and wire fields were checked against the actual PostgreSQL 18.7 source,
commit `f5c41f6681c910b3f69951bf6fb97c6d74605d25`, from the checksum-verified retained
archive. `reports/decimal-wire-source-review.json` records the source hash and
scope. This does not certify other PostgreSQL minors or turn generic PostgreSQL
binary types into a portable storage ABI. No encoding tag, envelope or physical
coefficient representation changes in this optimization.

`test/decimal_conversion.py` verifies 2,358 declared type combinations against
real heap tables: all 2,001 scales at precision 18, plus 21 scale/alignment
boundaries at each precision 1–17. Each has 16 values including signed precision
limits, zero, NULL, unit values, powers of ten and deterministic random values.
Every one of the 35,370 non-NULL results matches both PostgreSQL text and exact
binary output; every tested numeric block actually uses compact encoding.
The targeted report is `reports/decimal-conversion-target/decimal-conversion-test.json`.

Nineteen genuine compact anchors were separately produced by the preceding
`b22e95d` binary, SHA-256 `f9bece51ac4de6d6a857139378b1f140f556937151601f0c37fb2689bea90e59`.
The checked fixture `test/fixtures/legacy-compact-decimals.json` retains the
producer source/binary hashes, actual payloads and PostgreSQL text/wire outputs.
`test/compact_decimal_compatibility.py` changes only the envelope identity,
database encoding and checksum; all encoded column bytes remain intact. Cold
and warm reads of all five values in each old anchor pass against the new
decoder in `reports/compact-decimal-target/compact-decimal-compatibility-test.json`.

The same unchanged corpus/benchmark harness also ran against the preceding
binary in `reports/decimal-conversion-before`. See the [measured diagnostic
conditions](performance-baseline.md) for the six-scale timing comparison. These
tests prove this bounded conversion scope; wide precision, a direct vector feed,
complete Docker execution and the full map remain separate work.

The complete six-stage native profile in
`reports/full-native-binary-decimal/checkpoint.json` passes against extension
SHA-256 `ac8609005fdb485d3ad6aa0f8c2818030929f5ebd981a3993dc6f88ed3f826fd`.
It invokes the original decimal suite, exhaustive corpus and old compact fixture
acceptance, then reruns actual three-engine, ECPG/Flight and operations/client
stages with unchanged kernel and native-input hashes.
