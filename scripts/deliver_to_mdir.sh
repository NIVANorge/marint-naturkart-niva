#!/usr/bin/env bash
# Deliver the Marint Naturkart datasets to Miljødirektoratet's Azure Blob Storage.
#
#   export AZURE_SAS_URL="https://<account>.blob.core.windows.net/<container>/<path>?<sas>"
#   bash scripts/deliver_to_mdir.sh                  # dry run (default): shows what would be copied
#   bash scripts/deliver_to_mdir.sh --no-dry-run     # copy
#   bash scripts/deliver_to_mdir.sh --only geotiff   # one section: nr | gpkg | geotiff | lidar
#   bash scripts/deliver_to_mdir.sh --list           # files at the destination, with metadata
#   bash scripts/deliver_to_mdir.sh --print-remote   # rclone remote for manual use
#
# Layout at the destination (<container>/<path>/data), as data/fieldgeo: one folder per
# producer, one folder per product (the start of the file names), then gpkg/ and geotiff/:
#   nr/nkm-drone-seabee-habitat/{gpkg,geotiff}/   SeaBee drone habitat maps and rasters (MinIO)
#   niva/nkm-nin-hovedtyper/gpkg/                 NiN hovedtyper from notebook 06 (GCS)
#   niva/nkm-nin-hovedtyper/tegneregler/          QGIS styles for it (stylesheets/nin-hovedtyper/qml)
#   niva/nkm-direkte-datasett/gpkg/               direct datasets from notebook 06 (GCS)
#   niva/nkm-utbredelsesmodell/gpkg/              niche model from notebook 06 (GCS)
#   niva/nkm-utbredelsesmodell/geotiff/           input rasters of notebooks 03a and 03b (GCS),
#                                                 renamed to nkm-utbredelsesmodell-<navn>_norge_2026_25833.tif
#   niva/nkm-lidar-drone-seabee/geotiff/          drone lidar CHM, DSM and DTM (MinIO)
#
# Every blob gets metadata pointing to its source; files made in this repository also
# point to the repository, commit and notebook. Azure metadata keys may not contain
# '-' and values must be ASCII (no æ, ø, å).
#
# Remotes: SEABEE_REMOTE (default "seabee") and GCS_REMOTE (default "gcs") are rclone
# remotes. DELIVER_TARGET=<rclone path> replaces Azure, e.g. a local folder for a test.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SEABEE="${SEABEE_REMOTE:-seabee}:nrdata/marint_naturkart"
LIDAR="${SEABEE_REMOTE:-seabee}:niva-tidy/LIDAR/20261130-MDIR_MNK_delivery/NIVA_data_delivery_01-12-2026"
GCS="${GCS_REMOTE:-gcs}:niva-geodata/MarintNaturKart"

# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------
DRY_RUN=true
ACTION=deliver
ONLY=all
while [ $# -gt 0 ]; do
    case "$1" in
        --no-dry-run)   DRY_RUN=false ;;
        --dry-run)      DRY_RUN=true ;;
        --list)         ACTION=list ;;
        --print-remote) ACTION=print-remote ;;
        --only)         ONLY="$2"; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
    shift
done
case "$ONLY" in
    all|nr|gpkg|geotiff|lidar) ;;
    *) echo "--only must be nr, gpkg, geotiff or lidar" >&2; exit 1 ;;
esac

# ---------------------------------------------------------------------------
# Destination
# ---------------------------------------------------------------------------
if [ -n "${DELIVER_TARGET:-}" ]; then
    TARGET="$DELIVER_TARGET"
else
    if [ -z "${AZURE_SAS_URL:-}" ]; then
        echo "Error: AZURE_SAS_URL is not set." >&2
        exit 1
    fi
    url="${AZURE_SAS_URL%%\?*}"                 # https://<account>.blob.core.windows.net/<container>/<path>
    SAS_QUERY="${AZURE_SAS_URL#*\?}"
    host_and_path="${url#https://}"
    AZURE_ACCOUNT="${host_and_path%%.*}"
    container_and_path="${host_and_path#*/}"
    AZURE_CONTAINER="${container_and_path%%/*}"
    AZURE_PATH="${container_and_path#"$AZURE_CONTAINER"}"
    AZURE_PATH="${AZURE_PATH#/}"
    AZURE_PATH="${AZURE_PATH%/}"
    SAS_URL="https://${AZURE_ACCOUNT}.blob.core.windows.net/?${SAS_QUERY}"
    # The SAS key only covers the delivery folder, so rclone must not try to create the container.
    TARGET=":azureblob,sas_url='${SAS_URL}',no_check_container=true:${AZURE_CONTAINER}${AZURE_PATH:+/$AZURE_PATH}/data"
    SAS_EXPIRY=$(echo "$SAS_QUERY" | grep -o 'se=[^&]*' | sed 's/se=//; s/%3A/:/g' || true)
fi

