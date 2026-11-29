import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from mnk.sources import SALINITY_NODATA, write_salinity_filled


@pytest.fixture
def setup(tmp_path):
    """Native 200 m salinity grid: salt (30) in the west, brackish (12) in the east.

    Gaps (cells the model treats as land): a 600 m hole in the salt water, and a 10 km
    wide block in the north-east corner, far from any value.
    """
    nat_t = from_origin(0, 20_000, 200, 200)
    sal = np.full((100, 150), 30.0, dtype="float32")
    sal[:, 75:] = 12.0
    invalid = np.zeros(sal.shape, dtype=bool)
    invalid[48:51, 20:23] = True          # small hole inside salt water
    invalid[:50, 100:] = True             # big block, 10 km wide
    ref = tmp_path / "ref.tif"
    with rasterio.open(ref, "w", driver="GTiff", width=600, height=400, count=1, dtype="uint8",
                       crs="EPSG:25833", transform=from_origin(0, 20_000, 50, 50), nodata=255) as d:
        d.write(np.zeros((1, 400, 600), dtype="uint8"))
    sal_out, brakk_out = tmp_path / "sal.tif", tmp_path / "brakk.tif"
    write_salinity_filled(sal, invalid, nat_t, "EPSG:25833", ref, sal_out, brakk_out, max_fill_m=2000, coast_fill=0)
    with rasterio.open(sal_out) as s, rasterio.open(brakk_out) as b:
        return s.read(1), b.read(1), s.transform


def _px(transform, x, y):
    col, row = ~transform * (x, y)
    return int(row), int(col)


def test_small_gap_is_filled_from_neighbours(setup):
    sal, brakk, t = setup
    r, c = _px(t, 21 * 200 + 100, 20_000 - 49 * 200 - 100)  # centre of the small hole
    assert sal[r, c] == pytest.approx(30.0, abs=0.5)
    assert brakk[r, c] == 0


def test_far_gap_stays_unknown(setup):
    sal, brakk, t = setup
    r, c = _px(t, 27_000, 20_000 - 2_000)  # deep inside the 10 km block, > 2 km from any value
    assert sal[r, c] == SALINITY_NODATA
    assert brakk[r, c] == 255


def test_gap_edge_within_reach_is_filled(setup):
    sal, brakk, t = setup
    r, c = _px(t, 27_000, 20_000 - 9_000)  # 1 km inside the block, above brackish water
    assert sal[r, c] != SALINITY_NODATA
    assert brakk[r, c] == 1


def test_brakk_class_follows_the_salinity(setup):
    sal, brakk, t = setup
    known = sal != SALINITY_NODATA
    assert np.array_equal(brakk[known] == 1, sal[known] < 18)
    assert (brakk[~known] == 255).all()
