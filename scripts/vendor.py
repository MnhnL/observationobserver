"""Download every external asset of the viewer into web/vendor/, so it runs without internet.

- JS/CSS libraries (MapLibre, h3-js, deck.gl)
- DuckDB-WASM: its ESM build from jsDelivr (+esm), following and rewriting the imports it pulls
  in from other packages (apache-arrow, ...), plus the worker and .wasm (exception-handling
  build only, supported by all current browsers)
- DuckDB's parquet extension (otherwise fetched from extensions.duckdb.org on first use)
- basemap: Natural Earth 1:50m land, lakes and country boundary lines as GeoJSON

Run once (and again after changing a version): .venv/bin/python scripts/vendor.py
"""

import re
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "web" / "vendor"
CDN = "https://cdn.jsdelivr.net"

MAPLIBRE = "5.24.1"
H3 = "4.5.0"
DECK = "9.4.2"
DUCKDB = "1.33.1-dev57.0"
DUCKDB_CORE = "v1.5.4"  # DuckDB version inside that WASM build (extension path)
NE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson"

FILES = {
    "maplibre-gl.js": f"{CDN}/npm/maplibre-gl@{MAPLIBRE}/dist/maplibre-gl.js",
    "maplibre-gl.css": f"{CDN}/npm/maplibre-gl@{MAPLIBRE}/dist/maplibre-gl.css",
    "h3-js.umd.js": f"{CDN}/npm/h3-js@{H3}/dist/h3-js.umd.js",
    "deck.gl.min.js": f"{CDN}/npm/deck.gl@{DECK}/dist.min.js",
    "duckdb/duckdb-browser-eh.worker.js": f"{CDN}/npm/@duckdb/duckdb-wasm@{DUCKDB}/dist/duckdb-browser-eh.worker.js",
    "duckdb/duckdb-eh.wasm": f"{CDN}/npm/@duckdb/duckdb-wasm@{DUCKDB}/dist/duckdb-eh.wasm",
    # parquet support is an extension DuckDB-WASM loads on first use; app.js points the
    # extension repository at vendor/duckdb/extensions
    f"duckdb/extensions/{DUCKDB_CORE}/wasm_eh/parquet.duckdb_extension.wasm":
        f"https://extensions.duckdb.org/{DUCKDB_CORE}/wasm_eh/parquet.duckdb_extension.wasm",
    "basemap/land.geojson": f"{NE}/ne_50m_land.geojson",
    "basemap/lakes.geojson": f"{NE}/ne_50m_lakes.geojson",
    "basemap/borders.geojson": f"{NE}/ne_50m_admin_0_boundary_lines_land.geojson",
}


def fetch(url: str) -> bytes:
    # extensions.duckdb.org rejects Python's default User-Agent
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; vendor-script)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def save(rel: str, data: bytes) -> None:
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    print(f"{len(data) / 1e6:8.2f} MB  {rel}")


# jsDelivr +esm modules import each other by absolute paths like "/npm/apache-arrow@17.0.0/+esm".
ESM_IMPORT = re.compile(r'"(/npm/[^"]+?)"')


def esm_name(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]+", "_", path.strip("/")) + ".js"


def vendor_esm(entry: str) -> str:
    """Download an +esm module and everything it imports into esm/; return the entry's file name."""
    todo, done = [entry], set()
    while todo:
        path = todo.pop()
        if path in done:
            continue
        done.add(path)
        src = fetch(CDN + path).decode()
        deps = sorted(set(ESM_IMPORT.findall(src)))
        for d in deps:
            src = src.replace(f'"{d}"', f'"./{esm_name(d)}"')
        todo += deps
        save(f"esm/{esm_name(path)}", src.encode())
    return esm_name(entry)


def main() -> None:
    for rel, url in FILES.items():
        save(rel, fetch(url))
    entry = vendor_esm(f"/npm/@duckdb/duckdb-wasm@{DUCKDB}/+esm")
    # stable import path for app.js
    save("esm/duckdb-wasm.js", f'export * from "./{entry}";\n'.encode())


if __name__ == "__main__":
    main()
