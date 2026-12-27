import pytest

pytest.importorskip("rasterio")
pytest.importorskip("pysheds")

import numpy as np
from rasterio.io import MemoryFile

from core.pipeline import _readable_tiff


def test_truncated_dem_export_is_not_readable():
    data = np.random.default_rng(0).random((1, 64, 64), dtype="float32")
    with MemoryFile() as memfile:
        with memfile.open(driver="GTiff", width=64, height=64, count=1,
                          dtype="float32") as dataset:
            dataset.write(data)
        payload = memfile.read()
    assert _readable_tiff(payload)
    assert not _readable_tiff(payload[: len(payload) // 2])
    assert not _readable_tiff(b"<html>" * 400)
