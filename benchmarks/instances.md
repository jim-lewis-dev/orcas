# Cooperative benchmark instances

| Family | Screen | Held-out confirmation | What changes across families |
|---|---|---|---|
| Production | Original 18-order shop | Changed staffing, durations and order values | Optional selection and profit under deadlines |
| PSPLIB | J30, parameter set 13, instance 1 | J30, parameter set 13, instance 5 | Mandatory operations sharing four renewable capacities |
| Job shop | Compact projection of Taillard ta01 | Same projection of ta02 | Mandatory operations visiting unary machines in different orders |

All six inputs run offline without supplied schedules. The two makespan families score **minus the last finishing time**. A score of −60 beats −63 by three ticks. Every saved benchmark answer for these families can be independently checked against precedence, resource capacity and the actual finishing time. Production keeps its original profit objective.

**PSPLIB.** Both projects retain every positive-duration activity, resource requirement, capacity and precedence edge between real activities. The dummy source and sink have zero duration and zero demand. PSPLIB's published optimal makespans are 58 and 67 respectively. These instances came from the same PSPLIB parameter set to test within-family transfer. [J30 data](https://www.om-db.wi.tum.de/psplib/download_dataset.php?set=j30&mode=sm&format=zip) · [published optimum table](https://www.om-db.wi.tum.de/psplib/download_solution.php?set=j30&mode=sm&type=opt)

**Job shop.** For each published 15×15 instance, keep the first ten jobs. Within each job keep machines 1 through 6 in their original relative order and round each processing time up to the nearest ten-unit block. The resulting instances have 60 operations each. Separate interval models proved makespans **69** and **66** for these projections. The original 225-operation instances have their own distinct makespans. The smaller inputs keep ORCAS's time-indexed model within reach of a short screening budget. [Taillard's 15×15 input](https://mistic.iict-heig-vd.ch/taillard/problemes.dir/ordonnancement.dir/jobshop.dir/tai15_15.txt) · [author's bounds table](https://mistic.iict-heig-vd.ch/taillard/problemes.dir/ordonnancement.dir/jobshop.dir/best_lb_up.txt)

**Translation.** Each activity runs once. A predecessor must finish before its successor starts. A renewable resource is borrowed at the start of an activity and returned at its end. A deterministic feasible schedule supplies a safe horizon. Its starts never enter the trial input. The analytic lower bound uses the longest precedence chain and total demand per resource. This bound defines the first tick considered for the completion event.

Exactly one completion event is required. For it to end at tick *t*, all terminal activities must have finished by *t*, and at least one must be occupying its final tick immediately beforehand. This makes *t* the actual makespan, even for an intermediate feasible solution. Reference optima and milestones live in the trial manifest and are used only for measurement and validation.

**Auditing the data.** The repository stores the selected numerical rows and digests of the original files. With the original J30 archive and Taillard text file, compare the shipped fixtures against both upstream sources from the repository root.

```bash
python3 -m benchmarks.reference_schedule sources j30.sm.zip tai15_15.txt
```

To reproduce all four makespan reference proofs with the independent interval formulation, use an optional Python environment with `ortools==9.15.6755` installed. The normal ORCAS benchmark does not import this package.

```bash
python3 -m benchmarks.reference_schedule prove \
  psplib_j3013_1 psplib_j3013_5 ta01_compact ta02_compact
```
