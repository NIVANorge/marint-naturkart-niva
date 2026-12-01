"""Notebook 05 in bounded memory: direct rules per chunk, ``nk_fid`` per spatial tile.

The input map (tens of millions of polygons) is never loaded whole:

1. :func:`apply_rules_chunked` reads the input a few row groups at a time, burns in
   the direct rules (:func:`apply_rules`) and writes each chunk's rows grouped by
   *home* tile (the tile of the bounding-box centre), one row group per tile. A row
   whose bounding box reaches into other tiles also gets a copy clipped to each of
   those tiles (*foreign* rows: row id, ``nin_kode_fkid``, geometry).
2. :func:`eliminate_small` picks, tile by tile, the neighbour each polygon below
   :data:`MMU` is merged into.
3. :func:`label_regions` finds the adjacent same-``nin_kode_fkid`` rows tile by
   tile, from the tile's home and foreign rows, and joins them across tiles into
   contiguous regions numbered by Hilbert distance.
4. :func:`write_ungridded` streams the home rows tile by tile, in Hilbert order, into
   one GeoParquet with ``nk_fid`` and a covering ``bbox`` column, unioning the merged
   rows into their neighbours.

Two polygons that intersect at a point *p* both have a bounding box overlapping the
tile of *p*, and there both are present (home rows unclipped, foreign rows clipped to
the tile plus :data:`CLIP_MARGIN`), so every adjacency is found in some tile.
"""

from __future__ import annotations

import io
import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import geopandas as gpd
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import shapely
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

import mnk.attributes as A
import mnk.rules as R
from mnk.vectorize import _run_tiles, overlay_update, remove_overlaps

USIKKERHET_KODE: dict[str, int] = {"lav": 1, "medium": 2, "høy": 3}
"""Data-model usikkerhet class codes, written to the ungridded output."""

USIKKERHET_COLS: list[str] = ["nkm_usikkerhetsklasse", *A.USIKKERHET_AXIS_COLS]
ATTR_COLS: list[str] = [c for c in A.NIN_FLATE_COLUMNS if c != "nk_fid"]
ATTR_FIELDS: list[pa.Field] = [
    pa.field(c, pa.int64() if c in USIKKERHET_COLS else pa.string()) for c in ATTR_COLS
]
BBOX_COLS: list[str] = ["_xmin", "_ymin", "_xmax", "_ymax"]
HOME_SCHEMA = pa.schema([
    *ATTR_FIELDS,
    pa.field("geometry", pa.binary()),
    pa.field("_local", pa.int64()),
    pa.field("_area", pa.float64()),
    *(pa.field(c, pa.float64()) for c in BBOX_COLS),
])
FOREIGN_SCHEMA = pa.schema([
    pa.field("_local", pa.int64()),
    pa.field("nin_kode_fkid", pa.string()),
    pa.field("geometry", pa.binary()),
    pa.field("_area", pa.float64()),
])

CLIP_MARGIN: float = 1.0
"""Foreign rows are clipped to their tile grown by this many metres."""

ROW_GROUP: int = 65_536

MIN_AREA: float = 0.01
"""Polygons below this area (m²), collapsed rings and slivers, are dropped by :func:`apply_rules`."""

MMU: float = 1.0
"""Polygons below this area (m²) are merged into a neighbour by :func:`eliminate_small`."""

CODES: list[str] = list(R.NIN_NAMES)
"""``nin_kode_fkid`` values as integer codes (their position; NA is -1) in :class:`Merge`."""


def prepare_mask(gdf: gpd.GeoDataFrame, path) -> Path:
    """Make a direct mask non-overlapping (smaller polygon wins) and write it to *path*."""
    remove_overlaps(gdf, rank=gdf.area).to_parquet(path)
    return Path(path)


@lru_cache(maxsize=None)
def _load_mask(path: str):
    mask = gpd.read_parquet(path)
    return mask, shapely.STRtree(mask.geometry.values)


