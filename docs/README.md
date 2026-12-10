# docs/: index

The module headers in each Python file are the detailed reference; `README.md` at the root covers set-up.
Where a document and the code disagree, the code wins.

| Document | Kind | What it covers |
|---|---|---|
| [`HARNESS_EXPLAINER.html`](HARNESS_EXPLAINER.html) | explainer (2026-12-09) | a standalone page: how the folders work together, one decision cycle and the rules enforced in code, the sleep-candidate guidance (with an interactive day chart), the experimental conditions, discovery, the policy-tuning methodology and its VIAVI results, the offline evals, how to run it, and pitfalls |
| [`OCUDU_INTEGRATION.md`](OCUDU_INTEGRATION.md) | guide (2026-12-09, first live runs 2026-12-09/10) | running the harness on a real oCUDU DU + CU-CP (`RAN_BACKEND=ocudu`, `ocudu_rsg/`) and a local vLLM; what is real, emulated or synthetic; bring-up steps; open risks; how to make the study more realistic |
| [`OCUDU_SETUP.html`](OCUDU_SETUP.html) | explainer (2026-12-10) | a standalone page on the live oCUDU setup on this server: wiring of harness, twin, DU/CU-CP containers, ports, cores and power meters; one live step; what is real or emulated; the oCUDU changes; the first power and throughput measurements; the overnight batch's load bug; how to run it |
| [`../dashboard/README.md`](../dashboard/README.md) | guide (2026-12-10) | the demo dashboard: its views, launching runs on each backend, and which numbers are measured or modelled |
| [`HARNESS_MESSAGE_FLOW.html`](HARNESS_MESSAGE_FLOW.html) | explainer snapshot (2026-12-10) | a standalone, read-only export of `explainer/`: twelve decision scenarios (sleep, don't sleep, wake, Planner deviations), each recorded live on the VIAVI mock and on oCUDU with Nemotron; per step a message sequence diagram, and per message its data source, the rules with file:line and code, and the LLM prompts, reasoning and replies. Rebuild with `python -m explainer.export` |
| [`COMMERCIAL_OPS.md`](COMMERCIAL_OPS.md) | study (2026-12-10/11) | the demo seen by an operator: three things a commercial agent does differently (change control, energy in kWh/€ with sleep depth, verify-then-rollback), the opt-in ops layer that implements them (`--ops`), A/B results on mock, oCUDU fake and live oCUDU, with stand-ins and Nemotron, stress tests, recommendations |
