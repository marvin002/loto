"""生成、保存并核对各彩种的单式组合。"""

import json
import re
from datetime import datetime, timedelta, timezone
from itertools import combinations, product
from math import comb, prod

import loto_config
import loto_db
from services import ssq_backtest

PRICES = {"LOTO6": 200, "LOTO7": 300, "MINILOTO": 200, "NUMBER3": 200, "NUMBER4": 200, "SSQ": 2}
METHODS = {"model": "模型加权", "frequency": "近三十期频率加权", "random": "均匀随机"}
PLAY_LABELS = {"single": "单式", "straight": "直选", "box": "组选", "set": "组合投注", "mini": "末两位"}
NUMBERS_PRIZES = {"直选": "ストレート", "组选": "ボックス", "组合投注（直选）": "セット(ストレート)",
                  "组合投注（组选）": "セット(ボックス)", "末两位": "ミニ"}
TOKYO = timezone(timedelta(hours=9))


def init_tables():
    with loto_db.get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS ticket_sets (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, loto_type TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('recommendation','purchase')),
            draw_seq INTEGER NOT NULL, play TEXT NOT NULL, method TEXT,
            combinations TEXT NOT NULL, unit_price INTEGER NOT NULL, quantity INTEGER NOT NULL,
            recorded_at TEXT NOT NULL, purchased_at TEXT, cutoff INTEGER,
            request_id TEXT NOT NULL, selection_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE (user_id, request_id)
        )""")
        if not any(row["name"] == "selection_json" for row in conn.execute("PRAGMA table_info(ticket_sets)")):
            conn.execute("ALTER TABLE ticket_sets ADD COLUMN selection_json TEXT NOT NULL DEFAULT '{}'")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_ticket_sets_user_issue
            ON ticket_sets(user_id, loto_type, draw_seq DESC, id DESC)""")


def available_plays(code):
    cfg = loto_config.LOTO_TYPES[code]
    if not cfg["preserve_order"]:
        return ["single"]
    return ["straight", "box", "set", "mini"] if code == "NUMBER3" else ["straight", "box", "set"]


def parse_issue(code, raw):
    pattern = r"20[0-9]{5}" if code == "SSQ" else r"[0-9]{1,9}"
    if not re.fullmatch(pattern, raw) or int(raw) <= 0 or (code == "SSQ" and int(raw) % 1000 == 0):
        raise ValueError("请输入有效的目标期开奖期号。")
    return int(raw)


def parse_combination(code, play, raw):
    cfg = loto_config.LOTO_TYPES[code]
    if cfg["preserve_order"]:
        size = 2 if play == "mini" else cfg["main_count"]
        if not re.fullmatch(r"[0-9]{" + str(size) + r"}", raw):
            raise ValueError(f"请输入 {size} 位连续数字，保留前导零。")
        main = list(map(int, raw))
        if play in {"box", "set"} and len(set(main)) == 1:
            raise ValueError("组选和组合投注不能使用全部相同的数字。")
        return {"main": main, "bonus": []}

    fields = raw.replace("＋", "+").split("+")
    if len(fields) != (2 if code == "SSQ" else 1):
        raise ValueError("双色球请用加号分隔红球与蓝球；日本乐透只填写主号码。")
    groups = [re.split(r"[\s,，]+", field.strip()) for field in fields]
    if any(not re.fullmatch(r"[0-9]{1,2}", n) for group in groups for n in group):
        raise ValueError("号码必须是数字，可用空格或逗号分隔。")
    main = sorted(map(int, groups[0]))
    bonus = list(map(int, groups[1])) if code == "SSQ" else []
    if (len(main) != cfg["main_count"] or len(set(main)) != len(main)
            or any(not cfg["min_num"] <= n <= cfg["max_num"] for n in main)):
        raise ValueError("主号码数量、范围或重复号码有误。")
    if code == "SSQ" and (len(bonus) != 1 or not 1 <= bonus[0] <= cfg["bonus_max_num"]):
        raise ValueError("双色球须填写一个 01 至 16 的蓝球。")
    return {"main": main, "bonus": bonus}


