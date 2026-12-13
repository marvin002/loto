"""
Loto / Numbers 数据库管理模块：一种彩票类型一张独立开奖表
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime
from werkzeug.security import check_password_hash, generate_password_hash
import loto_config

DB_FOLDER = os.path.join(os.environ.get("RENDER_DISK_PATH", "."), "db_files")
os.makedirs(DB_FOLDER, exist_ok=True)
DB_NAME = os.path.join(DB_FOLDER, "loto.db")


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()

def get_db_connection():
    conn = sqlite3.connect(DB_NAME, timeout=20.0, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.create_function("merge_prize_info", 2, lambda old, new: _merge_prize_info(old, new, overwrite=True))
    conn.create_function("fill_prize_info", 2, _merge_prize_info)
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def get_draw_table_name(loto_type: str) -> str:
    code = (loto_type or "").strip().upper()
    cfg = loto_config.LOTO_TYPES.get(code)
    if cfg:
        return cfg["table_name"]
    raise ValueError(f"不支持的彩票类型: {code}")


def _extract_draw_seq(draw_no: str) -> int:
    """从期号字符串中提取数字序号用于准确排序（如 '第12期' / '2026012' -> 12 / 2026012）"""
    digits = "".join(re.findall(r"\d+", str(draw_no or "")))
    return int(digits) if digits else 0


def _should_preserve_order(code: str, cfg: dict) -> bool:
    file_cfg = loto_config.LOTO_TYPES.get(code, {})
    return bool(cfg.get("preserve_order") or file_cfg.get("preserve_order", False))


def _prize_value(value):
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"", "-", "—", "－", "–", "null", "none", "nan", "n/a"} else text


def _normalize_prize_info(raw_prize) -> list[dict]:
    """标准化中奖信息列表，每项为 {'rank': ..., 'winners': ..., 'prize': ...}"""
    if isinstance(raw_prize, str):
        raw_prize = raw_prize.strip()
        if not raw_prize:
            return []
        try:
            raw_prize = json.loads(raw_prize)
        except Exception:
            return []
    if not isinstance(raw_prize, list):
        return []

    normalized = []
    for item in raw_prize:
        if not isinstance(item, dict):
            continue
        rank = str(item.get("rank") or "").strip()
        winners = _prize_value(item.get("winners"))
        prize = _prize_value(item.get("prize"))
        if rank:
            normalized.append({
                "rank": rank,
                "winners": winners or "-",
                "prize": prize or "-",
            })
    return normalized


def _merge_prize_info(old, new, overwrite=False):
    rows = {item["rank"]: item for item in _normalize_prize_info(old)}
    for item in _normalize_prize_info(new):
        target = rows.setdefault(item["rank"], {"rank": item["rank"], "winners": "-", "prize": "-"})
        for key in ("winners", "prize"):
            if _prize_value(item[key]) and (overwrite or not _prize_value(target[key])):
                target[key] = item[key]
    return json.dumps(list(rows.values()), ensure_ascii=False)


def _optional_draw_columns(code: str) -> dict:
    """可从数据源补齐的可空字段及其 SQLite 类型。"""
    if code == "SSQ":
        return {"prize_pool_yuan": "INTEGER"}
    if code in loto_config.CARRYOVER_TYPES:
        return {"carryover_yen": "INTEGER"}
    return {}


def _ensure_draw_columns(conn, table_name: str, code: str):
    definitions = {"prize_info": "TEXT NOT NULL DEFAULT '[]'", **_optional_draw_columns(code)}
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})")}
    missing = definitions.keys() - columns
    if not missing:
        return
    conn.execute("BEGIN IMMEDIATE")
    # 其他进程可能已在等待写锁期间完成迁移。
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})")}
    for name, definition in definitions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {name} {definition}")


def _format_draw_row(row, code: str) -> dict:
    item = dict(row)
    item["loto_type"] = code
    item["main_numbers"] = json.loads(item["main_numbers"] or "[]")
    item["bonus_numbers"] = json.loads(item["bonus_numbers"] or "[]")
    item["prize_info"] = _normalize_prize_info(item.get("prize_info") or "[]")
    return item


def init_loto_type_table(loto_type: str):
    """为指定彩票类型创建独立开奖表（一种彩票类型一张表）"""
    code = loto_type.strip().upper()
    table_name = get_draw_table_name(code)
    with get_db_connection() as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {table_name} (
                draw_no TEXT PRIMARY KEY,
                draw_seq INTEGER NOT NULL DEFAULT 0,
                draw_date TEXT NOT NULL,
                main_numbers TEXT NOT NULL,
                bonus_numbers TEXT DEFAULT '[]',
                prize_info TEXT NOT NULL DEFAULT '[]',
                sum_value INTEGER DEFAULT 0,
                odd_even_ratio TEXT DEFAULT '',
                big_small_ratio TEXT DEFAULT '',
                span_value INTEGER DEFAULT 0,
                update_time TEXT NOT NULL
            )
        """)
        _ensure_draw_columns(conn, table_name, code)
        conn.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_{table_name}_seq
            ON {table_name} (draw_seq DESC);
        """)
        conn.commit()


def get_latest_draw_info(loto_type: str) -> dict | None:
    """获取当前彩种表中最新一期信息（按 draw_seq 倒序）"""
    code = loto_type.strip().upper()
    init_loto_type_table(code)
    table_name = get_draw_table_name(code)
    with get_db_connection() as conn:
        row = conn.execute(
            f"SELECT * FROM {table_name} ORDER BY draw_seq DESC, draw_no DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return _format_draw_row(row, code)


def get_existing_draw_nos(loto_type: str) -> set[str]:
    """获取当前彩种表中已存在的所有期号集合，用于严格去重"""
    code = loto_type.strip().upper()
    init_loto_type_table(code)
    table_name = get_draw_table_name(code)
    with get_db_connection() as conn:
        rows = conn.execute(f"SELECT draw_no FROM {table_name}").fetchall()
        return {str(r["draw_no"]).strip() for r in rows if r["draw_no"]}


def initial_admin_password():
    password = os.environ.get("ADMIN_PASSWORD", "")
    if len(password) < 12:
        raise RuntimeError("首次启动须设置至少12位 ADMIN_PASSWORD")
    return password

def init_db():
    """初始化主库表结构、各彩种独立表及默认管理员"""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user'
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS loto_types (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                table_name TEXT NOT NULL,
                region TEXT DEFAULT '通用',
                min_num INTEGER DEFAULT 1,
                max_num INTEGER DEFAULT 43,
                main_count INTEGER DEFAULT 6,
                bonus_count INTEGER DEFAULT 1,
                mid_threshold INTEGER DEFAULT 22,
                enabled INTEGER DEFAULT 1
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sync_status (
                loto_type TEXT PRIMARY KEY,
                last_success_date TEXT,
                status TEXT DEFAULT 'IDLE',
                record_count INTEGER DEFAULT 0,
                current_index INTEGER DEFAULT 0,
                total_count INTEGER DEFAULT 0,
                current_item TEXT DEFAULT '',
                message TEXT DEFAULT ''
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS loto_metrics_cache (
                loto_type TEXT,
                window_draws INTEGER,
                metrics_json TEXT NOT NULL,
                update_time TEXT NOT NULL,
                PRIMARY KEY (loto_type, window_draws)
            )
        """)

        for code, cfg in loto_config.LOTO_TYPES.items():
            cursor.execute("""
                INSERT OR IGNORE INTO loto_types
                (code, name, table_name, region, min_num, max_num, main_count, bonus_count, mid_threshold, enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """, (
                cfg["code"], cfg["name"], cfg["table_name"], cfg["region"],
                cfg["min_num"], cfg["max_num"], cfg["main_count"], cfg["bonus_count"],
                cfg["mid_threshold"]
            ))

            cursor.execute("""
                INSERT OR IGNORE INTO sync_status
                (loto_type, last_success_date, status, record_count, current_index, total_count, current_item, message)
                VALUES (?, '', 'IDLE', 0, 0, 0, '', '就绪')
            """, (code,))

        cursor.execute("SELECT id FROM users WHERE username = 'admin'")
        if not cursor.fetchone():
            cursor.execute(
                "INSERT INTO users (username, password, role) VALUES (?, ?, ?)",
                ("admin", generate_password_hash(initial_admin_password()), "admin")
            )
        conn.commit()

    for code in loto_config.LOTO_TYPES:
        init_loto_type_table(code)


