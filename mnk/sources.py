from logging import root
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
from sqlalchemy import union_all
import xdem
import shapely
import rasterio as rio
import rasterio.warp  # noqa: F401
from shapely import union_all

import mnk
import geoutils as gu
from osgeo import gdal

FYLKER = [
    "03_Oslo",
    "11_Rogaland",
    "15_More_og_Romsdal",
    "18_Nordland",
    "31_Ostfold",
    "32_Akershus",
    "33_Buskerud",
    "39_Vestfold",
    "40_Telemark",
    "42_Agder",
    "46_Vestland",
    "50_Trondelag",
    "55_Troms",
    "56_Finnmark",
]

REGIONS = {
    "vestland": ["More_og_Romsdal", "Vestland", "Rogaland"],
    "sor-ost": ["Agder", "Telemark", "Vestfold", "Ostfold", "Akershus", "Buskerud", "Oslo"],
    "midt": ["Trondelag", "Nordland"],
    "nord": ["Troms", "Finnmark"],
}


def dem_data():
    dem = xdem.DEM(
        rio.open("https://storage.googleapis.com/niva-geodata/MarintNaturKart/input/kartverket/dem50_norge.tif")
    )
    return dem


def sea_map_torrfall(fylker: list[str] = FYLKER):
    """Map basis data for the specified fylker or all

    Read output from `prepare_basis_depth_data`, if all fylker are specified `depth_training_data.geo.parquet` will be used
    it already have been preprocessed to add depth features from `features.depth_preprocess`.
    """

    county_files = []
    for f in fylker:
        code = next((c for c in FYLKER if c.endswith(f)))
        county_files.append(
            f"gs://niva-geodata/MarintNaturKart/input/kartverket/Basisdata_{code}_25833_torrfall.geo.parquet"
        )

    gdfs = [gpd.read_parquet(path) for path in county_files]

    gdf = gpd.GeoDataFrame(pd.concat(gdfs, ignore_index=True))
    del gdfs

    return gdf

def sea_map_basisdata(fylker: list[str] = FYLKER):
    """Map basis data for the specified fylker or all

    Read output from `prepare_basis_depth_data`, if all fylker are specified `depth_training_data.geo.parquet` will be used
    it already have been preprocessed to add depth features from `features.depth_preprocess`.
    """

    county_files = []
    for f in fylker:
        code = next((c for c in FYLKER if c.endswith(f)))
        county_files.append(
            f"gs://niva-geodata/MarintNaturKart/input/kartverket/Basisdata_{code}_25833_Dybdedata_Dybdeareal.geo.parquet"
        )

    gdfs = [gpd.read_parquet(path) for path in county_files]

    gdf_depth = gpd.GeoDataFrame(pd.concat(gdfs, ignore_index=True))
    del gdfs

    return gdf_depth


def hi_salinity():
    """Read HI salinity dataset

    https://kartkatalog.geonorge.no/metadata/norfjords160-saltholdighet/590a2f66-8b5d-4014-a7b6-9ffb0cf17dbd

    Direct download of the actual Float32 salinity values (WCS GetCoverage):
    https://kart.hi.no/mareano/marinegrunnkart_oseanografi/ows?service=WCS&version=2.0.1&request=GetCoverage&coverageId=marinegrunnkart_oseanografi:Norfjords_160_surf_salt_mean_UTM33&format=image/tiff
    """
    salinity_path = Path(__file__).resolve().parent.parent / Path(
        "hi/Norfjords_160_surf_salt_mean_UTM33.tif"
    )
    return gu.Raster(str(salinity_path))


SUBSTRAT_PADDED_PATH = (
    "gs://niva-geodata/MarintNaturKart/results/"
    "nisjedata-substrat-xgbclassifier_norge_latest_25833_padded.tif"
)
"""Padded substrate raster that defines the reference 50 m grid."""


