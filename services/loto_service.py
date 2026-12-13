from collections import Counter
from itertools import groupby
import os
import threading
from datetime import date, datetime
import re
import sys
import time
import logging
import unicodedata
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
import requests

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import loto_config
import loto_db
from services import ssq_source

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

RANK_PATTERNS = [
    ("1等", re.compile(r"(?:^|\s)1\s*等(?:\s|$)")),
    ("2等", re.compile(r"(?:^|\s)2\s*等(?:\s|$)")),
    ("3等", re.compile(r"(?:^|\s)3\s*等(?:\s|$)")),
    ("4等", re.compile(r"(?:^|\s)4\s*等(?:\s|$)")),
    ("5等", re.compile(r"(?:^|\s)5\s*等(?:\s|$)")),
    ("ストレート", re.compile(r"ストレート")),
    ("ボックス", re.compile(r"ボックス")),
    ("セット（ストレート）", re.compile(r"セット\s*[（(]\s*ストレート\s*[）)]")),
    ("セット（ボックス）", re.compile(r"セット\s*[（(]\s*ボックス\s*[）)]")),
    ("ミニ", re.compile(r"(?:^|\s)ミニ(?:\s|$)")),
]


def _normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", " ", normalized).strip()


def _extract_draw_seq(draw_no: str) -> int:
    clean = _normalize_text(draw_no)
    digits = "".join(re.findall(r"\d+", clean))
    return int(digits) if digits else 0


def _extract_ints(text: str) -> list[int]:
    clean = _normalize_text(text)
    return [int(x) for x in re.findall(r"\d+", clean)]


def _extract_number_game_digits(text: str, main_count: int) -> list[int]:
    """
    提取 Numbers 3 / Numbers 4 的各位数字（0-9，允许重复）：
    - 优先匹配恰好 main_count 位的连续数字串（如 '0459' 或 '123'）并拆分为单个数位
    - 若为逐格分开的 0-9 数字，则按顺序取前 main_count 位
    """
    clean = _normalize_text(text)
    for m in re.finditer(rf"(?<!\d)(\d{{{main_count}}})(?!\d)", clean):
        digits = [int(ch) for ch in m.group(1)]
        if len(digits) == main_count:
            return digits

    single_digits = [int(x) for x in re.findall(r"(?<!\d)[0-9](?!\d)", clean)]
    if len(single_digits) >= main_count:
        return single_digits[:main_count]
    return []


def _normalize_date(raw_date: str) -> str:
    clean = _normalize_text(raw_date)
    m_jp = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", clean)
    if m_jp:
        return f"{int(m_jp.group(1)):04d}-{int(m_jp.group(2)):02d}-{int(m_jp.group(3)):02d}"
    m_iso = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", clean)
    if m_iso:
        return f"{int(m_iso.group(1)):04d}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    return clean


def _extract_winners_and_prize(text):
    text = _normalize_text(text)
    w = re.search(r"(\d[\d,]*)\s*口", text)
    p = re.search(r"(\d[\d,]*)\s*円", text)
    none = "該当なし" in text
    return (w.group(1)+"口" if w else "該当なし" if none else "-",
            p.group(1)+"円" if p else "該当なし" if none else "-")


def _parse_prize_info(container, is_numbers_game, code=""):
    # 优先匹配组合投注，再匹配普通投注，并统一全角括号。
    ranks = (["セット(ストレート)", "セット(ボックス)", "ストレート", "ボックス"]
             + (["ミニ"] if code != "NUMBER4" else []) if is_numbers_game else
             [f"{i}等" for i in range(1, {"MINILOTO": 4, "LOTO6": 5, "LOTO7": 6}.get(code, 5)+1)])
    patterns = [re.escape(r).replace(r"\(", r"\s*\(\s*").replace(r"\)", r"\s*\)") for r in ranks]
    pattern = re.compile(r"(?<!\d)(?:" + "|".join(patterns) + r")")
    text = _normalize_text(container.get_text(" ", strip=True))
    matches = list(pattern.finditer(text))
    rows = {}
    for i, m in enumerate(matches):
        rank = re.sub(r"\s+", "", m.group()).replace("(", "（").replace(")", "）")
        block = text[m.end():matches[i+1].start() if i+1 < len(matches) else len(text)]
        w, p = _extract_winners_and_prize(block)
        row = rows.setdefault(rank, {"rank": rank, "winners": "-", "prize": "-"})
        for key, val in (("winners", w), ("prize", p)):
            if row[key] == "-" and val != "-":
                row[key] = val
    return list(rows.values())


