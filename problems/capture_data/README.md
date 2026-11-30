# A Longer Satellite Schedule

Plan observations and downlinks across 500 ticks while managing battery,
processing, storage and reaction-wheel momentum. Charging, pointing, cooling
and transmission compete for time and resources. This is an optional larger
model after the [compact camera mission](../camera_mission/README.md).

![An optimal satellite schedule: four observations and four downlinks across 500 ticks, earning utility 400.](../../docs/images/large_satellite_schedule.png)

Four observations, four downlinks, **optimal utility 400**. Pointing and cooling
finish together before each capture; processing and storage prepare the data for
transmission. Charging and reaction-wheel desaturation keep the mission within
its resource limits. The last downlink finishes at tick 500.

The solver proved an optimal utility of **400**, with a matching upper bound
of **400**. The [saved result](optimal_result.json) includes the complete schedule
and resource timelines.

## View the result

Open the pictured schedule immediately, without running a solve:

```bash
.venv/bin/python sonar.py problems/capture_data/optimal_result.json --events
```

Omit `--events` to inspect resource levels and accumulated utility too.

## Run it

From the repository root, with remote defaults configured:

```bash
orcas-remote run problems/capture_data/problem_statement.echo --time-limit 600 \
  -o build/large_satellite.json
.venv/bin/python sonar.py build/large_satellite.json --events
```

For a local run:

```bash
bin/echo problems/capture_data/problem_statement.echo -o build/large_satellite.json
bin/orcas build/large_satellite.json --time-limit 600
```

The time limit stops the solve gracefully and saves the best validated schedule
found. Omit `--time-limit 600` to run without a time limit.