def prepare_brakkvann(
    substrat_padded_path: str = SUBSTRAT_PADDED_PATH,
    max_fill_m: float = 2000.0,
):
    """Prepare brakkvann (brackish water) and gap-filled salinity rasters from HI salinity data.

    Reads the HI 2018-20 mean surface salinity and writes, in ``hi/``:

    1. ``Norfjords_160_surf_salt_mean_UTM33_brakkvann.tif``: brakkvann (1) where the
       salinity is below 18, else 0, on the native HI grid.
    2. ``Norfjords_160_surf_salt_mean_UTM33_50m_filled.tif``: the salinity on the 50 m grid
       of *substrat_padded_path*, with gaps in the HI grid filled from the surrounding
       values within *max_fill_m* (see :func:`write_salinity_filled`).
    3. ``Norfjords_160_surf_salt_mean_UTM33_brakkvann_50m_filled.tif``: brakkvann from (2),
       so the class and the salinity usikkerhet in 03a use the same values.
    """
    # Read with rasterio: geoutils Raster crashes (double free) on this file.
    salinity_path = Path(__file__).resolve().parent.parent / "hi/Norfjords_160_surf_salt_mean_UTM33.tif"
    with rio.open(salinity_path) as src:
        data = src.read(1)
        salinity = SimpleNamespace(transform=src.transform, crs=src.crs, nodata=src.nodata)

    invalid = ~np.isfinite(data)
    if salinity.nodata is not None:
        invalid |= data == salinity.nodata
    brakkvann_data = (data < SALINITY_BRAKKVANN_THRESHOLD).astype(np.uint8)
    brakkvann_data[invalid] = 255

    hi_dir = Path(__file__).resolve().parent.parent / "hi"
    output_path = hi_dir / "Norfjords_160_surf_salt_mean_UTM33_brakkvann.tif"
    with rio.open(
        output_path, "w", driver="GTiff", height=brakkvann_data.shape[0],
        width=brakkvann_data.shape[1], count=1, dtype="uint8", nodata=255,
        crs=salinity.crs, transform=salinity.transform, compress="lzw",
    ) as ds:
        ds.write(brakkvann_data, 1)
    print(f"Written brakkvann GeoTIFF to {output_path}")

    sal_path = hi_dir / "Norfjords_160_surf_salt_mean_UTM33_50m_filled.tif"
    brakk_path = hi_dir / "Norfjords_160_surf_salt_mean_UTM33_brakkvann_50m_filled.tif"
    write_salinity_filled(data, invalid, salinity.transform, salinity.crs, substrat_padded_path,
                          sal_path, brakk_path, max_fill_m=max_fill_m)
    print(f"Written 50 m filled salinity to {sal_path} and brakkvann to {brakk_path}")


SALINITY_BRAKKVANN_THRESHOLD = 18.0
"""Mean surface salinity below this value is brakkvann."""

SALINITY_NODATA = -9999.0


def write_salinity_filled(
    salinity_data,
    invalid,
    src_transform,
    src_crs,
    ref_path,
    salinity_out,
    brakk_out,
    max_fill_m: float = 2000.0,
    coast_fill: int = 3,
) -> None:
    """Interpolate salinity to the reference grid, fill gaps and derive brakkvann.

    1. Fill *coast_fill* native cells into land with nearest values so the bilinear
       kernel does not mix in nodata along the coast.
    2. Reproject the salinity bilinearly onto the grid of *ref_path* and mask it back to
       the original sea extent (nearest-reprojected validity).
    3. Fill the remaining gaps (cells the HI grid treats as land: around skerries,
       narrow sounds, along the coast) by inverse-distance weighting of the values
       within *max_fill_m* (GDAL ``FillNodata``). Gaps further away stay nodata.
    4. Write *salinity_out* (float32, nodata ``SALINITY_NODATA``) and *brakk_out*
       (1 where the filled salinity is below 18, 0 above, 255 where unknown).
    """
    sentinel = np.float32(SALINITY_NODATA)
    sal = np.where(invalid, sentinel, salinity_data).astype(np.float32)
    sal = mnk.vectorize.pad_nodata(sal, nodata=sentinel, iterations=coast_fill)
    valid_src = (~invalid).astype(np.uint8)

    with rio.open(ref_path) as ref:
        sal_dst = np.full((ref.height, ref.width), sentinel, dtype=np.float32)
        rio.warp.reproject(
            source=sal, destination=sal_dst,
            src_transform=src_transform, src_crs=src_crs, src_nodata=sentinel,
            dst_transform=ref.transform, dst_crs=ref.crs, dst_nodata=sentinel,
            resampling=rio.warp.Resampling.bilinear,
        )
        valid_dst = np.zeros((ref.height, ref.width), dtype=np.uint8)
        rio.warp.reproject(
            source=valid_src, destination=valid_dst,
            src_transform=src_transform, src_crs=src_crs,
            dst_transform=ref.transform, dst_crs=ref.crs,
            resampling=rio.warp.Resampling.nearest,
        )
        profile = ref.profile.copy()
        pixel = abs(ref.transform.a)
    sal_dst[valid_dst != 1] = sentinel
    del valid_dst, sal, valid_src

    # lzw: deflate crashes (pip pyarrow vs conda GDAL)
    profile.update(count=1, dtype="float32", nodata=float(sentinel), compress="lzw", tiled=True,
                   blockxsize=512, blockysize=512)
    with rio.open(salinity_out, "w", **profile) as ds:
        ds.write(sal_dst, 1)
    del sal_dst

    gdal.UseExceptions()
    ds = gdal.Open(str(salinity_out), gdal.GA_Update)
    gdal.FillNodata(ds.GetRasterBand(1), None, maxSearchDist=max_fill_m / pixel, smoothingIterations=0)
    ds = None

    profile.update(dtype="uint8", nodata=255)
    with rio.open(salinity_out) as src, rio.open(brakk_out, "w", **profile) as dst:
        for _, win in src.block_windows(1):
            s_ = src.read(1, window=win)
            out = np.where(s_ == sentinel, 255, (s_ < SALINITY_BRAKKVANN_THRESHOLD).astype(np.uint8))
            dst.write(out.astype(np.uint8), 1, window=win)