if [ "$ACTION" = print-remote ]; then
    echo "$TARGET"
    exit 0
fi

if [ "$ACTION" = list ]; then
    rclone lsjson --recursive --files-only --metadata "$TARGET"
    exit 0
fi

# ---------------------------------------------------------------------------
# Metadata shared by all blobs, and by the blobs made in this repository
# ---------------------------------------------------------------------------
COMMIT=$(git -C "$REPO" rev-parse HEAD)
if [ -n "$(git -C "$REPO" status --porcelain --untracked-files=no)" ]; then
    echo "Warning: uncommitted changes; source_commit=$COMMIT does not describe them." >&2
fi
if [ -z "$(git -C "$REPO" branch --remotes --contains "$COMMIT")" ]; then
    echo "Warning: $COMMIT is not pushed; source_commit points to code nobody else can see." >&2
fi

ALL_META=(
    "project=Marint Naturkart"
    "delivered_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
)
REPO_META=(
    "producer=NIVA"
    "source_repo=https://github.com/NIVANorge/marint-naturkart-niva"
    "source_commit=$COMMIT"
)

RCLONE_FLAGS=(--transfers 4 --metadata)
if [ "$DRY_RUN" = true ]; then
    RCLONE_FLAGS+=(--dry-run)
else
    RCLONE_FLAGS+=(--progress)
fi

