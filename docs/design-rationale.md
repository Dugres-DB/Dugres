<!-- SPDX-License-Identifier: MIT -->
# Design rationale and public technical sources

Development record maintained December 7, 2026, America/Toronto. This document
explains the implemented design and cites its public technical background.
It does not claim novelty, establish publication of this local checkout, or
provide a patent freedom-to-operate opinion. [Feature coverage](features.md)
separates tested behavior from the remaining engineering map.

| Decision | Public source and publication date | DUGRES application and limits |
| --- | --- | --- |
| Retain PostgreSQL transaction visibility, tuple IDs and locks behind a TableAM | [PostgreSQL Table Access Method interface](https://www.postgresql.org/docs/18/tableam.html), PostgreSQL 18 living documentation, undated | Heap directory tuples retain native MVCC and WAL. Logical values are reconstructed from immutable payloads. Internal HOT/root-TID interfaces still require upgrade regression; this is not a new standalone transaction manager. |
| Store values by column, with narrowing, NULL maps and compression | Stonebraker et al., [C-Store: A Column-oriented DBMS](https://vldb.org/conf/2005/papers/p553-stonebraker.pdf), VLDB 2005 | The paper describes the established column-oriented storage approach and compressed representations. DUGRES has its own integrated payload envelope and recovery anchors. Encoded execution, join indexes, compaction and the complete physical layout remain unfinished. |
| Use vectorized execution for analytical operators | Boncz, Zukowski and Nes, [MonetDB/X100: Hyper-Pipelining Query Execution](https://www.cidrdb.org/cidr2005/papers/P19.pdf), CIDR 2005 | The publication motivates vectorized processing between tuple-at-a-time and full-column execution. DUGRES uses real Velox operators; its current PostgreSQL feed still materializes rows and per-value messages, so this citation does not establish the required direct-vector scan or speed target. |
| Reuse a real execution library behind the SQL frontend | Pedreira et al., [Velox: Meta's Unified Execution Engine](https://vldb.org/pvldb/vol15/p3372-pedreira.pdf), PVLDB 15(12), pages 3372–3384, 2022; DOI 10.14778/3554821.3554829 | PostgreSQL owns parsing/optimization and the adapter constructs tested Velox plans. The publication explicitly distinguishes Velox from a SQL frontend/global optimizer. DUGRES SQL translation, costing and supported types remain narrower than its standalone protocol operators. |
| Use explicit typed arrays and standard interchange components | [Apache Arrow columnar format](https://arrow.apache.org/docs/format/Columnar.html), living specification, undated | Source-built Arrow IPC, Parquet, Flight and Flight SQL have native acceptance. The format describes columnar buffers, NULLs and vector-friendly layouts; it does not supply transaction isolation. Current PG-to-daemon transport is not a zero-copy columnar feed. |
| Register recovery bytes atomically with visible directory tuples | [PostgreSQL WAL](https://www.postgresql.org/docs/18/wal.html) and [transaction isolation](https://www.postgresql.org/docs/18/transaction-iso.html), PostgreSQL 18 living documentation, undated | Full encoded anchors are normal WAL-logged heap/TOAST data in the same transaction. This uses PostgreSQL durability mechanisms and has native recovery tests. It does not implement the map's custom WAL resource manager, retention GC, selected PITR or HA acceptance. |
| Keep decoding memory bounded and ownership explicit across callbacks | PostgreSQL 18 memory-context and executor source, exact source archive/checksum in versions.lock; source documentation is undated | The byte-bounded LRU detaches an active entry during reentrant type/domain callbacks and checks key/cache generations before retaining it again. This is an ownership invariant, not a claim that the current eager decoder or per-row contexts meet the performance target. |
| Preserve PostgreSQL decimal/type semantics while choosing a narrow physical representation | [PostgreSQL numeric types](https://www.postgresql.org/docs/18/datatype-numeric.html), PostgreSQL 18 living documentation, undated; column representation background in C-Store, 2005 | Precision 1–18 coefficients have tested exact round trips over the supported scales. Wide, unconstrained, special and domain values retain binary I/O. Arithmetic conversion cost, broader differential acceptance and physical 128-bit coefficients remain separate work. |
| Authenticate immutable payloads and identity metadata | Dworkin, [NIST SP 800-38D: Recommendation for Block Cipher Modes of Operation: GCM and GMAC](https://csrc.nist.gov/pubs/sp/800/38/d/final), November 2007 | Actual AES-256-GCM storage uses random 96-bit nonces and authenticated envelope metadata. A key ring, global invocation/key-lifetime enforcement and online rotation are missing. These engineering gaps are not cleared by citing the standard. The official pages returned HTTP 403 in this runner; retrieval failures are retained with the fetched-source record. |
| Consider per-segment key derivation for the unfinished rotation design | Krawczyk and Eronen, [RFC 5869: HMAC-based Extract-and-Expand Key Derivation Function](https://www.rfc-editor.org/rfc/rfc5869.txt), May 2010 | HKDF is public background for the proposed derivation approach. It is not implemented by the current single-key codec. Nonce uniqueness, key versions, rewrite atomicity and concurrent-read acceptance must be designed and tested together. |

The C-Store, X100 and Velox papers, the Arrow specification and RFC 5869 were
retrieved for this record; URLs, successful content hashes and failed official
GCM fetches are in `reports/design-sources.json`. Papers are cited rather than
bundled into the source package. Their license terms are distinct from the
licenses of the software implementations. Living documentation has no asserted
publication date here; an exact source pin or retrieval date is not substituted
for an original publication date.

The custom envelope, PG/engine boundary, immutable anchor policy and current
acceptance decisions are engineering choices recorded in the actual source and
tests. Citing earlier work does not prove that every combination is free of
patent claims. Professional legal review remains a separate commercialization
gate. No patent-license change, legal clearance or defensive-publication status
is asserted by this document.