def override(gdf: gpd.GeoDataFrame, mask: gpd.GeoDataFrame, rule: dict, workers: int = 1) -> gpd.GeoDataFrame:
    """Assign the NiN type of *rule* to the parts of *gdf* inside *mask* (and the rule's ``where``).

    A rule with ``nin_kode_fkid`` ``None`` sets the hovedtype, salinity and its usikkerhet to NA and leaves ``datakilde``.
    """
    code = rule["nin_kode_fkid"]

    def update(pieces):
        if code is None:
            return pieces.assign(nin_kode_fkid=None, NiN_name=None, **{R.COL_SALINITET: None, "nkm_usikkerhet_salinitet": None})
        return pieces.assign(
            nin_kode_fkid=code,
            NiN_name=R.NIN_NAMES[code],
            datakilde=A.set_kilde(pieces["datakilde"], rule["datakilde"]),
        )

    where = None
    if rule["where"]:
        where = np.logical_and.reduce([gdf[col].isin(vals).to_numpy() for col, vals in rule["where"].items()])
    return overlay_update(gdf, mask, update, where=where, dissolve=True, workers=workers)


def apply_rules(gdf: gpd.GeoDataFrame, masks, workers: int = 1) -> gpd.GeoDataFrame:
    """Burn in ``(rule, mask, mask_tree)`` in order, finalize and recode usikkerhet.

    Only mask polygons whose bounding box meets *gdf* take part, so a chunk away from
    every mask skips the geometry work. Returns single polygons of at least
    :data:`MIN_AREA` with the :data:`ATTR_COLS` columns; the usikkerhet columns hold
    :data:`USIKKERHET_KODE`.
    """
    for rule, mask, tree in masks:
        near = np.unique(tree.query(gdf.geometry.values)[1])
        if near.size:
            gdf = override(gdf, mask.iloc[near], rule, workers=workers)
    out = A.finalize(gdf).explode(index_parts=False)
    g = out.geometry.values
    out = out[(shapely.get_type_id(g) == 3) & (shapely.area(g) >= MIN_AREA)].reset_index(drop=True)
    for col in ATTR_COLS:
        if col not in out:
            out[col] = pd.NA
    for col in USIKKERHET_COLS:
        out[col] = out[col].map(USIKKERHET_KODE).astype("Int64")
    return out[[*ATTR_COLS, out.geometry.name]]


def _tile_of(v, tile_size: float) -> np.ndarray:
    return np.floor(v / tile_size).astype(np.int64)


def _groups(tx, ty) -> dict[tuple[int, int], np.ndarray]:
    idx = pd.DataFrame({"x": tx, "y": ty}).groupby(["x", "y"], sort=True).indices
    return {(int(x), int(y)): v for (x, y), v in idx.items()}


def clip_to_rect(geoms: np.ndarray, xmin, ymin, xmax, ymax) -> np.ndarray:
    """:func:`shapely.clip_by_rect`, keeping a geometry whole where GEOS cannot clip it.

    GEOS fails on some degenerate polygons ("Invalid number of points in LinearRing").
    A foreign row kept whole only finds real adjacencies, so the result stays exact.
    """
    try:
        return shapely.clip_by_rect(geoms, xmin, ymin, xmax, ymax)
    except shapely.errors.GEOSException:
        out = np.empty(len(geoms), dtype=object)
        for i, geom in enumerate(geoms):
            try:
                out[i] = shapely.clip_by_rect(geom, xmin, ymin, xmax, ymax)
            except shapely.errors.GEOSException:
                out[i] = geom
        return out