def _digit_position_ranking(draws, digit_count):
    counters = [Counter() for _ in range(digit_count)]
    for draw in draws:
        for position, digit in enumerate(draw["main_numbers"]):
            counters[position][digit] += 1
    return {
        "sample_draws": len(draws),
        "start_date": draws[-1]["draw_date"],
        "end_date": draws[0]["draw_date"],
        "positions": [
            [{"digit": digit, "count": counts[digit]}
             for digit in sorted(range(10), key=lambda digit: (-counts[digit], digit))]
            for counts in counters
        ],
    }


def _number_streak_stats(numbers, history):
    """按从新到旧的开奖记录计算连续出现和遗漏，缺失的数据中断连续记录。"""
    stats = []
    for number in numbers:
        present = (None if draw is None else number in draw for draw in history)
        current = {False: 0, True: 0}
        longest = {False: 0, True: 0}
        for index, (state, group) in enumerate(groupby(present)):
            length = sum(1 for _ in group)
            if state is None:
                if index == 0:
                    current = {False: None, True: None}
                continue
            if index == 0:
                current[state] = length
            longest[state] = max(longest[state], length)
        stats.append({
            "number": number,
            "missing_draws": current[False],
            "appearance_streak": current[True],
            "longest_missing_draws": longest[False],
            "longest_appearance_streak": longest[True],
        })
    return stats


def _top_hot_and_cold(number_stats):
    hot = sorted(number_stats, key=lambda x: (-x["count"], x["missing_draws"], x["number"]))
    cold = sorted(number_stats, key=lambda x: (-x["missing_draws"], x["count"], x["number"]))
    return hot[:6], cold[:6]


def _summarize_bonus_numbers(draws, midpoint, include_span):
    if not draws:
        return None
    count = len(draws)
    sums = [sum(numbers) for numbers in draws]
    odd_even_counter = Counter()
    big_small_counter = Counter()
    total = odd = big = 0
    for numbers in draws:
        odd_count = sum(n % 2 for n in numbers)
        big_count = sum(n > midpoint for n in numbers)
        total += len(numbers)
        odd += odd_count
        big += big_count
        odd_even_counter[f"{odd_count}:{len(numbers) - odd_count}"] += 1
        big_small_counter[f"{big_count}:{len(numbers) - big_count}"] += 1
    return {
        "sample_draws": count,
        "avg_sum": round(sum(sums) / count, 1),
        "min_sum": min(sums),
        "max_sum": max(sums),
        "avg_span": round(sum(max(nums) - min(nums) for nums in draws) / count, 1) if include_span else None,
        "avg_odd_even": [round(odd / count, 2), round((total - odd) / count, 2)],
        "avg_big_small": [round(big / count, 2), round((total - big) / count, 2)],
        "odd_even_dist": dict(odd_even_counter.most_common()),
        "big_small_dist": dict(big_small_counter.most_common()),
    }


def _is_previous_draw(code, draw, previous):
    seq, previous_seq = draw["draw_seq"], previous["draw_seq"]
    if seq == previous_seq + 1:
        return True
    # 双色球每年从001期重新编号，跨年时核对相邻记录的开奖间隔。
    return (
        code == "SSQ" and seq % 1000 == 1 and seq // 1000 == previous_seq // 1000 + 1
        and 0 < (date.fromisoformat(draw["draw_date"]) - date.fromisoformat(previous["draw_date"])).days <= 7
    )


