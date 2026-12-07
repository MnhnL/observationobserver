"""Bookkeeping for extract runs in data/obs/<run>/ (shared by steps 1 and 2).

A run folder holds part-NNNN.parquet files, a run.json {snapshot, min_year, keys} and a
_DONE marker once complete. A completed run is usable if it is for the configured snapshot
and its cutoff reaches back at least as far as the configured min_year.
"""

import json
from pathlib import Path

OBS = Path(__file__).resolve().parent.parent / "data" / "obs"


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
