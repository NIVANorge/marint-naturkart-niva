"""Notebook 06 in bounded memory: split the ungridded map by the 1 km grid, sort, number fragments.

1. :func:`split_chunked` splits the ungridded GeoParquet in worker processes. Each
   batch reads only the grid cells near it (:func:`prepare_grid` writes the grid in
   small, spatially sorted row groups) and writes its fragments grouped by *block*:
   the first :data:`BLOCK_PREFIX` characters of ``rute_fkid``.
2. :func:`write_sorted` sorts and writes one block at a time. Codes sharing a prefix
   are adjacent in string order, so the blocks in order, each sorted by
   ``(rute_fkid, Hilbert)``, give the global order. ``nk_fragment_id`` counts each
   ``nk_fid``'s fragments in that order, with the counts carried across blocks.
3. :func:`check_fragment_ids` streams the output and checks the numbering.
"""

from __future__ import annotations

import io
import json
from functools import lru_cache
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.fs as pafs
import pyarrow.parquet as pq
import shapely

from mnk.vectorize import _run_tiles

BLOCK_PREFIX: int = 7
"""``rute_fkid`` prefix length of a block; ``1kmE432`` is a 10 km wide column of cells."""

GRID_ROW_GROUP: int = 4096
WRITE_SLICE: int = 500_000
GRID_BBOX = ["_xmin", "_ymin", "_xmax", "_ymax"]


def prepare_grid(grid: gpd.GeoDataFrame, path) -> Path:
    """Write *grid* (``rute_fkid``, geometry) sorted by x, in small row groups with bbox columns."""
    b = grid.geometry.bounds.to_numpy()
    out = grid[["rute_fkid", grid.geometry.name]].assign(**{c: b[:, i] for i, c in enumerate(GRID_BBOX)})
    out = out.sort_values(["_xmin", "_ymin"], kind="stable").reset_index(drop=True)
    out.to_parquet(path, row_group_size=GRID_ROW_GROUP)
    return Path(path)


def _grid_near(path: str, bounds) -> tuple[np.ndarray, np.ndarray]:
    """``rute_fkid`` and geometry of the grid cells whose bbox meets *bounds*."""
    minx, miny, maxx, maxy = (float(v) for v in bounds)
    t = pq.read_table(path, columns=["rute_fkid", "geometry"], filters=[
        ("_xmin", "<=", maxx), ("_xmax", ">=", minx), ("_ymin", "<=", maxy), ("_ymax", ">=", miny),
    ])
    return t.column("rute_fkid").to_numpy(zero_copy_only=False), shapely.from_wkb(t.column("geometry").to_numpy())


def split_chunk(chunk: gpd.GeoDataFrame, cell_id: np.ndarray, cells: np.ndarray) -> gpd.GeoDataFrame:
    """Split *chunk* by the grid *cells*; fragments carry ``rute_fkid`` and ``rute_grense``."""
    src_idx, cell_idx = shapely.STRtree(cells).query(chunk.geometry.to_numpy(), predicate="intersects")
    geoms = chunk.geometry.to_numpy()[src_idx]
    hit = cells[cell_idx]
    # Polygons fully inside one cell are not cut; the rest get a grid-cell edge.
    inside = shapely.contains_properly(hit, geoms) | shapely.covers(hit, geoms)
    out_geom = geoms.copy()
    out_geom[~inside] = shapely.intersection(geoms[~inside], hit[~inside])
    out = chunk.iloc[src_idx].drop(columns=chunk.geometry.name).reset_index(drop=True)
    out["rute_fkid"] = cell_id[cell_idx]
    out["rute_grense"] = ~inside
    out = gpd.GeoDataFrame(out, geometry=out_geom, crs=chunk.crs)
    out = out.explode(index_parts=False)
    out = out[(out.geom_type == "Polygon") & ~out.geometry.is_empty]
    return out.reset_index(drop=True)


@lru_cache(maxsize=None)
def _open(url: str) -> pq.ParquetFile:
    fs, path = pafs.FileSystem.from_uri(url)
    return pq.ParquetFile(path, filesystem=fs)


