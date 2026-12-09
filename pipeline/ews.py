"""Early warning, shared parts: the region of interest, its H3 cells and the features.

Data (data/ews/):
  countries.geojson                Natural Earth 1:50m admin-0 polygons (downloaded once)
  region.geojson                   the configured country, for the viewer
  <snapshot>/cell_year.parquet     all species near the region: specieskey, h3, year, n_records
  <snapshot>/species.parquet       specieskey, species, kingdom, class (names for reports)
  model.json                       learnt coefficients and threshold (b02_train.py)
  <snapshot>/warnings.json         scored species (b03_warn.py); warnings.json = latest copy

Features for a species s, a region r and a year t use only records up to t: within the rings
around r, how many cells were occupied in the recent window (t-W+1 .. t) and in the window
before it, how close the nearest of them is, how long ago the species was first recorded within
the rings (natives that are merely unrecorded in the region have been around for decades), and how
much recording effort (records of all species) those cells had. A species is "in" r once it has a record in one of r's cells: the cells
overlapping the country; in training, H3 disks of about the same number of cells.
"""

import json
import math
import urllib.request
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
EWS = ROOT / "data" / "ews"
NE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_50m_admin_0_countries.geojson"
SPECIES_PER_BUCKET = 100  # features are aggregated this many species at a time
NO_RECORD_KM = 400  # distance feature when no cell within the rings is occupied (beyond the outer ring)

# all features computed; config.yaml ews.features chooses those the model uses (default: all)
FEATURES = ["ring1", "ring2", "ring3", "growth", "dist", "approach", "novelty", "effort", "effort_region"]


def connect(cfg: dict) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.sql("INSTALL h3 FROM community; LOAD h3")
    con.sql(f"SET memory_limit='{cfg.get('memory_limit', '4GB')}'; SET threads={int(cfg.get('threads', 8))}")
    con.sql("SET preserve_insertion_order=false")
    # fail rather than spill without bound
    con.sql(f"SET max_temp_directory_size='{cfg.get('max_temp_size', '2GB')}'")
    return con


def snapshot_dir(cfg: dict) -> Path:
    return EWS / cfg["snapshot"]


