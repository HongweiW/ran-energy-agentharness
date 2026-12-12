"""
The sub-agents of the agentic layer (plan step 7), each switched on by name and scored against its
code-only baseline:

  explainer     explainer.py     one plain-language line per step (code, from the rule ids: no LLM call on a
                                 step) and a daily NOC report (code; --llm adds one summary paragraph)
  investigator  investigator.py  after a repeat rollback: the evidence, the likely cause, a longer
                                 quarantine (applied: it only keeps a cell awake) and an override proposal
                                 for a person (code; an LLM may word the finding)
  author        author.py        offline: an intent in words -> a policy override, checked (`check`) and
                                 replayed on recorded runs; a person approves it

The harness runs the explainer and the investigator when AgentHarness(agents={...}) names them
(--agents explainer,investigator on the runners). The author runs from
`python -m agent.energy_policy author`.

Role in the harness: the optional helpers around the decision, not in it. None of them can add a sleep: the
explainer only words the step, the investigator can only lengthen a quarantine (keep a cell awake), and the
author's overrides go through `check`, a replay and a person before they apply.
"""
