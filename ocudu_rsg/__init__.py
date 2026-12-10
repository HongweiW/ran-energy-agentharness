"""oCUDU backend: a real 5G RAN (DU in test mode + CU-CP) as the harness's network.

Role in the harness: the third backend next to VIAVI AI RSG and mock_rsg.
experiments/common.connect_scenario returns it when RAN_BACKEND=ocudu; Sim 2
then locks and unlocks real cells and the KPIs are the DU's own metrics,
while Sim 1 runs on a twin fitted to them. build_data.py writes the
harness's data folder (data/ocudu/) for this topology. See
docs/OCUDU_INTEGRATION.md.
"""
from ocudu_rsg.scenario import Scenario

__all__ = ["Scenario"]
