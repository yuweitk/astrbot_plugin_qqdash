"""QQDash 本地存储：登录凭证、扫码任务、本地 DAU 统计。

凭证文件权限设为 0600，且只存服务端本地；任何指令与 Web API 都只返回
脱敏后的状态，绝不把 ticket/skey 等原样发到聊天或浏览器。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CRED_FILE = DATA_DIR / "credentials.json"
DAU_FILE = DATA_DIR / "local_dau.json"
USAGE_FILE = DATA_DIR / "usage.json"

# 登录任务只在内存里保存，不落盘（二维码有时效，落盘只会增加泄露面）
_login_tasks: dict[str, dict[str, Any]] = {}


def _ensure_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _atomic_write(path: Path, data: Any) -> None:
    _ensure_dir()
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load(path: Path, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ── 凭证 ──

def save_creds(creds: dict[str, Any]) -> None:
    """写入登录凭证；只保留必要字段。"""
    keys = (
        "uin", "developerId", "developer_id_lite", "ticket",
        "qticket", "qticket_lite", "b_token", "skey", "p_skey",
        "appid", "appId", "app_id", "bot_appid", "bot_apps",
    )
    clean = {k: str(v) for k, v in creds.items() if k in keys and v}
    clean["saved_at"] = int(time.time())
    _atomic_write(CRED_FILE, clean)


def load_creds() -> dict[str, Any]:
    data = _load(CRED_FILE, {})
    return data if isinstance(data, dict) else {}


def clear_creds() -> None:
    for path in (CRED_FILE,):
        try:
            path.unlink()
        except OSError:
            pass


def v2_ready(c: dict[str, Any] | None = None) -> bool:
    """新版开放平台凭证是否齐全（对齐 Elaina 的 dashboard_credentials_ready）。"""
    c = c if isinstance(c, dict) else load_creds()
    return bool(
        c.get("uin")
        and c.get("b_token")
        and c.get("qticket_lite")
        and (c.get("developer_id_lite") or c.get("developerId"))
    )


def creds_ready() -> bool:
    c = load_creds()
    # 旧通道需要 uin + ticket；新通道需要完整四项
    return bool(c.get("uin") and (v2_ready(c) or c.get("ticket")))


def masked_status() -> dict[str, Any]:
    """给指令 / WebUI 用的脱敏状态"""
    c = load_creds()
    if not c:
        return {"logged_in": False}
    uin = str(c.get("uin", ""))
    did = str(c.get("developerId") or c.get("developer_id_lite", ""))
    raw_appid = str(c.get("appid") or c.get("bot_appid") or c.get("appId") or c.get("app_id") or "")
    return {
        "logged_in": creds_ready(),
        "ready": v2_ready(c),
        "uin": uin[:3] + "****" + uin[-3:] if len(uin) > 6 else "****",
        "developer_id": did[:4] + "****" + did[-4:] if len(did) > 8 else "****",
        "appid": raw_appid[:4] + "****" + raw_appid[-4:] if len(raw_appid) > 8 else ("****" if raw_appid else ""),
        "saved_at": datetime.fromtimestamp(c["saved_at"]).strftime("%Y-%m-%d %H:%M:%S")
        if c.get("saved_at") else "",
    }


# ── 扫码任务（内存） ──

def put_task(user_id: str, task: dict[str, Any]) -> None:
    # 清理超过 10 分钟的旧任务
    now = time.time()
    for k in [k for k, v in _login_tasks.items() if now - v.get("created", 0) > 600]:
        _login_tasks.pop(k, None)
    _login_tasks[user_id] = {**task, "created": now}


def get_task(user_id: str) -> dict[str, Any] | None:
    return _login_tasks.get(user_id)


def pop_task(user_id: str) -> dict[str, Any] | None:
    return _login_tasks.pop(user_id, None)


# ── 本地 DAU ──
# 结构: {"2026-12-07": {"users": {sender_id: count}, "groups": {gid: count}, "messages": n}}

def record_message(sender_id: str, group_id: str = "") -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    db = _load(DAU_FILE, {})
    day = db.setdefault(today, {"users": {}, "groups": {}, "messages": 0})
    users = day.setdefault("users", {})
    groups = day.setdefault("groups", {})
    if sender_id:
        users[sender_id] = users.get(sender_id, 0) + 1
    if group_id:
        groups[group_id] = groups.get(group_id, 0) + 1
    day["messages"] = day.get("messages", 0) + 1
    # 只保留 90 天
    cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    for k in [k for k in db if k < cutoff]:
        db.pop(k, None)
    _atomic_write(DAU_FILE, db)


def local_dau(days: int = 7) -> list[dict[str, Any]]:
    """返回最近 N 天的本地 DAU（去重用户数 / 活跃群数 / 消息数）"""
    db = _load(DAU_FILE, {})
    result = []
    for i in range(days - 1, -1, -1):
        date = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        day = db.get(date, {})
        result.append({
            "date": date,
            "dau": len(day.get("users", {})),
            "groups": len(day.get("groups", {})),
            "messages": day.get("messages", 0),
        })
    return result


# ── 指令 / 功能使用统计 ──
# 结构: {"q数据": {"total": n, "days": {"2026-12-07": n}, "users": {uid: n}}}

def track_command(command: str, user_id: str = "") -> None:
    """记录一次指令调用。轻量写入，失败不影响主流程。"""
    try:
        db = _load(USAGE_FILE, {})
        item = db.setdefault(command, {"total": 0, "days": {}, "users": {}})
        item["total"] = item.get("total", 0) + 1
        today = datetime.now().strftime("%Y-%m-%d")
        item.setdefault("days", {})[today] = item["days"].get(today, 0) + 1
        if user_id:
            u = item.setdefault("users", {})
            u[user_id] = u.get(user_id, 0) + 1
        cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        for k in [k for k in item["days"] if k < cutoff]:
            item["days"].pop(k, None)
        _atomic_write(USAGE_FILE, db)
    except Exception:
        pass


def usage_stats(days: int = 7) -> dict[str, Any]:
    """返回使用统计：总排行 + 近 N 天趋势 + 今日次数"""
    db = _load(USAGE_FILE, {})
    today = datetime.now().strftime("%Y-%m-%d")
    total_all = sum((v.get("total", 0) for v in db.values()), 0)
    ranking = sorted(
        [
            {
                "command": k,
                "total": v.get("total", 0),
                "today": v.get("days", {}).get(today, 0),
                "users": len(v.get("users", {})),
            }
            for k, v in db.items()
        ],
        key=lambda x: x["total"],
        reverse=True,
    )
    trend = []
    for i in range(days - 1, -1, -1):
        date = (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d")
        trend.append({
            "date": date,
            "count": sum(v.get("days", {}).get(date, 0) for v in db.values()),
        })
    return {"total": total_all, "ranking": ranking, "trend": trend}
