# The energy-saving policy

This folder is the one place that says what the harness may do to save energy, and why. The code in
`agent/energy_policy/` evaluates it every 15-minute step. Nothing here runs as code: the conditions are parsed and
checked when the policy loads.

| File | Holds |
|---|---|
| `rules.yaml` | The rules, in the order they apply: which cells may sleep (`enter`, `block`, `guards`, `together`), which must wake (`exit`), the operations stages after them, and the guardrails in code on the actions. Every rule has an id that the run log carries, on each action and each rejection. |
| `parameters.yaml` | Every number the rules use, with its unit, bounds (the safety floors) and whether the tuner may change it. |
| `inputs.yaml` | What a rule can read about a cell (`cell.*`, `n1.*`, `n12.*`) or the network (`net.*`), and where each value comes from. |
| `levers.yaml` | The ways to save energy and what each state costs: power, capacity, switching energy, time to come back. Only `carrier_sleep` (light and deep) for now. |
| `objective.yaml` | What a run is scored on (kWh by default) and the penalty weights. |

## Read it

```bash
python -m agent.energy_policy show       # the whole policy on one page: every value, where it is used, every rule
```

The prompts the LLMs read are in `agent/prompts/`. Two of them name a parameter (`{{overload_threshold_pct}}`,
`{{planner_skip_n12_prb_pct}}`), filled in with the run's value.

## Change it

1. Edit a value in `parameters.yaml`, or a rule in `rules.yaml`. A rule's `when` reads inputs (`n1.prb`), parameters
   (`$prb_sleep_threshold`) and derived values (`prb_gate`), with `< <= > >= == != and or not + - * / in` and
   `a if c else b`. Its `say` is what the Planner and Validator are told.
2. Check it: `python -m agent.energy_policy check`. A value outside its bounds, an unknown name, or a removed or
   changed safety rule (`fixed: true`: faults, certified datasets) is refused, with the reason.
3. See what it would have done on a recorded day:
   `python -m agent.energy_policy replay output/<run> [--set name=value]`. With no change, every step matches the
   log. With a change, the report lists the steps where candidates, wakes or holds would differ. The replay is
   open-loop: the network follows the log, so it shows decisions, not the energy saved. For energy, run the A/B
   (`python -m experiments.ops_ab`).
4. Run the tests: `python -m pytest tests/`.

For one run only, without editing the folder: `--policy <file>` (thresholds, as in `policies/tuned*.yaml`) or
`--ops <file>` (operations values, `agent/ops.OpsConfig` names). `ENERGY_POLICY_DIR=<folder>` runs a whole other
copy of this folder.

## In the log

Every step in `iterations.jsonl` carries:
- `policy_hash`: this folder's content plus the run's values; comments and layout do not change it
- `planner_prompt`, `validator_prompt`, `prompt_hash`: the prompt ids and the text actually sent
- `tool_blocks.rule_hits`: `{rule id: cells}` for every rule that acted that step
- `proposed_actions` and `approved_actions`: each action with its `lever` and `state`, the `rule_ids` that put it on
  the cell's menu, and its `source` (`planner` or `harness`). A sleep names the `enter` rules; a wake names the exit,
  ops or guardrail rule that asked for it; a wake the Planner chose itself names none.
- `rejected_actions`: each rejected action with `rejected_by`, the rule that stopped it, and `rejected_rules`, the same
  as `{cell: rule id}`
- `planner_format`, `validator_format`: `json_schema` when the endpoint enforced the reply's schema, else `text`
  (`code` for a code validator)

To answer "why did cell 3 sleep at 01:15?", read the action's `rule_ids`. For "why did it not sleep?", look up that
step's `rule_hits` and `rejected_actions` for cell 3.

## Actions and the menu

An action is `{action, cell_id, lever, state, reason, rule_ids, source}` (`agent/energy_policy/actions.py`).
`sleep` and `wake` are shorthands for `carrier_sleep`/`sleep` and `carrier_sleep`/`awake`; the prompts and the
simulators use them, and a Planner reply may use either form. Each cell has a menu of what it may do this step. An
action that is not on it is rejected in code (`gr.on_menu`): an unknown cell, lever or state, an action that changes
nothing, or a second action for the same cell and lever. A sleep outside the SLEEP list is `gr.only_candidates`.
Step 5 adds levers to `levers.yaml`, and with them more options on each cell's menu.

## Not yet here

Per-cell overrides (finding 3, plan step 6), more levers (RF channel switching, bandwidth; step 5), and the
Huawei-style inputs such as user counts and uplink PRB (step 4). See `docs/ENERGY_SAVING_PLAN.md`.