def load_direct_layer(rule: dict, crs: str = "EPSG:25833") -> gpd.GeoDataFrame:
    """Read the dataset of a :data:`mnk.rules.DIRECT_RULES` rule with its attributes.

    Applies the rule's ``column``/``values`` selection, reprojects to *crs* and buffers
    by ``buffer_m`` when set (point and line datasets). Each row keeps the polygonal
    part of its valid geometry as a MultiPolygon; rows without one are dropped.
    """
    url = str(rule["url"])
    gdf = gpd.read_parquet(url) if url.endswith(".parquet") else gpd.read_file(url)
    if rule.get("column") is not None:
        gdf = gdf.loc[gdf[rule["column"]].isin(rule["values"])]
    gdf = gdf.to_crs(crs)
    geom = gdf.geometry.to_numpy()
    if rule.get("buffer_m"):
        geom = shapely.buffer(geom, rule["buffer_m"])
    parts, row = shapely.get_parts(shapely.make_valid(geom), return_index=True)
    parts, sub = shapely.get_parts(parts, return_index=True)
    row = row[sub]
    poly = shapely.get_type_id(parts) == 3
    rows, part_row = np.unique(row[poly], return_inverse=True)
    out = gdf.iloc[rows].reset_index(drop=True)
    return out.set_geometry(gpd.GeoSeries(shapely.multipolygons(parts[poly], indices=part_row), crs=crs),
                            crs=crs)


def load_direct_mask(rule: dict, crs: str = "EPSG:25833") -> gpd.GeoDataFrame:
    """The polygons of :func:`load_direct_layer` as clean single polygons, without attributes."""
    layer = load_direct_layer(rule, crs)
    gdf = gpd.GeoDataFrame(geometry=layer.geometry.values, crs=crs).explode(index_parts=False)
    return gdf[~gdf.is_empty].reset_index(drop=True)


GROTTE_PERSONAL_COLUMNS: list[str] = ["NIVA kontakt"]
"""Columns of ``Grottedata.csv`` with personal data, left out of every output."""


def load_grotter(path, crs: str = "EPSG:25833") -> gpd.GeoDataFrame:
    """NIVA's marine caves (``Grottedata.csv``) as points in *crs*.

    The CSV is cp1252 with ``X``/``Y`` as WGS84 longitude/latitude; rows without
    coordinates and the :data:`GROTTE_PERSONAL_COLUMNS` are dropped.
    """
    df = pd.read_csv(path, encoding="cp1252").dropna(subset=["X", "Y"]).reset_index(drop=True)
    df = df.drop(columns=GROTTE_PERSONAL_COLUMNS, errors="ignore")
    return gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(df["X"], df["Y"]), crs=4326).to_crs(crs)


def marine_vanntyper():
    """Read marine vanntyper

    Read marine vanntyper from gs://niva-geodata/MarintNaturKart/input/mdir/NyTypologi2022.geo.parquet
    """
    return gpd.read_parquet("gs://niva-geodata/MarintNaturKart/input/mdir/NyTypologi2022.geo.parquet")


