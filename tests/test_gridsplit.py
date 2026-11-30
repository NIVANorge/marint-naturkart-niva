import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
import pytest
import shapely
from shapely.geometry import box

import mnk.attributes as A
import mnk.gridsplit as G
import mnk.rules as R

CRS = "EPSG:25833"
# Coarse Hilbert cells (~30 units) so many fragments in a grid cell tie on (rute_fkid, _hilbert).
GRID_BOUNDS = (-1e6, -1e6, 1e6, 1e6)
OUT_COLS = [
    "nk_fid", "nk_fragment_id", "opphav_kode", "rute_fkid", "rute_grense",
    "nin_kode_fkid", "NiN_name", "nkm_prosess",
    R.COL_LYS, R.COL_SALINITET, R.COL_SUBSTRAT, R.COL_TOERFALL, R.COL_SA_FA,
    "metode_klassifisering", "nkm_usikkerhetsklasse", *A.USIKKERHET_AXIS_COLS, "metode_usikkerhet", "datakilde",
    "nkm_seabee_klasse",
]


def _grid():
    cells = [(x, y) for x in range(0, 100, 10) for y in range(0, 100, 10)]
    return gpd.GeoDataFrame({"rute_fkid": [f"1kmE{x // 10:04d}N{y // 10:04d}" for x, y in cells]},
                            geometry=[box(x, y, x + 10, y + 10) for x, y in cells], crs=CRS)


def _ungridded(path):
    rng = np.random.default_rng(3)
    n = 120
    x, y = rng.uniform(0, 90, n), rng.uniform(0, 90, n)
    w = rng.choice([0.5, 3, 15, 40], n)
    geoms = [box(a, b, min(a + c, 100), min(b + c, 100)) for a, b, c in zip(x, y, w)]
    data = {c: rng.choice(["a", "b", None], n) for c in A.NIN_FLATE_COLUMNS}
    data["nk_fid"] = [f"NKM-{i:010d}" for i in rng.integers(1, 15, n)]
    for c in ["nkm_usikkerhetsklasse", *A.USIKKERHET_AXIS_COLS]:
        data[c] = pd.array(rng.choice([1, 2, 3], n), dtype="Int64")
    gdf = gpd.GeoDataFrame(data, geometry=geoms, crs=CRS)
    gdf.to_parquet(path, write_covering_bbox=True, row_group_size=9)
    return path


def _old_06(src, grid, tmp):
    """Notebook 06 before the change (in-memory sort over all fragments)."""
    grid_geom = grid.geometry.to_numpy()
    grid_id = grid["rute_fkid"].to_numpy()
    grid_sindex = grid.sindex

    def split_chunk(chunk):
        src_idx, cell_idx = grid_sindex.query(chunk.geometry, predicate="intersects")
        geoms = chunk.geometry.to_numpy()[src_idx]
        cells = grid_geom[cell_idx]
        inside = shapely.contains_properly(cells, geoms) | shapely.covers(cells, geoms)
        out_geom = geoms.copy()
        out_geom[~inside] = shapely.intersection(geoms[~inside], cells[~inside])
        out = chunk.iloc[src_idx].drop(columns="geometry").reset_index(drop=True)
        out["rute_fkid"] = grid_id[cell_idx]
        out["rute_grense"] = ~inside
        out = gpd.GeoDataFrame(out, geometry=out_geom, crs=CRS)
        out = out.explode(index_parts=False)
        out = out[(out.geom_type == "Polygon") & ~out.geometry.is_empty]
        return out.reset_index(drop=True)

    Path(tmp).mkdir()
    pf_in = pq.ParquetFile(src)
    in_cols = [c for c in pf_in.schema_arrow.names if c != "bbox"]
    parts = []
    for bi, batch in enumerate(pf_in.iter_batches(batch_size=50, columns=in_cols)):
        tb = pa.Table.from_batches([batch])
        gm = shapely.from_wkb(tb.column("geometry").to_pandas().to_numpy())
        chunk = gpd.GeoDataFrame(tb.drop_columns(["geometry"]).to_pandas(), geometry=gm, crs=CRS)
        chunk["geometry"] = shapely.make_valid(chunk.geometry.to_numpy())
        out = split_chunk(chunk)
        out["_hilbert"] = out.geometry.hilbert_distance(total_bounds=GRID_BOUNDS)
        part = Path(tmp) / f"part_{bi:05d}.parquet"
        out.to_parquet(part)
        parts.append(part)
    table = ds.dataset([str(p) for p in parts], format="parquet").to_table()
    idx = pc.sort_indices(table, sort_keys=[("rute_fkid", "ascending"), ("_hilbert", "ascending")])
    nk_fid = table.column("nk_fid").take(idx).to_pandas()
    frag = (nk_fid.groupby(nk_fid).cumcount() + 1).map("{:04d}".format)
    table = table.take(idx).append_column("nk_fragment_id", pa.array(nk_fid.str.cat(frag, sep="-").to_numpy()))
    return table.select(OUT_COLS + ["geometry"])


