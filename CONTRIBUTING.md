<!-- SPDX-License-Identifier: MIT -->
# Contributing to DUGRES

Read [feature coverage](docs/features.md), [architecture](docs/architecture.md)
and the [review work list](docs/review-worklist.md) before changing a kernel
boundary. Distinguish an acquired source, a linked component, a tested path and
a completed product requirement. Keep implementation, comments, messages and
documentation in English. Do not assign a product release number during this
integration phase.

Use a branch and keep changes focused enough to review. Explain the concrete
behavior, its correctness invariant and the validation actually run. Include
reproduction SQL for a database defect. Preserve failure evidence and describe
unrun checks explicitly. Use synthetic data in fixtures and remove credentials,
private account identifiers and application data from logs and artifacts.

The full implemented native profile is documented in
[full-regression.md](docs/full-regression.md). It requires actual PostgreSQL,
Arrow, Velox and the checked operational/client binaries. Run a fresh complete
profile whenever the extension or daemon changes; its checkpoint must match the
loaded artifacts and tested source inventory. A focused test is useful while
developing a fix, but does not replace that checkpoint. Build the complete image
and run its smoke checks separately when changing deployment behavior.

Preserve PostgreSQL visibility, tuple locks, index roots, transaction rollback
and recovery anchors when changing column storage. Test reentrant custom type
callbacks and key/cache invalidation when changing decoded value ownership.
SQL offload must preserve PostgreSQL types, NULLs, overflow, ordering and
collation, and must not return a partial aggregate after failure.

New dependencies need immutable source references, checked acquisition/build
evidence, notices and the existing strict license gates. A pin or package label
is not transitive license approval. Do not edit an allowlist to make a failing
audit appear successful. See [security reporting](SECURITY.md) for sensitive
defects and [release gates](docs/release-process.md) for publication requirements.
