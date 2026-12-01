#!/usr/bin/env python3
"""AI 自动排程系统

流程：飞书「任务收集」→ 代码排固定作息 → AI 把任务排进空档 → 代码校验
      → 写回飞书「生活安排」→ 同步到苹果日历（iCloud CalDAV）

分工原则：确定的事交给代码（作息、校验、回写），需要权衡的事交给 AI（任务排进空档）。
用法：python scheduler.py [--dry-run] [--no-ai] [--no-apple]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()
TZ = ZoneInfo("Asia/Shanghai")

# ============ 可调规则（想改规则，改这里） ============
MIN_BLOCK, MAX_BLOCK, BREAK = 30, 90, 10  # 任务块最短/最长分钟数、块间休息分钟数
WEEKDAY_CAP, WEEKEND_CAP = 2.5, 5.0       # 每天专注上限（小时）
AUTO_TAG = "[auto]"                        # 系统生成的行都会在「备注」里带这个标记
PRIORITY = {"高": 0, "中": 1, "低": 2}
VALID_TYPES = {"睡眠", "用餐", "运动", "实习", "面试", "笔试", "法语", "毕业论文", "秋招投递", "其他"}


def env(name, default=None, required=False):
    v = os.getenv(name) or default
    if required and not v:
        sys.exit(f"缺少环境变量：{name}（检查 .env 或 GitHub Secrets）")
    return v


# ============ 小工具 ============
def txt(v) -> str:
    """飞书文本字段读出来可能是 [{'text':..}] 这种片段列表，统一转成字符串"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return "".join(txt(x) for x in v)
    if isinstance(v, dict):
        return v.get("text") or ""
    return str(v)


def link_ids(v) -> list[str]:
    """关联字段在不同版本里格式不同，这里都兼容"""
    if isinstance(v, dict):
        return list(v.get("link_record_ids", []))
    out: list[str] = []
    if isinstance(v, list):
        for x in v:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                out += x.get("record_ids") or ([x["record_id"]] if "record_id" in x else [])
    return out


def to_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def from_ms(v) -> datetime:
    return datetime.fromtimestamp(int(v) / 1000, TZ)


def hm(s: str) -> time:
    return datetime.strptime(s, "%H:%M").time()


def at(d: date, t) -> datetime:
    return datetime.combine(d, hm(t) if isinstance(t, str) else t, tzinfo=TZ)


