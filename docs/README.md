# ORCAS documentation

Start with the [project README](../README.md) to install ORCAS, solve a small
problem, and view its schedule. These guides provide the details as needed.

| Guide | Contents |
|---|---|
| [Installation](install.md) | One-command setup, dependencies, troubleshooting, updates, and source archives. |
| [Models and results](model_and_results.md) | Event/resource semantics, backends, validation, saved fields, hints, uniqueness, and examples. |
| [Echo language reference](echo_design.txt) | Every supported authoring statement and its scheduling semantics. |
| [Echo example catalog](echo_examples.md) | Runnable models and what each demonstrates. |
| [Remote execution](remote_execution.md) | Agent Messenger setup, job names, priorities, pause/resume, reattachment, and automatic delivery. |
| [Remote execution plan](remote_execution_plan.md) | Implemented workflow and deliberately deferred work. |
| [WAVE](wave_design.md) | Experiments, combinations, event alternatives, study fields, and result interpretation. |
| [Wayfinder](WAYFINDER/Wayfinder%20README.txt) | Grid parameters, counts, rewards, and model generation. |
| [Interval fixtures](../tests/AI/README.md) | Forbidden-run boundaries and expected outcomes. |

The main workflow is Echo -> model JSON -> ORCAS -> Sonar. WAVE accepts either
Echo or model JSON plus a study; it solves and compares the requested
alternatives. Wayfinder generates model JSON from grid parameters.

Keep authored models as source and generated or solved files under `build/`.
ORCAS saves into its input JSON; Echo and WAVE leave their source inputs intact.

`drafts/camera_mission_example.echo` is a runnable combined-constraint example.
Its neighboring commented JSON is an authoring draft, not accepted JSON input.
The research papers under `references/` and POD design notes under `POD/` are
background material; the guides above describe the implemented interfaces.
