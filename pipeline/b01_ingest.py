"""Early warning, b01: records of all species within ews.ingest_radius_km of the region, from the
GBIF S3 snapshot, counted per species, H3 cell and year (data/ews/<snapshot>/cell_year.parquet).

The quality filters of config.yaml `filters` are applied during the scan and only counts are kept,
so the output stays small. Chunks of snapshot files are written as parts first, so an
interrupted run resumes; the parts are merged and removed at the end. Older snapshots'
cell_year.parquet files are removed too (their warnings.json are kept).

Run once per new snapshot (set `snapshot` in config.yaml), then b02_train.py (optional) and b03_warn.py.
"""

import sys
import time

import yaml

import ews
from obs import quality_filter

MERGE_BUCKETS = 16
CHUNK = 100  # snapshot files per part (400 ran out of memory and spill space on dense batches)


def main() -> None:
    cfg = yaml.safe_load((ews.ROOT / "config.yaml").read_text())
    out = ews.snapshot_dir(cfg)
    res = int(cfg["h3_res"])
    # settings the output depends on, stored in its file metadata
    settings = {"region": cfg["ews"]["region"].upper(), "ingest_radius_km": str(cfg["ews"]["ingest_radius_km"]),
                "h3_res": str(res)}
    con = ews.connect(cfg)
    if (out / "cell_year.parquet").exists():
        meta = {k.decode(): v.decode() for k, v in con.sql(
            f"SELECT key, value FROM parquet_kv_metadata('{out / 'cell_year.parquet'}')").fetchall()}
        if all(meta.get(k) == v for k, v in settings.items()):
            print(f"{out / 'cell_year.parquet'} exists, nothing to do")
            return
        sys.exit(f"{out / 'cell_year.parquet'} was made with other settings "
                 f"({ {k: meta.get(k) for k in settings} }): remove it (and {out / 'parts'}) to ingest again")
    parts = out / "parts"
    parts.mkdir(parents=True, exist_ok=True)
    con.sql(f"LOAD httpfs; SET s3_region='{cfg['s3_region']}'; SET http_retries=8")
    region = ews.region_cells(con, cfg)
    ews.cells_within(con, cfg, region, float(cfg["ews"]["ingest_radius_km"]), "area")
    # bounding box of the area (cells are < 1 degree across at res >= 3), to skip h3 for most records
    lat0, lat1, lng0, lng1 = con.sql("""
        SELECT min(h3_cell_to_lat(h3)) - 1, max(h3_cell_to_lat(h3)) + 1,
               min(h3_cell_to_lng(h3)) - 1.5, max(h3_cell_to_lng(h3)) + 1.5 FROM area""").fetchall()[0]
    print(f"region {cfg['ews']['region']}: {len(region)} cells; area: "
          f"{con.sql('SELECT count(*) FROM area').fetchall()[0][0]} cells within {cfg['ews']['ingest_radius_km']} km")

    src = f"s3://{cfg['s3_bucket']}/occurrence/{cfg['snapshot']}/occurrence.parquet/*"
    files = [r[0] for r in con.sql(f"SELECT file FROM glob('{src}') ORDER BY file").fetchall()]
    if not files:
        sys.exit(f"no files found at {src}")
    starts = range(0, len(files), CHUNK)
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else len(starts)  # optional: first N chunks only (testing)
    print(f"{len(files)} files, {len(starts)} chunks", flush=True)

    done = {i for p in parts.glob("files-*.parquet")
            for i in range(int(p.stem.split("-")[1]), sum(map(int, p.stem.split("-")[1:])))}
    t0 = time.time()
    for i, start in enumerate(starts[:limit]):
        batch = files[start: start + CHUNK]
        # parts are named by the files they cover, so CHUNK can change between runs
        part = parts / f"files-{start:05d}-{len(batch)}.parquet"
        if start in done:
            continue
        tmp = part.with_suffix(".tmp")
        # one streaming query: materialising a batch's records first spilled GBs to disk
        con.sql(f"""
            COPY (
                WITH b AS (
                    SELECT specieskey, h3_latlng_to_cell(decimallatitude, decimallongitude, {res}) AS h3, year,
                           species, kingdom, class
                    FROM read_parquet({batch})
                    WHERE specieskey IS NOT NULL
                      AND decimallatitude BETWEEN {lat0} AND {lat1} AND decimallongitude BETWEEN {lng0} AND {lng1}
                      AND {quality_filter(cfg)}
                )
                SELECT specieskey, h3, year::SMALLINT AS year, count(*)::INTEGER AS n_records,
                       any_value(species) AS species, any_value(kingdom) AS kingdom, any_value(class) AS class
                FROM b SEMI JOIN area USING (h3) GROUP BY specieskey, h3, year
            ) TO '{tmp}' (FORMAT parquet, COMPRESSION zstd)
        """)
        tmp.rename(part)
        print(f"chunk {i + 1}/{len(starts)} done, {time.time() - t0:.0f}s elapsed", flush=True)

    if limit < len(starts):
        print(f"stopped after {limit} chunks (test run)")
        return
    # merge: per bucket of species (a species' rows are all in one bucket), then concatenate;
    # one aggregation over all parts (~100M rows) ran out of memory
    buckets = out / "buckets"
    buckets.mkdir(exist_ok=True)
    for b in range(MERGE_BUCKETS):
        dst = buckets / f"{b:02d}.parquet"
        if dst.exists():
            continue
        con.sql(f"""
            COPY (SELECT specieskey, h3, year, sum(n_records)::INTEGER AS n_records
                  FROM '{parts}/*.parquet' WHERE hash(specieskey) % {MERGE_BUCKETS} = {b}
                  GROUP BY ALL ORDER BY specieskey, h3, year)
            TO '{dst.with_suffix(".tmp")}' (FORMAT parquet, COMPRESSION zstd)
        """)
        dst.with_suffix(".tmp").rename(dst)
        print(f"merged bucket {b + 1}/{MERGE_BUCKETS}", flush=True)
    kv = ", ".join(f"{k}: '{v}'" for k, v in settings.items())
    con.sql(f"""COPY (FROM '{buckets}/*.parquet')
                TO '{out}/cell_year.parquet' (FORMAT parquet, COMPRESSION zstd, KV_METADATA {{{kv}}})""")
    con.sql(f"""
        COPY (SELECT specieskey, any_value(species) AS species, any_value(kingdom) AS kingdom,
                     any_value(class) AS class
              FROM '{parts}/*.parquet' GROUP BY ALL ORDER BY specieskey)
        TO '{out}/species.parquet' (FORMAT parquet)
    """)
    for d in (parts, buckets):
        for p in d.glob("*"):
            p.unlink()
        d.rmdir()
    for old in ews.EWS.glob("*/cell_year.parquet"):
        if old.parent != out:
            old.unlink()
            print(f"removed {old}")
    print(con.sql(f"""SELECT count(*) AS rows, count(DISTINCT specieskey) AS species, sum(n_records) AS records
                      FROM '{out}/cell_year.parquet'"""))


if __name__ == "__main__":
    main()