def write_chunk(out: gpd.GeoDataFrame, home_path, foreign_path, tile_size: float) -> dict:
    """Write one processed chunk as home rows and foreign (clipped) rows, grouped by tile.

    Returns the chunk summary used by :func:`label_regions` and :func:`write_ungridded`.
    """
    g = out.geometry.to_numpy()
    b = shapely.bounds(g)
    hx = _tile_of((b[:, 0] + b[:, 2]) / 2, tile_size)
    hy = _tile_of((b[:, 1] + b[:, 3]) / 2, tile_size)
    data = {c: out[c] for c in ATTR_COLS}
    data["geometry"] = shapely.to_wkb(g)
    data["_local"] = np.arange(len(out), dtype=np.int64)
    area = shapely.area(g)
    data["_area"] = area
    data.update({c: b[:, i] for i, c in enumerate(BBOX_COLS)})
    table = pa.Table.from_pandas(pd.DataFrame(data), schema=HOME_SCHEMA, preserve_index=False)

    home = {}
    with pq.ParquetWriter(home_path, HOME_SCHEMA, compression="snappy") as w:
        for rg, (tile, idx) in enumerate(_groups(hx, hy).items()):
            w.write_table(table.take(idx), row_group_size=len(idx))
            home[tile] = rg

    ix0, iy0 = _tile_of(b[:, 0], tile_size), _tile_of(b[:, 1], tile_size)
    nx = _tile_of(b[:, 2], tile_size) - ix0 + 1
    ny = _tile_of(b[:, 3], tile_size) - iy0 + 1
    cnt = nx * ny
    multi = np.flatnonzero(cnt > 1)
    foreign = {}
    if multi.size:
        rows = np.repeat(multi, cnt[multi])
        k = np.arange(rows.size) - np.repeat(np.cumsum(cnt[multi]) - cnt[multi], cnt[multi])
        tx, ty = ix0[rows] + k % nx[rows], iy0[rows] + k // nx[rows]
        away = (tx != hx[rows]) | (ty != hy[rows])
        rows, tx, ty = rows[away], tx[away], ty[away]
        code = out["nin_kode_fkid"].to_numpy(dtype=object, na_value=None)
        with pq.ParquetWriter(foreign_path, FOREIGN_SCHEMA, compression="snappy") as w:
            for (x, y), idx in _groups(tx, ty).items():
                r = rows[idx]
                clipped = clip_to_rect(
                    g[r], x * tile_size - CLIP_MARGIN, y * tile_size - CLIP_MARGIN,
                    (x + 1) * tile_size + CLIP_MARGIN, (y + 1) * tile_size + CLIP_MARGIN,
                )
                ok = ~shapely.is_empty(clipped)
                if not ok.any():
                    continue
                part = pa.table({"_local": r[ok], "nin_kode_fkid": code[r[ok]],
                                 "geometry": shapely.to_wkb(clipped[ok]), "_area": area[r[ok]]},
                                schema=FOREIGN_SCHEMA)
                w.write_table(part, row_group_size=len(part))
                foreign[(x, y)] = len(foreign)

    return {
        "home": str(home_path), "foreign": str(foreign_path) if foreign else None,
        "rows": len(out), "home_groups": home, "foreign_groups": foreign, "tile_size": tile_size,
        "bounds": (b[:, 0].min(), b[:, 1].min(), b[:, 2].max(), b[:, 3].max()) if len(out) else None,
        "area": pd.Series(area).groupby(out["nin_kode_fkid"].to_numpy(), dropna=False).sum(),
        "count": out["nin_kode_fkid"].value_counts(dropna=False),
    }


def _read_chunk(batch: pa.RecordBatch, crs) -> gpd.GeoDataFrame:
    tb = pa.Table.from_batches([batch])
    geom = shapely.from_wkb(tb.column("geometry").to_numpy())
    return gpd.GeoDataFrame(tb.drop_columns(["geometry"]).to_pandas(), geometry=geom, crs=crs)


def _rules_task(task):
    """Worker for :func:`apply_rules_chunked`: some input row groups, one output pair per batch."""
    src, row_groups, chunk_rows, rule_masks, out_dir, key, tile_size, crs = task
    masks = [(rule, *_load_mask(str(path))) for rule, path in rule_masks]
    pf = pq.ParquetFile(src)
    results = []
    for j, batch in enumerate(pf.iter_batches(batch_size=chunk_rows, row_groups=row_groups)):
        out = apply_rules(_read_chunk(batch, crs), masks)
        stem = f"{key:05d}_{j:03d}"
        results.append(write_chunk(out, Path(out_dir) / f"home_{stem}.parquet",
                                   Path(out_dir) / f"foreign_{stem}.parquet", tile_size))
    return results


