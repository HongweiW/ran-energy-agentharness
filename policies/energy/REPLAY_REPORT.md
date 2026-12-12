# Replay report: policy `08d5a23ba127`

Made 2026-12-12T02:30:59+00:00 by `python -m agent.energy_policy shadow --write` (agent/energy_policy/shadow.py): the policy folder replayed open loop on recorded days. An estimate: the network follows the log.

The policy makes the same decisions as the recorded days at every compared step.

| Day | Network | Profile | Steps differing | Sleeps (logged) | Given up | Asleep h given up | kWh given up (est.) | Given up: rolled back / breach steps | New sleeps | New near trouble | Wake steps differing |
|---|---|---|---|---|---|---|---|---|---|---|---|
| mock__stadium_event__full_ops | mock | stadium_event | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_event__multi_lever | mock | stadium_event | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_event__ops_users | mock | stadium_event | none | 49 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_event__per_cell | mock | stadium_event | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_local__full_ops | mock | stadium_local | none | 55 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_local__multi_lever | mock | stadium_local | none | 55 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_local__ops_users | mock | stadium_local | none | 49 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__stadium_local__per_cell | mock | stadium_local | none | 55 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekday__full_ops | mock | weekday | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekday__multi_lever | mock | weekday | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekday__ops_users | mock | weekday | none | 49 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekday__per_cell | mock | weekday | none | 56 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekend__full_ops | mock | weekend | none | 47 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekend__multi_lever | mock | weekend | none | 49 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekend__ops_users | mock | weekend | none | 42 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| mock__weekend__per_cell | mock | weekend | none | 47 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_event__full_ops | ocudu-fake | stadium_event | none | 17 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_event__multi_lever | ocudu-fake | stadium_event | none | 17 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_event__ops_users | ocudu-fake | stadium_event | none | 9 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_event__per_cell | ocudu-fake | stadium_event | none | 17 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_local__full_ops | ocudu-fake | stadium_local | none | 15 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_local__multi_lever | ocudu-fake | stadium_local | none | 15 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_local__ops_users | ocudu-fake | stadium_local | none | 9 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__stadium_local__per_cell | ocudu-fake | stadium_local | none | 15 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekday__full_ops | ocudu-fake | weekday | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekday__multi_lever | ocudu-fake | weekday | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekday__ops_users | ocudu-fake | weekday | none | 9 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekday__per_cell | ocudu-fake | weekday | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekend__full_ops | ocudu-fake | weekend | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekend__multi_lever | ocudu-fake | weekend | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekend__ops_users | ocudu-fake | weekend | none | 6 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| ocudu_fake__weekend__per_cell | ocudu-fake | weekend | none | 16 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| run_20261212_021956_full_harness_vtzcycle_full_ops_live-alarm_fault_ocudu_fmtest | ocudu | weekday | none | 11 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| run_20261212_024052_full_harness_vtzcycle_full_ops_live-alarm_fault_ocudu_fmcontrol | ocudu | weekday | none | 14 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
| **34 days** | | | 0 differ | 1083 | 0 | 0.0 | 0.0 | 0 / 0 | 0 | 0 | 0 |