# Human-readable location of an rclone source, for the "source" metadata.
source_label() {
    case "$1" in
        "${GCS_REMOTE:-gcs}":*)    echo "gs://${1#*:}" ;;
        "${SEABEE_REMOTE:-seabee}":*) echo "seabee-minio:${1#*:}" ;;
        "$REPO"/*)                 echo "${1#"$REPO"/}" ;;
        *)                         echo "$1" ;;
    esac
}

# --metadata-set flags for key=value pairs.
metadata_flags() {
    local kv
    for kv in "${ALL_META[@]}" "$@"; do
        printf '%s\0%s\0' --metadata-set "$kv"
    done
}

# deliver_file SRC DEST_PATH [key=value ...]: copy one file, renamed to DEST_PATH.
deliver_file() {
    local src="$1" dest="$2"
    shift 2
    local meta=()
    mapfile -d '' meta < <(metadata_flags "source=$(source_label "$src")" "$@")
    echo "  $(source_label "$src") -> $dest"
    # rclone copyto exits 0 when the source does not exist
    if ! rclone lsf "$src" 2>/dev/null | grep -q .; then
        echo "Error: $(source_label "$src") not found." >&2
        exit 1
    fi
    rclone copyto "$src" "$TARGET/$dest" "${RCLONE_FLAGS[@]}" "${meta[@]}"
}

# deliver_folder SRC DEST_DIR [key=value ...]: copy every file in a folder.
deliver_folder() {
    local src="$1" dest="$2"
    shift 2
    local meta=()
    mapfile -d '' meta < <(metadata_flags "source=$(source_label "$src")" "$@")
    echo "  $(source_label "$src")/ -> $dest/"
    rclone copy "$src" "$TARGET/$dest" "${RCLONE_FLAGS[@]}" "${meta[@]}"
}

wanted() { [ "$ONLY" = all ] || [ "$ONLY" = "$1" ]; }

echo "Destination: ${AZURE_ACCOUNT:+$AZURE_ACCOUNT/}${TARGET##*:}"
[ -n "${SAS_EXPIRY:-}" ] && echo "SAS expires: $SAS_EXPIRY"
echo "Commit:      $COMMIT"
echo "Dry run:     $DRY_RUN"
echo

# ---------------------------------------------------------------------------
# 1. SeaBee drone deliverables (MinIO) -> nr/nkm-drone-seabee-habitat/
# ---------------------------------------------------------------------------
if wanted nr; then
    echo "1. SeaBee drone deliverables -> nr/nkm-drone-seabee-habitat/"

    deliver_folder "$SEABEE/geopackage_deliverables" nr/nkm-drone-seabee-habitat/gpkg producer=NR

    deliver_folder "$SEABEE/raster-deliverables" nr/nkm-drone-seabee-habitat/geotiff producer=NR
fi

# ---------------------------------------------------------------------------
# 2. GeoPackages from 06 (GCS) -> niva/<product>/gpkg/
# ---------------------------------------------------------------------------
if wanted gpkg; then
    echo "2. GeoPackages -> niva/<product>/gpkg/"

    deliver_file "$GCS/results/nkm-nin-hovedtyper_norge_2026_25833.gpkg" \
        niva/nkm-nin-hovedtyper/gpkg/nkm-nin-hovedtyper_norge_2026_25833.gpkg \
        "${REPO_META[@]}" "source_notebook=notebooks/06_final_datasets.ipynb" \
        "description=NiN hovedtyper, split by the EEA 1 km grid"

    deliver_folder "$REPO/stylesheets/nin-hovedtyper/qml" niva/nkm-nin-hovedtyper/tegneregler \
        "${REPO_META[@]}" "source_script=scripts/nin_hovedtyper_styles.py" \
        "description=QGIS styles for nkm-nin-hovedtyper_norge_2026_25833, one per attribute"

    deliver_file "$GCS/results/nkm-utbredelsesmodell_norge_2026_25833.gpkg" \
        niva/nkm-utbredelsesmodell/gpkg/nkm-utbredelsesmodell_norge_2026_25833.gpkg \
        "${REPO_META[@]}" "source_notebook=notebooks/06_final_datasets.ipynb" \
        "description=Niche model (utbredelsesmodell) with model statistics"

    deliver_file "$GCS/results/nkm-direkte-datasett_norge_2026_25833.gpkg" \
        niva/nkm-direkte-datasett/gpkg/nkm-direkte-datasett_norge_2026_25833.gpkg \
        "${REPO_META[@]}" "source_notebook=notebooks/06_final_datasets.ipynb" \
        "description=Datasets behind the directly mapped types" \
        "original_source=MDir NyTypologi2022; Fiskeridirektoratet/HI korallrev; NIVA taretraling 2020-2025; NIVA grottedata; NIVA possible brakkvann"
fi

# ---------------------------------------------------------------------------
# 3. Input rasters of 03a and 03b (GCS) -> niva/nkm-utbredelsesmodell/geotiff/
# ---------------------------------------------------------------------------
if wanted geotiff; then
    echo "3. Input rasters -> niva/nkm-utbredelsesmodell/geotiff/"

    deliver_file "$GCS/results/nisjedata-substrat-xgbclassifier_norge_latest_25833_2class_padded.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-bunntype_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=notebooks/01_substrat/04_postprocess.ipynb" \
        "description=Bunntype, fast or lost bottom from the substrate model, used in 03a"

    deliver_file "$GCS/results/3band_probability_calibrated.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-bunntype-sannsynlighet_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=notebooks/01_substrat/03_predict.ipynb" \
        "description=Bunntype, calibrated probability per class (lost, blanding, fast), one band each, used in 03b"

    deliver_file "$GCS/results/Norfjords_160_surf_salt_mean_UTM33_50m_filled.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-salinitet-overflate_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=mnk/sources.py" \
        "description=Salinitet, mean surface salinity on the 50 m grid, used in 03a" \
        "original_source=HI NorFjords160 Norfjords_160_surf_salt_mean_UTM33, kart.hi.no WCS"

    deliver_file "$GCS/results/Norfjords_160_surf_salt_mean_UTM33_brakkvann_50m_filled.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-brakkvann_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=mnk/sources.py" \
        "description=Brakkvann (1) where the mean surface salinity is brackish, used in 03a" \
        "original_source=HI NorFjords160 Norfjords_160_surf_salt_mean_UTM33, kart.hi.no WCS"

    deliver_file "$GCS/results/nisjedata-fotisk-sone-kd2020-2025_norge_2026_25833_padded.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-lyssone_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=notebooks/02_light_attenuation.ipynb" \
        "description=Lyssone (eufotisk/afotisk) from KD490 2020-2025 and depth, used in 03a" \
        "original_source=Copernicus Marine KD490 cmems_obs-oc_atl/arc_bgc-transp_my_l3"

    deliver_file "$GCS/results/KD490_norge_2020-2025_filled_25833.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-lyssvekking-kd490_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=notebooks/02_light_attenuation.ipynb" \
        "description=Lyssvekking, mean KD490 2020-2025, used in 03b" \
        "original_source=Copernicus Marine KD490 cmems_obs-oc_atl/arc_bgc-transp_my_l3"

    deliver_file "$GCS/features/feature_norge_dem50_depth_filled.tif" \
        niva/nkm-utbredelsesmodell/geotiff/nkm-utbredelsesmodell-dybde_norge_2026_25833.tif \
        "${REPO_META[@]}" "source_notebook=notebooks/01_substrat/03_predict.ipynb" \
        "description=Dybde (m), 50 m depth model with gaps filled, used in 03b"
fi

# ---------------------------------------------------------------------------
# 4. Drone lidar (MinIO) -> niva/nkm-lidar-drone-seabee/geotiff/
#    Delivered in lower case and with .tif for the source's .tif.tif.
# ---------------------------------------------------------------------------
if wanted lidar; then
    echo "4. Drone lidar -> niva/nkm-lidar-drone-seabee/geotiff/"

    for f in $(rclone lsf --files-only "$LIDAR"); do
        name="${f%.tif.tif}"
        deliver_file "$LIDAR/$f" "niva/nkm-lidar-drone-seabee/geotiff/${name,,}.tif" producer=NIVA
    done
fi

echo
if [ "$DRY_RUN" = true ]; then
    echo "Dry run: nothing was copied. Pass --no-dry-run to copy."
else
    echo "Delivery completed."
fi
