#!/usr/bin/env python3
"""下载双色球开奖数据。

数据源：中国福利彩票发行管理中心（中彩网）官方开奖公告接口。
用法示例：
    python scripts/fetch_ssq.py --count 500 --before 2026-12-16
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

API_URL = "https://www.cwl.gov.cn/cwl_admin/front/cwlkj/search/kjxx/findDrawNotice"
SITE = "https://www.cwl.gov.cn"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cwl.gov.cn/ygkj/wqkjgg/ssq/",
    "Accept": "application/json, text/plain, */*",
}

LEVEL_NAMES = {
    1: "一等奖",
    2: "二等奖",
    3: "三等奖",
    4: "四等奖",
    5: "五等奖",
    6: "六等奖",
}


def fetch_raw(issue_count: int, day_end: str) -> dict:
    params = {
        "name": "ssq",
        "issueCount": str(issue_count),
        "issueStart": "",
        "issueEnd": "",
        "dayStart": "",
        "dayEnd": day_end,
    }
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = resp.read()
    data = json.loads(payload.decode("utf-8-sig"))
    if data.get("state") != 0:
        raise RuntimeError(f"接口返回异常：{data.get('message')!r}")
    return data


def to_int(value: str) -> int | str:
    value = (value or "").strip()
    return int(value) if value.isdigit() else value


def parse_records(raw: dict, before: str) -> list[dict]:
    records = []
    for item in raw.get("result") or []:
        issue = str(item["code"]).strip()
        draw_date = str(item["date"])[:10]
        if draw_date >= before:
            continue

        red = [int(n) for n in str(item["red"]).split(",") if n.strip()]
        blue = int(item["blue"])
        if len(red) != 6 or len(set(red)) != 6 or any(not 1 <= n <= 33 for n in red):
            raise ValueError(f"{issue} 红球数据不合法：{item['red']!r}")
        if not 1 <= blue <= 16:
            raise ValueError(f"{issue} 蓝球数据不合法：{item['blue']!r}")

        prizes = []
        for grade in item.get("prizegrades") or []:
            level = int(grade["type"])
            if level not in LEVEL_NAMES:
                continue
            prizes.append(
                {
                    "level": level,
                    "count": to_int(grade.get("typenum", "")),
                    "per_prize": to_int(grade.get("typemoney", "")),
                }
            )

        records.append(
            {
                "issue": issue,
                "date": draw_date,
                "weekday": str(item.get("week", "")).strip(),
                "red": red,
                "blue": blue,
                "sales": to_int(item.get("sales", "")),
                "pool": to_int(item.get("poolmoney", "")),
                "prizes": prizes,
                "details_url": SITE + str(item.get("detailsLink", "")),
            }
        )

    records.sort(key=lambda r: int(r["issue"]))
    return records


def validate(records: list[dict], expected: int, before: str) -> None:
    if len(records) != expected:
        raise ValueError(f"期望 {expected} 期，实际只取到 {len(records)} 期")
    if len({r["issue"] for r in records}) != expected:
        raise ValueError("期号存在重复")

    # 跨年期号从 0xx1 重新开始，因此只校验同年内期号连续。
    for prev, cur in zip(records, records[1:]):
        if prev["issue"][:4] == cur["issue"][:4]:
            if int(cur["issue"]) != int(prev["issue"]) + 1:
                raise ValueError(f"期号不连续：{prev['issue']} -> {cur['issue']}")
        elif int(cur["issue"][4:]) != 1:
            raise ValueError(f"跨年期号应从 001 开始：{prev['issue']} -> {cur['issue']}")

    for rec in records:
        if rec["date"] >= before:
            raise ValueError(f"{rec['issue']} 日期 {rec['date']} 不在截止日期 {before} 之前")
        if datetime.strptime(rec["date"], "%Y-%m-%d").weekday() not in (1, 3, 6):
            raise ValueError(f"{rec['issue']} 开奖日期 {rec['date']} 不是周二/周四/周日")


def write_csv(records: list[dict], path: Path) -> None:
    headers = ["期号", "开奖日期", "星期"]
    headers += [f"红球{i}" for i in range(1, 7)]
    headers += ["蓝球", "奖池奖金(元)", "当期销售额(元)"]
    for level in range(1, 7):
        name = LEVEL_NAMES[level]
        headers += [f"{name}注数", f"{name}单注奖金(元)"]
    headers.append("开奖详情链接")

    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for rec in records:
            prize_map = {p["level"]: p for p in rec["prizes"]}
            row = [rec["issue"], rec["date"], rec["weekday"]]
            row += [f"{n:02d}" for n in rec["red"]]
            row += [f"{rec['blue']:02d}", rec["pool"], rec["sales"]]
            for level in range(1, 7):
                prize = prize_map.get(level, {})
                row += [prize.get("count", ""), prize.get("per_prize", "")]
            row.append(rec["details_url"])
            writer.writerow(row)


def main() -> int:
    parser = argparse.ArgumentParser(description="下载双色球开奖数据")
    parser.add_argument("--count", type=int, default=500, help="获取期数（默认 500）")
    parser.add_argument(
        "--before",
        default=datetime.now().strftime("%Y-%m-%d"),
        help="截止日期（不含该日，格式 YYYY-MM-DD，默认今天）",
    )
    parser.add_argument("--out-dir", default="data", help="输出目录（默认 data）")
    args = parser.parse_args()

    cutoff = datetime.strptime(args.before, "%Y-%m-%d").date()
    day_end = (cutoff - timedelta(days=1)).isoformat()
    before = cutoff.isoformat()

    raw = fetch_raw(args.count, day_end)
    records = parse_records(raw, before)
    validate(records, args.count, before)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / f"ssq_raw_before_{before}.json"
    csv_path = out_dir / f"ssq_{args.count}_before_{before}.csv"
    json_path = out_dir / f"ssq_{args.count}_before_{before}.json"

    raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    write_csv(records, csv_path)
    json_path.write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"截止日期（不含）：{before}")
    print(f"期数：{len(records)}")
    print(f"最新：{records[-1]['issue']} {records[-1]['date']}")
    print(f"最早：{records[0]['issue']} {records[0]['date']}")
    print(f"原始数据：{raw_path}")
    print(f"CSV：{csv_path}")
    print(f"JSON：{json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