def format_combination(code, combo):
    if loto_config.LOTO_TYPES[code]["preserve_order"]:
        return "".join(map(str, combo["main"]))
    main = " ".join(f"{n:02}" for n in combo["main"])
    return main + (" + " + " ".join(f"{n:02}" for n in combo["bonus"]) if combo["bonus"] else "")


def _position_outcomes(code, draws, play):
    import numpy as np

    cfg = loto_config.LOTO_TYPES[code]
    if cfg["preserve_order"]:
        digits = np.array([draw["main_numbers"] for draw in draws])
        if play == "mini":
            digits = digits[:, -2:]
        return [np.eye(10, dtype=np.int8)[position] for position in digits.T]

    red = np.zeros((len(draws), cfg["max_num"]), dtype=np.int8)
    for index, draw in enumerate(draws):
        red[index, np.array(draw["main_numbers"]) - 1] = 1
    if code != "SSQ":
        return [red]
    blue = np.eye(16, dtype=np.int8)[[draw["bonus_numbers"][0] - 1 for draw in draws]]
    return [red, blue]


def _weights(outcomes, method, multiple):
    import numpy as np

    if method == "frequency":
        return outcomes[-30:].sum(axis=0) + 1.0

    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    # 末尾全零占位只用于取得下一期输入，不参与训练。
    size = outcomes.shape[1]
    features = ssq_backtest.rolling_features(np.vstack([outcomes, np.zeros((1, size), dtype=np.int8)]))
    start = ssq_backtest.LOOKBACKS[-1]
    model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=750))
    if multiple:
        model.fit(features[start:-1].reshape(-1, features.shape[-1]), outcomes[start:].ravel())
        return model.predict_proba(features[-1])[:, 1].clip(1e-6)
    labels = outcomes[start:].argmax(axis=1)
    # 样本中只有一个类别时，频率加权仍可产生有效的组合。
    if len(set(labels)) < 2:
        return outcomes[-30:].sum(axis=0) + 1.0
    model.fit(features[start:-1].reshape(len(labels), -1), labels)
    weights = np.full(size, 1e-6)
    weights[model.classes_] = model.predict_proba(features[-1:].reshape(1, -1))[0]
    return weights


def _selection_numbers(raw, maximum, label):
    if not raw.strip():
        return []
    parts = re.split(r"[\s,，]+", raw.strip())
    if any(not re.fullmatch(r"[0-9]{1,2}", part) for part in parts):
        raise ValueError(f"{label}请用空格或逗号分隔号码。")
    numbers = list(map(int, parts))
    if len(set(numbers)) != len(numbers) or any(not 1 <= n <= maximum for n in numbers):
        raise ValueError(f"{label}限 1 至 {maximum}，号码不能重复。")
    return sorted(numbers)


def selection_options(code, play, form):
    """将可叠加的推荐条件规范化后保存。"""
    options = {"spread": True} if form.get("spread") == "1" else {}
    cfg = loto_config.LOTO_TYPES[code]
    if cfg["preserve_order"]:
        raw = form.get("digits", "").strip()
        size = 2 if play == "mini" else cfg["main_count"]
        if raw and not re.fullmatch(r"[0-9?]{" + str(size) + r"}", raw):
            raise ValueError(f"请输入 {size} 位固定格式，未固定的位置请用问号。")
        if raw and any(char != "?" for char in raw):
            options["digits"] = raw
        return options

    fixed = _selection_numbers(form.get("fixed", ""), cfg["max_num"], "必选号码")
    pool = _selection_numbers(form.get("pool", ""), cfg["max_num"], "候选范围")
    raw_auto = form.get("auto_fixed", "").strip()
    if raw_auto and not re.fullmatch(r"[0-7]", raw_auto):
        raise ValueError("自动推荐必选号数必须是 0 至 7 的整数。")
    auto_count = int(raw_auto or "0")
    if len(fixed) + auto_count > cfg["main_count"]:
        raise ValueError(f"手动必选号与自动必选号合计最多 {cfg['main_count']} 个。")
    if auto_count:
        options["auto_fixed"] = auto_count
    available = set(pool or range(1, cfg["max_num"] + 1)) - set(fixed)
    if len(available) < cfg["main_count"] - len(fixed):
        raise ValueError("可补齐的候选号码不足，请扩大候选范围。")
    if fixed:
        options["fixed"] = fixed
    if pool:
        options["pool"] = pool
    if code == "SSQ":
        blue = _selection_numbers(form.get("blue", ""), cfg["bonus_max_num"], "固定蓝球")
        if len(blue) > 1:
            raise ValueError("固定蓝球只能填一个号码。")
        if blue:
            options["blue"] = blue[0]
    return options


