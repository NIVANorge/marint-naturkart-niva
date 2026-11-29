import shutil

import geopandas as gpd
import numpy as np
import pytest
import rasterio
import shapely
from rasterio.transform import from_origin
from shapely.geometry import box

from mnk.vectorize import merge_across_seams, with_grass, with_grass_tiled

CRS = "EPSG:25833"


def test_merge_joins_same_class_pieces_cut_by_a_seam():
    g = gpd.GeoDataFrame(
        {"class_int": [1, 1, 2, 2, 1]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10),   # class 1 cut by x=10 -> joined
                  box(0, 10, 10, 20), box(10, 10, 20, 20),  # class 2 cut by x=10 -> joined
                  box(30, 0, 40, 10)],                      # far away, untouched
        crs=CRS,
    )
    out = merge_across_seams(g, xs=[10], ys=[])
    assert sorted(out["class_int"]) == [1, 1, 2]
    assert out.area.sum() == pytest.approx(g.area.sum())
    joined = out[np.isclose(out.area, 200)]
    assert len(joined) == 2


def test_merge_keeps_different_classes_and_point_contacts_apart():
    g = gpd.GeoDataFrame(
        {"class_int": [1, 2, 1, 1]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10),     # different classes across the seam
                  box(0, 20, 10, 30), box(10, 30, 20, 40)],  # same class, touching only at a corner
        crs=CRS,
    )
    out = merge_across_seams(g, xs=[10], ys=[])
    assert len(out) == 4


def test_merge_across_horizontal_and_vertical_seams():
    pieces = [box(x, y, x + 10, y + 10) for x in (0, 10) for y in (0, 10)]
    g = gpd.GeoDataFrame({"class_int": [7] * 4}, geometry=pieces, crs=CRS)
    out = merge_across_seams(g, xs=[10], ys=[10])
    assert len(out) == 1 and out.area.iloc[0] == pytest.approx(400)


@pytest.mark.skipif(shutil.which("grass") is None, reason="GRASS not installed")
def test_tiled_grass_equals_single_grass(tmp_path):
    rng = np.random.default_rng(0)
    yy, xx = np.mgrid[0:300, 0:360]
    field = np.sin(xx / 23) + np.cos(yy / 17) + rng.normal(0, 0.15, xx.shape)
    a = np.digitize(field, [-0.8, 0, 0.8]).astype("uint8") + 1
    a[:40, :60] = 255  # some nodata
    tif = tmp_path / "in.tif"
    with rasterio.open(tif, "w", driver="GTiff", width=360, height=300, count=1, dtype="uint8",
                       crs=CRS, transform=from_origin(0, 15000, 50, 50), nodata=255) as d:
        d.write(a, 1)
    single = gpd.read_file(with_grass(tif, tmp_path / "single.gpkg", quiet=True))
    tiled = gpd.read_file(with_grass_tiled(tif, tmp_path / "tiled.gpkg", tile_px=120, halo_px=40, processes=2))
    assert len(tiled) == len(single)
    assert tiled.area.sum() == pytest.approx(single.area.sum(), rel=1e-9)
    ua, ub = shapely.union_all(single.geometry.values), shapely.union_all(tiled.geometry.values)
    assert ua.symmetric_difference(ub).area < 1.0
    per_class = lambda g: g.groupby("class_int").geometry.apply(lambda s: s.area.sum())
    assert np.allclose(per_class(tiled), per_class(single), rtol=1e-6)
    assert list(tiled.columns) == ["class_int", "geometry"]
