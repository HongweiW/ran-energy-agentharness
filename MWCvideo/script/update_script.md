# What's new in the agent harness: the inserted chapter

Inserted into `Agent Harness WI#2 MWC27 Demo.mov` at **7:18.0**, between the full-day comparison
("…decisions the operator can trust") and the benchmark slides ("We benchmark the pieces separately…").
Everything before and after is the original video, untouched.

Source of truth for *what changed*: the harness explainer's **What's new** list
(`ran-energy-agentharness/explainer/scenarios.py`, `WHATS_NEW`: every change since the Dec 10 baseline `fc6d03a`)
and the measured results in `docs/COMMERCIAL_OPS.md`. The old video was recorded on the November harness
(discovery, tuned policy, the day against the digital-twin baseline, the November benchmarks).

Edit the words in the YAML blocks; prose outside the blocks is notes. Then re-run the pipeline (README.md).

Block fields: `id`, `visual` (a card in `cards/<name>.html`, or `dash` / `explainer` footage driven by
`tools/record.py`), `lines` (each: `say`, optional `spoken` = what the TTS reads when the written form trips it,
optional `do` = what the picture does when the line starts).

Narration rules carried over from the MWC27 video: one message per scene, audience level, no exact live numbers
in the voice (the cards carry the study's numbers), say what a part does rather than that it is staged.

```yaml
id: new_title
visual: card:title
lines:
  - say: "Since this demo was first recorded, the agent harness has moved on, from a research loop to an agent an operator could run. Here is what's new."
```

```yaml
id: new_loop
visual: card:loop
lines:
  - say: "First, the loop itself. On a normal step, a solver decides in code, with no model call at all."
    do: reveal 1
  - say: "Only when something unusual happens, an alarm on a sleeping cell, a rollback, or a missed forecast, does the Planner become an agent with tools."
    do: reveal 2
  - say: "It can look up a cell, simulate an option and check the forecast, then act, hold, or escalate to the operator. The Validator still checks every answer."
    do: reveal 3
  - say: "And if a model fails, or its reply can't be read, the harness fails closed: no new sleeps that step."
    do: reveal 4
```

```yaml
id: new_trace
visual: explainer:ocudu_planner_agent
lines:
  - say: "Here is such a step on a live O-RAN network: an alarm on a sleeping cell. Nemotron, as the agent, escalates it to the operator."
    spoken: "Here is such a step on a live oh-ran network: an alarm on a sleeping cell. Nemotron, as the agent, escalates it to the operator."
    do: scroll diagram
  - say: "Every message is traced: where the data came from, which rule decided, and exactly what the model was asked and what it replied."
    do: open planner
```

```yaml
id: new_ops
visual: card:ops
lines:
  - say: "Around every decision there is now an operations layer, the way commercial networks run change."
    do: reveal 1
  - say: "A cell sleeps only after it qualifies twice, and only a few cells change at a time."
    do: reveal 2
  - say: "Each sleep is light or deep, by the energy it will save, and deep cells warm up before the morning ramp."
    do: reveal 3
  - say: "Every sleep is verified on the next measurement, and rolled back if service drops."
    do: reveal 4
  - say: "And it saves more energy, not less: about a third more per day, without flapping and without hidden overloads."
    do: reveal 5
```

```yaml
id: new_levers
visual: card:levers
lines:
  - say: "The agent also has more to work with."
  - say: "Sleep is no longer the only lever: a cell with spare capacity can switch off RF channels, or narrow its bandwidth instead."
    do: reveal 1
  - say: "Decisions see users and services, not only load: voice, priority and URLLC users keep their cell on."
    spoken: "Decisions see users and services, not only load: voice, priority and U R L L C users keep their cell on."
    do: reveal 2
  - say: "And each cell has its own forecast, so an event at the stadium holds only the cells around the stadium."
    do: reveal 3
```

```yaml
id: new_gov
visual: dash:governance_live
lines:
  - say: "Intents are structured now: an area like downtown can have its own floor and hours, and every step is reported against each intent."
  - say: "Governance sits between the Validator and the network. Each area has its autonomy level: recommend, approve, or autonomous."
  - say: "Here, a sleep at the stadium needs the operator's approval."
    do: wait approval
  - say: "The operator approves it with a reason, and the decision goes into a hash-chained audit log."
    do: approve
  - say: "Operators can also pin a cell awake, pause the loop, or switch to safe mode at any time."
    do: page control
```

```yaml
id: new_memory
visual: card:memory
lines:
  - say: "The harness now also remembers, and checks its own inputs."
  - say: "A sector that was rolled back around this hour on past days is not put to sleep again."
    do: reveal 1
  - say: "A stale alarm feed stops new sleeps. A coordinator shares the sleep budget across clusters, and respects other automation functions."
    do: reveal 2
  - say: "And every step is traced end to end, and exported with OpenTelemetry."
    do: reveal 3
```

```yaml
id: new_networks
visual: dash:geo_twin
lines:
  - say: "Finally, the harness now runs on more than one network."
    do: page data
  - say: "On a live O-RAN network built with oCUDU, where the power drawn by the DU server is measured, not only modelled."
    spoken: "On a live oh-ran network built with oh-cue-doo, where the power drawn by the D U server is measured, not only modelled."
    do: page ocudu
  - say: "And on a geographic twin of a small city, where three thousand people follow their daily routines, each with their own signal."
    do: page world
  - say: "When a cell sleeps, its users hand over to wherever their signal takes them. So the agent is tested against real behaviour, not averages."
    do: page map
  - say: "With that, back to the models behind the agent."
    do: card bridge
```
