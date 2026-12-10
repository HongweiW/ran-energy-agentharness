"""Mock VIAVI AI RSG: a local stand-in for the digital twin.

Role in the blueprint: lets the closed loop run without a VIAVI server, for
the unit tests, experiments/tune_policy.py (hundreds of episodes) and
experiments/maintenance_scenario.py. experiments/common.connect_scenario
returns it when USE_MOCK_RSG=1. calibrate.py fits it to logged VIAVI runs.
"""
from mock_rsg.scenario import Scenario

__all__ = ["Scenario"]
