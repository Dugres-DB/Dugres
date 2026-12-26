<!-- SPDX-License-Identifier: MIT -->
# Security reporting

DUGRES is a development integration. No production-supported release or security
maintenance window is established. The [feature table](docs/features.md)
identifies tested security boundaries and incomplete deployment requirements.

Do not post passwords, private keys, application data, private account details
or an exploit containing those values in a public issue. If the repository's
Security tab offers **Report a vulnerability**, use that private reporting flow.
If it is unavailable, open an issue asking for a private reporting channel
without disclosing the vulnerability or sensitive evidence. A dedicated private
contact and response schedule have not yet been established; this document
does not claim they exist.

A useful private report contains the source commit and component versions,
affected configuration, a synthetic reproduction, expected/observed behavior
and the impact. Reduce logs to the necessary evidence and redact credentials.
Retain encryption keys privately when diagnosing encrypted storage; never attach
them to a source package or public report.

Maintainers should acknowledge through the verified private channel, reproduce
the issue, prepare a fix and regression, and agree on disclosure timing with
the reporter. Verify the matching native and image evidence before describing
a release as fixed. Source-license approval and security acceptance are separate
gates. Do not announce unverified production support or a response SLA.
