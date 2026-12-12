"""Coverage maps and the link model of the geo twin.

Role in the twin: for every cell, once per world, the coupling gain (antenna gain minus path loss minus
shadowing, dB) on a grid, so that a user's received power from any cell is one array lookup. Then the
link: building-entry loss per band, SINR -> CQI -> spectral efficiency and rank.

Models (each from 3GPP, simplified where marked):
  * path loss: TR 38.901 Table 7.4.1-1, UMa. LOS and NLOS are blended in dB by the LOS probability
    (Table 7.4.2-1) instead of drawing a LOS state per point (simplified: smooth maps).
  * shadowing: a Gaussian field per site, smoothed white noise with the decorrelation distance as its
    width (approximate), shared by all cells of a site (co-located antennas), correlated 0.5 between
    sites; sigma 4 dB LOS, 6 dB NLOS, blended like the path loss.
  * antenna: TR 38.901 7.3-1, a single sector element with horizontal and vertical beamwidth and tilt.
  * building entry: TR 38.901 7.4.3, low-loss and high-loss buildings, frequency dependent, plus
    0.5 dB per metre indoors.
  * CQI: TS 38.214 Table 5.2.2.1-2 (64QAM) efficiencies, with the usual AWGN SINR thresholds for a
    10 % block error rate (approximate; the real switch points depend on the receiver).
"""
from __future__ import annotations

import numpy as np

from geo_twin.layout import World

C_LIGHT = 3.0e8
THERMAL_DBM_HZ = -174.0

# TS 38.214 Table 5.2.2.1-2: CQI 1..15 spectral efficiency (bit/s/Hz) and the SINR (dB) from which each is used
CQI_SINR_DB = np.array([-6.7, -4.7, -2.3, 0.2, 2.4, 4.3, 5.9, 8.1, 10.3, 11.7, 14.1, 16.3, 18.7, 21.0, 22.7])
CQI_SE = np.array([0.1523, 0.2344, 0.3770, 0.6016, 0.8770, 1.1758, 1.4766, 1.9141, 2.4063, 2.7305,
                   3.3223, 3.9023, 4.5234, 5.1152, 5.5547])


def cqi_of(sinr_db: np.ndarray) -> np.ndarray:
    """CQI 0..15 for each SINR (0: below CQI 1, no service)."""
    return np.searchsorted(CQI_SINR_DB, np.asarray(sinr_db, dtype=float), side="right")


def se_of(cqi: np.ndarray) -> np.ndarray:
    """Spectral efficiency (bit/s/Hz) of each CQI, 0 for CQI 0."""
    cqi = np.asarray(cqi, dtype=int)
    return np.where(cqi > 0, CQI_SE[np.clip(cqi - 1, 0, 14)], 0.0)


def p_los(d2d: np.ndarray) -> np.ndarray:
    """TR 38.901 UMa LOS probability for a user below 13 m."""
    d = np.maximum(d2d, 1.0)
    return np.where(d <= 18.0, 1.0, 18.0 / d + np.exp(-d / 63.0) * (1.0 - 18.0 / d))


def pathloss_uma(d2d: np.ndarray, f_ghz: float, h_bs: float, h_ut: float) -> tuple[np.ndarray, np.ndarray]:
    """(path loss dB, shadowing sigma dB) for UMa, LOS and NLOS blended by the LOS probability."""
    d2d = np.maximum(d2d, 10.0)
    d3d = np.sqrt(d2d ** 2 + (h_bs - h_ut) ** 2)
    d_bp = 4.0 * (h_bs - 1.0) * (h_ut - 1.0) * f_ghz * 1e9 / C_LIGHT
    pl1 = 28.0 + 22.0 * np.log10(d3d) + 20.0 * np.log10(f_ghz)
    pl2 = (28.0 + 40.0 * np.log10(d3d) + 20.0 * np.log10(f_ghz)
           - 9.0 * np.log10(d_bp ** 2 + (h_bs - h_ut) ** 2))
    los = np.where(d2d <= d_bp, pl1, pl2)
    nlos = np.maximum(los, 13.54 + 39.08 * np.log10(d3d) + 20.0 * np.log10(f_ghz) - 0.6 * (h_ut - 1.5))
    p = p_los(d2d)
    return p * los + (1.0 - p) * nlos, p * 4.0 + (1.0 - p) * 6.0


def antenna_gain(dx: np.ndarray, dy: np.ndarray, azimuth: float, ant: dict, h_ut: float) -> np.ndarray:
    """TR 38.901 sector element gain (dBi) towards points dx, dy from the site."""
    bearing = np.degrees(np.arctan2(dx, dy))                     # clockwise from north
    phi = (bearing - azimuth + 180.0) % 360.0 - 180.0
    d2d = np.maximum(np.hypot(dx, dy), 1.0)
    theta = np.degrees(np.arctan2(ant["height_m"] - h_ut, d2d))  # below the horizon
    am = ant["max_attenuation_db"]
    a_h = -np.minimum(12.0 * (phi / ant["h_beamwidth_deg"]) ** 2, am)
    a_v = -np.minimum(12.0 * ((theta - ant["tilt_deg"]) / ant["v_beamwidth_deg"]) ** 2, am)
    return ant["gain_dbi"] - np.minimum(-(a_h + a_v), am)


