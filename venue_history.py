"""Local reporting for booking runs. The booking journal remains authoritative."""
from contextlib import contextmanager
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from venue_api import CHINA

PENDING_STATES = {"PREPARE_SENT", "PREPARED", "COMMIT_SENT", "CLEANUP_SENT", "UNKNOWN"}
PHASES = {
    "waiting": "等待放号", "ready": "预热完成", "booking": "选择候选",
    "prepare": "预提交", "commit": "确认订单", "cleanup": "释放占用", "reconcile": "查单",
    "orders": "查询我的预约", "availability": "查询场地余量", "metadata": "查询场馆信息",
    "clock": "校准时钟", "renewing": "恢复登录", "restarting": "重新启动",
    "verified": "登录已验证", "unverified": "登录尚未确认", "await_login": "等待登录",
    "manual_retry": "重新验证登录", "worker": "执行进程",
}
CODES = {
    "RESELECT": "重新选场",
    "HTTP_403_NON_JSON": "访问被拒绝，响应非 JSON",
    "OK": "收到接口响应", "CONNECT_TIMEOUT": "连接超时", "SEND_TIMEOUT": "发送超时",
    "READ_TIMEOUT": "读取响应超时", "DISCONNECTED": "连接中断", "HTTP_5XX": "服务端异常",
    "RESPONSE_TOO_LARGE": "响应过大", "INVALID_JSON": "响应解析异常",
    "INVALID_RESPONSE": "响应结构异常", "SCHEMA": "业务响应格式异常",
    "UNCERTAIN": "结果不明确", "AUTH": "登录失效", "ACCOUNT_CHANGED": "账号发生变化",
    "NO_SESSION": "缺少场馆会话", "SESSION_CHANGED": "场馆会话变化", "PAGE_CHECK": "放号前登录检查",
    "MANUAL_RESTART": "手动重启钉钉", "RATE": "接口限流", "RATE_BACKOFF": "限流退避",
    "NOT_RELEASED": "未放号", "CONFLICT": "场地冲突", "LIMIT": "权限或额度限制",
    "REJECTED": "场馆拒绝请求", "NO_MATCH": "查单未确认", "MATCH": "查单已确认",
    "WORKER_EXIT": "执行进程异常退出", "INTERNAL": "程序异常",
    "READY": "准备就绪", "PREPARE_SENT": "预提交待确认", "PREPARED": "已确认临时占用",
    "COMMIT_SENT": "订单提交待确认", "CLEANUP_SENT": "释放占用待确认",
}
STATES = {"RUNNING", "SUCCESS", "ERROR", "NO_AVAILABILITY", "STOPPED", "INTERRUPTED", "UNKNOWN", "EXPIRED"}
EVENTS = {"log", "login_status", "auth_required", "request", "attempt", "check", "result", "worker"}
ID = re.compile(r"[0-9a-f]{32}")
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def now():
    return datetime.now(CHINA).isoformat(timespec="milliseconds")


def read_journal(path):
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def slot(data):
    if not isinstance(data, dict):
        return None
    court = str(data.get("site_id", ""))
    start = str(data.get("start", data.get("start_time", "")))
    end = str(data.get("end", data.get("end_time", "")))
    if re.fullmatch(r"[1-9]\d{0,5}", court) and CLOCK.fullmatch(start) and CLOCK.fullmatch(end):
        return {"site_id": int(court), "start": start, "end": end}
    return None


def clean_event(event):
    kind = event.get("event")
    if kind not in EVENTS:
        return None
    result = {"event": kind}
    if event.get("lane") in ("A", "B"):
        result["lane"] = event["lane"]
    if type(event.get("revision")) is int and event["revision"] >= 0:
        result["revision"] = event["revision"]
    for field, allowed in (("phase", PHASES), ("code", CODES), ("reason", CODES), ("state", STATES)):
        value = event.get(field)
        if isinstance(value, str) and value in allowed:
            result[field] = value
    for field, lower, upper in (("http_status", 100, 599), ("elapsed_ms", 0, 3600000), ("exit_code", -2147483648, 4294967295)):
        value = event.get(field)
        if type(value) in (int, float) and lower <= value <= upper:
            result[field] = round(value, 2)
    attempt = event.get("attempt_id")
    if isinstance(attempt, str) and ID.fullmatch(attempt):
        result["attempt_id"] = attempt
    candidate = slot(event.get("candidate") or event.get("order"))
    if candidate:
        result["candidate"] = candidate
    if kind == "result" and event.get("existing") is True:
        result["existing"] = True
    return result if len(result) > 1 else None