def apply_rules_chunked(
    src,
    rule_masks: list[tuple[dict, Path]],
    out_dir,
    *,
    chunk_rows: int = 200_000,
    tile_size: float = 10_000.0,
    processes: int = 4,
    crs: str = "EPSG:25833",
    progress: bool = True,
) -> list[dict]:
    """Apply ``(rule, mask_path)`` pairs (from :func:`prepare_mask`) to GeoParquet *src* in chunks.

    Consecutive row groups of *src* go to one worker until they reach *chunk_rows*;
    a worker processes at most *chunk_rows* rows at a time. Returns the chunk
    summaries (see :func:`write_chunk`) in input order.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _load_mask.cache_clear()
    md = pq.ParquetFile(src).metadata
    groups, cur, n = [], [], 0
    for i in range(md.num_row_groups):
        cur.append(i)
        n += md.row_group(i).num_rows
        if n >= chunk_rows:
            groups.append(cur)
            cur, n = [], 0
    if cur:
        groups.append(cur)

    tasks = ((k, (str(src), rgs, chunk_rows, rule_masks, out_dir, k, tile_size, crs)) for k, rgs in enumerate(groups))
    results: dict[int, list[dict]] = {}
    rows_in = rows_out = 0

    def done(k, res):
        nonlocal rows_in, rows_out
        results[k] = res
        rows_in += sum(md.row_group(i).num_rows for i in groups[k])
        rows_out += sum(r["rows"] for r in res)
        if progress:
            print(f"\r  direct rules: {rows_in:,}/{md.num_rows:,} rows -> {rows_out:,}", end="", flush=True)

    _run_tiles(_rules_task, tasks, processes, done)
    if progress:
        print()
    return [r for k in sorted(results) for r in results[k] if r["rows"]]


def total_bounds(chunks: list[dict]) -> tuple[float, float, float, float]:
    b = np.array([c["bounds"] for c in chunks])
    return float(b[:, 0].min()), float(b[:, 1].min()), float(b[:, 2].max()), float(b[:, 3].max())


def _tiles(chunks: list[dict]) -> dict[tuple[int, int], dict[str, list]]:
    """Tile -> home and foreign row groups as ``(path, row_group, row-id offset)``."""
    offsets = np.concatenate([[0], np.cumsum([c["rows"] for c in chunks])])
    tiles: dict = defaultdict(lambda: {"home": [], "foreign": []})
    for c, off in zip(chunks, offsets[:-1].tolist()):
        for t, rg in c["home_groups"].items():
            tiles[t]["home"].append((c["home"], rg, off))
        for t, rg in c["foreign_groups"].items():
            tiles[t]["foreign"].append((c["foreign"], rg, off))
    return dict(tiles)


def _read_groups(parts, columns) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Row ids, ``nin_kode_fkid`` and geometries of ``(path, row_group, offset)`` parts."""
    ids, codes, geoms = [], [], []
    for path, rg, off in parts:
        t = pq.ParquetFile(path).read_row_group(rg, columns=columns)
        ids.append(t.column("_local").to_numpy() + off)
        codes.append(t.column("nin_kode_fkid").to_numpy(zero_copy_only=False))
        geoms.append(shapely.from_wkb(t.column("geometry").to_numpy()))
    if not ids:
        return np.empty(0, np.int64), np.empty(0, object), np.empty(0, object)
    return np.concatenate(ids), np.concatenate(codes), np.concatenate(geoms)


class Merge(NamedTuple):
    """Result of :func:`eliminate_small`, per row id (chunk order)."""

    root: np.ndarray
    """Row the row is merged into (itself if kept)."""
    code: np.ndarray
    """``nin_kode_fkid`` as its position in :data:`CODES` (NA is -1)."""
    tile: np.ndarray
    """Position of the row's home tile in :func:`_home_tiles`."""


def _home_tiles(chunks: list[dict]) -> dict[tuple[int, int], dict[str, list]]:
    return {t: v for t, v in _tiles(chunks).items() if v["home"]}


def _code_index(codes: np.ndarray) -> np.ndarray:
    idx = pd.Categorical(codes, categories=CODES).codes.astype(np.int16)
    unknown = (idx == -1) & pd.notna(codes)
    if unknown.any():
        raise ValueError(f"nin_kode_fkid not in mnk.rules.NIN_NAMES: {sorted(set(codes[unknown]))}")
    return idx