def o2i_loss(f_ghz: float, high_loss: np.ndarray, depth_m: np.ndarray) -> np.ndarray:
    """TR 38.901 7.4.3 building-entry loss (dB) at f_ghz for each indoor user, without the random part."""
    l_glass, l_irr, l_concrete = 2.0 + 0.2 * f_ghz, 23.0 + 0.3 * f_ghz, 5.0 + 4.0 * f_ghz
    low = 5.0 - 10.0 * np.log10(0.3 * 10 ** (-l_glass / 10) + 0.7 * 10 ** (-l_concrete / 10))
    high = 5.0 - 10.0 * np.log10(0.7 * 10 ** (-l_irr / 10) + 0.3 * 10 ** (-l_concrete / 10))
    return np.where(high_loss, high, low) + 0.5 * depth_m


def _field(rng: np.random.Generator, shape: tuple[int, int], width_px: float) -> np.ndarray:
    """A unit-variance Gaussian random field correlated over about width_px pixels."""
    from scipy.ndimage import gaussian_filter
    f = gaussian_filter(rng.standard_normal(shape), sigma=max(width_px, 0.5), mode="wrap")
    return f / f.std()


class RadioMaps:
    """Coupling gain per cell on the world's grid, and the lookups the network model needs."""

    def __init__(self, world: World) -> None:
        """Compute every cell's map: antenna gain - path loss - shadowing (dB), outdoor, at UE height."""
        self.world = world
        g, ant, rad = world.grid, world.antenna, world.radio
        self.xs, self.ys = world.grid_axes()
        X, Y = np.meshgrid(self.xs, self.ys)              # rows are y, columns x
        h_ut = rad["ue_height_m"]
        rng = np.random.default_rng([world.seed, 101])
        width = rad["shadow_decorrelation_m"] / g["step_m"] / 2.0
        common = _field(rng, X.shape, width)
        rho = rad["shadow_inter_site_corr"]
        site_fields = {}
        for c in world.cells:
            if c.site not in site_fields:
                site_fields[c.site] = np.sqrt(rho) * common + np.sqrt(1 - rho) * _field(rng, X.shape, width)
        self.gain = np.empty((len(world.cells), *X.shape), dtype=np.float32)
        for i, c in enumerate(world.cells):
            dx, dy = X - c.x, Y - c.y
            pl, sigma = pathloss_uma(np.hypot(dx, dy), world.bands[c.band]["freq_ghz"], ant["height_m"], h_ut)
            self.gain[i] = antenna_gain(dx, dy, c.azimuth, ant, h_ut) - pl - sigma * site_fields[c.site]
        self.band_of = np.array([c.band for c in world.cells])
        self.power_dbm = np.array([world.bands[c.band]["power_dbm"] for c in world.cells], dtype=float)
        self.n_prb = np.array([world.bands[c.band]["n_prb"] for c in world.cells], dtype=float)
        self.scs_hz = np.array([world.bands[c.band]["scs_khz"] * 1e3 for c in world.cells], dtype=float)
        self.freq_ghz = np.array([world.bands[c.band]["freq_ghz"] for c in world.cells], dtype=float)
        # RSRP is per resource element: the carrier's power over its subcarriers
        self.re_dbm = self.power_dbm - 10.0 * np.log10(self.n_prb * 12.0)
        bw_hz = self.n_prb * 12.0 * self.scs_hz
        self.noise_dbm = THERMAL_DBM_HZ + 10.0 * np.log10(bw_hz) + rad["noise_figure_db"]
        # the N1 sector that is strongest at each pixel (local schedules place extra users there)
        n1 = [i for i, c in enumerate(world.cells) if c.band == "N1"]
        self.best_n1_sector = np.array([world.cells[i].sector_idx for i in n1])[np.argmax(self.gain[n1], axis=0)]

    def pixel(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(row, column) of the grid pixel under each point, clipped to the grid."""
        g = self.world.grid
        ix = np.clip(np.rint((np.asarray(x) - g["x_min"]) / g["step_m"]).astype(int), 0, len(self.xs) - 1)
        iy = np.clip(np.rint((np.asarray(y) - g["y_min"]) / g["step_m"]).astype(int), 0, len(self.ys) - 1)
        return iy, ix

    def coupling(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Coupling gain (dB) of each point to every cell: shape (points, cells)."""
        iy, ix = self.pixel(x, y)
        return self.gain[:, iy, ix].T.astype(float)

    def sector_pixels(self, sector: int) -> tuple[np.ndarray, np.ndarray]:
        """(x, y) of every pixel where this N1 sector is the strongest: where its own users are."""
        iy, ix = np.nonzero(self.best_n1_sector == sector)
        return self.xs[ix], self.ys[iy]


_CACHE: dict[tuple, RadioMaps] = {}


def maps_for(world: World) -> RadioMaps:
    """The radio maps of a world, computed once per process and world file (a second or two). Twin, the
    calibration bench and build_data all share this copy."""
    key = (world.path, world.seed)
    if key not in _CACHE:
        _CACHE[key] = RadioMaps(world)
    return _CACHE[key]
