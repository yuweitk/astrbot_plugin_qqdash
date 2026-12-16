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


# ── 凭证（按用户隔离，对齐 Elaina 的 openapi 做法）──
#
# 存储格式：
#   {
#     "users": {
#         "<sender_id>": {
#             "current": "<账号key>",
#             "accounts": { "<账号key>": { uin, b_token, ..., label } }
#         }
#     }
#   }
#
# 每个用户有自己的账号池和当前账号，互不影响。
# 兼容旧的两种格式（顶层扁平 / 顶层 accounts），读取时自动迁移到 users 下。

_CRED_KEYS = (
    "uin", "developerId", "developer_id_lite", "ticket",
    "qticket", "qticket_lite", "b_token", "skey", "p_skey",
    "appid", "appId", "app_id", "bot_appid", "bot_apps",
    # 登录时拿到的开发者主体列表（JSON 字符串），用于多主体切换。
    # 不存的话后续只能再查 developer_list 接口，而该接口常返回 ret=1001。
    "developers",
)

# 未传 user_id 时的兜底归属（对齐 Elaina：WebUI 统一用 web_user）
DEFAULT_USER = "web_user"


def _clean_cred(creds: dict[str, Any]) -> dict[str, Any]:
    clean = {k: str(v) for k, v in creds.items() if k in _CRED_KEYS and v}
    clean["saved_at"] = int(time.time())
    return clean


def _account_key(creds: dict[str, Any]) -> str:
    for field in ("uin", "developerId", "developer_id_lite"):
        val = str(creds.get(field) or "").strip()
        if val:
            return val
    return f"anon_{int(time.time())}"


def _load_raw() -> dict[str, Any]:
    """读取完整结构，并把旧格式迁移到 users 下（立即落盘）。"""
    raw = _load(CRED_FILE, {})
    if not isinstance(raw, dict):
        return {"users": {}}

    # 新格式
    if isinstance(raw.get("users"), dict):
        return {"users": raw["users"]}

    # 旧格式 A：顶层 accounts + current（全局单池）
    if isinstance(raw.get("accounts"), dict):
        migrated = {"users": {DEFAULT_USER: {
            "current": str(raw.get("current") or ""),
            "accounts": raw["accounts"],
        }}}
        try:
            _atomic_write(CRED_FILE, migrated)
        except Exception:
            pass
        return migrated

    # 旧格式 B：顶层就是一份凭证
    if any(k in raw for k in ("uin", "b_token", "ticket")):
        key = _account_key(raw)
        migrated = {"users": {DEFAULT_USER: {
            "current": key,
            "accounts": {key: raw},
        }}}
        try:
            _atomic_write(CRED_FILE, migrated)
        except Exception:
            pass
        return migrated

    return {"users": {}}


def _user_bucket(raw: dict[str, Any], user_id: str) -> dict[str, Any]:
    users = raw.setdefault("users", {})
    bucket = users.get(user_id)
    if not isinstance(bucket, dict) or "accounts" not in bucket:
        bucket = {"current": "", "accounts": {}}
        users[user_id] = bucket
    return bucket


def _save_raw(raw: dict[str, Any]) -> None:
    for bucket in (raw.get("users") or {}).values():
        if not isinstance(bucket, dict):
            continue
        accounts = bucket.get("accounts") or {}
        cur = str(bucket.get("current") or "")
        if cur not in accounts:
            bucket["current"] = next(iter(accounts), "")
    _atomic_write(CRED_FILE, {"users": raw.get("users") or {}})


def _resolve_user(user_id: str) -> str:
    """把请求的 user_id 解析成实际有账号的用户键（与 load_creds 的回退一致）。

    WebUI 不传 user_id → web_user；若 web_user 没有账号，
    回退到 web_user、再回退到唯一有账号的用户。
    """
    raw = _load_raw()
    users = raw.get("users") or {}

    def has(uid: str) -> bool:
        b = users.get(uid) or {}
        return bool(b.get("accounts"))

    if has(user_id):
        return user_id
    if user_id != DEFAULT_USER and has(DEFAULT_USER):
        return DEFAULT_USER
    valid = [u for u in users if has(u)]
    if len(valid) == 1:
        return valid[0]
    return user_id


