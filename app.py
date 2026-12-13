"""
Loto / Numbers 彩票数据与指标分析系统 - Flask 后端
"""

from functools import wraps
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta, timezone
from flask import Flask, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from apscheduler.schedulers.background import BackgroundScheduler
import atexit
import tempfile
import sqlite3
from io import BytesIO

import loto_config
import loto_db
from services import loto_service, ssq_backtest, ticket_sets

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key or len(app.secret_key) < 32:
    raise RuntimeError("请设置至少32字符的随机 SECRET_KEY")
app.config.update(MAX_CONTENT_LENGTH=65536, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
                  SESSION_COOKIE_SAMESITE="Lax")

@app.context_processor
def csrf_context():
    return {
        "csrf_token": session.setdefault("csrf_token", secrets.token_hex(32)),
        "loto_display_names": loto_config.LOTO_DISPLAY_NAMES,
        "role_names": {"admin": "管理员", "user": "普通用户"},
        "sync_status_names": {"IDLE": "就绪", "RUNNING": "更新中", "SUCCESS": "成功", "FAILED": "失败"},
    }

@app.before_request
def protect_requests():
    if request.method == "POST":
        token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(token, expected):
            return jsonify(error="请求验证失败，请刷新页面后重试"), 403
    if "user_id" in session:
        with loto_db.get_db_connection() as conn:
            user = conn.execute("SELECT username, role FROM users WHERE id=?", (session["user_id"],)).fetchone()
        if not user:
            session.clear()
        else:
            session.update(username=user["username"], role=user["role"])

@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "no-store"
    return response

_login_attempts = {}
_login_lock = threading.Lock()


loto_db.init_db()
ticket_sets.init_tables()

scheduler = BackgroundScheduler(timezone="Asia/Tokyo")
scheduler.add_job(
    func=loto_service.sync_all_loto_types,
    trigger="cron",
    hour=7,
    minute=0,
    misfire_grace_time=86400,
)

if os.environ.get("ENABLE_SCHEDULER") == "1":
    scheduler.start()
    atexit.register(lambda: scheduler.shutdown())
    threading.Thread(target=lambda: (time.sleep(1), loto_service.sync_all_loto_types()), daemon=True).start()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            return "<h2>403 拒绝访问：需要管理员权限</h2><a href='/'>返回主页面</a>", 403
        return f(*args, **kwargs)
    return decorated


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        with _login_lock:
            now = time.monotonic()
            for key in list(_login_attempts):
                if now - _login_attempts[key][0] > 300:
                    del _login_attempts[key]
            key = request.remote_addr or "unknown"
            first, count = _login_attempts.get(key, (now, 0))
            if count >= 10 or len(_login_attempts) >= 10000:
                return "登录尝试过多，请5分钟后重试", 429
            _login_attempts[key] = (first, count+1)
        user = loto_db.get_user_by_credentials(username, password)
        if user:
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["role"] = user["role"]
            return redirect(url_for("index"))
        error = "用户名或密码错误"
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    """主页面：展示最近一期开奖结果、中奖信息与常用彩票指标"""
    types = loto_db.get_all_loto_types()
    return render_template(
        "index.html",
        username=session.get("username"),
        role=session.get("role"),
        loto_types=types,
    )


@app.get("/predictions")
@login_required
def predictions():
    code = request.args.get("type", "SSQ").upper()
    if code not in loto_config.LOTO_TYPES:
        code = "SSQ"
    view = request.args.get("view", "recommendation")
    if view not in {"recommendation", "purchase", "results"}:
        view = "recommendation"
    page = _parse_positive_integer(request.args.get("page", "1")) or 1
    entries, page, pages = ticket_sets.history_rows(
        session["user_id"], code, None if view == "results" else view, page
    )
    latest = loto_db.get_latest_draw_info(code)
    return render_template(
        "predictions.html", code=code, view=view, entries=entries, page=page, pages=pages,
        plays=ticket_sets.available_plays(code), labels=ticket_sets.PLAY_LABELS, methods=ticket_sets.METHODS,
        price=ticket_sets.PRICES[code], currency="元" if code == "SSQ" else "日元",
        next_issue=latest["draw_seq"] + 1 if latest else None, request_id=secrets.token_hex(16),
        game_config=loto_config.LOTO_TYPES[code],
    )