def get_user_by_credentials(username, password):
    with get_db_connection() as conn:
        user = conn.execute(
            "SELECT id, username, password, role FROM users WHERE username = ?",
            (username,)
        ).fetchone()
        if user and check_password_hash(user["password"], password):
            return dict(user)
    return None


def get_all_users():
    with get_db_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT id, username, role FROM users ORDER BY id ASC").fetchall()]


def add_user_db(username, password, role="user"):
    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO users (username, password, role) VALUES (?, ?, ?)",
            (username, generate_password_hash(password), role)
        )
        conn.commit()


def edit_user_db(user_id, role, password=None):
    with get_db_connection() as conn:
        if password:
            conn.execute(
                "UPDATE users SET role = ?, password = ? WHERE id = ?",
                (role, generate_password_hash(password), user_id)
            )
        else:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        conn.commit()


def delete_user_db(user_id):
    with get_db_connection() as conn:
        target = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        if target and (target["username"] == "admin" or user_id == 1):
            raise ValueError("不能删除系统核心管理员账号 (admin)")
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()


def get_loto_type_config(loto_type: str) -> dict:
    code = (loto_type or "LOTO6").strip().upper()
    with get_db_connection() as conn:
        row = conn.execute("SELECT * FROM loto_types WHERE code = ?", (code,)).fetchone()
        if row:
            data = dict(row)
            file_cfg = loto_config.LOTO_TYPES.get(code, {})
            for k in ("preserve_order", "source_url", "url_prefix", "encoding", "bonus_max_num", "bonus_mid_threshold"):
                if k not in data and k in file_cfg:
                    data[k] = file_cfg[k]
            return data
    if code in loto_config.LOTO_TYPES:
        return dict(loto_config.LOTO_TYPES[code])
    raise ValueError(f"不支持的彩票类型: {code}")


