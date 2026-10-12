"""The SLO model (pas.slo): per-request limits, verdicts, and saving/restoring the SLO with results."""

import pytest

from pas.config import load_config
from pas.slo import SloModel, fit_line
from pas.util import PasError


def _scaled():
    cfg = load_config(sets=["slo.mode=scaled", "slo.ttft_scale=5", "slo.tpot_ms=100"])
    return SloModel(cfg, [(100, 0.5), (1100, 4.5)])     # idle TTFT = 0.1 + 0.004 * tokens


def test_fit_line():
    a, b = fit_line([(0, 1.0), (10, 3.0), (20, 5.0)])
    assert a == pytest.approx(1.0) and b == pytest.approx(0.2)
    assert fit_line([(5, 2.0)]) == (2.0, 0.0)          # one point: flat line
    with pytest.raises(ValueError):
        fit_line([])


def test_scaled_limits_grow_with_prompt_length():
    slo = _scaled()
    assert slo.ttft_limit_s(100) == pytest.approx(2.5)
    assert slo.ttft_limit_s(1100) == pytest.approx(22.5)


def test_judge():
    slo = _scaled()
    assert slo.judge(100, 2.4, 0.05) == {"ttft_ok": True, "tpot_ok": True, "slo_ok": True}
    assert slo.judge(100, 2.6, 0.05)["slo_ok"] is False
    assert slo.judge(100, 1.0, 0.2)["tpot_ok"] is False
    assert slo.judge(100, None, None) == {"ttft_ok": False, "tpot_ok": False, "slo_ok": False}   # failed request
    assert slo.judge(100, 0.5, 0.01, completed=False)["slo_ok"] is False   # broke mid-stream
    assert slo.judge(100, 1.0, None)["tpot_ok"] is True                    # 1-token output: TPOT not judged
    assert slo.judge(100, 2.4, 0.05, ttft_scale=0.8)["ttft_ok"] is False   # limit 2.5 x 0.8 = 2.0 s


def test_fixed_slo_ignores_prompt_length():
    slo = SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=2000"]))
    assert slo.ttft_limit_s(10) == slo.ttft_limit_s(10_000) == 2.0


def test_scaled_slo_without_measurements_fails_loudly():
    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=scaled"]), [])


def test_idle_ttft_is_scaled_mode_only():
    with pytest.raises(PasError):
        SloModel(load_config(sets=["slo.mode=fixed"])).idle_ttft_s(100)


@pytest.mark.parametrize("slo", [_scaled(), SloModel(load_config(sets=["slo.mode=fixed", "slo.ttft_ms=1500"]))])
def test_saved_slo_judges_like_the_original(slo):
    again = SloModel.from_description(slo.describe())
    assert again.describe() == slo.describe()
    for n in (10, 100, 2000):
        assert again.ttft_limit_s(n) == slo.ttft_limit_s(n)