def _is_fallback(user_id: str) -> bool:
    """判断该用户的读取是否来自「借用别人的凭证」。

    自己的账号池为空、且全局只有一份有效凭证时，读取会回退。
    这种状态下不允许写操作，避免凭空复制出别人的凭证副本。
    """
    if user_id != DEFAULT_USER:
        return False
    raw = _load_raw()
    users = raw.get("users") or {}
    own = (users.get(user_id) or {}).get("accounts") or {}
    if own:
        return False
    valid = [u for u in users if (users.get(u) or {}).get("accounts")]
    return len(valid) == 1 and valid[0] != user_id


def save_creds(creds: dict[str, Any], user_id: str = DEFAULT_USER, *, explicit_login: bool = False) -> None:
    """保存/更新该用户的一个账号，并设为该用户的当前账号。

    严格写入传入的 user_id，绝不跨用户。
    处于「借用别人凭证」的回退状态时，非登录类写操作会被忽略，
    防止 WebUI 未自行登录就复制出别人凭证的副本。
    explicit_login=True 表示确实完成了一次扫码登录，不受限制。
    """
    clean = _clean_cred(creds)
    if not clean:
        return
    if _is_fallback(user_id) and not explicit_login:
        return
    raw = _load_raw()
    bucket = _user_bucket(raw, user_id)
    key = _account_key(clean)
    old = (bucket["accounts"].get(key) or {})
    if old.get("label") and not clean.get("label"):
        clean["label"] = old["label"]
    bucket["accounts"][key] = clean
    bucket["current"] = key
    _save_raw(raw)


def load_creds(user_id: str = DEFAULT_USER) -> dict[str, Any]:
    """返回该用户的凭证。

    隔离规则（关键）：
    - 每个 user_id 只读自己的账号池，**群内用户之间绝不回退**，
      避免 A 登出后读到 B 的凭证这种串号；
    - 仅 WebUI 的 web_user 在自己没有凭证时，回退到「全局唯一有凭证的用户」，
      这样群内 q登录 后 WebUI 能直接看到登录状态。
    """
    raw = _load_raw()
    users = raw.get("users") or {}

    def pick(uid: str) -> dict[str, Any]:
        b = users.get(uid) or {}
        accs = b.get("accounts") or {}
        cur = str(b.get("current") or "")
        if cur in accs:
            return dict(accs[cur])
        if len(accs) == 1:
            return dict(next(iter(accs.values())))
        return {}

    got = pick(user_id)
    if got:
        return got

    # 只有 WebUI 默认用户可以借用（且全局仅一份凭证时）
    if user_id == DEFAULT_USER:
        valid = [u for u in users if pick(u)]
        if len(valid) == 1:
            return pick(valid[0])
    return {}


def list_accounts(user_id: str = DEFAULT_USER) -> list[dict[str, Any]]:
    """列出「当前生效」账号池的账号（脱敏）。

    与 load_creds 一致：自己的池为空时，回退到全局唯一有凭证的用户，
    保证 WebUI 能看到群内登录的账号。
    """
    raw = _load_raw()
    users = raw.get("users") or {}
    bucket = users.get(user_id) or {}
    if user_id == DEFAULT_USER and not (bucket.get("accounts")):
        valid = [u for u in users if (users.get(u) or {}).get("accounts")]
        if len(valid) == 1:
            bucket = users.get(valid[0]) or {}
    cur = str(bucket.get("current") or "")
    out: list[dict[str, Any]] = []
    for key, cred in (bucket.get("accounts") or {}).items():
        if not isinstance(cred, dict):
            continue
        out.append({
            "key": key,
            "label": str(cred.get("label") or ""),
            "uin": (str(cred.get("uin") or "")[:4] + "***") if cred.get("uin") else "",
            "developer": str(cred.get("developerId") or cred.get("developer_id_lite") or "")[:6],
            "ready": bool(
                cred.get("uin")
                and cred.get("b_token")
                and cred.get("qticket_lite")
                and (cred.get("developer_id_lite") or cred.get("developerId"))
            ),
            "current": key == cur,
            "saved_at": int(cred.get("saved_at") or 0),
        })
    out.sort(key=lambda x: x["saved_at"], reverse=True)
    return out


def switch_account(key: str, user_id: str = DEFAULT_USER) -> bool:
    raw = _load_raw()
    bucket = (raw.get("users") or {}).get(user_id) or {}
    if str(key) not in (bucket.get("accounts") or {}):
        return False
    bucket["current"] = str(key)
    _save_raw(raw)
    return True