def get_all_loto_types() -> list[dict]:
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM loto_types WHERE enabled = 1 ORDER BY rowid ASC").fetchall()
        return [dict(r) for r in rows]


def update_sync_progress(
    loto_type: str,
    status: str,
    current_index=0,
    total_count=0,
    current_item="",
    msg="",
    record_count=None,
):
    code = loto_type.strip().upper()
    today_str = datetime.now().strftime("%Y-%m-%d")
    last_date = today_str if status == "SUCCESS" else ""
    cur_idx = int(current_index or 0)
    tot_cnt = int(total_count or 0)

    with get_db_connection() as conn:
        actual_rec_cnt = record_count
        if actual_rec_cnt is None:
            table_name = get_draw_table_name(code)
            try:
                actual_rec_cnt = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
            except Exception:
                actual_rec_cnt = 0

        conn.execute("""
            INSERT INTO sync_status
            (loto_type, last_success_date, status, record_count, current_index, total_count, current_item, message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(loto_type) DO UPDATE SET
                last_success_date = CASE WHEN excluded.last_success_date != '' THEN excluded.last_success_date ELSE sync_status.last_success_date END,
                status = excluded.status,
                record_count = excluded.record_count,
                current_index = excluded.current_index,
                total_count = excluded.total_count,
                current_item = excluded.current_item,
                message = excluded.message
        """, (code, last_date, status, int(actual_rec_cnt), cur_idx, tot_cnt, str(current_item or ""), str(msg or "")))
        conn.commit()


def get_all_sync_status() -> dict:
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM sync_status").fetchall()
        return {r["loto_type"]: dict(r) for r in rows}