def bolge_exposure():
    """Read bolge exposure data

    Read bolge exposure raster with additional 2 pixel filling

    Bølgeeksponeringsmodellen (Isæus 2004, Isæus og Rygg 2005) er kjørt for Norge av Norsk institutt for vannforskning (NIVA), 
    tilgjengeliggjort som en del av kartgrunnlaget beskrevet i Bekkby m.fl. (2025) 
    til grunn for kartlegging etter Miljødirektoratets instruks (Miljødirektoratet 2026)

    """
    return gu.Raster("gs://niva-geodata/MarintNaturKart/input/niva/EswmRaster_filled_cog.tif")

def prepare_grid():
    """Prepare the SSB 1 km statistical grid.

    Converts the national SSB 1 km grid (``SSB_Ruter1km`` layer) from GML to
    GeoParquet. Data downloaded from Geonorge:
    https://kartkatalog.geonorge.no/metadata/statistisk-rutenett-1000m/32ac0653-d95c-456e-8f26-54b9a7a3ca9c
    """

    layer = "SSB_Ruter1km"
    base = Path(__file__).resolve().parent.parent / "ssb"
    gml_path = base / "Basisdata_0000_Norge_25833_StatistiskRutenett1km_GML.gml"
    output_path = base / "Basisdata_0000_Norge_25833_StatistiskRutenett1km.geo.parquet"
    gdf = gpd.read_file(gml_path, layer=layer)
    gdf.to_parquet(output_path, compression="snappy")
    return output_path


