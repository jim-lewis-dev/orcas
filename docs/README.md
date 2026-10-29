# ORCAS documentation

Start with the [project README](../README.md) for installation, solving,
validation, results, hints, locks, uniqueness, and the event/resource model.

| Guide | Contents |
|---|---|
| [Installation](install.md) | One-command setup, pinned dependencies, build options and troubleshooting |
| [Remote execution](remote_execution.md) | Agent Messenger setup, job names, priorities, pause/resume, progress, reattachment and primary/final results |
| [Remote execution plan](remote_execution_plan.md) | Implemented workflow and deferred resource budgets and improving-candidate snapshots |
| [Echo language reference](echo_design.txt) | Every supported authoring statement and its scheduling semantics |
| [Echo example catalog](echo_examples.md) | Runnable examples and what each demonstrates |
| [WAVE guide](wave_design.md) | Independent experiments, combinations, event alternatives, study fields and result interpretation |
| [Wayfinder reference](WAYFINDER/Wayfinder%20README.txt) | Grid parameters, counts, rewards and model generation |
| [Interval fixtures](../tests/AI/README.md) | Focused examples of forbidden-run boundaries and expected outcomes |

The main workflow is Echo → model JSON → ORCAS → Sonar. WAVE accepts either
Echo or model JSON plus a separate study; it solves and compares the requested
alternatives. Wayfinder generates model JSON from grid parameters.

Keep authored models as source and generated or solved files under `build/`.
ORCAS saves into its input JSON; Echo and WAVE leave their source inputs intact.

`drafts/camera_mission_example.echo` is a runnable combined-constraint example.
Its neighboring commented JSON is an authoring draft, not accepted JSON input.
The research papers under `references/` and POD design notes under `POD/` are
background material; the guides above describe the implemented interfaces.