def _shared_length(small: np.ndarray, nb: np.ndarray, geoms: np.ndarray) -> np.ndarray:
    """Length of the boundary shared by each pair ``small[i]``, ``geoms[nb[i]]``.

    The neighbours are split into single segments, and each small polygon is only
    intersected with its neighbour's segments near it, as the neighbours can be huge.
    """
    uniq, inv = np.unique(nb, return_inverse=True)
    parts, part_of = shapely.get_parts(geoms[uniq], return_index=True)
    poly = shapely.get_type_id(parts) == 3
    parts, part_of = parts[poly], part_of[poly]
    rings, ring_of = shapely.get_rings(parts, return_index=True)
    xy, vert_of = shapely.get_coordinates(rings, return_index=True)
    same = vert_of[1:] == vert_of[:-1]
    segs = shapely.linestrings(np.stack([xy[:-1][same], xy[1:][same]], axis=1))
    owner = part_of[ring_of[vert_of[:-1][same]]]
    pair, seg = shapely.STRtree(segs).query(small)
    ok = owner[seg] == inv[pair]
    pair, seg = pair[ok], seg[ok]
    length = shapely.length(shapely.intersection(segs[seg], small[pair]))
    return np.bincount(pair, weights=length, minlength=len(small))


def _tile_targets(task):
    """Worker for :func:`eliminate_small`: one tile's home rows and the targets of its small ones.

    Returns the home row ids, their codes, and the small home rows with the larger
    neighbour (by area, then row id) they share the longest boundary with.
    """
    home, foreign, mmu = task
    hid, hcode, hgeom = _read_groups(home, ["_local", "nin_kode_fkid", "geometry"])
    harea = _read_column(home, "_area")
    fid, _, fgeom = _read_groups(foreign, ["_local", "nin_kode_fkid", "geometry"])
    farea = _read_column(foreign, "_area")
    empty = np.empty(0, np.int64)
    small = np.flatnonzero(harea < mmu)
    if not small.size:
        return hid, _code_index(hcode), empty, empty

    ids = np.concatenate([hid, fid])
    geoms = np.concatenate([hgeom, fgeom])
    area = np.concatenate([harea, farea])
    nb, k = shapely.STRtree(hgeom[small]).query(geoms, predicate="intersects")
    s = small[k]
    larger = (area[nb] > area[s]) | ((area[nb] == area[s]) & (ids[nb] > ids[s]))
    s, nb = s[larger], nb[larger]
    if not s.size:
        return hid, _code_index(hcode), empty, empty
    length = _shared_length(hgeom[s], nb, geoms)
    pairs = pd.DataFrame({"s": s, "nb": nb, "length": length, "area": area[nb]})
    best = pairs[pairs["length"] > 0].sort_values(["s", "length", "area"]).groupby("s").tail(1)
    return hid, _code_index(hcode), hid[best["s"].to_numpy()], ids[best["nb"].to_numpy()]


def _read_column(parts, column) -> np.ndarray:
    if not parts:
        return np.empty(0)
    return np.concatenate([pq.ParquetFile(p).read_row_group(rg, columns=[column]).column(0).to_numpy()
                           for p, rg, _ in parts])


