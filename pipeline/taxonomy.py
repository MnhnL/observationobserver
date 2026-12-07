"""Per configured taxon, for the viewer: a group name (a higher taxon with an English name from
Catalogue of Life XR via the ChecklistBank API, e.g. Aedes caspius -> Culicidae "Mosquitoes") and a
category, the section of the species selector (config `categories`: nearest listed ancestor).
`group_names` in config.yaml (ancestor scientific name -> English name) overrides the automatic
choice: the first English name of the nearest family-or-higher taxon.

Output: data/taxonomy.parquet, joined into taxa.parquet by step 2. API answers are cached in
data/taxonomy_cache.json, so reruns only query new taxa.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import duckdb
import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CACHE = DATA / "taxonomy_cache.json"
COL = "https://api.checklistbank.org/dataset/3LXR"  # latest COL XR release
# some APIs throttle Python's default User-Agent
UA = {"User-Agent": "observationobserver/0.1 (biodiversity visualisation)"}


def fetch(url: str, **params) -> bytes:
    """GET with retries on HTTP 429/503, honouring Retry-After."""
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(8):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                raise
            wait = int(e.headers.get("Retry-After") or 10 * (attempt + 1))
            print(f"  rate-limited, waiting {wait}s", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"giving up on {url}")


def main() -> None:
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    curated = cfg.get("group_names") or {}
    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}

    def cached(key: str, compute):
        if key not in cache:
            cache[key] = compute()
            CACHE.write_text(json.dumps(cache))  # keep progress if interrupted
        return cache[key]

    def col(path: str):
        return cached(path, lambda: json.loads(fetch(f"{COL}/{path}")))

    def group(key: str):
        # classification is root-first; walk from the nearest ancestor upwards
        ancestors = [a for a in reversed(col(f"taxon/{key}/classification")) if a["id"] != key]
        for a in ancestors:
            if a["name"] in curated:
                return a["name"], a["rank"], curated[a["name"]]
        # genus-level English names in COL are often obscure coinages, so start at family
        ranks = [a["rank"] for a in ancestors]
        for a in ancestors[ranks.index("family") if "family" in ranks else 0:]:
            eng = [v["name"] for v in col(f"taxon/{a['id']}/vernacular") if v.get("language") in ("eng", "en")]
            if eng:
                return a["name"], a["rank"], eng[0][0].upper() + eng[0][1:]
        return None, None, None

    categories = list((cfg.get("categories") or {}).items())  # [(name, [ancestor names])], in order

    def category(t):
        """(name, position) of the species-selector section: a `category:` field on the taxon, else
        the section listing its nearest ancestor; (None, None) if none matches."""
        names = [c for c, _ in categories]
        if t.get("category"):
            return t["category"], names.index(t["category"]) if t["category"] in names else len(names)
        for a in reversed(col(f"taxon/{t['key']}/classification")):
            for i, (c, ancestors) in enumerate(categories):
                if a["name"] in ancestors:
                    return c, i
        return None, None

    rows = []
    for t in cfg["taxa"]:
        key = str(t["key"])
        g, c = group(key), category(t)
        rows.append([key, *g, *c])
        print(f"{t['name']:28s} {c[0] or '-':22s} {g[2] or '-'}")

    con = duckdb.connect()
    con.execute("""CREATE TABLE tx (specieskey VARCHAR, group_name VARCHAR, group_rank VARCHAR,
                   group_vernacular VARCHAR, category VARCHAR, category_order INTEGER)""")
    con.executemany("INSERT INTO tx VALUES (?, ?, ?, ?, ?, ?)", rows)
    con.sql(f"COPY (FROM tx ORDER BY specieskey) TO '{DATA}/taxonomy.parquet' (FORMAT parquet)")
    print(f"{sum(r[1] is not None for r in rows)} of {len(rows)} taxa with group, "
          f"{sum(r[4] is not None for r in rows)} with category")


if __name__ == "__main__":
    main()
