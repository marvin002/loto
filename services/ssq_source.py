"""双色球公开开奖资料的读取与校验。"""

import logging
import re
from datetime import datetime

import requests
from bs4 import BeautifulSoup

import loto_db


DETAIL_URL = "https://cp.china-ssq.net/ssq/info/"
ARCHIVE_URL = "https://datachart.500star.com/ssq/history/newinc/history.php"
PRIZE_SNAPSHOT_URL = "https://raw.githubusercontent.com/terry2010/china-lottery-caipiao-data/main/data/ssq.json"


def _amount(raw):
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", raw):
        return None
    return int(raw.replace(",", ""))


def _prize(rank, winner_text, prize_text):
    winners = _amount(winner_text)
    prize = _amount(prize_text)
    return {
        "rank": rank,
        "winners": f"{winners:,}注" if winners is not None else "-",
        "prize": f"{prize:,}元" if prize is not None else "-",
    }


def _parse_archive(content):
    soup = BeautifulSoup(content, "html.parser")
    records = {}
    for row in soup.select("tbody tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if not cells or not re.fullmatch(r"[0-9]{5}", cells[0]):
            continue
        if len(cells) != 16 or not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", cells[15]):
            raise ValueError(f"双色球档案第 {cells[0]} 期的表格格式有误")
        draw_no = "20" + cells[0]
        draw = loto_db.validate_draw("SSQ", {
            "draw_no": draw_no,
            "draw_date": cells[15],
            "main_numbers": [int(n) for n in cells[1:7]],
            "bonus_numbers": [int(cells[7])],
            "prize_pool_yuan": _amount(cells[9]),
            "prize_info": [_prize("一等奖", *cells[10:12]), _prize("二等奖", *cells[12:14])],
        })
        if draw_no in records and records[draw_no] != draw:
            raise ValueError(f"双色球第 {draw_no} 期有冲突的开奖数据")
        records[draw_no] = draw
    if not records:
        raise ValueError("双色球档案未返回可验证的开奖数据")
    return sorted(records.values(), key=lambda draw: draw["draw_seq"])


def _read_prize_snapshot():
    """读取包含完整常规奖级的公开数据快照。"""
    with requests.get(PRIZE_SNAPSHOT_URL, timeout=(6, 25), allow_redirects=False) as response:
        response.raise_for_status()
        if response.is_redirect or len(response.content) > 8_000_000:
            raise ValueError("奖金档案响应格式有误")
        payload = response.json()
    if payload.get("code") != "ssq" or not isinstance(payload.get("data"), list):
        raise ValueError("奖金档案未返回双色球数据")
    return payload["data"]


def _merge_prize_snapshot(draws, snapshot):
    """补齐三至六等奖，逐期核对日期和红蓝球。"""
    by_issue = {row["issue"]: row for row in snapshot}
    ranks = {3: "三等奖", 4: "四等奖", 5: "五等奖", 6: "六等奖"}
    for draw in draws:
        row = by_issue.get(draw["draw_no"])
        if not row:
            continue
        if (row["date"] != draw["draw_date"] or sorted(map(int, row["front"])) != draw["main_numbers"]
                or list(map(int, row["back"])) != draw["bonus_numbers"]):
            logging.warning("双色球第 %s 期奖金档案与开奖号码不符，跳过该期奖金补录", draw["draw_no"])
            continue
        existing = {prize["rank"] for prize in draw["prize_info"]}
        for source in row.get("prizes", []):
            rank = ranks.get(source["level"])
            if rank and rank not in existing:
                prize = _prize(rank, str(source.get("count")), str(source.get("money")))
                if prize["winners"] != "-" or prize["prize"] != "-":
                    draw["prize_info"].append(prize)
                    existing.add(rank)


def _download_archive(start, end_year):
    for attempt in range(3):
        try:
            with requests.get(
                ARCHIVE_URL, params={"start": start, "end": f"{end_year % 100:02}999"},
                timeout=(6, 15), allow_redirects=False,
            ) as response:
                response.raise_for_status()
                if response.is_redirect or len(response.content) > 8_000_000:
                    raise ValueError("双色球档案响应格式有误")
                return _parse_archive(response.content)
        except requests.RequestException:
            if attempt == 2:
                raise


def _merge_prize_detail(draw):
    with requests.get(DETAIL_URL + draw["draw_no"], timeout=(5, 8), allow_redirects=False) as response:
        response.raise_for_status()
        if response.is_redirect or len(response.content) > 1_000_000:
            raise ValueError("双色球开奖详情响应格式有误")
        page = BeautifulSoup(response.content, "html.parser")
    issue = page.select_one(".kj-information .issue-num")
    day = page.select_one(".kj-information .kj-data")
    red = [int(ball.get_text(strip=True)) for ball in page.select(".kj-information .kj-ball em:not(.ball-blue)")]
    blue = [int(ball.get_text(strip=True)) for ball in page.select(".kj-information .kj-ball .ball-blue")]
    if (issue is None or day is None or draw["draw_no"] not in issue.get_text()
            or draw["draw_date"] not in day.get_text() or sorted(red) != draw["main_numbers"]
            or blue != draw["bonus_numbers"]):
        raise ValueError("双色球详情与档案的开奖日期或号码不一致")
    known = {prize["rank"] for prize in draw["prize_info"]}
    for row in page.select("table tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td", recursive=False)]
        if len(cells) != 4 or cells[0] not in {"三等奖", "四等奖", "五等奖", "六等奖", "福运奖"}:
            continue
        if cells[0] not in known:
            prize = _prize(cells[0], cells[2], cells[3])
            if prize["winners"] != "-" or prize["prize"] != "-":
                draw["prize_info"].append(prize)
                known.add(cells[0])


