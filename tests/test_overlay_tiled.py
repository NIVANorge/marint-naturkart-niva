import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

import mnk.attributes as A
import mnk.rules as R
from mnk.utils import write_geoparquet
from mnk.vectorize import overlay_update, overlay_update_tiled

CRS = "EPSG:25833"


def set_v_from_k(pieces):
    """Module-level so spawned worker processes can import it."""
    return pieces.assign(v=pieces["k"])


def _data():
    rng = np.random.default_rng(4)
    cells = [box(x, y, x + 7, y + 7) for x in range(0, 70, 7) for y in range(0, 42, 7)]
    cells += [box(-5, 10, 75, 12)]  # long strip crossing every tile
    base = gpd.GeoDataFrame({"v": np.arange(len(cells))}, geometry=cells, crs=CRS)
    x, y = rng.uniform(0, 65, 25), rng.uniform(0, 38, 25)
    w, h = rng.uniform(2, 12, 25), rng.uniform(2, 12, 25)
    mask = gpd.GeoDataFrame({"k": 1000 + np.arange(25)},
                            geometry=[box(a, b, a + c, b + d) for a, b, c, d in zip(x, y, w, h)], crs=CRS)
    return base, mask


def _signature(gdf):
    return sorted(zip(gdf["v"].tolist(), np.round(gdf.area, 6).tolist()))


@pytest.mark.parametrize("processes", [1, 2])
def test_tiled_equals_single_overlay(tmp_path, processes):
    base, mask = _data()
    ref = overlay_update(base, mask, set_v_from_k)
    parts = overlay_update_tiled(base, mask, set_v_from_k, tmp_path / "parts", tile_size=20,
                                 processes=processes, progress=False)
    tiled = gpd.GeoDataFrame(pd.concat([gpd.read_parquet(p) for p in parts], ignore_index=True), crs=CRS)
    assert len(parts) > 4
    assert _signature(tiled) == _signature(ref)
    assert tiled.area.sum() == pytest.approx(ref.area.sum())


def test_tiled_respects_where(tmp_path):
    base, mask = _data()
    where = (base["v"] % 2 == 0).to_numpy()
    ref = overlay_update(base, mask, set_v_from_k, where=where)
    parts = overlay_update_tiled(base, mask, set_v_from_k, tmp_path, where=where, tile_size=25,
                                 processes=1, progress=False)
    tiled = pd.concat([gpd.read_parquet(p) for p in parts], ignore_index=True)
    assert _signature(tiled) == _signature(ref)


def test_tiled_keeps_rows_far_from_the_mask(tmp_path):
    base = gpd.GeoDataFrame({"v": [1, 2]}, geometry=[box(0, 0, 1, 1), box(500, 500, 501, 501)], crs=CRS)
    mask = gpd.GeoDataFrame({"k": [9]}, geometry=[box(0.5, 0, 2, 1)], crs=CRS)
    parts = overlay_update_tiled(base, mask, set_v_from_k, tmp_path, tile_size=100, processes=1, progress=False)
    tiled = pd.concat([gpd.read_parquet(p) for p in parts], ignore_index=True)
    assert sorted(tiled["v"]) == [1, 2, 9]
    assert len(parts) == 2


def test_write_geoparquet_streams_frames_with_a_fixed_schema(tmp_path):
    a = gpd.GeoDataFrame({"x": ["a", None], "y": ["1", "2"]}, geometry=[box(0, 0, 1, 1), box(1, 0, 2, 1)], crs=CRS)
    b = gpd.GeoDataFrame({"x": ["b"], "extra": ["dropped"]}, geometry=[box(2, 0, 3, 1)], crs=CRS)
    path = tmp_path / "out.parquet"
    assert write_geoparquet([a, b], path, ["x", "y"]) == 3
    out = gpd.read_parquet(path)
    assert list(out.columns) == ["x", "y", "geometry"]
    assert out.crs.to_epsg() == 25833
    assert out["x"].tolist()[0] == "a" and pd.isna(out["x"].iloc[1]) and out["x"].iloc[2] == "b"
    assert pd.isna(out["y"].iloc[2])
    assert out.area.sum() == pytest.approx(3)


def test_reclassify_seabee_classifies_and_drops_non_marine():
    g = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series([8, 8])), geometry=[box(0, 0, 1, 1), box(1, 0, 2, 1)], crs=CRS)
    g["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, g[R.COL_TOERFALL])
    g["klasse"] = ["ROCK", "TERR_VEG"]
    g["_usikkerhet"] = ["lav", "lav"]
    out = A.reclassify_seabee(g)
    assert out["nin_kode_fkid"].tolist() == ["NA-MA02"]


def test_reclassify_seabee_keeps_niche_values_under_anthro():
    g = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series([7, 8])), geometry=[box(0, 0, 1, 1), box(1, 0, 2, 1)], crs=CRS)
    g["nin_kode_fkid"] = ["NA-MA05", "NA-MA06"]
    g["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, g[R.COL_TOERFALL])
    g["metode_usikkerhet"] = A.METODE_USIKKERHET_UTBREDELSESMODELL
    g["klasse"] = ["ANTHRO", "ROCK"]
    g["_usikkerhet"] = ["lav", "lav"]
    out = A.reclassify_seabee(g).set_index("klasse")
    before = g.set_index("klasse").loc["ANTHRO"]
    pd.testing.assert_series_equal(out.loc["ANTHRO", before.index], before)
    assert out.loc["ANTHRO", "nkm_seabee_klasse"] == "ANTHRO"
    assert out.loc["ROCK", "nin_kode_fkid"] == "NA-MA02" and out.loc["ROCK", "nkm_seabee_klasse"] == "ROCK"


@pytest.mark.parametrize("processes", [1, 2])
def test_subtract_layer_tiled_equals_subtract_layer(processes):
    from mnk.vectorize import subtract_layer, subtract_layer_tiled

    base, mask = _data()
    ref = subtract_layer(base, mask, workers=1)
    tiled = subtract_layer_tiled(base, mask, tile_size=20, processes=processes, progress=False)
    assert _signature(tiled) == _signature(ref)
    assert list(tiled.columns) == list(ref.columns)


def test_subtract_layer_tiled_without_overlap_keeps_rows():
    from mnk.vectorize import subtract_layer_tiled

    base = gpd.GeoDataFrame({"v": [1, 2]}, geometry=[box(0, 0, 1, 1), box(500, 500, 501, 501)], crs=CRS)
    clip = gpd.GeoDataFrame(geometry=[box(0.5, 0, 2, 1)], crs=CRS)
    out = subtract_layer_tiled(base, clip, tile_size=100, processes=1, progress=False)
    assert sorted(out["v"]) == [1, 2]
    assert out.area.sum() == pytest.approx(1.5)


def test_subtract_layer_bbox_clip_keeps_the_exact_result():
    from mnk.vectorize import subtract_layer

    # A large clip polygon reaching far beyond the base polygon's bounding box.
    base = gpd.GeoDataFrame({"v": [1]}, geometry=[box(0, 0, 10, 10)], crs=CRS)
    clip = gpd.GeoDataFrame(geometry=[box(5, -100, 200, 100), box(-3, 2, 2, 4)], crs=CRS)
    out = subtract_layer(base, clip, workers=1)
    assert out.area.sum() == pytest.approx(100 - 50 - 4)