def _ticket_key(play, main, bonus):
    # 组选只看数字组成，组合投注保留顺序。
    return (tuple(sorted(main) if play == "box" else main), tuple(bonus))


def recommend(code, play, count, method, history, selection=None):
    import numpy as np
    from threadpoolctl import threadpool_limits

    if selection is None:
        selection = {}
    cfg = loto_config.LOTO_TYPES[code]
    ordered = cfg["preserve_order"]
    width = 2 if play == "mini" else cfg["main_count"]
    fixed = selection.get("fixed", [])
    remainder = width - len(fixed)
    pool = sorted(set(selection.get("pool") or range(1, cfg["max_num"] + 1)) - set(fixed))
    blue_pool = ([selection["blue"]] if "blue" in selection else list(range(1, 17))) if code == "SSQ" else [None]
    digits = selection.get("digits", "?" * width)
    positions = [list(range(10)) if digit == "?" else [int(digit)] for digit in digits]

    fully_fixed = ("?" not in digits if ordered else
                   not remainder and len(blue_pool) == 1)
    if method == "random" or fully_fixed:
        weights = ([np.ones(10)] * width if ordered else
                   [np.ones(cfg["max_num"])] + ([np.ones(16)] if code == "SSQ" else []))
    else:
        if len(history) < (ssq_backtest.LOOKBACKS[-1] + 30 if method == "model" else 1):
            raise ValueError("当前彩种历史数据不足，请选择均匀随机或先同步开奖。")
        outcomes = _position_outcomes(code, history, play)
        with threadpool_limits(limits=1):
            weights = [_weights(matrix, method, not ordered and index == 0) for index, matrix in enumerate(outcomes)]
    rng = np.random.default_rng()
    auto_count = selection.get("auto_fixed", 0)
    if auto_count:
        if method == "random":
            chosen = sorted(map(int, rng.choice(pool, size=auto_count, replace=False)))
        else:
            chosen = sorted(sorted(pool, key=lambda n: (-weights[0][n - 1], n))[:auto_count])
        selection["auto_selected"] = chosen
        fixed = sorted(fixed + chosen)
        remainder -= auto_count
        pool = [n for n in pool if n not in chosen]

    candidates = None
    if ordered:
        digit_combos = [main for main in product(*positions)
                        if play not in {"box", "set"} or len(set(main)) > 1]
        capacity = len({_ticket_key(play, main, ()) for main in digit_combos})
        if len(digit_combos) <= 200:
            candidates = [(main, ()) for main in digit_combos]
    else:
        capacity = comb(len(pool), remainder) * len(blue_pool)
        if capacity <= 200:
            candidates = [(tuple(sorted(fixed + list(rest))), (blue,) if blue is not None else ())
                          for rest in combinations(pool, remainder) for blue in blue_pool]
    if capacity < count:
        raise ValueError(f"按当前条件最多可以生成 {capacity} 组不同组合，请减少组数或放宽条件。")

    usage = [np.zeros_like(weight) for weight in weights]

    def sample(values, weight, index_offset=0, size=None):
        distribution = weight[np.asarray(values, dtype=int) - index_offset]
        return rng.choice(values, size=size, replace=False, p=distribution / distribution.sum())

    selected = {}
    for _ in range(count * 200):
        adjusted = [weight / (1 + used) for weight, used in zip(weights, usage)]
        if candidates is not None:
            remaining = [(main, bonus) for main, bonus in candidates if _ticket_key(play, main, bonus) not in selected]
            if ordered:
                scores = [prod(adjusted[i][n] for i, n in enumerate(main)) for main, _ in remaining]
            else:
                scores = [prod(adjusted[0][n - 1] for n in main if n not in fixed)
                          * (adjusted[1][bonus[0] - 1] if bonus else 1) for main, bonus in remaining]
            scores = np.asarray(scores, dtype=float)
            main, bonus = remaining[int(rng.choice(len(remaining), p=scores / scores.sum()))]
        elif ordered:
            main = [int(sample(values, weight)) for values, weight in zip(positions, adjusted)]
            if play in {"box", "set"} and len(set(main)) == 1:
                continue
            bonus = []
        else:
            extra = list(map(int, sample(pool, adjusted[0], 1, remainder))) if remainder else []
            main = sorted(fixed + extra)
            bonus = [int(sample(blue_pool, adjusted[1], 1))] if code == "SSQ" else []
        key = _ticket_key(play, main, bonus)
        if key in selected:
            continue
        selected[key] = {"main": list(main), "bonus": list(bonus)}
        if len(selected) == count:
            return list(selected.values())
        if selection.get("spread"):
            if ordered:
                for i, n in enumerate(main):
                    if digits[i] == "?":
                        usage[i][n] += 1
            else:
                for n in main:
                    if n not in fixed:
                        usage[0][n - 1] += 1
                if bonus and "blue" not in selection:
                    usage[1][bonus[0] - 1] += 1
    raise ValueError("当前权重下无法生成足够的不同组合，请减少组数或切换方法。")


