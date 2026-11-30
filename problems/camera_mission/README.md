# Camera Mission Planning

Capture and transmit as many valuable images as possible in ten ticks while
keeping six battery units in reserve. Camera preparation and cooling must start
together, each capture follows preparation immediately, and every captured image
must be downlinked before the mission ends.

Each complete cycle costs seven battery units and earns 13 points. Starting
with 20 units allows two cycles: **optimal utility 26**. Different schedules
achieve that same score; Sonar can display two of them in aligned panels.

![Sonar compares two optimal camera mission schedules, each earning utility 26.](../../docs/images/camera_schedule.png)

## Run and view

From the repository root after installation:

```bash
bin/echo problems/camera_mission/problem_statement.echo -o build/camera.json
bin/orcas build/camera.json --uniqueness
.venv/bin/python sonar.py build/camera.json
```

Expected result: `optimal` utility **26**, uniqueness `multiple`. The
[Echo model](problem_statement.echo) and [JSON model](problem_statement.json)
describe the same requirements; generated answers belong under `build/`.

With remote support and a default worker configured:

```bash
orcas-remote run problems/camera_mission/problem_statement.echo --uniqueness -o build/camera_remote.json
.venv/bin/python sonar.py build/camera_remote.json
```

## What if the battery starts lower?

WAVE solves the original model and a copy starting with 13 battery units.
The six-unit reserve and all other requirements stay the same.

```bash
.venv/bin/python wave.py problems/camera_mission/problem_statement.echo \
  problems/camera_mission/battery_study.json -o build/camera_battery.json
```

| Starting battery | Complete image/downlink cycles | Optimal utility | Final battery |
|---:|---:|---:|---:|
| 20 | 2 | 26 | 6 |
| 13 | 1 | 13 | 6 |

Seven fewer starting units cost one complete image cycle, with the same final
reserve requirement in both cases.
See the [WAVE guide](../../docs/wave_design.md) for other experiments.