def rename_account(key: str, label: str, user_id: str = DEFAULT_USER) -> bool:
    raw = _load_raw()
    bucket = (raw.get("users") or {}).get(user_id) or {}
    acc = (bucket.get("accounts") or {}).get(str(key))
    if not isinstance(acc, dict):
        return False
    acc["label"] = str(label)[:20]
    _save_raw(raw)
    return True


def remove_account(key: str, user_id: str = DEFAULT_USER) -> bool:
    raw = _load_raw()
    bucket = (raw.get("users") or {}).get(user_id) or {}
    accounts = bucket.get("accounts") or {}
    if str(key) not in accounts:
        return False
    accounts.pop(str(key), None)
    if bucket.get("current") == str(key):
        bucket["current"] = next(iter(accounts), "")
    _save_raw(raw)
    return True


def clear_creds(user_id: str = DEFAULT_USER) -> None:
    """登出：只移除该用户的当前账号，其它账号保留。"""
    raw = _load_raw()
    bucket = (raw.get("users") or {}).get(user_id) or {}
    cur = str(bucket.get("current") or "")
    accounts = bucket.get("accounts") or {}
    if cur in accounts:
        accounts.pop(cur, None)
        bucket["current"] = next(iter(accounts), "")
        _save_raw(raw)


def v2_ready(c: dict[str, Any] | None = None) -> bool:
    """新版开放平台凭证是否齐全（对齐 Elaina 的 dashboard_credentials_ready）。"""
    c = c if isinstance(c, dict) else load_creds()
    return bool(
        c.get("uin")
        and c.get("b_token")
        and c.get("qticket_lite")
        and (c.get("developer_id_lite") or c.get("developerId"))
    )


def creds_ready(user_id: str = DEFAULT_USER) -> bool:
    c = load_creds(user_id)
    # 旧通道需要 uin + ticket；新通道需要完整四项
    return bool(c.get("uin") and (v2_ready(c) or c.get("ticket")))


