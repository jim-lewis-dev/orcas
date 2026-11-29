# Echo examples

The authored event/resource examples under `problems/` and `psplib/`, plus the
camera mission draft, have Echo companions. The JSON originals remain available for comparison.
Comments in each Echo file explain the model's purpose; numeric IDs are
preserved so the two representations can be compared directly. Edit Echo
as the authoring source and compile working JSON under `build/`.

Start with the washer, then the camera mission. The camera mission combines
the main constraint families in a small model with a known optimum. The
replanning example demonstrates hints and committed starts.

```bash
make
bin/echo problems/washer_problem/problem_statement.echo -o build/washer.json
bin/orcas build/washer.json --backend cp_sat --log-search
.venv/bin/python sonar.py build/washer.json

bin/echo docs/drafts/camera_mission_example.echo -o build/camera.json
bin/orcas build/camera.json --backend cp_sat --threads 1
.venv/bin/python sonar.py build/camera.json
```

Replace the input/output paths to run any other example. `bin/echo --check
FILE.echo` checks the model without writing JSON. Echo leaves its source
untouched; ORCAS saves a solution into the compiled JSON.

| Echo file | What to learn |
|---|---|
| [Washer](../problems/washer_problem/problem_statement.echo) | Reserve and release a resource; consume dirty clothes; produce wet and dry clothes; value completed drying. |
| [POD](../problems/pod/problem_statement.echo) | Completion tokens implement a consumable A → B → celebration chain; a bounded counter limits another event. |
| [Synchronized finishes](../problems/batch_ends/problem_statement.echo) | Different-duration events finish together; counts and availability windows constrain the batches. |
| [Utility cap](../problems/utility_cap/problem_statement.echo) | Seven instantaneous starts are required, but utility 10 capped at 51 rewards only five starts: objective 50. |
| [Exact final level](../problems/final_resource_bounds/exact.echo) | Three instantaneous increments raise a resource from 2 to exactly 5. |
| [Final range](../problems/final_resource_bounds/min_max.echo) | A resource with no events remains at 2, satisfying a final range of 2–4. |
| [Currency conversions](../psplib/conversions/problem_statement.echo) | Zero-duration conversions can pass USD through euros into yen and buy a teddy bear at one boundary. |
| [Housebuilding](../psplib/housebuilding/problem_statement.echo) | Reusable resources, multiple prerequisites together, a forbidden inspection window, and a final one-time unlock. |
| [Capture data](../problems/capture_data/problem_statement.echo) | A longer satellite scenario combines charging, aiming, cooling, storage, downlink windows, synchronized finishes, and immediate follow-on actions. |
| [Satellite Imaging and Downlink](../problems/satellite_imaging/README.md) | Inspect three imaging cycles and 67 downlinks in Sonar. Work out the best possible score from capture time and available data. |
| [Camera mission](drafts/camera_mission_example.echo) | A compact example of resource effects, capped utility, individual/set counts, forbidden intervals, both precedence modes, start/end batches, sequences, and all final-level forms. Its optimum is 26. |
| [Replanning](../problems/replanning/problem_statement.echo) | Improve an embedded solution, or require an event start in the model. The same starting schedule yields optimum 14 as guidance and 4 when its start is mandatory. |

Housebuilding and currency conversions are original ORCAS examples.

The camera optimum is easy to audit: at most two captures earn 20 total,
and two downlinks add 6. A schedule attaining 26 is prepare/cool/authorize
at 0; capture at 2; prepare/cool/downlink at 3; capture at 5; downlink at 6.
It uses 14 battery units. Other equally good schedules can exist.

## Reuse a solution or require a start

The replanning model has one shared resource, a three-tick routine-check event
worth 4, and a two-tick priority event worth 10. Both fit in five ticks if arranged
well. A schedule placing the routine check at time 1 earns 4 and leaves only a
single free tick at each end.

This example adds that starting schedule to the problem JSON itself. Only its
event timeline is needed; ORCAS recomputes its score and resource levels.

```bash
bin/echo problems/replanning/problem_statement.echo -o build/replan.json
python3 - <<'PY'
import json
from pathlib import Path

path = Path("build/replan.json")
problem = json.loads(path.read_text())
problem["solution"] = {"event_timeline": {
    "simulation_duration": 5,
    "starts": [[], [1], [], [], [], []]
}}
path.write_text(json.dumps(problem, indent=2) + "\n")
PY
bin/orcas build/replan.json --threads 1
# Optimal 14: the suggested start can move so both events fit.
```

Run the same command on the resulting JSON to reuse its new solution. Remove
the `solution` member, or compile the Echo model again, to start from scratch.
There is no separate hint file or hint switch. This starts a new search using
the saved schedule; it does not resume the previous search's internal state.

To make the time-1 start mandatory, express it as a requirement instead:

```bash
cat problems/replanning/problem_statement.echo > build/committed.echo
printf '\nlock "Routine check" at 1\n' >> build/committed.echo
bin/echo build/committed.echo -o build/committed.json
bin/orcas build/committed.json --threads 1
# Optimal 4: the routine check must start at 1.
```

That declaration becomes `event_start_locks` in JSON. It remains a model
constraint on subsequent solves and requires the listed start; other starts
remain available unless another requirement excludes them. Merely including
a previous `solution` never makes its starts mandatory.

## Generated problems

WAYFINDER, maze, and Roomba JSON files describe generator parameters rather
than ORCAS models. The [furnished-room example](../problems/roomba/README.md)
asks a robot to cover all 32 accessible cells in a 6x6 room, avoid furniture,
and return to its dock using the fewest moves. Its pictured route is proved
optimal at 34 moves. Generate the scheduling model first, then convert it:

```bash
mkdir -p build
bin/wayfinder problems/roomba/coverage_furniture.json > build/coverage.json
bin/echo --from-json build/coverage.json -o build/coverage.echo
bin/echo build/coverage.echo -o build/coverage_model.json
bin/orcas build/coverage_model.json --backend cp_sat --threads 8 --seed 1 --time-limit 10
.venv/bin/python problems/maze/maze_viewer.py build/coverage_model.json --grid
```

This supports generated problems without checking in thousands of repeated
event declarations. The Echo conversion is optional: ORCAS also solves the
generated JSON directly. A short solve may find a route without proving it
optimal; see the walkthrough for the measured results and remote command.
Existing solved JSON also converts with `--from-json`;
the saved result is omitted from the authoring text.


The [language reference](echo_design.txt) documents the exact syntax and
semantics. Echo is an authoring format, so it preserves model meaning rather
than JSON key order, redundant defaults, comments from JSON, or saved results.