def eliminate_small(chunks: list[dict], mmu: float = MMU, *, processes: int = 4, progress: bool = True) -> Merge:
    """Merge every polygon smaller than *mmu* m² into a neighbour.

    A small polygon goes to the neighbour it shares the longest boundary with among
    those larger than itself (any ``nin_kode_fkid``), and on along that neighbour's
    own merge, so chains of small polygons end in a larger one. A small polygon with
    no larger neighbour sharing a boundary is kept. Each tile handles its home rows,
    seeing neighbours from other tiles through their clipped (foreign) copies.
    """
    tiles = _home_tiles(chunks)
    n = sum(c["rows"] for c in chunks)
    code = np.full(n, -1, dtype=np.int16)
    tile = np.full(n, -1, dtype=np.int32)
    src, dst = [], []

    def done(k, res):
        hid, hcode, s, t = res
        code[hid] = hcode
        tile[hid] = k
        src.append(s)
        dst.append(t)
        if progress:
            print(f"\r  small polygons: {len(src):,}/{len(tiles):,} tiles", end="", flush=True)

    tasks = ((k, (v["home"], v["foreign"], mmu)) for k, v in enumerate(tiles.values()))
    _run_tiles(_tile_targets, tasks, processes, done)
    if progress:
        print()
    assert (tile >= 0).all(), "rows missing from the tiles"

    root = np.arange(n, dtype=np.int64)
    if src:
        root[np.concatenate(src)] = np.concatenate(dst)
    while True:
        nxt = root[root]
        if np.array_equal(nxt, root):
            break
        root = nxt
    return Merge(root, code, tile)


def _tile_edges(task):
    """Worker for :func:`label_regions`: one tile's Hilbert distances and region edges.

    Returns the home row ids, their Hilbert distances, and edges ``(row, rep)`` that
    link every row in a same-code connected group of the tile to one representative.
    With *codes_path* (a ``.npy`` file of codes per row id) those codes are used
    instead of ``nin_kode_fkid``.
    """
    home, foreign, bounds, codes_path = task
    cols = ["_local", "nin_kode_fkid", "geometry"]
    hid, hcode, hgeom = _read_groups(home, cols)
    fid, fcode, fgeom = _read_groups(foreign, cols)
    hil = gpd.GeoSeries(hgeom).hilbert_distance(total_bounds=bounds).to_numpy()

    ids = np.concatenate([hid, fid])
    geoms = np.concatenate([hgeom, fgeom])
    if codes_path is None:
        code = pd.factorize(np.concatenate([hcode, fcode]), use_na_sentinel=False)[0]
    else:
        code = np.asarray(np.load(codes_path, mmap_mode="r")[ids])
    src, dst = [], []
    for c in np.unique(code):
        idx = np.flatnonzero(code == c)
        if idx.size < 2:
            continue
        sub = geoms[idx]
        p = shapely.STRtree(sub).query(sub, predicate="intersects")
        p = p[:, p[0] < p[1]]
        src.append(idx[p[0]])
        dst.append(idx[p[1]])
    if not src or not sum(s.size for s in src):
        return hid, hil, np.empty(0, np.int64), np.empty(0, np.int64)

    n = ids.size
    src, dst = np.concatenate(src), np.concatenate(dst)
    graph = coo_matrix((np.ones(src.size, dtype=bool), (src, dst)), shape=(n, n))
    _, lab = connected_components(graph, directed=False)
    order = np.argsort(lab, kind="stable")
    first = order[np.r_[0, np.flatnonzero(np.diff(lab[order])) + 1]]
    rep = first[lab]
    linked = rep != np.arange(n)
    return hid, hil, ids[linked], ids[rep[linked]]


def label_regions(chunks: list[dict], *, processes: int = 4, progress: bool = True,
                  merge: Merge | None = None):
    """Contiguous same-``nin_kode_fkid`` regions over all chunk rows.

    Returns ``(hilbert, region)``: per row id (chunk order), its Hilbert distance and
    its region number, 1-based and ordered by the smallest Hilbert distance in the
    region. With *merge* (:func:`eliminate_small`) a merged row counts as the code of
    the row it is merged into, so it still links the regions its new owner will touch.
    """
    codes_path = None
    if merge is not None:
        codes_path = Path(chunks[0]["home"]).parent / "root_code.npy"
        np.save(codes_path, merge.code[merge.root])
    bounds = total_bounds(chunks)
    n = sum(c["rows"] for c in chunks)
    tiles = _tiles(chunks)
    hil = np.zeros(n, dtype=np.uint32)
    seen = np.zeros(n, dtype=bool)
    src, dst = [], []

    def done(k, res):
        hid, h, s, d = res
        hil[hid] = h
        seen[hid] = True
        src.append(s)
        dst.append(d)
        if progress:
            print(f"\r  adjacency: {len(src):,}/{len(tiles):,} tiles", end="", flush=True)

    tasks = ((t, (v["home"], v["foreign"], bounds, codes_path)) for t, v in tiles.items())
    _run_tiles(_tile_edges, tasks, processes, done)
    if progress:
        print()
    assert seen.all(), "rows missing from the tiles"

    src, dst = np.concatenate(src), np.concatenate(dst)
    graph = coo_matrix((np.ones(src.size, dtype=bool), (src, dst)), shape=(n, n))
    del src, dst
    ncomp, lab = connected_components(graph, directed=False)
    del graph
    minh = np.full(ncomp, np.iinfo(np.uint32).max, dtype=np.uint32)
    np.minimum.at(minh, lab, hil)
    rank = np.empty(ncomp, dtype=np.int64)
    rank[np.argsort(minh, kind="stable")] = np.arange(1, ncomp + 1)
    return hil, rank[lab]