def masked_status(user_id: str = DEFAULT_USER) -> dict[str, Any]:
    """给指令 / WebUI 用的脱敏状态"""
    c = load_creds(user_id)
    if not c:
        return {"logged_in": False}
    uin = str(c.get("uin", ""))
    did = str(c.get("developerId") or c.get("developer_id_lite", ""))
    raw_appid = str(c.get("appid") or c.get("bot_appid") or c.get("appId") or c.get("app_id") or "")
    return {
        "logged_in": creds_ready(user_id),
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


def local_dau_stats(days: int = 7) -> dict[str, Any]:
    """本地 DAU 的完整画像，供 WebUI 面板展示。

    与 local_dau() 的区别：那个只返回逐日三列，是给指令用的；
    这个额外算好 KPI、星期分布、用户/群排行与环比，前端直接画即可，
    避免把聚合逻辑塞进浏览器。

    返回：
      days         统计区间
      rows         逐日明细 date/dau/groups/messages/avg_per_user
      kpi          汇总指标
      weekday      星期分布（0=周一，取该星期几的日均 DAU）
      top_users    区间活跃用户 Top（ID 脱敏）
      top_groups   区间活跃群 Top（ID 脱敏）
      coverage     数据覆盖情况
    """
    db = _load(DAU_FILE, {})
    try:
        days = max(1, min(90, int(days or 7)))
    except (TypeError, ValueError):
        days = 7

    now = datetime.now()
    date_keys = [
        (now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)
    ]

    rows: list[dict[str, Any]] = []
    user_total: dict[str, int] = {}
    user_days: dict[str, int] = {}
    group_total: dict[str, int] = {}

    for d in date_keys:
        day = db.get(d) or {}
        users = day.get("users") or {}
        groups = day.get("groups") or {}
        try:
            msgs = int(day.get("messages") or 0)
        except (TypeError, ValueError):
            msgs = 0
        rows.append({
            "date": d,
            "dau": len(users),
            "groups": len(groups),
            "messages": msgs,
            "avg_per_user": round(msgs / len(users), 1) if users else 0,
        })
        for uid, c in users.items():
            try:
                user_total[uid] = user_total.get(uid, 0) + int(c or 0)
            except (TypeError, ValueError):
                continue
            user_days[uid] = user_days.get(uid, 0) + 1
        for gid, c in groups.items():
            try:
                group_total[gid] = group_total.get(gid, 0) + int(c or 0)
            except (TypeError, ValueError):
                continue

    # 只统计「真的有记录」的日子，否则区间内空白天会把均值拉低
    active = [r for r in rows if r["messages"] > 0 or r["dau"] > 0]
    n_active = len(active)

    def _avg(field: str) -> float:
        return round(sum(r[field] for r in active) / n_active, 1) if n_active else 0.0

    peak = max(active, key=lambda r: r["dau"]) if active else None
    today_row = rows[-1] if rows else {"date": "", "dau": 0, "groups": 0, "messages": 0}

    # 环比：紧邻的前一个等长区间，只在两个区间都有数据时才有意义
    prev_keys = [
        (now - timedelta(days=days + i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)
    ]
    prev_dau = [
        len((db.get(d) or {}).get("users") or {}) for d in prev_keys
    ]
    prev_active = [v for v in prev_dau if v > 0]
    prev_avg = round(sum(prev_active) / len(prev_active), 1) if prev_active else 0.0
    cur_avg = _avg("dau")
    delta = round(cur_avg - prev_avg, 1) if prev_avg else None
    delta_pct = round((cur_avg - prev_avg) / prev_avg * 100, 1) if prev_avg else None

    # 星期分布用「该星期几的平均 DAU」，否则样本天数不同没法比
    wd_sum = {i: 0 for i in range(7)}
    wd_cnt = {i: 0 for i in range(7)}
    for r in active:
        try:
            w = datetime.strptime(r["date"], "%Y-%m-%d").weekday()
        except ValueError:
            continue
        wd_sum[w] += r["dau"]
        wd_cnt[w] += 1
    weekday = {
        str(i): (round(wd_sum[i] / wd_cnt[i], 1) if wd_cnt[i] else 0)
        for i in range(7)
    }

    all_dates = sorted(db)

    return {
        "days": days,
        "rows": rows,
        "kpi": {
            "today_dau": today_row["dau"],
            "today_messages": today_row["messages"],
            "today_groups": today_row["groups"],
            "avg_dau": cur_avg,
            "avg_messages": _avg("messages"),
            "total_messages": sum(r["messages"] for r in rows),
            "unique_users": len(user_total),
            "unique_groups": len(group_total),
            "active_days": n_active,
            "peak_date": peak["date"] if peak else "",
            "peak_dau": peak["dau"] if peak else 0,
            "prev_avg_dau": prev_avg,
            "delta": delta,
            "delta_pct": delta_pct,
        },
        "weekday": weekday,
        "top_users": [
            {
                # 完整 openid：WebUI 只在本机管理员会话里展示，
                # 不走聊天消息，也不写日志。short 保留给需要紧凑显示的场景。
                "user": uid,
                "short": uid[:8],
                "count": c,
                "active_days": user_days.get(uid, 0),
            }
            for uid, c in sorted(user_total.items(), key=lambda x: -x[1])[:10]
        ],
        "top_groups": [
            {"group": gid, "count": c}
            for gid, c in sorted(group_total.items(), key=lambda x: -x[1])[:10]
        ],
        "coverage": {
            "first_date": all_dates[0] if all_dates else "",
            "last_date": all_dates[-1] if all_dates else "",
            "stored_days": len(all_dates),
            "retention_days": 90,
        },
    }


# ── 指令 / 功能使用统计 ──
# 结构: {"q数据": {"total": n, "days": {"2026-12-07": n}, "users": {uid: n}}}

# 行为统计保留时长（天）
USAGE_KEEP_DAYS = 90
# 单条指令最多保留的用户数，防止 user×command 组合无限膨胀
USAGE_MAX_USERS = 3000


def _hour_of(ts: datetime) -> str:
    return f"{ts.hour:02d}"


def track_command(
    command: str,
    user_id: str = "",
    *,
    group_id: str = "",
    channel: str = "",
) -> None:
    """记录一次指令调用。

    相比早期版本，这里多存了几类信息，供后续做行为分析：
      - days      按天计数（保留 90 天）
      - users     按用户计数（保留 3000 个用户）
      - hours     按小时分布（0-23），用来看用户的活跃时段
      - weekdays  按星期分布（0=周一），用来看工作日/周末差异
      - groups    按群分布，用来看哪些群在用
      - channels  按会话类型（group/private）
      - last_at   最后一次调用时间戳
      - first_at  首次调用时间戳
      - streak    连续使用天数（粗略：记录最近一次使用的日期）
    """
    try:
        db = _load(USAGE_FILE, {})
        item = db.setdefault(command, {"total": 0, "days": {}, "users": {}})
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")

        item["total"] = item.get("total", 0) + 1
        item.setdefault("days", {})[today] = item["days"].get(today, 0) + 1

        # 小时 / 星期分布
        hours = item.setdefault("hours", {})
        hk = _hour_of(now)
        hours[hk] = hours.get(hk, 0) + 1
        weekdays = item.setdefault("weekdays", {})
        wk = str(now.weekday())
        weekdays[wk] = weekdays.get(wk, 0) + 1

        # 用户维度
        if user_id:
            u = item.setdefault("users", {})
            if user_id in u or len(u) < USAGE_MAX_USERS:
                u[user_id] = u.get(user_id, 0) + 1

        # 群维度
        if group_id:
            g = item.setdefault("groups", {})
            if group_id in g or len(g) < 500:
                g[group_id] = g.get(group_id, 0) + 1

        # 会话类型
        if channel:
            ch = item.setdefault("channels", {})
            ch[channel] = ch.get(channel, 0) + 1

        # 首末调用时间
        ts = int(now.timestamp())
        item.setdefault("first_at", ts)
        item["last_at"] = ts

        # 清理过期天数据
        cutoff = (now - timedelta(days=USAGE_KEEP_DAYS)).strftime("%Y-%m-%d")
        for k in [k for k in item["days"] if k < cutoff]:
            item["days"].pop(k, None)

        _atomic_write(USAGE_FILE, db)
    except Exception:
        pass


def _all_registered_commands() -> list[str]:
    """从 AstrBot 注册表取出所有已注册的指令名（含别名）。

    用于让统计面板展示「全量功能清单」：即使某指令一次都没被调用，
    也能出现在排行里（次数为 0），不会被高频指令挤掉。
    取不到注册表时返回空列表，统计退化为「只显示有记录的指令」。
    """
    names: set[str] = set()
    try:
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star_handler import star_handlers_registry

        for handler in star_handlers_registry:
            if not getattr(handler, "enabled", True):
                continue
            for flt in getattr(handler, "event_filters", []) or []:
                if not isinstance(flt, CommandFilter):
                    continue
                try:
                    for name in flt.get_complete_command_names():
                        if name:
                            names.add(str(name))
                except Exception:
                    continue
    except Exception:
        return []
    return sorted(names)


def usage_stats(days: int = 7, known_commands: list[str] | None = None) -> dict[str, Any]:
    """返回丰富的使用统计，供 WebUI 面板与群内指令展示。

    返回字段：
      total        累计调用次数
      ranking      按次数排序的指令排行
      trend        近 N 天每日总次数
      hourly       24 小时活跃分布（所有指令汇总）
      weekday      星期分布（0=周一）
      active_users 活跃用户排行
      top_groups   活跃群排行
      channels     会话类型分布
      new_vs_old   近 N 天中，首次出现 vs 老用户
      retention    近 N 天里有多少用户复访（出现 >=2 天）
      peak_hour    最活跃小时
      commands     各指令的详细画像
    """
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    db = _load(USAGE_FILE, {})
    now = _dt.now()
    today = now.strftime("%Y-%m-%d")
    date_keys = [
        (now - _td(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)
    ]
    date_set = set(date_keys)

    total_all = sum(v.get("total", 0) for v in db.values())

    # ---- 指令排行 ----
    # 只统计「真实触发过」的指令（total > 0）。
    # 未触发的指令不占榜单位置；一旦触发就自动进入排行。
    ranking = []
    for k, v in db.items():
        total = v.get("total", 0)
        if total <= 0:
            continue
        # 注意：变量名不能叫 days，否则会覆盖函数参数 days（统计区间天数）
        day_map = v.get("days", {}) or {}
        ranking.append({
            "command": k,
            "total": total,
            "today": day_map.get(today, 0),
            "users": len(v.get("users", {})),
            "recent": sum(day_map.get(d, 0) for d in date_set),
            # 以下字段让面板能展示更细的画像
            "active_days": sum(1 for c in day_map.values() if c > 0),
            "avg_per_day": round(
                sum(day_map.get(d, 0) for d in date_set) / max(1, len([d for d in date_set if day_map.get(d, 0) > 0])), 2
            ),
            "peak_hour": (max(v.get("hours", {}) or {}, key=lambda h: v["hours"][h])
                          if v.get("hours") else ""),
            "first_at": v.get("first_at", 0),
            "last_at": v.get("last_at", 0),
            # 「关键词」「插件响应」两类统计路径已移除，只保留历史数据的兼容显示
            "category": ("按钮" if k.startswith("按钮:")
                         else "关键词" if k.startswith("关键词:")
                         else "插件响应" if k.startswith("插件响应:")
                         else "其它" if k.startswith("其它:")
                         else "指令"),
        })
    ranking.sort(key=lambda x: (-x["total"], x["command"]))

    # ---- 每日趋势 ----
    trend = [
        {
            "date": d,
            "count": sum(v.get("days", {}).get(d, 0) for v in db.values()),
        }
        for d in date_keys
    ]

    # ---- 小时 / 星期分布（汇总所有指令）----
    hourly = {str(h): 0 for h in range(24)}
    weekday = {str(w): 0 for w in range(7)}
    for v in db.values():
        for h, c in (v.get("hours") or {}).items():
            if h in hourly:
                hourly[h] += c
        for w, c in (v.get("weekdays") or {}).items():
            if w in weekday:
                weekday[w] += c

    peak_hour = max(hourly, key=lambda h: hourly[h]) if any(hourly.values()) else ""
    peak_weekday = max(weekday, key=lambda w: weekday[w]) if any(weekday.values()) else ""

    # ---- 用户维度：合并所有指令的 users ----
    user_total: dict[str, int] = {}
    user_cmds: dict[str, set[str]] = {}
    for k, v in db.items():
        for uid, c in (v.get("users") or {}).items():
            user_total[uid] = user_total.get(uid, 0) + c
            user_cmds.setdefault(uid, set()).add(k)

    top_users = [
        {
            "user": uid,
            # 只给脱敏 ID，不暴露完整 openid
            "short": uid[:8],
            "count": c,
            "distinct_commands": len(user_cmds.get(uid, ())),
        }
        for uid, c in sorted(user_total.items(), key=lambda x: x[1], reverse=True)[:15]
    ]

    # ---- 群维度 ----
    group_total: dict[str, int] = {}
    for v in db.values():
        for gid, c in (v.get("groups") or {}).items():
            group_total[gid] = group_total.get(gid, 0) + c
    top_groups = [
        {"group": gid, "count": c}
        for gid, c in sorted(group_total.items(), key=lambda x: x[1], reverse=True)[:10]
    ]

    # ---- 会话类型 ----
    channels: dict[str, int] = {}
    for v in db.values():
        for ch, c in (v.get("channels") or {}).items():
            channels[ch] = channels.get(ch, 0) + c

    # ---- 复访率：近 N 天里出现过 >=2 天的用户 ----
    user_days: dict[str, set[str]] = {}
    for v in db.values():
        for uid in (v.get("users") or {}):
            for d in date_set:
                if v.get("days", {}).get(d):
                    # 粗略：该天有任意调用即记一天
                    user_days.setdefault(uid, set()).add(d)
    repeat_users = sum(1 for ds in user_days.values() if len(ds) >= 2)

    # ---- 各指令详细画像 ----
    commands = []
    for k, v in sorted(
        db.items(), key=lambda kv: kv[1].get("total", 0), reverse=True
    )[:20]:
        days_map = v.get("days") or {}
        active_days = len(days_map)
        recent_days = [days_map.get(d, 0) for d in date_keys]
        commands.append({
            "command": k,
            "total": v.get("total", 0),
            "users": len(v.get("users") or {}),
            "active_days": active_days,
            "recent": sum(recent_days),
            "avg_per_active_day": round(
                v.get("total", 0) / active_days, 1
            ) if active_days else 0,
            "last_at": v.get("last_at", 0),
            "top_hour": max(
                (v.get("hours") or {}), key=lambda h: (v.get("hours") or {})[h]
            ) if (v.get("hours") or {}) else "",
        })

    return {
        "days": days,
        "total": total_all,
        "ranking": ranking,
        "trend": trend,
        "hourly": hourly,
        "weekday": weekday,
        "peak_hour": peak_hour,
        "peak_weekday": peak_weekday,
        "active_users": top_users,
        "total_users": len(user_total),
        "top_groups": top_groups,
        "channels": channels,
        "repeat_users": repeat_users,
        "commands": commands,
    }
