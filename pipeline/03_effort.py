"""Step 3: observation effort, as a separable product of a spatial and a temporal component,
overall and per taxonomic class.

Both components count records in data/cell_month.parquet (after the quality filters of step 2),
for a group of species: 'all' configured species, and each class (from Catalogue of Life, via
data/taxonomy_cache.json of pipeline/taxonomy.py):
- spatial  S_g(c): records per H3 cell over all years -> data/effort_space.parquet (grp, h3, n_records, n_species)
- temporal T_g(y): records per year over all cells    -> data/effort_time.parquet  (grp, year, n_records)
- data/effort_groups.parquet: specieskey -> grp (its class)

Effort of a cell-year for group g = the records expected there if effort is separable:
    E_g(c, y) = S_g(c) * T_g(y) / N_g,   N_g = records of the group
Not stored (cells x years would be large); computed where needed. The occupancy model uses a
species' class (without its own records) if enough other species and records remain, else 'all'.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def main() -> None:
    con = duckdb.connect()
    cm = f"read_parquet('{DATA}/cell_month.parquet')"
    keys = [k for (k,) in con.sql(f"SELECT DISTINCT specieskey FROM {cm}").fetchall()]
    cache_file = DATA / "taxonomy_cache.json"
    cache = json.loads(cache_file.read_text()) if cache_file.exists() else {}
    groups = []
    for k in keys:
        cl = cache.get(f"taxon/{k}/classification") or []
        groups.append([k, next((a["name"] for a in cl if a["rank"] == "class"), None)])
    missing = sum(g is None for _, g in groups)
    if missing:
        print(f"note: no class for {missing} species (run pipeline/taxonomy.py); they only count in 'all'")
    con.execute("CREATE TABLE grp (specieskey VARCHAR, grp VARCHAR)")
    con.executemany("INSERT INTO grp VALUES (?, ?)", groups)
    con.sql(f"""
        CREATE TEMP VIEW rec AS
        SELECT 'all' AS grp, h3, year, specieskey, n_records FROM {cm}
        UNION ALL
        SELECT g.grp, c.h3, c.year, c.specieskey, c.n_records FROM {cm} c JOIN grp g USING (specieskey)
        WHERE g.grp IS NOT NULL
    """)

    n_species, total = con.sql(f"SELECT count(DISTINCT specieskey), sum(n_records) FROM {cm}").fetchall()[0]
    meta = json.dumps({
        "source": "data/cell_month.parquet (records after the step-2 filters), per group: 'all' and each class",
        "effort": "E_g(c, y) = S_g(c) * T_g(y) / N_g",
        "n_species": n_species, "n_records": int(total),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }).replace("'", "''")
    kv = f"KV_METADATA {{params: '{meta}'}}"
    con.sql(f"""
        COPY (SELECT grp, h3, sum(n_records)::BIGINT AS n_records, count(DISTINCT specieskey)::INTEGER AS n_species
              FROM rec GROUP BY ALL ORDER BY grp, h3)
        TO '{DATA}/effort_space.parquet' (FORMAT parquet, COMPRESSION zstd, {kv})
    """)
    con.sql(f"""
        COPY (SELECT grp, year, sum(n_records)::BIGINT AS n_records FROM rec GROUP BY ALL ORDER BY grp, year)
        TO '{DATA}/effort_time.parquet' (FORMAT parquet, COMPRESSION zstd, {kv})
    """)
    con.sql(f"COPY (FROM grp ORDER BY specieskey) TO '{DATA}/effort_groups.parquet' (FORMAT parquet)")

    print(con.sql(f"""
        SELECT grp, sum(n_records)::BIGINT AS records, count(*) AS cells
        FROM '{DATA}/effort_space.parquet' GROUP BY 1 ORDER BY records DESC LIMIT 8"""))


if __name__ == "__main__":
    main()
