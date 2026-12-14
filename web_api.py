"""QQDash Web API：供插件 Page 调用。

所有接口返回脱敏状态；凭证相关只提供「是否已登录」和重新登录入口，
不提供任何读取/导出凭证的接口。
"""
from __future__ import annotations

from typing import Any, Callable

import json
import asyncio

from quart import jsonify, request

from .core import store
from .core.qq_api import QQBotAPI
from .core.scan_login import QQScanLogin, extract_login_creds, parse_login_developers

PLUGIN_NAME = "astrbot_plugin_qqdash"
API = QQBotAPI()
_WEB_LOGIN: dict[str, Any] = {}


def _bot_apps(c: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        raw = c.get("bot_apps") or "[]"
        apps = json.loads(raw) if isinstance(raw, str) else raw
        return apps if isinstance(apps, list) else []
    except (TypeError, ValueError):
        return []


def _bot_name(c: dict[str, Any], appid: str) -> str:
    for a in _bot_apps(c):
        if str(a.get("appid") or "") == str(appid or ""):
            return str(a.get("name") or "未命名")
    return ""


def _v2_cookie(c: dict[str, Any]) -> str:
    q = str(c.get("developer_id_lite") or c.get("developerId") or "")
    parts: list[str] = []
    if c.get("uin"):
        parts.append(f'quin={c["uin"]}')
    if q:
        parts += [f"quid={q}", f"developerId={q}", f"developer_id_lite={q}"]
    for key, name in (
        ("b_token", "b-token"),
        ("qticket_lite", "qticket_lite"),
        ("qticket", "qticket"),
        ("skey", "skey"),
        ("p_skey", "p_skey"),
    ):
        if c.get(key):
            parts.append(f"{name}={c[key]}")
    return "; ".join(parts)


def _relogin_message(result: Any) -> str:
    """对齐 Elaina：从 code/retcode/ret 和 message 判断是否需要重新扫码。"""
    if not isinstance(result, dict):
        return ""
    containers = [result]
    for key in ("data", "common", "res"):
        value = result.get(key)
        if isinstance(value, dict):
            containers.append(value)
    codes = {
        value
        for container in containers
        for key in ("code", "retcode", "ret")
        if isinstance((value := container.get(key)), int)
    }
    messages = [
        str(value)
        for container in containers
        for key in ("message", "msg")
        if (value := container.get(key))
    ]
    message = next((text for text in messages if "重新登录" in text or "登录已过期" in text), "")
    failed = result.get("success") is False or any(code != 0 for code in codes)
    if failed and (message or codes.intersection({10004, 30018})):
        return message or "登录已过期，请重新登录"
    return ""


class WebApiMixin:
    @staticmethod
    def _req_user_id() -> str:
        """WebUI 请求的账号归属：优先 query 参数 user_id，其次请求体，最后默认。

        WebUI 场景没有 QQ 用户身份，多账号隔离按「浏览器传入的 user_id」区分，
        不传时落到 _default，行为与单账号时一致。
        """
        try:
            uid = str(request.args.get("user_id") or "").strip()
            if uid:
                return uid
        except Exception:
            pass
        return store.DEFAULT_USER

    @staticmethod
    async def _req_user_id_async() -> str:
        uid = WebApiMixin._req_user_id()
        if uid != store.DEFAULT_USER:
            return uid
        try:
            if request.is_json:
                body = await request.json()
                if isinstance(body, dict):
                    return str(body.get("user_id") or "").strip() or store.DEFAULT_USER
        except Exception:
            pass
        return uid

    def _register_web_apis(self) -> None:
        prefix = f"/{PLUGIN_NAME}"
        routes: list[tuple[str, str, Callable, list[str]]] = [
            ("status", "登录状态", self.api_status, ["GET"]),
            ("login/start", "WebUI 获取登录二维码", self.api_login_start, ["POST"]),
            ("login/poll", "WebUI 轮询扫码状态", self.api_login_poll, ["GET"]),
            ("developers", "开发者主体列表", self.api_developers, ["GET"]),
            ("switch-developer", "切换开发者主体", self.api_switch_developer, ["POST"]),
            ("bots", "机器人列表", self.api_bots, ["GET"]),
            ("bind-bot", "选用机器人", self.api_bind_bot, ["POST"]),
            ("backend-dau", "后台报表DAU", self.api_backend_dau, ["GET"]),
            ("local-dau", "本地统计DAU", self.api_local_dau, ["GET"]),
            ("usage", "功能使用统计", self.api_usage, ["GET"]),
            ("usage/ai", "AI 分析使用行为", self.api_usage_ai, ["POST"]),
            ("logout", "清除登录", self.api_logout, ["POST"]),
            ("accounts", "账号列表", self.api_accounts, ["GET"]),
            ("accounts/switch", "切换账号", self.api_switch_account, ["POST"]),
            ("accounts/remove", "删除账号", self.api_remove_account, ["POST"]),
            ("overview", "数据总览", self.api_overview, ["GET"]),
            ("notifications", "平台通知", self.api_notifications, ["GET"]),
            ("whitelist", "IP 白名单", self.api_whitelist, ["GET"]),
            ("events", "事件订阅", self.api_events, ["GET"]),
            ("webhook", "回调配置", self.api_webhook_get, ["GET"]),
        ]
        for route, desc, handler, methods in routes:
            self.context.register_web_api(f"{prefix}/{route}", handler, methods, desc)

    @staticmethod
    async def api_accounts():
        """列出所有已登录账号（脱敏）。"""
        return jsonify({"success": True, "data": store.list_accounts(WebApiMixin._req_user_id())})

    @staticmethod
    async def api_switch_account():
        try:
            body = await request.json() if request.is_json else {}
        except Exception:
            body = {}
        key = str((body or {}).get("key") or "")
        if not key:
            return jsonify({"success": False, "error": "缺少账号 key"})
        ok = store.switch_account(key)
        return jsonify({"success": ok, "data": store.list_accounts(WebApiMixin._req_user_id())})

    @staticmethod
    async def api_remove_account():
        try:
            body = await request.json() if request.is_json else {}
        except Exception:
            body = {}
        key = str((body or {}).get("key") or "")
        if not key:
            return jsonify({"success": False, "error": "缺少账号 key"})
        ok = store.remove_account(key, WebApiMixin._req_user_id())
        return jsonify({"success": ok, "data": store.list_accounts(WebApiMixin._req_user_id())})

    # ── 对齐 Elaina 的开放平台能力 ──

    @staticmethod
    def _api_cred(appid: str = "") -> dict[str, str] | None:
        c = store.load_creds(WebApiMixin._req_user_id())
        if not c:
            return None
        return {
            "uin": c.get("uin", ""),
            "quid": str(c.get("developerId") or c.get("developer_id_lite", "")),
            "ticket": c.get("ticket") or c.get("qticket", ""),
            "appid": appid or str(c.get("appid") or c.get("bot_appid") or ""),
        }

    @staticmethod
    async def _ensure_appid(cred: dict[str, str]) -> str:
        """确保 cred 里有 appid：没有就自动取机器人列表的第一个。

        与群内 q机器人 的行为保持一致，避免 WebUI 首次打开时
        因为凭证里没存 appid 而报「缺少 AppID」。
        取到后写回凭证，后续请求不再重复查询。
        """
        if cred.get("appid"):
            return cred["appid"]
        try:
            res = await API.get_bot_list(
                uin=cred.get("uin", ""),
                quid=cred.get("quid", ""),
                ticket=cred.get("ticket", ""),
            )
            payload = res.get("data") if isinstance(res.get("data"), dict) else {}
            apps = payload.get("apps") or payload.get("app_list") or payload.get("list") or []
            if not apps:
                return ""
            first = str(
                apps[0].get("app_id") or apps[0].get("appId")
                or apps[0].get("appid") or apps[0].get("bot_appid") or ""
            )
            if not first:
                return ""
            cred["appid"] = first
            # 写回凭证（回退状态下的写会被 store 拦截，属预期）
            uid = WebApiMixin._req_user_id()
            saved = store.load_creds(uid)
            if saved:
                saved["appid"] = first
                store.save_creds(saved, uid)
            return first
        except Exception:
            return ""

    @staticmethod
    async def api_overview():
        """数据总览：近 N 天 DAU / 上行消息 / 群组 / 好友（对齐 Elaina botdata）。"""
        cred = WebApiMixin._api_cred(request.args.get("appid") or "")
        if not cred:
            return jsonify({"success": False, "error": "未登录开放平台"})
        if not cred["appid"]:
            await WebApiMixin._ensure_appid(cred)
        if not cred["appid"]:
            return jsonify({"success": False, "error": "缺少 AppID，请先选择机器人"})
        try:
            days = max(1, min(30, int(request.args.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        try:
            d1, d2, d3 = await asyncio.gather(
                API.get_bot_data(**cred, data_type=1),
                API.get_bot_data(**cred, data_type=2),
                API.get_bot_data(**cred, data_type=3),
            )
            msg_data = (d1.get("data") or {}).get("msg_data") or []
            group_data = (d2.get("data") or {}).get("group_data") or []
            friend_data = (d3.get("data") or {}).get("friend_data") or []
            n = min(days, len(msg_data), len(group_data), len(friend_data)) if msg_data else 0
            rows = []
            total_up_users = 0
            for i in range(n):
                m = msg_data[i] if i < len(msg_data) else {}
                g = group_data[i] if i < len(group_data) else {}
                f = friend_data[i] if i < len(friend_data) else {}
                up_users = int(m.get("上行消息人数", 0) or 0)
                total_up_users += up_users
                rows.append({
                    "date": m.get("报告日期", ""),
                    "up_messages": m.get("上行消息量", 0),
                    "up_users": up_users,
                    "down_messages": m.get("下行消息量", 0),
                    "total_messages": m.get("总消息量", 0),
                    "current_groups": g.get("现有群组", 0),
                    "new_groups": g.get("新增群组", 0),
                    "current_friends": f.get("现有好友数", 0),
                    "new_friends": f.get("新增好友数", 0),
                })
            latest = rows[0] if rows else {}
            return jsonify({"success": True, "data": {
                "avg_dau": round(total_up_users / n, 2) if n else 0,
                "total_up": sum(int(r["up_messages"] or 0) for r in rows),
                "current_groups": latest.get("current_groups", 0),
                "current_friends": latest.get("current_friends", 0),
                "rows": rows,
            }})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)})

    @staticmethod
    async def api_notifications():
        """平台通知（私信消息）。"""
        cred = WebApiMixin._api_cred()
        if not cred:
            return jsonify({"success": False, "error": "未登录开放平台"})
        try:
            res = await API.get_private_messages(
                uin=cred["uin"], quid=cred["quid"], ticket=cred["ticket"]
            )
            msgs = [
                {
                    "title": m.get("title", ""),
                    "content": m.get("content", ""),
                    "send_time": m.get("send_time", ""),
                    "type": m.get("type", ""),
                }
                for m in (res.get("messages") or [])[:20]
            ]
            return jsonify({"success": True, "data": msgs})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)})

    @staticmethod
    async def api_whitelist():
        """IP 白名单。"""
        cred = WebApiMixin._api_cred(request.args.get("appid") or "")
        if not cred:
            return jsonify({"success": False, "error": "未登录开放平台"})
        if not cred["appid"]:
            await WebApiMixin._ensure_appid(cred)
        if not cred["appid"]:
            return jsonify({"success": False, "error": "缺少 AppID"})
        try:
            res = await API.get_white_list(
                appid=cred["appid"], uin=cred["uin"],
                uid=cred["quid"], ticket=cred["ticket"],
            )
            raw = res.get("data") or res.get("ips") or []
            ips = [
                {
                    "ip": (x.get("ip", "") if isinstance(x, dict) else str(x)),
                    "description": (x.get("desc", "") if isinstance(x, dict) else ""),
                }
                for x in (raw if isinstance(raw, list) else [])
            ]
            return jsonify({"success": True, "data": ips})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)})

    @staticmethod
    async def api_events():
        """事件订阅列表。"""
        cred = WebApiMixin._api_cred(request.args.get("appid") or "")
        if not cred:
            return jsonify({"success": False, "error": "未登录开放平台"})
        if not cred["appid"]:
            await WebApiMixin._ensure_appid(cred)
        if not cred["appid"]:
            return jsonify({"success": False, "error": "缺少 AppID"})
        try:
            res = await API.get_event_list(
                appid=cred["appid"], uin=cred["uin"],
                uid=cred["quid"], ticket=cred["ticket"],
            )
            data = res.get("data") or {}
            events = data.get("events") if isinstance(data, dict) else None
            return jsonify({"success": True, "data": events or []})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)})

    @staticmethod
    async def api_webhook_get():
        """回调配置（当前地址）。"""
        cred = WebApiMixin._api_cred(request.args.get("appid") or "")
        if not cred:
            return jsonify({"success": False, "error": "未登录开放平台"})
        if not cred["appid"]:
            await WebApiMixin._ensure_appid(cred)
        if not cred["appid"]:
            return jsonify({"success": False, "error": "缺少 AppID"})
        try:
            getter = getattr(API, "get_webhook", None)
            if getter is None:
                return jsonify({"success": True, "data": {"url": "", "supported": False}})
            res = await getter(
                appid=cred["appid"], uin=cred["uin"],
                uid=cred["quid"], ticket=cred["ticket"],
            )
            data = res.get("data") or {}
            return jsonify({"success": True, "data": {
                "url": (data.get("url") if isinstance(data, dict) else "") or "",
                "supported": True,
            }})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)})

    @staticmethod
    async def api_status():
        return jsonify({"success": True, "data": store.masked_status(WebApiMixin._req_user_id())})

    @staticmethod
    async def api_login_start():
        """WebUI 内直接获取扫码登录二维码（只返回二维码图片，不返回凭证）。"""
        login = QQScanLogin(auto_select=True)
        res = await login.start()
        if res.get("status") == "failed" or not res.get("qr_image"):
            return jsonify({"success": False, "message": res.get("error") or "获取二维码失败"})
        _WEB_LOGIN["client"] = login
        return jsonify({"success": True, "data": {"qr_image": res["qr_image"]}})

    @staticmethod
    async def api_login_poll():
        """轮询 WebUI 扫码状态；扫码成功后写入本地凭证。"""
        login = _WEB_LOGIN.get("client")
        if not login:
            return jsonify({"success": False, "message": "没有进行中的登录，请先获取二维码"})
        res = await login.poll()
        status = res.get("status")
        if status == "selecting":
            # 与指令侧一致：静默选择第一个主体，不回显主体姓名/ID。
            devs = res.get("developers") or []
            first_id = str(devs[0].get("id") or "") if devs else ""
            if first_id:
                res = await login.select_developer(first_id)
                status = res.get("status")
        if status == "logged_in":
            # WebUI 扫码登录：写入 web_user 自己的账号池。
            # 若此前处于「回退显示别人凭证」状态，这里会产生独立副本，
            # 因此同时清掉回退来源的残留标记（保留原用户数据不动）。
            store.save_creds(res.get("creds") or {}, WebApiMixin._req_user_id(), explicit_login=True)
            _WEB_LOGIN.pop("client", None)
            return jsonify({"success": True, "data": {"status": "logged_in"}})
        if status == "failed":
            _WEB_LOGIN.pop("client", None)
            return jsonify({"success": False, "message": res.get("error") or "登录失败"})
        return jsonify({"success": True, "data": {"status": status or "waiting"}})

    @staticmethod
    async def api_developers():
        c = store.load_creds(WebApiMixin._req_user_id())
        if not store.v2_ready(c):
            return jsonify({"success": False, "message": "新版开放平台未授权，请重新扫码登录"})
        current = str(c.get("developerId") or c.get("developer_id_lite") or "")

        def pack(devs: list[dict]) -> dict:
            data = [
                {"index": i, "current": str(d.get("id") or "") == current}
                for i, d in enumerate(devs, 1)
            ]
            return {"success": True, "data": data}

        # 1) 登录时保存的主体缓存（多主体最可靠）
        cached = c.get("developers")
        if cached:
            try:
                arr = json.loads(cached) if isinstance(cached, str) else cached
                devs = [d for d in (arr or []) if isinstance(d, dict) and d.get("id")]
                if devs:
                    return jsonify(pack(devs))
            except (TypeError, ValueError):
                pass

        # 2) 接口查询
        res = await API.v2_request(
            "GET",
            "/api/v3/login/bopen/developer_list",
            cookie=_v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        relogin = _relogin_message(res)
        if relogin:
            return jsonify({"success": False, "message": relogin})
        meta = res.get("res") if isinstance(res, dict) else {}
        if isinstance(meta, dict) and meta.get("ret") not in (None, 0):
            # 接口不可用（如 ret=1001）：退化为当前凭证里的主体，不报错
            if current:
                return jsonify({"success": True, "data": [{"index": 1, "current": True}]})
            return jsonify({"success": False, "message": str(meta.get("msg") or "获取主体列表失败")})
        devs = parse_login_developers(res if isinstance(res, dict) else {})
        if not devs and current:
            devs = [{"id": current}]
        return jsonify(pack(devs))

    @staticmethod
    async def api_switch_developer():
        c = store.load_creds(WebApiMixin._req_user_id())
        if not store.v2_ready(c):
            return jsonify({"success": False, "message": "新版开放平台未授权，请重新扫码登录"})
        body = await request.get_json(silent=True) or {}
        try:
            index = int(body.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        res = await API.v2_request(
            "GET",
            "/api/v3/login/bopen/developer_list",
            cookie=_v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        relogin = _relogin_message(res)
        if relogin:
            return jsonify({"success": False, "message": relogin})
        devs = parse_login_developers(res if isinstance(res, dict) else {})
        if not (1 <= index <= len(devs)):
            return jsonify({"success": False, "message": "主体序号不存在"})
        developer_id = str(devs[index - 1].get("id") or "")
        switched, cookies = await API.v2_switch_developer(
            developer_id,
            cookie=_v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        ret = switched.get("ret") if isinstance(switched, dict) else -1
        if ret not in (None, 0):
            return jsonify({"success": False, "message": str(switched.get("msg") or "切换主体失败")})
        c.update({k: v for k, v in extract_login_creds(cookies).items() if v})
        c["developer_id_lite"] = developer_id
        c["developerId"] = developer_id
        if c.get("qticket"):
            c["ticket"] = c["qticket"]
        for key in ("appid", "app_id", "bot_appid", "bot_apps"):
            c.pop(key, None)
        store.save_creds(c, WebApiMixin._req_user_id())
        return jsonify({"success": True, "message": f"已切换到主体{index}"})

    @staticmethod
    async def api_logout():
        uid = WebApiMixin._req_user_id()
        raw = store._load_raw()
        own = ((raw.get("users") or {}).get(uid) or {}).get("accounts") or {}
        # 自己的账号池为空但界面显示已登录 → 说明是回退借用别人的凭证
        borrowed = not own and bool(store.load_creds(uid).get("uin"))
        if borrowed:
            return jsonify({
                "success": True,
                "borrowed": True,
                "message": "当前是借用群内登录状态，WebUI 没有自己的凭证",
            })
        store.clear_creds(uid)
        return jsonify({"success": True, "borrowed": False, "message": "已清除本地登录凭证"})

    @staticmethod
    async def api_bind_bot():
        """WebUI 选用机器人：把 appid 写进当前用户凭证。"""
        uid = WebApiMixin._req_user_id()
        c = store.load_creds(uid)
        if not c:
            return jsonify({"success": False, "message": "未登录"})
        body = await request.get_json(silent=True) or {}
        appid = str(body.get("appid") or "").strip()
        if not appid:
            return jsonify({"success": False, "message": "缺少 appid"})
        # 校验该 appid 属于当前凭证的机器人列表，避免随意写入
        try:
            apps = json.loads(c.get("bot_apps") or "[]")
        except (TypeError, ValueError):
            apps = []
        valid = {str(a.get("appid") or "") for a in apps if isinstance(a, dict)}
        if valid and appid not in valid:
            return jsonify({"success": False, "message": "该机器人不在当前主体下"})
        c["appid"] = appid
        store.save_creds(c, uid)
        return jsonify({"success": True, "appid": appid})

    @staticmethod
    async def api_bots():
        c = store.load_creds(WebApiMixin._req_user_id())
        if not store.creds_ready(WebApiMixin._req_user_id()):
            return jsonify({"success": False, "message": "未登录"})
        res = await API.get_bot_list(
            uin=c.get("uin", ""),
            quid=str(c.get("developerId") or c.get("developer_id_lite", "")),
            ticket=c.get("ticket") or c.get("qticket", ""),
        )
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        apps = payload.get("apps") or payload.get("app_list") or payload.get("list") or []
        if res.get("code") not in (0, None):
            relogin = _relogin_message(res)
            if relogin:
                return jsonify({"success": False, "message": relogin})
            apps = []
        if not apps and store.v2_ready(c):
            v2 = await API.v2_request(
                "POST",
                "/cgi-bin/v2/info/list_bots",
                cookie=_v2_cookie(c),
                skey=str(c.get("skey") or ""),
                data={
                    "developer_id": str(c.get("developerId") or c.get("developer_id_lite", "")),
                    "filter": {"create_remain": 1, "online_state": 1, "page_limit": 100},
                },
            )
            relogin = _relogin_message(v2)
            if relogin:
                return jsonify({"success": False, "message": relogin})
            data = v2.get("data") if isinstance(v2.get("data"), dict) else {}
            apps = [
                {
                    "app_id": b.get("bot_appid") or "",
                    "app_name": b.get("bot_name") or "未命名",
                    "status": "在线" if ((b.get("online_state") or {}).get("online_state") == 1) else "离线",
                }
                for b in (data.get("bots") or [])
            ]
        if not apps and res.get("code") not in (0, None):
            return jsonify({"success": False, "message": "获取机器人列表失败，请重新扫码登录"})
        data = [
            {
                "appid": str(a.get("app_id") or a.get("appId") or a.get("appid") or a.get("bot_appid") or ""),
                "name": a.get("app_name") or a.get("appName") or a.get("name") or a.get("bot_name") or "未命名",
                "status": a.get("statusDesc") or a.get("bot_status") or a.get("status") or "",
            }
            for a in apps
        ]
        c["bot_apps"] = json.dumps(data, ensure_ascii=False)
        if not str(c.get("appid") or ""):
            c["appid"] = next((x["appid"] for x in data if x["appid"]), "")
        store.save_creds(c, WebApiMixin._req_user_id())
        return jsonify({
            "success": True,
            "current_appid": str(c.get("appid") or ""),
            "data": data,
        })

    @staticmethod
    async def api_backend_dau():
        if not store.creds_ready(WebApiMixin._req_user_id()):
            return jsonify({"success": False, "message": "未登录"})
        args = request.args
        try:
            days = max(1, min(30, int(args.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        c = store.load_creds(WebApiMixin._req_user_id())
        wanted = str(args.get("appid") or "").strip()
        if wanted and wanted != str(c.get("appid") or ""):
            c["appid"] = wanted
            store.save_creds(c, WebApiMixin._req_user_id())
        cred = {
            "uin": c.get("uin", ""),
            "quid": str(c.get("developerId") or c.get("developer_id_lite", "")),
            "ticket": c.get("ticket") or c.get("qticket", ""),
            "appid": wanted or str(c.get("appid") or c.get("bot_appid") or ""),
        }
        if not cred["appid"]:
            bots = await API.get_bot_list(uin=cred["uin"], quid=cred["quid"], ticket=cred["ticket"])
            payload = bots.get("data") if isinstance(bots.get("data"), dict) else {}
            for a in payload.get("apps") or []:
                appid = str(a.get("app_id") or a.get("appId") or a.get("appid") or a.get("bot_appid") or "")
                if appid:
                    cred["appid"] = appid
                    c["appid"] = appid
                    store.save_creds(c, WebApiMixin._req_user_id())
                    break
        d1, d2, d3 = await __import__("asyncio").gather(
            API.get_bot_data(**cred, data_type=1),
            API.get_bot_data(**cred, data_type=2),
            API.get_bot_data(**cred, data_type=3),
        )
        msg = d1.get("data", {}).get("msg_data", [])
        grp = d2.get("data", {}).get("group_data", [])
        fri = d3.get("data", {}).get("friend_data", [])
        n = min(len(msg), len(grp), len(fri), days)
        rows = []
        for i in range(n - 1, -1, -1):
            m, g, f = msg[i], grp[i], fri[i]
            rows.append({
                "date": str(m.get("报告日期", "")),
                "dau": m.get("上行消息人数", "0"),
                "messages": m.get("总消息量", "0"),
                "groups": g.get("现有群组", "0"),
                "friends": f.get("现有好友数", "0"),
            })
        return jsonify({
            "success": True,
            "source": "QQ开放平台运营数据",
            "appid": cred["appid"],
            "bot_name": _bot_name(c, cred["appid"]),
            "data": rows,
        })

    @staticmethod
    async def api_local_dau():
        try:
            days = max(1, min(90, int(request.args.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        return jsonify({"success": True, "source": "本插件本地消息事件统计", "data": store.local_dau(days)})

    @staticmethod
    async def api_usage():
        try:
            days = max(1, min(90, int(request.args.get("days", 7))))
        except (TypeError, ValueError):
            days = 7
        # 注意：这里是 staticmethod，没有 self，指令表由 store 自行从注册表取；
        # 取不到时退化为「只显示有记录的指令」，不会让整个接口报错。
        return jsonify({"success": True, "source": "本插件指令/按钮调用计数", "data": store.usage_stats(days)})

    async def api_usage_ai(self):
        """把统计结果交给当前对话模型，返回行为分析文本"""
        import json as _json
        try:
            body = await request.json() if request.is_json else {}
        except Exception:
            body = {}
        try:
            days = max(1, min(90, int((body or {}).get("days", 7))))
        except (TypeError, ValueError):
            days = 7

        stats = store.usage_stats(days, self._registered_command_list())
        if not stats.get("ranking"):
            return jsonify({"success": False, "error": "暂无数据可分析"})

        compact = {
            "days": days,
            "total": stats.get("total"),
            "total_users": stats.get("total_users"),
            "repeat_users": stats.get("repeat_users"),
            "peak_hour": stats.get("peak_hour"),
            "peak_weekday": stats.get("peak_weekday"),
            "channels": stats.get("channels"),
            "trend": [t["count"] for t in (stats.get("trend") or [])],
            "hourly": {k: v for k, v in (stats.get("hourly") or {}).items() if v},
            "weekday": {k: v for k, v in (stats.get("weekday") or {}).items() if v},
            "ranking": [
                {"cmd": r["command"], "total": r["total"], "users": r["users"]}
                for r in (stats.get("ranking") or [])[:12]
            ],
            "active_users": [
                {"id": u["short"], "n": u["count"], "cmds": u["distinct_commands"]}
                for u in (stats.get("active_users") or [])[:8]
            ],
        }
        prompt = (
            "你是数据分析助手。下面是 QQ 机器人最近的用户使用统计（JSON）。\n"
            "请分析用户的使用行为模式，用简洁中文输出：\n"
            "1. 整体活跃度（结合趋势、峰值时段、星期分布）\n"
            "2. 热门与冷门功能，以及冷门可能的原因\n"
            "3. 用户行为特征（重度用户 vs 尝鲜用户、复访率说明什么）\n"
            "4. 3-5 条可执行的优化建议\n"
            "要求：直接给结论，不要复述原始数字，建议要具体可落地。\n\n"
            f"数据：\n{_json.dumps(compact, ensure_ascii=False, separators=(',', ':'))}"
        )
        try:
            provider_id = await self.context.get_current_chat_provider_id(
                body.get("umo") if isinstance(body, dict) else None
            )
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                system_prompt="你是数据分析助手，输出简洁直接的中文分析，不要客套话。",
            )
            text = (getattr(resp, "completion_text", "") or "").strip()
            return jsonify({"success": True, "text": text or "模型没有返回内容"})
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)[:300]})
