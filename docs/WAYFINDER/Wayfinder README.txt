WAYFINDER — grid parameters to an ORCAS model

Wayfinder generates the same resource/event model that ORCAS solves. It does
not run a solver. Each permitted move, including a self move, lasts one tick.
Cell occupancy is a resource; movement transfers occupancy between cells.

RUN FROM THE PROJECT ROOT

  make bin/wayfinder
  mkdir -p build/demo
  bin/wayfinder problems/wayfinder/demo_parameters.json > build/demo/grid.json
  bin/orcas build/demo/grid.json --time-limit 15 --threads 1
  .venv/bin/python problems/maze/maze_viewer.py build/demo/grid.json --rows 2 --cols 3

The supplied demo has optimal utility 120. Keep generated/solved files under
build/. Sonar can plot its timelines; the maze viewer shows the spatial route.

MINIMAL INPUT

  {
    "grid": {"rows": 2, "cols": 3},
    "cell_weight": [0, 1, 2, 10, 20, 30],
    "excluded_cells": [1],
    "simulation": {
      "simulation_duration": 5,
      "starting_cell_number": 0
    }
  }

Cells use zero-based row-major numbering: cell = row * cols + column.
The example's first row is 0, 1, 2 and its second row is 3, 4, 5.

FIELDS

Required:
  grid.rows, grid.cols                positive integer dimensions
  simulation.simulation_duration     positive integer horizon

Optional simulation fields:
  starting_cell_number                default 0
  ending_cell_number                  require final occupancy at this cell
  move_cost                           default 0, added to every action's utility
  enforce_one_move_per_timestep       default false

A negative move_cost penalizes actions. When mandatory movement is false,
ORCAS may leave time unused. A self move is still an action: it can earn a
cell reward and always incurs move_cost.

Optional top-level fields:
  cell_weight                        integer array, one reward per cell;
                                     omitted means all zero
  excluded_cells                     array of cell numbers unavailable throughout
  connected_cells.orthogonal         default true
  connected_cells.diagonal           default false
  connected_cells.allow_self         default true
  minimum_visits / maximum_visits     full arrays of per-cell count bounds
  minimum_entries / maximum_entries   full arrays of per-cell count bounds
  cell_constraints                   sparse array of per-cell overrides

All full arrays have rows * cols entries. Unknown fields and wrong types are
rejected. Excluded start/end cells are rejected. Do not assign count/reward
constraints to excluded cells; use sparse cell_constraints when needed.

COUNTS AND REWARDS

A visit is an action arriving at a cell, including a self move. An entry is
an arrival from another cell. Initial occupancy counts as neither. For example,
starting in cell 0 and staying twice gives two visits to 0 and zero entries.

A sparse constraint has cell_number and any of these fields:

  {
    "cell_number": 5,
    "min_stays": 1,
    "max_stays": 3,
    "min_entries": 1,
    "max_entries": 2,
    "min_total_utility": 30,
    "max_total_utility": 60
  }

Here min_stays/max_stays use the same visit definition as minimum_visits and
maximum_visits. They include entries; they do not count only self moves.
Sparse fields replace the corresponding full-array bound for that cell.
Counts and reward bounds are nonnegative integers.

Without a reward cap, every arrival earns its destination's cell_weight plus
move_cost. Reward bounds require a positive cell_weight. They apply to the
cell-weight portion, separately from move_cost. With weight 30 and maximum
60, at most two arrivals earn the cell reward; further arrivals remain
possible and receive only move_cost. Rewards are whole multiples of the
weight: a maximum of 65 still permits only 60, and a minimum of 31 requires
at least two rewarded arrivals.

A reward maximum does not restrict visits. Use max_stays or max_entries when
the number of arrivals itself must be limited.

MODELING BOUNDARIES

Exclusions are static. There is no parameter syntax for timed obstacles,
arbitrary cell connections, or multiple moving occupants. Generated IDs may
change when parameters or generation rules change; regenerate the model and
check any external references before reusing starts or constraints.

This is a reward-maximizing movement model. Positive cell rewards may favor
revisits; a required endpoint alone does not turn it into a shortest-path
objective. Set rewards, move_cost and the horizon to express the intended
trade-off. Large grids or long horizons can be expensive to optimize even
when generating the model is quick.