def region_feature(cfg: dict) -> dict:
    """GeoJSON feature of the configured country; also written to data/ews/region.geojson."""
    EWS.mkdir(parents=True, exist_ok=True)
    src = EWS / "countries.geojson"
    if not src.exists():
        print(f"downloading {NE}")
        urllib.request.urlretrieve(NE, src)
    code = cfg["ews"]["region"].upper()
    # ISO_A2_EH also fills in France, Norway, Kosovo (-99 in ISO_A2)
    feat = next((f for f in json.loads(src.read_text())["features"]
                 if code in (f["properties"].get("ISO_A2_EH"), f["properties"].get("ISO_A2"))), None)
    if feat is None:
        raise SystemExit(f"ews.region {code}: no such country in {src.name}")
    out = {"type": "Feature", "properties": {"code": code, "name": feat["properties"]["NAME"]},
           "geometry": feat["geometry"]}
    (EWS / "region.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [out]}))
    return out


def _wkt_polygons(geom: dict) -> list[str]:
    polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
    ring = lambda r: "(" + ", ".join(f"{x} {y}" for x, y in r) + ")"
    return [f"POLYGON({', '.join(ring(r) for r in p)})" for p in polys]


def region_cells(con, cfg: dict) -> list[int]:
    """H3 cells overlapping the region (so all of it is covered, plus some surroundings)."""
    res = int(cfg["h3_res"])
    cells = set()
    for wkt in _wkt_polygons(region_feature(cfg)["geometry"]):
        cells |= {r[0] for r in con.execute(
            "SELECT unnest(h3_polygon_wkt_to_cells_experimental(?, ?, 'overlap'))", [wkt, res]).fetchall()}
    return sorted(cells)


def disk_k(n_cells: int) -> int:
    """Radius k of the H3 disk (1 + 3k(k+1) cells) closest in size to a region of n_cells."""
    return min(range(10), key=lambda k: abs(1 + 3 * k * (k + 1) - n_cells))


def _spacing(cfg: dict) -> float:
    """Approximate distance (km) between neighbouring cell centres: ~ 2 * 0.87 * mean edge length,
    which is ~ 1281 km / 2.65^res for H3."""
    return 2 * 0.87 * 1281.256 / 2.6457 ** int(cfg["h3_res"])


def cells_within(con, cfg: dict, centres: list[int], km: float, table: str) -> None:
    """TEMP TABLE `table`(h3, dist_km): cells whose centre is within km of the nearest of `centres`."""
    k = math.ceil(km / _spacing(cfg)) + 2
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE {table} AS
        WITH c AS (SELECT unnest(?::UBIGINT[]) AS centre),
        d AS (SELECT unnest(h3_grid_disk(centre, {k})) AS h3, centre FROM c)
        SELECT h3, min(h3_great_circle_distance(h3_cell_to_lat(centre), h3_cell_to_lng(centre),
                                                h3_cell_to_lat(h3), h3_cell_to_lng(h3), 'km')) AS dist_km
        FROM d GROUP BY h3 HAVING dist_km <= {km}
    """, [centres])


def pairs_for(con, cfg: dict, roi_cells: str, out: str) -> None:
    """TEMP TABLE `out`(roi, h3, dist_km): for each region of table `roi_cells`(roi, cell), the cells
    whose centre is within the outer ring of its nearest cell (the region's own cells at distance 0)."""
    km = float(cfg["ews"]["rings_km"][-1])
    con.sql(f"""
        CREATE OR REPLACE TEMP TABLE {out} AS
        WITH d AS (SELECT roi, cell, unnest(h3_grid_disk(cell, {math.ceil(km / _spacing(cfg)) + 2})) AS h3
                   FROM {roi_cells})
        SELECT roi, h3, min(h3_great_circle_distance(h3_cell_to_lat(cell), h3_cell_to_lng(cell),
                                                     h3_cell_to_lat(h3), h3_cell_to_lng(h3), 'km')) AS dist_km
        FROM d GROUP BY roi, h3 HAVING dist_km <= {km}
    """)


def features(con, cfg: dict, pairs: str, species_filter: str, t_from: int, t_to: int, out: str) -> None:
    """TEMP TABLE `out`: one row per (specieskey, roi, t) for t_from <= t <= t_to where the species
    has an occupied cell within the rings of roi in either window and no record in roi up to t,
    with FEATURES, `first_in` (first year with a record in roi, NULL if none) and `dist_km`.

    `pairs` is a table (roi, h3, dist_km) of cells around each region (dist_km 0 = in the region);
    `species_filter` a SQL condition on specieskey. Expects views cy (specieskey, h3, year, n_records).
    """
    e = cfg["ews"]
    w = int(e["window"])
    r1, r2, r3 = (float(x) for x in e["rings_km"])
    con.sql(f"""
        CREATE OR REPLACE TEMP TABLE _presence AS
        SELECT specieskey, h3, year FROM cy
        WHERE ({species_filter}) AND year <= {t_to} AND h3 IN (SELECT h3 FROM {pairs})
    """)
    # per (species, cell, t): occupied in the recent window and/or the one before
    con.sql(f"""
        CREATE OR REPLACE TEMP TABLE _windows AS
        SELECT specieskey, h3, year + k AS t, bool_or(k < {w}) AS recent, bool_or(k >= {w}) AS before
        FROM _presence, range({2 * w}) r(k)
        WHERE year + k BETWEEN {t_from} AND {t_to}
        GROUP BY ALL
    """)
    con.sql(f"""
        CREATE OR REPLACE TEMP TABLE _first AS
        SELECT specieskey, roi, min(year) FILTER (WHERE dist_km = 0) AS first_in,
               min(year) FILTER (WHERE dist_km > 0) AS first_near
        FROM _presence JOIN {pairs} USING (h3) GROUP BY ALL
    """)
    # effort: records of all species per cell and year, summed over each roi's rings, recent window
    con.sql(f"""
        CREATE OR REPLACE TEMP TABLE _effort AS
        WITH ey AS (SELECT h3, year + k AS t, sum(n_records) AS n
                    FROM cy, range({w}) r(k)
                    WHERE h3 IN (SELECT h3 FROM {pairs}) AND year + k BETWEEN {t_from} AND {t_to}
                    GROUP BY ALL)
        SELECT roi, t, sum(n) FILTER (WHERE dist_km > 0) AS effort, sum(n) FILTER (WHERE dist_km = 0) AS effort_region
        FROM ey JOIN {pairs} USING (h3)
        GROUP BY ALL
    """)
    # aggregated per bucket of species: all at once (thousands of species x rois x years) ran out of memory
    n_species = con.sql("SELECT count(DISTINCT specieskey) FROM _windows").fetchall()[0][0]
    buckets = max(1, math.ceil(n_species / SPECIES_PER_BUCKET))
    con.sql(f"DROP TABLE IF EXISTS {out}")
    for b in range(buckets):
        con.sql(f"""
            {f"CREATE TEMP TABLE {out} AS" if b == 0 else f"INSERT INTO {out}"}
            WITH a AS (
                SELECT specieskey, roi, t,
                    count(*) FILTER (WHERE recent AND dist_km <= {r1}) AS n1,
                    count(*) FILTER (WHERE recent AND dist_km > {r1} AND dist_km <= {r2}) AS n2,
                    count(*) FILTER (WHERE recent AND dist_km > {r2}) AS n3,
                    count(*) FILTER (WHERE recent) AS n_recent,
                    count(*) FILTER (WHERE before) AS n_before,
                    coalesce(min(dist_km) FILTER (WHERE recent), {NO_RECORD_KM}) AS d_recent,
                    coalesce(min(dist_km) FILTER (WHERE before), {NO_RECORD_KM}) AS d_before
                FROM _windows JOIN {pairs} USING (h3)
                WHERE dist_km > 0 AND hash(specieskey) % {buckets} = {b}
                GROUP BY ALL
            )
            SELECT a.specieskey, a.roi, a.t, f.first_in, f.first_near, a.d_recent AS dist_km,
                ln(1 + n1) AS ring1, ln(1 + n2) AS ring2, ln(1 + n3) AS ring3,
                ln(1 + n_recent) - ln(1 + n_before) AS growth,
                d_recent / 100 AS dist,
                (d_before - d_recent) / 100 AS approach,
                -ln(1 + a.t - f.first_near) AS novelty,
                ln(1 + coalesce(effort, 0)) AS effort,
                ln(1 + coalesce(effort_region, 0)) AS effort_region,
                n1, n2, n3, n_before
            FROM a
            LEFT JOIN _first f USING (specieskey, roi)
            LEFT JOIN _effort e USING (roi, t)
            WHERE f.first_in IS NULL OR f.first_in > a.t
        """)


def score(rows, model: dict):
    """Logistic model on its features (standardised as in training) → probabilities."""
    z = [model["intercept"] + sum(c * (r[f] - m) / s for f, c, m, s in
                                  zip(model["features"], model["coef"], model["mean"], model["scale"])) for r in rows]
    return [1 / (1 + math.exp(-x)) for x in z]
