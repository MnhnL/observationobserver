"""Step 2: distill the extracted records (data/obs/<run>/, see obs.py) into data/cell_month.parquet and data/taxa.parquet.

Quality filters (config.yaml `filters`) are applied here, at query time. cell_month holds
facts only: per taxon, H3 cell and month, how many records / days / recorders / datasets.
Month 0 = month unknown (only a year given, or 1 January if `filters.jan1_is_unknown`).
Provenance (snapshot, resolution, filters) is written into the parquet key-value metadata.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import yaml

from obs import sources

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
# columns taxa.parquet gets from data/taxonomy.parquet
ANNOTATION_COLS = {"group_name": "VARCHAR", "group_vernacular": "VARCHAR",
                   "category": "VARCHAR", "category_order": "INTEGER"}


def sql_list(values: list[str]) -> str:
    return "[" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + "]"


def main() -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    f = cfg["filters"]
    res = int(cfg["h3_res"])
    max_year = int(cfg["snapshot"][:4])

    con = duckdb.connect()
    con.sql("INSTALL h3 FROM community; LOAD h3")

    # Raw records: each configured taxon read from exactly one completed extract run.
    src = sources(cfg)
    missing = {str(t["key"]) for t in cfg["taxa"]} - {k for keys in src.values() for k in keys}
    if not src:
        sys.exit(f"no completed extract run for snapshot {cfg['snapshot']} with min_year <= {cfg['min_year']}: "
                 "run pipeline/01_extract.py first")
    if missing:
        print(f"warning: not extracted yet, skipped: {sorted(missing)}")
    con.sql("CREATE TEMP VIEW raw AS " + " UNION ALL ".join(
        f"SELECT * FROM read_parquet('{d}/part-*.parquet') WHERE specieskey IN ({', '.join(repr(k) for k in keys)})"
        for d, keys in src.items()))

    con.sql(f"""
        CREATE TEMP VIEW clean AS
        SELECT *
        FROM raw
        WHERE occurrencestatus IN (SELECT unnest({sql_list(f['occurrence_status'])}))
          AND basisofrecord NOT IN (SELECT unnest({sql_list(f['exclude_basis_of_record'])}))
          AND NOT list_has_any(coalesce(issue, []), {sql_list(f['exclude_issues'])})
          AND decimallatitude IS NOT NULL AND decimallongitude IS NOT NULL
          AND NOT (decimallatitude = 0 AND decimallongitude = 0)
          AND (coordinateuncertaintyinmeters IS NULL
               OR coordinateuncertaintyinmeters <= {float(f['max_coordinate_uncertainty_m'])})
          AND year BETWEEN {int(cfg['min_year'])} AND {max_year}
    """)
    # Month 0 = unknown: records with only a year, an invalid month, or (jan1_is_unknown) dated
    # 1 January, a common placeholder. The viewer spreads such dates over the year if asked.
    jan1 = "OR (month = 1 AND day = 1)" if f.get("jan1_is_unknown", False) else ""
    con.sql(f"""
        CREATE TEMP VIEW dated AS
        SELECT * REPLACE (
            CASE WHEN month NOT BETWEEN 1 AND 12 OR month IS NULL {jan1} THEN 0 ELSE month END AS month,
            CASE WHEN month NOT BETWEEN 1 AND 12 OR month IS NULL {jan1} THEN NULL ELSE day END AS day)
        FROM clean
    """)

    meta = {
        "gbif_snapshot": cfg["snapshot"],
        "taxonomy": "Catalogue of Life XR (GBIF specieskey)",
        "h3_res": str(res),
        "min_year": str(cfg["min_year"]),
        "filters": json.dumps(f),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    kv = "{" + ", ".join(f"{k}: '{v.replace(chr(39), chr(39) * 2)}'" for k, v in meta.items()) + "}"

    con.sql(f"""
        COPY (
            SELECT
                specieskey,
                h3_latlng_to_cell(decimallatitude, decimallongitude, {res}) AS h3,
                year::SMALLINT  AS year,
                month::TINYINT  AS month,
                count(*)::INTEGER AS n_records,
                count(DISTINCT day)::INTEGER AS n_days,
                -- a recordedby list (e.g. a team) counts as one recorder
                count(DISTINCT CASE WHEN len(recordedby) > 0
                                    THEN list_sort(list_transform(recordedby, lambda x: lower(trim(x)))) END
                     )::INTEGER AS n_recorders,
                count(DISTINCT datasetkey)::INTEGER AS n_datasets
            FROM dated
            GROUP BY ALL
            ORDER BY specieskey, h3, year, month
        ) TO '{DATA}/cell_month.parquet' (FORMAT parquet, COMPRESSION zstd, KV_METADATA {kv})
    """)

    extracted = {k for keys in src.values() for k in keys}
    con.execute("CREATE TEMP TABLE taxa (specieskey VARCHAR, name VARCHAR, vernacular VARCHAR)")
    con.executemany("INSERT INTO taxa VALUES (?, ?, ?)",
                    [[str(t["key"]), t["name"], t.get("vernacular")] for t in cfg["taxa"] if str(t["key"]) in extracted])
    # Group names and categories from pipeline/taxonomy.py, if it has been run.
    tx = DATA / "taxonomy.parquet"
    if not tx.exists():
        print("note: data/taxonomy.parquet missing, run pipeline/taxonomy.py for group names and categories")
    annotations = (f"read_parquet('{tx}')" if tx.exists() else
                   "(SELECT NULL::VARCHAR AS specieskey, " + ", ".join(
                       f"NULL::{t} AS {c}" for c, t in ANNOTATION_COLS.items()) + " WHERE false)")
    con.sql(f"""
        COPY (
            SELECT t.*, {", ".join(f"x.{c}" for c in ANNOTATION_COLS)}
            FROM taxa t LEFT JOIN {annotations} x USING (specieskey)
            ORDER BY specieskey
        ) TO '{DATA}/taxa.parquet' (FORMAT parquet)
    """)

    # Summary: how much each step kept.
    print(con.sql(f"""
        SELECT o.specieskey, o.n AS raw_records, c.n AS kept_records, m.cells, m.cell_months
        FROM (SELECT specieskey, count(*) n FROM raw GROUP BY 1) o
        LEFT JOIN (SELECT specieskey, count(*) n FROM clean GROUP BY 1) c USING (specieskey)
        LEFT JOIN (SELECT specieskey, count(DISTINCT h3) cells, count(*) cell_months
                   FROM '{DATA}/cell_month.parquet' GROUP BY 1) m USING (specieskey)
        ORDER BY 1
    """))


if __name__ == "__main__":
    main()
