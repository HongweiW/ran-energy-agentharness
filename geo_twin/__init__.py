"""The geo twin in the harness: the geotwin package (../geoTwin, a project of its own) wired to the harness.

geotwin is the model: a scenario (geotwin/configs/viavi_7site.yaml, the VIAVI network, over the model's
defaults) with sites, cells, zones and roads, coverage per cell, a population that follows daily schedules,
and the network's reports. This package holds what is the harness's own:

  twin.py        Twin on the harness's scenario/day/calibration (GEO_TWIN_*), and GeoSimulation, the VIAVI
                 SDK's call surface the mock hands out with MOCK_RSG_MODEL=geo
  calibrate.py   the fit to VIAVI's throughput per traffic level (writes calibration.json)
  build_data.py  data/geo/, the tools' history from twin days

Role in the harness: the third data model of the VIAVI stand-in (mock_rsg/scenario.py, MOCK_RSG_MODEL=geo),
the source of data/geo/ and of the users per cell on oCUDU with OCUDU_USERS=geo (ocudu_rsg/geo_users.py).
Nothing here is imported unless one of those is switched on. Install geotwin with `pip install -e ../geoTwin`.
"""