def upsert_draws_batch(loto_type: str, draws: list[dict]) -> int:
    """批量写入/更新指定彩种的独立开奖表"""
    code = loto_type.strip().upper()
    cfg = get_loto_type_config(code)
    init_loto_type_table(code)
    table_name = get_draw_table_name(code)
    mid = int(cfg.get("mid_threshold", 22))
    preserve_order = _should_preserve_order(code, cfg)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    optional_columns = _optional_draw_columns(code)
    extra_columns = "".join(f", {name}" for name in optional_columns)
    extra_placeholders = ", ?" * len(optional_columns)
    extra_updates = "".join(
        f"{name} = COALESCE(excluded.{name}, {table_name}.{name}),"
        for name in optional_columns
    )
    records = []
    for d in draws:
        d = validate_draw(code, d)
        draw_no = str(d["draw_no"]).strip()
        draw_seq = int(d["draw_seq"]) if d.get("draw_seq") is not None else _extract_draw_seq(draw_no)
        raw_main = [int(x) for x in d["main_numbers"]]
        main_nums = raw_main if preserve_order else sorted(raw_main)
        bonus_nums = sorted(int(x) for x in d.get("bonus_numbers", []))
        prize_json = json.dumps(_normalize_prize_info(d.get("prize_info")), ensure_ascii=False)

        odd_cnt = sum(1 for n in main_nums if n % 2 == 1)
        even_cnt = len(main_nums) - odd_cnt
        big_cnt = sum(1 for n in main_nums if n > mid)
        small_cnt = len(main_nums) - big_cnt
        span_val = (max(main_nums) - min(main_nums)) if main_nums else 0

        records.append((
            draw_no,
            draw_seq,
            str(d["draw_date"]).strip(),
            json.dumps(main_nums),
            json.dumps(bonus_nums),
            prize_json,
            sum(main_nums),
            f"{odd_cnt}:{even_cnt}",
            f"{big_cnt}:{small_cnt}",
            span_val,
            now_str,
            *(d.get(name) for name in optional_columns),
        ))

    if not records:
        return 0

    sql = f"""
        INSERT INTO {table_name}
        (draw_no, draw_seq, draw_date, main_numbers, bonus_numbers, prize_info, sum_value, odd_even_ratio, big_small_ratio, span_value, update_time{extra_columns})
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{extra_placeholders})
        ON CONFLICT(draw_no) DO UPDATE SET
            draw_seq = excluded.draw_seq,
            draw_date = excluded.draw_date,
            main_numbers = excluded.main_numbers,
            bonus_numbers = excluded.bonus_numbers,
            prize_info = merge_prize_info({table_name}.prize_info, excluded.prize_info),
            sum_value = excluded.sum_value,
            odd_even_ratio = excluded.odd_even_ratio,
            big_small_ratio = excluded.big_small_ratio,
            span_value = excluded.span_value,
            {extra_updates}
            update_time = excluded.update_time
    """
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for record in records:
            old = conn.execute(f"SELECT draw_no FROM {table_name} WHERE draw_seq=?", (record[1],)).fetchall()
            if old and (len(old)>1 or old[0][0]!=record[0]):
                raise ValueError("历史期号格式冲突，请人工核对")
        conn.execute("DELETE FROM loto_metrics_cache WHERE loto_type=?", (code,))
        conn.executemany(sql, records)
        cnt = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
        conn.execute(
            "UPDATE sync_status SET record_count = ? WHERE loto_type = ?",
            (cnt, code)
        )
        conn.commit()
    return len(records)


def get_latest_draw(loto_type: str) -> dict | None:
    return get_latest_draw_info(loto_type)


def get_recent_draws(loto_type: str, limit: int = 30) -> list[dict]:
    """获取指定彩种最近 N 期开奖历史（按 draw_seq 倒序）"""
    code = loto_type.strip().upper()
    init_loto_type_table(code)
    table_name = get_draw_table_name(code)
    with get_db_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM {table_name} ORDER BY draw_seq DESC, draw_no DESC LIMIT ?",
            (int(limit),)
        ).fetchall()
        return [_format_draw_row(r, code) for r in rows]


