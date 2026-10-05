# Echo examples

Every distinct, valid example under `problems/` and `psplib/`, plus the camera
mission draft, has an Echo companion. The JSON originals remain available for comparison.
Comments in each Echo file explain the model's purpose; numeric IDs are
preserved so the two representations can be compared directly. Edit Echo
as the authoring source and compile working JSON under `build/`.

Start with the washer, then the camera mission. The camera mission combines
every current constraint family in a small model with a known optimum.

```bash
make
bin/echo problems/washer_problem/problem_statement.echo -o build/washer.json
bin/orcas build/washer.json --backend cp_sat --log-search
python3 sonar.py build/washer.json

bin/echo docs/drafts/camera_mission_example.echo -o build/camera.json
bin/orcas build/camera.json --backend cp_sat --threads 1
python3 sonar.py build/camera.json
```

Replace the input/output paths to run any other example. `bin/echo --check
FILE.echo` checks the model without writing JSON. Echo leaves its source
untouched; ORCAS saves a solution into the compiled JSON.

| Echo file | What to learn |
|---|---|
| [Washer](../problems/washer_problem/problem_statement.echo) | Reserve and release a machine; consume dirty clothes; produce wet and dry clothes; value completed drying. |
| [Two washers](../problems/2_washer_problem/problem_statement.echo) | Separate event IDs permit simultaneous instances while shared machine resources limit their combined capacity. |
| [Washer with downtime](../problems/washer_problem_forbidden/problem_statement.echo) | Forbidden intervals exclude any overlapping run, not just starts inside the window. |
| [Precedence](../problems/precedence/problem_statement.echo) | A one-time prerequisite unlocks drying nine time units after a washing start. |
| [POD](../problems/pod/problem_statement.echo) | Completion tokens implement a consumable A → B → celebration chain; a bounded counter limits another event. |
| [Synchronized finishes](../problems/batch_ends/problem_statement.echo) | Different-duration events finish together; counts and availability windows constrain the batches. |
| [Utility cap](../problems/utility_cap/problem_statement.echo) | Seven instantaneous starts are required, but utility 10 capped at 51 rewards only five starts: objective 50. |
| [Exact final level](../problems/final_resource_bounds/exact.echo) | Three instantaneous increments raise a resource from 2 to exactly 5. |
| [Final range](../problems/final_resource_bounds/min_max.echo) | A resource with no events remains at 2, satisfying a final range of 2–4. |
| [Currency conversions](../psplib/conversions/problem_statement.echo) | Zero-duration conversions can pass USD through euros into yen and buy a teddy bear at one boundary. |
| [Housebuilding](../psplib/housebuilding/problem_statement.echo) | Reusable crews and machines, multiple prerequisites together, a forbidden inspection window, and a final one-time unlock. |
| [Capture data](../problems/capture_data/problem_statement.echo) | A longer satellite scenario combines charging, aiming, cooling, storage, downlink windows, synchronized finishes, and immediate follow-on actions. |
| [Camera mission](drafts/camera_mission_example.echo) | A compact example of resource effects, capped utility, individual/set counts, forbidden intervals, both precedence modes, start/end batches, sequences, and all final-level forms. Its optimum is 26. |

The camera optimum is easy to audit: at most two captures earn 20 total,
and two downlinks add 6. A schedule attaining 26 is prepare/cool/authorize
at 0; capture at 2; prepare/cool/downlink at 3; capture at 5; downlink at 6.
It uses 14 battery units. Other equally good schedules can exist.

## Generated problems and duplicate fixtures

WAYFINDER, maze, and Roomba JSON files describe generator parameters rather
than ORCAS models. Generate the scheduling model first, then convert it:

```bash
bin/wayfinder problems/roomba/coverage_open_floor.json > build/coverage.json
bin/echo --from-json build/coverage.json -o build/coverage.echo
bin/echo build/coverage.echo -o build/coverage_model.json
bin/orcas build/coverage_model.json --backend cp_sat --time-limit 60
```

This supports generated problems without checking in thousands of repeated
event declarations. Existing solved JSON also converts with `--from-json`;
the saved result is omitted from the authoring text.

`problems/ai/problem_statement.json`, `test01.json`, and `test02.json` repeat
the utility-cap and two final-level examples. The misleadingly named
`psplib/event_batch_starts/problem_statement.json` repeats the synchronized
finish example. They do not need duplicate Echo companions.

`problems/orbital_demo/initial_conditions.json` is an unfinished older model:
its resource-effect vectors have `duration` entries instead of the required
`duration + 1`. Echo rejects it until the intended boundary effects are
specified. Its separate timeline JSON files and the capture-data solver
output files are results, not additional model examples.

The [language reference](echo_design.txt) documents the exact syntax and
semantics. Echo is an authoring format, so it preserves model meaning rather
than JSON key order, redundant defaults, comments from JSON, or saved results.