def prepare_eu_grid():
    """Prepare the EU reference 1 km grid for Norway.

    Converts the EEA EU reference grid (``NO_1km`` layer, EPSG:3035) from
    GeoPackage to GeoParquet and derives the ``rute_fkid`` "Rute kode" used by
    the datamodell (``EofOrigin_km``\\_``NofOrigin_km``, e.g. ``3897_3674``).
    The original ``CellCode`` (e.g. ``1kmE3897N3674``) is retained.

    Data downloaded from the EEA reference grid:
    https://www.eea.europa.eu/en/datahub/datahubitem-view/3c362237-daa4-45e2-8c16-aaadfb1a003b
    """

    layer = "NO_1km"
    base = Path(__file__).resolve().parent.parent / "eu"
    gpkg_path = base / "NO_1km.gpkg"
    output_path = base / "NO_1km.geo.parquet"
    gdf = gpd.read_file(gpkg_path, layer=layer)
    gdf["rute_fkid"] = (
        (gdf["EofOrigin"] // 1000).astype(int).astype(str)
        + "_"
        + (gdf["NofOrigin"] // 1000).astype(int).astype(str)
    )
    gdf.to_parquet(output_path, compression="snappy")
    return output_path


def prepare_torrfall():
    """Prepare torrfall.

    Data downloaded from Geonorge, at https://kartkatalog.geonorge.no/metadata/sjoekart-dybdedata/2751aacf-5472-4850-a208-3532a51c529a?search=basisdata%20sj%C3%B8
    
    """
    
    torrfall_layer = "Tørrfall"
    for region in FYLKER:
        gml_path = Path(__file__).resolve().parent.parent / f"geonorge/Basisdata_{region}_25833_Dybdedata_GML.gml"
        output_path = Path(__file__).resolve().parent.parent / Path(
            f"geonorge/Basisdata_{region}_25833_torrfall.geo.parquet"
        )
        gdf_torrfall = gpd.read_file(gml_path, layer=torrfall_layer)
        gdf_torrfall.to_parquet(output_path, compression="snappy")


def prepare_depth_point_data():
    """Extract Dybdepunkt point layer from GML files.

    These are measured depth soundings that are more accurate than the
    min/max ranges on the Dybdeareal polygons, especially for large
    polygons with wide depth ranges.  Output is saved as geoparquet
    per region.
    """
    for region in FYLKER:
        gml_path = Path(__file__).resolve().parent.parent / f"geonorge/Basisdata_{region}_25833_Dybdedata_GML.gml"
        output_path = Path(__file__).resolve().parent.parent / Path(
            f"geonorge/Basisdata_{region}_25833_Dybdepunkt.geo.parquet"
        )

        gdf = gpd.read_file(gml_path, layer="Dybdepunkt", columns=["dybde"])
        gdf = gdf[["dybde", "geometry"]]
        gdf.to_parquet(output_path, compression="snappy")
        print(f"  {region}: {len(gdf)} depth points -> {output_path}")



def depth_point_data(fylker: list[str] = FYLKER) -> gpd.GeoDataFrame:
    """Read prepared depth point data for the given fylker.

    Returns a GeoDataFrame with columns ``dybde`` and ``geometry`` (points).
    """
    county_files = []
    for f in fylker:
        code = next((c for c in FYLKER if c.endswith(f)))
        path = f"gs://niva-geodata/MarintNaturKart/input/kartverket/Basisdata_{code}_25833_Dybdepunkt.geo.parquet"
        county_files.append(path)

    gdfs = [gpd.read_parquet(p) for p in county_files]
    return gpd.GeoDataFrame(pd.concat(gdfs, ignore_index=True))


def prepare_sea_basis_depth_data():
    """Prepare basis depth data for processing.

    Data downloaded from Geonorge, at https://kartkatalog.geonorge.no/metadata/sjoekart-dybdedata/2751aacf-5472-4850-a208-3532a51c529a?search=basisdata%20sj%C3%B8
    This data is used as a basis for further analysis and modeling and output saved to geoparquet format.
    """
    layer = "Dybdeareal"
    torrfall_layer = "Tørrfall"
    for region in FYLKER:
        gml_path = Path(__file__).resolve().parent.parent / f"geonorge/Basisdata_{region}_25833_Dybdedata_GML.gml"
        output_path = Path(__file__).resolve().parent.parent / Path(
            f"geonorge/Basisdata_{region}_25833_Dybdedata_{layer}.geo.parquet"
        )
        gdf = gpd.read_file(gml_path, layer=layer)
        gdf_torrfall = gpd.read_file(gml_path, layer=torrfall_layer)
        gdf_torrfall["minimumsdybde"] = 0
        gdf_torrfall["maksimumsdybde"] = 0.5
        gdf = pd.concat([gdf, gdf_torrfall], ignore_index=True)
       
        gdf.to_parquet(output_path, compression="snappy")
        print(f"Written GeoParquet to {output_path}")


WATER_MASK_PATH = (
    "field/water-mask-norway_FKB-osm-border-dissolved-fullres_v3-grunnlinje-1-nautisk-mil_25833_20260924.gpkg"
)


# Gaps at least this large (m²) are treated as standing waterbodies (possible
# brakkvannspoll), split off to their own file instead of merged into tørrfall.
BRAKKVANNSPOLL_MIN_AREA = 5e4  # 5 ha


def prepare_torrfall_filled(
    water_path: str = WATER_MASK_PATH,
    max_area: float | None = None,
    brakkvannspoll_min_area: float = BRAKKVANNSPOLL_MIN_AREA,
    tile_size: float = 5_000.0,
    workers: int = 4,
) -> Path:
    """Merge water enclosed between tørrfall and land into tørrfall; run once.

    The water mask (fits the land line) is cut by tørrfall; standalone water
    pieces cut off from the open sea are added to tørrfall
    (:func:`mnk.vectorize.fill_torrfall_gaps`). Output has a ``_gap`` column
    (False = original tørrfall, True = added piece).

    Added pieces at least ``brakkvannspoll_min_area`` m² are unusually large
    enclosed waterbodies (possible brakkvannspoll) rather than tidal flat; they
    are excluded from the filled tørrfall and written separately to
    ``geonorge/possible_brakkvannspoll_25833.geo.parquet``.

    Filled tørrfall written to
    ``geonorge/torrfall-filled_norge_25833.geo.parquet``.
    """
    crs = "EPSG:25833"
    root = Path(__file__).resolve().parent.parent
    print("Reading tørrfall ...", flush=True)
    torrfall = sea_map_torrfall().to_crs(crs)[["geometry"]].reset_index(drop=True)
    torrfall["geometry"] = shapely.make_valid(torrfall.geometry.to_numpy())
    print("Reading water mask ...", flush=True)
    water = gpd.read_file(root / water_path, columns=[]).to_crs(crs)[["geometry"]]

    gaps = mnk.vectorize.fill_torrfall_gaps(
        torrfall, water, tile_size=tile_size, max_area=max_area, workers=workers
    )
    del water

    is_poll = shapely.area(gaps.geometry.to_numpy()) >= brakkvannspoll_min_area
    polls = gaps[is_poll].reset_index(drop=True)
    gaps = gaps[~is_poll].reset_index(drop=True)
    poll_path = root / "geonorge/possible_brakkvannspoll_25833.geo.parquet"
    polls.to_parquet(poll_path, compression="snappy")
    print(
        f"Written {len(polls):,} possible brakkvannspoll "
        f"(>= {brakkvannspoll_min_area/1e4:g} ha) to {poll_path}"
    )

    out = gpd.GeoDataFrame(
        pd.concat([torrfall.assign(_gap=False), gaps.assign(_gap=True)], ignore_index=True),
        crs=crs,
    )

    output_path = root / "geonorge/torrfall-filled_norge_25833.geo.parquet"
    print(f"Writing {output_path} ...", flush=True)
    out.to_parquet(output_path, compression="snappy")
    print(f"Written {len(out):,} polygons ({len(gaps):,} added) to {output_path}")
    return output_path


def prepare_land_data():
    """Prepare basis depth data for processing.

    Data downloaded from Geonorge, at https://kartkatalog.geonorge.no/metadata/sjoekart-dybdedata/2751aacf-5472-4850-a208-3532a51c529a?search=basisdata%20sj%C3%B8
    This data is used as a basis for further analysis and modeling and output saved to geoparquet format.
    """
    layer = "Landareal"

    crs = "EPSG:25833"
    
    gdf_list = []
    for region in FYLKER:
        gml_path = Path(__file__).resolve().parent.parent / f"geonorge/Basisdata_{region}_25833_Dybdedata_GML.gml"
        gdf = gpd.read_file(gml_path, layer=layer)
        gdf_list.append(gdf.to_crs(crs).geometry.values)
    
    geoms = np.concatenate(gdf_list)
    geoms = shapely.make_valid(geoms)
    
    output_path = Path(__file__).resolve().parent.parent / "geonorge/Basisdata_Landareal.gpkg"
    
    gdf = gpd.GeoDataFrame(geometry=geoms, crs=crs)
    gdf.to_file(output_path, layer="landareal", driver="GPKG")
    gdf.to_parquet(Path(__file__).resolve().parent.parent / "geonorge/Basisdata_Landareal.geo.parquet", compression="snappy")
    union_geom = union_all(geoms)
    del geoms
    
    gdf_union = gpd.GeoDataFrame(geometry=[union_geom], crs=crs)
    gdf_union.to_file(output_path, layer="landareal_union", driver="GPKG")
    
    print(f"Written GeoPackage to {output_path}")


def prepare_bunnsediment_kornstor_detalj():
    """Prepare bunnsediment kornstor detalj data for processing.

    Data downloaded from Geonorge, at https://kartkatalog.geonorge.no/metadata/bunnsedimenter-kornstoerrelse-detaljert/79f0f17d-9f62-456d-b1a9-2a8c754c51c4
    """
    sediments_detailed = Path(__file__).resolve().parent.parent / Path(
        "ngu_sediment/Geologi_0000_Norge_25833_BunnsedimentKornstorDetalj_GML/BunnsedimentKornstorDetalj.gml"
    )
    output_path = Path(__file__).resolve().parent.parent / Path(
        "ngu_sediment/BunnsedimentKornstorDetalj.geo.parquet"
    )
    subkart.utils.to_geoparquet(sediments_detailed, "KornstrFlate", output_path)


def prepare_marine_vanntyper():
    """Prepare marine vann typer data for processing.

    Data downloaded from MDir, at https://dataleveranser.miljodirektoratet.no/nedlasting/b0fa9d93-dd2d-48fd-a89f-8fa224555c4d/
    """
    marine_vanntyper = Path(__file__).resolve().parent.parent / Path(
        "mdir/NyTypologi2022.shp"
    )
    output_path = Path(__file__).resolve().parent.parent / Path(
        "mdir/NyTypologi2022.geo.parquet"
    )
    subkart.utils.to_geoparquet(marine_vanntyper, None, output_path)


def prepare_mv_aoi():
    """
    Prepare area of interest (AOI) data for processing.

    Combines marine vanntyper and missing area geometries into a single AOI.
    """


    crs = "EPSG:25833"

    geoms = np.concatenate([
        mnk.sources.marine_vanntyper().to_crs(crs).geometry.values,
        gpd.read_parquet("gs://niva-geodata/MarintNaturKart/aux/aoi_missing.geo.parquet").to_crs(crs).geometry.values,
    ])
    geoms = shapely.make_valid(geoms)

    gpd.GeoDataFrame(geometry=geoms, crs=crs).to_parquet("aoi_from_marine_vanntyper.geo.parquet")

    union_geom = union_all(geoms)
    del geoms

    gpd.GeoDataFrame(geometry=[union_geom], crs=crs).to_parquet("aoi_from_marine_vanntyper_union.geo.parquet")

