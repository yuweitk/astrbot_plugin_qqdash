"""QQDash — QQ 开放平台后台管理 + DAU 统计 + Markdown 调试插件。

所有后台操作走 QQ 开放平台管理端 CGI，凭证由扫码登录获取后仅存本地，
指令与 Web API 返回内容一律脱敏，聊天中绝不出现 ticket/skey 等凭证。
        """
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.platform.astr_message_event import MessageSesion

from .core import store
from .core.buttons import build_keyboard, group_buttons
from .core.qq_api import QQBotAPI
from .core.qmd import QQMarkdownSender, supports_markdown
from .core.scan_login import QQScanLogin, extract_login_creds, parse_login_developers

from .web_api import WebApiMixin

PLUGIN_NAME = "astrbot_plugin_qqdash"

API = QQBotAPI()


class QQDashPlugin(WebApiMixin, Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.md_sender = QQMarkdownSender()
        self._login_clients: dict[str, QQScanLogin] = {}
        self._register_web_apis()

    # ── 工具 ──

    def _track(self, event: AstrMessageEvent, name: str) -> None:
        try:
            store.track_command(
                name,
                str(event.get_sender_id()),
                group_id=self._group_id(event),
                channel=self._channel(event),
            )
        except Exception:
            pass

    @staticmethod
    def _group_id(event: AstrMessageEvent) -> str:
        """取群 ID；私聊返回空串"""
        try:
            mo = getattr(event, "message_obj", None)
            if mo is None:
                return ""
            gid = getattr(mo, "group_id", "") or ""
            if not gid:
                raw = getattr(mo, "raw_message", None)
                gid = getattr(raw, "group_openid", "") or ""
            return str(gid or "")
        except Exception:
            return ""

    @staticmethod
    def _channel(event: AstrMessageEvent) -> str:
        """会话类型：group / private"""
        try:
            mo = getattr(event, "message_obj", None)
            if mo is None:
                return ""
            raw = getattr(mo, "raw_message", None)
            if raw is not None and getattr(raw, "group_openid", None):
                return "group"
            if getattr(mo, "group_id", None):
                return "group"
            return "private"
        except Exception:
            return ""

    @staticmethod
    def _registered_commands() -> dict[str, str]:
        """返回所有插件已注册的命令/别名 -> 所属模块。"""
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star_handler import star_handlers_registry

        result: dict[str, str] = {}
        for handler in star_handlers_registry:
            if not getattr(handler, "enabled", True):
                continue
            module = str(getattr(handler, "handler_module_path", "") or "")
            for flt in getattr(handler, "event_filters", []) or []:
                if isinstance(flt, CommandFilter):
                    for name in flt.get_complete_command_names():
                        if name:
                            result.setdefault(str(name), module)
        return result

    def _track_global_command(self, event: AstrMessageEvent) -> None:
        """记录其他插件指令；QQDash 自己的指令仍由原有 _track 记录。"""
        try:
            parts = [
                str(getattr(part, "text", "") or "")
                for part in event.get_messages()
                if isinstance(part, Plain)
            ]
            text = "".join(parts).strip() or event.get_message_str().strip()
            consumed = ""
            try:
                consumed = str(event.get_extra("_consumed_wake_prefix") or "")
            except Exception:
                pass
            if consumed and text.startswith(consumed):
                text = text[len(consumed) :]
            text = re.sub(r"\s+", " ", text)
            text = re.sub(r"^\[At:[^\]]+\]\s*", "", text)
            text = re.sub(r"^@\S+\s*", "", text)
            text = re.sub(r"^[/#／!！.。]+\s*", "", text).strip()
            if not text:
                return
            commands = self._registered_commands()
            for name in sorted(commands, key=len, reverse=True):
                if text == name or text.startswith(name + " "):
                    module = commands.get(name, "")
                    if "astrbot_plugin_qqdash" in module:
                        return
                    store.track_command(name, str(event.get_sender_id()))
                    return
        except Exception:
            pass

    @staticmethod
    def _mention(event: AstrMessageEvent) -> str:
        try:
            return f"<@{event.get_sender_id()}>"
        except Exception:
            return ""

    @staticmethod
    def _creds() -> dict[str, Any]:
        return store.load_creds()

    @staticmethod
    def _cred_args() -> dict[str, str]:
        c = store.load_creds()
        return {
            "uin": c.get("uin", ""),
            "quid": str(c.get("developerId") or c.get("developer_id_lite", "")),
            "ticket": c.get("ticket") or c.get("qticket", ""),
            "appid": str(c.get("appid") or c.get("bot_appid") or ""),
        }

    @staticmethod
    def _v2_cookie(c: dict[str, Any]) -> str:
        """按 Elaina 的方式拼接新版开放平台 Cookie。"""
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

    async def _developers(self) -> list[dict[str, Any]]:
        """读取可切换的开发者主体（仅本机映射，不回显姓名/ID）。"""
        c = self._creds()
        res = await API.v2_request(
            "GET",
            "/api/v3/login/bopen/developer_list",
            cookie=self._v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        meta = res.get("res") if isinstance(res, dict) else {}
        if isinstance(meta, dict) and meta.get("ret") not in (None, 0):
            return []
        return parse_login_developers(res if isinstance(res, dict) else {})

    async def _switch_developer(self, developer_id: str) -> dict[str, Any]:
        """切换开发者主体并更新本地凭证；切换后清空机器人绑定。"""
        c = self._creds()
        devs = await self._developers()
        if developer_id not in {str(d.get("id") or "") for d in devs}:
            return {"ok": False, "error": "主体序号不存在"}
        res, cookies = await API.v2_switch_developer(
            developer_id,
            cookie=self._v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        ret = res.get("ret") if isinstance(res, dict) else -1
        if ret not in (None, 0):
            return {"ok": False, "error": str(res.get("msg") or "切换主体失败")}
        c.update({k: v for k, v in extract_login_creds(cookies).items() if v})
        c["developer_id_lite"] = developer_id
        c["developerId"] = developer_id
        if c.get("qticket"):
            c["ticket"] = c["qticket"]
        for key in ("appid", "app_id", "bot_appid", "bot_apps"):
            c.pop(key, None)
        store.save_creds(c)
        return {"ok": True}

    @staticmethod
    def _bot_apps() -> list[dict[str, Any]]:
        try:
            raw = store.load_creds().get("bot_apps") or "[]"
            apps = json.loads(raw) if isinstance(raw, str) else raw
            return apps if isinstance(apps, list) else []
        except (TypeError, ValueError):
            return []

    @staticmethod
    def _save_bot_apps(apps: list[dict[str, Any]]) -> None:
        c = store.load_creds()
        c["bot_apps"] = json.dumps(apps, ensure_ascii=False)
        store.save_creds(c)

    @staticmethod
    def _bot_name(appid: str) -> str:
        appid = str(appid or "")
        for a in QQDashPlugin._bot_apps():
            if str(a.get("appid") or "") == appid:
                return str(a.get("name") or "未命名")
        return ""

    async def _send_md(self, event: AstrMessageEvent, content: str, buttons: list[list[dict]] | None = None) -> None:
        """QQ 官方走 markdown+按钮，其他平台退化为纯文本。"""
        if supports_markdown(event):
            kb = self._keyboard(buttons)
            try:
                await self.md_sender.send(event, content, kb)
                return
            except Exception as e:
                logger.warning(f"[QQDash] markdown 发送失败，回退纯文本: {e}")
        chain = [Plain(content)]
        if buttons:
            flat = [b for row in buttons for b in row]
            chain.append(Plain("\n" + " | ".join(str(b.get("label", b.get("text", ""))) for b in flat)))
        await event.send(MessageChain(chain))

    @staticmethod
    def _btn(text: str, callback: str, row: int = 1, style: str = "primary") -> dict[str, Any]:
        """按钮定义（build_keyboard 格式）。点击后由框架发回 qqdash_action <callback>"""
        return {
            "label": text,
            "id": callback.replace("qdash_", ""),
            "row": row,
            "style": style,
            "action": "callback",
            "value": callback,
        }

    def _keyboard(self, buttons: list[list[dict]] | None) -> dict[str, Any] | None:
        if not buttons:
            return None
        return build_keyboard(buttons, callback_prefix="qdash")

    async def _require_login(self, event: AstrMessageEvent) -> bool:
        if store.creds_ready():
            return True
        await self._send_md(event, self._mention(event) + "\n❌ 尚未登录 QQ 开放平台\n请先发送 `q登录` 扫码", [[self._btn("扫码登录", "qdash_login", 1)]])
        return False

    # ── 登录 ──

    @filter.command("q登录")
    async def cmd_login(self, event: AstrMessageEvent):
        self._track(event, "q登录")
        """生成 QQ 开放平台扫码登录二维码"""
        user_id = str(event.get_sender_id())
        login = QQScanLogin(auto_select=True)
        res = await login.start()
        if res.get("status") == "failed" or not res.get("qr_image"):
            await self._send_md(event, self._mention(event) + f"\n❌ 获取二维码失败：{res.get('error', '未知错误')}")
            return
        self._login_clients[user_id] = login
        store.put_task(user_id, {"login_id": login.login_id, "created": asyncio.get_event_loop().time()})
        # 二维码 base64 落临时文件发图（只含二维码，不含凭证）
        raw = res["qr_image"].split(",")[-1]
        png = base64.b64decode(raw)
        fd, path = tempfile.mkstemp(suffix=".png")
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        await event.send(MessageChain([
            Plain(self._mention(event) + "\n请用手机 QQ 扫描二维码登录 QQ 开放平台\n（二维码 5 分钟内有效）"),
            Image.fromFileSystem(path),
        ]))
        os.unlink(path)
        # 扫完不用打字：直接点按钮完成确认
        await self._send_md(
            event,
            self._mention(event) + "\n扫完后点下面的按钮即可（不用发指令）",
            [
                [self._btn("✅ 我扫完了", "qdash_confirm", 1)],
                [self._btn("🔄 重新出码", "qdash_login", 2)],
            ],
        )

    @filter.command("QQ开放平台")
    async def cmd_openplatform(self, event: AstrMessageEvent):
        self._track(event, "QQ开放平台")
        s = store.masked_status()
        head = self._mention(event) + "\n🛠️ **QQ 开放平台控制台**\n> 全部可点按钮操作，不需要打字"
        if s.get("logged_in"):
            head += f"\n✅ 已登录 · 当前绑定：{s.get('appid') or '未绑定'}"
        else:
            head += "\n🔓 未登录，先点「扫码登录」"
        buttons = [
            [
                self._btn("扫码登录", "qdash_login", 1),
                self._btn("登录状态", "qdash_status", 1),
                self._btn("主体列表", "qdash_developers", 1),
            ],
            [
                self._btn("切换主体", "qdash_switch_dev_tip", 1),
                self._btn("机器人", "qdash_bots", 1),
                self._btn("切机器人", "qdash_switch_bot_tip", 1),
            ],
            [
                self._btn("后台DAU", "qdash_dau", 1),
                self._btn("30天", "qdash_dau30", 1),
                self._btn("本地DAU", "qdash_localdau", 1),
            ],
            [
                self._btn("DAU对比", "qdash_compare", 1),
                self._btn("统计", "qdash_usage", 1),
                self._btn("MD测试", "qdash_md_tip", 1),
            ],
            [
                self._btn("确认登录", "qdash_confirm_tip", 1),
                self._btn("登出", "qdash_logout", 1),
            ],
        ]
        await self._send_md(event, head, buttons)

    @filter.command("qq开放平台")
    async def cmd_openplatform_lower(self, event: AstrMessageEvent):
        await self.cmd_openplatform(event)

    @filter.command("q状态")
    async def cmd_status(self, event: AstrMessageEvent):
        self._track(event, "q状态")
        s = store.masked_status()
        if not s.get("logged_in"):
            text = self._mention(event) + "\n🔓 未登录\n发送 `q登录` 扫码"
            buttons = [[self._btn("扫码登录", "qdash_login", 1)]]
        else:
            text = (
                self._mention(event) + "\n✅ 已登录 QQ 开放平台\n"
                f"UIN：{s['uin']}\n开发者：{s['developer_id']}\n"
                f"绑定 AppID：{s['appid'] or '未绑定'}\n登录时间：{s['saved_at']}"
            )
            buttons = [[
                self._btn("机器人列表", "qdash_bots", 1),
                self._btn("后台DAU", "qdash_dau", 1),
                self._btn("刷新登录", "qdash_login", 2),
            ]]
        await self._send_md(event, text, buttons)

    @filter.command("q主体列表")
    async def cmd_developer_list(self, event: AstrMessageEvent):
        self._track(event, "q主体列表")
        if not store.creds_ready():
            await self._send_md(event, self._mention(event) + "\n❌ 尚未登录，请先 `q登录`")
            return
        devs = await self._developers()
        if not devs:
            await self._send_md(event, self._mention(event) + "\n❌ 获取主体列表失败，请重新登录")
            return
        c = self._creds()
        current = str(c.get("developerId") or c.get("developer_id_lite") or "")
        lines = [self._mention(event) + "\n📋 开发者主体（仅显示本机序号）"]
        for i, d in enumerate(devs, 1):
            mark = " ✅当前" if str(d.get("id") or "") == current else ""
            lines.append(f"- {i}. 主体{i}{mark}")
        lines.append("\n直接点下面的按钮切换，不用打字")
        # 每个主体一个按钮，点了就切
        rows = [
            [self._btn(
                f"{i}. 主体{i}{' ✅' if str(d.get('id') or '') == current else ''}",
                f"qdash_dev_{i}",
                1,
                style="primary" if str(d.get("id") or "") == current else "default",
            )]
            for i, d in enumerate(devs[:10], 1)
        ]
        await self._send_md(event, "\n".join(lines), rows)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("q切换主体")
    async def cmd_switch_developer(self, event: AstrMessageEvent):
        self._track(event, "q切换主体")
        if not store.creds_ready():
            await self._send_md(event, self._mention(event) + "\n❌ 尚未登录，请先 `q登录`")
            return
        arg = event.message_str.strip().replace("q切换主体", "").strip()
        if not arg.isdigit():
            await self._send_md(
                event,
                self._mention(event) + "\n点下面按钮选主体",
                [[self._btn("📋 主体列表", "qdash_developers", 1)]],
            )
            return
        devs = await self._developers()
        idx = int(arg) - 1
        if not (0 <= idx < len(devs)):
            await self._send_md(event, self._mention(event) + "\n❌ 主体序号不存在")
            return
        res = await self._switch_developer(str(devs[idx].get("id") or ""))
        if not res.get("ok"):
            await self._send_md(event, self._mention(event) + f"\n❌ {res.get('error', '切换失败')}")
            return
        await self._send_md(
            event,
            self._mention(event) + f"\n✅ 已切换到主体{idx + 1}（本机映射，不显示名称/ID）\n机器人绑定已清空，点下面按钮重新拉取",
            [[self._btn("机器人列表", "qdash_bots", 1)]],
        )

    @filter.command("q确认登录")
    async def cmd_confirm_login(self, event: AstrMessageEvent):
        self._track(event, "q确认登录")
        """扫码后确认登录（支持序号，但不回显主体姓名/ID）"""
        user_id = str(event.get_sender_id())
        login = self._login_clients.get(user_id)
        if not login:
            await self._confirm_by_stored_creds(event)
            return
        arg = event.message_str.strip().replace("q确认登录", "").strip()
        if arg:
            # 允许用序号选择主体；序号只在本机映射，绝不回显主体姓名/ID。
            if arg.isdigit() and getattr(login, "developers", None):
                idx = int(arg) - 1
                if 0 <= idx < len(login.developers):
                    arg = str(login.developers[idx].get("id") or "")
                else:
                    await self._send_md(event, self._mention(event) + "\n❌ 主体序号不存在")
                    return
            res = await login.select_developer(arg)
        else:
            res = await login.poll()
        status = res.get("status")
        if status == "selecting":
            # 隐私优先：不再展示主体姓名/ID，静默选择第一个主体。
            devs = res.get("developers") or []
            first_id = str(devs[0].get("id") or "") if devs else ""
            if first_id:
                res = await login.select_developer(first_id)
                status = res.get("status")
        if status == "logged_in":
            store.save_creds(res.get("creds") or {})
            self._login_clients.pop(user_id, None)
            store.pop_task(user_id)
            await self._send_md(event, self._mention(event) + "\n✅ 登录成功，凭证已保存在服务器本地", [[self._btn("查看机器人", "qdash_bots", 1)]])
        elif status == "failed":
            self._login_clients.pop(user_id, None)
            await self._send_md(event, self._mention(event) + f"\n❌ 登录失败：{res.get('error', '未知错误')}")
        else:
            await self._send_md(
                event,
                self._mention(event) + "\n⏳ 等待扫码确认中，扫完后点按钮",
                [
                    [self._btn("✅ 我扫完了", "qdash_confirm", 1)],
                    [self._btn("🔄 重新出码", "qdash_login", 2)],
                ],
            )

    async def _confirm_by_stored_creds(self, event: AstrMessageEvent) -> None:
        """没有进行中的扫码会话时，尝试用已保存的凭据直接确认。

        常见场景：扫码已完成、进程重启过，内存里的 login 对象丢了，
        但 credentials.json 已经写好。这时不该让用户重新扫码。
        """
        if not store.creds_ready():
            await self._send_md(
                event,
                self._mention(event) + "\n❌ 还没有登录记录，先扫码",
                [[self._btn("📷 扫码登录", "qdash_login", 1)]],
            )
            return
        apps = self._fetch_bot_apps()
        if apps:
            await self._send_md(
                event,
                self._mention(event) + "\n✅ 已经是登录状态，凭证在本机",
                [
                    [self._btn("🤖 机器人列表", "qdash_bots", 1)],
                    [self._btn("📋 主体列表", "qdash_developers", 2)],
                ],
            )
            return
        await self._send_md(
            event,
            self._mention(event) + "\n⚠️ 本地有凭据但拉不到机器人，登录态可能已失效",
            [
                [self._btn("📷 重新扫码", "qdash_login", 1)],
                [self._btn("📋 主体列表", "qdash_developers", 2)],
            ],
        )

    def _fetch_bot_apps(self) -> list[dict[str, Any]]:
        """取本地缓存的机器人列表（用于判断是否已有可用登录态）"""
        try:
            return self._bot_apps()
        except Exception:
            return []

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("q登出")
    async def cmd_logout(self, event: AstrMessageEvent):
        self._track(event, "q登出")
        store.clear_creds()
        self._login_clients.clear()
        await self._send_md(event, self._mention(event) + "\n✅ 已清除本地登录凭证")

    # ── 广播（仅 WebUI 调用） ──

    async def _collect_broadcast_targets(self) -> tuple[list[str], list[str], dict[str, Any]]:
        """收集本地已记录、可主动发送的 QQ 官方会话。

        数据来源与会话页/发送者页一致：历史会话 + 已知发送者 UMO。
        只保留当前已加载的 QQ 官方机器人平台，避免把 WebChat 等会话算进来。
        """
        platforms: dict[str, Any] = {}
        for platform in self.context.platform_manager.platform_insts:
            try:
                meta = platform.meta()
            except Exception:
                continue
            if meta.name in ("qq_official", "qq_official_webhook"):
                platforms[str(meta.id)] = platform

        umos: set[str] = set()
        db = self.context.get_db()
        try:
            conversations = await db.get_conversations()
            for conversation in conversations:
                umo = str(
                    getattr(conversation, "user_id", "")
                    or getattr(conversation, "umo", "")
                    or ""
                )
                if umo:
                    umos.add(umo)
        except Exception:
            logger.debug("[QQDash] 读取会话表失败", exc_info=True)
        try:
            rows = await db.get_umo_senders(limit=5000)
            for row in rows:
                sender = row[0] if isinstance(row, tuple) else row
                umo = str(getattr(sender, "umo", "") or "")
                if umo:
                    umos.add(umo)
        except Exception:
            logger.debug("[QQDash] 读取发送者表失败", exc_info=True)

        users: set[str] = set()
        groups: set[str] = set()
        for umo in umos:
            parts = umo.split(":", 2)
            if len(parts) != 3:
                continue
            platform_id, message_type, _ = parts
            if platform_id not in platforms:
                continue
            if message_type in ("FriendMessage", "private"):
                users.add(umo)
            elif message_type in ("GroupMessage", "group"):
                groups.add(umo)
        return sorted(users), sorted(groups), platforms

    @staticmethod
    def _mask_broadcast_umo(umo: str) -> str:
        parts = str(umo or "").split(":", 2)
        sid = parts[2] if len(parts) == 3 else str(umo or "")
        return f"{sid[:4]}****{sid[-4:]}" if len(sid) > 8 else "****"

    async def broadcast_targets(self) -> dict[str, Any]:
        users, groups, _ = await self._collect_broadcast_targets()
        return {
            "users": len(users),
            "groups": len(groups),
            "total": len(users) + len(groups),
            "samples": {
                "users": [self._mask_broadcast_umo(x) for x in users[:5]],
                "groups": [self._mask_broadcast_umo(x) for x in groups[:5]],
            },
        }

    # 按钮动作类型，与 astrbot_plugin_qqofficial_buttons/core/models.py 保持一致
    BC_ACTION_TYPES = {"callback_command", "link", "command", "input", "send_text", "callback_text"}

    @staticmethod
    def _broadcast_rows(buttons: Any) -> list[Any]:
        """把 WebUI 拼好的按钮转成 ActionRow 列表。

        数据结构复用 astrbot_plugin_qqofficial_buttons 的 preset["rows"]：
          {"id","label","visited_label","style","action":{"type","value"},"permission":{...}}
        每行最多 3 个按钮，超出自动换行。
        """
        if not buttons:
            return []
        try:
            from astrbot.api.message_components import ActionRow, Button
        except Exception as exc:
            logger.warning(f"[QQDash] 按钮组件不可用：{exc}")
            return []

        valid = []
        for i, b in enumerate(buttons if isinstance(buttons, list) else []):
            if not isinstance(b, dict):
                continue
            label = str(b.get("label") or "").strip()[:20]
            action = b.get("action") or {}
            action_type = str(action.get("type") or "callback_command").strip()
            value = str(action.get("value") or "").strip()
            if not label or not value:
                continue
            if action_type not in QQDashPlugin.BC_ACTION_TYPES:
                action_type = "callback_command"
            # link 必须是 https
            if action_type == "link" and not value.lower().startswith("https://"):
                logger.warning(f"[QQDash] 广播按钮链接必须是 https，已跳过：{value[:40]}")
                continue
            style_num = int(b.get("style") or 1)
            style = (
                Button.Style.PRIMARY if style_num == 1
                else Button.Style.DANGER if style_num == 3
                else Button.Style.DEFAULT
            )
            data = {"c": value, "t": action_type}
            valid.append(
                Button(id=str(b.get("id") or f"bc{i}")[:48], label=label,
                       action=Button.CallbackAction(data=data), style=style)
            )

        rows: list[Any] = []
        for i in range(0, len(valid), 3):
            chunk = valid[i : i + 3]
            if chunk:
                rows.append(ActionRow(buttons=chunk))
        return rows

    async def broadcast_send(
        self,
        content: str,
        include_users: bool = True,
        include_groups: bool = True,
        buttons: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        content = str(content or "").strip()
        if not content and not buttons:
            return {"ok": False, "error": "广播内容为空"}
        if len(content) > 4500:
            return {"ok": False, "error": "内容超过 4500 字，请拆分后再发"}

        users, groups, platforms = await self._collect_broadcast_targets()
        targets = (users if include_users else []) + (groups if include_groups else [])
        if not targets:
            return {"ok": False, "error": "没有可发送的已知用户或群"}

        sem = asyncio.Semaphore(3)

        async def send_one(umo: str) -> tuple[bool, str]:
            async with sem:
                try:
                    session = MessageSesion.from_str(umo)
                    platform = platforms.get(session.platform_name)
                    if platform is None:
                        return False, "平台未加载"
                    if str(session.message_type.value) == "GroupMessage":
                        sid = str(session.session_id)
                        stripped = sid.rsplit("_", 1)[-1]
                        scene = getattr(platform, "_session_scene", None)
                        if isinstance(scene, dict):
                            scene[stripped] = "group"
                            scene[sid] = "group"
                        setattr(platform, "_allow_group_proactive_send", True)
                    chain = MessageChain([Plain(content)])
                    try:
                        chain.use_markdown_ = True
                    except Exception:
                        pass
                    # 附带内联按钮（如果有）
                    for row in self._broadcast_rows(buttons):
                        chain.chain.append(row)
                    await platform.send_by_session(session, chain)
                    return True, ""
                except Exception as e:
                    return False, f"{type(e).__name__}: {e}"
                finally:
                    await asyncio.sleep(0.25)

        results = await asyncio.gather(*(send_one(umo) for umo in targets))
        sent = sum(1 for ok, _ in results if ok)
        errors = [message for ok, message in results if not ok]
        return {
            "ok": True,
            "total": len(targets),
            "sent": sent,
            "failed": len(targets) - sent,
            "errors": errors[:5],
        }

    # ── 后台数据 ──

    async def _fetch_bot_data(self, days: int, appid: str | None = None) -> dict[str, Any]:
        cred = self._cred_args()
        if appid:
            cred["appid"] = str(appid)
        if not cred.get("appid"):
            # 未先点「查看机器人」时，自动补一次 AppID，避免 DAU 因空参数失败。
            bots = await API.get_bot_list(uin=cred["uin"], quid=cred["quid"], ticket=cred["ticket"])
            payload = bots.get("data") if isinstance(bots.get("data"), dict) else {}
            for a in payload.get("apps") or []:
                appid = str(a.get("app_id") or a.get("appId") or a.get("appid") or a.get("bot_appid") or "")
                if appid:
                    cred["appid"] = appid
                    saved = store.load_creds()
                    saved["appid"] = appid
                    store.save_creds(saved)
                    break
        d1, d2, d3 = await asyncio.gather(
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
                "up_msgs": m.get("上行消息量", "0"),
                "down_msgs": m.get("下行消息量", "0"),
                "total_msgs": m.get("总消息量", "0"),
                "groups": g.get("现有群组", "0"),
                "used_groups": g.get("已使用群组", "0"),
                "friends": f.get("现有好友数", "0"),
                "used_friends": f.get("已使用好友数", "0"),
            })
        return {"rows": rows, "error": next((x.get("msg") for x in (d1, d2, d3) if x.get("retcode", 0) != 0), None)}

    @filter.command("q机器人")
    async def cmd_bots(self, event: AstrMessageEvent):
        self._track(event, "q机器人")
        if not await self._require_login(event):
            return
        cred = self._cred_args()
        res = await API.get_bot_list(uin=cred["uin"], quid=cred["quid"], ticket=cred["ticket"])
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        apps = payload.get("apps") or payload.get("app_list") or payload.get("list") or []
        if res.get("code") not in (0, None):
            await self._send_md(event, self._mention(event) + "\n❌ 获取机器人列表失败，登录态可能已失效，请重新 `q登录`")
            return
        if not apps:
            # 新主体在旧通道可能查不到机器人，按 Elaina 的方式补一次 v2 列表。
            saved = store.load_creds()
            v2 = await API.v2_request(
                "POST",
                "/cgi-bin/v2/info/list_bots",
                cookie=self._v2_cookie(saved),
                skey=str(saved.get("skey") or ""),
                data={
                    "developer_id": cred["quid"],
                    "filter": {"create_remain": 1, "online_state": 1, "page_limit": 100},
                },
            )
            data = v2.get("data") if isinstance(v2.get("data"), dict) else {}
            bots = data.get("bots") or []
            apps = [
                {
                    "app_id": b.get("bot_appid") or "",
                    "app_name": b.get("bot_name") or "未命名",
                    "status": "在线" if ((b.get("online_state") or {}).get("online_state") == 1) else "离线",
                }
                for b in bots
            ]
        if not apps:
            await self._send_md(event, self._mention(event) + "\n❌ 当前开发者主体下没有机器人，不是登录失效\n请确认是否切错主体；可用 `q主体列表` 查看，再 `q切换主体 <序号>` 切回")
            return
        lines = [self._mention(event) + f"\n🤖 开放平台机器人（共 {len(apps)} 个）"]
        saved = store.load_creds()
        saved_appid = str(saved.get("appid") or "")
        first_appid = ""
        bot_apps: list[dict[str, Any]] = []
        buttons: list[dict[str, Any]] = []
        for idx, a in enumerate(apps[:20], 1):
            appid = str(a.get("app_id") or a.get("appId") or a.get("appid") or a.get("bot_appid") or "")
            name = str(a.get("app_name") or a.get("appName") or a.get("name") or a.get("bot_name") or "未命名")
            status = a.get("bot_status") or a.get("status") or a.get("statusDesc") or ""
            if appid and not first_appid:
                first_appid = appid
            bot_apps.append({"appid": appid, "name": name, "status": str(status)})
            mark = " ✅当前" if appid and appid == saved_appid else ""
            suffix = f" · {status}" if status else ""
            lines.append(f"- {idx}. **{name}** `{appid}`{suffix}{mark}")
            buttons.append(self._btn(
                f"{idx}. DAU·{name[:6]}",
                f"qdash_bot_{idx}",
                row=idx,
                style="primary" if appid and appid == saved_appid else "default",
            ))
        if first_appid and not saved_appid:
            saved["appid"] = first_appid
            # 注意：必须先更新 saved 里的 appid，再统一写一次，
            # 不能先 _save_bot_apps 再用旧 saved 整体覆盖——那会把刚写的
            # bot_apps 冲成旧值（None），导致点按钮时提示「序号已失效」。
        saved["bot_apps"] = json.dumps(bot_apps, ensure_ascii=False)
        store.save_creds(saved)
        await self._send_md(event, "\n".join(lines), buttons)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("q切换机器人")
    async def cmd_switch_bot(self, event: AstrMessageEvent):
        self._track(event, "q切换机器人")
        """q切换机器人 <序号> — 切换 DAU 查询的机器人"""
        arg = event.message_str.strip().replace("q切换机器人", "").strip()
        apps = self._bot_apps()
        if not apps:
            await self._send_md(
                event,
                self._mention(event) + "\n点下面按钮拉取机器人列表",
                [[self._btn("🤖 机器人列表", "qdash_bots", 1)]],
            )
            return
        try:
            idx = int(arg) - 1
        except ValueError:
            await self._send_md(
                event,
                self._mention(event) + "\n点下面按钮选机器人",
                [[self._btn("🤖 机器人列表", "qdash_bots", 1)]],
            )
            return
        if not (0 <= idx < len(apps)):
            await self._send_md(event, self._mention(event) + f"\n❌ 序号需在 1~{len(apps)} 之间")
            return
        appid = str(apps[idx].get("appid") or "")
        name = str(apps[idx].get("name") or "未命名")
        if not appid:
            await self._send_md(event, self._mention(event) + "\n❌ 该机器人没有 AppID")
            return
        saved = store.load_creds()
        saved["appid"] = appid
        store.save_creds(saved)
        await self._send_md(
            event,
            self._mention(event) + f"\n✅ 已切换到 **{name}**\n> 现在查询 DAU 会用这个机器人",
            [[self._btn("查看DAU", "qdash_dau", 1)]],
        )

    @filter.command("q数据")
    async def cmd_botdata(self, event: AstrMessageEvent, days: int | None = None, appid: str | None = None, page: int = 1):
        self._track(event, "q数据")
        """q数据 [天数] [序号] — 后台报表 DAU（默认 7 天）"""
        if not await self._require_login(event):
            return
        arg = event.message_str.strip().replace("q数据", "").strip()
        tokens = arg.split()
        if appid is None and len(tokens) >= 2 and tokens[1].isdigit():
            apps = self._bot_apps()
            idx = int(tokens[1]) - 1
            if 0 <= idx < len(apps):
                appid = str(apps[idx].get("appid") or "")
                if appid:
                    saved = store.load_creds()
                    saved["appid"] = appid
                    store.save_creds(saved)
        raw_days = tokens[0] if tokens else ""
        try:
            days = days or (max(1, min(30, int(raw_days))) if raw_days else 7)
        except ValueError:
            days = 7
        data = await self._fetch_bot_data(days, appid=appid)
        if data["error"] or not data["rows"]:
            await self._send_md(event, self._mention(event) + "\n❌ 后台数据获取失败，登录态可能已失效，请重新 `q登录`")
            return
        rows = data["rows"]
        all_show = rows[-days:]
        page_size = 7
        total_pages = max(1, (len(all_show) + page_size - 1) // page_size)
        try:
            page = max(1, min(int(page or 1), total_pages))
        except (TypeError, ValueError):
            page = 1
        show = all_show[(page - 1) * page_size: page * page_size]
        current_appid = self._cred_args().get("appid") or ""
        label = self._bot_name(current_appid) or "当前机器人"
        page_note = f" · 第 {page}/{total_pages} 页" if total_pages > 1 else ""
        lines = [self._mention(event) + f"\n📊 **后台报表 DAU · {label}**\n> 来源：QQ 开放平台运营数据，近 {len(all_show)} 天{page_note}"]
        for r in show:
            lines.append(f"- `{r['date']}` 上行人数 **{r['dau']}** · 消息 {r['total_msgs']} · 群 {r['groups']}")
        if len(rows) > 1:
            try:
                a, b = int(rows[-2]["dau"]), int(rows[-1]["dau"])
                delta = b - a
                pct = delta / a * 100 if a else 0
                lines.append(f"\n📈 最新 DAU 较前日：{'↑' if delta >= 0 else '↓'} {abs(delta)}（{pct:+.1f}%）")
            except (ValueError, ZeroDivisionError):
                pass
        buttons = [
            [
                self._btn("🔄 刷新", "qdash_dau", 1),
                self._btn("📅 30天", "qdash_dau30", 1),
            ],
            [
                self._btn("📊 本地DAU", "qdash_localdau", 2),
            ],
        ]
        if total_pages > 1:
            nav: list[dict[str, Any]] = []
            if page > 1:
                nav.append(self._btn("上一页", f"qdash_dau_page_{days}_{page - 1}", 3))
            if page < total_pages:
                nav.append(self._btn("下一页", f"qdash_dau_page_{days}_{page + 1}", 3))
            nav.append(self._btn("7天", "qdash_dau", 3))
            buttons.append(nav)
        await self._send_md(event, "\n".join(lines), buttons)

    @filter.command("q本地dau")
    async def cmd_localdau(self, event: AstrMessageEvent):
        self._track(event, "q本地dau")
        """q本地dau [天数] — 本机消息事件统计的 DAU"""
        arg = event.message_str.strip().replace("q本地dau", "").strip()
        try:
            days = max(1, min(90, int(arg))) if arg else 7
        except ValueError:
            days = 7
        rows = store.local_dau(days)
        lines = [self._mention(event) + f"\n📊 **本地统计 DAU**（来源：本插件消息事件计数，近 {len(rows)} 天）"]
        for r in rows[-7:]:
            lines.append(f"- `{r['date']}` 活跃用户 **{r['dau']}** · 活跃群 {r['groups']} · 消息 {r['messages']}")
        await self._send_md(event, "\n".join(lines), [[
            self._btn("📊 后台DAU", "qdash_dau", 1),
            self._btn("🔄 刷新", "qdash_localdau", 2),
        ]])

    @filter.command("q对比")
    async def cmd_compare(self, event: AstrMessageEvent):
        self._track(event, "q对比")
        """同时展示后台与本地 DAU，明确标注来源"""
        if not await self._require_login(event):
            return
        backend = await self._fetch_bot_data(7)
        local = store.local_dau(7)
        current_appid = self._cred_args().get("appid") or ""
        label = self._bot_name(current_appid) or "当前机器人"
        lines = [self._mention(event) + "\n📊 **DAU 双口径对比**"]
        lines.append(f"\n【来源 A：QQ 开放平台运营数据 · {label}】")
        for r in backend["rows"][-5:]:
            lines.append(f"- `{r['date']}` 上行人数 {r['dau']}")
        lines.append("\n【来源 B：本插件本地消息事件统计】")
        for r in local[-5:]:
            lines.append(f"- `{r['date']}` 活跃用户 {r['dau']}")
        await self._send_md(event, "\n".join(lines))

    # ── Markdown 调试（类似 ElainaBot dm） ──

    @filter.command("qmd")
    async def cmd_md(self, event: AstrMessageEvent):
        self._track(event, "qmd")
        """qmd <内容> — 原样发送一段 markdown/按钮语法，测试机器人返回效果"""
        content = re.sub(r"^qmd\s*", "", event.message_str, flags=re.S).strip()
        if not content:
            await self._send_md(event, self._mention(event) + "\n❌ 用法：`qmd <markdown 内容>`\n按钮语法：`按钮[文字,数据,类型,回车,样式]`")
            return
        for old, new in [("\\n", "\n"), ("\\t", "\t"), ("\\r", "\r"), ("\\\\", "\\")]:
            content = content.replace(old, new)
        buttons = None
        matches = list(re.finditer(r"按钮\s*\[([^\]]+)\]", content))
        if matches:
            content = content[:matches[0].start()].strip()
            kb_rows: list[list[dict[str, Any]]] = []
            style_keys = {0: "default", 1: "success", 3: "danger", 4: "primary"}

            def make_button(item: str, row_idx: int, pos: int) -> dict[str, Any] | None:
                parts = [p.strip() for p in item.split(",")]
                if len(parts) < 2:
                    return None
                try:
                    btype = int(parts[2]) if len(parts) > 2 else 2
                except ValueError:
                    btype = 2
                try:
                    style_num = int(parts[4]) if len(parts) > 4 else 1
                except ValueError:
                    style_num = 1
                return {
                    "label": parts[0],
                    "id": f"qmd_{row_idx}_{pos}",
                    "row": row_idx,
                    "action": "command" if btype == 2 else "callback",
                    "value": parts[1],
                    "style": style_keys.get(style_num, "success"),
                }

            for m in matches:
                raw = m.group(1).strip()
                row_idx = len(kb_rows)
                grouped = re.findall(r"\(([^)]+)\)", raw)
                candidates = grouped if grouped else [raw]
                row = []
                for pos, item in enumerate(candidates):
                    btn = make_button(item, row_idx, pos)
                    if btn:
                        row.append(btn)
                if row:
                    kb_rows.append(row)
            buttons = kb_rows or None
        text = self._mention(event) + "\n" + content
        if supports_markdown(event) and buttons:
            try:
                await self.md_sender.send(event, text, self._keyboard(buttons))
                return
            except Exception as e:
                logger.warning(f"[QQDash] qmd 按钮发送失败: {e}")
        await event.send(MessageChain([Plain(text)]))

    @filter.command("q统计")
    async def cmd_usage(self, event: AstrMessageEvent):
        """q统计 — 功能使用统计（多维）"""
        self._track(event, "q统计")
        stats = store.usage_stats(7)
        if not stats.get("ranking"):
            await self._send_md(event, self._mention(event) + "\n📈 暂无统计数据")
            return
        lines = self._format_usage_stats(stats)
        await self._send_md(
            event,
            "\n".join(lines),
            [
                [self._btn("🤖 AI 分析", "qdash_usage_ai", 1),
                 self._btn("📊 30天", "qdash_usage30", 1)],
                [self._btn("🔄 刷新", "qdash_usage", 2),
                 self._btn("后台DAU", "qdash_dau", 2)],
            ],
        )

    def _format_usage_stats(self, stats: dict[str, Any]) -> list[str]:
        """把统计结果排成 markdown 卡片"""
        days = stats.get("days", 7)
        total = stats.get("total", 0)
        lines = [f"📈 **功能使用统计**（近 {days} 天）", ""]
        lines.append(f"- 累计调用：**{total}** 次")
        lines.append(f"- 独立用户：**{stats.get('total_users', 0)}** 人")
        lines.append(f"- 复访用户：**{stats.get('repeat_users', 0)}** 人（近 {days} 天用过 2 天以上）")

        # 趋势
        trend = stats.get("trend") or []
        if trend:
            vals = [t["count"] for t in trend]
            mx = max(vals) or 1
            bars = "".join(self._spark_char(v, mx) for v in vals)
            lines.append("")
            lines.append(f"**近 {days} 天趋势**")
            lines.append(f"`{bars}`")
            lines.append(f"最低 {min(vals)} · 最高 {max(vals)} · 日均 {sum(vals) / len(vals):.1f}")

        # 活跃时段
        hourly = stats.get("hourly") or {}
        if any(hourly.values()):
            peak = int(stats.get("peak_hour") or 0)
            lines.append("")
            lines.append(f"**活跃时段**（峰值 {peak}:00）")
            rows = []
            for start in (0, 6, 12, 18):
                seg = [hourly.get(str(h), 0) for h in range(start, start + 6)]
                mx = max(seg) or 1
                bar = "".join(self._spark_char(v, mx) for v in seg)
                rows.append(f"`{start:02d}-{start + 5:02d}` {bar}")
            lines.extend(rows)

        # 星期分布
        weekday = stats.get("weekday") or {}
        if any(weekday.values()):
            names = "一二三四五六日"
            mx = max(weekday.values()) or 1
            line = " ".join(
                f"{names[i]}{self._spark_char(weekday.get(str(i), 0), mx)}"
                for i in range(7)
            )
            lines.append("")
            lines.append(f"**星期分布**  {line}")

        # 指令排行
        lines.append("")
        lines.append("**指令排行**")
        for i, item in enumerate(stats.get("ranking", [])[:10], 1):
            lines.append(
                f"{i}. `{item['command']}` **{item['total']}** 次"
                f" · 今日 {item['today']} · {item['users']} 人"
            )

        # 活跃用户
        users = stats.get("active_users") or []
        if users:
            lines.append("")
            lines.append("**活跃用户 Top5**")
            for u in users[:5]:
                lines.append(
                    f"- `{u['short']}…` **{u['count']}** 次 · 用过 {u['distinct_commands']} 种功能"
                )

        # 群分布
        groups = stats.get("top_groups") or []
        if groups:
            lines.append("")
            lines.append("**活跃群 Top5**")
            for g in groups[:5]:
                lines.append(f"- `{g['group']}…` **{g['count']}** 次")

        ch = stats.get("channels") or {}
        if ch:
            parts = [f"{'群聊' if k == 'group' else '私聊'} {v} 次" for k, v in ch.items()]
            lines.append("")
            lines.append("**会话类型**  " + " · ".join(parts))
        return lines

    @staticmethod
    def _spark_char(value: int, maximum: int) -> str:
        """把数值映射成方块字符，做简易柱状图"""
        if not maximum:
            return "▁"
        blocks = "▁▂▃▄▅▆▇█"
        idx = int(round((value / maximum) * (len(blocks) - 1)))
        return blocks[max(0, min(idx, len(blocks) - 1))]

    async def cmd_usage30(self, event: AstrMessageEvent):
        """q统计30 — 近 30 天统计"""
        self._track(event, "q统计30")
        stats = store.usage_stats(30)
        if not stats.get("ranking"):
            await self._send_md(event, self._mention(event) + "\n📈 暂无统计数据")
            return
        lines = self._format_usage_stats(stats)
        await self._send_md(
            event,
            "\n".join(lines),
            [
                [self._btn("🤖 AI 分析", "qdash_usage_ai", 1),
                 self._btn("📈 7天", "qdash_usage", 1)],
            ],
        )

    async def cmd_usage_ai(self, event: AstrMessageEvent):
        """AI 分析使用行为"""
        self._track(event, "AI分析")
        stats = store.usage_stats(7)
        if not stats.get("ranking"):
            await self._send_md(event, self._mention(event) + "\n📈 暂无数据可分析")
            return
        await self._send_md(
            event,
            self._mention(event) + "\n🤖 正在分析使用行为，请稍候…",
        )
        prompt = self._build_usage_prompt(stats)
        text = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            provider_id = await self.context.get_current_chat_provider_id(umo)
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
                system_prompt="你是数据分析助手，输出简洁直接的中文分析，不要客套话。",
            )
            text = getattr(resp, "completion_text", "") or str(resp)
        except Exception as exc:
            logger.warning(f"[QQDash] AI 分析失败：{exc}")
            text = f"⚠️ 分析失败：{exc}"

        text = (text or "").strip() or "模型没有返回内容"
        await self._send_md(
            event,
            self._mention(event) + "\n🤖 **使用行为分析**\n\n" + text.strip(),
            [[self._btn("🔄 重新分析", "qdash_usage_ai", 1),
              self._btn("📈 看统计", "qdash_usage", 1)]],
        )

    @staticmethod
    def _build_usage_prompt(stats: dict[str, Any]) -> str:
        """把统计结果整理成给 AI 的结构化输入"""
        import json as _json
        # 只挑分析需要的字段，丢弃冗长明细，控制 token
        compact = {
            "days": stats.get("days"),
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
                {
                    "cmd": r["command"],
                    "total": r["total"],
                    "users": r["users"],
                    "recent": r.get("recent", 0),
                }
                for r in (stats.get("ranking") or [])[:12]
            ],
            "active_users": [
                {"id": u["short"], "n": u["count"], "cmds": u["distinct_commands"]}
                for u in (stats.get("active_users") or [])[:8]
            ],
            "top_groups": (stats.get("top_groups") or [])[:5],
        }
        payload = _json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        return (
            "你是数据分析助手。下面是 QQ 机器人近 7 天的功能使用统计（JSON）。\n"
            "请分析用户的使用行为模式，输出简洁的中文报告，包含：\n"
            "1. 整体活跃度（结合趋势、峰值时段、星期分布）\n"
            "2. 热门功能与冷门功能，以及可能的冷门原因\n"
            "3. 用户行为特征（重度用户 vs 尝鲜用户、复访率说明什么）\n"
            "4. 3-5 条可执行的优化建议\n"
            "要求：直接给结论，不要复述原始数字；每条建议要具体可落地。\n\n"
            f"数据：\n{payload}"
        )

    # ── 消息监听：本地 DAU 计数 ──

    @filter.event_message_type(EventMessageType.GROUP_MESSAGE | EventMessageType.PRIVATE_MESSAGE)
    async def on_message(self, event: AstrMessageEvent):
        if getattr(event, "event_kind", "message") != "message":
            return
        if not event.message_obj:
            return
        try:
            sender = str(event.get_sender_id())
            gid = str(event.message_obj.group_id or "")
            store.record_message(sender, gid)
        except Exception:
            pass
        self._track_global_command(event)

    # ── 按钮回调 ──

    @filter.button_action()
    async def on_any_action(self, event: AstrMessageEvent):
        """记录所有非 QQDash 按钮点击，供全局功能统计使用。"""
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        action = str(interaction.action_id or "")
        if not action or action.startswith("qdash_"):
            return
        try:
            store.track_command(f"按钮:{action}", str(event.get_sender_id()))
        except Exception:
            pass

    @filter.button_action()
    async def on_action(self, event: AstrMessageEvent):
        """接收本插件按钮点击"""
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        if not interaction.action_id.startswith("qdash_"):
            return
        event.stop_event()
        data = interaction.data or {}
        action = str(data.get("c") or "").strip()
        self._track(event, f"按钮:{action or 'unknown'}")
        if action.startswith("qdash_bot_"):
            if not event.is_admin():
                await self._send_md(event, self._mention(event) + "\n❌ 切换机器人只有主人能点，查询按钮可以用")
                return
            try:
                idx = int(action.split("_", 2)[2]) - 1
            except (IndexError, ValueError):
                idx = -1
            apps = self._bot_apps()
            if not (0 <= idx < len(apps)):
                await self._send_md(
                    event,
                    self._mention(event) + "\n⚠️ 机器人列表已刷新，点下面按钮重新拉取",
                    [[self._btn("🤖 机器人列表", "qdash_bots", 1)]],
                )
                return
            appid = str(apps[idx].get("appid") or "")
            if not appid:
                await self._send_md(event, self._mention(event) + "\n❌ 该机器人没有 AppID")
                return
            saved = store.load_creds()
            saved["appid"] = appid
            store.save_creds(saved)
            await self.cmd_botdata(event, days=7, appid=appid)
            return
        # 主体选择按钮：qdash_dev_<序号>
        m = re.fullmatch(r"qdash_dev_(\d+)", action)
        if m:
            if not event.is_admin():
                await self._send_md(event, self._mention(event) + "\n❌ 切换主体只有主人能点")
                return
            devs = await self._developers()
            idx = int(m.group(1)) - 1
            if not (0 <= idx < len(devs)):
                await self._send_md(event, self._mention(event) + "\n❌ 主体序号已失效，请重新点「主体列表」")
                return
            res = await self._switch_developer(str(devs[idx].get("id") or ""))
            if not res.get("ok"):
                await self._send_md(event, self._mention(event) + f"\n❌ {res.get('error', '切换失败')}")
                return
            await self._send_md(
                event,
                self._mention(event) + f"\n✅ 已切换到主体{idx + 1}\n机器人绑定已清空，点下面按钮重新拉取",
                [[self._btn("🤖 机器人列表", "qdash_bots", 1)]],
            )
            return

        # 确认登录按钮
        if action == "qdash_confirm":
            await self.cmd_confirm_login(event)
            return

        m = re.fullmatch(r"qdash_dau_page_(\d+)_(\d+)", action)
        if m:
            await self.cmd_botdata(event, days=int(m.group(1)), page=int(m.group(2)))
            return
        if action == "qdash_dau30":
            await self.cmd_botdata(event, days=30, page=1)
            return
        admin_only = {"qdash_logout", "qdash_switch_dev_tip", "qdash_switch_bot_tip"}
        if action in admin_only and not event.is_admin():
            await self._send_md(event, self._mention(event) + "\n❌ 这个操作只有主人能点，查询按钮可以用")
            return
        if action == "qdash_usage_ai":
            await self.cmd_usage_ai(event)
            return
        if action == "qdash_usage30":
            await self.cmd_usage30(event)
            return
        fn = {
            "qdash_login": self.cmd_login,
            "qdash_status": self.cmd_status,
            "qdash_developers": self.cmd_developer_list,
            "qdash_bots": self.cmd_bots,
            "qdash_dau": self.cmd_botdata,
            "qdash_localdau": self.cmd_localdau,
            "qdash_compare": self.cmd_compare,
            "qdash_usage": self.cmd_usage,
            "qdash_logout": self.cmd_logout,
        }.get(action)
        if fn:
            await fn(event)
            return
        tip_actions = {
            "qdash_switch_dev_tip": (
                "切换主体：点下面按钮直接选",
                [[self._btn("📋 主体列表", "qdash_developers", 1)]],
            ),
            "qdash_switch_bot_tip": (
                "切换机器人：点下面按钮直接选",
                [[self._btn("🤖 机器人列表", "qdash_bots", 1)]],
            ),
            "qdash_confirm_tip": (
                "扫码完成后点下面按钮确认",
                [[self._btn("✅ 我扫完了", "qdash_confirm", 1)]],
            ),
        }
        if action in tip_actions:
            text, rows = tip_actions[action]
            await self._send_md(event, self._mention(event) + "\n" + text, rows)
            return
        if action == "qdash_md_tip":
            await self._send_md(
                event,
                self._mention(event) + "\nMarkdown 测试：发 `qmd <内容>`，例如 `qmd **加粗**`",
            )
