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

### Using the viewer

- **Left panel:** pick a species. Its picture is shown, with **W** next to the selector for its
  Wikipedia article. The *Early warning* list below it is clickable once the warned species are
  in the viewer data.
- **Bottom bar:** play/pause, the timeline with records per month (and per year, lighter, behind),
  the current month, and the playback speed (0.25–8 years per second). Click the histogram or
  drag the slider to jump.
- **Right panel**, one section per topic. A closed section's heading shows its current settings.
  - *Cells:* show or hide, colour by (age, first appearance, records, fixed), palette, legend,
    fade-out (from cumulative to current year only), flash for newly appearing cells.
  - *Fronts:* advancing (red) and retreating (blue) range edges, the occupied area as a fill,
    and how many years without records before a cell counts as lost.
  - *Points of interest:* major container ports and airports, optionally only once the species
    has reached them.
  - *Map:* backdrop opacity, globe or flat.
  - *Data:* what counts as presence in a cell and year (minimum records, days, months), and
    whether records without a month are spread over their year.
- **Keys** (whatever has focus): Space plays or pauses, ←/→ steps a month, Shift+←/→ a year.
- **Shift-click** the map to find the first record within 250 km of that point. The timeline jumps
  to a year before it.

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

## Data sources

| Source | Used for | Licence |
|---|---|---|
| [GBIF](https://www.gbif.org/) occurrence snapshot on [AWS Open Data](https://registry.opendata.aws/gbif/) (`snapshot` in `config.yaml`) | All records: the map, the histogram, the early warning | Per record: CC0, CC BY or CC BY-NC. Cite as in GBIF's [citation guidelines](https://www.gbif.org/citation-guidelines) |
| [Catalogue of Life](https://www.catalogueoflife.org/) XR, via [ChecklistBank](https://www.checklistbank.org/) | Taxon keys (GBIF `specieskey`), group names, selector sections | CC BY 4.0 |
| [List of invasive alien species of Union concern](https://www.gbif.org/dataset/79d65658-526c-4c78-9d24-1870d67f8439) (INBO, on GBIF) | 89 of the taxa in `config.yaml` | CC0 |
| [Natural Earth](https://www.naturalearthdata.com/) 1:50m | Basemap, the early warning region's outline | Public domain |
| [Wikidata](https://www.wikidata.org/) and [Wikimedia Commons](https://commons.wikimedia.org/) | Species pictures (credit and licence under each) and Wikipedia links, looked up live | Wikidata CC0; pictures per file |
| Wikipedia: [busiest container ports](https://en.wikipedia.org/wiki/List_of_busiest_container_ports), [busiest airports by passengers](https://en.wikipedia.org/wiki/List_of_busiest_airports_by_passenger_traffic) (2025) | Points of interest | CC BY-SA 4.0 |
| Natural Earth, Wikidata, [OurAirports](https://ourairports.com/data/) | Port and airport coordinates | Public domain / CC0 |

The viewer lists these under *Data sources*, with the snapshot and processing date of the
data it shows.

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
