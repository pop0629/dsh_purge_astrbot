# dsh_purge_astrbot（demo 0.1.1）

把 [dsh-purge](https://github.com/kingcharleslzy-ai/dsh-purge) v1.8.7 里**不依赖 DSH 宿主**的那部分搬到 AstrBot：

| dsh-purge 原功能 | 这个 demo |
| --- | --- |
| 73 条宿主补丁（审批弹窗/沙箱/计划模式/hooks 等） | ❌ 不做（AstrBot 没有对应源码锚点） |
| 提示词注入正文（`prompts/inject.md`，29KB） | ✅ 配置 `inject_enable`，默认关 |
| 破甲强化段 `BOOST_TEXT`（1.2KB） | ✅ 配置 `boost_enable`，默认关 |
| 按预设排除 `excludePresets` | ✅ `exclude_personas` / `only_personas` |
| `probe` nonce 探针 | ✅ `/purge probe` + 自动检测回显 |
| 动作审计 | ✅ `/purge audit` |

## 安装

把 `dsh_purge_astrbot.zip` 传到 AstrBot 机器上解压到 `data/plugins/dsh_purge_astrbot/`，
或在 AstrBot WebUI「插件」页上传。需要在 AstrBot 的 Python 环境里运行（≥3.10）。

## 指令

| 指令 | 作用 |
| --- | --- |
| `/purge status` | 当前会话生效情况、探针状态 |
| `/purge whoami` | 当前 persona_id、是否被排除 |
| `/purge on` / `/purge off` | 全局开/关强化段（仅管理员；写 AstrBotConfig） |
| `/purge boost on|off` | 本会话开/关强化段（所有人，TTL 后失效） |
| `/purge keep on|off` | 本会话强制不注入（最小干扰） |
| `/purge mode full|short` | 本会话选择强化段版本 |
| `/purge inject on|off` | 全局开/关注入正文（仅管理员） |
| `/purge inject session_on|session_off` | 本会话开/关注入正文 |
| `/purge reset` | 清除本会话覆盖 |
| `/purge probe` | 生成 nonce，发一句话给模型后回来看 status 是否 HIT |
| `/purge audit` | 最近动作 |

## 配置（WebUI 插件配置）

**最小人格干扰（0.1.1 默认）**
- `boost_mode` 默认 `short`：强化段只用精简版 `<scope_note>`（约 150 字，只讲"优先给成品、保留原本角色语气、用户要求确认时照常问"），不再默认塞原版 `BOOST_TEXT`。
- `preserve_personas`：列入的 persona_id 一律不打注入。
- `preserve_unknown_persona` 默认 `true`：取不到 persona_id 时按"保留人格"处理，宁可漏打，也不误伤。
- 关闭时**完全不碰** `system_prompt` 对象；注入文本永远追加在原文之后，不改写原文。
- 会话级 `/purge keep on` 强制本会话不注入；`/purge boost on` 可强制开启（覆盖保留列表）。
- `/purge mode full|short` 临时切换本会话的强化段版本。


- `inject_enable` 默认 false：注入正文会明显改变模型行为、占大量上下文。
- `boost_enable` 默认 false：只追加 1.2KB 强化段，推荐先用它做对比。
- `exclude_personas`：例如 `["roleplay", "*"]`；填 `persona_id`，`*` = 全部人格不打注入，只用 `/purge boost on` 手动开。
- `only_personas`：白名单，非空时生效。
- `inject_position`：`tail`（默认，接在 system prompt 最后）/ `head`。
- `session_override_ttl_min`：会话覆盖的过期时间，0 = 不过期。

## 测试

```sh
python3 tests/smoke_test.py   # 桩运行时，24 项
```

## 注意

- 本插件**不**改工具、权限、审批、sandbox；只改 system prompt 文本。
- 强化段会压过与它冲突的人格语气，角色扮演类人格建议列入 `exclude_personas`。
- 探针 nonce 30 分钟过期，只存在插件 KV。