def compute_loto_metrics(loto_type: str, window_draws: int = 30) -> dict:
    """基于历史开奖数据计算常用统计指标（兼容 Loto 与 Numbers 3/4）"""
    code = loto_type.strip().upper()
    cfg = loto_db.get_loto_type_config(code)
    if type(window_draws) is not int or window_draws <= 0:
        raise ValueError("统计期数必须是正整数")
    # 样本范围和全历史遗漏来自同一次读取。
    history = loto_db.get_recent_draws(code, limit=-1)
    history_count = len(history)
    draws = history[:min(window_draws, history_count)]

    min_num = int(cfg["min_num"])
    max_num = int(cfg["max_num"])
    all_nums = list(range(min_num, max_num + 1))
    bonus_nums = range(min_num, int(cfg.get("bonus_max_num", max_num)) + 1)
    is_loto = not cfg.get("preserve_order")
    expected_bonus_count = int(cfg["bonus_count"])
    has_bonus_ranking = expected_bonus_count > 0
    mid = int(cfg.get("mid_threshold", (min_num + max_num) // 2))
    bonus_mid = int(cfg.get("bonus_mid_threshold", mid))

    if not draws:
        return {
            "loto_type": code,
            "loto_name": cfg["name"],
            "sample_draws": 0,
            "available_draws": 0,
            "mid_threshold": mid,
            "bonus_mid_threshold": bonus_mid,
            "sample_start_date": None,
            "sample_end_date": None,
            "hot_numbers": [],
            "cold_numbers": [],
            "bonus_hot_numbers": [],
            "bonus_cold_numbers": [],
            "number_stats": [],
            "bonus_number_streaks": [],
            "bonus_number_counts": [],
            "bonus_summary": None,
            "odd_even_dist": {},
            "big_small_dist": {},
            "avg_odd_even": None,
            "avg_big_small": None,
            "consecutive_pair_dist": {} if is_loto else None,
            "previous_overlap_dist": {} if is_loto else None,
            "bonus_consecutive_pair_dist": {} if code == "LOTO7" else None,
            "bonus_previous_overlap_dist": {} if has_bonus_ranking else None,
            "digit_repeat_dist": None if is_loto else {},
            "digit_order_dist": None if is_loto else {},
            "digit_position_rankings": None if is_loto else {},
            "sum_stats": {"avg": 0.0, "min": 0, "max": 0, "avg_span": 0.0},
        }

    freq_counter = Counter()
    bonus_freq_counter = Counter()
    bonus_draws = []
    main_history = [set(draw["main_numbers"]) for draw in history]
    bonus_history = []
    bonus_last_seen_idx = {}
    if has_bonus_ranking:
        for idx, draw in enumerate(history):
            numbers = draw["bonus_numbers"]
            bonus_history.append(set(numbers) if len(numbers) == expected_bonus_count else None)
            for n in numbers:
                bonus_last_seen_idx.setdefault(n, idx)
    odd_even_counter = Counter()
    big_small_counter = Counter()
    consecutive_pair_dist = Counter()
    previous_overlap_dist = Counter()
    bonus_consecutive_pair_dist = Counter()
    bonus_previous_overlap_dist = Counter()
    digit_repeat_dist = Counter()
    digit_order_dist = Counter()
    sums = []
    spans = []
    total_numbers = total_odd = total_big = 0

    for idx, draw in enumerate(draws):
        main_nums = draw.get("main_numbers", [])
        draw_counts = Counter(main_nums)
        freq_counter.update(draw_counts)
        if has_bonus_ranking:
            bonus_numbers = draw["bonus_numbers"]
            bonus_freq_counter.update(bonus_numbers)
            # 缺少特别号的旧记录不计入特别号平均值。
            if len(bonus_numbers) == expected_bonus_count:
                bonus_draws.append(bonus_numbers)
        if is_loto:
            main_set = main_history[idx]
            consecutive_pair_dist[sum(n + 1 in main_set for n in main_set)] += 1
            bonus_set = bonus_history[idx] if has_bonus_ranking else None
            if code == "LOTO7" and bonus_set is not None:
                bonus_consecutive_pair_dist[sum(n + 1 in bonus_set for n in bonus_set)] += 1
            if idx + 1 < history_count and _is_previous_draw(code, draw, history[idx + 1]):
                previous_overlap_dist[len(main_set & main_history[idx + 1])] += 1
                if bonus_set is not None and bonus_history[idx + 1] is not None:
                    bonus_previous_overlap_dist[len(bonus_set & bonus_history[idx + 1])] += 1
        else:
            pattern = "-".join(str(count) for count in sorted(draw_counts.values(), reverse=True))
            digit_repeat_dist[pattern] += 1
            ordered = sorted(main_nums)
            ascending = main_nums == ordered
            descending = main_nums == ordered[::-1]
            digit_order_dist["ascending"] += ascending
            digit_order_dist["descending"] += descending
            digit_order_dist["other"] += not (ascending or descending)
        odd_count = sum(n % 2 for n in main_nums)
        big_count = sum(n > mid for n in main_nums)
        total_numbers += len(main_nums)
        total_odd += odd_count
        total_big += big_count

        oe = draw.get("odd_even_ratio") or f"{odd_count}:{len(main_nums) - odd_count}"
        odd_even_counter[oe] += 1

        bs = draw.get("big_small_ratio") or f"{big_count}:{len(main_nums) - big_count}"
        big_small_counter[bs] += 1

        sums.append(int(draw.get("sum_value") if draw.get("sum_value") is not None else sum(main_nums)))
        spans.append(
            int(
                draw.get("span_value")
                if draw.get("span_value") is not None
                else (max(main_nums) - min(main_nums) if main_nums else 0)
            )
        )

    number_stats = _number_streak_stats(all_nums, main_history)
    frequency_base = len(draws) * (int(cfg["main_count"]) if cfg.get("preserve_order") else 1)
    for stats in number_stats:
        count = freq_counter[stats["number"]]
        stats["count"] = count
        stats["frequency_pct"] = round(count / frequency_base * 100, 1)
    bonus_number_streaks = (
        _number_streak_stats(bonus_nums, bonus_history)
        if any(numbers is not None for numbers in bonus_history) else []
    )

    hot_numbers, cold_numbers = _top_hot_and_cold(number_stats)
    bonus_number_stats = [
        {
            "number": n,
            "count": bonus_freq_counter[n],
            "frequency_pct": round(bonus_freq_counter[n] / len(draws) * 100, 1),
            "missing_draws": bonus_last_seen_idx.get(n, history_count),
        }
        for n in bonus_nums
    ] if has_bonus_ranking else []
    bonus_hot_numbers, bonus_cold_numbers = _top_hot_and_cold(bonus_number_stats)

    digit_position_rankings = None
    if not is_loto:
        digit_count = int(cfg["main_count"])
        sample_ranking = _digit_position_ranking(draws, digit_count)
        digit_position_rankings = {
            "sample": sample_ranking,
            "all_time": sample_ranking if len(draws) == history_count else _digit_position_ranking(history, digit_count),
        }

    result = {
        "loto_type": code,
        "loto_name": cfg["name"],
        "sample_draws": len(draws),
        "available_draws": history_count,
        "mid_threshold": mid,
        "bonus_mid_threshold": bonus_mid,
        "sample_start_date": draws[-1]["draw_date"],
        "sample_end_date": draws[0]["draw_date"],
        "latest_draw_no": draws[0]["draw_no"],
        "latest_odd_even": draws[0].get("odd_even_ratio", ""),
        "latest_big_small": draws[0].get("big_small_ratio", ""),
        "latest_sum": draws[0].get("sum_value", 0),
        "latest_span": draws[0].get("span_value", 0),
        "hot_numbers": hot_numbers,
        "cold_numbers": cold_numbers,
        "bonus_hot_numbers": bonus_hot_numbers,
        "bonus_cold_numbers": bonus_cold_numbers,
        "number_stats": number_stats,
        "bonus_number_streaks": bonus_number_streaks,
        "bonus_number_counts": [
            {"number": n, "count": bonus_freq_counter[n]} for n in bonus_nums
        ] if has_bonus_ranking else [],
        "bonus_summary": _summarize_bonus_numbers(bonus_draws, bonus_mid, code == "LOTO7"),
        "odd_even_dist": dict(odd_even_counter.most_common()),
        "big_small_dist": dict(big_small_counter.most_common()),
        "avg_odd_even": [round(total_odd / len(draws), 2), round((total_numbers - total_odd) / len(draws), 2)],
        "avg_big_small": [round(total_big / len(draws), 2), round((total_numbers - total_big) / len(draws), 2)],
        "consecutive_pair_dist": dict(consecutive_pair_dist) if is_loto else None,
        "previous_overlap_dist": dict(previous_overlap_dist) if is_loto else None,
        "bonus_consecutive_pair_dist": dict(bonus_consecutive_pair_dist) if code == "LOTO7" else None,
        "bonus_previous_overlap_dist": dict(bonus_previous_overlap_dist) if has_bonus_ranking else None,
        "digit_repeat_dist": None if is_loto else dict(digit_repeat_dist),
        "digit_order_dist": None if is_loto else dict(digit_order_dist),
        "digit_position_rankings": digit_position_rankings,
        "sum_stats": {
            "avg": round(sum(sums) / len(sums), 1),
            "min": min(sums),
            "max": max(sums),
            "avg_span": round(sum(spans) / len(spans), 1),
        },
    }
    loto_db.save_metrics_cache(code, len(draws), result)
    return result


def _fetch_html_with_retry(url: str, encoding: str = "", retries: int = 3) -> str:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            if urlparse(url).scheme != "https" or urlparse(url).netloc != "takarakuji.rakuten.co.jp":
                raise ValueError("非法数据源")
            resp = requests.get(url, headers=HEADERS, timeout=(5,15), allow_redirects=False)
            if resp.is_redirect or len(resp.content)>10_000_000:
                raise ValueError("拒绝重定向或过大响应")
            resp.raise_for_status()
            if encoding:
                resp.encoding = encoding
            elif not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.5 * attempt)
    raise last_err


def _url_sort_key(url: str) -> tuple[int, int, str]:
    path = urlparse(url).path
    m_range = re.search(r"/(\d+)-(\d+)/?$", path)
    if m_range:
        return (0, int(m_range.group(1)), path)
    m_ym = re.search(r"/(\d{6})/?$", path)
    if m_ym:
        return (1, int(m_ym.group(1)), path)
    return (2, 0, path)


def _discover_detail_urls(index_url: str, url_prefix: str, encoding: str = "") -> list[str]:
    """从 *_past/ 索引页提取所有关联的期号区间页 / 月份详情页链接（按从早到晚排序）"""
    html_text = _fetch_html_with_retry(index_url, encoding=encoding)
    soup = BeautifulSoup(html_text, "html.parser")
    prefix = (url_prefix or "/backnumber/").rstrip("/")

    discovered = set()
    for a_tag in soup.select("a[href]"):
        href = (a_tag.get("href") or "").strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = urljoin(index_url, href).split("#")[0].split("?")[0]
        parsed = urlparse(full_url)
        if parsed.scheme != "https" or parsed.netloc != "takarakuji.rakuten.co.jp":
            continue
        if not parsed.path.startswith(prefix):
            continue
        if parsed.path.rstrip("/") == urlparse(index_url).path.rstrip("/"):
            continue
        if "lastresults" in parsed.path:
            continue
        if re.search(r"/(\d+-\d+|\d{6})/?$", parsed.path):
            discovered.add(full_url)

    return sorted(discovered, key=_url_sort_key)


def _parse_numbers_html(soup, cfg):
    """仅解析明确的数字彩开奖表，保留数字顺序。"""
    count = int(cfg['main_count'])
    ranks = ['ストレート', 'ボックス', 'セット(ストレート)', 'セット(ボックス)']
    if count == 3:
        ranks.append('ミニ')
    results = {}
    def add(no, date, value, prizes):
        if not re.fullmatch(r'(?:第\s*)?\d+(?:\s*回)?', no):
            return
        if not re.fullmatch(r'[0-9]{'+str(count)+r'}', value):
            return
        seq = _extract_draw_seq(no)
        d = loto_db.validate_draw(cfg['code'], dict(draw_no=str(seq), draw_seq=seq,
            draw_date=_normalize_date(date), main_numbers=list(map(int,value)),
            bonus_numbers=[], prize_info=prizes))
        old = results.get(seq)
        if old and any(old[k] != d[k] for k in ('draw_date','main_numbers','bonus_numbers')):
            raise ValueError(f'网页间开奖数据不一致: {seq}')
        if not old or prizes:
            results[seq] = d
    for table in soup.select('#backnumber table'):
        rows = [[_normalize_text(c.get_text(' ', strip=True)) for c in row.find_all(['th','td'], recursive=False)] for row in table.select('tr')]
        rows = [r for r in rows if r]
        if not rows:
            continue
        if rows[0][:2] == ['回号','抽せん日'] and len(rows[0]) >= 3 and rows[0][2] in (f'ナンバーズ{count}', '当せん番号','抽せん数字'):
            for r in rows[1:]:
                if len(r) >= 3:
                    add(r[0],r[1],r[2],[])
        elif rows[0][0] == '回号':
            fields = {r[0]:r[1:] for r in rows if len(r)>=2}
            if not all(k in fields for k in ('回号','抽せん日','当せん番号')):
                continue
            prizes = []
            for rank in ranks:
                if rank in fields:
                    w,p = _extract_winners_and_prize(' '.join(fields[rank]))
                    prizes.append(dict(rank=rank.replace('(','（').replace(')','）'), winners=w, prize=p))
            add(fields['回号'][0],fields['抽せん日'][0],fields['当せん番号'][0],prizes)
    return sorted(results.values(), key=lambda d:d['draw_seq'])


def _parse_carryover_yen(container) -> int | None:
    for row in container.select("tr"):
        cells = [_normalize_text(cell.get_text(" ", strip=True))
                 for cell in row.find_all(["th", "td"], recursive=False)]
        if len(cells) < 2 or cells[0] != "キャリーオーバー":
            continue
        amount = re.fullmatch(r"([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\s*円", cells[1])
        if amount:
            digits = amount[1].replace(",", "").lstrip("0") or "0"
            if len(digits) <= 16:
                yen = int(digits)
                if yen <= loto_config.MAX_CARRYOVER_YEN:
                    return yen
    return None


def _parse_rakuten_detail_html(html_text: str, cfg: dict) -> list[dict]:
    soup = BeautifulSoup(html_text, "html.parser")
    min_num = int(cfg.get("min_num", 1))
    max_num = int(cfg.get("max_num", 43))
    main_count = int(cfg.get("main_count", 6))
    bonus_count = int(cfg.get("bonus_count", 1))
    is_numbers_game = (min_num == 0 and max_num == 9 and main_count in (3, 4))

    if is_numbers_game:
        return _parse_numbers_html(soup, cfg)

    draws_by_seq: dict[int, dict] = {}

    for container in soup.select("table, section, div, article"):
        txt = _normalize_text(container.get_text(" ", strip=True))
        if not any(kw in txt for kw in ("本数字", "抽せん数字", "当せん番号", "抽せん日")):
            continue
        if len(set(re.findall(r"第\s*0*(\d+)\s*回", txt))) != 1:
            continue
        m_no = re.search(r"第\s*0*(\d+)\s*回", txt)
        if not m_no:
            continue
        seq = int(m_no.group(1))
        if seq <= 0 or seq in draws_by_seq:
            continue

        draw_date = _normalize_date(txt)
        def labeled_numbers(labels, count, compact=False):
            for row in container.select('tr, dl, li, p, div'):
                text = _normalize_text(row.get_text(' ', strip=True))
                for label in labels:
                    if not text.startswith(label):
                        continue
                    value = text[len(label):].strip(' :：')
                    if label == 'ボーナス数字':
                        value = re.sub(r'\(\s*(\d+)\s*\)', r' \1 ', value).strip()
                    if compact and re.fullmatch(r'\d{'+str(count)+r'}', value):
                        return [int(n) for n in value]
                    if re.fullmatch(r'\d+(?:[ ,]+\d+)*', value):
                        nums = [int(n) for n in re.findall(r'\d+', value)]
                        if len(nums) == count:
                            return nums
            return []
        main_nums = labeled_numbers(('抽せん数字','当せん番号','本数字') if is_numbers_game else ('本数字',), main_count, is_numbers_game)
        bonus_nums = [] if is_numbers_game else labeled_numbers(('ボーナス数字',), bonus_count)

        # 迷你乐透把主号码和括号内的特别号放在同一行。
        if not is_numbers_game and (not main_nums or not bonus_nums):
            for row in container.select('tr'):
                cells = [_normalize_text(c.get_text(' ', strip=True)) for c in row.find_all(['th', 'td'], recursive=False)]
                if len(cells) < 2 or not re.fullmatch(r'本数字(?:\s*\(\s*\)はボーナス数字)?', cells[0]):
                    continue
                value = ' '.join(cells[1:])
                match = re.fullmatch(r'(\d+(?:\s+\d+)*)\s*((?:\(\s*\d+\s*\)\s*)+)', value)
                if match:
                    mains = list(map(int, match[1].split()))
                    bonuses = list(map(int, re.findall(r'\d+', match[2])))
                    if len(mains) == main_count and len(bonuses) == bonus_count:
                        main_nums, bonus_nums = mains, bonuses
                        break

        if len(main_nums) == main_count and len(bonus_nums) == bonus_count:
            try:
                prize_info = _parse_prize_info(container, is_numbers_game, cfg.get("code", ""))
            except Exception:
                logging.exception("第 %s 期奖金解析失败", seq)
                prize_info = []
            draws_by_seq[seq] = {
                "draw_no": str(seq),
                "draw_seq": seq,
                "draw_date": draw_date,
                "main_numbers": main_nums,
                "bonus_numbers": [] if is_numbers_game else bonus_nums,
                "prize_info": prize_info,
            }
            if cfg["code"] in loto_config.CARRYOVER_TYPES:
                draws_by_seq[seq]["carryover_yen"] = _parse_carryover_yen(container)

    # 早期归档每行列出一期开奖，没有奖金列。
    for table in soup.select("table"):
        header = _normalize_text(table.get_text(" ", strip=True))
        if not ("回号" in header and "抽せん日" in header and any(k in header for k in ("本数字", "当せん番号", "抽せん数字"))):
            continue
        for row in table.select("tr"):
            cells = [_normalize_text(c.get_text(" ", strip=True)) for c in row.find_all(["td", "th"], recursive=False)]
            if len(cells) < 3 or not re.fullmatch(r"第\s*\d+\s*回", cells[0]):
                continue
            seq = _extract_draw_seq(cells[0])
            if seq in draws_by_seq:
                continue
            date = _normalize_date(cells[1])
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                continue
            value = " ".join(cells[2:])
            if is_numbers_game:
                if not re.fullmatch(r"\d{" + str(main_count) + r"}", value):
                    continue
                nums = list(map(int, value))
            else:
                value = re.sub(r"\(\s*(\d+)\s*\)", r" \1 ", value).strip()
                if not re.fullmatch(r"\d+(?:\s+\d+)*", value):
                    continue
                nums = list(map(int, value.split()))
                if len(nums) != main_count + bonus_count:
                    continue
            draws_by_seq[seq] = dict(draw_no=str(seq), draw_seq=seq, draw_date=date, main_numbers=nums[:main_count], bonus_numbers=nums[main_count:], prize_info=[])
    valid = []
    for draw in draws_by_seq.values():
        valid.append(loto_db.validate_draw(cfg['code'], draw))
    return sorted(valid, key=lambda x: x['draw_seq'])



def fetch_draws_from_website(
    loto_type: str,
    after_draw_seq: int = 0,
    start_from_first: bool = False,
    existing_draw_nos: set[str] | None = None,
    progress_callback=None,
) -> list[dict]:
    """
    智能抓取开奖记录：
    - start_from_first=False（默认增量模式）：从最新归档页倒序往前抓，一旦当前页包含已存/旧期号，
      停止继续往前翻页，处理已扫描页的新期号和已有记录的缺失字段。
    - start_from_first=True（全量补漏模式）：从第 1 期归档页开始扫描至最新，并为已存期号补齐缺失字段。
    """
    code = loto_type.strip().upper()
    if code == "SSQ":
        return ssq_source.fetch_draws(after_draw_seq, start_from_first, progress_callback)
    cfg = loto_db.get_loto_type_config(code)
    file_cfg = loto_config.LOTO_TYPES.get(code, {})
    existing_seqs = {_extract_draw_seq(draw_no) for draw_no in (existing_draw_nos or ())}

    source_url = (cfg.get("source_url") or file_cfg.get("source_url") or "").strip()
    url_prefix = (cfg.get("url_prefix") or file_cfg.get("url_prefix") or "/backnumber/").strip()
    encoding = (cfg.get("encoding") or file_cfg.get("encoding") or "utf-8").strip()

    if not source_url:
        raise ValueError(f"[{code}] 未配置 source_url")

    is_incremental = (not start_from_first) and (after_draw_seq > 0)
    start_seq = 1 if not is_incremental else (after_draw_seq + 1)

    if progress_callback:
        progress_callback(0, 1, "解析索引页", f"[{code}] 正在获取历史归档索引：{source_url}")

    detail_urls = _discover_detail_urls(source_url, url_prefix=url_prefix, encoding=encoding)
    if not detail_urls:
        detail_urls = [source_url]

    current_url = "https://takarakuji.rakuten.co.jp" + file_cfg["url_prefix"].rstrip("/") + "/"
    if is_incremental:
        detail_urls = [current_url] + list(reversed(detail_urls))
    else:
        detail_urls = detail_urls + [current_url]

    total_pages = len(detail_urls)
    collected = {}

    for idx, page_url in enumerate(detail_urls, start=1):
        short_name = urlparse(page_url).path.rstrip("/").split("/")[-1] or f"第{idx}页"
        if progress_callback:
            mode_tag = "增量检查" if is_incremental else "全量扫描"
            progress_callback(
                idx,
                total_pages,
                short_name,
                f"[{code}] {mode_tag} ({idx}/{total_pages})：{short_name}",
            )

        html_text = _fetch_html_with_retry(page_url, encoding=encoding)
        page_draws = _parse_rakuten_detail_html(html_text, cfg)
        if not page_draws:
            raise ValueError(f"网页无可验证开奖数据: {short_name}")

        page_seqs = []
        for item in page_draws:
            seq = int(item.get("draw_seq") or _extract_draw_seq(item["draw_no"]))
            draw_no_str = str(item["draw_no"]).strip()
            item["draw_no"] = draw_no_str
            item["draw_seq"] = seq
            page_seqs.append(seq)

            if seq in collected:
                old = collected[seq]
                if any(old[k] != item[k] for k in ("draw_date", "main_numbers", "bonus_numbers")):
                    raise ValueError(f"网页间开奖数据不一致: {seq}")
                if not old.get("prize_info"):
                    old["prize_info"] = item.get("prize_info", [])
                if old.get("carryover_yen") is None and item.get("carryover_yen") is not None:
                    old["carryover_yen"] = item["carryover_yen"]
            elif start_from_first or seq >= start_seq or seq in existing_seqs:
                collected[seq] = item

        if is_incremental and page_seqs and min(page_seqs) <= after_draw_seq:
            if progress_callback:
                progress_callback(
                    total_pages,
                    total_pages,
                    "已衔接最新期",
                    f"[{code}] 已衔接至本地最新第 {after_draw_seq} 期，停止扫描更早历史页",
                )
            break

        time.sleep(0.2)

    return sorted(collected.values(), key=lambda x: x["draw_seq"])


def _sync_loto_type(loto_type: str, start_from_first: bool = False) -> bool:
    """
    执行单彩种同步：
    - 默认 start_from_first=False：空库扫描全部归档，已有数据时增量同步并补齐已扫描页的缺失字段
    - 若传 start_from_first=True：扫描全部归档页，补齐遗漏期号和已存期号的缺失字段
    """
    code = loto_type.strip().upper()
    try:
        latest = loto_db.get_latest_draw_info(code)
        after_seq = int(latest["draw_seq"]) if latest else 0
        existing_nos = loto_db.get_existing_draw_nos(code)
        effective_first = True if latest is None else bool(start_from_first)

        mode_desc = (
            "首次建库/全量补漏（从第1期起补齐期号及缺失字段）"
            if effective_first
            else f"增量更新（从最新页检查新期号及缺失字段）"
        )
        loto_db.update_sync_progress(code, "RUNNING", 0, 1, "准备中", f"[{code}] {mode_desc}...")

        def on_progress(cur, tot, item_label, msg):
            loto_db.update_sync_progress(code, "RUNNING", cur, tot, item_label, msg)

        fetched = fetch_draws_from_website(
            code,
            after_draw_seq=after_seq,
            start_from_first=effective_first,
            existing_draw_nos=existing_nos,
            progress_callback=on_progress,
        )

        total_fetched = len(fetched)
        if total_fetched == 0:
            final_latest = loto_db.get_latest_draw_info(code)
            latest_no_str = final_latest["draw_no"] if final_latest else "无"
            loto_db.update_sync_progress(
                code,
                "SUCCESS",
                1,
                1,
                "已是最新",
                f"[{code}] 已是最新（第 {latest_no_str} 期），无需新增",
            )
            return True

        loto_db.update_sync_progress(
            code,
            "RUNNING",
            total_fetched,
            total_fetched,
            "写入去重",
            f"[{code}] 扫描到 {total_fetched} 期数据，正在去重入库...",
        )
        added_count = 0
        conflicts = []
        for draw in fetched:
            try:
                added_count += loto_db.insert_new_draws_only(code, [draw])
            except ValueError as exc:
                if not str(exc).startswith(("历史数据不一致:", "重复历史期号:")):
                    raise
                conflicts.append(str(draw['draw_no']))
                logging.warning("%s 开奖记录冲突：%s，网页日期为 %s，主号码为 %s，特别号为 %s", code, exc, draw['draw_date'], draw['main_numbers'], draw['bonus_numbers'])

        loto_db.update_sync_progress(
            code,
            "RUNNING",
            total_fetched,
            total_fetched,
            "计算指标",
            f"[{code}] 新增 {added_count} 期，正在刷新统计指标缓存...",
        )
        for win in (10, 30, 50):
            compute_loto_metrics(code, window_draws=win)

        if conflicts:
            loto_db.update_sync_progress(code, "FAILED", total_fetched, total_fetched, "部分完成", f"[{code}] 新增 {added_count} 期；跳过 {len(conflicts)} 期冲突记录，需人工核对：{', '.join(conflicts[:20])}")
            return False
        final_latest = loto_db.get_latest_draw_info(code)
        latest_no_str = final_latest["draw_no"] if final_latest else "无"
        loto_db.update_sync_progress(
            code,
            "SUCCESS",
            total_fetched,
            total_fetched,
            "完成",
            f"[{code}] 完成：新增 {added_count} 期，已检查 {total_fetched} 期的缺失字段，当前最新第 {latest_no_str} 期",
        )
        return True
    except Exception as e:
        logging.exception("同步失败：%s", code)
        loto_db.update_sync_progress(code, "FAILED", 0, 1, "错误", f"[{code}] 更新失败: {e}")
        return False


def sync_all_loto_types():
    for item in loto_db.get_all_loto_types():
        sync_loto_type(item["code"], start_from_first=False)

_SYNC_LOCKS = {code: threading.Lock() for code in loto_config.LOTO_TYPES}
def sync_loto_type(loto_type, start_from_first=False):
    code = loto_type.upper()
    lock = _SYNC_LOCKS[code]
    if not lock.acquire(blocking=False):
        return False
    try:
        return _sync_loto_type(code, start_from_first)
    finally:
        lock.release()