@app.post("/predictions/<view>")
@login_required
def save_prediction(view):
    if view not in {"recommendation", "purchase"}:
        return jsonify(error="页面不存在"), 404
    code = request.form.get("type", "").upper()
    if code not in loto_config.LOTO_TYPES:
        return jsonify(error="彩种无效"), 400
    destination = url_for("predictions", type=code, view=view)
    try:
        issue = ticket_sets.parse_issue(code, request.form.get("issue", "").strip())
        play = request.form.get("play", "")
        request_id = request.form.get("request_id", "")
        if play not in ticket_sets.available_plays(code) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
            raise ValueError("玩法或表单编号有误，请刷新页面。")
        cutoff = purchased_at = method = selection = None
        quantity = 1
        if view == "recommendation":
            count = _parse_positive_integer(request.form.get("count", ""))
            method = request.form.get("method")
            if count is None or not 1 <= count <= 20 or method not in ticket_sets.METHODS:
                raise ValueError("请选择有效的生成方法，组数须为 1 至 20。")
            selection = ticket_sets.selection_options(code, play, request.form)
            draws = list(reversed(loto_db.get_recent_draws(code, limit=700)))
            cutoff = draws[-1]["draw_seq"] if draws else None
            if cutoff is not None and issue <= cutoff:
                raise ValueError("推荐组合的目标期号须晚于本地最新开奖期。")
            try:
                combos = ticket_sets.recommend(code, play, count, method, draws, selection)
            except ImportError:
                raise ValueError("当前环境缺少模型依赖，请先安装项目依赖。") from None
        else:
            quantity = _parse_positive_integer(request.form.get("quantity", ""))
            if quantity is None or not 1 <= quantity <= (99 if code == "SSQ" else 10):
                raise ValueError("每组口数超出该彩种允许的范围。")
            raw = [line.strip() for line in request.form.get("combinations", "").splitlines() if line.strip()]
            if not 1 <= len(raw) <= 30:
                raise ValueError("请填写 1 至 30 组号码，每行一组。")
            combos = [ticket_sets.parse_combination(code, play, line) for line in raw]
            if request.form.get("purchased_at"):
                try:
                    dt = datetime.strptime(request.form["purchased_at"], "%Y-%m-%dT%H:%M").replace(tzinfo=ticket_sets.TOKYO)
                except ValueError:
                    raise ValueError("购买时间格式有误。") from None
                if dt > datetime.now(ticket_sets.TOKYO):
                    raise ValueError("购买时间不能晚于当前时间。")
                purchased_at = dt.isoformat(timespec="minutes")
        ticket_sets.save(
            session["user_id"], code, view, issue, play, method, combos, quantity, request_id,
            cutoff=cutoff, purchased_at=purchased_at, selection=selection,
        )
        flash("记录已保存。", "success")
    except ValueError as exc:
        flash(str(exc), "warning")
    return redirect(destination, code=303)


@app.get("/ssq/backtest")
@login_required
def ssq_backtest_page():
    state = ssq_backtest.status()
    report = ssq_backtest.latest_result()
    finished_local = None
    if report:
        finished_local = datetime.fromisoformat(report["finished_at"]).astimezone(
            timezone(timedelta(hours=9))
        ).strftime("%Y-%m-%d %H:%M:%S")
    return render_template("ssq_backtest.html", state=state, report=report, finished_local=finished_local)


@app.post("/admin/ssq/backtest")
@admin_required
def start_ssq_backtest():
    ssq_backtest.start()
    return redirect(url_for("ssq_backtest_page"), code=303)


@app.route("/api/loto/latest")
@login_required
def api_loto_latest():
    """获取指定彩种最新一期开奖结果、中奖信息及近期历史"""
    loto_type = request.args.get("type", "LOTO6").upper()
    limit = request.args.get("limit", 10, type=int)
    if loto_type not in loto_config.LOTO_TYPES or not 1 <= limit <= 100:
        return jsonify(error="参数错误"), 400
    latest = loto_db.get_latest_draw(loto_type)
    recent = loto_db.get_recent_draws(loto_type, limit=limit)
    cfg = loto_db.get_loto_type_config(loto_type)
    return jsonify({
        "config": cfg,
        "latest": latest,
        "recent": recent,
    })


def _parse_positive_integer(raw: str) -> int | None:
    digits = raw.lstrip("0")
    if not re.fullmatch(r"[1-9][0-9]*", digits):
        return None
    # 超出数据库整数范围的值足以覆盖全部已收录记录。
    max_value = 2**63 - 1
    return min(int(digits), max_value) if len(digits) <= 19 else max_value


@app.route("/api/loto/metrics")
@login_required
def api_loto_metrics():
    """获取指定彩种常用指标（冷热号码、遗漏、奇偶比、大小比、和值与跨度）。"""
    loto_type = request.args.get("type", "LOTO6").upper()
    if loto_type not in loto_config.LOTO_TYPES:
        return jsonify(error="参数错误"), 400
    window = _parse_positive_integer(request.args.get("window", "30"))
    if window is None:
        return jsonify(error="统计期数必须是正整数"), 400
    return jsonify(loto_service.compute_loto_metrics(loto_type, window_draws=window))