def ceil15(dt: datetime) -> datetime:
    base = dt.replace(minute=0, second=0, microsecond=0)
    mins = dt.minute + (1 if dt.second or dt.microsecond else 0)
    return base + timedelta(minutes=((mins + 14) // 15) * 15)


def fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def parse_dt(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def cap_for(d: date) -> float:
    if d.weekday() < 5:
        return float(env("WEEKDAY_CAP", str(WEEKDAY_CAP) if has_internship() else "5"))
    return float(env("WEEKEND_CAP", str(WEEKEND_CAP)))


# ============ 飞书多维表格 ============
class Feishu:
    BASE = "https://open.feishu.cn/open-apis"

    def __init__(self):
        r = requests.post(
            f"{self.BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": env("FEISHU_APP_ID", required=True),
                  "app_secret": env("FEISHU_APP_SECRET", required=True)},
            timeout=30,
        )
        d = r.json()
        if d.get("code") != 0:
            sys.exit(f"获取飞书 token 失败：{d.get('code')} {d.get('msg')}")
        self.headers = {"Authorization": "Bearer " + d["tenant_access_token"]}
        self.app = env("BITABLE_APP_TOKEN", required=True)

    def _call(self, method, path, **kw):
        url = f"{self.BASE}/bitable/v1/apps/{self.app}/tables/{path}"
        r = requests.request(method, url, headers=self.headers, timeout=30, **kw)
        d = r.json()
        if d.get("code") != 0:
            raise RuntimeError(f"飞书接口错误 {d.get('code')}：{d.get('msg')}（{path}）")
        return d.get("data", {})

    def list(self, table):
        items, token = [], None
        while True:
            params = {"page_size": 100}
            if token:
                params["page_token"] = token
            d = self._call("GET", f"{table}/records", params=params)
            items += d.get("items") or []
            if not d.get("has_more"):
                return items
            token = d["page_token"]

    def create_many(self, table, rows):
        for i in range(0, len(rows), 400):
            chunk = [{"fields": f} for f in rows[i:i + 400]]
            self._call("POST", f"{table}/records/batch_create", json={"records": chunk})

    def update(self, table, record_id, fields):
        self._call("PUT", f"{table}/records/{record_id}", json={"fields": fields})

    def delete_many(self, table, ids):
        for i in range(0, len(ids), 400):
            self._call("POST", f"{table}/records/batch_delete", json={"records": ids[i:i + 400]})


def parse_tasks(items):
    tasks = []
    for it in items:
        f = it["fields"]
        name = txt(f.get("任务")).strip()
        if not name:
            continue
        tasks.append({
            "id": it["record_id"],
            "name": name,
            "section": txt(f.get("板块")),
            "status": txt(f.get("状态")) or "未开始",
            "deadline": from_ms(f["截止日期"]) if f.get("截止日期") else None,
            "hours": float(f["预计时长"]) if f.get("预计时长") is not None else 1.0,
            "fixed_start": from_ms(f["固定开始"]) if f.get("固定开始") else None,
            "fixed_end": from_ms(f["固定结束"]) if f.get("固定结束") else None,
            "priority": txt(f.get("优先级")) or "中",
            "scheduled": bool(f.get("已排入")),
        })
    return tasks


def parse_sched(items):
    rows = []
    for it in items:
        f = it["fields"]
        if not f.get("开始时间") or not f.get("结束时间"):
            continue
        rows.append({
            "id": it["record_id"],
            "title": txt(f.get("事项")),
            "start": from_ms(f["开始时间"]),
            "end": from_ms(f["结束时间"]),
            "type": txt(f.get("类型")),
            "task_ids": link_ids(f.get("来源任务")),
            "done": bool(f.get("完成")),
            "note": txt(f.get("备注")),
        })
    return rows


# ============ 法语教材：自动维护「法语 Lesson N」任务 ============
FRENCH_PREFIX = "法语 Lesson "


def lesson_no(t):
    m = re.fullmatch(re.escape(FRENCH_PREFIX) + r"(\d+)", t["name"].strip())
    return int(m.group(1)) if m else None


# Python《Python 编程：从入门到实践》(第 3 版) 章节与预计学习时长（小时，按零基础、每个例子亲手敲、做完习题估算）
PYTHON_RE = re.compile(r"Python 第(\d+)章")
PYTHON_CHAPTERS = {
    1: ("起步", 3), 2: ("变量和简单数据类型", 4), 3: ("列表简介", 4), 4: ("操作列表", 5),
    5: ("if 语句", 4), 6: ("字典", 5), 7: ("用户输入和 while 循环", 4), 8: ("函数", 6),
    9: ("类", 7), 10: ("文件和异常", 6), 11: ("测试代码", 5),
    12: ("武装飞船", 8), 13: ("外星人", 8), 14: ("记分", 8),
    15: ("生成数据", 5), 16: ("下载数据", 6), 17: ("使用 API", 5),
    18: ("Django 入门", 8), 19: ("用户账户", 8), 20: ("设置样式并部署", 8),
}


def py_no(t):
    m = PYTHON_RE.match(t["name"].strip())
    return int(m.group(1)) if m else None


def python_on() -> bool:
    return env("PYTHON_ENABLED", "false").lower() in ("true", "1", "yes", "on")


def python_plan() -> list[int]:
    out: list[int] = []
    for part in env("PYTHON_PLAN", "1-11,15-17").split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return [n for n in out if n in PYTHON_CHAPTERS]


def series_key(t):
    if lesson_no(t):
        return "french"
    if py_no(t):
        return "python"
    return None


def series_cap_hours(key) -> float:
    """每类学习每天的时长上限（小时）。法语上限包含 Duolingo 打卡的时间。"""
    if key == "french":
        cap = float(env("FRENCH_DAILY_CAP", "2"))
        if env("DUOLINGO_TIME"):
            cap -= int(env("DUOLINGO_MINUTES", "15")) / 60
        return max(0.0, cap)
    return float(env("PYTHON_DAILY_CAP", "1.5"))


def series_left(t, day, used) -> float:
    k = series_key(t)
    return 99.0 if not k else series_cap_hours(k) - used.get((k, day), 0)


def series_rank(t):
    """没有截止日、优先级相同时的先后：普通任务 → 法语 → Python，系列内按编号"""
    if lesson_no(t):
        return (1, lesson_no(t))
    if py_no(t):
        return (2, py_no(t))
    return (0, 0)


def ensure_python(fs, table, tasks, dry_run):
    """同法语：在「任务收集」里保持几个未完成的 Python 章节任务，按计划顺序生成"""
    if not python_on():
        return tasks
    ahead = int(env("PYTHON_AHEAD", "2"))
    have = {py_no(t) for t in tasks if py_no(t)}
    open_n = sum(1 for t in tasks if py_no(t) and t["status"] != "已完成")
    new = []
    for n in python_plan():
        if open_n >= ahead:
            break
        if n not in have:
            new.append(n)
            open_n += 1
    if not new:
        return tasks
    name = lambda n: f"Python 第{n}章：{PYTHON_CHAPTERS[n][0]}"
    print(f"· Python 学习：新增任务 第{new[0]}–{new[-1]}章" + ("（dry-run，仅预览）" if dry_run else ""))
    if dry_run:
        return tasks + [{"id": f"dry-py{n}", "name": name(n), "section": "技术学习", "status": "未开始",
                         "deadline": None, "hours": float(PYTHON_CHAPTERS[n][1]), "priority": "中",
                         "scheduled": False, "fixed_start": None, "fixed_end": None} for n in new]
    fs.create_many(table, [{"任务": name(n), "板块": "技术学习", "状态": "未开始",
                            "预计时长": float(PYTHON_CHAPTERS[n][1]), "优先级": "中", "已排入": False,
                            "备注": f"{AUTO_TAG} Python 教材"} for n in new])
    return parse_tasks(fs.list(table))


def python_report(tasks, ok, by_id, days):
    if not python_on():
        return
    plan = python_plan()
    status = {py_no(t): t["status"] for t in tasks if py_no(t)}
    left = [n for n in plan if status.get(n) != "已完成"]
    hrs = sum(PYTHON_CHAPTERS[n][1] for n in left)
    got = sum((e - s).total_seconds() for s, e, tid in ok if tid in by_id and py_no(by_id[tid])) / 3600
    print(f"🐍 Python 学习：计划 {len(plan)} 章，还剩 {len(left)} 章（约 {hrs} 小时）；"
          f"未来 {days} 天排了 {got:.1f} 小时（平均每天 {got / days:.1f}）。")


def ensure_french(fs, table, tasks, dry_run):
    """保证「任务收集」里始终有 FRENCH_AHEAD 个未完成的法语课任务（按课号顺延生成）。
    这样法语课和其他任务走同一套排程、同一套打勾回写，不需要另建进度表。"""
    start = env("FRENCH_START_LESSON")
    if not start:
        return tasks
    total = int(env("FRENCH_TOTAL_LESSONS", "100"))
    ahead = int(env("FRENCH_AHEAD", "4"))
    hrs = float(env("FRENCH_HOURS_PER_LESSON", "3"))
    nums = [lesson_no(t) for t in tasks if lesson_no(t)]
    last = max(nums) if nums else int(start) - 1
    open_n = sum(1 for t in tasks if lesson_no(t) and t["status"] != "已完成")
    new = []
    while open_n < ahead and last < total:
        last += 1
        open_n += 1
        new.append(last)
    if not new:
        return tasks
    print(f"· 法语教材：新增任务 Lesson {new[0]}–{new[-1]}" + ("（dry-run，仅预览）" if dry_run else ""))
    if dry_run:
        return tasks + [{"id": f"dry-{n}", "name": f"{FRENCH_PREFIX}{n}", "section": "法语", "status": "未开始",
                         "deadline": None, "hours": hrs, "priority": "中", "scheduled": False,
                         "fixed_start": None, "fixed_end": None} for n in new]
    fs.create_many(table, [{"任务": f"{FRENCH_PREFIX}{n}", "板块": "法语", "状态": "未开始", "预计时长": hrs,
                            "优先级": "中", "已排入": False, "备注": f"{AUTO_TAG} 法语教材"} for n in new])
    return parse_tasks(fs.list(table))


def french_report(tasks, ok, by_id, today, days):
    if not env("FRENCH_START_LESSON"):
        return
    total = int(env("FRENCH_TOTAL_LESSONS", "100"))
    hrs = float(env("FRENCH_HOURS_PER_LESSON", "3"))
    done = [lesson_no(t) for t in tasks if lesson_no(t) and t["status"] == "已完成"]
    done_n = max(done) if done else int(env("FRENCH_START_LESSON")) - 1
    remaining = total - done_n
    target = date.fromisoformat(env("FRENCH_TARGET_DATE", "2027-02-28"))
    left = max(1, (target - today).days)
    need = remaining * hrs / left
    got = sum((e - s).total_seconds() for s, e, tid in ok
              if tid in by_id and lesson_no(by_id[tid])) / 3600
    print(f"\n📘 法语进度：已学到 Lesson {done_n}，还剩 {remaining} 课（约 {remaining * hrs:.0f} 小时）。"
          f"距 {target} 还有 {left} 天，需平均每天 {need:.1f} 小时；未来 {days} 天实际排了 {got:.1f} 小时（平均每天 {got / days:.1f}）。")
    if got / days < need * 0.8:
        print("   ⚠️ 按当前排程进度会落后于目标，可调高每日上限、减少其他任务，或把目标日期往后放。")


# ============ 固定作息（全部由代码决定，不交给 AI） ============
def plan_start() -> date:
    return date.fromisoformat(env("SLEEP_PLAN_START", "2026-11-23"))


def bedtime(d: date) -> time:
    """作息渐进：每 2 天提前 15 分钟，直到 21:00"""
    steps = max(0, (d - plan_start()).days) // 2
    init = datetime.strptime(env("BEDTIME_INITIAL", "22:30"), "%H:%M")
    target = datetime.strptime("21:00", "%H:%M")
    return max(target, init - timedelta(minutes=15 * steps)).time()


def has_internship() -> bool:
    return env("HAS_INTERNSHIP", "true").lower() not in ("false", "0", "no", "off")


def fixed_blocks(d: date):
    """返回 (事项, 类型, 开始, 结束) 列表"""
    bt = at(d, bedtime(d))
    out = [("睡眠", "睡眠", bt, bt + timedelta(hours=8)),
           ("洗漱放松", "其他", bt - timedelta(hours=1), bt)]
    if d.weekday() < 5 and has_internship():
        out += [("通勤", "其他", at(d, "09:30"), at(d, "10:30")),
                ("实习", "实习", at(d, "10:30"), at(d, "18:00")),
                ("晚餐", "用餐", at(d, "18:00"), at(d, "19:00")),
                ("通勤", "其他", at(d, "19:00"), at(d, "19:40"))]
    else:
        out += [("午餐", "用餐", at(d, "12:00"), at(d, "13:00")),
                ("晚餐", "用餐", at(d, "18:00"), at(d, "19:00"))]
    if env("DUOLINGO_TIME"):  # 每天 Duolingo 打卡
        ds = at(d, env("DUOLINGO_TIME"))
        out.append(("Duolingo 打卡", "法语", ds, ds + timedelta(minutes=int(env("DUOLINGO_MINUTES", "15")))))
    if (d - plan_start()).days % 3 == 0:  # 跑步每 3 天一次，只在早上
        out.append(("跑步", "运动", at(d, "07:00"), at(d, "07:45")))
    return out


def free_slots(d: date, busy, now: datetime):
    """某天的专注窗口 减去 所有占用，得到空档"""
    start = hm(env("WEEKDAY_FOCUS_START", "19:40") if d.weekday() < 5 and has_internship()
               else env("WEEKEND_FOCUS_START", "09:00"))
    ws = max(at(d, start), ceil15(now))
    we = at(d, bedtime(d)) - timedelta(hours=1)  # 睡前 1 小时不排任务
    cur, slots = ws, []
    for s, e in sorted(b for b in busy if b[1] > ws and b[0] < we):
        if s > cur:
            slots.append((cur, min(s, we)))
        cur = max(cur, e)
    if cur < we:
        slots.append((cur, we))
    return [(a, b) for a, b in slots if b - a >= timedelta(minutes=MIN_BLOCK)]


# ============ 排程：AI + 代码校验 + 兜底 ============
SYSTEM_PROMPT = """你是日程排程助手。把任务排进给定的空闲时段，只输出 JSON，不要任何解释或 Markdown。
规则：
1. overdue 为 true 的任务（已过截止）最先排；其余按截止日由近到远、优先级高到低（高>中>低）依次安排；截止日为 null 且不过期的最后排。
2. 每个任务块 45-60 分钟，最长 90 分钟；一个任务可以拆成多个块，总时长不超过它的 remaining_hours。
3. 每个任务块必须完全落在某个 free_slots 内；任务块之间不能重叠；同一时段内连续两块之间留 10 分钟休息。
4. 任务块必须在任务截止时间之前结束。
5. 每天的任务总时长不得超过 daily_cap_hours 中该日期的数值。
6. 排不下的任务，把任务名和原因写进 warnings，不要硬塞，不要压缩睡眠。
7. task_id 必须原样使用输入里的 id，不得编造。
8. 名为「法语 Lesson N」的任务必须按 N 从小到大的顺序学，编号小的先排完再排大的；它们没有截止日，排在有截止日的任务之后、用剩余空档填充。
9. 名为「法语 Lesson N」的任务，每天合计不得超过 series_daily_cap_hours 里的法语上限；名为「Python 第N章…」的任务按章节号从小到大学，每天合计不得超过 Python 上限；它们同样没有截止日，用剩余空档填充。
输出格式：{"blocks":[{"task_id":"...","start":"YYYY-MM-DD HH:MM","end":"YYYY-MM-DD HH:MM"}],"warnings":["..."]}"""


def sort_key(t):
    far = datetime(2999, 1, 1, tzinfo=TZ)
    # 已过期的任务排最前（尽快补上），其余按截止日、优先级
    return (0 if t.get("overdue") else 1, t["deadline"] or far, PRIORITY.get(t["priority"], 1), series_rank(t))


def ask_ai(tasks, slots, now):
    payload = {
        "now": fmt(now),
        "tasks": [{"id": t["id"], "name": t["name"], "section": t["section"],
                   "deadline": fmt(t["deadline"]) if t["deadline"] else None,
                   "priority": t["priority"], "overdue": bool(t.get("overdue")), "remaining_hours": round(t["remaining"], 2)}
                  for t in sorted(tasks, key=sort_key)],
        "free_slots": [{"start": fmt(a), "end": fmt(b)} for a, b in slots],
        "daily_cap_hours": {str(d): cap_for(d) for d in sorted({a.date() for a, _ in slots})},
        "series_daily_cap_hours": {"法语 Lesson N": series_cap_hours("french"),
                                   "Python 第N章": series_cap_hours("python")},
    }
    url = env("AI_BASE_URL", required=True).rstrip("/") + "/chat/completions"
    r = requests.post(
        url,
        headers={"Authorization": "Bearer " + env("AI_API_KEY", required=True)},
        json={"model": env("AI_MODEL", required=True), "temperature": 0.2,
              "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                           {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]},
        timeout=int(env("AI_TIMEOUT", "120")),
    )
    r.raise_for_status()
    content = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)  # 容忍模型多输出了 ```json 之类
    if not m:
        raise ValueError("AI 没有返回 JSON：" + content[:200])
    return json.loads(m.group(0))


def validate(raw_blocks, tasks, slots):
    """AI 说的不算数，代码逐块检查，不合格的丢弃并记录原因"""
    by_id = {t["id"]: t for t in tasks}
    parsed, ok, bad = [], [], []
    for b in raw_blocks:
        try:
            parsed.append((parse_dt(b["start"]), parse_dt(b["end"]), b["task_id"]))
        except Exception:
            bad.append((b, "格式错误"))
    used_task, used_day, used_ser = {}, {}, {}
    for s, e, tid in sorted(parsed):
        mins = (e - s).total_seconds() / 60
        t = by_id.get(tid)
        reason = None
        if not t:
            reason = "任务不存在"
        elif not (MIN_BLOCK <= mins <= MAX_BLOCK):
            reason = f"时长 {mins:.0f} 分钟超出范围"
        elif not any(a <= s and e <= b2 for a, b2 in slots):
            reason = "不在空闲时段内"
        elif any(s < o[1] and o[0] < e for o in ok):
            reason = "与其他任务块重叠"
        elif t["deadline"] and e > t["deadline"]:
            reason = "超过截止时间"
        elif used_task.get(tid, 0) >= t["remaining"] - 0.01 or used_task.get(tid, 0) + mins / 60 > t["remaining"] + 0.5:
            reason = "超过任务预计时长"
        elif used_day.get(s.date(), 0) + mins / 60 > cap_for(s.date()) + 0.01:
            reason = "超过当日专注上限"
        elif t and series_key(t) and used_ser.get((series_key(t), s.date()), 0) + mins / 60 > series_cap_hours(series_key(t)) + 0.01:
            reason = "超过该类学习的每日上限"
        if reason:
            bad.append(({"task_id": tid, "start": fmt(s), "end": fmt(e)}, reason))
            continue
        ok.append((s, e, tid))
        used_task[tid] = used_task.get(tid, 0) + mins / 60
        used_day[s.date()] = used_day.get(s.date(), 0) + mins / 60
        if series_key(t):
            k = (series_key(t), s.date())
            used_ser[k] = used_ser.get(k, 0) + mins / 60
    return ok, bad


def greedy(tasks, slots):
    """不用 AI（或 AI 失败）时的兜底：按截止日+优先级顺序依次填空档"""
    order = sorted(tasks, key=sort_key)
    rem = {t["id"]: t["remaining"] for t in tasks}
    used_day, used_ser, out = {}, {}, []
    for a, b in slots:
        cur = a
        while True:
            day_left = cap_for(a.date()) - used_day.get(a.date(), 0)
            placed = False
            for t in order:
                if rem[t["id"]] <= 0.01:
                    continue
                mins = min(60, max(rem[t["id"]] * 60, MIN_BLOCK),
                           (b - cur).total_seconds() / 60, day_left * 60,
                           series_left(t, a.date(), used_ser) * 60)
                end = cur + timedelta(minutes=mins)
                if mins < MIN_BLOCK or (t["deadline"] and end > t["deadline"]):
                    continue
                out.append({"task_id": t["id"], "start": fmt(cur), "end": fmt(end)})
                rem[t["id"]] -= mins / 60
                used_day[a.date()] = used_day.get(a.date(), 0) + mins / 60
                if series_key(t):
                    k = (series_key(t), a.date())
                    used_ser[k] = used_ser.get(k, 0) + mins / 60
                cur = end + timedelta(minutes=BREAK)
                placed = True
                break
            if not placed:
                break
    return out


# ============ 苹果日历（iCloud CalDAV） ============
def esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def make_ics(r) -> str:
    z = lambda dt: dt.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ai-life-scheduler//CN",
             "BEGIN:VEVENT", f"UID:ails-{r['id']}@ai-life-scheduler",
             f"DTSTAMP:{z(datetime.now(TZ))}", f"DTSTART:{z(r['start'])}", f"DTEND:{z(r['end'])}",
             f"SUMMARY:{esc(r['title'])}", f"DESCRIPTION:{esc(r['type'])}"]
    if r["task_ids"] or r["type"] in ("面试", "笔试"):
        lines += ["BEGIN:VALARM", "TRIGGER:-PT10M", "ACTION:DISPLAY",
                  f"DESCRIPTION:{esc(r['title'])}", "END:VALARM"]
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def sync_apple(rows, w_start: datetime, w_end: datetime):
    apple_id, pw = env("APPLE_ID"), env("APPLE_APP_PASSWORD")
    if not (apple_id and pw):
        print("· 未配置苹果日历，跳过同步")
        return
    import caldav

    client = caldav.DAVClient(url="https://caldav.icloud.com/", username=apple_id, password=pw)
    try:
        calendars = client.principal().calendars()
    except Exception as ex:
        sys.exit(f"连接 iCloud 失败：{type(ex).__name__}: {ex}\n"
                 "常见原因：APPLE_ID 不是邮箱/手机号登录名；用了登录密码而不是「App 专用密码」；"
                 "密码复制时带了空格；网络（VPN）问题。")
    cal_name = env("APPLE_CALENDAR_NAME", "AI排程").strip()
    names = [str(c.name) for c in calendars]
    cal = next((c for c in calendars if str(c.name).strip() == cal_name), None)
    if cal is None:
        sys.exit(f"iCloud 里找不到名为「{cal_name}」的日历。账号下实际有这些日历：{names}\n"
                 "请把 APPLE_CALENDAR_NAME 改成其中一个的完整名字，或在「日历」App 的 iCloud 分组下新建。")
    skip = set(env("APPLE_SKIP_TYPES", "睡眠").split(","))
    # 先清掉窗口内由本系统创建的旧事件（UID 以 ails- 开头），再整体重写，保证和飞书一致
    for ev in cal.search(start=w_start, end=w_end, event=True):
        if "UID:ails-" in str(ev.data):
            ev.delete()
    n = 0
    for r in rows:
        if r["type"] in skip or not (w_start <= r["start"] < w_end):
            continue
        cal.save_event(make_ics(r))
        n += 1
    print(f"✓ 已同步 {n} 个事件到苹果日历「{cal_name}」")


# ============ 主流程 ============
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不写飞书、不同步日历")
    ap.add_argument("--no-ai", action="store_true", help="不调用大模型，用内置规则排")
    ap.add_argument("--no-apple", action="store_true", help="不同步苹果日历")
    args = ap.parse_args()

    now = datetime.now(TZ)
    days = int(env("DAYS_AHEAD", "7"))
    T, S = env("TASK_TABLE_ID", required=True), env("SCHEDULE_TABLE_ID", required=True)
    fs = Feishu()

    task_items, sched_items = fs.list(T), fs.list(S)
    tasks, sched = parse_tasks(task_items), parse_sched(sched_items)
    tasks = ensure_french(fs, T, tasks, args.dry_run)
    tasks = ensure_python(fs, T, tasks, args.dry_run)

    # 1) 打勾回写：已完成的块累计时长 → 更新任务状态
    done_h: dict[str, float] = {}
    for r in sched:
        if r["done"]:
            for tid in r["task_ids"]:
                done_h[tid] = done_h.get(tid, 0) + (r["end"] - r["start"]).total_seconds() / 3600
    for t in tasks:
        h = done_h.get(t["id"], 0)
        new = t["status"]
        has_fixed = bool(t["fixed_start"] and t["fixed_end"])
        if has_fixed and t["fixed_end"] < now:
            new = "已完成"  # 笔试/面试本身已经结束
        elif not has_fixed and h >= t["hours"] * 0.95:
            new = "已完成"
        elif h > 0 and t["status"] == "未开始":
            new = "进行中"
        if new != t["status"]:
            print(f"· 回写任务状态：{t['name']} → {new}")
            if not args.dry_run:
                fs.update(T, t["id"], {"状态": new})
            t["status"] = new
        t["remaining"] = max(0.0, t["hours"] - h)
        # 有固定时间的事项（笔试/面试），准备工作必须在它开始之前完成
        if t["fixed_start"] and (t["deadline"] is None or t["fixed_start"] < t["deadline"]):
            t["deadline"] = t["fixed_start"]
        # 截止时间已过但还没完成：不再受截止限制，尽快排，并提醒
        t["overdue"] = bool(t["deadline"] and t["deadline"] < now)
        if t["overdue"] and t["status"] != "已完成" and t["remaining"] > 0.01:
            print(f"! 「{t['name']}」截止时间已过（{fmt(t['deadline'])}），将尽快补排；如已不需要，请在飞书标为已完成")
            t["deadline"] = None

    # 2) 没打勾就顺延：清掉所有未完成的系统生成行，稍后重排
    to_delete = [it["record_id"] for it in sched_items
                 if AUTO_TAG in txt(it["fields"].get("备注")) and not it["fields"].get("完成")]
    kept = [r for r in sched if not (AUTO_TAG in r["note"] and not r["done"])]
    print(f"· 清理旧的自动排程 {len(to_delete)} 条")
    if to_delete and not args.dry_run:
        fs.delete_many(S, to_delete)

    # 3) 固定作息 + 已有的手动事项（面试/笔试等）= 占用时间
    today = now.date()
    fixed, busy = [], [(r["start"], r["end"]) for r in kept if r["end"] > now]
    for i in range(days):
        for title, typ, s, e in fixed_blocks(today + timedelta(days=i)):
            if e > now:
                fixed.append((title, typ, s, e))
                busy.append((s, e))

    # 3.5) 任务里填了「固定开始/固定结束」的，直接作为固定事项写进日程，并占用时间
    for t in tasks:
        if (t["fixed_start"] and t["fixed_end"] and t["status"] != "已完成"
                and t["fixed_end"] > now and t["fixed_start"] < now + timedelta(days=days + 1)):
            typ = t["section"] if t["section"] in VALID_TYPES else "其他"
            fixed.append((t["name"], typ, t["fixed_start"], t["fixed_end"]))
            busy.append((t["fixed_start"], t["fixed_end"]))

    # 4) 找空档，排任务
    slots = []
    for i in range(days):
        slots += free_slots(today + timedelta(days=i), busy, now)
    todo = [t for t in tasks if t["status"] != "已完成" and t["remaining"] > 0.01]
    warnings: list[str] = []
    raw: list[dict] = []
    if todo and slots:
        if args.no_ai:
            raw = greedy(todo, slots)
        else:
            try:
                print(f"· 正在请求大模型（{env('AI_MODEL')}），{len(todo)} 个任务、{len(slots)} 个空档，最长等待 {env('AI_TIMEOUT', '120')} 秒…", flush=True)
                res = ask_ai(todo, slots, now)
                raw, warnings = res.get("blocks", []), res.get("warnings", [])
            except Exception as ex:
                print(f"! AI 调用失败（{ex}），改用内置规则兜底")
                raw = greedy(todo, slots)
    ok, bad = validate(raw, todo, slots)
    if bad and not args.no_ai:
        print(f"! 有 {len(bad)} 个 AI 排的块没通过校验，已丢弃：")
        for b, why in bad:
            print("   -", b, why)
    placed_ids = {tid for _, _, tid in ok}
    for t in todo:
        if t["id"] not in placed_ids:
            warnings.append(f"「{t['name']}」没排进未来 {days} 天（空档不足或截止过近）")
        else:
            got = sum((e - s).total_seconds() for s, e, tid in ok if tid == t["id"]) / 3600
            if got < t["remaining"] - 0.5:
                warnings.append(f"「{t['name']}」只排了 {got:.1f}/{t['remaining']:.1f} 小时")

    # 5) 写入飞书
    by_id = {t["id"]: t for t in tasks}
    rows = []
    for title, typ, s, e in fixed:
        rows.append({"事项": title, "开始时间": to_ms(s), "结束时间": to_ms(e),
                     "类型": typ, "完成": False, "备注": f"{AUTO_TAG} 固定作息"})
    for s, e, tid in ok:
        t = by_id[tid]
        rows.append({"事项": ("准备：" if t["fixed_start"] else "") + t["name"],
                     "开始时间": to_ms(s), "结束时间": to_ms(e),
                     "类型": t["section"] if t["section"] in VALID_TYPES else "其他",
                     "来源任务": [tid], "完成": False, "备注": f"{AUTO_TAG} AI 排程"})

    print("\n=== 未来任务安排 ===")
    for s, e, tid in ok:
        print(f"{fmt(s)} → {e.strftime('%H:%M')}  {by_id[tid]['name']}")
    for w in warnings:
        print("⚠️ ", w)
    french_report(tasks, ok, by_id, today, days)
    python_report(tasks, ok, by_id, days)

    if args.dry_run:
        print("\n（dry-run：未写入飞书，未同步日历）")
        return
    fs.create_many(S, rows)
    for t in tasks:
        flag = t["id"] in placed_ids
        if flag != t["scheduled"]:
            fs.update(T, t["id"], {"已排入": flag})
    print(f"✓ 已写入飞书「生活安排」{len(rows)} 条")

    # 6) 同步苹果日历（重新读一遍，拿到新记录的 record_id 做事件 UID）
    if not args.no_apple:
        latest = parse_sched(fs.list(S))
        w_start = datetime.combine(today, time(0, 0), tzinfo=TZ)
        sync_apple(latest, w_start, w_start + timedelta(days=days + 1))


if __name__ == "__main__":
    main()