def fetch_draws(after_draw_seq, full, progress_callback=None):
    """读取全期档案，或检查本地最新一期及之后的期次。"""
    year = datetime.now().year
    start = "03001" if full or not after_draw_seq else str(after_draw_seq)[2:]
    if progress_callback:
        progress_callback(0, 1, "读取双色球档案", "正在下载双色球历史开奖")
    if full or not after_draw_seq:
        # 分段下载全年档案，避免单个全量响应过大而中断。
        draws = []
        for first_year in range(2003, year + 1, 4):
            if progress_callback:
                progress_callback(first_year - 2003, year - 2002, "读取双色球档案", f"正在读取 {first_year} 年起的开奖")
            draws.extend(_download_archive(f"{first_year % 100:02}001", min(first_year + 3, year)))
    else:
        draws = _download_archive(start, year)
    if full and draws[0]["draw_seq"] != 2003001:
        raise ValueError("双色球全量档案未覆盖首期")
    if after_draw_seq and not full and draws[0]["draw_seq"] != after_draw_seq:
        raise ValueError("双色球增量档案未与本地最新期衔接")
    for a, b in zip(draws, draws[1:]):
        prev, curr = a["draw_seq"], b["draw_seq"]
        same_year = prev // 1000 == curr // 1000 and curr == prev + 1
        year_boundary = curr // 1000 == prev // 1000 + 1 and curr % 1000 == 1
        if not (same_year or year_boundary) or a["draw_date"] >= b["draw_date"]:
            raise ValueError(f"双色球档案在第 {prev} 期与第 {curr} 期之间缺期或日期异常")
    if full:
        try:
            _merge_prize_snapshot(draws, _read_prize_snapshot())
        except (requests.RequestException, ValueError, KeyError) as exc:
            logging.warning("双色球补充奖金档案暂不可用：%s", exc)
    for draw in reversed(draws[-12:] if full else draws[-8:]):
        if len(draw["prize_info"]) >= 6:
            continue
        try:
            _merge_prize_detail(draw)
        except (requests.RequestException, ValueError) as exc:
            logging.warning("双色球第 %s 期奖金详情暂不可用：%s", draw["draw_no"], exc)
            break
    if progress_callback:
        progress_callback(1, 1, "双色球档案已核对", f"已核对 {len(draws)} 期开奖")
    return draws
