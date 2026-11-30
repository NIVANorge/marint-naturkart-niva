import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import LineString, Point, box

import mnk.attributes as A
import mnk.rules as R
from mnk.sources import load_direct_mask


@pytest.mark.parametrize("rule", R.DIRECT_RULES, ids=[r["nin_kode_fkid"] for r in R.DIRECT_RULES])
def test_rule_codes_are_known_everywhere(rule):
    code = rule["nin_kode_fkid"]
    assert code in R.NIN_NAMES
    assert code in A.NKM_PROSESS
    assert A.METODE_FROM_KILDE[rule["datakilde"]] == rule["metode_klassifisering"]
    assert rule["datakilde"].split("_", 1)[0] not in A.KILDE_ORDER  # not mistaken for an axis token


def test_korallrev_rule():
    rule = next(r for r in R.DIRECT_RULES if r["nin_kode_fkid"] == "NA-MB03")
    assert R.NIN_NAMES["NA-MB03"] == "Korallrev"
    assert A.NKM_PROSESS["NA-MB03"] == "B"
    assert "buffer_m" not in rule  # the dataset is already buffered by 500 m
    assert rule["where"] == {R.COL_TOERFALL: [R.NKM_TOERFALL["utenfor"]]}
    order = [r["nin_kode_fkid"] for r in R.DIRECT_RULES]
    assert order.index("NA-MC08") < order.index("NA-MB03") < order.index("NA-MJ01")


def test_korallrev_datakilde_maps_to_its_metode():
    dk = A.set_kilde(["lys_modellert_niva | salinitet_modellert_hi | substrat_modellert_niva"],
                     A.SOURCE_KORALLREV_FDIR)
    assert dk[0].endswith(A.SOURCE_KORALLREV_FDIR)
    assert A.metode_from_datakilde(dk)[0].endswith("NKM_direkte_korallrev")


def _write(tmp_path, gdf, name="mask.parquet"):
    path = tmp_path / name
    gdf.to_parquet(path)
    return str(path)


def test_points_are_buffered_into_polygons(tmp_path):
    pts = gpd.GeoDataFrame(geometry=[Point(0, 0), Point(5000, 0)], crs="EPSG:25833")
    out = load_direct_mask({"url": _write(tmp_path, pts), "column": None, "buffer_m": 500})
    assert (out.geom_type == "Polygon").all() and len(out) == 2
    assert out.area.to_numpy() == pytest.approx(np.full(2, np.pi * 500**2), rel=0.01)
    assert out.crs.to_epsg() == 25833


def test_points_without_buffer_are_dropped(tmp_path):
    pts = gpd.GeoDataFrame(geometry=[Point(0, 0)], crs="EPSG:25833")
    assert len(load_direct_mask({"url": _write(tmp_path, pts), "column": None})) == 0


def test_lines_are_buffered(tmp_path):
    line = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 0)])], crs="EPSG:25833")
    out = load_direct_mask({"url": _write(tmp_path, line), "column": None, "buffer_m": 5})
    assert out.area.sum() == pytest.approx(100 * 10 + np.pi * 25, rel=0.01)


def test_column_selection_and_reprojection(tmp_path):
    polys = gpd.GeoDataFrame(
        {"Type": ["01a", "04"]}, geometry=[box(10.0, 60.0, 10.01, 60.01), box(11, 60, 11.01, 60.01)], crs=4326
    )
    out = load_direct_mask({"url": _write(tmp_path, polys), "column": "Type", "values": ["01a"]})
    assert len(out) == 1 and out.crs.to_epsg() == 25833
    assert out.geometry.iloc[0].centroid.x > 100_000  # metres, not degrees


def test_reads_non_parquet_sources(tmp_path):
    polys = gpd.GeoDataFrame(geometry=[box(0, 0, 10, 10)], crs="EPSG:25833")
    path = tmp_path / "mask.gpkg"
    polys.to_file(path)
    out = load_direct_mask({"url": str(path), "column": None})
    assert out.area.sum() == pytest.approx(100)
