"""The geo twin: a small system-level model of the network that decides where every user is.

A map (world.yaml) with sites, cells, zones and roads; coverage maps per cell (radio.py); a population
that follows daily schedules, travels and has data sessions (people.py); cell selection with handover
hysteresis, load-coupled SINR, CQI, a proportional-fair scheduler and mobility counters (network.py);
the simulator the mock hands out with MOCK_RSG_MODEL=geo (twin.py); and its fit to VIAVI (calibrate.py).
docs/DATA_LAYER_PLAN.md explains the model and the steps that built it.
"""
