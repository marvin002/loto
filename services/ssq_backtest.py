"""双色球模型回测。按开奖期次构造特征和留出样本。"""

import json
import logging
from datetime import datetime, timezone
from threading import Lock, Thread

import loto_db

LOOKBACKS = (10, 30, 100)
MIN_TRAIN = 400
TEST_DRAWS = 300
BLOCK_SIZE = 100
BOOTSTRAP_BLOCK = 10
BOOTSTRAP_REPEATS = 2000
SEED = 42
MODEL_VERSION = 1

_lock = Lock()
_state = {"running": False, "error": None}


def _features(draws):
    """每期先记录特征与标签，再更新供下一期使用的历史。"""
    import numpy as np

    red = np.zeros((len(draws), 33), dtype=np.int8)
    blue = np.zeros((len(draws), 16), dtype=np.int8)
    for i, draw in enumerate(draws):
        valid = loto_db.validate_draw("SSQ", draw)
        red[i, np.array(valid["main_numbers"]) - 1] = 1
        blue[i, valid["bonus_numbers"][0] - 1] = 1

    return rolling_features(red), red, rolling_features(blue), blue


def rolling_features(outcomes):
    import numpy as np
    columns = len(LOOKBACKS) + 2
    features = np.empty((*outcomes.shape, columns), dtype=np.float64)
    counts = np.zeros((len(LOOKBACKS), outcomes.shape[1]), dtype=np.int32)
    last_seen = np.full(outcomes.shape[1], -1, dtype=np.int32)
    for index, observed in enumerate(outcomes):
        features[index, :, :len(LOOKBACKS)] = counts.T
        features[index, :, -2] = np.minimum(index - last_seen - 1, LOOKBACKS[-1])
        features[index, :, -1] = outcomes[index - 1] if index else 0
        last_seen[observed == 1] = index
        for col, lookback in enumerate(LOOKBACKS):
            counts[col] += observed
            if index >= lookback:
                counts[col] -= outcomes[index - lookback]
    return features



def _measure(red_hits, blue_hits):
    return {"red": round(float(red_hits.mean()), 4), "blue": round(float(blue_hits.mean()), 4)}


def _comparison(model_hits, baseline_hits, indices):
    """对同一期的差值做连续区块重采样。"""
    import numpy as np

    diff = model_hits - baseline_hits
    low, high = np.quantile(diff[indices].mean(axis=1), [0.025, 0.975])
    return {"delta": round(float(diff.mean()), 4),
            "low": round(float(low), 4), "high": round(float(high), 4)}


