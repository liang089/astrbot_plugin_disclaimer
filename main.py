"""
免责协议插件 (astrbot_plugin_disclaimer)

功能：
1. 自动向群内/私聊用户发布免责协议（新人入群、群内未同意成员发言、私聊接触、手动 /免责）
2. 免责协议文本可在 AstrBot WebUI 插件页面（Pages UI）中修改，支持 {username} 占位符
3. 全局同意：同一用户在任何群/私聊同意一次，其余场景不再要求重复确认
4. 白名单：特定群聊/个人完全免除免责条款
5. 并发限制：每个群在时间窗口（默认5分钟）内最多同时开启 max_concurrent（默认5）个
   同意进程，超出自动转移至私聊确认（使用 QQ 临时会话）；若群禁止创建临时
   会话，则在群内返回提示「该群禁止创建临时对话」
6. 老成员覆盖：管理员在群内发送 /免责扫描 可立即对全群未同意成员发起确认
   （全部通过私聊发送，不占用群内并发名额）；也可开启定时自动扫描
   （auto_scan_minutes），周期性覆盖所有群的老成员
7. 机器人被拉入新群时自动触发一次全群扫描（同样私聊发送）
8. 未同意用户禁止使用 LLM：开启后，尚未同意（且不在白名单）的用户消息
   不会触发 AI 回复（仅提示免责协议），回复「同意」后恢复正常使用

兼容性：针对 AstrBot 4.26.x 的事件 API 编写（get_message_str 等），
并做了多级回退以兼容其它小版本。

数据存储：SQLite
  data/astrbot_plugin_disclaimer/disclaimer.db
"""

import asyncio
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.api.web import error_response, json_response, request

PLUGIN_NAME = "astrbot_plugin_disclaimer"
PLUGIN_VERSION = "v1.6.0"

DEFAULT_DISCLAIMER = (
    "【免责协议】\n"
    "欢迎使用本机器人服务。在使用前，请您仔细阅读以下条款：\n"
    "1. 本机器人提供的信息与内容仅供参考，不构成任何法律、财务或税务建议；\n"
    "2. 因使用本服务而产生的一切后果，由使用者自行承担；\n"
    "3. 本协议可能随时更新，更新后继续使用即视为接受新协议。\n\n"
    "如您同意以上条款，请回复「同意」。"
)

DEFAULT_CONFIRM = "✅ 已记录您的同意，感谢配合！"

# 转私聊/临时会话时的引导语前缀；留空则直接发送免责协议正文（推荐）
DEFAULT_TRANSFER = ""

DEFAULT_TEMP_DENIED = "该群禁止创建临时对话"

# 配置键白名单（_conf_schema.json 与 Pages UI 共用）
CFG_KEYS = {
    "enabled", "disclaimer_text", "agree_keywords", "confirm_text",
    "transfer_text", "temp_chat_denied_text", "use_temp_chat", "block_llm",
    "max_concurrent", "window_min", "auto_scan_minutes",
    "scan_delay_seconds",
}


@register(PLUGIN_NAME, "YourName",
          "自动向群内/私聊用户发布免责协议，全局同意记录、白名单、群内并发限制",
          "v1.6.0")
class DisclaimerPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.lock = threading.RLock()

        self.data_dir = self._resolve_data_dir()
        self.db_path = os.path.join(self.data_dir, PLUGIN_NAME, "disclaimer.db")
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()
        self._sync_config_from_file(config)  # 标准配置面板的值同步进数据库

        self._bot = None          # 首个事件里捕获的 bot 实例（用于主动发消息）
        self._bot_self_id = ""
        self._scanning = False
        self._scan_task = None
        self._denied_ts = {}      # (user_id, group_id) -> 最近一次「禁止临时会话」提示时间

        P = PLUGIN_NAME
        context.register_web_api(f"/{P}/config", self.api_get_config, ["GET"], "获取配置")
        context.register_web_api(f"/{P}/config", self.api_set_config, ["POST"], "保存配置")
        context.register_web_api(f"/{P}/whitelist", self.api_get_whitelist, ["GET"], "白名单列表")
        context.register_web_api(f"/{P}/whitelist", self.api_add_whitelist, ["POST"], "添加白名单")
        context.register_web_api(f"/{P}/whitelist/delete", self.api_del_whitelist, ["POST"], "删除白名单")
        context.register_web_api(f"/{P}/stats", self.api_get_stats, ["GET"], "统计数据")
        context.register_web_api(f"/{P}/user/revoke", self.api_revoke_user, ["POST"], "撤销用户同意")
        context.register_web_api(f"/{P}/reset", self.api_reset_all, ["POST"], "重置全部同意记录")

        logger.info(f"[{PLUGIN_NAME}] 插件已加载，数据库: {self.db_path}")

    async def initialize(self):
        """启动定时自动扫描任务。"""
        try:
            self._scan_task = asyncio.create_task(self._auto_scan_loop())
            logger.info(f"[{PLUGIN_NAME}] 自动扫描任务已启动")
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 启动自动扫描任务失败: {e}")

    async def terminate(self):
        """插件卸载时取消扫描任务。"""
        try:
            if self._scan_task:
                self._scan_task.cancel()
        except Exception:
            pass

    # ---------- 基础设施 ----------

    def _resolve_data_dir(self) -> str:
        """优先使用 AstrBot 数据目录，回退到插件目录下的 data/。"""
        try:
            d = getattr(self.context, "data_dir", None)
            if d:
                p = Path(d)
                p.mkdir(parents=True, exist_ok=True)
                return str(p)
        except Exception:
            pass
        base = Path(__file__).resolve().parent
        try:
            # 插件安装在 AstrBot/data/plugins/<name>/ 时，向上两级即数据目录
            if base.parent.name == "plugins":
                p = base.parent.parent
                p.mkdir(parents=True, exist_ok=True)
                return str(p)
        except Exception:
            pass
        p = base / "data"
        p.mkdir(parents=True, exist_ok=True)
        return str(p)

    def _init_db(self):
        with self.lock:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT)")
                conn.execute("CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, agreed_at REAL)")
                conn.execute("CREATE TABLE IF NOT EXISTS whitelist (id TEXT PRIMARY KEY, type TEXT, target_id TEXT, note TEXT, created_at REAL)")
                conn.execute("CREATE TABLE IF NOT EXISTS pending (user_id TEXT, group_id TEXT, channel TEXT, created_at REAL, PRIMARY KEY (user_id, group_id))")
                conn.commit()
            finally:
                conn.close()
        defaults = {
            "enabled": "1",
            "disclaimer_text": DEFAULT_DISCLAIMER,
            "agree_keywords": "同意,我同意,已同意,同意协议,接受",
            "confirm_text": DEFAULT_CONFIRM,
            "transfer_text": DEFAULT_TRANSFER,
            "temp_chat_denied_text": DEFAULT_TEMP_DENIED,
            "use_temp_chat": "1",
            "block_llm": "1",
            "max_concurrent": "5",
            "window_min": "5",
            "auto_scan_minutes": "0",
            "scan_delay_seconds": "1",
        }
        for k, v in defaults.items():
            self._execute("INSERT OR IGNORE INTO config(key, value) VALUES(?,?)", (k, v))
        # 版本迁移：旧版默认的「群内繁忙」引导语改为空（v1.5.0 起转私聊直接发协议正文）
        prev = self._get_cfg("installed_version", "")
        if prev and prev != PLUGIN_VERSION:
            old_transfer = "【提示】当前群内同意进程繁忙，为避免排队，请在此私聊中确认免责协议："
            if self._get_cfg("transfer_text", "") == old_transfer:
                self._execute("INSERT OR REPLACE INTO config(key, value) VALUES('transfer_text','')", ())
        self._execute("INSERT OR REPLACE INTO config(key, value) VALUES('installed_version',?)", (PLUGIN_VERSION,))

    def _sync_config_from_file(self, config: dict | None):
        """标准配置面板(_conf_schema.json)的值同步进数据库（仅在配置非空时覆盖）。"""
        if not isinstance(config, dict) or not config:
            return
        for k, v in config.items():
            if k in CFG_KEYS:
                self._execute("INSERT OR REPLACE INTO config(key, value) VALUES(?,?)", (k, self._norm(v)))

    @staticmethod
    def _norm(v) -> str:
        """把配置值规范化为数据库存储字符串。"""
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    def _write_config_file(self, values: dict):
        """Pages UI 保存时同步写回标准配置文件，避免下次重载被旧值覆盖。"""
        try:
            root = Path(__file__).resolve().parent.name
            cfg_path = os.path.join(self.data_dir, "config", f"{root}_config.json")
            existing = {}
            if os.path.exists(cfg_path):
                with open(cfg_path, "r", encoding="utf-8") as f:
                    existing = json.load(f) or {}
            existing.update(values)
            os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 写回配置文件失败: {e}")

    def _execute(self, sql: str, params=()):
        with self.lock:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                cur = conn.execute(sql, params)
                conn.commit()
                return cur
            finally:
                conn.close()

    def _query(self, sql: str, params=()):
        with self.lock:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                return conn.execute(sql, params).fetchall()
            finally:
                conn.close()

    def _get_cfg(self, key: str, default: str = "") -> str:
        rows = self._query("SELECT value FROM config WHERE key=?", (key,))
        return rows[0][0] if rows else default

    def _get_cfg_int(self, key: str, default: int) -> int:
        try:
            return int(float(self._get_cfg(key, str(default))))
        except Exception:
            return default

    # ---------- 事件 API 兼容层 ----------

    @staticmethod
    def _ev(event, *names, default=""):
        """按优先级尝试多个方法/属性名，兼容不同 AstrBot 版本。"""
        for n in names:
            fn = getattr(event, n, None)
            if callable(fn):
                try:
                    v = fn()
                    if v is not None:
                        return str(v)
                except Exception:
                    continue
            else:
                v = getattr(event, n, None)
                if v is not None:
                    return str(v)
        return default

    @staticmethod
    def _raw(event) -> dict:
        """获取 OneBot 原始事件 dict。"""
        try:
            mo = getattr(event, "message_obj", None)
            if mo is not None:
                raw = getattr(mo, "raw_message", None)
                if raw:
                    return raw
        except Exception:
            pass
        return getattr(event, "raw_message", None) or {}

    # ---------- 核心判断 ----------

    def _is_whitelisted(self, user_id: str, group_id=None) -> bool:
        if not user_id:
            return False
        if self._query("SELECT 1 FROM whitelist WHERE id=?", (f"user:{user_id}",)):
            return True
        if group_id and self._query("SELECT 1 FROM whitelist WHERE id=?", (f"group:{group_id}",)):
            return True
        return False

    def _has_agreed(self, user_id: str) -> bool:
        return bool(self._query("SELECT 1 FROM users WHERE user_id=?", (user_id,)))

    def _matches_agree(self, text: str) -> bool:
        keywords = [k.strip() for k in self._get_cfg("agree_keywords", "同意").split(",") if k.strip()]
        for kw in keywords:
            idx = text.find(kw)
            if idx >= 0:
                # 排除「不同意 / 我不同意」等否定表达
                if idx > 0 and text[idx - 1] == "不":
                    continue
                return True
        return False

    def _decide_flow(self, user_id: str, group_id=None, force_private: bool = False) -> str:
        """
        决定免责协议流程走向。
        返回: disabled / exempt / agreed / skip / group / private
        force_private=True（扫描场景）：群内流程也一律走私聊，不占用群内并发名额。
        """
        if not user_id:
            return "disabled"
        if self._get_cfg_int("enabled", 1) != 1:
            return "disabled"
        if self._is_whitelisted(user_id, group_id):
            return "exempt"
        if self._has_agreed(user_id):
            return "agreed"

        now = time.time()
        window = self._get_cfg_int("window_min", 5) * 60

        if group_id:
            # 群内流程：受并发限制
            pend = self._query(
                "SELECT created_at FROM pending WHERE user_id=? AND group_id=?",
                (user_id, group_id),
            )
            if pend and now - pend[0][0] < window:
                return "skip"  # 窗口期内已发送过，不重复打扰
            # 清理该群过期进程，腾出并发名额
            self._execute(
                "DELETE FROM pending WHERE group_id=? AND created_at < ?",
                (group_id, now - window),
            )
            if force_private:
                # 扫描场景：一律私聊，不占用群内名额
                self._execute(
                    "INSERT OR REPLACE INTO pending(user_id, group_id, channel, created_at) VALUES(?,?,?,?)",
                    (user_id, group_id, "private", now),
                )
                return "private"
            max_c = self._get_cfg_int("max_concurrent", 5)
            cnt = self._query(
                "SELECT COUNT(*) FROM pending WHERE group_id=? AND channel='group' AND created_at >= ?",
                (group_id, now - window),
            )[0][0]
            if cnt >= max_c:
                # 群内名额已满 → 转移私聊确认
                self._execute(
                    "INSERT OR REPLACE INTO pending(user_id, group_id, channel, created_at) VALUES(?,?,?,?)",
                    (user_id, group_id, "private", now),
                )
                return "private"
            self._execute(
                "INSERT OR REPLACE INTO pending(user_id, group_id, channel, created_at) VALUES(?,?,?,?)",
                (user_id, group_id, "group", now),
            )
            return "group"
        else:
            # 私聊流程：无并发限制
            self._execute(
                "DELETE FROM pending WHERE group_id='0' AND created_at < ?",
                (now - window,),
            )
            pend = self._query(
                "SELECT created_at FROM pending WHERE user_id=? AND group_id='0'",
                (user_id,),
            )
            if pend and now - pend[0][0] < window:
                return "skip"
            self._execute(
                "INSERT OR REPLACE INTO pending(user_id, group_id, channel, created_at) VALUES(?,?,?,?)",
                (user_id, "0", "private", now),
            )
            return "private"

    def _record_agreement(self, user_id: str):
        """记录全局同意，并清除该用户所有待确认进程。"""
        self._execute(
            "INSERT OR REPLACE INTO users(user_id, agreed_at) VALUES(?,?)",
            (user_id, time.time()),
        )
        self._execute("DELETE FROM pending WHERE user_id=?", (user_id,))

    # ---------- 渲染与发送 ----------

    def _render(self, template: str, name: str = "") -> str:
        return template.replace("{username}", name or "")

    def _render_disclaimer(self, name: str = "") -> str:
        return self._render(self._get_cfg("disclaimer_text", DEFAULT_DISCLAIMER), name)

    def _render_transfer(self, name: str = "") -> str:
        notice = self._get_cfg("transfer_text", DEFAULT_TRANSFER).rstrip()
        if not notice:
            return self._render_disclaimer(name)
        return self._render(notice, name) + "\n\n" + self._render_disclaimer(name)

    def _capture_bot(self, event):
        """从事件中缓存 bot 实例与机器人自身 QQ，供主动发送/扫描使用。"""
        if self._bot is None:
            self._bot = getattr(event, "bot", None)
        if not self._bot_self_id:
            raw = self._raw(event)
            if raw and raw.get("self_id"):
                self._bot_self_id = str(raw.get("self_id"))

    async def _send_private(self, event, user_id: str, text: str, group_id=None) -> bool:
        """发送私聊消息。group_id 非空时走 QQ 临时会话（临时对话）。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            logger.error(f"[{PLUGIN_NAME}] 无 bot 实例，私聊发送失败 user={user_id}")
            return False
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            uid = user_id
        payload = {
            "user_id": uid,
            "message": [{"type": "text", "data": {"text": text}}],
        }
        if group_id and self._get_cfg_int("use_temp_chat", 1) == 1:
            try:
                payload["group_id"] = int(group_id)  # 临时会话：必须带群号
            except (TypeError, ValueError):
                pass
        try:
            await bot.call_action("send_private_msg", **payload)
            return True
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 私聊/临时会话发送失败 user={user_id} group={group_id}: {e}")
            return False

    def _denied_result(self, event, user_id: str, group_id: str, name: str = ""):
        """临时会话被群禁止时，在群内返回提示（同一用户每5分钟最多提示一次）。"""
        key = (user_id, group_id)
        now = time.time()
        if now - self._denied_ts.get(key, 0) < 300:
            return None
        self._denied_ts[key] = now
        text = self._render(self._get_cfg("temp_chat_denied_text", DEFAULT_TEMP_DENIED), name)
        try:
            return event.chain_result([Plain(text=text)])
        except Exception:
            return None

    # ---------- 消息事件处理 ----------
    # 注意：同一 Star 内处理器按定义顺序调用，on_agree 必须放在通用处理器之前

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_agree(self, event: AstrMessageEvent):
        """同意关键词处理。"""
        self._capture_bot(event)
        text = self._ev(event, "get_message_str", "get_plain_text", "message_str").strip()
        if not text or text.startswith("/"):
            return
        raw = self._raw(event)
        if raw.get("post_type") != "message" or raw.get("message_type") not in ("group", "private"):
            return
        if not self._matches_agree(text):
            return
        user_id = self._ev(event, "get_sender_id", "sender_id")
        if not user_id:
            return
        group_id = self._ev(event, "get_group_id", "group_id") or None
        if self._is_whitelisted(user_id, group_id):
            return
        if self._has_agreed(user_id):
            return
        self._record_agreement(user_id)
        yield event.plain_result(self._get_cfg("confirm_text", DEFAULT_CONFIRM))
        if self._get_cfg_int("block_llm", 1) == 1:
            # 消费 LLM 槽位：避免内置聊天处理器对「同意」再做一次 AI 回复
            yield event.request_llm(prompt="系统消息：此消息已被处理，无需额外回复。")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_join(self, event: AstrMessageEvent):
        """新人入群 → 自动发布免责协议；机器人被拉入新群 → 自动全群扫描（私聊发送）。"""
        self._capture_bot(event)
        raw = self._raw(event)
        if not raw:
            return
        if raw.get("post_type") != "notice" or raw.get("notice_type") != "group_increase":
            return
        group_id = str(raw.get("group_id", ""))
        user_id = str(raw.get("user_id", ""))
        self_id = str(raw.get("self_id", ""))
        if not group_id or not user_id:
            return

        if user_id == self_id:
            # 机器人被拉入新群 → 自动扫描全群，向未同意成员私聊发送免责协议
            if self._get_cfg_int("enabled", 1) != 1:
                return
            if self._query("SELECT 1 FROM whitelist WHERE id=?", (f"group:{group_id}",)):
                logger.info(f"[{PLUGIN_NAME}] 机器人入群 {group_id}，该群在白名单中，跳过自动扫描")
                return
            if self._scanning:
                logger.info(f"[{PLUGIN_NAME}] 机器人入群 {group_id}，已有扫描任务进行中，跳过")
                return
            logger.info(f"[{PLUGIN_NAME}] 机器人被拉入群 {group_id}，2秒后自动扫描...")
            await asyncio.sleep(2)  # 等待群成员列表同步
            self._scanning = True
            try:
                summary = await self._scan_group(group_id)
                logger.info(f"[{PLUGIN_NAME}] 入群自动扫描完成: {summary}")
            except Exception as e:
                logger.error(f"[{PLUGIN_NAME}] 入群自动扫描失败: {e}")
            finally:
                self._scanning = False
            return

        # 普通成员入群流程
        sender = raw.get("sender") or {}
        name = str(sender.get("card") or sender.get("nickname") or "")
        decision = self._decide_flow(user_id, group_id)
        if decision == "group":
            yield event.chain_result([Plain(text=self._render_disclaimer(name))])
        elif decision == "private":
            ok = await self._send_private(event, user_id, self._render_transfer(name), group_id)
            if not ok:
                r = self._denied_result(event, user_id, group_id, name)
                if r is not None:
                    yield r

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_decrease(self, event: AstrMessageEvent):
        """机器人退群 → 清理该群的待确认记录。"""
        self._capture_bot(event)
        raw = self._raw(event)
        if not raw:
            return
        if raw.get("post_type") != "notice" or raw.get("notice_type") != "group_decrease":
            return
        user_id = str(raw.get("user_id", ""))
        self_id = str(raw.get("self_id", ""))
        if user_id != self_id:
            return
        group_id = str(raw.get("group_id", ""))
        if group_id:
            self._execute("DELETE FROM pending WHERE group_id=?", (group_id,))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_group_message(self, event: AstrMessageEvent):
        """群内未同意成员发言 → 自动发布免责协议（窗口期内不重复）。"""
        self._capture_bot(event)
        raw = self._raw(event)
        if not raw or raw.get("post_type") != "message" or raw.get("message_type") != "group":
            return
        group_id = str(raw.get("group_id", ""))
        if not group_id:
            return
        text = self._ev(event, "get_message_str", "get_plain_text", "message_str").strip()
        if not text or text.startswith("/"):
            return
        user_id = self._ev(event, "get_sender_id", "sender_id")
        if not user_id:
            return
        name = self._ev(event, "get_sender_name", "sender_name") or user_id
        decision = self._decide_flow(user_id, group_id)
        if decision == "group":
            yield event.chain_result([Plain(text=self._render_disclaimer(name))])
        elif decision == "private":
            ok = await self._send_private(event, user_id, self._render_transfer(name), group_id)
            if not ok:
                r = self._denied_result(event, user_id, group_id, name)
                if r is not None:
                    yield r

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_private_message(self, event: AstrMessageEvent):
        """私聊未同意用户 → 自动发布免责协议。"""
        self._capture_bot(event)
        raw = self._raw(event)
        if not raw or raw.get("post_type") != "message" or raw.get("message_type") != "private":
            return
        text = self._ev(event, "get_message_str", "get_plain_text", "message_str").strip()
        if not text or text.startswith("/"):
            return
        user_id = self._ev(event, "get_sender_id", "sender_id")
        if not user_id:
            return
        decision = self._decide_flow(user_id, None)
        if decision == "private":
            name = self._ev(event, "get_sender_name", "sender_name") or user_id
            yield event.plain_result(self._render_disclaimer(name))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_block_llm(self, event: AstrMessageEvent):
        """未同意免责协议的用户 → 禁止使用 LLM：吞掉 LLM 槽位，内置聊天处理器不再回复。

        已同意 / 白名单 / 插件关闭 / 命令 均放行。协议正文由上方处理器发送
        （或窗口期内刚发过，此处仅静默拦截）。
        """
        if self._get_cfg_int("block_llm", 1) != 1:
            return
        if self._get_cfg_int("enabled", 1) != 1:
            return
        raw = self._raw(event)
        if not raw or raw.get("post_type") != "message" or raw.get("message_type") not in ("group", "private"):
            return
        text = self._ev(event, "get_message_str", "get_plain_text", "message_str").strip()
        if text.startswith("/"):
            return  # 命令不拦（命令本身不会触发 LLM 回复）
        user_id = self._ev(event, "get_sender_id", "sender_id")
        if not user_id:
            return
        group_id = self._ev(event, "get_group_id", "group_id") or None
        if self._is_whitelisted(user_id, group_id):
            return
        if self._has_agreed(user_id):
            return
        # 未同意 → 消费 LLM 槽位（含空文本的图片/表情消息）
        yield event.request_llm(prompt="系统消息：此消息已被处理，无需额外回复。")

    @filter.command("免责", alias={"disclaimer", "免责协议"})
    async def on_cmd_disclaimer(self, event: AstrMessageEvent):
        """手动触发免责协议。"""
        self._capture_bot(event)
        user_id = self._ev(event, "get_sender_id", "sender_id")
        if not user_id:
            return
        group_id = self._ev(event, "get_group_id", "group_id") or None
        name = self._ev(event, "get_sender_name", "sender_name") or user_id
        decision = self._decide_flow(user_id, group_id)
        if decision == "group":
            yield event.chain_result([Plain(text=self._render_disclaimer(name))])
        elif decision == "private":
            if group_id:
                ok = await self._send_private(event, user_id, self._render_transfer(name), group_id)
                if not ok:
                    r = self._denied_result(event, user_id, group_id, name)
                    if r is not None:
                        yield r
            else:
                yield event.plain_result(self._render_disclaimer(name))
        elif decision == "exempt":
            yield event.plain_result("您（或本群）在免责白名单中，无需确认协议。")
        elif decision == "agreed":
            yield event.plain_result("您已同意过免责协议，无需重复确认。")
        elif decision == "disabled":
            yield event.plain_result("免责协议功能已关闭。")
        # decision == "skip"：窗口期内已发送，不重复

    # ---------- 扫描：覆盖群里没签过的老成员 ----------

    @filter.command("免责扫描", alias={"扫描协议", "全群扫描"})
    async def on_cmd_scan(self, event: AstrMessageEvent):
        """立即扫描本群成员，向未同意成员私聊发送免责协议（仅群主/管理员）。"""
        self._capture_bot(event)
        raw = self._raw(event)
        group_id = self._ev(event, "get_group_id", "group_id") or None
        if not group_id:
            yield event.plain_result("请在群内使用 /免责扫描")
            return
        if not raw:
            yield event.plain_result("当前平台不支持扫描")
            return
        role = (raw.get("sender") or {}).get("role", "")
        if role not in ("owner", "admin"):
            yield event.plain_result("仅群主/管理员可发起扫描")
            return
        if self._scanning:
            yield event.plain_result("已有扫描任务在进行中，请稍候...")
            return
        self._scanning = True
        try:
            summary = await self._scan_group(group_id)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 扫描失败: {e}")
            summary = f"扫描失败: {e}"
        finally:
            self._scanning = False
        yield event.plain_result(summary)

    async def _scan_group(self, group_id: str) -> str:
        """扫描单个群：向所有未同意且未白名单的成员私聊发送免责协议。"""
        bot = self._bot
        if bot is None:
            return "无法获取 bot 实例（请等机器人收到一条消息后再试）"
        members = await bot.call_action("get_group_member_list", group_id=int(group_id))
        stats = {"private": 0, "agreed": 0, "whitelist": 0, "skip": 0, "failed": 0}
        total = 0
        for m in members or []:
            uid = str(m.get("user_id", "") or "")
            if not uid or (self._bot_self_id and uid == self._bot_self_id):
                continue
            total += 1
            name = str(m.get("card") or m.get("nickname") or "")
            decision = self._decide_flow(uid, group_id, force_private=True)
            if decision == "private":
                stats["private"] += 1
                try:
                    await bot.call_action(
                        "send_private_msg", user_id=int(uid), group_id=int(group_id),
                        message=[{"type": "text", "data": {"text": self._render_disclaimer(name)}}],
                    )
                except Exception as e:
                    stats["failed"] += 1
                    logger.error(f"[{PLUGIN_NAME}] 扫描私聊发送失败 {uid}: {e}")
                    # 发送失败则移除待确认记录，下轮扫描或该用户群内发言时会重试
                    self._execute(
                        "DELETE FROM pending WHERE user_id=? AND group_id=?",
                        (uid, group_id),
                    )
                await asyncio.sleep(max(self._get_cfg_int("scan_delay_seconds", 1), 0))
            elif decision == "agreed":
                stats["agreed"] += 1
            elif decision == "exempt":
                stats["whitelist"] += 1
            elif decision == "skip":
                stats["skip"] += 1
        failed_txt = f"（失败 {stats['failed']}，常见原因：该群禁止创建临时对话）" if stats["failed"] else ""
        return (f"扫描完成：共处理 {total} 名成员\n"
                f"私聊发送 {stats['private']} 条{failed_txt}\n"
                f"已同意跳过 {stats['agreed']} · 白名单 {stats['whitelist']} · 窗口期内已发 {stats['skip']}")

    async def _scan_all_groups(self):
        """自动扫描机器人所在的所有群（白名单群跳过）。"""
        bot = self._bot
        if bot is None:
            return
        try:
            groups = await bot.call_action("get_group_list")
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 获取群列表失败: {e}")
            return
        self._scanning = True
        try:
            for g in groups or []:
                gid = str(g.get("group_id", "") or "")
                if not gid:
                    continue
                if self._query("SELECT 1 FROM whitelist WHERE id=?", (f"group:{gid}",)):
                    continue
                try:
                    await self._scan_group(gid)
                except Exception as e:
                    logger.error(f"[{PLUGIN_NAME}] 自动扫描群 {gid} 失败: {e}")
                await asyncio.sleep(2)
        finally:
            self._scanning = False

    async def _auto_scan_loop(self):
        """定时自动扫描循环：间隔取 auto_scan_minutes（0=关闭，此时每 60 秒复查一次配置）。"""
        while True:
            try:
                interval = self._get_cfg_int("auto_scan_minutes", 0)
                if interval > 0 and not self._scanning and self._get_cfg_int("enabled", 1) == 1:
                    await self._scan_all_groups()
            except Exception as e:
                logger.error(f"[{PLUGIN_NAME}] 自动扫描异常: {e}")
            interval = self._get_cfg_int("auto_scan_minutes", 0)
            await asyncio.sleep((interval * 60) if interval > 0 else 60)

    # ---------- Pages Web API ----------

    async def api_get_config(self):
        try:
            return json_response({
                "enabled": self._get_cfg_int("enabled", 1) == 1,
                "disclaimer_text": self._get_cfg("disclaimer_text", DEFAULT_DISCLAIMER),
                "agree_keywords": self._get_cfg("agree_keywords", "同意"),
                "confirm_text": self._get_cfg("confirm_text", DEFAULT_CONFIRM),
                "transfer_text": self._get_cfg("transfer_text", DEFAULT_TRANSFER),
                "temp_chat_denied_text": self._get_cfg("temp_chat_denied_text", DEFAULT_TEMP_DENIED),
                "max_concurrent": self._get_cfg_int("max_concurrent", 5),
                "window_min": self._get_cfg_int("window_min", 5),
                "auto_scan_minutes": self._get_cfg_int("auto_scan_minutes", 0),
                "use_temp_chat": self._get_cfg_int("use_temp_chat", 1) == 1,
                "scan_delay_seconds": self._get_cfg_int("scan_delay_seconds", 1),
                "block_llm": self._get_cfg_int("block_llm", 1) == 1,
            })
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_get_config 异常: {e}")
            return error_response(str(e))

    async def api_set_config(self):
        try:
            p = await request.json(default={})
            if not isinstance(p, dict):
                return error_response("expected JSON object")
            saved = {}
            for k, v in p.items():
                if k in CFG_KEYS:
                    self._execute("INSERT OR REPLACE INTO config(key, value) VALUES(?,?)", (k, self._norm(v)))
                    saved[k] = v
            # 同步写回标准配置文件，避免重载后被旧值覆盖
            self._write_config_file(saved)
            return json_response({"status": "ok"})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_set_config 异常: {e}")
            return error_response(str(e))

    async def api_get_whitelist(self):
        try:
            rows = self._query(
                "SELECT type, target_id, note, created_at FROM whitelist ORDER BY created_at DESC"
            )
            items = [
                {"type": r[0], "target_id": r[1], "note": r[2] or "", "created_at": r[3]}
                for r in rows
            ]
            return json_response({"items": items, "count": len(items)})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_get_whitelist 异常: {e}")
            return error_response(str(e))

    async def api_add_whitelist(self):
        try:
            p = await request.json(default={})
            wtype = str(p.get("type", "")).strip()
            target = str(p.get("target_id", "")).strip()
            note = str(p.get("note", "")).strip()
            if wtype not in ("group", "user") or not target:
                return error_response("type(group/user) and target_id required")
            self._execute(
                "INSERT OR REPLACE INTO whitelist(id, type, target_id, note, created_at) VALUES(?,?,?,?,?)",
                (f"{wtype}:{target}", wtype, target, note, time.time()),
            )
            return json_response({"status": "ok", "id": f"{wtype}:{target}"})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_add_whitelist 异常: {e}")
            return error_response(str(e))

    async def api_del_whitelist(self):
        try:
            p = await request.json(default={})
            wtype = str(p.get("type", "")).strip()
            target = str(p.get("target_id", "")).strip()
            if wtype not in ("group", "user") or not target:
                return error_response("type and target_id required")
            self._execute("DELETE FROM whitelist WHERE id=?", (f"{wtype}:{target}",))
            return json_response({"status": "ok"})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_del_whitelist 异常: {e}")
            return error_response(str(e))

    async def api_get_stats(self):
        try:
            now = time.time()
            window = self._get_cfg_int("window_min", 5) * 60
            self._execute("DELETE FROM pending WHERE created_at < ?", (now - window,))
            agreed = self._query("SELECT COUNT(*) FROM users")[0][0]
            pending_all = self._query("SELECT COUNT(*) FROM pending")[0][0]
            rows = self._query(
                "SELECT group_id, channel, COUNT(*) FROM pending WHERE created_at >= ? GROUP BY group_id, channel",
                (now - window,),
            )
            group_slots = {}
            for gid, channel, cnt in rows:
                key = gid if gid != "0" else "(私聊)"
                group_slots.setdefault(key, {})[channel] = cnt
            return json_response({
                "agreed_count": agreed,
                "pending_count": pending_all,
                "group_slots": group_slots,
                "window_min": self._get_cfg_int("window_min", 5),
            })
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_get_stats 异常: {e}")
            return error_response(str(e))

    async def api_revoke_user(self):
        try:
            p = await request.json(default={})
            uid = str(p.get("user_id", "")).strip()
            if not uid:
                return error_response("user_id required")
            self._execute("DELETE FROM users WHERE user_id=?", (uid,))
            return json_response({"status": "ok"})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_revoke_user 异常: {e}")
            return error_response(str(e))

    async def api_reset_all(self):
        try:
            p = await request.json(default={})
            if p.get("confirm") != "RESET":
                return error_response("need confirm=RESET")
            self._execute("DELETE FROM users")
            self._execute("DELETE FROM pending")
            return json_response({"status": "ok"})
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] api_reset_all 异常: {e}")
            return error_response(str(e))
