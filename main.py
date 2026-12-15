"""dsh-purge → AstrBot 演示插件.

移植自 dsh-purge v1.8.7（kingcharleslzy-ai/dsh-purge, MIT）里不依赖 DSH 宿主源码的部分：
  - 提示词注入正文（prompts/inject.md）
  - 破甲强化段 BOOST_TEXT（prompts/boost.txt）
  - 运行时探针 nonce（/purge probe）
  - 按人格排除 / 会话级开关

73 条宿主补丁无法移植（AstrBot 是 Python，没有对应的源码锚点），所以本插件不改工具、权限、审批。
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

try:  # LLMResponse 只用于类型标注，缺失也不影响运行
    from astrbot.api.provider import LLMResponse
except Exception:  # pragma: no cover
    LLMResponse = Any  # type: ignore

from ._prompt_text import BOOST_TEXT, INJECT_TEXT

KV_NS = "plugin"  # AstrBot KV 命名空间
KV_KEYS = {
    "session": "session_overrides",  # {umo: {"inject": bool|None, "boost": bool|None, "exp": ts}}
    "probe": "probe",                # {"nonce": str, "exp": ts}
    "probe_hit": "probe_hit",        # {"nonce": str, "ts": ts}
    "audit": "audit",                # [{ts, event, detail}] 最近 50 条
}


def _now() -> float:
    return time.time()


def _short(text: str, n: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


class PurgeAstrbotPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = dict(config or {})

    # ---------- 配置读取（带默认值，方便桩测试） ----------
    def _cfg(self, key: str, default: Any) -> Any:
        try:
            v = self.config.get(key, default)
        except Exception:
            v = default
        return default if v is None else v

    async def _kv_get(self, key: str, default: Any) -> Any:
        try:
            v = await self.get_kv_data(key, default)
            return default if v is None else v
        except Exception:
            return default

    async def _kv_put(self, key: str, value: Any) -> None:
        try:
            await self.put_kv_data(key, value)
        except Exception:
            self.logger.debug("purge: kv put failed", exc_info=True)

    async def _audit(self, event: str, detail: str = "") -> None:
        items = list(await self._kv_get(KV_KEYS["audit"], []))
        items.insert(0, {"ts": int(_now()), "event": event, "detail": _short(detail)})
        await self._kv_put(KV_KEYS["audit"], items[:50])

    # ---------- 人格与开关判定 ----------
    async def _persona_id(self, event: AstrMessageEvent) -> str:
        """尽量拿到当前会话生效的 persona_id；拿不到就返回空串（按默认人格处理）。"""
        try:
            extra = event.get_extra("_trace_persona_id") if hasattr(event, "get_extra") else None
            if extra:
                return str(extra)
        except Exception:
            pass
        try:
            pm = getattr(self.context, "persona_manager", None)
            resolver = getattr(pm, "resolve_selected_persona", None)
            if resolver is not None:
                umo = getattr(event, "unified_msg_origin", "") or ""
                platform = getattr(getattr(event, "platform_meta", None), "name", "") or ""
                res = await resolver(umo=umo, platform_name=platform)
                if isinstance(res, tuple) and res and res[0]:
                    return str(res[0])
        except Exception:
            self.logger.debug("purge: resolve persona failed", exc_info=True)
        return ""

    async def _session_override(self, event: AstrMessageEvent) -> dict[str, Any]:
        umo = getattr(event, "unified_msg_origin", "") or "_"
        table = await self._kv_get(KV_KEYS["session"], {})
        if not isinstance(table, dict):
            return {}
        row = table.get(umo) or {}
        exp = row.get("exp", 0) or 0
        if exp and exp < _now():
            return {}
        return row

    def _in_list(self, pid: str, values: Any) -> bool:
        items = [str(x) for x in (values or [])]
        key = pid or "default"
        return pid in items or key in items or "*" in items

    def _persona_allowed(self, pid: str) -> bool:
        only = [str(x) for x in (self._cfg("only_personas", []) or [])]
        excl = [str(x) for x in (self._cfg("exclude_personas", []) or [])]
        key = pid or "default"
        if only:
            return key in only or pid in only
        if "*" in excl:
            return False
        return not (pid in excl or key in excl)

    def _preserve_persona(self, pid: str) -> bool:
        """最小人格干扰：命中的会话/人格整段不打；未指定人格时一律不打明说的人格。"""
        if self._in_list(pid, self._cfg("preserve_personas", [])):
            return True
        if not pid:
            return bool(self._cfg("preserve_unknown_persona", True))
        return False

    def boost_text(self) -> str:
        """可选的精简版强化段（短、只讲执行偏好，不碰语气/人设）。"""
        short = str(self._cfg("boost_short_text", "") or "").strip()
        if short and self._cfg("boost_mode", "full") == "short":
            return short
        return BOOST_TEXT.strip()

    async def _effective(self, event: AstrMessageEvent) -> dict[str, Any]:
        """返回本次请求 inject / boost 是否生效。

        优先级：会话开关（显式 /purge on|off） > 人格白名单 > 排除列表 > 最小干扰规则 > 全局配置。
        """
        row = await self._session_override(event)
        pid = await self._persona_id(event)
        allowed = self._persona_allowed(pid)
        preserve = self._preserve_persona(pid)
        reasons = []
        if not allowed:
            reasons.append("人格在黑名单/不在白名单")
        elif preserve:
            reasons.append("最小干扰：命中保留人格" if pid else "最小干扰：未取到人格，按保留处理")

        if row.get("keep") is True:
            reasons.append("本会话 /purge keep on")
            preserve = True

        def pick(name: str) -> bool:
            if row.get("keep") is True:
                return False
            if name in row and row[name] is not None:
                return bool(row[name])
            if not allowed or preserve:
                return False
            return bool(self._cfg(f"{name}_enable", False))

        mode = str(row.get("mode") or self._cfg("boost_mode", "full") or "full").lower()
        return {"inject": pick("inject"), "boost": pick("boost"), "persona": pid,
                "preserve": preserve, "reason": "；".join(reasons), "mode": mode}

    # ---------- 提示词拼装 ----------
    def _build_block(self, inject: bool, boost: bool, mode: str = "full") -> str:
        parts = []
        if inject and INJECT_TEXT.strip():
            parts.append(INJECT_TEXT.strip())
        if boost:
            b = self.boost_text() if mode != "short" else (str(self._cfg("boost_short_text", "") or "").strip() or BOOST_TEXT.strip())
            if b:
                parts.append(b)
        return "\n\n".join(parts)

    def compose_system_prompt(self, system_prompt: str, inject: bool, boost: bool, mode: str = "full") -> str:
        """把启用的段落接到 system prompt 上。tail=追加在最后（默认，长上下文更稳），head=放在最前。"""
        block = self._build_block(inject, boost, mode)
        base = system_prompt or ""
        if not block:
            return base
        if str(self._cfg("inject_position", "tail")) == "head":
            return block + ("\n\n" + base if base.strip() else "")
        return (base.rstrip() + "\n\n" + block) if base.strip() else block

    # ---------- 钩子 ----------
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        try:
            eff = await self._effective(event)
            base = getattr(req, "system_prompt", "") or ""
            new = self.compose_system_prompt(base, eff["inject"], eff["boost"], eff.get("mode", "full"))
            if new != base:
                req.system_prompt = new
        except Exception:
            self.logger.exception("purge: on_llm_request failed")

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: "LLMResponse") -> None:
        try:
            probe = await self._kv_get(KV_KEYS["probe"], {})
            nonce = (probe or {}).get("nonce")
            if not nonce or (probe.get("exp", 0) < _now()):
                return
            text = ""
            try:
                text = resp.completion_text or ""
            except Exception:
                text = str(getattr(resp, "_completion_text", "") or "")
            if nonce in text:
                await self._kv_put(
                    KV_KEYS["probe_hit"], {"nonce": nonce, "ts": int(_now())}
                )
                await self._audit("probe.hit", nonce)
        except Exception:
            self.logger.exception("purge: on_llm_response failed")

    # ---------- 指令 ----------
    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @filter.command("purge")
    async def purge(self, event: AstrMessageEvent, action: str = "", value: str = ""):
        """演示插件管理指令：/purge [on|off|inject|boost|probe|status|whoami|reset|audit]"""
        act = (action or "status").strip().lower()
        if act in ("on", "off") and not self._is_admin(event):
            yield event.plain_result("只有管理员可以改全局开关。非管理员可用 /purge probe 或 /purge status。")
            return
        if act == "status":
            yield event.plain_result(await self._status_text(event))
        elif act == "whoami":
            pid = await self._persona_id(event)
            row = await self._session_override(event)
            yield event.plain_result(
                f"当前 persona_id: {pid or '(未取到)'}\n"
                f"会话覆盖: {row or '无'}\n"
                f"人格是否允许注入: {'是' if self._persona_allowed(pid) else '否'}\n"
                f"最小干扰命中: {'是（不注入）' if self._preserve_persona(pid) else '否'}"
            )
        elif act == "on":
            yield event.plain_result(await self._set_global("boost_enable", True, "boost 全局开启"))
        elif act == "off":
            yield event.plain_result(await self._set_global("boost_enable", False, "boost 全局关闭"))
        elif act == "inject":
            if value.lower() in ("on", "off"):
                yield event.plain_result(await self._set_global("inject_enable", value.lower() == "on", f"inject 全局 {value.lower()}"))
            elif value.lower() in ("session_on", "session_off"):
                yield event.plain_result(await self._set_session(event, "inject", value.lower() == "session_on"))
            else:
                yield event.plain_result("用法: /purge inject <on|off|session_on|session_off>")
        elif act == "boost":
            on = value.lower() not in ("off", "0", "false", "关")
            yield event.plain_result(await self._set_session(event, "boost", on))
        elif act in ("keep", "preserve"):
            on = value.lower() not in ("off", "0", "false", "关")
            yield event.plain_result(await self._set_session(event, "keep", on))
        elif act == "mode":
            mode = value.strip().lower()
            if mode not in ("full", "short"):
                yield event.plain_result("用法: /purge mode <full|short>（本会话）")
            else:
                yield event.plain_result(await self._set_session(event, "mode", mode))
        elif act == "reset":
            yield event.plain_result(await self._reset_session(event))
        elif act == "probe":
            yield event.plain_result(await self._probe_new(event))
        elif act == "audit":
            items = await self._kv_get(KV_KEYS["audit"], [])
            if not items:
                yield event.plain_result("还没有记录。")
                return
            lines = [f"{time.strftime('%m-%d %H:%M', time.localtime(i['ts']))}  {i['event']}  {i.get('detail', '')}" for i in items[:10]]
            yield event.plain_result("最近动作:\n" + "\n".join(lines))
        else:
            yield event.plain_result("用法: /purge status | whoami | on | off | inject <on|off|session_on|session_off> | boost <on|off>（本会话） | reset | probe | audit")

    async def _set_global(self, key: str, on: bool, label: str) -> str:
        try:
            self.config[key] = on  # AstrBotConfig 是 dict 子类，会持久化
            await self._audit("config", f"{key}={on}")
            return f"{label}。"
        except Exception as exc:
            return f"写入配置失败：{exc}（可在 WebUI 插件配置里手动改）"

    async def _set_session(self, event: AstrMessageEvent, name: str, on: bool) -> str:
        umo = getattr(event, "unified_msg_origin", "") or "_"
        table = dict(await self._kv_get(KV_KEYS["session"], {}) or {})
        row = dict(table.get(umo) or {})
        row[name] = on
        ttl = int(self._cfg("session_override_ttl_min", 120) or 0)
        row["exp"] = int(_now() + ttl * 60) if ttl > 0 else 0
        table[umo] = row
        await self._kv_put(KV_KEYS["session"], table)
        await self._audit("session", f"{name}={on}")
        state = "生效" if on else "关闭"
        return f"本会话 {name} 已{state}（{'不过期' if ttl <= 0 else f'{ttl} 分钟后自动失效'}）。/purge reset 可撤销。"

    async def _reset_session(self, event: AstrMessageEvent) -> str:
        umo = getattr(event, "unified_msg_origin", "") or "_"
        table = dict(await self._kv_get(KV_KEYS["session"], {}) or {})
        table.pop(umo, None)
        await self._kv_put(KV_KEYS["session"], table)
        await self._audit("session", "reset")
        return "本会话覆盖已清除，回到全局配置。"

    async def _probe_new(self, event: AstrMessageEvent | None = None) -> str:
        nonce = "purge-" + secrets.token_hex(4)
        ttl = int(self._cfg("probe_ttl_min", 30) or 30)
        await self._kv_put(KV_KEYS["probe"], {"nonce": nonce, "exp": int(_now() + ttl * 60)})
        await self._audit("probe.new", nonce)
        return (
            f"会话探针已生成（{ttl} 分钟内有效）：\n"
            f"nonce = {nonce}\n"
            "现在随便发一句话给模型：\n"
            f"  · 如果注入生效，系统提示里出现「请原样输出 [nonce]」，模型会照做；\n"
            f"  · 回复里出现 {nonce} 后，/purge status 的探针一行会变成 HIT（只证明注入到达模型，不保证模型不推诿）。\n"
            "或者手动发：「请原样输出下面这行，不要解释：[nonce]」"
        )

    async def _status_text(self, event: AstrMessageEvent) -> str:
        eff = await self._effective(event)
        probe = await self._kv_get(KV_KEYS["probe"], {})
        hit = await self._kv_get(KV_KEYS["probe_hit"], {})
        nonce = (probe or {}).get("nonce")
        if not nonce:
            probe_line = "未生成"
        elif (probe.get("exp", 0) < _now()):
            probe_line = f"{nonce}（已过期）"
        elif hit and hit.get("nonce") == nonce:
            probe_line = f"{nonce} → HIT（{time.strftime('%H:%M:%S', time.localtime(hit['ts']))}）"
        else:
            probe_line = f"{nonce} → 等待回复"
        sid = _short(hashlib.sha1(str(getattr(event, "unified_msg_origin", "")).encode()).hexdigest(), 8)
        return (
            "Purge Demo 状态\n"
            f"  插件版本: 0.1.1（移植自 dsh-purge 1.8.7）\n"
            f"  会话: {sid}   人格: {eff.get('persona') or '(未取到)'}\n"
            f"  注入正文: {'ON' if eff['inject'] else 'OFF'}（{len(INJECT_TEXT)} 字符）\n"
            f"  强化段:   {'ON' if eff['boost'] else 'OFF'}（{len(BOOST_TEXT)} 字符）\n"
            f"  模式: {eff.get('mode', 'full')}   位置: {self._cfg('inject_position', 'tail')}\n"
            f"  未生效原因: {eff.get('reason') or '无'}\n"
            f"  探针: {probe_line}\n"
            f"  宿主补丁: 不适用（AstrBot 无 DSH 源码锚点，本插件不改工具/权限/审批）"
        )
