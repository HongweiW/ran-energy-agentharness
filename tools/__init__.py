"""Runtime tools: the five context sources the full harness adds to the
digital twin.

Role in the blueprint: agent/context.assemble calls each enabled tool's
query() once per decision cycle and turns the answers into the prompt
block and the pre-computed sleep/wake guidance. Disabling a tool with
--tools is the ablation knob. Each tool reads a file the generators wrote
to data/synthetic/ (traffic_prediction instead recomputes the VTZ
schedule), looked up by time of day so any virtual date works.
"""
from .historical_kpi    import query as historical_kpi_query
from .traffic_prediction import query as traffic_forecast_query
from .alarm_fault        import query as alarm_fault_query
from .interference       import query as interference_query
from .energy_pricing     import query as energy_pricing_query

__all__ = [
    "historical_kpi_query",
    "traffic_forecast_query",
    "alarm_fault_query",
    "interference_query",
    "energy_pricing_query",
]
