"""Early warning, b02: learn the warning rule from the taxa in config.yaml with status invading or
expanding → data/ews/model.json.

Examples: around cells within ews.training_radius_km of the region (with >= 1000 records of any
species; a random sample of ews.training_regions of them), an H3 disk of about the region's number
of cells serves as a stand-in region. For each training
species, stand-in region and year t (with a full horizon of data after it) where the species is
not yet in the region but occupies a cell within the rings, the label is whether it is first
recorded there within ews.horizon_years.

Negatives also come from a random sample of the other species (ews.background_species), weighted
up to all of them: their first records in a region are mostly detections of natives, which the
model has to tell apart from invasions.

Model: logistic regression on ews.features (default: all of ews.FEATURES). Evaluated with species held out (5 folds by species):
for each stand-in region and year, all species are ranked, and an arrival of a training species
counts as warned if the species was among the top ews.top_n in a year of the horizon before it.
"""

import json
from datetime import datetime, timezone

import numpy as np
import yaml
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

import ews


def main() -> None:
    cfg = yaml.safe_load((ews.ROOT / "config.yaml").read_text())
    e = cfg["ews"]
    h, w = int(e["horizon_years"]), int(e["window"])
    feats = list(e.get("features") or ews.FEATURES)
    if unknown := set(feats) - set(ews.FEATURES):
        raise SystemExit(f"ews.features: unknown {sorted(unknown)}; known: {ews.FEATURES}")
    cy = ews.snapshot_dir(cfg) / "cell_year.parquet"
    if not cy.exists():
        raise SystemExit(f"{cy} missing: run pipeline/b01_ingest.py first")
    train = sorted({str(t["key"]) for t in cfg["taxa"] if t.get("status") in ("invading", "expanding")})
    t_from, t_to = int(cfg["min_year"]) + 2 * w - 1, int(cfg["snapshot"][:4]) - 1 - h

    con = ews.connect(cfg)
    con.sql(f"CREATE VIEW cy AS SELECT * FROM '{cy}'")
    region = ews.region_cells(con, cfg)
    ews.cells_within(con, cfg, region, float(e["training_radius_km"]), "near")
    # stand-in regions: disks around those cells with records, about the size of the region
    k = ews.disk_k(len(region))
    n_regions = int(e.get("training_regions", 10**9))
    con.sql(f"""
        CREATE TEMP TABLE centres AS
        SELECT h3 FROM near WHERE h3 IN (SELECT h3 FROM cy GROUP BY h3 HAVING sum(n_records) >= 1000)
        ORDER BY hash(h3, 42) LIMIT {n_regions}""")
    con.sql(f"CREATE TEMP TABLE roi_cells AS SELECT h3 AS roi, unnest(h3_grid_disk(h3, {k})) AS cell FROM centres")
    con.sql("CREATE TEMP TABLE rois AS SELECT DISTINCT roi FROM roi_cells")
    ews.pairs_for(con, cfg, "roi_cells", "pairs")
    keys = ", ".join(f"'{k}'" for k in train)
    # background: a random sample of the other species recorded in the training area; weighted up
    # to all of them, so that scores and the warning burden reflect the whole species mix
    con.sql(f"""CREATE TEMP TABLE others AS SELECT DISTINCT specieskey FROM cy
                WHERE h3 IN (SELECT h3 FROM pairs) AND specieskey NOT IN ({keys})""")
    n_others = con.sql("SELECT count(*) FROM others").fetchall()[0][0]
    # random but repeatable samples (USING SAMPLE with a seed varies with multithreading)
    con.sql(f"CREATE TEMP TABLE background AS FROM others ORDER BY hash(specieskey, 42) LIMIT {int(e['background_species'])}")
    n_bg = con.sql("SELECT count(*) FROM background").fetchall()[0][0]
    ews.features(con, cfg, "pairs", f"specieskey IN ({keys}) OR specieskey IN (SELECT specieskey FROM background)",
                 t_from, t_to, "x")
    # positive: a training species first recorded in the stand-in region within the horizon
    con.sql(f"""ALTER TABLE x ADD COLUMN y BOOLEAN;
                UPDATE x SET y = specieskey IN ({keys}) AND coalesce(first_in <= t + {h}, false)""")

    cols = ", ".join(feats)
    order = "ORDER BY specieskey, roi, t"
    X = np.array(con.sql(f"SELECT {cols} FROM x {order}").fetchall(), dtype=float)
    meta = con.sql(f"SELECT specieskey, roi, t, first_in, y FROM x {order}").fetchall()
    y = np.array([m[4] for m in meta])
    groups = np.array([m[0] for m in meta])
    is_train = np.isin(groups, train)
    weight = np.where(is_train, 1.0, n_others / max(n_bg, 1))
    n_rois = con.sql("SELECT count(*) FROM rois").fetchall()[0][0]
    print(f"{len(train)} training species + {n_bg:,} background species (of {n_others:,}), {n_rois} stand-in "
          f"regions, years {t_from}-{t_to}: {len(y):,} examples, {int(y.sum()):,} positive")

    def model():
        return make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000))

    # out-of-fold scores, species held out
    oof = np.zeros(len(y))
    for tr, te in GroupKFold(n_splits=5).split(X, y, groups):
        oof[te] = model().fit(X[tr], y[tr], logisticregression__sample_weight=weight[tr]).predict_proba(X[te])[:, 1]

    # all arrivals in stand-in regions in the evaluated years, including jumps with no record nearby before
    n_arrivals = con.sql(f"""SELECT count(*) FROM _first SEMI JOIN rois USING (roi)
                             WHERE specieskey IN ({keys}) AND first_in BETWEEN {t_from + 1} AND {t_to + h}""").fetchall()[0][0]
    # simulated top-N lists: per stand-in region and year, all eligible species ranked by held-out
    # score (a background species counts as `weight` species); an arrival is warned if the species
    # made the list in a year of the horizon before it
    roi_t = np.array([hash((m[1], m[2])) for m in meta])
    order_ = np.lexsort((-oof, roi_t))
    cum = np.cumsum(weight[order_])
    starts = np.r_[0, np.flatnonzero(roi_t[order_][1:] != roi_t[order_][:-1]) + 1]
    rank = np.empty(len(y))  # weighted rank before this row within its (roi, t), 0-based
    seg = np.repeat(starts, np.diff(np.r_[starts, len(order_)]))
    rank[order_] = cum - weight[order_] - (cum[seg] - weight[order_][seg])

    def warned(n):
        """arrival events → year of the first warning, for a list of the top n species"""
        first: dict[tuple, int] = {}
        for (s, roi, t, first_in, yy), r in zip(meta, rank):
            if yy and r < n:
                first[(s, roi, first_in)] = min(first.get((s, roi, first_in), t), t)
        return first

    top = warned(int(e["top_n"]))
    leads = [first_in - t for (s, roi, first_in), t in top.items()]
    metrics = {
        "examples": int(len(y)), "positives": int(y.sum()), "arrivals": n_arrivals,
        "auc": round(float(roc_auc_score(y, oof, sample_weight=weight)), 3),
        "top_n": int(e["top_n"]),
        "arrivals_warned": round(len(top) / n_arrivals, 3),
        "median_lead_years": float(np.median(leads)) if leads else None,
        "arrivals_warned_by_list_length": {n: round(len(warned(n)) / n_arrivals, 3) for n in (5, 20, 100, 500)},
    }

    final = model().fit(X, y, logisticregression__sample_weight=weight)
    sc, lr = final.named_steps["standardscaler"], final.named_steps["logisticregression"]
    out = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "snapshot": cfg["snapshot"], "ews": e, "training_species": train,
        "features": feats, "mean": sc.mean_.tolist(), "scale": sc.scale_.tolist(),
        "coef": lr.coef_[0].tolist(), "intercept": float(lr.intercept_[0]),
        "metrics": metrics,
    }
    (ews.EWS / "model.json").write_text(json.dumps(out, indent=2))

    con.close()
    print("held-out (by species):", json.dumps(metrics, indent=2))
    print("standardised coefficients:")
    for f, c in sorted(zip(feats, out["coef"]), key=lambda x: -abs(x[1])):
        print(f"  {f:14s} {c:+.2f}")


if __name__ == "__main__":
    main()