def describe(event):
    parts = [PHASES.get(event.get("phase"), ""), CODES.get(event.get("code") or event.get("reason"), "")]
    if event.get("lane"):
        parts.append(f"线路 {event['lane']} · 余量版本 {event.get('revision', 0)}")
    if event.get("state") == "SUCCESS":
        parts.append("确认成功")
    if "http_status" in event:
        parts.append(f"HTTP {event['http_status']}")
    if "elapsed_ms" in event:
        label = "放号至确认 " if event.get("state") == "SUCCESS" else ""
        parts.append(f"{label}{event['elapsed_ms']:.2f} ms")
    if "exit_code" in event:
        parts.append(f"退出码 {event['exit_code']}")
    return " · ".join(part for part in parts if part)


def summarize(state, events, journal):
    candidates = {event.get("attempt_id"): event["candidate"] for event in events if "candidate" in event}
    if state == "SUCCESS":
        found = next((event for event in reversed(events) if event.get("state") == "SUCCESS"), {})
        match = found.get("candidate") or slot(journal.get("order"))
        return ("已有预约，未重复提交" if found.get("existing") else "预约成功") + (
            f" · {match['site_id']} 号场 {match['start']}–{match['end']}" if match else "")
    if state == "STOPPED":
        return "已停止任务"
    if state == "INTERRUPTED":
        return "进程已中断，日志中未找到最终结果"
    if state == "NO_AVAILABILITY":
        counts = {}
        for event in events:
            reason = event.get("code")
            if reason in ("CONFLICT", "NOT_RELEASED", "RATE", "RATE_BACKOFF"):
                label = CODES[reason]
                counts[label] = counts.get(label, 0) + 1
            elif reason in CODES and reason != "OK" and event.get("phase") == "availability":
                label = "余量查询" + CODES[reason]
                counts[label] = counts.get(label, 0) + 1
        return "预约窗口结束，未抢到场地" + (" · " + "、".join(f"{label} {count} 次" for label, count in counts.items()) if counts else " · 未找到可提交的候选")
    failures = [event for event in events if (event.get("code") or event.get("reason")) not in
                (None, "OK", "MATCH", "NO_MATCH", "PAGE_CHECK", "MANUAL_RESTART", "SESSION_CHANGED")]
    if state == "UNKNOWN":
        last_attempt = next((item.get("attempt_id") for item in reversed(events) if item.get("event") == "attempt"), None)
        writes = [event for event in failures if event.get("phase") in ("prepare", "commit", "cleanup")
                  and event["event"] != "log" and event.get("attempt_id") == last_attempt]
        checks = [event for event in events if event.get("phase") == "reconcile"
                  and event.get("attempt_id") == last_attempt]
        if any(event.get("code") == "NO_MATCH" for event in checks) or not events and journal.get("state") == "UNKNOWN":
            check_summary = "查单未确认"
        elif any(event.get("event") == "request" for event in checks):
            check_summary = "查单未取得有效结果"
        else:
            check_summary = "尚待查单"
        if not writes:
            phase = PHASES.get(journal.get("resume"), "预约写入")
            return f"{phase}结果不明确，{check_summary}"
        failures = writes
    if failures:
        event = failures[-1]
        if event.get("event") == "result":
            event = next((entry for entry in reversed(failures[:-1]) if entry.get("event") == "request"
                          and entry.get("code") == event.get("code")), event)
        if event.get("event") == "check":
            event = next((entry for entry in reversed(failures[:-1]) if entry.get("event") == "request"
                          and all(entry.get(key) == event.get(key) for key in ("phase", "code", "attempt_id"))), event)
        target = event.get("candidate") or candidates.get(event.get("attempt_id"))
        detail = describe(event)
        if target:
            detail = f"{target['site_id']} 号场 {target['start']}–{target['end']} · {detail}"
        return detail + (f" · {check_summary}，结果待核对" if state == "UNKNOWN" else
                         " · 预约窗口已结束" if state == "EXPIRED" else "")
    return "预约窗口已结束" if state == "EXPIRED" else "任务失败，现有证据无法确定原因"


