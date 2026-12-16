# v3: one agent chapter, the harness at work on the data

Replaces the two agent chapters of the video: the original 3:55-7:16 (the November harness against the twin baseline)
and the v2 insert at 7:18 ("what's new"). The data chapter before it (0:00-3:55) and the benchmark slides and close
after it (original 7:18 on) are unchanged.

The picture is a recording of two runs of the same weekday on the geo twin (`v3/run_compare.py`), replayed side by
side in the harness dashboard, step by step:

- left: the agent harness, full operations layer, with the certified catalog's data (the fault feed, the maintenance
  schedule through its role, forecast, pricing, interference, history, the service mix), `v3/policies/all_data.yaml`
- right: load only, Baseline A (sleep a capacity cell when its PRB load is low, wake it when it is high)

Numbers in the voice come from those runs (`v3/compare.txt`, dashboard metrics); round them, and keep the exact
ones on screen. No oCUDU, no explainer page, no sequence diagram.

Block fields as in `../script/update_script.md`: `id`, `visual`, `lines` (`say`, optional `spoken`, optional `do`).
The recorder (`v3/tools/record_v3.py`) runs each scene's own choreography and starts each line when the previous
one has been spoken.

```yaml
id: v3_intro
visual: compare
lines:
  - say: "So what does that data change in the decisions? Here is one full day on a digital twin of the network, decided two ways."
  - say: "On the left, the agent harness. Its agents read the certified data, apply the operator's rules, and test every change on the twin."
    do: hi left
  - say: "On the right, what most networks do today: a capacity cell sleeps when its load is low, and wakes when its load is high."
    do: hi right
```

```yaml
id: v3_night
visual: compare
lines:
  - say: "At midnight the load is low everywhere, so load alone puts almost every capacity cell to sleep at once."
    do: step 0
  - say: "Three of them have an active alarm in the live fault feed. The harness holds those awake."
    do: hi faults
  - say: "It puts most of the other cells to sleep, a few at a time, and each cell it holds back has a reason in the data."
    do: play 0 11
  - say: "These cells are in tonight's maintenance windows, the schedule the expert certified in the catalog. They must stay on air, so the harness wakes them as each window opens."
    do: hi maintenance
  - say: "On the right, load alone keeps them asleep while the engineers work on them."
    do: hi right_maint
  - say: "The rules go beyond faults. Cells carrying voice calls, priority or URLLC users stay on, and so do cells whose users have phones without the coverage band."
    spoken: "The rules go beyond faults. Cells carrying voice calls, priority or U R L L C users stay on, and so do cells whose users have phones without the coverage band."
    do: hi services
```

```yaml
id: v3_morning
visual: compare
lines:
  - say: "Prediction matters most in the morning."
    do: play 18 28
  - say: "A predictor learned from the network's history lets the harness put its cells into deep sleep overnight, which draws far less power."
    do: hi deep
  - say: "And it sees the rush coming. At a quarter past seven, before the load arrives, the harness wakes its cells, a few at a time."
    do: play 28 31
  - say: "Load alone waits until the load is already there."
    do: play 31 32
  - say: "At eight, all twenty-one of its capacity cells are still asleep. Throughput drops to about three megabits per user, and twenty-one users have no service at all."
    do: hi morning
  - say: "The harness meets the rush with its cells awake."
    do: hi morning_left
```

```yaml
id: v3_twin
visual: compare
lines:
  - say: "The digital twin is how the harness understands what a change would do, before it makes it."
    do: step 56
  - say: "At two in the afternoon, this cell carries only eleven percent load. To load alone, it looks idle, so it goes to sleep."
    do: hi right_sleep
  - say: "Its users move to the neighbouring cells, and those jump from about half load to completely full, with no headroom left for their own users."
    do: hi right_impact
  - say: "The harness asked the twin first. The twin knows where this cell's users would go, and it predicts the neighbour would be pushed past its limit. So the cell stays awake, and its neighbours keep their headroom."
    do: hi left_twin
```

```yaml
id: v3_loop
visual: harness
lines:
  - say: "Every change goes through the same check."
    do: hi loop
  - say: "Here, in the evening, the twin predicts that a sector's users would fall just below the target, so the change never goes out."
    do: hi precheck
  - say: "And every change is checked again on the next measurement. Half an hour earlier, a sleep that let users drop below the target was rolled back at once."
    do: hi rollback
  - say: "The twin is built from the operator's own data: its sites, the places where people live and work, calibrated on VIAVI's measurements. About three thousand people go through their day, each with their own signal."
    do: map
  - say: "And what it learns flows back into the data the harness uses: where a sleeping cell's users go, and which phones lack the coverage band."
    do: traffic
```

```yaml
id: v3_result
visual: compare
lines:
  - say: "Here is the whole day."
    do: end
  - say: "Load alone sent thirteen sleep orders to cells with an active alarm, and kept cells asleep in their maintenance windows for seven hours. It stranded users more than three times as often, and missed the target with cells asleep for almost a quarter of the day."
    do: hi totals_right
  - say: "The harness sent no such order, and never missed the target with a cell asleep."
    do: hi totals_left
  - say: "And it still saves more energy: ten point three percent of the network's power against nine point seven, because its predictor lets it sleep deeper when it is safe."
    do: hi energy
  - say: "The same saving, with decisions an operator can trust."
```
