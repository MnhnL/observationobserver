"""Step 1: extract raw occurrence records of the target taxa from the GBIF S3 snapshot.

No quality filtering here (that happens at query time in step 2); only the taxa and
min_year cutoff are applied.

Incremental: each run goes to its own folder data/obs/run-<min_year>-<hash>/ (see obs.py) and only
extracts configured taxa that no usable completed run covers yet, so adding a taxon to
config.yaml only scans for that taxon. Within a run, output is written in batches of
snapshot files (part-NNNN.parquet), so an interrupted run resumes where it stopped.
"""

import hashlib
import json
import sys
import time
from pathlib import Path

import duckdb
import yaml

from obs import OBS, missing_keys

ROOT = Path(__file__).resolve().parent.parent
BATCH = 400  # snapshot files per output part

COLUMNS = """
    specieskey, decimallatitude, decimallongitude,
    year, month, day,
    basisofrecord, occurrencestatus, issue, coordinateuncertaintyinmeters,
    recordedby, datasetkey
"""


def main() -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    OBS.mkdir(parents=True, exist_ok=True)
    if list(OBS.glob("part-*")):
        sys.exit(f"loose part files in {OBS} (old layout): move them into a run folder first")

    wanted = missing_keys(cfg)
    if not wanted:
        print("all configured taxa already extracted")
        return
    # Short, stable folder name; the full key list is in run.json.
    run_dir = OBS / f"run-{cfg['min_year']}-{hashlib.sha1(' '.join(wanted).encode()).hexdigest()[:8]}"
    run_dir.mkdir(exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps(
        {"snapshot": cfg["snapshot"], "min_year": cfg["min_year"], "keys": wanted}, indent=2))

    con = duckdb.connect()
    con.sql(f"LOAD httpfs; SET s3_region='{cfg['s3_region']}'; SET http_retries=8")
    # Keep memory bounded: the default limit (80% of RAM) got the process OOM-killed.
    con.sql(f"SET memory_limit='{cfg.get('memory_limit', '4GB')}'; SET threads={int(cfg.get('threads', 8))}")
    con.sql("SET preserve_insertion_order=false")  # row order irrelevant; avoids buffering

    src = f"s3://{cfg['s3_bucket']}/occurrence/{cfg['snapshot']}/occurrence.parquet/*"
    files = [r[0] for r in con.sql(f"SELECT file FROM glob('{src}') ORDER BY file").fetchall()]
    if not files:
        sys.exit(f"no files found at {src}")
    batches = [files[i : i + BATCH] for i in range(0, len(files), BATCH)]
    keys = ", ".join(f"'{k}'" for k in wanted)
    print(f"{run_dir.name}: {len(files)} files, {len(batches)} batches, year >= {cfg['min_year']}", flush=True)

    t0 = time.time()
    for i, batch in enumerate(batches):
        part = run_dir / f"part-{i:04d}.parquet"
        if part.exists():
            continue
        tmp = part.with_suffix(".tmp")
        con.sql(f"""
            COPY (
                SELECT {COLUMNS}
                FROM read_parquet({batch})
                WHERE specieskey IN ({keys}) AND year >= {int(cfg['min_year'])}
            ) TO '{tmp}' (FORMAT parquet, COMPRESSION zstd)
        """)
        tmp.rename(part)
        print(f"batch {i + 1}/{len(batches)} done, {time.time() - t0:.0f}s elapsed", flush=True)

    (run_dir / "_DONE").touch()
    n = con.sql(f"SELECT specieskey, count(*) FROM '{run_dir}/*.parquet' GROUP BY ALL ORDER BY 1").fetchall()
    print("records per taxon:", n)


if __name__ == "__main__":
    main()
