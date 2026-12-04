# marint-naturkart-niva

Code for the marine nature mapping project (Marint Naturkart) 2025–2026: NiN 3.0 main types
(hovedtyper) for the Norwegian coast, built from prediktiv modellering basert på miljøvariabler and
satellittdata, combined with directly mapped datasets.

## Setup

Install the environment with [pixi](https://pixi.prefix.dev/latest/installation/) and log in to
Google Cloud; inputs and results are on `gs://niva-geodata/MarintNaturKart/`.

```bash
pixi install
pixi run install-kernel   # Jupyter kernel with the pixi PROJ/GDAL paths (JupyterHub)
```

## Pipeline

Each notebook has a pixi task that runs it with papermill.

| Step | Notebook | Task | Output |
| --- | --- | --- | --- |
| 01 | [`01_substrat/`](./notebooks/01_substrat/) | `labelling`, `modelling`, `predict`, `postprocess`, `validate` | Substrate (bunntype) raster and probabilities |
| 02 | [`02_light_attenuation`](./notebooks/02_light_attenuation.ipynb) | – | Photic zone from KD490 |
| 03a | [`03a_nisjemodell_raster`](./notebooks/03a_nisjemodell_raster.ipynb) | `nisjemodell-raster` | Niche model polygons |
| 03b | [`03b_nisjemodell_vector`](./notebooks/03b_nisjemodell_vector.ipynb) | `nisjemodell-vector` | `nkm-utbredelsesmodell` |
| 04 | [`04_combine_remote_sensing_habitat`](./notebooks/04_combine_remote_sensing_habitat.ipynb) | `combine-remote-sensing` | Marint naturkart where SeaBee habitat classes modelled by FieldGeo from satellite imagery are combined with nkm-utbredeksemodell|
| 05 | [`05_combine_direct`](./notebooks/05_combine_direct.ipynb) | `combine-direct` | `marint-naturkart-ungridded` |
| 06 | [`06_final_datasets`](./notebooks/06_final_datasets.ipynb) | `final-datasets` | `nkm-nin-hovedtyper` (EEA 1 km grid), GeoPackages |

`rerun-from-raster` and `rerun-from-vector` run 03a/03b through 06.

## Classification rules

The rules are defined in [`mnk/rules.py`](./mnk/rules.py). `pixi run classify-rules` draws them as a
decision tree in [`figures/classify_rules.md`](./figures/classify_rules.md) (Mermaid, with a table of the
direct datasets) and [`figures/classify_rules_samlet.png`](./figures/classify_rules_samlet.png).

## Tests

```bash
pixi run pytest
```

## Visualization

Results at [terriamap.p.niva.no](https://terriamap.p.niva.no/#share=g-229f04a9b2a27b860cd97ef09deca052).