@app.route("/api/loto/numbers-search")
@login_required
def api_numbers_search():
    """在指定期数内按数字位置和开奖星期查询历史记录。"""
    code = request.args.get("type", "").upper()
    if code not in {"NUMBER3", "NUMBER4"}:
        return jsonify(error="请选择三位数字彩或四位数字彩"), 400

    digit_count = loto_config.LOTO_TYPES[code]["main_count"]
    pattern = request.args.get("pattern", "." * digit_count)
    if len(pattern) != digit_count or not re.fullmatch(r"[0-9.]+", pattern):
        return jsonify(error="每一位只能填写一个数字或留空"), 400
    weekdays = set(request.args.getlist("weekday"))
    if not weekdays.issubset({"0", "1", "2", "3", "4", "5", "6"}):
        return jsonify(error="选中的星期无效"), 400
    window = _parse_positive_integer(request.args.get("window", "30"))
    if window is None:
        return jsonify(error="统计期数必须是正整数"), 400
    page = _parse_positive_integer(request.args.get("page", "1"))
    if page is None:
        return jsonify(error="页码必须是正整数"), 400

    # 先取最近的样本，再应用查询条件。
    draws = loto_db.get_recent_draws(code, limit=window)
    matches = []
    for draw in draws:
        numbers = "".join(map(str, draw["main_numbers"]))
        if not re.fullmatch(pattern, numbers):
            continue
        weekday = date.fromisoformat(draw["draw_date"]).weekday()
        if weekdays and str(weekday) not in weekdays:
            continue
        matches.append({
            "draw_no": draw["draw_no"],
            "draw_date": draw["draw_date"],
            "numbers": numbers,
            "weekday": weekday,
        })

    page_size = 30
    page_count = max(1, (len(matches) + page_size - 1) // page_size)
    page = min(page, page_count)
    start = (page - 1) * page_size
    return jsonify(
        sample_draws=len(draws),
        sample_start_date=draws[-1]["draw_date"] if draws else None,
        sample_end_date=draws[0]["draw_date"] if draws else None,
        match_count=len(matches),
        page=page,
        page_count=page_count,
        rows=matches[start:start + page_size],
    )


# ---------------- 管理员页面与接口 ----------------

@app.route("/admin/loto")
@admin_required
def admin_loto():
    """管理员页面：仅读取状态展示，进入页面不主动触发网络同步"""
    types = loto_db.get_all_loto_types()
    table_stats = {t["code"]: loto_db.get_table_stats(t["code"]) for t in types}
    sync_status = loto_db.get_all_sync_status()
    users = loto_db.get_all_users()
    return render_template(
        "admin.html",
        username=session.get("username"),
        loto_types=types,
        carryover_types=sorted(loto_config.CARRYOVER_TYPES),
        table_stats=table_stats,
        sync_status=sync_status,
        users=users,
    )


@app.route("/admin/loto/sync/<loto_type>", methods=["POST"])
@admin_required
def admin_sync_loto(loto_type):
    """管理员触发指定彩种异步更新（默认仅抓取库中尚无的新期号）"""
    code = loto_type.upper()
    if code not in loto_config.LOTO_TYPES:
        return jsonify(error="未知彩种"), 400
    data = request.get_json(silent=True) or {}
    start_from_first = data.get("mode", "incremental") == "from_first"
    threading.Thread(
        target=loto_service.sync_loto_type,
        args=(code,),
        kwargs={"start_from_first": start_from_first},
        daemon=True,
    ).start()
    return jsonify({"success": True, "message": f"[{code}] 后台增量更新任务已启动"})


@app.route("/admin/loto/sync-status", methods=["GET"])
@admin_required
def admin_sync_status():
    return jsonify(loto_db.get_all_sync_status())


@app.route("/admin/loto/add-draw", methods=["POST"])
@admin_required
def admin_add_draw():
    """管理员手动录入或补录单期开奖结果"""
    data = request.get_json(silent=True) or request.form
    code = (data.get("loto_type") or "LOTO6").strip().upper()
    draw_no = (data.get("draw_no") or "").strip()
    draw_date = (data.get("draw_date") or datetime.now().strftime("%Y-%m-%d")).strip()
    main_raw = (data.get("main_numbers") or "").strip()
    bonus_raw = (data.get("bonus_numbers") or "").strip()

    if not draw_no or not main_raw:
        return jsonify({"success": False, "message": "期号和开奖主号码不能为空"}), 400

    try:
        cfg = loto_db.get_loto_type_config(code)
        compact_main = main_raw.replace(" ", "")
        expected_len = int(cfg.get("main_count", 6))
        if code in ("NUMBER3", "NUMBER4") and len(compact_main) == expected_len and compact_main.isdigit():
            main_nums = [int(ch) for ch in compact_main]
        else:
            main_nums = [int(x.strip()) for x in main_raw.replace("，", ",").split(",") if x.strip()]

        bonus_nums = [int(x.strip()) for x in bonus_raw.replace("，", ",").split(",") if x.strip()] if bonus_raw else []
        prize_pool_yuan = data.get("prize_pool_yuan")
        if isinstance(prize_pool_yuan, str):
            raw_pool = prize_pool_yuan.strip()
            prize_pool_yuan = int(raw_pool) if re.fullmatch(r"[0-9]{1,16}", raw_pool) else (raw_pool or None)
        if prize_pool_yuan is not None and (
            code != "SSQ" or type(prize_pool_yuan) is not int
            or not 0 <= prize_pool_yuan <= loto_config.MAX_CARRYOVER_YEN
        ):
            return jsonify(success=False, message="双色球奖池余额须填写有效的非负整数（元）"), 400

        carryover_yen = data.get("carryover_yen")
        if isinstance(carryover_yen, str):
            raw_amount = carryover_yen.strip()
            if not raw_amount:
                carryover_yen = None
            elif re.fullmatch(r"[0-9]{1,16}", raw_amount):
                carryover_yen = int(raw_amount)
        if carryover_yen is not None:
            if code not in loto_config.CARRYOVER_TYPES:
                return jsonify(success=False, message="该彩种没有滚存奖金字段"), 400
            if type(carryover_yen) is not int or not 0 <= carryover_yen <= loto_config.MAX_CARRYOVER_YEN:
                return jsonify(success=False, message="滚存奖金金额须填写有效的非负整数（日元）"), 400

        saved = loto_db.insert_new_draws_only(code, [{
            "draw_no": draw_no,
            "draw_date": draw_date,
            "main_numbers": main_nums,
            "bonus_numbers": bonus_nums,
            "prize_info": data.get("prize_info") or [],
            "carryover_yen": carryover_yen,
            "prize_pool_yuan": prize_pool_yuan,
        }])
        for win in (10, 30, 50):
            loto_service.compute_loto_metrics(code, window_draws=win)
        result = "已新增开奖记录" if saved else "已核对历史记录并补充可用的缺失信息"
        return jsonify(success=True, message=f"[{code}] 第 {draw_no} 期：{result}")
    except Exception as e:
        return jsonify({"success": False, "message": "保存失败，请检查输入或服务器日志"}), 400


@app.route("/admin/loto/refresh-metrics/<loto_type>", methods=["POST"])
@admin_required
def admin_refresh_metrics(loto_type):
    code = loto_type.upper()
    if code not in loto_config.LOTO_TYPES:
        return jsonify(error="未知彩种"), 400
    for win in (10, 30, 50):
        loto_service.compute_loto_metrics(code, window_draws=win)
    return jsonify({"success": True, "message": f"[{code}] 常用指标缓存已重新生成"})


@app.route("/admin/download-db")
@admin_required
def download_db():
    if os.path.exists(loto_db.DB_NAME):
        now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "backup.db")
            with loto_db.get_db_connection() as source:
                target = sqlite3.connect(path)
                try:
                    source.backup(target)
                finally:
                    target.close()
            with open(path, "rb") as handle:
                payload = BytesIO(handle.read())
        return send_file(payload, as_attachment=True, download_name=f"loto_backup_{now_str}.db")
    return "数据库文件不存在", 404


@app.route("/admin/vacuum-db", methods=["POST"])
@admin_required
def vacuum_db():
    res = loto_db.vacuum_loto_db()
    return jsonify({"success": True, "message": f"{res['name']} 整理完成，耗时 {res['cost']} 秒"})


@app.route("/admin/users/add", methods=["POST"])
@admin_required
def add_user():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "").strip()
    role = request.form.get("role", "user")
    if not username or len(username)>64 or len(password)<12 or role not in ("admin", "user"):
        return "用户名和密码不能为空", 400
    loto_db.add_user_db(username, password, role)
    return redirect(url_for("admin_loto"))


@app.route("/admin/users/delete/<int:user_id>", methods=["POST"])
@admin_required
def delete_user(user_id):
    if session.get("user_id") == user_id:
        return "不能删除当前登录账号", 400
    loto_db.delete_user_db(user_id)
    return redirect(url_for("admin_loto"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)