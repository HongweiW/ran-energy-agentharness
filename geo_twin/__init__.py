"""The geo twin: a small system-level model of the network that decides where every user is.

A map (world.yaml) with sites, cells, zones and roads; coverage maps per cell (radio.py); a population
that follows daily schedules, travels and has data sessions (people.py); cell selection with handover
hysteresis, load-coupled SINR, CQI, a proportional-fair scheduler and mobility counters (network.py);
the simulator the mock hands out with MOCK_RSG_MODEL=geo (twin.py); and its fit to VIAVI (calibrate.py).
docs/DATA_LAYER_PLAN.md explains the model and the steps that built it.

Role in the harness: the third data model of the VIAVI stand-in (mock_rsg/scenario.py, MOCK_RSG_MODEL=geo),
the source of data/geo/ (build_data.py) and of the users per cell on oCUDU with OCUDU_USERS=geo
(ocudu_rsg/geo_users.py). Nothing here is imported unless one of those is switched on.
"""
