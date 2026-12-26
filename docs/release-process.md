<!-- SPDX-License-Identifier: MIT -->
# Product release gates

DUGRES remains an unreleased integration. Future product releases will use
semantic versioning: a major number for incompatible supported contracts, a
minor number for compatible features, and a patch number for compatible fixes.
This policy assigns no initial version, tag or release date. Internal schema
and wire identifiers remain independent of the product release number.

Before assigning a release, maintainers must establish the following evidence:

1. Reconcile every required engineering-map feature and review acceptance item
   with actual behavior. Do not silently drop a component or convert missing
   functionality into a passing scope statement.
2. Pass the complete native profile against exact committed source and binary
   inputs, preserve its failures and logs, and rerun it after relevant changes.
3. Pass workload/performance, bounded-storage, crash, chosen PITR, replication,
   HA and other required campaigns in their documented environments. Native
   microbenchmarks do not substitute for the complete matrix.
4. Build and test the complete runtime image, including bootstrap, authentication,
   process recovery, operational services and clients. Record its digest and
   match packaged reports to the actual image artifacts.
5. Pass fresh source inventory, independent license scanning, transitive/runtime
   license policy, notices and SBOM gates without weakening the agreed policy.
6. Review user instructions, limitations, backup/restore and upgrade procedures.
   Confirm an operational private security contact and the intended maintenance
   policy. Professional legal clearance is a separate requirement when applicable.

After the gates pass, prepare a reviewable release manifest with the commit,
image digest, archive checksums, complete evidence links, SBOM/notices and
supported configuration. Assign the semantic version and publish only through
the explicitly authorized repository and registry. Verify anonymous downloads
and the documented pull/run instructions before reporting publication success.
A local tag or ZIP does not establish public availability or search indexing.

Preserve the previous verified artifact and a tested restore procedure. A data
or storage-format change requires an explicit compatibility/migration plan;
replacing an image is not a database upgrade strategy. Publish known limitations
with the artifact and do not infer production certification from test counts.
