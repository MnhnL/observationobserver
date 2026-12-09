"""Bookkeeping for extract runs in data/obs/<run>/ (shared by a01 and a03).

A run folder holds part-NNNN.parquet files, a run.json {snapshot, min_year, keys} and a
_DONE marker once complete. A completed run is usable if it is for the configured snapshot
and its cutoff reaches back at least as far as the configured min_year.
"""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OBS = ROOT / "data" / "obs"
WARNINGS = ROOT / "data" / "ews" / "warnings.json"


def load_config() -> dict:
    """config.yaml, with the species of the latest early warnings (data/ews/warnings.json) added to
    `taxa` in the section "Early warning", so a01-a03 extract them for the viewer."""
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    if WARNINGS.exists():
        known = {str(t["key"]) for t in cfg["taxa"]}
        cfg["taxa"] += [{"key": w["specieskey"], "name": w["name"], "category": "Early warning"}
                        for w in json.loads(WARNINGS.read_text())["warnings"] if w["specieskey"] not in known]
    return cfg


def usable_runs(cfg: dict) -> dict[Path, list[str]]:
    """Completed, usable runs → their taxon keys."""
    runs = {}
    for d in sorted(OBS.glob("*/")):
        meta = d / "run.json"
        if (d / "_DONE").exists() and meta.exists():
            m = json.loads(meta.read_text())
            if m["snapshot"] == cfg["snapshot"] and m["min_year"] <= cfg["min_year"]:
                runs[d] = m["keys"]
    return runs


def config_keys(cfg: dict) -> list[str]:
    """Configured taxon keys as strings (YAML would read an all-digit key like 67889 as an int)."""
    return sorted({str(t["key"]) for t in cfg["taxa"]})


def sources(cfg: dict) -> dict[Path, list[str]]:
    """For each configured taxon, one usable run to read it from (run → keys to read there),
    so a taxon extracted by several runs is never counted twice."""
    out: dict[Path, list[str]] = {}
    for key in config_keys(cfg):
        run = next((d for d, keys in usable_runs(cfg).items() if key in keys), None)
        if run is not None:
            out.setdefault(run, []).append(key)
    return out


def missing_keys(cfg: dict) -> list[str]:
    covered = {k for keys in usable_runs(cfg).values() for k in keys}
    return sorted(set(config_keys(cfg)) - covered)


def sql_list(values: list[str]) -> str:
    return "[" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + "]"


def quality_filter(cfg: dict) -> str:
    """SQL condition on GBIF occurrence columns for the quality filters in config.yaml `filters`
    and the year range min_year .. snapshot year (shared by a03 and the early warning ingest b01)."""
    f = cfg["filters"]
    return f"""
        occurrencestatus IN (SELECT unnest({sql_list(f['occurrence_status'])}))
        AND basisofrecord NOT IN (SELECT unnest({sql_list(f['exclude_basis_of_record'])}))
        AND NOT list_has_any(coalesce(issue, []), {sql_list(f['exclude_issues'])})
        AND decimallatitude IS NOT NULL AND decimallongitude IS NOT NULL
        AND NOT (decimallatitude = 0 AND decimallongitude = 0)
        AND (coordinateuncertaintyinmeters IS NULL
             OR coordinateuncertaintyinmeters <= {float(f['max_coordinate_uncertainty_m'])})
        AND year BETWEEN {int(cfg['min_year'])} AND {int(cfg['snapshot'][:4])}"""
