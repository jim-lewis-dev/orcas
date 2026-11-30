# Clean Room and Return to Dock

Cover every floor cell and return to the charging dock with as little movement
as possible. Compare an empty 6x6 room with the same room containing a couch
and coffee table. Furniture blocks four cells; revisits are allowed.

![Optimal routes for an empty room and a furnished room, both returning to the dock.](../../docs/images/roomba_furniture.png)

| Room | Floor cells | Shortest closed route | Utility |
|---|---:|---:|---:|
| [Empty](coverage_open_floor.json) | 36 | 36 moves | -36 |
| [Furnished](coverage_furniture.json) | 32 | 34 moves | -34 |

Both pictured routes are proved optimal. Furniture can force repeated visits
even on the shortest route. The dock is the lower-left cell in both rooms.

## Run it

From the repository root after installation:

```bash
mkdir -p build
bin/wayfinder problems/roomba/coverage_furniture.json > build/room.json
bin/orcas build/room.json --threads 8 --seed 1 --time-limit 30
.venv/bin/python problems/maze/maze_viewer.py build/room.json --grid
```

For the empty room, replace `coverage_furniture.json` with
`coverage_open_floor.json`. The generator starts without a supplied route.
ORCAS saves into the generated JSON; the room parameters stay unchanged.
Add `--out build/room.png` to the viewer command to save your route as an image.

A short run may find a good route without proving it optimal. The empty-room
model proved 36 moves in about 7 seconds in a local eight-thread trial. The
pictured furnished-room run started with a 34-move hint and took about
752 active seconds on a remote worker to prove that no shorter route exists.
These are measured runs, not runtime guarantees; your route may also differ.

## Run it remotely

After configuring a worker and client defaults using the
[remote guide](../../docs/remote_execution.md), generate a fresh model and submit it:

```bash
mkdir -p build
bin/wayfinder problems/roomba/coverage_furniture.json > build/room.json
orcas-remote run build/room.json --threads 8 --time-limit 60 -o build/room_remote.json
.venv/bin/python problems/maze/maze_viewer.py build/room_remote.json --grid
```

The budget stops gracefully with the best answer found. Omit `--time-limit 60`
to keep searching. To provide a hint, submit a previously solved JSON instead;
its route can change and its old optimality claim does not carry into the new run.

## How ORCAS models the room

Wayfinder creates ordinary events and resources: each one-tick move transfers
occupancy between orthogonally adjacent cells. Every accessible cell requires
at least one entry, including the dock on return. Final occupancy must be at
the dock. No diagonal move or move through furniture is available.

Each move costs one utility point; cells award no utility. Maximizing utility
therefore minimizes movement while full coverage remains mandatory. Both models
allow 40 ticks, with free waiting between moves. The solver need not use all 40
moves or clean a cell again for credit.
