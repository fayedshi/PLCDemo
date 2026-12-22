import pytest

from plc_server import check_cache_val


def test_check_val():
    measure_cache= [345,326,63403, 0,667, 63036]
    assert(check_cache_val(measure_cache, [0, 667]))
    assert(check_cache_val(measure_cache, [0, 63036]))
 