def _input_types(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Cast the attribute columns of *table* back to their types in the input *schema*.

    A column that is all NA in a batch can come back as another type (``null`` with
    object-backed pandas strings), which would give the parts different schemas.
    """
    for i, f in enumerate(table.schema):
        if f.name != "geometry" and f.name in schema.names and f.type != schema.field(f.name).type:
            table = table.set_column(i, f.name, table.column(i).cast(schema.field(f.name).type))
    return table


def _split_task(task):
    """Worker for :func:`split_chunked`: some row groups of the ungridded file, one part per batch."""
    url, row_groups, batch_rows, grid_path, grid_bounds, out_dir, key, crs, prefix = task
    pf = _open(url)
    columns = [c for c in pf.schema_arrow.names if c != "bbox"]
    results = []
    for j, batch in enumerate(pf.iter_batches(batch_size=batch_rows, row_groups=row_groups, columns=columns)):
        tb = pa.Table.from_batches([batch])
        geom = shapely.make_valid(shapely.from_wkb(tb.column("geometry").to_numpy()))
        chunk = gpd.GeoDataFrame(tb.drop_columns(["geometry"]).to_pandas(), geometry=geom, crs=crs)
        out = split_chunk(chunk, *_grid_near(grid_path, shapely.total_bounds(geom)))
        out["_hilbert"] = out.geometry.hilbert_distance(total_bounds=grid_bounds)
        table = _input_types(pa.table(out.to_arrow(geometry_encoding="WKB")), pf.schema_arrow)
        block = pc.utf8_slice_codeunits(table.column("rute_fkid"), 0, prefix).to_numpy(zero_copy_only=False)
        path = Path(out_dir) / f"part_{key:05d}_{j:03d}.parquet"
        blocks = {}
        if len(out):
            with pq.ParquetWriter(path, table.schema, compression="snappy") as w:
                for rg, (b, idx) in enumerate(pd.Series(block).groupby(block, sort=True).indices.items()):
                    w.write_table(table.take(idx), row_group_size=len(idx))
                    blocks[b] = rg
        results.append({"path": str(path), "rows_in": len(chunk), "rows": len(out), "blocks": blocks})
    return results


def split_chunked(
    url: str,
    grid_path,
    out_dir,
    *,
    grid_bounds,
    batch_rows: int = 50_000,
    processes: int = 4,
    crs: str = "EPSG:25833",
    prefix: int = BLOCK_PREFIX,
    progress: bool = True,
) -> list[dict]:
    """Split the GeoParquet at *url* (local path or ``gs://``) by the grid at *grid_path*.

    Consecutive row groups go to one worker until they reach *batch_rows*; a worker
    splits at most *batch_rows* rows at a time. ``_hilbert`` is the fragment's Hilbert
    distance within *grid_bounds*. Returns the parts, in input order, as
    ``{"path", "rows_in", "rows", "blocks": {block: row_group}}``.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _open.cache_clear()
    md = _open(url).metadata
    groups, cur, n = [], [], 0
    for i in range(md.num_row_groups):
        cur.append(i)
        n += md.row_group(i).num_rows
        if n >= batch_rows:
            groups.append(cur)
            cur, n = [], 0
    if cur:
        groups.append(cur)

    tasks = ((k, (url, rgs, batch_rows, str(grid_path), tuple(grid_bounds), out_dir, k, crs, prefix))
             for k, rgs in enumerate(groups))
    results: dict[int, list[dict]] = {}
    rows_in = rows_out = 0

    def done(k, res):
        nonlocal rows_in, rows_out
        results[k] = res
        rows_in += sum(r["rows_in"] for r in res)
        rows_out += sum(r["rows"] for r in res)
        if progress:
            print(f"\r  split: {rows_in:,}/{md.num_rows:,} -> {rows_out:,} fragments", end="", flush=True)

    _run_tiles(_split_task, tasks, processes, done)
    if progress:
        print()
    assert rows_in == md.num_rows, f"split read {rows_in:,} of {md.num_rows:,} rows"
    return [r for k in sorted(results) for r in results[k] if r["rows"]]


def _fid_number(nk_fid: pa.ChunkedArray) -> np.ndarray:
    """The number in ``NKM-<number>``."""
    if not pc.all(pc.starts_with(nk_fid, "NKM-")).as_py():
        raise ValueError("nk_fid not of the form NKM-<number>")
    return pc.cast(pc.utf8_slice_codeunits(nk_fid, 4), pa.int64()).to_numpy()


def _occurrence(ids: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """For each position, how many earlier positions hold the same id; plus each id and its count."""
    order = np.argsort(ids, kind="stable")
    s = ids[order]
    starts = np.flatnonzero(np.r_[True, s[1:] != s[:-1]]) if s.size else np.empty(0, np.int64)
    counts = np.diff(np.r_[starts, s.size])
    occ = np.empty(ids.size, dtype=np.int64)
    occ[order] = np.arange(s.size) - np.repeat(starts, counts)
    return occ, s[starts], counts


class _Counter:
    """Per-``nk_fid`` running count, as a growing integer array indexed by the fid number."""

    def __init__(self):
        self.n = np.zeros(1 << 20, dtype=np.int64)

    def take(self, ids: np.ndarray) -> np.ndarray:
        """Running numbers (1-based) for *ids* in order, continuing from earlier calls."""
        if ids.size and ids.max() >= self.n.size:
            grown = np.zeros(max(int(ids.max()) + 1, 2 * self.n.size), dtype=np.int64)
            grown[: self.n.size] = self.n
            self.n = grown
        occ, uniq, counts = _occurrence(ids)
        out = self.n[ids] + occ + 1
        self.n[uniq] += counts
        return out


def _fragment_ids(nk_fid: pa.ChunkedArray, counter: _Counter) -> pa.Array:
    frag = counter.take(_fid_number(nk_fid))
    suffix = pa.array(pd.Series(frag).astype(str).str.zfill(4).to_numpy(), pa.string())
    return pc.binary_join_element_wise(pc.cast(nk_fid, pa.string()), suffix, "-")


def _geo_metadata(crs) -> bytes:
    buf = io.BytesIO()
    gpd.GeoDataFrame(geometry=gpd.GeoSeries([], crs=crs)).to_parquet(buf)
    buf.seek(0)
    geo = json.loads(pq.read_schema(buf).metadata[b"geo"])
    geo["columns"]["geometry"]["geometry_types"] = ["Polygon"]
    return json.dumps(geo).encode()


def write_sorted(parts: list[dict], path, columns: list[str], *, crs: str = "EPSG:25833",
                 progress: bool = True) -> int:
    """Write the fragments of *parts* to *path*, sorted by ``(rute_fkid, _hilbert)``, with ``nk_fragment_id``.

    *columns* is the output column order (``geometry`` is added last). Ties keep the
    order of *parts*, as the sort is stable. Returns the row count.
    """
    blocks: dict[str, list[tuple[str, int]]] = {}
    for p in parts:
        for b, rg in p["blocks"].items():
            blocks.setdefault(b, []).append((p["path"], rg))

    counter = _Counter()
    schema, rows = None, 0
    writer = None
    try:
        for bi, b in enumerate(sorted(blocks)):
            tb = pa.concat_tables(pq.ParquetFile(p).read_row_group(rg) for p, rg in blocks[b])
            gi = tb.schema.get_field_index("geometry")
            tb = tb.set_column(gi, "geometry", pc.cast(tb.column("geometry"), pa.large_binary()))
            tb = tb.take(pc.sort_indices(tb, sort_keys=[("rute_fkid", "ascending"), ("_hilbert", "ascending")]))
            tb = tb.append_column("nk_fragment_id", _fragment_ids(tb.column("nk_fid"), counter))
            tb = tb.select([*columns, "geometry"])
            if writer is None:
                schema = tb.schema.set(tb.schema.get_field_index("geometry"), pa.field("geometry", pa.binary()))
                schema = schema.set(schema.get_field_index("nk_fragment_id"), pa.field("nk_fragment_id", pa.string()))
                schema = schema.with_metadata({b"geo": _geo_metadata(crs)})
                writer = pq.ParquetWriter(path, schema, compression="snappy")
            for i in range(0, tb.num_rows, WRITE_SLICE):
                writer.write_table(tb.slice(i, WRITE_SLICE).cast(schema))
            rows += tb.num_rows
            if progress:
                print(f"\r  write: {bi + 1:,}/{len(blocks):,} blocks, {rows:,} fragments", end="", flush=True)
    finally:
        if writer is not None:
            writer.close()
    if progress:
        print()
    return rows


def check_fragment_ids(path, batch_rows: int = 1_000_000) -> int:
    """Check *path*: ``rute_fkid`` never decreases and each ``nk_fid``'s fragments are ``<nk_fid>-0001``,
    ``-0002``, … in file order, so every ``nk_fragment_id`` is unique. Returns the row count.
    """
    pf = pq.ParquetFile(path)
    counter = _Counter()
    last_cell, rows = None, 0
    for batch in pf.iter_batches(batch_size=batch_rows, columns=["nk_fid", "nk_fragment_id", "rute_fkid"]):
        cell = batch.column("rute_fkid")
        if len(cell):
            if last_cell is not None and cell[0].as_py() < last_cell:
                raise AssertionError(f"rute_fkid decreases at row {rows:,}")
            if len(cell) > 1 and not pc.all(pc.less_equal(cell.slice(0, len(cell) - 1), cell.slice(1))).as_py():
                raise AssertionError(f"rute_fkid decreases within rows {rows:,}-{rows + len(cell):,}")
            last_cell = cell[-1].as_py()
        expected = _fragment_ids(pa.chunked_array([batch.column("nk_fid")]), counter)
        bad = pc.not_equal(pc.cast(batch.column("nk_fragment_id"), pa.string()), expected)
        if pc.any(bad).as_py():
            i = pc.index(bad, True).as_py()
            raise AssertionError(f"nk_fragment_id {batch.column('nk_fragment_id')[i]} at row {rows + i:,}, "
                                 f"expected {expected[i]}")
        rows += len(batch)
    return rows