def run_backtest(draws):
    """用固定历史窗口和参数回测，并逐段公布训练截止期。"""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from threadpoolctl import threadpool_limits

    draws = sorted(draws, key=lambda row: row["draw_seq"])
    if len(draws) < MIN_TRAIN + TEST_DRAWS:
        raise ValueError(f"至少需要 {MIN_TRAIN + TEST_DRAWS} 期双色球记录")
    if any(a["draw_seq"] >= b["draw_seq"] or a["draw_date"] >= b["draw_date"]
           for a, b in zip(draws, draws[1:])):
        raise ValueError("双色球历史记录存在重复期号或日期顺序异常")

    red_x, red_y, blue_x, blue_y = _features(draws)
    first_test = len(draws) - TEST_DRAWS
    methods = {key: [] for key in ("model_red", "model_blue", "frequency_red", "frequency_blue")}
    blocks = []
    frequency_column = LOOKBACKS.index(30)

    with threadpool_limits(limits=1):
        for start in range(first_test, len(draws), BLOCK_SIZE):
            end = min(start + BLOCK_SIZE, len(draws))
            train = slice(LOOKBACKS[-1], start)
            test = slice(start, end)
            red_model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=750, random_state=SEED))
            blue_model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=750, random_state=SEED))
            red_model.fit(red_x[train].reshape(-1, red_x.shape[-1]), red_y[train].ravel())
            blue_model.fit(blue_x[train].reshape(start - LOOKBACKS[-1], -1), blue_y[train].argmax(axis=1))
            scores = red_model.predict_proba(red_x[test].reshape(-1, red_x.shape[-1]))[:, 1].reshape(-1, 33)
            model_red = np.argsort(-scores, axis=1, kind="stable")[:, :6]
            model_blue = blue_model.predict(blue_x[test].reshape(end - start, -1))
            freq_red = np.argsort(-red_x[test, :, frequency_column], axis=1, kind="stable")[:, :6]
            freq_blue = blue_x[test, :, frequency_column].argmax(axis=1)

            actual_blue = blue_y[test].argmax(axis=1)
            block_hits = {
                "model_red": np.take_along_axis(red_y[test], model_red, axis=1).sum(axis=1),
                "model_blue": (model_blue == actual_blue).astype(np.int8),
                "frequency_red": np.take_along_axis(red_y[test], freq_red, axis=1).sum(axis=1),
                "frequency_blue": (freq_blue == actual_blue).astype(np.int8),
            }
            for name, scores in block_hits.items():
                methods[name].append(scores)
            blocks.append({
                "trained_through": draws[start - 1]["draw_no"],
                "train_draws": start - LOOKBACKS[-1],
                "start": draws[start]["draw_no"], "end": draws[end - 1]["draw_no"],
                "count": end - start,
                "model": _measure(block_hits["model_red"], block_hits["model_blue"]),
                "frequency": _measure(block_hits["frequency_red"], block_hits["frequency_blue"]),
            })

    hits = {name: np.concatenate(parts) for name, parts in methods.items()}
    random = {"red": 36 / 33, "blue": 1 / 16}
    # 使用连续十期的循环区块保留相邻期次的相关性。
    rng = np.random.default_rng(SEED)
    starts = rng.integers(0, TEST_DRAWS, size=(BOOTSTRAP_REPEATS, TEST_DRAWS // BOOTSTRAP_BLOCK))
    indices = ((starts[:, :, None] + np.arange(BOOTSTRAP_BLOCK)) % TEST_DRAWS).reshape(BOOTSTRAP_REPEATS, -1)
    return {
        "version": MODEL_VERSION, "seed": SEED, "lookbacks": list(LOOKBACKS),
        "red_model": "二分类逻辑回归", "blue_model": "多类别逻辑回归",
        "settings": {"regularization_c": 1.0, "block_draws": BLOCK_SIZE,
                     "bootstrap_block": BOOTSTRAP_BLOCK, "bootstrap_repeats": BOOTSTRAP_REPEATS},
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "history_draws": len(draws), "sample_draws": TEST_DRAWS,
        "cutoff": draws[-1]["draw_seq"],
        "test_start_date": draws[first_test]["draw_date"], "test_end_date": draws[-1]["draw_date"],
        "blocks": blocks,
        "model": _measure(hits["model_red"], hits["model_blue"]),
        "frequency": _measure(hits["frequency_red"], hits["frequency_blue"]),
        "random": {key: round(value, 4) for key, value in random.items()},
        "comparison": {
            pool: {
                "random": _comparison(hits["model_" + pool], random[pool], indices),
                "frequency": _comparison(hits["model_" + pool], hits["frequency_" + pool], indices),
            }
            for pool in ("red", "blue")
        },
    }


def latest_result():
    """读取最近一次已完成的回测。"""
    with loto_db.get_db_connection() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ssq_backtest_result'").fetchone():
            return None
        row = conn.execute("SELECT result_json FROM ssq_backtest_result WHERE id=1").fetchone()
    return json.loads(row[0]) if row else None


def run_and_save():
    """回测完整开奖快照，并原子地保存最新结果。"""
    report = run_backtest(loto_db.get_recent_draws("SSQ", limit=-1))
    with loto_db.get_db_connection() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ssq_backtest_result (
            id INTEGER PRIMARY KEY CHECK (id=1), cutoff INTEGER NOT NULL, result_json TEXT NOT NULL
        )""")
        conn.execute("""INSERT INTO ssq_backtest_result (id, cutoff, result_json) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET cutoff=excluded.cutoff, result_json=excluded.result_json
            WHERE excluded.cutoff >= ssq_backtest_result.cutoff""",
            (report["cutoff"], json.dumps(report, ensure_ascii=False)))
    return report


def status():
    """读取当前后台任务状态。"""
    with _lock:
        return dict(_state)


def _background():
    error = None
    try:
        run_and_save()
    except (ValueError, ImportError) as exc:
        logging.exception("双色球回测无法完成")
        error = str(exc) if isinstance(exc, ValueError) else "缺少回测依赖，请先安装项目依赖。"
    except Exception:
        logging.exception("双色球回测失败")
        error = "回测失败，请查看服务日志。"
    finally:
        with _lock:
            _state.update(running=False, error=error)


def start():
    """启动一次后台回测，重复提交共享正在运行的任务。"""
    with _lock:
        if _state["running"]:
            return
        worker = Thread(target=_background, name="双色球模型回测", daemon=True)
        _state.update(running=True, error=None)
        try:
            worker.start()
        except RuntimeError:
            _state.update(running=False, error="无法启动回测，请查看服务日志。")
            logging.exception("双色球回测启动失败")


if __name__ == "__main__":
    print(json.dumps(run_and_save(), ensure_ascii=False, indent=2))
