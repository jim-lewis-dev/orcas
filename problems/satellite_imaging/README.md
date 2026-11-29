# Satellite Imaging and Downlink

How much image data can a satellite deliver in 100 ticks? Pointing, cooling,
capturing an image, and transmitting data share one unit of payload capacity.
Onboard processing can overlap those activities within a 300-watt power budget.
The model assumes downlink access throughout the horizon. Each downlink moves
25 MB from processed storage to ground storage and earns 25 points. A narrow
capture also earns one point.

![Sonar event timeline showing three imaging cycles alternating with downlink runs.](../../docs/images/satellite_imaging_and_downlink.png)

Read the chart from left to right. Each cycle has five ticks of pointing, five
of cooling, and one narrow capture. The processing events overlap downlinks.
Together the three captures supply enough data for 67 downlinks, delivering
1,675 MB and earning **1,678 points**. CP-SAT marked this run `feasible` and
reported an upper bound of 1,701 when its 30-second search ended.

## Run it

From the repository root after installation:

```bash
mkdir -p build
bin/echo problems/satellite_imaging/problem_statement.echo -o build/satellite_imaging.json
bin/orcas build/satellite_imaging.json --backend cp_sat --threads 4 --seed 1 --time-limit 30
.venv/bin/python sonar.py build/satellite_imaging.json --events
```

To see how onboard processed data falls as delivered data rises, run
`.venv/bin/python sonar.py build/satellite_imaging.json --resources 2 3`.

## Check the optimum by hand

- With at most two captures, even two wide images yield at most 1,280 MB of
  processed data. That permits at most 51 downlinks and a score of at most
  1,277, allowing one reward point per capture as an upper bound.
- With three or more captures, each capture reserves 11 of the 100 ticks in
  which a downlink might otherwise run. For `k` captures the score is at most
  `k + 25 * (100 - 11*k)`. This reaches 1,678 at three captures and decreases
  with every additional capture.

The plotted schedule attains that upper bound. Your solver run may find a
different schedule or finish with a different bound within the time limit.
