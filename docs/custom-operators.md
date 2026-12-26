<!-- SPDX-License-Identifier: MIT -->
# Builtin operator identity and custom SQL operators

A SQL operator's spelling does not determine its implementation. PostgreSQL
allows a schema-qualified operator named `=` to call the builtin less-than
function, or a custom `<` to implement greater-than. Such operators must retain
their declared PostgreSQL semantics even when `dugres.enabled=on`.

The automatic integer comparison translator now requires the operator itself
to belong to `pg_catalog`, in addition to its existing builtin function,
immutability and supported input-type checks. Custom operators keep the native
PostgreSQL plan, including those whose implementation is a builtin function.
This conservative boundary preserves normal SQL without treating a name as a
proof that an operator can be translated.

## Reproduced defect and focused acceptance

The preceding `3f71ad5a` candidate accepted a custom operator based on its name
and underlying function namespace. Native source filtering evaluated the custom
function correctly, but the engine recheck evaluated the operator's spelling.
A custom `=` backed by `pg_catalog.int4lt` produced two native rows with SUM=3;
the engine recheck discarded them and returned COUNT=0. The same error affected
heap and column input, so this was a planner translation defect rather than a
column storage codec problem.

`reports/custom-operator-collision/custom-operator-collision.json` retains the
real PostgreSQL/Velox reproduction, including inverse and cross-width integer
operators, an ordinary SELECT role, ACL rejection and RLS controls. The external
pre-fix regression is retained as failed evidence. These reports do not become
current passing acceptance after the implementation changes.

`test/custom_operator_acceptance.py` compares heap and colstore results with
offload disabled and enabled. It requires custom `=`/`<` implementations and a
cross-width bigint/integer comparison to keep native plans and exact results.
An ordinary reader must see those same semantics, a role without SELECT must
receive SQLSTATE 42501, and RLS must preserve its visible subset. An unsupported
custom operator spelling also stays native. A real builtin comparison must
still execute in Velox, preventing a test from passing by disabling all offload.

The fixture requires an OS-owned disposable cluster, owns uniquely named objects,
and records the loaded extension, planner and harness hashes plus actual plans.
It does not certify all possible custom operators, type families or planner
extensions. The [catalog-driven aggregate suite](sql-aggregate-compatibility.md)
tests a separate scope; its 161 builtin signatures did not cover this custom
operator collision.