def _read_home(parts) -> tuple[pa.Table, np.ndarray]:
    """Home rows of ``(path, row_group, offset)`` parts and their row ids."""
    tables, ids = [], []
    for path, rg, off in parts:
        t = pq.ParquetFile(path).read_row_group(rg)
        tables.append(t)
        ids.append(t.column("_local").to_numpy() + off)
    return pa.concat_tables(tables), np.concatenate(ids)


def _out_schema(crs, bounds) -> pa.Schema:
    """Output schema; the metadata comes from an empty frame written by geopandas (usikkerhet reads as Int64)."""
    fields = [pa.field("nk_fid", pa.string()), *ATTR_FIELDS]
    empty = gpd.GeoDataFrame(
        {f.name: pd.Series([], dtype="Int64" if f.type == pa.int64() else "str") for f in fields},
        geometry=gpd.GeoSeries([], crs=crs),
    )
    buf = io.BytesIO()
    empty.to_parquet(buf, write_covering_bbox=True)
    buf.seek(0)
    ref = pq.read_schema(buf)
    geo = json.loads(ref.metadata[b"geo"])
    geo["columns"]["geometry"].update(bbox=list(bounds), geometry_types=["Polygon"])
    # Without the GeoArrow field metadata: GDAL then ignores the GeoParquet CRS.
    return pa.schema([*fields, ref.field("geometry").with_metadata(None), ref.field("bbox")],
                     metadata={b"geo": json.dumps(geo).encode(), b"pandas": ref.metadata[b"pandas"]})


