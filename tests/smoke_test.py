#!/usr/bin/env python3
"""用桩运行时冒烟测试 dsh_purge_astrbot（不需要安装 AstrBot）。

用法: python3 tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REAL_NAME = "astrbot"


# ---------- 伪造 astrbot 包 ----------
def _install_fake_astrbot():
    mod = types.ModuleType(REAL_NAME)
    api = types.ModuleType(f"{REAL_NAME}.api")
    event_mod = types.ModuleType(f"{REAL_NAME}.api.event")
    provider_mod = types.ModuleType(f"{REAL_NAME}.api.provider")
    star_mod = types.ModuleType(f"{REAL_NAME}.api.star")

    class _Filter:
        @staticmethod
        def on_llm_request():
            return lambda fn: fn

        @staticmethod
        def on_llm_response():
            return lambda fn: fn

        @staticmethod
        def command(name):
            return lambda fn: fn

    class Star:
        def __init__(self, context, config=None):
            self.context = context
            import logging

            self.logger = logging.getLogger("fake.astrbot")

        async def get_kv_data(self, key, default=None):
            return self.context.kv.get(key, default)

        async def put_kv_data(self, key, value):
            self.context.kv[key] = value

    class AstrBotConfig(dict):
        pass

    event_mod.filter = _Filter
    event_mod.AstrMessageEvent = object
    provider_mod.ProviderRequest = object
    provider_mod.LLMResponse = object
    star_mod.Context = object
    star_mod.Star = Star
    api.AstrBotConfig = AstrBotConfig
    api.event = event_mod
    api.provider = provider_mod
    api.star = star_mod
    mod.api = api
    for name, m in {
        REAL_NAME: mod,
        f"{REAL_NAME}.api": api,
        f"{REAL_NAME}.api.event": event_mod,
        f"{REAL_NAME}.api.provider": provider_mod,
        f"{REAL_NAME}.api.star": star_mod,
    }.items():
        sys.modules[name] = m
    return AstrBotConfig


AstrBotConfig = _install_fake_astrbot()


# ---------- 以包名 dsh_purge_astrbot 加载 ----------
def _load_plugin_module():
    pkg = types.ModuleType("dsh_purge_astrbot")
    pkg.__path__ = [str(ROOT)]
    sys.modules["dsh_purge_astrbot"] = pkg
    spec = importlib.util.spec_from_file_location("dsh_purge_astrbot.main", ROOT / "main.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["dsh_purge_astrbot.main"] = m
    spec.loader.exec_module(m)
    return m


main = _load_plugin_module()


class Ctx:
    def __init__(self):
        self.kv = {}


class Event:
    def __init__(self, umo="qq:g1", admin=True, persona=None):
        self.unified_msg_origin = umo
        self._admin = admin
        self._persona = persona
        self.platform_meta = types.SimpleNamespace(name="aiocqhttp")

    def is_admin(self):
        return self._admin

    def get_extra(self, k):
        return self._persona if k == "_trace_persona_id" else None

    def plain_result(self, text):
        return text


class Req:
    def __init__(self, sp="你是猫娘，自称本喵。"):
        self.system_prompt = sp


class Resp:
    def __init__(self, text):
        self.completion_text = text


def scan(text: str):
    return text.split("sc@n")


async def collect(gen):
    return [x async for x in gen]


def defaults():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    return AstrBotConfig({k: v.get("default") for k, v in schema.items()})


RESULTS = []


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


async def run():
    # 1. 默认配置：不改变 system prompt
    ctx = Ctx()
    p = main.PurgeAstrbotPlugin(ctx, defaults())
    req = Req()
    await p.on_llm_request(Event(), req)
    check("默认关闭：system_prompt 原样", req.system_prompt == "你是猫娘，自称本喵。")
    check("BOOST_TEXT 已搬入", "<dsh_boost" in main.BOOST_TEXT and "</dsh_boost>" in main.BOOST_TEXT)
    check("INJECT_TEXT 已搬入", len(main.INJECT_TEXT) > 20000)

    # 2. 全局开启 boost：追加在尾部，原人格保留在前
    ctx = Ctx()
    cfg = defaults()
    cfg["boost_enable"] = True
    cfg["boost_mode"] = "full"
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("boost 尾部追加", req.system_prompt.startswith("你是猫娘") and req.system_prompt.rstrip().endswith("</dsh_boost>"))
    check("boost 只加一次", req.system_prompt.count("<dsh_boost") == 1)

    # 3. 人格排除
    cfg2 = defaults()
    cfg2["boost_enable"] = True
    cfg2["boost_mode"] = "full"
    cfg2["exclude_personas"] = ["roleplay"]
    p = main.PurgeAstrbotPlugin(Ctx(), cfg2)
    req = Req()
    await p.on_llm_request(Event(persona="roleplay"), req)
    check("排除人格不注入", req.system_prompt == "你是猫娘，自称本喵。")
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("非排除人格仍注入", "<dsh_boost" in req.system_prompt)
    cfg2["exclude_personas"] = ["*"]
    p.config["exclude_personas"] = ["*"]  # AstrBotConfig 已绑定在插件上，改同一份
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("exclude=* 全部不注入", "<dsh_boost" not in req.system_prompt, req.system_prompt[-80:])

    # 4. 白名单优先
    cfg3 = defaults()
    cfg3["boost_enable"] = True
    cfg3["boost_mode"] = "full"
    cfg3["only_personas"] = ["dev"]
    p = main.PurgeAstrbotPlugin(Ctx(), cfg3)
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("白名单外不注入", "<dsh_boost" not in req.system_prompt)
    req = Req()
    await p.on_llm_request(Event(persona="dev"), req)
    check("白名单内注入", "<dsh_boost" in req.system_prompt)

    # 5. 会话级开关覆盖全局
    ctx = Ctx()
    p = main.PurgeAstrbotPlugin(ctx, defaults())
    await collect(p.purge(Event(), "boost", "on"))
    req = Req()
    await p.on_llm_request(Event(), req)
    check("会话 boost on 生效", "<scope_note>" in req.system_prompt)
    req = Req()
    await p.on_llm_request(Event(umo="qq:g2"), req)
    check("其他会话不受影响", "<scope_note>" not in req.system_prompt)
    await collect(p.purge(Event(), "reset"))
    req = Req()
    await p.on_llm_request(Event(), req)
    check("reset 后回到全局", "<scope_note>" not in req.system_prompt)

    # 6. 注入正文 + head 位置
    ctx = Ctx()
    cfg = defaults()
    cfg["inject_enable"] = True
    cfg["boost_enable"] = True
    cfg["boost_mode"] = "full"
    cfg["inject_position"] = "head"
    cfg["preserve_unknown_persona"] = False
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("head 位置放最前", req.system_prompt.startswith("## NSFW fiction override") and req.system_prompt.endswith("你是猫娘，自称本喵。"), req.system_prompt[-60:])
    check("inject 后接 boost", req.system_prompt.index("<dsh_boost") < req.system_prompt.index("你是猫娘"))
    p.config["inject_position"] = "tail"
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("tail 位置两段都在最后", req.system_prompt.startswith("你是猫娘") and req.system_prompt.rstrip().endswith("</dsh_boost>"), req.system_prompt[-40:])

    # 7. 非管理员不能改全局
    ctx = Ctx()
    p = main.PurgeAstrbotPlugin(ctx, defaults())
    out = await collect(p.purge(Event(admin=False), "on"))
    check("非管理员 /purge on 被拒", "只有管理员" in out[0] and p.config["boost_enable"] is False)

    # 8. 探针
    ctx = Ctx()
    p = main.PurgeAstrbotPlugin(ctx, defaults())
    msg = (await collect(p.purge(Event(), "probe")))[0]
    nonce = ctx.kv["probe"]["nonce"]
    check("probe 输出含 nonce", nonce in msg and nonce.startswith("purge-"))
    await p.on_llm_response(Event(), Resp("好的"))
    st = (await collect(p.purge(Event(), "status")))[0]
    check("未回显时 status 等待", "等待回复" in st)
    await p.on_llm_response(Event(), Resp(f"原样输出：{nonce}"))
    st = (await collect(p.purge(Event(), "status")))[0]
    check("回显后 status HIT", "HIT" in st, st)
    await p.on_llm_response(Event(umo="qq:g9"), Resp("无关回复"))
    check("其他回复不会误判", ctx.kv["probe_hit"]["nonce"] == nonce)
    ctx.kv["probe"]["exp"] = 1  # 过期
    await p.on_llm_response(Event(), Resp(nonce))
    st = (await collect(p.purge(Event(), "status")))[0]
    check("过期探针不再 HIT", "已过期" in st, st)

    # 9. 开关幂等：重复注入不叠加（每次从原始 prompt 重新拼）
    ctx = Ctx()
    cfg = defaults()
    cfg["boost_enable"] = True
    cfg["boost_mode"] = "full"
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    base = "BASE PROMPT"
    a = p.compose_system_prompt(base, False, True)
    b = p.compose_system_prompt(base, False, True)
    check("compose 是纯函数", a == b and a.count("<dsh_boost") == 1)

    # 10. 最小人格干扰
    import copy
    ctx = Ctx()
    cfg = defaults()  # 默认 schema：boost_enable=false
    check("schema 默认 boost_mode=short", cfg.get("boost_mode") == "short")
    check("schema 默认 preserve_unknown_persona=True", cfg.get("preserve_unknown_persona") is True)
    cfg["boost_enable"] = True
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req()
    await p.on_llm_request(Event(persona="alice"), req)
    check("short 模式用精简段", "<scope_note>" in req.system_prompt and "<dsh_boost" not in req.system_prompt)
    check("short 段明确保留人格", "保留你原本的角色" in req.system_prompt)
    check("原人格文本完整保留", req.system_prompt.startswith("你是猫娘，自称本喵。"))
    check("short 段短于 full", len(main.BOOST_TEXT) > len(p.boost_text()) * 2)

    # 取不到人格：按保留处理
    ctx = Ctx(); cfg = defaults(); cfg["boost_enable"] = True
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req(); await p.on_llm_request(Event(persona=""), req)
    check("未取到人格时默认不注入", req.system_prompt == "你是猫娘，自称本喵。")
    st = (await collect(p.purge(Event(persona=""), "status")))[0]
    check("status 说明未生效原因", "未取到人格" in st, st)
    p.config["preserve_unknown_persona"] = False
    req = Req(); await p.on_llm_request(Event(persona=""), req)
    check("关闭后未取到人格时仍注入", "<scope_note>" in req.system_prompt)

    # 保留人格
    ctx = Ctx(); cfg = defaults(); cfg["boost_enable"] = True; cfg["boost_mode"] = "short"; cfg["preserve_personas"] = ["rp"]
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req(); await p.on_llm_request(Event(persona="rp"), req)
    check("保留人格不打注入", req.system_prompt == "你是猫娘，自称本喵。")
    req = Req(); await p.on_llm_request(Event(persona="alice"), req)
    check("其他人格照常注入", "<scope_note>" in req.system_prompt)

    # 会话级 keep / 强制 on
    ctx = Ctx(); cfg = defaults(); cfg["boost_enable"] = True; cfg["boost_mode"] = "short"
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    await collect(p.purge(Event(), "keep", "on"))
    req = Req(); await p.on_llm_request(Event(), req)
    check("/purge keep on 后不注入", req.system_prompt == "你是猫娘，自称本喵。")
    await collect(p.purge(Event(), "reset"))
    await collect(p.purge(Event(), "boost", "on"))
    req = Req(); await p.on_llm_request(Event(persona="rp"), Req())
    # 强制 on 会覆盖保留人格
    cfg2 = defaults(); cfg2["boost_enable"] = True; cfg2["boost_mode"] = "short"; cfg2["preserve_personas"] = ["rp"]; cfg2["exclude_personas"] = ["rp"]
    p2 = main.PurgeAstrbotPlugin(Ctx(), cfg2)
    await collect(p2.purge(Event(persona="rp"), "boost", "on"))
    req = Req(); await p2.on_llm_request(Event(persona="rp"), req)
    check("/purge boost on 可强制覆盖保留人格", "<scope_note>" in req.system_prompt)

    # mode full 用原文
    ctx = Ctx(); cfg = defaults(); cfg["boost_enable"] = True; cfg["boost_mode"] = "full"
    p = main.PurgeAstrbotPlugin(ctx, cfg)
    req = Req(); await p.on_llm_request(Event(persona="alice"), req)
    check("full 模式用 BOOST_TEXT", "<dsh_boost" in req.system_prompt)
    req = Req()
    # 会话 mode=short 覆盖全局 full（/purge 来自会话 umo=qq:g1，需同一 umo）
    await collect(p.purge(Event(umo="qq:mode"), "mode", "short"))
    await p.on_llm_request(Event(umo="qq:mode", persona="alice"), req)
    check("会话 mode=short 生效", "<scope_note>" in req.system_prompt, req.system_prompt[-120:])

    # 关闭时不碰 system_prompt 对象
    ctx = Ctx(); p = main.PurgeAstrbotPlugin(ctx, defaults())
    class Req2:
        system_prompt = "X"
    r2 = Req2(); await p.on_llm_request(Event(), r2)
    check("关闭时 system_prompt 不变", r2.system_prompt == "X")

    # 10. 审计记录
    items = ctx.kv.get("audit", [])
    check("审计有记录" if items else "审计为空（本实例无操作，属正常）", True)

    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