class History:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "booking-history.sqlite3"
        self.initialized = False

    @contextmanager
    def connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            if not self.initialized:
                db.executescript("""
                    PRAGMA journal_mode = WAL;
                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY, target_date TEXT NOT NULL, release_at TEXT,
                        started_at TEXT, finished_at TEXT, state TEXT NOT NULL, summary TEXT,
                        sort_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS runs_order ON runs(sort_at DESC, id DESC);
                    CREATE TABLE IF NOT EXISTS events (
                        seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, time TEXT NOT NULL, data TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS events_order ON events(run_id, seq);
                """)
                self.initialized = True
            with db:
                yield db
        finally:
            db.close()

    def start(self, run_id, config):
        stamp = now()
        release = datetime.fromtimestamp(config.release_epoch(), CHINA).isoformat()
        with self.connect() as db:
            db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, NULL, 'RUNNING', NULL, ?)",
                       (run_id, config.target_date, release, stamp, stamp))

    def record(self, run_id, event):
        data = clean_event(event)
        if data:
            with self.connect() as db:
                db.execute("INSERT INTO events(run_id,time,data) VALUES (?,?,?)",
                           (run_id, event.get("recorded_at") or now(), json.dumps(data, ensure_ascii=False, allow_nan=False)))

    def finish(self, run_id, state, target_date):
        journal = read_journal(self.root / "journals" / (target_date + ".json"))
        if state != "SUCCESS" and journal.get("run_id") == run_id and journal.get("state") in PENDING_STATES:
            state = "UNKNOWN"
        if state != "SUCCESS" and journal.get("run_id") == run_id and journal.get("state") == "SUCCESS":
            state = "SUCCESS"
        if state not in STATES or state == "RUNNING":
            state = "ERROR"
        with self.connect() as db:
            events = [json.loads(row[0]) for row in db.execute("SELECT data FROM events WHERE run_id=? ORDER BY seq", (run_id,))]
            db.execute("UPDATE runs SET finished_at=?, state=?, summary=? WHERE id=? AND state='RUNNING'",
                       (now(), state, summarize(state, events, journal), run_id))

    def recover(self):
        """Called under the booking lock, so unfinished runs have no live supervisor."""
        with self.connect() as db:
            unfinished = list(db.execute("SELECT id,target_date FROM runs WHERE state='RUNNING'"))
        for run in unfinished:
            self.finish(run["id"], "INTERRUPTED", run["target_date"])

    def import_legacy(self):
        paths = [self.root / "run-api-journal.json", *(self.root / "journals").glob("*.json")]
        dated = {path.stem for path in paths[1:]}
        with self.connect() as db:
            for path in paths:
                journal = read_journal(path)
                if path == paths[0] and isinstance(journal.get("target_date"), str) and journal["target_date"] in dated:
                    continue
                state, stamp, target = (journal.get(key) for key in ("state", "updated_at", "target_date"))
                if journal.get("run_id") or not isinstance(state, str) or state not in PENDING_STATES | {"SUCCESS"}:
                    continue
                try:
                    target = date.fromisoformat(target).isoformat()
                    stamp = datetime.fromisoformat(stamp).isoformat()
                except (TypeError, ValueError):
                    continue
                state = "SUCCESS" if state == "SUCCESS" else "UNKNOWN"
                run_id = "legacy-" + hashlib.sha256(f"{target}|{stamp}|{state}".encode()).hexdigest()[:24]
                reason = journal.get("resume")
                phase = reason if reason in ("prepare", "commit", "cleanup") else "booking"
                event = {"event": "check", "phase": phase, "code": "UNCERTAIN" if state == "UNKNOWN" else "MATCH"}
                candidate = slot(journal.get("candidate") or journal.get("order"))
                if candidate:
                    event["candidate"] = candidate
                summary = summarize(state, [], journal)
                added = db.execute("INSERT OR IGNORE INTO runs VALUES (?,?,NULL,NULL,?,?,?,?)",
                                   (run_id, target, stamp, state, summary, stamp))
                if added.rowcount:
                    db.execute("INSERT INTO events(run_id,time,data) VALUES (?,?,?)",
                               (run_id, stamp, json.dumps(event, ensure_ascii=False)))

    def list_runs(self, offset):
        with self.connect() as db:
            rows = list(db.execute("SELECT * FROM runs ORDER BY sort_at DESC,id DESC LIMIT 21 OFFSET ?", (offset,)))
        return {"runs": [dict(row) for row in rows[:20]], "more": len(rows) > 20}

    def details(self, run_id, after):
        with self.connect() as db:
            rows = list(db.execute("SELECT seq,time,data FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 101",
                                   (run_id, after)))
        events = [{"seq": row["seq"], "time": row["time"], **json.loads(row["data"])} for row in rows[:100]]
        return {"events": [{**event, "detail": describe(event)} for event in events], "more": len(rows) > 100}