def _incoming(tiles: dict, merge: Merge) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Merged rows whose root is in another tile, as ``root tile -> (root ids, geometries)``."""
    rid = np.arange(merge.root.size)
    root_tile = merge.tile[merge.root]
    cross = (merge.root != rid) & (root_tile != merge.tile)
    found: dict[int, list] = defaultdict(list)
    parts = list(tiles.values())
    for k in np.unique(merge.tile[cross]):
        ids, _, geoms = _read_groups(parts[k]["home"], ["_local", "nin_kode_fkid", "geometry"])
        sel = np.flatnonzero(cross[ids])
        for t, idx in pd.Series(sel).groupby(root_tile[ids[sel]]):
            idx = idx.to_numpy()
            found[int(t)].append((merge.root[ids[idx]], geoms[idx]))
    return {t: (np.concatenate([r for r, _ in v]), np.concatenate([g for _, g in v])) for t, v in found.items()}


def _merge_tile(tb: pa.Table, gid: np.ndarray, k: int, merge: Merge, incoming) -> tuple[pa.Table, np.ndarray, np.ndarray]:
    """Drop the merged rows of tile *k* and union them (and the *incoming* ones) into their roots.

    Returns the kept rows, their ids and geometries; a root whose union falls apart
    (pieces touching only at a point) becomes one row per part.
    """
    geom = shapely.from_wkb(tb.column("geometry").to_numpy())
    root = merge.root[gid]
    kept = root == gid
    here = ~kept & (merge.tile[root] == k)
    roots, pieces = root[here], geom[here]
    if incoming is not None:
        roots, pieces = np.concatenate([roots, incoming[0]]), np.concatenate([pieces, incoming[1]])
    tb, gid, geom = tb.filter(pa.array(kept)), gid[kept], geom[kept]
    if roots.size:
        pos = pd.Index(gid).get_indexer(roots)
        assert (pos >= 0).all(), "merged rows whose root is missing"
        for p, idx in pd.Series(np.arange(roots.size)).groupby(pos).groups.items():
            geom[p] = shapely.union_all(np.concatenate([[geom[p]], pieces[np.asarray(idx)]]))
        parts, of = shapely.get_parts(geom, return_index=True)
        poly = shapely.get_type_id(parts) == 3
        parts, of = parts[poly], of[poly]
        if not np.array_equal(of, np.arange(geom.size)):
            tb, gid = tb.take(pa.array(of)), gid[of]
        geom = parts
    return tb, gid, geom


def write_ungridded(chunks: list[dict], hil: np.ndarray, region: np.ndarray, path, *,
                    crs: str = "EPSG:25833", progress: bool = True, merge: Merge | None = None) -> int:
    """Stream the home rows into GeoParquet *path* in Hilbert order, with ``nk_fid``.

    Tiles are written in the Hilbert order of their centres and rows within a tile by
    their own Hilbert distance, in row groups of :data:`ROW_GROUP` rows, so each row
    group covers a compact area; the ``bbox`` covering column (GeoParquet 1.1) lets
    readers skip row groups outside their view. With *merge* (:func:`eliminate_small`)
    the merged rows are unioned into the rows they are merged into. Returns the row count.
    """
    bounds = total_bounds(chunks)
    tiles = _home_tiles(chunks)
    keys = np.array(list(tiles), dtype=np.int64).reshape(-1, 2)
    tile_size = chunks[0]["tile_size"]
    centres = shapely.points(
        np.clip((keys[:, 0] + 0.5) * tile_size, bounds[0], bounds[2]),
        np.clip((keys[:, 1] + 0.5) * tile_size, bounds[1], bounds[3]),
    )
    order = np.argsort(gpd.GeoSeries(centres).hilbert_distance(total_bounds=bounds).to_numpy(), kind="stable")

    incoming = _incoming(tiles, merge) if merge is not None else {}
    schema = _out_schema(crs, bounds)
    buf, nbuf, rows = [], 0, 0
    with pq.ParquetWriter(path, schema, compression="snappy") as w:
        for i in order:
            tb, gid = _read_home(tiles[tuple(keys[i].tolist())]["home"])
            idx = np.argsort(hil[gid], kind="stable")
            tb, gid = tb.take(idx), gid[idx]
            if merge is not None:
                tb, gid, geom = _merge_tile(tb, gid, int(i), merge, incoming.get(int(i)))
                wkb = pa.array(shapely.to_wkb(geom), pa.binary())
                b = shapely.bounds(geom)
                bbox = pa.StructArray.from_arrays([pa.array(b[:, j]) for j in range(4)],
                                                  names=["xmin", "ymin", "xmax", "ymax"])
            else:
                wkb = tb.column("geometry")
                bbox = pa.StructArray.from_arrays([tb.column(c).combine_chunks() for c in BBOX_COLS],
                                                  names=["xmin", "ymin", "xmax", "ymax"])
            nk_fid = "NKM-" + pd.Series(region[gid]).astype(str).str.zfill(10)
            out = pa.table([pa.array(nk_fid, pa.string()), *(tb.column(c) for c in ATTR_COLS),
                            wkb, bbox], schema=schema)
            buf.append(out)
            nbuf += out.num_rows
            if nbuf >= ROW_GROUP:
                full = pa.concat_tables(buf)
                cut = nbuf - nbuf % ROW_GROUP
                w.write_table(full.slice(0, cut), row_group_size=ROW_GROUP)
                buf, nbuf = [full.slice(cut)], nbuf - cut
                rows += cut
                if progress:
                    print(f"\r  write: {rows:,} rows", end="", flush=True)
        if nbuf:
            w.write_table(pa.concat_tables(buf), row_group_size=ROW_GROUP)
            rows += nbuf
    if progress:
        print(f"\r  write: {rows:,} rows")
    return rows
