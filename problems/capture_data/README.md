# A Longer Satellite Schedule

Plan observations and downlinks across 500 ticks while managing battery,
processing, storage and reaction-wheel momentum. Charging, pointing, cooling
and transmission compete for time and resources. This is an optional larger
model after the [compact camera mission](../camera_mission/README.md).

![A feasible satellite schedule with four downlinks across 500 ticks.](../../docs/images/large_satellite_schedule.png)

The pictured archived schedule earns **400** from four downlinks. ORCAS has
revalidated it against the current model; it is a feasible schedule, not a solver
proof of optimality or a claim that a fresh search finds it quickly.
A separate remote run reached **300**, with upper bound **400**, after about
452 active seconds. Results and bounds vary with the run.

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

The budget stops gracefully with the best validated answer found. A short run
can end before finding a useful schedule; this model is included for exploration,
not as the installation demonstration. The authored observation and downlink
windows are unchanged.
