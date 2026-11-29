# ORCAS documentation

Start with the [project README](../README.md) to install ORCAS, solve a small
problem, and view its schedule. These guides provide the details as needed.

![Optimal cleaning routes for an empty 6x6 room on the left and a furnished room on the right: 36 and 34 moves respectively, each covering every floor cell and returning to the dock.](images/roomba_furniture.png)

The empty room needs 36 moves; the furnished room needs 34 to cover its
32 accessible cells. Both are proved optimal.
[Generate, solve, and view the furnished-room example](../problems/roomba/README.md).

| Guide | Contents |
|---|---|
| [Installation](install.md) | One-command setup, dependencies, troubleshooting, updates, and source archives. |
| [Models and results](model_and_results.md) | Event/resource semantics, backends, validation, saved fields, hints, uniqueness, and examples. |
| [Echo language reference](echo_design.txt) | Every supported authoring statement and its scheduling semantics. |
| [Echo example catalog](echo_examples.md) | Runnable models and what each demonstrates. |
| [Furnished-room cleaning](../problems/roomba/README.md) | Cover every floor cell, avoid furniture, and return to the dock while minimizing movement. |
| [Remote execution](remote_execution.md) | Worker discovery, saved defaults, live queues, priorities, pause/resume, and retrieving answers. |
| [Remote execution design](remote_execution_plan.md) | Process ownership, result validation, queue rules, and acceptance checks. |
| [WAVE](wave_design.md) | Experiments, combinations, event alternatives, study fields, and result interpretation. |
| [Wayfinder](WAYFINDER/Wayfinder%20README.txt) | Grid parameters, counts, rewards, and model generation. |
| [Interval fixtures](../tests/AI/README.md) | Forbidden-run boundaries and expected outcomes. |

The main workflow is Echo -> model JSON -> ORCAS -> Sonar. WAVE accepts either
Echo or model JSON plus a study; it solves and compares the requested
alternatives. Wayfinder generates model JSON from grid parameters.

Keep authored models as source and generated or solved files under `build/`.
Local ORCAS saves into its input JSON; Echo, WAVE, and remote submission leave
their source inputs intact. Remote results default to the client's current
directory, or the path selected with `-o`.

`drafts/camera_mission_example.echo` is a runnable combined-constraint example.
Its neighboring commented JSON is an authoring draft, not accepted JSON input.
