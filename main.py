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

    @staticmethod
    def _registered_command_list() -> list[str]:
        """当前进程内所有插件已注册的指令名（含别名）。

        只在插件运行期调用才有数据——AstrBot 的注册表是加载插件时才填充的，
        所以不能放在 core/store.py 里由外部直接调用。
        """
        try:
            return sorted(QQDashPlugin._registered_commands().keys())
        except Exception:
            return []

    def _track_global_command(self, event: AstrMessageEvent) -> None:
        """记录其它插件的指令调用。

        要点：
        1. 本钩子优先级已提到最高，确保在其它插件 stop_event 之前执行；
        2. 先按「已注册 command 名」精确匹配；
        3. 匹配不到但用户确实带了指令前缀（/ ! 等）的，记为「其它:xxx」，
           这样正则类插件、平台侧指令也能进统计，不再被静默丢弃。
        """
        try:
            parts = [
                str(getattr(part, "text", "") or "")
                for part in event.get_messages()
                if isinstance(part, Plain)
            ]
            raw = ("".join(parts).strip() or event.get_message_str().strip())
            text = raw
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
                    self._mark_tracked(event)
                    return
            # 兜底：没匹配到注册指令
            # - 带前缀（/ ! 等）：也要校验，避免把「/随机丛雨」这类
            #   非插件指令（外部机器人、测试消息）算进来
            # - 无前缀：只认仍在用 KeywordRoute 的插件暴露的关键词
            head = re.split(r"\s+", text)[0][:12]
            if re.match(r"^[/#／!！.。]", raw):
                if QQDashPlugin._is_real_command(head, text):
                    store.track_command(f"其它:{head}", str(event.get_sender_id()))
                    self._mark_tracked(event)
                return
            if self._looks_like_keyword_command(event, text):
                store.track_command(f"关键词:{head}", str(event.get_sender_id()))
                self._mark_tracked(event)
        except Exception:
            pass

    @staticmethod
    def _is_real_command(head: str, text: str) -> bool:
        """判断带前缀的消息是否真的对应某个本机器人指令。

        优先级：
        1. 命中已注册 CommandFilter 指令名 → 是；
        2. 命中关键词白名单 → 是；
        3. 命中各插件源码里 @filter.command("xxx") 的指令名 → 是；
        4. 其他（外部机器人指令、随手打的 /xxx、测试消息）→ 否。

        避免「/随机丛雨」这类不是本机器人指令的消息被统计进去。
        """
        try:
            if not head:
                return False
            # 1) 已注册指令（运行时注册表）
            for name in QQDashPlugin._registered_commands():
                if head == name or text.startswith(name):
                    return True
            # 2) 源码里的 @filter.command 指令名（注册表尚未填充时兜底）
            for name in QQDashPlugin._source_commands():
                if head == name or text.startswith(name):
                    return True
            # 3) 仍在用 KeywordRoute 关键词路由的插件
            for w in QQDashPlugin._keyword_whitelist():
                if head == w or text.startswith(w):
                    return True
            return False
        except Exception:
            return False

    @staticmethod
    def _plugins_signature() -> str:
        """插件目录签名：任一插件目录的 mtime/数量变化就失效缓存。

        这样后安装的插件无需重启即可被扫描到。
        禁用名单也进签名：禁/启用插件后关键词缓存要跟着重算。
        """
        try:
            from pathlib import Path as _P

            base = _P(__file__).resolve().parent.parent
            parts = []
            for d in sorted(base.iterdir()):
                if not d.is_dir() or d.name.startswith(("__", ".")):
                    continue
                try:
                    parts.append(f"{d.name}:{int(d.stat().st_mtime)}")
                except OSError:
                    continue
            disabled = ",".join(sorted(QQDashPlugin._disabled_plugins()))
            return "|".join(parts) + f"#disabled={disabled}"
        except Exception:
            return ""

    @staticmethod
    def _source_commands() -> set[str]:
        """获取本机器人全部指令名（含别名）。

        优先用 AstrBot 运行时注册表 star_handlers_registry——它是权威来源，
        插件装卸后自动更新，不需要重启也不用扫文件。
        注册表不可用（如在独立进程里调用）时才退回扫描源码。

        带插件目录签名缓存，兜底扫描路径下新装插件也能自动生效。
        """
        sig = QQDashPlugin._plugins_signature()
        cache = getattr(QQDashPlugin, "_cmd_cache", None)
        cached_sig = getattr(QQDashPlugin, "_cmd_cache_sig", None)
        if cache is not None and cached_sig == sig:
            return cache

        names: set[str] = set()

        # ── 首选：运行时注册表（权威，含所有已加载插件）──
        try:
            from astrbot.core.star.filter.command import CommandFilter
            from astrbot.core.star.star_handler import star_handlers_registry

            for handler in star_handlers_registry:
                if not getattr(handler, "enabled", True):
                    continue
                for flt in getattr(handler, "event_filters", []) or []:
                    if isinstance(flt, CommandFilter):
                        try:
                            names.update(
                                str(n) for n in flt.get_complete_command_names() if n
                            )
                        except Exception:
                            continue
        except Exception:
            pass

        # ── 兜底：始终合并源码扫描结果 ──
        # 注册表在某些场景（独立进程、刚加载）可能只含部分插件，
        # 与源码扫描取并集最稳妥：多出来的都是真实 @filter.command 指令。
        try:
            import re as _re
            from pathlib import Path as _P

            plugins_dir = _P(__file__).resolve().parent.parent
            pat = _re.compile(r'@filter\.command\(\s*["\']([^"\']{1,20})["\']')
            pat_alias = _re.compile(
                r'@filter\.command\([^)]*?(?:alias|aliases)\s*=\s*[\{\[\(]([^\)\]\}]{0,300})'
            )
            pat_str = _re.compile(r'["\']([^"\']{1,20})["\']')
            for py in plugins_dir.glob("*/**/*.py"):
                if "astrbot_plugin_qqdash" in str(py):
                    continue
                try:
                    if py.stat().st_size > 2_000_000:
                        continue
                    txt = py.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "@filter.command" not in txt:
                    continue
                for m in pat.finditer(txt):
                    names.add(m.group(1))
                for m in pat_alias.finditer(txt):
                    for s in pat_str.finditer(m.group(1)):
                        names.add(s.group(1))
        except Exception:
            pass

        QQDashPlugin._cmd_cache = names
        QQDashPlugin._cmd_cache_sig = sig
        return names

    @staticmethod
    def _disabled_plugins() -> set[str]:
        """当前被禁用的插件名集合。

        禁用插件只是不再加载，文件仍留在 plugins/ 目录下。源码扫描如果不排除它们，
        就会把「抽老婆」「分手」「fs」这类已下线插件的关键词也算进统计，
        用户打一句「分手」就被记成指令调用——这正是之前误统计的来源。
        """
        try:
            from astrbot.core.star.star import star_registry

            cfg = None
            for star in star_registry:
                ctx = getattr(star, "context", None)
                if ctx is not None and hasattr(ctx, "get_config"):
                    cfg = ctx.get_config()
                    break
            if cfg is None:
                return set()
            raw = cfg.get("disabled_plugins") or []
            return {str(x) for x in raw if str(x).strip()}
        except Exception:
            return set()

    @staticmethod
    def _keyword_whitelist() -> set[str]:
        """仍在用 KeywordRoute 关键词路由的插件所暴露的关键词。

        现在绝大多数插件（含 animewifex、wifepicker）都把指令注册成了
        AstrBot 标准指令（@filter.command），走 _registered_commands 那条路，
        不需要再靠源码扫描去猜。

        这里只保留一类来源：插件源码里显式的 KeywordRoute(keyword="xxx")。
        以前还会扫「字典形式的命令表」（table = {"抽老婆": (...)}）和
        内置关键词列表，那些是给「监听所有消息自己匹配」的旧写法用的；
        指令改注册后源码里已经没有这张表，继续扫只会把文档、提示语里
        成串的中文误当成指令，反而污染统计。
        """
        sig = QQDashPlugin._plugins_signature()
        cache = getattr(QQDashPlugin, "_kw_cache", None)
        cached_sig = getattr(QQDashPlugin, "_kw_cache_sig", None)
        if cache is not None and cached_sig == sig:
            return cache

        words: set[str] = set()
        try:
            import re as _re
            from pathlib import Path as _P

            plugins_dir = _P(__file__).resolve().parent.parent
            pat_kw = _re.compile(r'keyword\s*=\s*["\']([^"\']{1,20})["\']')
            disabled = QQDashPlugin._disabled_plugins()

            for py in plugins_dir.glob("*/**/*.py"):
                # 插件目录名就是插件名（astrbot_plugin_xxx）
                if py.parent.name == "astrbot_plugin_qqdash":
                    continue
                try:
                    rel = py.relative_to(plugins_dir)
                except ValueError:
                    continue
                plugin_name = rel.parts[0] if rel.parts else ""
                if plugin_name in disabled:
                    # 已禁用的插件不会响应任何消息，它声明的关键词记了也是误记
                    continue
                try:
                    if py.stat().st_size > 2_000_000:
                        continue
                    txt = py.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "KeywordRoute" not in txt:
                    continue
                for m in pat_kw.finditer(txt):
                    words.add(m.group(1))
        except Exception:
            pass

        QQDashPlugin._kw_cache = words
        QQDashPlugin._kw_cache_sig = sig
        return words

    @staticmethod
    def _looks_like_keyword_command(event: AstrMessageEvent, text: str) -> bool:
        """判断一条无前缀消息是否真的是「关键词指令」。

        与之前版本不同：不再靠长度/符号猜，而是查插件暴露的关键词白名单。
        命中白名单才记录，否则一律不记——避免把普通聊天、机器人输出
        （语录、表情包、发言排行）误统计成指令。
        """
        try:
            # is_bot_message 在部分实现里是方法、部分是属性，统一取值
            is_bot = getattr(event, "is_bot_message", False)
            if callable(is_bot):
                try:
                    is_bot = is_bot()
                except Exception:
                    is_bot = False
            if is_bot:
                return False
            try:
                self_id = str(event.get_self_id() or "")
                if self_id and str(event.get_sender_id()) == self_id:
                    return False
            except Exception:
                pass
            t = text.strip()
            if not t or len(t) > 20:
                return False
            words = QQDashPlugin._keyword_whitelist()
            if not words:
                return False
            # 完全匹配，或「关键词 + 参数」形式
            for w in words:
                if t == w or t.startswith(w + " "):
                    return True
            return False
        except Exception:
            return False

    @staticmethod
    def _mark_tracked(event: AstrMessageEvent) -> None:
        """标记这条消息已统计，避免事后兜底重复记录。"""
        try:
            event.set_extra("_qdash_tracked", True)
        except Exception:
            pass

    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE | EventMessageType.PRIVATE_MESSAGE,
        priority=-1000,  # 最低优先级：在所有插件之后执行，兜住关键词类指令
    )
    async def on_message_after(self, event: AstrMessageEvent):
        """事后兜底：被其它插件 stop 掉、且没被前面规则识别的消息，也算一次指令调用。

        这样仍在用「监听所有消息 + 自己 match 关键词」写法的插件
        （不注册 CommandFilter，例如部分带 KeywordRoute 的插件）也能进统计。
        已经注册成标准指令的插件不需要走到这里，前面的钩子会先认出来。
        """
        try:
            if getattr(event, "event_kind", "message") != "message":
                return
            if event.get_extra("_qdash_tracked"):
                return
            if not event.is_stopped():
                return  # 没被任何插件消费 → 普通聊天，不计
            text = (event.get_message_str() or "").strip()
            if not text:
                return
            text = re.sub(r"^\[At:[^\]]+\]\s*", "", text)
            text = re.sub(r"^@\S+\s*", "", text)
            text = re.sub(r"^[/#／!！.。]+\s*", "", text).strip()
            if not text:
                return
            # 同样要过滤：机器人自己发的消息、长句、卡片类内容，
            # 否则语录/发言排行等插件 stop 掉的一切都会被算成指令。
            if not self._looks_like_keyword_command(event, text):
                return
            head = re.split(r"\s+", text)[0][:12]
            store.track_command(f"插件响应:{head}", str(event.get_sender_id()))
            self._mark_tracked(event)
        except Exception:
            pass

    @staticmethod
    def _mention(event: AstrMessageEvent) -> str:
        try:
            return f"<@{event.get_sender_id()}>"
        except Exception:
            return ""

    @staticmethod
    def _uid(event: AstrMessageEvent | None = None) -> str:
        """当前操作者 ID，作为账号归属的隔离键。"""
        if event is None:
            return store.DEFAULT_USER
        try:
            uid = str(event.get_sender_id() or "")
            return uid or store.DEFAULT_USER
        except Exception:
            return store.DEFAULT_USER

    @classmethod
    def _creds(cls, event: AstrMessageEvent | None = None) -> dict[str, Any]:
        return store.load_creds(cls._uid(event))

    @classmethod
    def _cred_args(cls, event: AstrMessageEvent | None = None) -> dict[str, str]:
        c = store.load_creds(cls._uid(event))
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

    async def _developers(self, event: AstrMessageEvent | None = None) -> list[dict[str, Any]]:
        """读取可切换的开发者主体。

        优先级（对齐 Elaina 的思路：以登录时拿到的为准）：
        1. 登录时保存的 developers 缓存 —— 最可靠，多主体也能完整列出；
        2. developer_list 接口 —— 可用时补充；
        3. 兜底：当前凭证里的 developerId 单条。
        """
        c = self._creds(event)
        cur_id = str(c.get("developerId") or c.get("developer_id_lite") or "")

        # 1) 登录时保存的缓存
        cached = c.get("developers")
        if cached:
            try:
                arr = json.loads(cached) if isinstance(cached, str) else cached
                devs = [
                    {"id": str(d.get("id") or ""), "name": str(d.get("name") or "")}
                    for d in (arr or [])
                    if isinstance(d, dict) and d.get("id")
                ]
                if devs:
                    return devs
            except (TypeError, ValueError):
                pass

        # 2) 接口查询
        res = await API.v2_request(
            "GET",
            "/api/v3/login/bopen/developer_list",
            cookie=self._v2_cookie(c),
            skey=str(c.get("skey") or ""),
        )
        meta = res.get("res") if isinstance(res, dict) else {}
        if not (isinstance(meta, dict) and meta.get("ret") not in (None, 0)):
            devs = parse_login_developers(res if isinstance(res, dict) else {})
            if devs:
                return devs

        # 3) 兜底：当前主体
        if cur_id:
            return [{"id": cur_id, "name": ""}]
        return []

    async def _switch_developer(self, developer_id: str, event: AstrMessageEvent | None = None) -> dict[str, Any]:
        """切换开发者主体并更新本地凭证；切换后清空机器人绑定。"""
        c = self._creds(event)
        devs = await self._developers(event)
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
        store.save_creds(c, self._uid(event))
        return {"ok": True}

    @staticmethod
    @staticmethod
    def _bot_apps(event: AstrMessageEvent | None = None) -> list[dict[str, Any]]:
        try:
            uid = QQDashPlugin._uid(event)
            raw = store.load_creds(uid).get("bot_apps") or "[]"
            apps = json.loads(raw) if isinstance(raw, str) else raw
            return apps if isinstance(apps, list) else []
        except (TypeError, ValueError):
            return []

    @staticmethod
    def _save_bot_apps(apps: list[dict[str, Any]], event: AstrMessageEvent | None = None) -> None:
        uid = QQDashPlugin._uid(event)
        c = store.load_creds(uid)
        c["bot_apps"] = json.dumps(apps, ensure_ascii=False)
        store.save_creds(c, uid)

    @staticmethod
    def _bot_name(appid: str, event: AstrMessageEvent | None = None) -> str:
        appid = str(appid or "")
        for a in QQDashPlugin._bot_apps(event):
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
        if store.creds_ready(self._uid(event)):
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
        s = store.masked_status(self._uid(event))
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
        s = store.masked_status(self._uid(event))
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
        if not store.creds_ready(self._uid(event)):
            await self._send_md(event, self._mention(event) + "\n❌ 尚未登录，请先 `q登录`")
            return
        devs = await self._developers(event)
        if not devs:
            await self._send_md(event, self._mention(event) + "\n❌ 获取主体列表失败，请重新登录")
            return
        c = self._creds(event)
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
        if not store.creds_ready(self._uid(event)):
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
        devs = await self._developers(event)
        idx = int(arg) - 1
        if not (0 <= idx < len(devs)):
            await self._send_md(event, self._mention(event) + "\n❌ 主体序号不存在")
            return
        res = await self._switch_developer(str(devs[idx].get("id") or ""), event)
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
            creds = res.get("creds") or {}
            # 登录时一并保存开发者主体列表，供后续多主体切换使用，
            # 避免再依赖 developer_list 接口（该接口常返回 ret=1001）。
            devs = res.get("developers") or []
            if devs:
                import json as _json
                creds["developers"] = _json.dumps(devs, ensure_ascii=False)
            store.save_creds(creds, self._uid(event), explicit_login=True)
            self._login_clients.pop(user_id, None)
            store.pop_task(user_id)
            extra = f"（{len(devs)} 个主体）" if devs else ""
            await self._send_md(event, self._mention(event) + f"\n✅ 登录成功{extra}，凭证已保存在服务器本地", [[self._btn("查看机器人", "qdash_bots", 1)]])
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
        if not store.creds_ready(self._uid(event)):
            await self._send_md(
                event,
                self._mention(event) + "\n❌ 还没有登录记录，先扫码",
                [[self._btn("📷 扫码登录", "qdash_login", 1)]],
            )
            return
        apps = self._fetch_bot_apps(event)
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

    def _fetch_bot_apps(self, event: AstrMessageEvent | None = None) -> list[dict[str, Any]]:
        """取本地缓存的机器人列表（用于判断是否已有可用登录态）"""
        try:
            return self._bot_apps(event)
        except Exception:
            return []

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("q登出")
    async def cmd_logout(self, event: AstrMessageEvent):
        self._track(event, "q登出")
        store.clear_creds(self._uid(event))
        self._login_clients.clear()
        await self._send_md(event, self._mention(event) + "\n✅ 已登出当前账号（其它账号仍保留，可用 `q账号` 查看）")

    # ── 多账号管理 ──

    @filter.command("q账号")
    async def cmd_accounts(self, event: AstrMessageEvent):
        """列出已登录的所有账号，并提供切换按钮。"""
        self._track(event, "q账号")
        accs = store.list_accounts(self._uid(event))
        if not accs:
            await self._send_md(
                event,
                self._mention(event) + "\n还没有任何账号。\n用 `q登录` 扫码添加，可以添加多个。",
            )
            return
        lines = [self._mention(event), "## 已登录账号", ""]
        for i, a in enumerate(accs, 1):
            mark = "✅ " if a["current"] else ""
            name = a["label"] or a["uin"] or a["key"]
            state = "可用" if a["ready"] else "凭证不全"
            lines.append(f"{i}. {mark}**{name}**（{state}）")
        lines.append("")
        lines.append("点按钮切换账号，或 `q切换账号 <序号>`。")
        buttons = [
            [self._btn(f"{'✅' if a['current'] else ''}{a['label'] or a['uin'] or a['key']}",
                       f"qdash_acc_{a['key']}", 1)]
            for a in accs[:5]
        ]
        await self._send_md(event, "\n".join(lines), buttons)

    @filter.command("q切换账号")
    async def cmd_switch_account(self, event: AstrMessageEvent):
        """按序号切换当前使用的账号。"""
        self._track(event, "q切换账号")
        arg = event.message_str.strip().replace("q切换账号", "").strip()
        accs = store.list_accounts(self._uid(event))
        if not accs:
            await self._send_md(event, self._mention(event) + "\n还没有任何账号，先用 `q登录`。")
            return
        if not arg.isdigit():
            await self._send_md(
                event,
                self._mention(event) + "\n用法：`q切换账号 <序号>`\n"
                + "\n".join(f"{i}. {a['label'] or a['uin'] or a['key']}" for i, a in enumerate(accs, 1)),
            )
            return
        idx = int(arg) - 1
        if not (0 <= idx < len(accs)):
            await self._send_md(event, self._mention(event) + "\n序号不对，用 `q账号` 查看列表。")
            return
        target = accs[idx]
        if store.switch_account(target["key"], self._uid(event)):
            self._login_clients.clear()
            await self._send_md(
                event,
                self._mention(event)
                + f"\n✅ 已切换到 **{target['label'] or target['uin'] or target['key']}**",
            )
        else:
            await self._send_md(event, self._mention(event) + "\n切换失败，账号可能已被删除。")

    @filter.command("q账号改名")
    async def cmd_rename_account(self, event: AstrMessageEvent):
        """给当前账号设置备注名，方便多账号区分。"""
        self._track(event, "q账号改名")
        arg = event.message_str.strip().replace("q账号改名", "", 1).strip()
        if not arg:
            await self._send_md(event, self._mention(event) + "\n用法：`q账号改名 <备注名>`")
            return
        cur = store.load_creds(self._uid(event))
        if not cur:
            await self._send_md(event, self._mention(event) + "\n当前没有登录账号。")
            return
        key = store._account_key(cur)
        label = arg[:20]
        if store.rename_account(key, label, self._uid(event)):
            await self._send_md(event, self._mention(event) + f"\n✅ 当前账号备注已设为 **{label}**")
        else:
            await self._send_md(event, self._mention(event) + "\n改名失败。")

    @filter.command("q删除账号")
    async def cmd_remove_account(self, event: AstrMessageEvent):
        """按序号删除指定账号。"""
        self._track(event, "q删除账号")
        arg = event.message_str.strip().replace("q删除账号", "").strip()
        accs = store.list_accounts(self._uid(event))
        if not accs:
            await self._send_md(event, self._mention(event) + "\n还没有任何账号。")
            return
        if not arg.isdigit():
            await self._send_md(
                event,
                self._mention(event) + "\n用法：`q删除账号 <序号>`\n"
                + "\n".join(f"{i}. {a['label'] or a['uin'] or a['key']}" for i, a in enumerate(accs, 1)),
            )
            return
        idx = int(arg) - 1
        if not (0 <= idx < len(accs)):
            await self._send_md(event, self._mention(event) + "\n序号不对。")
            return
        target = accs[idx]
        name = target["label"] or target["uin"] or target["key"]
        if store.remove_account(target["key"], self._uid(event)):
            self._login_clients.clear()
            await self._send_md(event, self._mention(event) + f"\n🗑️ 已删除账号 **{name}**")
        else:
            await self._send_md(event, self._mention(event) + "\n删除失败。")



    async def _fetch_bot_data(self, days: int, appid: str | None = None, event: AstrMessageEvent | None = None) -> dict[str, Any]:
        cred = self._cred_args(event)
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
                    saved = store.load_creds(self._uid(event))
                    saved["appid"] = appid
                    store.save_creds(saved, self._uid(event))
                    break
        d1, d2, d3 = await asyncio.gather(
            API.get_bot_data(**cred, data_type=1),
            API.get_bot_data(**cred, data_type=2),
            API.get_bot_data(**cred, data_type=3),
        )
        msg = (d1.get("data") or {}).get("msg_data") or []
        grp = (d2.get("data") or {}).get("group_data") or []
        fri = (d3.get("data") or {}).get("friend_data") or []
        # 三个 data_type 各自可能为空（如某天没有好友数据），
        # 不能直接取 min，否则一个为空就整体没数据。
        # 以消息数据为主，群/好友按索引缺失时补空。
        n = min(len(msg), days) if msg else 0
        rows = []
        for i in range(n - 1, -1, -1):
            m = msg[i]
            g = grp[i] if i < len(grp) else {}
            f = fri[i] if i < len(fri) else {}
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
        err = None
        for resp in (d1, d2, d3):
            if resp.get("retcode", 0) != 0:
                err = resp.get("msg") or f"retcode={resp.get('retcode')}"
                break
        return {"rows": rows, "error": err if not rows else None}

    @filter.command("q机器人")
    async def cmd_bots(self, event: AstrMessageEvent):
        self._track(event, "q机器人")
        if not await self._require_login(event):
            return
        cred = self._cred_args(event)
        res = await API.get_bot_list(uin=cred["uin"], quid=cred["quid"], ticket=cred["ticket"])
        payload = res.get("data") if isinstance(res.get("data"), dict) else {}
        apps = payload.get("apps") or payload.get("app_list") or payload.get("list") or []
        code = res.get("code")
        if code not in (0, None):
            # 区分「登录态失效」与「主体/参数问题」，避免误导用户反复重登
            msg = str(res.get("msg") or res.get("message") or "")
            if code in (-101185006, -100, 10001) or "登录态" in msg or "未登录" in msg:
                tip = (
                    "❌ 登录态已失效（平台侧返回校验失败）\n"
                    "请重新 `q登录` 扫码；若刚扫过码仍失败，多半是选了已过期的旧主体，\n"
                    "可先 `q主体列表` 确认，再 `q切换主体 <序号>`。"
                )
            elif not cred.get("ticket") and not cred.get("uin"):
                tip = "❌ 本地没有可用凭证，请先 `q登录`"
            else:
                tip = f"❌ 获取机器人列表失败（code={code}）\n{msg or '平台未返回原因'}"
            await self._send_md(event, self._mention(event) + "\n" + tip)
            return
        if not apps:
            # 新主体在旧通道可能查不到机器人，按 Elaina 的方式补一次 v2 列表。
            saved = store.load_creds(self._uid(event))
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
        saved = store.load_creds(self._uid(event))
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
        store.save_creds(saved, self._uid(event))
        await self._send_md(event, "\n".join(lines), buttons)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("q切换机器人")
    async def cmd_switch_bot(self, event: AstrMessageEvent):
        self._track(event, "q切换机器人")
        """q切换机器人 <序号> — 切换 DAU 查询的机器人"""
        arg = event.message_str.strip().replace("q切换机器人", "").strip()
        apps = self._bot_apps(event)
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
        saved = store.load_creds(self._uid(event))
        saved["appid"] = appid
        store.save_creds(saved, self._uid(event))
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
            apps = self._bot_apps(event)
            idx = int(tokens[1]) - 1
            if 0 <= idx < len(apps):
                appid = str(apps[idx].get("appid") or "")
                if appid:
                    saved = store.load_creds(self._uid(event))
                    saved["appid"] = appid
                    store.save_creds(saved, self._uid(event))
        raw_days = tokens[0] if tokens else ""
        try:
            days = days or (max(1, min(30, int(raw_days))) if raw_days else 7)
        except ValueError:
            days = 7
        data = await self._fetch_bot_data(days, appid=appid, event=event)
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
        current_appid = self._cred_args(event).get("appid") or ""
        label = self._bot_name(current_appid, event) or "当前机器人"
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
        backend = await self._fetch_bot_data(7, event=event)
        local = store.local_dau(7)
        current_appid = self._cred_args(event).get("appid") or ""
        label = self._bot_name(current_appid, event) or "当前机器人"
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
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def cmd_md(self, event: AstrMessageEvent):
        self._track(event, "qmd")
        """qmd <内容> — 原样发送一段 markdown/按钮语法，测试机器人返回效果（仅管理员）"""
        # 双重保险：装饰器已限制管理员，这里再显式校验一次，
        # 避免某些平台未正确传递权限信息时被普通成员调用。
        try:
            if not event.is_admin():
                await self._send_md(event, self._mention(event) + "\n❌ qmd 仅限 AstrBot 管理员使用")
                return
        except Exception:
            pass
        content = re.sub(r"^qmd\s*", "", event.message_str, flags=re.S).strip()
        if not content:
            await self._send_md(event, self._mention(event) + "\n❌ 用法：`qmd <markdown 内容>`\n按钮语法：`按钮[文字,数据,类型,回车,样式]`\n模板卡片：`qmd 模板:<模板ID> <key>=<value> ...`")
            return
        # 转义还原：\n \t \r \\ 变回真实字符。
        # 但 LaTeX 命令里大量使用反斜杠（\textcolor \rlap \raisebox \phantom \Large），
        # 之前无条件替换会把它们拆坏：\textcolor -> TAB+"extcolor"，
        # \rlap -> CR+"lap"，QQ 那边收到的就是残句。
        # 这里只在反斜杠后面不是字母时才当作转义符，LaTeX 命令原样保留。
        content = re.sub(r"\\n(?![A-Za-z])", "\n", content)
        content = re.sub(r"\\t(?![A-Za-z])", "\t", content)
        content = re.sub(r"\\r(?![A-Za-z])", "\r", content)
        # 数学模式里的 \\ 是 LaTeX 换行，不能压成一个反斜杠
        if "$" not in content:
            content = content.replace("\\\\", "\\")

        # ── 卡片模式：qmd 卡片:标题|正文[|颜色] ──
        # QQ markdown 渲染器支持 $...$ 数学模式，颜色用 LaTeX 的 \color 实现。
        # 这条路径不需要申请模板 ID，原生 markdown 直接可用。
        m_card = re.match(r"^卡片[:：]\s*(.+)$", content, re.S)
        if m_card:
            parts = [p.strip() for p in m_card.group(1).split("|")]
            title = parts[0] if parts else ""
            body = parts[1] if len(parts) > 1 else ""
            color = parts[2] if len(parts) > 2 else "#FF69B4"
            if not color.startswith("#"):
                color = "#" + color
            lines = []
            if title:
                # 用 LaTeX 放大 + 上色，QQ 会按数学公式渲染
                lines.append(
                    f"$\\color{{{color}}}{{\\Large {title}}}$"
                )
            if body:
                if lines:
                    lines.append("\u200B")  # 零宽字符换行，官方文档推荐
                lines.append(body)
            content = "\n".join(lines)
            logger.info(f"[QQDash] qmd 卡片: {content[:80]}")

        # ── 模板卡片模式：qmd 模板:<id> key=value key2=value2 ──
        # 走 QQ 开放平台后台建好的模板，呈现为居中灰底卡片（截图里那种）。
        m_tpl = re.match(r"^模板[:：]\s*([A-Za-z0-9_\-]+)\s*(.*)$", content, re.S)
        if m_tpl:
            tpl_id = m_tpl.group(1).strip()
            rest = m_tpl.group(2).strip()
            keys: list[str] = []
            values: list[str] = []
            for pair in re.findall(r"([A-Za-z0-9_\u4e00-\u9fff]+)\s*=\s*([^\s]+)", rest):
                keys.append(pair[0])
                values.append(pair[1])
            if not keys:
                await self._send_md(
                    event,
                    self._mention(event)
                    + "\n❌ 模板模式需要参数：`qmd 模板:<模板ID> key=value`",
                )
                return
            if not supports_markdown(event):
                await self._send_md(event, self._mention(event) + "\n❌ 模板卡片仅支持 QQ 官方机器人")
                return
            ok = await self.md_sender.send_template(
                event, tpl_id, keys=keys, values=values
            )
            if not ok:
                await self._send_md(
                    event,
                    self._mention(event)
                    + f"\n❌ 模板卡片发送失败（模板ID: {tpl_id}）\n"
                    "请确认该模板已在 QQ 开放平台后台创建并通过审核",
                )
            return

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
        # 纯 LaTeX / 纯 markdown 内容不要拼 @，否则：
        #   1) QQ 的 $$...$$ 公式要求定界符在行首，前面有 @ 会让公式失效
        #   2) <@openid> 混进数学模式会被当成公式内容
        has_math = "$$" in content or re.search(r"\$[^$\n]+\$", content)
        text = content if has_math else (self._mention(event) + "\n" + content)

        # 没有按钮时也必须走 markdown 通道，不能退化成 Plain 纯文本，
        # 否则 LaTeX / markdown 全都不渲染，用户看到的就是一堆源码。
        if supports_markdown(event):
            try:
                kb = self._keyboard(buttons) if buttons else None
                logger.info(f"[QQDash] qmd 发送 markdown 长度={len(text)} 前60字符={text[:60]!r}")
                await self.md_sender.send(event, text, kb)
                return
            except Exception as e:
                logger.warning(f"[QQDash] qmd markdown 发送失败，回退纯文本: {e}")
        await event.send(MessageChain([Plain(text)]))

    @filter.command("q统计")
    async def cmd_usage(self, event: AstrMessageEvent):
        """q统计 — 功能使用统计（多维）"""
        self._track(event, "q统计")
        stats = store.usage_stats(7, self._registered_command_list())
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
        stats = store.usage_stats(30, self._registered_command_list())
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
        stats = store.usage_stats(7, self._registered_command_list())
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
            ctx = getattr(self, "context", None)
            if ctx is None:
                raise RuntimeError("插件上下文未初始化，无法调用模型")
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            provider_id = await ctx.get_current_chat_provider_id(umo)
            resp = await ctx.llm_generate(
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

    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE | EventMessageType.PRIVATE_MESSAGE,
        priority=1000,  # 最高优先级：必须早于其它插件执行，否则会被 stop_event 拦掉
    )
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

    @filter.button_action(priority=1000)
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
            apps = self._bot_apps(event)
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
            saved = store.load_creds(self._uid(event))
            saved["appid"] = appid
            store.save_creds(saved, self._uid(event))
            await self.cmd_botdata(event, days=7, appid=appid)
            return
        # 账号切换按钮：qdash_acc_<账号key>
        if action.startswith("qdash_acc_"):
            key = action[len("qdash_acc_"):]
            if store.switch_account(key, self._uid(event)):
                self._login_clients.clear()
                accs = store.list_accounts(self._uid(event))
                name = next(
                    (a["label"] or a["uin"] or a["key"] for a in accs if a["key"] == key), key
                )
                await self._send_md(
                    event,
                    self._mention(event) + f"\n✅ 已切换到 **{name}**\n用 `q账号` 查看全部。",
                )
            else:
                await self._send_md(event, self._mention(event) + "\n切换失败，账号可能已被删除。")
            return
        # 主体选择按钮：qdash_dev_<序号>
        m = re.fullmatch(r"qdash_dev_(\d+)", action)
        if m:
            if not event.is_admin():
                await self._send_md(event, self._mention(event) + "\n❌ 切换主体只有主人能点")
                return
            devs = await self._developers(event)
            idx = int(m.group(1)) - 1
            if not (0 <= idx < len(devs)):
                await self._send_md(event, self._mention(event) + "\n❌ 主体序号已失效，请重新点「主体列表」")
                return
            res = await self._switch_developer(str(devs[idx].get("id") or ""), event)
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