def save(user_id, code, source, issue, play, method, combos, quantity, request_id, cutoff=None, purchased_at=None, selection=None):
    table = loto_db.get_draw_table_name(code)
    with loto_db.get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM ticket_sets WHERE user_id=? AND request_id=?", (user_id, request_id)).fetchone():
            return
        if source == "recommendation":
            latest = conn.execute(f"SELECT MAX(draw_seq) FROM {table}").fetchone()[0]
            if latest != cutoff or (latest is not None and issue <= latest):
                raise ValueError("开奖数据已更新，请核对目标期号后重新生成。")
        conn.execute("""INSERT INTO ticket_sets
            (user_id,loto_type,source,draw_seq,play,method,combinations,unit_price,quantity,
             recorded_at,purchased_at,cutoff,request_id,selection_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (user_id, code, source, issue, play, method, json.dumps(combos), PRICES[code], quantity,
             datetime.now(TOKYO).isoformat(timespec="minutes"), purchased_at, cutoff, request_id, json.dumps(selection or {})))


def _rank(code, play, combo, result):
    main, bonus = combo["main"], combo["bonus"]
    winning, special = result["main_numbers"], result["bonus_numbers"]
    if code.startswith("NUMBER"):
        exact = main == winning
        if play == "mini":
            hit = main == winning[-2:]
            return ("末两位" if hit else None), ("末两位匹配" if hit else "末两位未匹配")
        box = sorted(main) == sorted(winning)
        awards = {"straight": "直选" if exact else None, "box": "组选" if box else None,
                  "set": "组合投注（直选）" if exact else "组合投注（组选）" if box else None}
        return awards[play], f"同位置命中 {sum(a == b for a, b in zip(main, winning))} 位"

    hits = len(set(main) & set(winning))
    extra = len(set(bonus if code == "SSQ" else main) & set(special))
    if code == "SSQ":
        rank = {(6, 1): 1, (6, 0): 2, (5, 1): 3, (5, 0): 4, (4, 1): 4,
                (4, 0): 5, (3, 1): 5}.get((hits, extra))
        if rank is None and extra:
            rank = 6
        if (hits, extra) == (3, 0) and result["draw_seq"] >= 2026014:
            published = any(p["rank"] == "福运奖" for p in result["prize_info"])
            enabled = result.get("fortune_enabled")
            if published or enabled is True:
                return "福运奖", "红球 3 个 / 蓝球 0 个"
            if enabled is None:
                return "福运奖待核实", "红球 3 个 / 蓝球 0 个"
        return ("一二三四五六"[rank - 1] + "等奖" if rank else None), f"红球 {hits} 个 / 蓝球 {extra} 个"

    if code == "LOTO7":
        rank = {7: 1, 6: 2 if extra else 3, 5: 4, 4: 5, 3: 6 if extra else None}.get(hits)
    elif code == "LOTO6":
        rank = {6: 1, 5: 2 if extra else 3, 4: 4, 3: 5}.get(hits)
    else:
        rank = {5: 1, 4: 2 if extra else 3, 3: 4}.get(hits)
    if not special and hits in ({"LOTO7": {3, 6}, "LOTO6": {5}, "MINILOTO": {4}}[code]):
        return "奖级待核实", f"主号码 {hits} 个 / 特别号资料缺失"
    return (f"{rank}等" if rank else None), f"主号码 {hits} 个 / 特别号 {extra} 个"


def _settlement(code, play, combo, result, quantity):
    if result is None:
        return dict(status="待开奖入库", hits="—", prize=None)
    rank, hits = _rank(code, play, combo, result)
    original = NUMBERS_PRIZES.get(rank, rank)
    prize = None
    for item in result["prize_info"]:
        name = item["rank"].replace("（", "(").replace("）", ")")
        if name == original:
            match = re.fullmatch(r"([0-9,]+)\s*[円元]", item["prize"])
            if match:
                prize = int(match[1].replace(",", "")) * quantity
            break
    if prize is None and rank == "福运奖":
        prize = 5 * quantity
    return dict(status=rank or "未中奖", hits=hits, prize=prize)


def _apply_fortune_rule(conn, results):
    """用开奖后的奖池余额判断下一期是否执行福运奖特别规定。"""
    tracked = {issue for issue in results if issue >= 2026014}
    if not tracked:
        return
    rows = conn.execute("""SELECT draw_seq, draw_date, prize_pool_yuan FROM loto_draws_ssq
        WHERE draw_seq BETWEEN 2026013 AND ? ORDER BY draw_seq""", (max(tracked),))
    enabled = None
    previous_issue = None
    previous_date = None
    for issue, raw_date, pool in rows:
        day = datetime.fromisoformat(raw_date).date()
        follows = previous_issue is not None and (
            issue == previous_issue + 1 or (
                issue % 1000 == 1 and issue // 1000 == previous_issue // 1000 + 1
                and 0 < (day - previous_date).days <= 7
            )
        )
        if not follows:
            enabled = None
        if issue in tracked:
            results[issue]["fortune_enabled"] = enabled
        if pool is None:
            enabled = None
        elif pool >= 1_500_000_000:
            enabled = True
        elif pool < 300_000_000:
            enabled = False
        previous_issue, previous_date = issue, day


def history_rows(user_id, code, source, page):
    table = loto_db.get_draw_table_name(code)
    params = [user_id, code]
    condition = "user_id=? AND loto_type=?"
    if source:
        condition += " AND source=?"
        params.append(source)
    with loto_db.get_db_connection() as conn:
        count = conn.execute(f"SELECT COUNT(*) FROM ticket_sets WHERE {condition}", params).fetchone()[0]
        pages = max(1, (count + 19) // 20)
        page = min(page, pages)
        batches = conn.execute(f"""SELECT * FROM ticket_sets WHERE {condition}
            ORDER BY draw_seq DESC,id DESC LIMIT 20 OFFSET ?""", (*params, (page - 1) * 20)).fetchall()
        issues = {row["draw_seq"] for row in batches}
        results = {}
        if issues:
            placeholders = ",".join("?" for _ in issues)
            results = {row["draw_seq"]: loto_db._format_draw_row(row, code) for row in
                       conn.execute(f"SELECT * FROM {table} WHERE draw_seq IN ({placeholders})", tuple(issues))}
        if code == "SSQ":
            _apply_fortune_rule(conn, results)
    entries = []
    for batch in batches:
        item = dict(batch)
        item["selection"] = json.loads(item["selection_json"])
        result = results.get(item["draw_seq"])
        combos = json.loads(item["combinations"])
        item["cost"] = len(combos) * item["unit_price"] * item["quantity"]
        item["rows"] = [dict(numbers=format_combination(code, combo),
                             **_settlement(code, item["play"], combo, result, item["quantity"])) for combo in combos]
        entries.append(item)
    return entries, page, pages
