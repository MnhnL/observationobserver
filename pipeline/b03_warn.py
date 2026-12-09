"""Early warning, b03: score every species near the region that has no record in it yet, with the
model from b02_train.py → data/ews/<snapshot>/warnings.json (and data/ews/warnings.json, the latest).

The year t is the snapshot's year (its records up to the snapshot date). The warnings are the
ews.top_n species with the highest scores; `new` marks those the previous snapshot didn't list.
"""

import json
import shutil
from datetime import datetime, timezone

import yaml

import ews

def main() -> None:
    cfg = yaml.safe_load((ews.ROOT / "config.yaml").read_text())
    e = cfg["ews"]
    out = ews.snapshot_dir(cfg)
    cy = out / "cell_year.parquet"
    if not cy.exists():
        raise SystemExit(f"{cy} missing: run pipeline/b01_ingest.py first")
    if not (ews.EWS / "model.json").exists():
        raise SystemExit("data/ews/model.json missing: run pipeline/b02_train.py first")
    model = json.loads((ews.EWS / "model.json").read_text())
    if model["ews"] != e:
        print("warning: config.yaml ews settings differ from the model's, rerun pipeline/b02_train.py")
    t = int(cfg["snapshot"][:4])

    con = ews.connect(cfg)
    con.sql(f"CREATE VIEW cy AS SELECT * FROM '{cy}'")
    region = ews.region_cells(con, cfg)
    con.execute("CREATE TEMP TABLE roi_cells AS SELECT 0 AS roi, unnest(?::UBIGINT[]) AS cell", [region])
    ews.pairs_for(con, cfg, "roi_cells", "pairs")
    ews.features(con, cfg, "pairs", "true", t, t, "x")
    rel = con.sql(f"""
        SELECT x.*, s.species, s.kingdom, s.class,
               (SELECT max(year) FROM cy WHERE cy.specieskey = x.specieskey
                  AND h3 IN (SELECT h3 FROM pairs WHERE dist_km = x.dist_km)) AS last_year_nearest
        FROM x LEFT JOIN '{out}/species.parquet' s USING (specieskey)
    """)
    cols, rows = rel.columns, rel.fetchall()
    rows = [dict(zip(cols, r)) for r in rows]
    for r, p in zip(rows, ews.score(rows, model)):
        r["score"] = p
    rows.sort(key=lambda r: -r["score"])

    prev = sorted((p for p in ews.EWS.glob("*/warnings.json") if p.parent.name < cfg["snapshot"]),
                  key=lambda p: p.parent.name)
    before = {w["specieskey"] for w in json.loads(prev[-1].read_text())["warnings"]} if prev else set()
    config_keys = {str(x["key"]) for x in cfg["taxa"]}

    def entry(r):
        return {
            "specieskey": r["specieskey"], "name": r["species"], "kingdom": r["kingdom"], "class": r["class"],
            "score": round(r["score"], 4),
            "nearest_km": round(r["dist_km"]), "last_year_nearest": r["last_year_nearest"],
            "first_year_nearby": r["first_near"],
            "approach_km_per_year": round(r["approach"] * 100 / int(e["window"]), 1),
            "cells_recent": [r["n1"], r["n2"], r["n3"]], "cells_before": r["n_before"],
            "new": r["specieskey"] not in before and bool(prev), "in_config": r["specieskey"] in config_keys,
        }

    warned = [entry(r) for r in rows[:int(e["top_n"])]]
    report = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "snapshot": cfg["snapshot"], "year": t, "region": e["region"], "rings_km": e["rings_km"],
        "model_metrics": model["metrics"], "species_scored": len(rows), "warnings": warned,
    }
    (out / "warnings.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    shutil.copy(out / "warnings.json", ews.EWS / "warnings.json")

    print(f"{len(rows):,} species near {e['region']} without records in it scored; "
          f"top {len(warned)}:")
    for w in warned:
        print(f"  {w['score']:.3f} {'NEW ' if w.get('new') else '    '}{w['name']:32s} {w['class'] or '':16s} "
              f"nearest {w['nearest_km']:>4} km ({w['last_year_nearest']}), nearby since {w['first_year_nearby']}, "
              f"approach {w['approach_km_per_year']:+.0f} km/yr, cells {w['cells_recent']}")


if __name__ == "__main__":
    main()
