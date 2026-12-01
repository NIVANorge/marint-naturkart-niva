import json

import geopandas as gpd
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import shapely
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry import box

import mnk.attributes as A
import mnk.direct as D
import mnk.rules as R
from mnk.utils import write_geoparquet

CRS = "EPSG:25833"
RULES = [
    {"nin_kode_fkid": None, "where": None},
    {"nin_kode_fkid": "NA-MB03", "where": {R.COL_TOERFALL: [R.NKM_TOERFALL["utenfor"]]},
     "datakilde": A.SOURCE_KORALLREV_FDIR},
    {"nin_kode_fkid": "NA-MJ01", "where": None, "datakilde": A.SOURCE_TARETRALING_NIVA},
]


def _input(tmp_path):
    """A mosaic of cells (two NiN types, some intertidal) written like the output of 04."""
    rng = np.random.default_rng(7)
    cells = [box(x, y, x + 5, y + 5) for x in range(0, 60, 5) for y in range(0, 40, 5)]
    cells += [box(-3, 21, 63, 23)]  # long strip across many tiles
    rng.shuffle(cells)
    nin_int = pd.Series(rng.choice([1, 8], len(cells)))
    gdf = gpd.GeoDataFrame(A.axes_from_nin_int(nin_int), geometry=cells, crs=CRS)
    gdf = A.classify(gdf)
    gdf["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, gdf[R.COL_TOERFALL])
    for col in A.USIKKERHET_AXIS_COLS:
        gdf[col] = rng.choice(["lav", "medium", "høy"], len(cells))
    gdf = A.finalize(gdf)
    path = tmp_path / "in.parquet"
    write_geoparquet((gdf.iloc[i:i + 17] for i in range(0, len(gdf), 17)), path,
                     [c for c in A.NIN_FLATE_COLUMNS if c != "nk_fid"])
    return path


def _masks(tmp_path):
    coral = gpd.GeoDataFrame(geometry=[box(7, 7, 31, 18), box(20, 10, 40, 30)], crs=CRS)
    kelp = gpd.GeoDataFrame(geometry=[box(33, 2, 52, 12)], crs=CRS)
    pool = gpd.GeoDataFrame(geometry=[box(2, 26, 14, 38), box(45, 0, 58, 9)], crs=CRS)
    masks = [pool, coral, kelp]
    return [(r, D.prepare_mask(m, tmp_path / f"mask_{i}.parquet")) for i, (r, m) in enumerate(zip(RULES, masks))]


def _reference(src, rule_masks):
    """The previous notebook: the whole map in memory."""
    final = gpd.read_parquet(src)
    masks = [(r, gpd.read_parquet(p), None) for r, p in rule_masks]
    for rule, mask, _ in masks:
        final = D.override(final, mask, rule)
    return A.finalize(final).explode(index_parts=False)


def _components(gdf):
    code = pd.factorize(gdf["nin_kode_fkid"])[0]
    p = shapely.STRtree(gdf.geometry.values).query(gdf.geometry.values, predicate="intersects")
    p = p[:, (p[0] < p[1]) & (code[p[0]] == code[p[1]])]
    n = len(gdf)
    return connected_components(coo_matrix((np.ones(p.shape[1], bool), (p[0], p[1])), shape=(n, n)),
                                directed=False)[1]


def _same_partition(a, b):
    pairs = pd.DataFrame({"a": a, "b": b}).drop_duplicates()
    return pairs["a"].is_unique and pairs["b"].is_unique


@pytest.fixture
def run(tmp_path):
    def go(processes=1, tile_size=7.0, chunk_rows=40):
        src = _input(tmp_path)
        rule_masks = _masks(tmp_path)
        chunks = D.apply_rules_chunked(src, rule_masks, tmp_path / f"parts_{processes}", chunk_rows=chunk_rows,
                                       tile_size=tile_size, processes=processes, crs=CRS, progress=False)
        merge = D.eliminate_small(chunks, processes=processes, progress=False)
        hil, region = D.label_regions(chunks, processes=processes, progress=False, merge=merge)
        out = tmp_path / f"out_{processes}.parquet"
        n = D.write_ungridded(chunks, hil, region, out, crs=CRS, progress=False, merge=merge)
        return src, rule_masks, chunks, out, n
    return go


@pytest.mark.parametrize("processes", [1, 2])
def test_chunked_matches_whole_map(run, processes):
    src, rule_masks, chunks, out, n = run(processes=processes)
    assert len(chunks) > 3
    got = gpd.read_parquet(out)
    ref = _reference(src, rule_masks)
    assert len(got) == n
    for code, area in ref.area.groupby(ref["nin_kode_fkid"].to_numpy()).sum().items():
        assert got.loc[got["nin_kode_fkid"] == code].area.sum() == pytest.approx(area), code
    assert {"NA-MB03", "NA-MJ01"} <= set(got["nin_kode_fkid"])
    assert got.loc[got["nin_kode_fkid"].isna()].area.sum() == pytest.approx(ref.loc[ref["nin_kode_fkid"].isna()].area.sum())
    assert got.area.sum() == pytest.approx(ref.area.sum())


def test_nk_fid_is_one_per_contiguous_same_code_region(run):
    *_, out, _ = run(tile_size=4.0)
    got = gpd.read_parquet(out)
    assert _same_partition(got["nk_fid"].to_numpy(), _components(got))
    assert got.groupby("nk_fid")["nin_kode_fkid"].nunique().max() == 1
    # the strip crossing every tile is one region with its neighbours of the same code
    fids = got["nk_fid"].str.removeprefix("NKM-").astype(int)
    assert sorted(fids.unique()) == list(range(1, fids.nunique() + 1))


def test_nk_fid_numbered_by_hilbert(run):
    *_, out, _ = run()
    got = gpd.read_parquet(out)
    h = got.geometry.hilbert_distance(total_bounds=got.total_bounds)
    first = h.groupby(got["nk_fid"].to_numpy()).min().sort_index()
    assert first.is_monotonic_increasing


def test_output_is_spatially_sorted_with_bbox(run):
    *_, out, _ = run()
    pf = pq.ParquetFile(out)
    geo = json.loads(pf.schema_arrow.metadata[b"geo"])["columns"]["geometry"]
    assert geo["covering"]["bbox"]["xmin"] == ["bbox", "xmin"]
    assert geo["geometry_types"] == ["Polygon"]
    got = gpd.read_parquet(out)
    np.testing.assert_allclose(geo["bbox"], got.total_bounds)
    assert list(got.columns) == [*A.NIN_FLATE_COLUMNS, "geometry"]
    assert set(got["nkm_usikkerhetsklasse"].dropna()) <= {1, 2, 3}
    assert str(got["nkm_usikkerhet_lys"].dtype) == "Int64"
    assert str(pf.read(columns=["nkm_usikkerhet_lys"]).slice(0, 1).to_pandas()["nkm_usikkerhet_lys"].dtype) == "Int64"
    bbox = pf.read(columns=["bbox"]).column("bbox").combine_chunks()
    np.testing.assert_allclose(bbox.field("xmin").to_numpy(), got.bounds["minx"])
    np.testing.assert_allclose(bbox.field("ymax").to_numpy(), got.bounds["maxy"])


def test_chunk_away_from_masks_is_untouched(tmp_path):
    gdf = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series([1])), geometry=[box(500, 500, 501, 501)], crs=CRS)
    gdf = A.classify(gdf)
    gdf["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, gdf[R.COL_TOERFALL])
    masks = [(r, *D._load_mask(str(p))) for r, p in _masks(tmp_path)]
    out = D.apply_rules(gdf, masks)
    assert out["nin_kode_fkid"].tolist() == gdf["nin_kode_fkid"].tolist()
    assert out.area.sum() == pytest.approx(1)


def test_collapsed_rings_and_slivers_are_dropped(tmp_path):
    collapsed = shapely.Polygon([(510, 500), (515, 501), (515, 501), (510, 500)])
    sliver = box(520, 500, 520.09, 500.1)
    small = box(530, 500, 530.2, 500.2)
    geoms = [box(500, 500, 501, 501), collapsed, sliver, small]
    gdf = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series([1, 1, 1, 1])), geometry=geoms, crs=CRS)
    gdf = A.classify(gdf)
    gdf["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, gdf[R.COL_TOERFALL])
    masks = [(r, *D._load_mask(str(p))) for r, p in _masks(tmp_path)]
    out = D.apply_rules(gdf, masks)
    assert out.area.round(6).tolist() == [1, 0.04]


def test_unknown_salinity_sets_na_hovedtype_and_later_rules_override(tmp_path):
    gdf = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series([7, 7])), geometry=[box(0, 0, 10, 10), box(40, 0, 50, 10)],
                           crs=CRS)
    gdf = A.classify(gdf)
    gdf["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, gdf[R.COL_TOERFALL])
    for col in A.USIKKERHET_AXIS_COLS:
        gdf[col] = "lav"
    gdf["nkm_usikkerhet_salinitet"] = "høy"
    masks = [(r, *D._load_mask(str(p))) for r, p in _masks(tmp_path)]
    pool = gpd.GeoDataFrame(geometry=[box(5, 0, 10, 10), box(40, 0, 50, 10)], crs=CRS)
    masks[0] = (RULES[0], pool, shapely.STRtree(pool.geometry.values))
    out = D.apply_rules(gdf, masks)
    na = out["nin_kode_fkid"].isna()
    assert out.loc[na].area.sum() == pytest.approx(50 - 3 * 3 + 100 - 10 * 8)
    assert out.loc[na, ["NiN_name", "nkm_prosess"]].isna().all().all()
    assert out.loc[na, R.COL_SALINITET].isna().all()
    assert out.loc[out[R.COL_SALINITET].isna()].area.sum() == pytest.approx(50 + 100)
    pool_rows = out[R.COL_SALINITET].isna()
    assert out.loc[pool_rows, "nkm_usikkerhet_salinitet"].isna().all()
    assert (out.loc[pool_rows, "nkm_usikkerhetsklasse"] == D.USIKKERHET_KODE["lav"]).all()
    assert (out.loc[~pool_rows, "nkm_usikkerhetsklasse"] == D.USIKKERHET_KODE["høy"]).all()
    assert out.loc[na, "datakilde"].str.contains(A.SOURCE_TARETRALING_NIVA).sum() == 0
    assert out.loc[out["nin_kode_fkid"] == "NA-MJ01"].area.sum() == pytest.approx(10 * 8)
    assert out.loc[out["nin_kode_fkid"] == "NA-MB03"].area.sum() == pytest.approx(3 * 3)


def _small_input(tmp_path):
    """A1 | S1 | A2 (type 1, S1 a 0.5 m² sliver of type 8), B (type 8) with a chain T2 <- T1, and an isolated I."""
    geoms = {
        "A1": box(0, 0, 5, 10), "S1": box(5, 0, 5.05, 10), "A2": box(5.05, 0, 10, 10),
        "B": box(10, 0, 20, 10), "T2": box(20, 0, 20.5, 1.6), "T1": box(20.5, 0, 21, 1),
        "I": box(30, 0, 30.5, 1),
    }
    nin = [1, 8, 1, 8, 1, 1, 1]
    gdf = gpd.GeoDataFrame(A.axes_from_nin_int(pd.Series(nin)), geometry=list(geoms.values()), crs=CRS)
    gdf = A.classify(gdf)
    gdf["datakilde"] = A.build_datakilde(A.SOURCE_SUBSTRAT_NIVA, gdf[R.COL_TOERFALL])
    for col in A.USIKKERHET_AXIS_COLS:
        gdf[col] = "lav"
    gdf = A.finalize(gdf)
    path = tmp_path / "small.parquet"
    write_geoparquet((gdf.iloc[i:i + 2] for i in range(0, len(gdf), 2)), path,
                     [c for c in A.NIN_FLATE_COLUMNS if c != "nk_fid"])
    return path, gdf


@pytest.mark.parametrize("processes", [1, 2])
def test_small_polygons_are_merged_into_their_neighbour(tmp_path, processes):
    src, gdf = _small_input(tmp_path)
    chunks = D.apply_rules_chunked(src, [], tmp_path / "parts", chunk_rows=2, tile_size=10.0,
                                   processes=processes, crs=CRS, progress=False)
    merge = D.eliminate_small(chunks, 1.0, processes=processes, progress=False)
    hil, region = D.label_regions(chunks, processes=processes, progress=False, merge=merge)
    out = tmp_path / "out.parquet"
    n = D.write_ungridded(chunks, hil, region, out, crs=CRS, progress=False, merge=merge)
    got = gpd.read_parquet(out)
    assert n == len(got) == 4
    assert got.area.sum() == pytest.approx(gdf.area.sum())
    assert (got.geom_type == "Polygon").all()
    by_x = got.assign(x=got.geometry.bounds["minx"]).sort_values("x").reset_index(drop=True)
    assert by_x.area.round(6).tolist() == [50.5, 49.5, 101.3, 0.5]
    code_1, code_8 = gdf["nin_kode_fkid"].iloc[0], gdf["nin_kode_fkid"].iloc[1]
    assert by_x["nin_kode_fkid"].tolist() == [code_1, code_1, code_8, code_1]
    assert by_x["nk_fid"].iloc[0] == by_x["nk_fid"].iloc[1]  # S1 no longer separates A1 and A2
    assert by_x["nk_fid"].nunique() == 3
    bbox = pq.read_table(out, columns=["bbox"]).column("bbox").combine_chunks()
    np.testing.assert_allclose(bbox.field("xmax").to_numpy(), got.bounds["maxx"])
    assert got.crs.to_epsg() == 25833
    assert pq.read_schema(out).field("geometry").metadata is None  # GDAL reads the CRS only then


def test_shared_length_uses_only_the_pair_neighbour():
    small = np.array([box(0, 0, 1, 0.5), box(0, 0, 1, 0.5)])
    geoms = np.array([box(0, 0.5, 10, 10), box(1, 0, 2, 0.5)])
    np.testing.assert_allclose(D._shared_length(small, np.array([0, 1]), geoms), [1.0, 0.5])


def test_unknown_salinity_rule_is_na():
    assert R.UNKNOWN_SALINITY_RULE["nin_kode_fkid"] is None
    assert R.UNKNOWN_SALINITY_RULE["url"].endswith("possible_brakkvannspoll_25833.geo.parquet")


def test_clip_to_rect_keeps_geometries_geos_cannot_clip(monkeypatch):
    bad = box(0, 0, 4, 4)
    clip = shapely.clip_by_rect

    def fails_on_bad(geom, *rect):
        if isinstance(geom, np.ndarray) or geom.equals(bad):
            raise shapely.errors.GEOSException("Invalid number of points in LinearRing found 3")
        return clip(geom, *rect)

    monkeypatch.setattr(shapely, "clip_by_rect", fails_on_bad)
    out = D.clip_to_rect(np.array([box(0, 0, 10, 10), bad]), 0, 0, 5, 5)
    assert out[0].equals(box(0, 0, 5, 5))
    assert out[1] is bad
