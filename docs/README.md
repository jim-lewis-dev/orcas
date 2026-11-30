# ORCAS documentation

Start with the [project README](../README.md) to install ORCAS and solve a small
problem. The [examples](echo_examples.md) show what to try next.

![Optimal cleaning routes for an empty 6x6 room and a furnished room: 36 and 34 moves, each covering every floor cell and returning to the dock.](images/roomba_furniture.png)

[Clean a room and return to the dock](../problems/roomba/README.md).

| Guide | Contents |
|---|---|
| [Installation](install.md) | Local setup, optional remote support, and troubleshooting. |
| [Examples](echo_examples.md) | Runnable problems, useful results, and viewing instructions. |
| [Models and results](model_and_results.md) | Scheduling rules, backends, hints, uniqueness, and saved answers. |
| [Echo language](echo_design.txt) | Author readable event/resource models. |
| [Remote execution](remote_execution.md) | Discover workers, manage queues, watch progress, and retrieve answers. |
| [WAVE](wave_design.md) | Compare changes to a model and interpret their results. |
| [Wayfinder](WAYFINDER/Wayfinder%20README.txt) | Turn grid parameters into scheduling models. |

The usual workflow is **Echo -> ORCAS -> Sonar**: describe, solve, and view.
WAVE compares model variations; Wayfinder generates models for grid problems.

Keep authored models as source and generated or solved files under `build/`.
Local ORCAS saves into its input JSON. Echo, WAVE, and remote submission leave
their source inputs intact. Remote results default to the client's current
directory, or the path chosen with `-o`.

Implementation details: [remote execution design](remote_execution_plan.md)
and [interval test fixtures](../tests/AI/README.md).
