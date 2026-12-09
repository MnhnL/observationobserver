# observationobserver

Watch species spread, or retreat, across the globe over time, using GBIF occurrence records.
Each species' records are binned into H3 hexagons by month, and a browser viewer animates where
the species has been recorded. It can also draw advancing and retreating range fronts and mark when
the species reached major ports and airports.

![Eurasian collared dove, 1995](docs/collared-dove.png)
![Harlequin ladybird, 2015, with fronts and occupied area](docs/harlequin-fronts.png)

## Usage

Set up the environment and download the viewer's libraries and basemap once:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/vendor.py
```

Choose the species, GBIF snapshot, quality filters and H3 resolution in `config.yaml`, then
run pipeline a, the viewer's data:

```sh
.venv/bin/python pipeline/a01_extract.py   # raw records from the GBIF S3 snapshot → data/obs/
.venv/bin/python pipeline/a02_taxonomy.py  # group names and selector sections (optional)
.venv/bin/python pipeline/a03_distill.py   # filtered, binned → data/cell_month.parquet, data/taxa.parquet
```

a01 is incremental: after you add a taxon to `config.yaml`, it scans only for the new taxon.
An interrupted run resumes where it stopped. a03 is fast, so rerun it after changing
filters or the resolution.

Serve the repository root and open the viewer:

```sh
python3 -m http.server 8000
# → http://localhost:8000/web/
```

Pick a taxon, then press play (or Space) or drag the timeline. *Display* sets colouring,
fronts and points of interest. *Advanced* sets what counts as presence in a cell (minimum
records, days or months) and when a cell counts as lost. Shift-click the map to see the first
record within 250 km of that point.

### Early warning

Ranks every species recorded near a region (`ews.region` in `config.yaml`, a country) but not
in it yet, by how much its recent records resemble the approach of known invasive species.
Pipeline b runs it for each new monthly GBIF snapshot (set `snapshot` in `config.yaml` first).
Run it before pipeline a, so that a01 extracts the warned species in the same scan:

```sh
.venv/bin/python pipeline/b01_ingest.py    # all species within ews.ingest_radius_km, per cell and year (~20 min at 700 km; longer at 1500 km)
.venv/bin/python pipeline/b02_train.py     # learn the ranking (~1 min)
.venv/bin/python pipeline/b03_warn.py      # top ews.top_n species → data/ews/warnings.json
```

Features: occupied cells in distance rings around the region, the nearest one, change since
the previous 3-year window, how long the species has been recorded nearby, and recording effort.
A logistic regression is trained on stand-in regions (a sample of `ews.training_regions` cells
within `ews.training_radius_km`). It separates arrivals of the taxa with status invading/expanding from
a sample of all other species. Tested on held-out species, a top-20 list caught 14% of invasive
arrivals, a median of 2 years ahead. Most listed species are natives that haven't been recorded
in the region yet, so treat the list as a triage list.

The viewer outlines the region and lists the species. Rerun a01-a03 to add them to the
map; they appear in the selector under *Early warning*.

## Tech stack

- **Data:** [GBIF](https://www.gbif.org/) occurrence snapshot on AWS Open Data, read directly from S3
  as Parquet. Taxon keys and group names come from Catalogue of Life XR (ChecklistBank API).
- **Pipeline:** Python with [DuckDB](https://duckdb.org/) and its `h3` community extension.
  Outputs are Parquet files, with provenance stored in the file metadata.
  [scikit-learn](https://scikit-learn.org/) for the early warning model. Region polygons come
  from Natural Earth.
- **Viewer:** a static page with no build step. [DuckDB-WASM](https://github.com/duckdb/duckdb-wasm)
  queries the Parquet files in the browser, [deck.gl](https://deck.gl/) draws the H3 cells on a
  [MapLibre](https://maplibre.org/) globe and [h3-js](https://github.com/uber/h3-js) handles
  cell geometry. Species photos come from Wikidata/Wikimedia Commons.
- **Offline:** `scripts/vendor.py` stores every library and a
  [Natural Earth](https://www.naturalearthdata.com/) basemap in `web/vendor/`, so the viewer
  needs no internet connection except for species photos.