def _run_new(tmp_path, src, grid, processes, prefix):
    grid_path = G.prepare_grid(grid, tmp_path / "grid.parquet")
    parts = G.split_chunked(str(src), grid_path, tmp_path / f"parts_{processes}", grid_bounds=GRID_BOUNDS,
                            batch_rows=20, processes=processes, crs=CRS, prefix=prefix, progress=False)
    out = tmp_path / f"out_{processes}.parquet"
    n = G.write_sorted(parts, out, OUT_COLS, crs=CRS, progress=False)
    return out, n


@pytest.mark.parametrize("processes", [1, 2])
def test_same_rows_order_and_fragment_ids_as_before(tmp_path, processes):
    src = _ungridded(tmp_path / "ungridded.parquet")
    grid = _grid()
    ref = _old_06(src, grid, tmp_path / "old")
    out, n = _run_new(tmp_path, src, grid, processes, prefix=8)
    got = pq.read_table(out)
    assert n == ref.num_rows == got.num_rows
    for col in ["nk_fragment_id", "nk_fid", "rute_fkid", "rute_grense", "datakilde", "nkm_usikkerhet_lys"]:
        assert got.column(col).to_pylist() == ref.column(col).to_pylist(), col
    assert got.column("geometry").to_pylist() == ref.column("geometry").to_pylist()
    # the data really exercise ties, multi-block nk_fids and several blocks
    fids = pd.DataFrame({"fid": got.column("nk_fid").to_pylist(), "cell": got.column("rute_fkid").to_pylist()})
    assert fids.groupby("fid")["cell"].agg(lambda c: c.str[:8].nunique()).max() > 1
    assert fids["cell"].str[:8].nunique() > 5
    hil = gpd.GeoSeries(shapely.from_wkb(got.column("geometry").to_pylist())).hilbert_distance(total_bounds=GRID_BOUNDS)
    assert pd.DataFrame({"c": fids["cell"], "h": hil}).duplicated().sum() > 10
    assert G.check_fragment_ids(out) == n


def test_output_reads_as_geoparquet(tmp_path):
    src = _ungridded(tmp_path / "ungridded.parquet")
    out, n = _run_new(tmp_path, src, _grid(), 1, prefix=7)
    gdf = gpd.read_parquet(out)
    assert len(gdf) == n and gdf.crs.to_epsg() == 25833
    assert list(gdf.columns) == [*OUT_COLS, "geometry"]
    assert json.loads(pq.read_schema(out).metadata[b"geo"])["columns"]["geometry"]["geometry_types"] == ["Polygon"]
    assert gdf["nk_fragment_id"].is_unique


def test_check_fragment_ids_catches_a_swap(tmp_path):
    src = _ungridded(tmp_path / "ungridded.parquet")
    out, _ = _run_new(tmp_path, src, _grid(), 1, prefix=8)
    t = pq.read_table(out)
    ids = t.column("nk_fragment_id").to_pylist()
    fid = t.column("nk_fid").to_pylist()
    i = next(i for i in range(len(fid)) if fid.count(fid[i]) > 1)
    j = next(j for j in range(i + 1, len(fid)) if fid[j] == fid[i])
    ids[i], ids[j] = ids[j], ids[i]
    bad = tmp_path / "bad.parquet"
    pq.write_table(t.set_column(t.schema.get_field_index("nk_fragment_id"), "nk_fragment_id",
                                pa.array(ids, pa.string())), bad)
    with pytest.raises(AssertionError, match="nk_fragment_id"):
        G.check_fragment_ids(bad)


def test_fragment_numbers_continue_across_calls():
    c = G._Counter()
    assert c.take(np.array([5, 3, 5])).tolist() == [1, 1, 2]
    assert c.take(np.array([5, 2_000_000, 3])).tolist() == [3, 1, 2]
