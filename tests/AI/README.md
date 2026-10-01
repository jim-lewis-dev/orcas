# Forbidden-run interval fixtures

These are focused model inputs, not an automated test suite. Intervals are
half-open `[start, end)`; an event's entire running interval must avoid them.

| Fixture | Purpose | Expected outcome | Verification |
|---|---|---|---|
| `test00` | Windows with reusable and consumable resources | Optimal utility **190** | Pass |
| `test01` | An event starts outside a forbidden window but would overlap it | Optimal utility **80** | Pass |
| `test02` | An event fits exactly between forbidden windows | Optimal utility **100** | Pass |
| `test03` | Duplicate and overlapping forbidden windows | Optimal utility **50** | Pass |
| `test04` | Reversed interval `[5,2]` | Reject input, exit **1** | Pass: invalid interval rejected |
| `test05` | Restriction names nonexistent event **999** | Reject input, exit **1** | Pass: unknown event rejected by the parser |

The four valid-input optima were confirmed with CP-SAT and independent exhaustive
schedule enumeration. The parser rejects both negative fixtures. `test05` guards
against silently ignoring a restriction whose event ID is wrong.

Run from the repository root after building. Use copies because ORCAS writes its
solution into the input file:

```bash
case_dir=$(mktemp -d)
cp -R tests/AI/test* "$case_dir/"
for case_number in 00 01 02 03 04 05; do
    bin/orcas "$case_dir/test$case_number/problem_statement.json" --threads 1 --time-limit 10
    printf 'test%s exit=%s\n' "$case_number" "$?"
done
```

Compare `Optimal`, `Objective`, and the printed exit status with the table. Do not
require an exact schedule: different schedules can have the same optimal utility.