def get_table_stats(loto_type: str) -> dict:
    code = loto_type.strip().upper()
    init_loto_type_table(code)
    table_name = get_draw_table_name(code)
    with get_db_connection() as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt,
                   (SELECT draw_no FROM {table_name} ORDER BY draw_seq DESC, draw_no DESC LIMIT 1) AS latest_no,
                   MAX(update_time) AS last_update
            FROM {table_name}
            """
        ).fetchone()
        return {
            "loto_type": code,
            "table_name": table_name,
            "count": row["cnt"] if row else 0,
            "latest_draw_no": row["latest_no"] if row and row["latest_no"] else "无",
            "last_update": row["last_update"] if row and row["last_update"] else "未更新",
        }


def validate_draw(code, d):
    cfg = loto_config.LOTO_TYPES[code]
    d = dict(d)
    raw = str(d['draw_no']).strip()
    if not re.fullmatch(r'(?:第\s*)?\d{1,9}(?:\s*[期回])?', raw):
        raise ValueError('非法期号')
    seq = _extract_draw_seq(raw)
    if seq <= 0 or int(d.get('draw_seq', seq)) != seq:
        raise ValueError('期号不一致')
    d['draw_no'], d['draw_seq'] = str(seq), seq
    d['draw_date'] = datetime.strptime(d['draw_date'], '%Y-%m-%d').date().isoformat()
    for key, count in [('main_numbers', cfg['main_count']), ('bonus_numbers', cfg['bonus_count'])]:
        values = d.get(key, [])
        maximum = cfg.get("bonus_max_num", cfg["max_num"]) if key == "bonus_numbers" else cfg["max_num"]
        if len(values) != count or any(type(n) is not int or not cfg["min_num"] <= n <= maximum for n in values):
            raise ValueError('号码数量或范围错误')
        d[key] = values if cfg['preserve_order'] else sorted(values)
    nums = d["main_numbers"] if code == "SSQ" else d["main_numbers"] + d["bonus_numbers"]
    if not cfg["preserve_order"] and len(set(nums)) != len(nums):
        raise ValueError('号码重复')
    if code == "SSQ":
        if len(d["draw_no"]) != 7 or d["draw_no"][:4] != d["draw_date"][:4] or seq % 1000 == 0:
            raise ValueError("双色球期号必须由开奖年份和三位年度期次组成")
        pool = d.get("prize_pool_yuan")
        if pool is not None and (type(pool) is not int or not 0 <= pool <= loto_config.MAX_CARRYOVER_YEN):
            raise ValueError("奖池余额必须为非负整数（元）")
    carryover = d.get("carryover_yen")
    if code in loto_config.CARRYOVER_TYPES and carryover is not None:
        if type(carryover) is not int or not 0 <= carryover <= loto_config.MAX_CARRYOVER_YEN:
            raise ValueError("滚存奖金必须为非负整数（日元）")
    return d


def insert_new_draws_only(loto_type, draws):
    code = loto_type.upper()
    table = get_draw_table_name(code)
    optional_columns = _optional_draw_columns(code)
    extra_columns = "".join(f", {name}" for name in optional_columns)
    extra_placeholders = ", ?" * len(optional_columns)
    added = 0
    for raw in draws:
        d = validate_draw(code, raw)
        with get_db_connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute(f'SELECT * FROM {table} WHERE draw_seq=?', (d['draw_seq'],)).fetchall()
            if len(rows) > 1:
                raise ValueError(f"重复历史期号: {d['draw_no']}")
            if rows:
                old = _format_draw_row(rows[0], code)
                if any(old[k] != d[k] for k in ('draw_date','main_numbers','bonus_numbers')):
                    raise ValueError(f"历史数据不一致: {d['draw_no']}，请人工核对")
                merged = _merge_prize_info(old['prize_info'], d.get('prize_info'))
                updates = {
                    name: d[name] for name in optional_columns
                    if old[name] is None and d.get(name) is not None
                }
                if json.loads(merged) != old['prize_info']:
                    updates["prize_info"] = merged
                if updates:
                    updates["update_time"] = datetime.now().isoformat(timespec="seconds")
                    assignments = ", ".join(f"{name}=?" for name in updates)
                    conn.execute(
                        f"UPDATE {table} SET {assignments} WHERE draw_no=?",
                        (*updates.values(), old["draw_no"]),
                    )
            else:
                nums = d["main_numbers"]
                odd = sum(n % 2 for n in nums)
                big = sum(n > loto_config.LOTO_TYPES[code]["mid_threshold"] for n in nums)
                conn.execute(
                    f"""INSERT INTO {table}
                    (draw_no, draw_seq, draw_date, main_numbers, bonus_numbers, prize_info,
                     sum_value, odd_even_ratio, big_small_ratio, span_value, update_time{extra_columns})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{extra_placeholders})""",
                    (d["draw_no"], d["draw_seq"], d["draw_date"], json.dumps(nums),
                     json.dumps(d["bonus_numbers"]),
                     json.dumps(_normalize_prize_info(d.get("prize_info")), ensure_ascii=False),
                     sum(nums), f"{odd}:{len(nums)-odd}", f"{big}:{len(nums)-big}",
                     max(nums)-min(nums), datetime.now().isoformat(timespec="seconds"),
                     *(d.get(name) for name in optional_columns)),
                )
                added += 1
            conn.execute('DELETE FROM loto_metrics_cache WHERE loto_type=?',(code,))
    return added


def save_metrics_cache(loto_type: str, window_draws: int, metrics_dict: dict):
    code = loto_type.strip().upper()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db_connection() as conn:
        conn.execute("""
            INSERT INTO loto_metrics_cache (loto_type, window_draws, metrics_json, update_time)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(loto_type, window_draws) DO UPDATE SET
                metrics_json = excluded.metrics_json,
                update_time = excluded.update_time
        """, (code, int(window_draws), json.dumps(metrics_dict, ensure_ascii=False), now_str))
        conn.commit()


def get_metrics_cache(loto_type: str, window_draws: int) -> dict | None:
    code = loto_type.strip().upper()
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT metrics_json, update_time FROM loto_metrics_cache WHERE loto_type = ? AND window_draws = ?",
            (code, int(window_draws))
        ).fetchone()
        if not row:
            return None
        data = json.loads(row["metrics_json"])
        data["cache_update_time"] = row["update_time"]
        return data


def vacuum_loto_db() -> dict:
    start_t = time.time()
    with get_db_connection() as conn:
        conn.execute("VACUUM;")
    return {"name": "开奖主数据库（loto.db）", "status": "success", "cost": round(time.time() - start_t, 2)}