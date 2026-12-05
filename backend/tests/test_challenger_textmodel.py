"""The pure-Python LightGBM evaluator (used on Vercel, which lacks libgomp) must reproduce native LightGBM exactly."""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest

from ai_engine.risk_model.challenger.textmodel import TextBooster

MODEL_ROOT = Path(__file__).resolve().parents[1] / "models" / "challenger"
MODEL = MODEL_ROOT / (MODEL_ROOT / "LATEST").read_text().strip() / "model.txt"


def _inputs() -> list[np.ndarray]:
    txt = MODEL.read_text()
    rng = np.random.default_rng(7)
    cols = []
    for inf in re.search(r"feature_infos=(.*)", txt).group(1).split():
        lo, hi = (float(v) for v in inf.strip("[]").split(":")) if inf != "none" else (0.0, 1.0)
        pad = (hi - lo) * 0.1
        cols.append(rng.uniform(lo - pad, hi + pad, 1500))
    X = np.column_stack(cols)
    thresholds = [float(t) for m in re.findall(r"threshold=(.*)", txt) for t in m.split()]
    X[:150] = rng.choice(thresholds, size=(150, X.shape[1]))  # values exactly on split thresholds
    with_nan = X.copy()
    with_nan[rng.random(X.shape) < 0.3] = np.nan
    return [X, with_nan, np.zeros_like(X[:20]), np.full_like(X[:3], np.nan)]


def test_matches_native_lightgbm():
    lgb = pytest.importorskip("lightgbm")
    native, text = lgb.Booster(model_file=str(MODEL)), TextBooster(MODEL)
    assert text.feature_name() == native.feature_name()
    for X in _inputs():
        np.testing.assert_allclose(text.predict(X, raw_score=True), native.predict(X, raw_score=True), rtol=0, atol=1e-12)
        np.testing.assert_allclose(text.predict(X, pred_contrib=True), native.predict(X, pred_contrib=True), rtol=0, atol=1e-12)


def test_contributions_sum_to_raw_score():
    text = TextBooster(MODEL)
    for X in _inputs():
        np.testing.assert_allclose(text.predict(X, pred_contrib=True).sum(axis=1), text.predict(X, raw_score=True), atol=1e-12)


def test_challenger_falls_back_without_native_lightgbm(monkeypatch):
    import builtins

    from ai_engine.risk_model.challenger.inference import ChallengerModel

    real_import = builtins.__import__

    def no_lightgbm(name, *a, **kw):
        if name == "lightgbm":
            raise OSError("libgomp.so.1: cannot open shared object file")  # what Vercel reports
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_lightgbm)
    m = ChallengerModel(MODEL.parent)
    assert m.engine == "python-treeshap"
    out = m.predict({})
    assert out["status"] == "ok" and 0.0 <= out["probability"] <= 1.0
