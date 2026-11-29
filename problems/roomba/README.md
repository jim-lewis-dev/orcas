# Clean a furnished room and return to the dock

A robot vacuum starts at its charging dock in the lower-left corner of a
6x6 room. A couch occupies three cells and a coffee table occupies one.
Visit all 32 accessible floor cells, avoid the furniture, and finish at the
dock. Among routes that satisfy those requirements, minimize total movement.

![Two grid routes: the empty room on the left covers 36 cells in 36 moves; the furnished room on the right covers 32 cells in 34 moves. Both return to the dock.](../../docs/images/roomba_furniture.png)

Both pictured routes are actual ORCAS results, proved optimal. The empty
room on the left has 36 floor cells and takes 36 moves. The furnished room
on the right has 32 accessible cells and takes **34 moves**, with full
coverage and a return to the dock. Revisiting a cell is allowed. The
furnished layout requires some repeated visits even in a shortest closed route.

## What the model says

The [room parameters](coverage_furniture.json) specify a 40-tick horizon.
Each move takes one tick and goes to an orthogonally adjacent floor cell;
diagonal moves and furniture cells are unavailable. Waiting is allowed and
does not count as movement.

Wayfinder generates an ordinary ORCAS event/resource model. A resource
represents occupancy of each floor cell, and a move transfers occupancy from
one cell to its neighbor. Each floor cell requires at least one entry from
another cell, including the dock on return. The final occupancy requirement
puts the robot back at the dock at the end of the horizon.

Coverage is a requirement in this example. Cell rewards are zero, and every
move has utility **-1**, so the solver maximizes utility by minimizing the
number of moves. A score of **-34** means 34 moves. Repeated visits earn no
extra credit and still cost a move. The 40-tick horizon allows unused time;
it does not require 40 moves.

## Run it

From the repository root after installation:

```bash
mkdir -p build
bin/wayfinder problems/roomba/coverage_furniture.json > build/roomba_furniture.json
bin/orcas build/roomba_furniture.json --backend cp_sat --threads 8 --seed 1 --time-limit 10
.venv/bin/python problems/maze/maze_viewer.py build/roomba_furniture.json --grid
```

The generator creates a fresh problem with no supplied route. ORCAS saves its
answer into the generated JSON; the parameter file stays unchanged. Add
`--out build/roomba_furniture.png` to the viewer command to save an image.
The viewer draws your saved route, which can differ from the furnished-room
route pictured at right.

Fresh local checks with eight CP-SAT threads found a 34-move route within
10 seconds for each of three tested seeds. They ended `feasible`, with an
upper bound of -32: they had found the best route but had not proved it.
Runtime and the route found within a time limit depend on the computer and
search settings.

The furnished-room run pictured at right used eight CP-SAT threads on Dibbles
and started with an existing 34-move route as a hint. It took about
**12 minutes 32 seconds** to
finish the optimality proof, closing the upper bound to -34. Finding a good
route and proving no shorter route exists are separate achievements; a short
run is not guaranteed to prove optimality.

## Run it remotely

With a worker and broker configured as described in the
[remote execution guide](../../docs/remote_execution.md), replace
`BROKER_HOST` with your broker's address:

```bash
mkdir -p build
bin/wayfinder problems/roomba/coverage_furniture.json > build/roomba_furniture.json
.venv/bin/python remote.py solve build/roomba_furniture.json \
  --server nats://BROKER_HOST:4222 --threads 8 \
  -o build/roomba_furniture_remote.json
.venv/bin/python problems/maze/maze_viewer.py build/roomba_furniture_remote.json --grid
```

Regenerating the model starts this remote search without a hint. To reuse a
previous route instead, submit its solved JSON: ORCAS validates the embedded
schedule before using it as guidance. A hint does not make its moves mandatory
or carry an old optimality claim into the new run.
