# Examples

Start with the washer, then try the camera mission. Each example has a concrete
goal and shows a different use of the same event/resource model.

| Example | Goal and useful result |
|---|---|
| [Wash and dry clothes](../problems/washer_problem/problem_statement.echo) | Share one washer and one dryer while moving clothes between stages. Two dried loads earn the optimum **200**. |
| [Camera mission](../problems/camera_mission/README.md) | Fit captures and downlinks into a small battery budget. Two different optimal schedules earn **26**; WAVE shows what changes when the battery starts lower. |
| [Build a house](../psplib/housebuilding/problem_statement.echo) | Share crews and equipment, complete prerequisites, and reach the inspection milestone. The optimum is **619**. |
| [Currency conversions](../psplib/conversions/problem_statement.echo) | Earn money, exchange currencies, and buy teddy bears. Instantaneous conversions can happen at one time boundary; two bears earn **26**. |
| [Satellite imaging and downlink](../problems/satellite_imaging/README.md) | Coordinate captures, processing, and transmission within power and payload limits. The pictured schedule earns **1678**, with a short proof of why no better schedule exists. |
| [Find a route through a maze](../problems/maze/README.md) | Generate one repeatable 11x11 maze and reach its goal in **20 moves**. The optimum is **100**. |
| [Clean a room and return to the dock](../problems/roomba/README.md) | Cover every floor cell with minimal movement. The empty room needs **36 moves**; furniture leaves 32 floor cells and a shortest closed route of **34 moves**. |

Housebuilding and currency conversions are original ORCAS examples. A time-limited
run may find a feasible schedule before it proves the optimum. The walkthroughs
distinguish measured results from guarantees.

## Run an Echo example

From the repository root after [installation](install.md):

```bash
mkdir -p build
bin/echo problems/washer_problem/problem_statement.echo -o build/washer.json
bin/orcas build/washer.json
.venv/bin/python sonar.py build/washer.json
```

Use another model's Echo path to run that example. Echo leaves the authored
source unchanged; ORCAS saves its answer into the compiled JSON. The JSON models
alongside the Echo sources are equivalent inputs, but copy them into `build/`
before a local solve to keep the authored files unchanged.

With [remote defaults configured](remote_execution.md), submit Echo directly:

```bash
orcas-remote run problems/washer_problem/problem_statement.echo -o build/washer_remote.json
.venv/bin/python sonar.py build/washer_remote.json
```

The maze and room examples first generate a scheduling model from grid
parameters. Their walkthroughs include generation, solving, and route viewing.

Small models for individual language features remain available in the
[model reference](model_and_results.md#reference-models). They explain details
such as synchronized finishes, final resource bounds, and required starts.

## A longer satellite schedule

![A feasible satellite schedule with four downlinks over 500 ticks.](images/large_satellite_schedule.png)

The pictured archived schedule earns **400**, revalidated by ORCAS against the
current model; it is feasible, without a solver proof of optimality. A separate
remote run reached **300** with upper bound **400** after about 452 active seconds.
The [larger satellite walkthrough](../problems/capture_data/README.md) provides
the unchanged model and commands. This optional example adds observation windows,
charging, storage and reaction-wheel management; it can take longer to solve.

The [Echo language reference](echo_design.txt) documents the authoring syntax.
