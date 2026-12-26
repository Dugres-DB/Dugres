#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Compare actual DUGRES backend aggregates against PostgreSQL aggregates."""
import random
import subprocess


def main():
    rng = random.Random(492713)
    arrays = [[], [None], [0], [-1, 0, 1], [-(2**63)], [2**63 - 1],
              [2**63 - 1, 1, -1], [-(2**63), -1, 1]]
    arrays.extend(
        [None if rng.randrange(5) == 0 else rng.randint(-10**9, 10**9)
         for _ in range(rng.randrange(0, 2000))]
        for _ in range(80)
    )
    statements = []
    for values in arrays:
        array = "ARRAY[" + ",".join("NULL" if v is None else str(v) for v in values) + "]::bigint[]"
        statements.append(
            "SELECT (dugres_sum(a) IS NOT DISTINCT FROM (SELECT sum(v)::bigint FROM unnest(a) v)) "
            "AND dugres_count(a) = (SELECT count(v) FROM unnest(a) v) "
            f"FROM (SELECT {array} a) t;"
        )
    result = subprocess.run(
        ["psql", "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
        input="\n".join(statements), text=True, capture_output=True, check=True,
    )
    answers = result.stdout.splitlines()
    if len(answers) != len(arrays) or any(answer != "t" for answer in answers):
        raise SystemExit("Aggregate differential comparison failed")
    print(f"PASS: {len(arrays)} arrays matched PostgreSQL SUM and COUNT, including NULL and int64 boundaries")


if __name__ == "__main__":
    main()
