"""Pure-Python evaluator for a LightGBM text model (``model.txt``): raw scores and TreeSHAP contributions.

Used when the native LightGBM library cannot be loaded — Vercel's Python runtime has no ``libgomp.so.1`` (OpenMP),
which ``lib_lightgbm.so`` links against. It implements exactly what the challenger needs (numerical splits with
LightGBM's missing-value rules, ``raw_score`` and ``pred_contrib``) and is verified against LightGBM itself in
``tests/test_challenger_textmodel.py``. Categorical splits and multiclass models are rejected rather than guessed.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

ZERO_THRESHOLD = 1e-35  # LightGBM kZeroThreshold


class TextModelError(Exception):
    pass


@dataclass
class _Tree:
    num_leaves: int
    split_feature: list[int]
    threshold: list[float]
    decision_type: list[int]
    left: list[int]
    right: list[int]
    leaf_value: list[float]
    leaf_count: list[float]
    internal_count: list[float]

    def _next(self, node: int, x: list[float]) -> int:
        fval = x[self.split_feature[node]]
        dt = self.decision_type[node]
        if dt & 1:
            raise TextModelError("categorical splits are not supported")
        missing = (dt >> 2) & 3  # 0 none, 1 zero, 2 NaN
        if math.isnan(fval) and missing != 2:
            fval = 0.0
        if (missing == 1 and abs(fval) <= ZERO_THRESHOLD) or (missing == 2 and math.isnan(fval)):
            return self.left[node] if dt & 2 else self.right[node]
        return self.left[node] if fval <= self.threshold[node] else self.right[node]

    def predict(self, x: list[float]) -> float:
        if self.num_leaves == 1:
            return self.leaf_value[0]
        node = 0
        while node >= 0:
            node = self._next(node, x)
        return self.leaf_value[~node]

    def _count(self, node: int) -> float:
        return self.leaf_count[~node] if node < 0 else self.internal_count[node]

    def expected_value(self) -> float:
        if self.num_leaves == 1:
            return self.leaf_value[0]
        total = self.internal_count[0]
        return sum(v * c for v, c in zip(self.leaf_value, self.leaf_count)) / total

    # -- TreeSHAP (path-dependent), as in LightGBM's Tree::TreeSHAP -----------------------------------------------
    def shap(self, x: list[float], phi: list[float]) -> None:
        if self.num_leaves == 1:
            return
        self._recurse(0, x, phi, [], 0, 1.0, 1.0, -1)

    def _recurse(self, node, x, phi, path, depth, zero_frac, one_frac, feature):
        path = [list(p) for p in path[:depth]]  # this call's own copy (C++ copies into a fresh slice)
        _extend(path, depth, zero_frac, one_frac, feature)
        if node < 0:
            leaf = self.leaf_value[~node]
            for i in range(1, depth + 1):
                w = _unwound_sum(path, depth, i)
                phi[path[i][0]] += w * (path[i][2] - path[i][1]) * leaf
            return
        hot = self._next(node, x)
        cold = self.right[node] if hot == self.left[node] else self.left[node]
        w = self._count(node)
        hot_zero, cold_zero = self._count(hot) / w, self._count(cold) / w
        in_zero, in_one = 1.0, 1.0
        split = self.split_feature[node]
        k = next((i for i in range(depth + 1) if path[i][0] == split), None)
        if k is not None:
            in_zero, in_one = path[k][1], path[k][2]
            _unwind(path, depth, k)
            depth -= 1
        self._recurse(hot, x, phi, path, depth + 1, hot_zero * in_zero, in_one, split)
        self._recurse(cold, x, phi, path, depth + 1, cold_zero * in_zero, 0.0, split)


# path element: [feature_index, zero_fraction, one_fraction, pweight]
def _extend(path, depth, zero_frac, one_frac, feature):
    while len(path) <= depth:
        path.append([0, 0.0, 0.0, 0.0])
    path[depth] = [feature, zero_frac, one_frac, 1.0 if depth == 0 else 0.0]
    for i in range(depth - 1, -1, -1):
        path[i + 1][3] += one_frac * path[i][3] * (i + 1) / (depth + 1)
        path[i][3] = zero_frac * path[i][3] * (depth - i) / (depth + 1)


def _unwind(path, depth, k):
    one, zero = path[k][2], path[k][1]
    nxt = path[depth][3]
    for i in range(depth - 1, -1, -1):
        if one != 0:
            tmp = path[i][3]
            path[i][3] = nxt * (depth + 1) / ((i + 1) * one)
            nxt = tmp - path[i][3] * zero * (depth - i) / (depth + 1)
        else:
            path[i][3] = path[i][3] * (depth + 1) / (zero * (depth - i))
    for i in range(k, depth):
        path[i][0], path[i][1], path[i][2] = path[i + 1][0], path[i + 1][1], path[i + 1][2]


def _unwound_sum(path, depth, k):
    one, zero = path[k][2], path[k][1]
    nxt = path[depth][3]
    total = 0.0
    for i in range(depth - 1, -1, -1):
        if one != 0:
            tmp = nxt * (depth + 1) / ((i + 1) * one)
            total += tmp
            nxt = path[i][3] - tmp * zero * ((depth - i) / (depth + 1))
        else:
            total += (path[i][3] / zero) / ((depth - i) / (depth + 1))
    return total


def _floats(v: str) -> list[float]:
    return [float(t) for t in v.split()] if v.strip() else []


def _ints(v: str) -> list[int]:
    return [int(t) for t in v.split()] if v.strip() else []


class TextBooster:
    """The subset of ``lightgbm.Booster`` the challenger uses: ``feature_name()`` and ``predict``."""

    def __init__(self, model_file: str | Path):
        text = Path(model_file).read_text()
        header, _, rest = text.partition("\nTree=")
        meta = dict(line.split("=", 1) for line in header.splitlines() if "=" in line)
        if int(meta.get("num_tree_per_iteration", "1")) != 1 or int(meta.get("num_class", "1")) != 1:
            raise TextModelError("only single-output models are supported")
        self._features = meta["feature_names"].split()
        self.trees: list[_Tree] = []
        for block in ("Tree=" + rest).split("\nTree=")[0:]:
            if "num_leaves=" not in block:
                continue
            body = block.split("end of trees", 1)[0]
            kv = dict(line.split("=", 1) for line in body.splitlines() if "=" in line)
            n = int(kv["num_leaves"])
            self.trees.append(_Tree(
                num_leaves=n, split_feature=_ints(kv.get("split_feature", "")), threshold=_floats(kv.get("threshold", "")),
                decision_type=_ints(kv.get("decision_type", "")), left=_ints(kv.get("left_child", "")),
                right=_ints(kv.get("right_child", "")), leaf_value=_floats(kv["leaf_value"]),
                leaf_count=_floats(kv.get("leaf_count", "")) or [1.0] * n, internal_count=_floats(kv.get("internal_count", "")),
            ))
        if not self.trees:
            raise TextModelError("model file contains no trees")

    def feature_name(self) -> list[str]:
        return list(self._features)

    def predict(self, X, raw_score: bool = False, pred_contrib: bool = False):
        import numpy as np

        rows = np.asarray(X, dtype=float)
        if pred_contrib:
            out = np.zeros((rows.shape[0], len(self._features) + 1))
            for r, x in enumerate(rows.tolist()):
                phi = [0.0] * (len(self._features) + 1)
                for t in self.trees:
                    t.shap(x, phi)
                    phi[-1] += t.expected_value()
                out[r] = phi
            return out
        raw = np.array([sum(t.predict(x) for t in self.trees) for x in rows.tolist()])
        return raw if raw_score else 1.0 / (1.0 + np.exp(-raw))
