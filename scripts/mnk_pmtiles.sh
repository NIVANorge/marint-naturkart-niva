#!/usr/bin/env bash
# Build marint-naturkart PMTiles that render well when zoomed out.
#
# Low zooms (0-LOW_MAX): only nin_kode_fkid is kept and adjacent polygons of the
#   same class are coalesced (effectively a dissolve), so the 1 km grid split and
#   millions of small polygons do not get dropped and leave holes.
# High zooms (LOW_MAX+1 - 14): all attributes, full detail.
# The two tile sets are joined into one PMTiles file.
#
#   pixi run mnk-pmtiles [SRC] [OUT]
# SRC is a GeoPackage or GeoParquet in EPSG:25833 (default: the ungridded output of 05);
# OUT defaults to SRC with .pmtiles for .gpkg/.geo.parquet.
set -euo pipefail

SRC=${1:-marint-naturkart-ungridded_norge_2026_25833.geo.parquet}
base=${SRC%.gpkg}
base=${base%.parquet}
base=${base%.geo}
OUT=${2:-$base.pmtiles}
if [ ! -f "$SRC" ]; then
  echo "Error: $SRC not found" >&2
  exit 1
fi
LOW_MAX=${LOW_MAX:-10}
LAYER=nin
TMP=$(mktemp -d -p "$(dirname "$OUT")")
trap 'rm -rf "$TMP"' EXIT

# -s_srs: GDAL ignores the GeoParquet CRS when the geometry column carries GeoArrow
# extension metadata (ungridded files from 05 before it stopped writing it).
to_geojsonseq() {
  ogr2ogr -f GeoJSONSeq -s_srs EPSG:25833 -t_srs EPSG:4326 /vsistdout/ "$SRC" "$@"
}

echo "Low zooms 0-$LOW_MAX (nin_kode_fkid, coalesced)"
to_geojsonseq -select nin_kode_fkid | tippecanoe -o "$TMP/low.pmtiles" \
  -l "$LAYER" -Z0 -z"$LOW_MAX" \
  --coalesce --coalesce-densest-as-needed --detect-shared-borders \
  --extend-zooms-if-still-dropping --force

echo "High zooms $((LOW_MAX + 1))-14 (all attributes)"
to_geojsonseq | tippecanoe -o "$TMP/high.pmtiles" \
  -l "$LAYER" -Z$((LOW_MAX + 1)) -z14 \
  --coalesce-densest-as-needed --detect-shared-borders \
  --extend-zooms-if-still-dropping --force

tile-join -o "$OUT" --force --no-tile-size-limit "$TMP/low.pmtiles" "$TMP/high.pmtiles"
echo "Wrote $OUT"
