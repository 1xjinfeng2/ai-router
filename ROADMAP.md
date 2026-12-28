# ROADMAP · ai-router 优化方向（9 家 AI 交叉评审汇总）

> 评审方式：将项目现状简报发给全部已配置模型，各自独立输出「优化点 + 下一步方向」表，再人工汇总。
> 参与模型：ark-deepseek / ark-glm / ark-kimi / doubao / th-code / th-deepseek / th-flash / th-kimi / th-minimax（9 份有效评审）。
> 未参评：deepseek（余额 0，402）、hunyuan 与 th-glm（多次尝试正文为空——这本身就是待修复问题的现场证据）。

## 一、各模型核心观点速览

| 模型 | 最优先建议 | 独有洞见 |
|---|---|---|
| ark-deepseek | 隐私库/usage.db 安全治理，先清理后加密 | 增加失败与质量报表，定位故障 provider |
| ark-glm | 失败重试+降级；隐私库加密（口令派生密钥，可选依赖优雅降级） | 失败数据反哺路由：usage.db 做滑动窗口健康度，judge 选型自动降权；测试首要守 PII 往返一致性 |
| ark-kimi | 敏感数据最小留存 + TTL 清理，密钥外置保持核心零依赖 | 重试/降级/裁判调用全部纳入 usage 计费，防止"修可靠性反而涨成本" |
| doubao | 字段级加密 + 过期清理；指数退避重试 | 流式场景需适配"占位符流式还原"逻辑；打分投票复用裁判模块替代单一汇总 |
| th-code | 加密+TTL；主备模型队列重试 | 推理模型按模型标识自动调整 max_tokens 与超时 |
| th-deepseek | 加密+合规；重试+错误分类降级 | Web UI 待可靠性稳定后再做，复用现有脚本 |
| th-flash | 重试+超时+备用链；空正文自动扩容重试 | 先覆盖 judge/privacy/usage 关键路径再接 CI |
| th-kimi | 数据保护、故障降级、测试先行 | 空正文只允许有限次提额重试，并统计追加费用 |
| th-minimax | 可靠性、隐私治理、回归保障优先于交互扩展 | 流式先在单模型层打通，隐私中转汇总链路后接 |

## 二、交叉共识（按票数与优先级排序）

| # | 方向 | 高优先票 | 中/低票 | 结论 |
|---|---|---|---|---|
| 1 | **失败重试 + 跨模型自动降级** | 9/9 | 0 | 全票高优先。本次评审自身就撞上了：11 路并发触发限流超时、ark-kimi 服务端 500、deepseek 402、hunyuan/th-glm 空正文——没有降级链导致 5/12 路直接报废 |
| 2 | **隐私库与 usage.db 安全治理（TTL 过期清理 + 加密）** | 9/9 | 0 | 全票高优先。共识路径：先做最小留存/TTL/定期清理（成本低），再评估加密（多模型提醒与零依赖原则冲突，建议口令派生密钥 + 可选依赖优雅降级） |
| 3 | **单元测试 + CI（GitHub Actions）** | 4 | 5 | 全部至少"中"。首要覆盖：脱敏↔还原往返一致性、路由、重试降级、打包密钥扫描 |
| 4 | **推理模型 max_tokens 自适应** | 3 | 4 | 共识方案：按模型建档维护 token 下限；空正文时**有限次**提额重试一次，仍失败再降级，重试费用记入 usage |
| 5 | **流式输出（SSE）** | 0 | 9 | 一致"中"，且多模型给出相同顺序：先在 call_model 单模型层打通，隐私中转的并发汇总/还原链路后接；doubao 提醒占位符流式还原的特殊处理 |
| 6 | **多模型打分投票选优** | 0 | 8 | 一致"中"，做成可选模式（默认仍汇总以控成本），复用 judge 做评分器，展示理由与新增费用 |
| 7 | **用量观测反哺路由** | 0 | 3 | 在 usage.db 补延迟/错误类型/降级路径/缓存命中字段，验证指标稳定后再让 judge 参考健康度降权 |
| 8 | **Web UI** | 0 | 0（均"低/暂缓"） | 9/9 一致后置；确有需求时先做只读费用报表页，勿动核心链路 |

## 三、执行路线图

### Phase 1 · 可靠性与安全（已完成 ✅）
1. ✅ `call_model.py` 统一重试层：错误分类（429/5xx 退避重试，401/402/403/404 立即降级）、`FALLBACK_CHAINS` 按供应商交叉备用链、`call_text()` 一次性返回降级路径
2. ✅ 推理模型 token 档案：`REASONING_FLOOR`（th-deepseek/th-kimi/hunyuan 等 4096 起），空正文自动翻倍重试一次（上限 8192），仍空则进入降级
3. ✅ 隐私库/usage.db 生命周期：`AI_ROUTER_VAULT_TTL_DAYS`（默认 7 天，脱敏时自动清扫）、`AI_ROUTER_USAGE_TTL_DAYS`、`--expire N`、`privacy.py --status`
4. ✅ 可选加密：`cryptography` + `AI_ROUTER_VAULT_PASSPHRASE` → PBKDF2(200k)+Fernet，`enc:v1:` 前缀，`--encrypt/--decrypt`；无依赖时优雅降级并明确提示

### Phase 2 · 质量保障（已完成 ✅）
5. ✅ 单测：`tests/` 231 项标准库 unittest，覆盖脱敏↔还原（含跨 chunk 流式还原）、TTL、加密往返、错误分类、退避重试、跨模型降级、token 扩容、缓存键敏感性、计量聚合、健康度、投票加权融合、服务端 SSE 流式、打包排除与密钥扫描
6. ✅ GitHub Actions CI：Python 3.10 / 3.13 双版本（runner 固定 `ubuntu-24.04`），编译 + 单测 + `package.py --check-only` + 脱敏冒烟

### Phase 3 · 体验增强（已完成 ✅）
7. ✅ 流式输出：`call_model.py --stream`（OpenAI/Anthropic 双 SSE 分支）、`relay.py --stream`（`--no-organize` 时逐路流式；有汇总时各路缓冲后由 `stream_organize` 实时流式输出汇总稿，失败自动回落缓冲汇总）；`privacy.StreamRestorer` 处理跨 chunk 占位符
8. ✅ 打分投票：`relay.py --vote`（仅 ≥2 路时启用，裁判模型按 1-10 打分并返回最优，评分表打到 stderr，裁判调用计费入 usage）；`--vote-blend` 按归一化权重把评分回灌 organizer 提示词做加权融合，organizer 失败或 `--no-organize` 时回落到确定性的加权拼接（`[provider · 分数/10 · 占比%]`）
9. ✅ 观测量化与反哺：usage 新增 `latency_ms/error/fallback_from` 字段、`--health` 成功率报表、`judge.health_adjusted()` 把成功率 <60% 且调用 ≥3 次的供应商降权

### Phase 4 · 自动化（已完成 ✅）
10. ✅ 自我更新：`scripts/update.py --check/--apply`，版本比对（git / HTTPS 降级）、脏工作区拦截（退出码 3）、快进拉取、拉后跑全量测试、失败 `git reset --hard` 回滚（退出码 4）、`--zip` 顺便重打包
11. ✅ 每周自动迭代：定时任务在无人值守下按「挑一个 ROADMAP 开放项 → 改代码 + 补测试 → 全绿才提交推送 → 写记录」循环，红则不留痕

12. ✅ HTTP 服务：`scripts/server.py` 提供 `/ask` `/route` `/health` `/providers` `/usage`，bearer 鉴权（非回环无 token 拒绝启动）、按 IP 限流、体积上限、提示词不入日志；客户端设 `AI_ROUTER_SERVER` 即改为远端调用
13. ✅ 自建模型服务：`--provider custom` 接 vLLM / Ollama / one-api 网关，端点与模型由环境变量给定，`AI_ROUTER_CUSTOM_ROUTES` 控制它接哪些任务（默认仅 `cheap`），失败降级 `th-flash → doubao`；部署手册见 `references/deploy.md`
14. ✅ 加密引导：首次真正落库 PII 时在 stderr 打一行可照抄的开启命令（未装 `cryptography` 时先提示安装），随后在库旁写 `<vault>.enc-hint` 标记不再重复；`--guide` 随时重看，`AI_ROUTER_NO_TIPS=1` 静音。刻意不做 TTY 判断——主要调用方是 agent，捕获到的 stderr 正是把这行送到人眼前的方式
15. ✅ 服务端 SSE 流式：`POST /ask` 支持 `"stream": true`，返回 `meta / delta / done / error` 事件；首字前失败仍走降级链或回落 JSON 502/503，首字后中断发 `error` 事件并保留已输出片段；`images` 与 `stream` 互斥（400）；流式调用按 0 token + 真实延迟计量

### 仍开放（按价值排序）
- [ ] HTTP 服务的异步任务队列（当前 /ask 同步占用连接，流式已可用但不可恢复）
- [ ] Ollama 本地模型接入（评审未提及，待以上稳定后评估）
- [ ] Web UI（9/9 一致后置）

## 四、自动迭代记录

格式：`YYYY-MM-DD | 提交 | 改了什么 | 测试数 | 未做`

- 2026-11-05 | 92f50bb | 新增自我更新（版本比对/脏工作区拦截/测试门+回滚），CI 矩阵 3.9/3.12 → 3.10/3.13 | 94 | 加密引导、投票加权、汇总流式
- 2026-11-05 | 8390076 | 新增 HTTP 服务（server.py，鉴权/限流/体积上限）与自建模型 provider `custom`；ask.py 支持远端模式 | 114 | 服务端 SSE 流式、异步任务
- 2026-11-09 | e1ad00e | 首次落库 PII 时一次性打印加密引导（`encryption_hint`/`maybe_hint_encryption`＋`--guide`，`AI_ROUTER_NO_TIPS=1` 静音，vault 旁 `.enc-hint` 标记；刻意不做 TTY 判断，让 agent 捕获的 stderr 能把提示带到人眼前），`.enc-hint` 同步排除出 git 与打包，版本 1.6.2→1.6.3；顺手把 `.workbuddy/`（agent 本地记忆）也排除出 git 与 zip，避免下次 `git add -A` 把内部笔记推上公开仓库 | 138 | 投票加权融合、汇总链路流式、服务端 SSE/异步、Ollama 接入
- 2026-11-09 | (本轮) | **全员评审后的交付闭环**：把线上从 1.6.2/12 线路追平到本地 1.6.3/16 线路（补入智谱/硅基流动/OpenRouter 三个 Key）；修复被静默还原的 OpenRouter 默认模型 `openrouter/free`→`recursive/flint-v1.0:free` 并加回归测试；新增 `health_check.py`（config_hash + 期望值漂移检测）、`/health` 输出 `config_ok`/`drift[]`、`update.py --smoke-url`（部署后冒烟+失败回滚，退出码 5）、`server_deploy.py`（备份→解包→重启→冒烟→自动回滚）。14 家 AI 评审一致认为项目已从「还缺什么」进入「做完了但没交出去」，本轮停止新增功能 | 165 | 动态 :free 发现、限流冷却、空正文治理、密钥与传输安全收口
- 2026-11-09 | (本轮) | **免费线路自愈闭环**：新增 `free_lines.py` —①OpenRouter 运行时拉 `/models` 筛 `:free`+`pricing.prompt==0`，24h 缓存 + last-good 快照 + 静态种子三级兜底，硬编码 ID 不再静默腐化；②`429`/智谱 `1302`/`1305` 归为软失败，打 60–300s 抖动冷却并立即换线路，普通重试加 jitter；③空正文识别 `reasoning_content`、有限提额后仍空则记失败降级。顺带修了 `ask._record()` **不传 error** 的隐藏 bug——此前失败全被记成成功，`usage.health()`/`health_adjusted()` 健康度长期失真，现在失败能真正反哺路由（13/14 票方向）。真实验证：动态发现拿到 5 个可用 `:free`、冷却使 `glm-flash` 排到候选末尾、失败以 1 调用/0 成功入库 | 192 | 密钥与传输安全收口（EnvironmentFile 600 / bearer 轮换 / bind 可配置）
- 2026-11-09 | (本轮) | **生产安全收口**：日志取证确认 7 天内 1022 次 401 全为扫描器（`.env`/`.git/config` 探测）、无真实公网调用方 → 监听收敛 `0.0.0.0:80`→`127.0.0.1:80`，远程走 SSH 隧道；密钥升格 systemd `EnvironmentFile`(0600) 并轮换 bearer；修复 `usage.db` readonly（**WAL 需在目录建 `-wal`/`-shm`，而 app 目录 root:root 0755 不可写**）——建独立 `data/`(0750) 并用 `AI_ROUTER_*_DB` 指过去；`server_deploy.py` 发布/回滚时自动同步 `AI_ROUTER_EXPECT_VERSION`，避免静态期望值在新版本上线后误报漂移把好发布回滚掉 | 196 | Web UI、投票加权融合（全员一致后置）
- 2026-11-09 | (本轮) | **交付后复核抓到两处真实缺陷**：①`mistral` 默认模型写的是 `mistral-large-latest`，但 Mistral 免费 Key 对它返回 403「not available in your subscription tier」，直接违反「只用免费模型」→ 改为 `open-mistral-nemo`；新增 `call_model.FREE_PLAN_MODELS`，把 Groq / Mistral / NVIDIA 三条**尚无 Key**线路的默认值钉在 2026-11-09 核验过的免费档白名单里，并加测试防止再次腐化（Groq 的 `llama-3.3-70b-versatile` 已于 8 月退出免费档）。同时修掉 `SKILL.md` 里仍写着失效别名 `openrouter/free` 的文档漂移。②线上以服务账号跑 `usage.py --health` 报 `unable to open database file`，根因是**独立 CLI 不加载 `.env`**，读不到 `AI_ROUTER_USAGE_DB` 而回落到 root 属主目录 → 系统性排查全部 scripts，给 `usage.py` / `privacy.py` 在模块级 `DB_PATH` 计算**之前**补 `load_env_file()`，并把 `judge.py` 的加载从 `main()` 提到模块顶层（否则 `CUSTOM_ROUTES` 同样读不到）。新增 `test_env_bootstrap.py`：临时目录复刻生产布局、子进程真实跑 CLI，回归锁死。另核实 GitHub Actions 最近 5 次 CI 全部 `success`，销掉「gh 未装查不到 CI」遗留项 | 201 | 三条免费线路仍缺 Key（Groq / Mistral / NVIDIA），需用户本人注册
- 2026-11-17 | (本轮) | **交付后复核第二轮·计量完整性与超时治理**：①坐实并修复单元测试污染真实 `usage.db` —— `test_ask.py` 的 `ask.answer()` 经 `_record()` 把 mock 结果当真实调用写入生产计量库，累计 28 条幽灵 `openai/gpt-5.1`（tokens/latency 全 0 却计为成功），既违反「默认不用付费模型」的表象又污染健康度与成本报表；给相关测试类统一 patch `_record`，新增 `MeteringIsolationTests` 用临时 DB 断言 answer() 只写 `usage.DB_PATH`，全量测试前后真实库行数不再变化；清理已污染的 28 条（备份 `usage.db.bak-20261117`）。②修复无总预算的长请求 —— 实测一次调用 234 秒（重试/退避/空正文扩容/多跳降级各自独立计时复合而成），新增 `call_model.TOTAL_TIMEOUT_DEFAULT=150` + `AI_ROUTER_TOTAL_TIMEOUT`，`call_text()` 以 `time.monotonic()` 截止按剩余预算收缩每次网络 `timeout`，耗尽即停止降级并如实报错，设 0 关闭；新增 `TotalTimeoutBudgetTests` 3 项。版本 1.6.8→1.6.9。③上线后线上跑测试暴露 `test_health_check.CLITests` 脆弱性——systemd `EnvironmentFile` 注入 `AI_ROUTER_EXPECT_VERSION=1.6.9`，而 `health_check.evaluate()` 在 `env=None` 时读真实环境，覆盖了测试 CLI 传入的 1.6.3 期望而误判 drift；给 `CLITests`/`SmokeGateTests` 加 `_CleanExpectEnvTests.setUp` 清理 `AI_ROUTER_EXPECT_*`，模拟线上环境跑全量仍全绿（测试与部署环境解耦） | 205 | 三条免费线路仍缺 Key（Groq / Mistral / NVIDIA），需用户本人注册
- 2026-12-15 | f17aecd | **流式接入汇总链路**：`relay.py --stream` 不再强制 `--no-organize`。无汇总时保持逐路流式；有汇总时各路仍缓冲（汇总需要完整文本），新增 `stream_organize()` 把 organizer 合并输出按 chunk 实时打印，经 `StreamRestorer` 分段还原跨 chunk 占位符（`--no-restore` 保持占位符原样），流开始前失败/空正文自动回落到原缓冲 `organize()`，输出中断则保留已打印片段不重复输出；流式汇总以 0 token + 延迟/错误计入 usage。抽出 `_organize_prompt()` 复用提示词构造，新增 `tests/test_relay.py` 7 项（含 CLI 端到端 mock）。版本 1.6.9→1.6.10；三处文档测试数 138（严重过期）→ 212 | 212 | 投票加权融合、服务端 SSE/异步、Ollama 接入、三条免费线路仍缺 Key
- 2026-12-21 | 0bd52bb | **投票加权融合**：`relay.py` 新增 `--vote-blend`（隐含 `--vote`）。裁判 1–10 分归一化为权重（`vote_weights`：缺分按最低实得分兜底、越界截断 0–10、并列保持 fan-out 顺序）；有 organizer 时把分数/权重写进 `_organize_prompt` 提示词并引导「高分主体、低分补充」，这样无需新增协议即可让高分回答主导融合；`--no-organize` 或 organizer 失败时回落到确定性的 `weighted_blend`（按权重排序、丢弃零权重、标注 `[provider · 分数/10 · 占比%]`），不额外花钱；stderr 打印各路权重，organizer 调用照常计量。新增 12 项测试（权重/截断/兜底/拼接/CLI 端到端/回落）。版本 1.6.10→1.6.11，三处文档测试数 212→224 | 224 | 服务端 SSE/异步、Ollama 接入、三条免费线路仍缺 Key
- 2026-12-28 | accde4a | **HTTP 服务 SSE 流式**：`POST /ask` 支持 `"stream": true`，返回 `text/event-stream`（`meta` 路由信息 → `delta` 文本块 → `done` 延迟；中途上游故障发 `error` 事件并保留已输出片段）。响应头推迟到拿到首块正文才发——首字前失败照常沿 `FALLBACK_CHAINS` 换备用模型，全部失败仍返回普通 JSON 502/503；`stream` 与 `images` 互斥（400）；SSE 无 token 用量，按 0 token + 真实延迟/错误记入 usage。顺带修掉偶发（Windows 约 1/10）测试失败的真因：POST 在鉴权/限流/404 提前拒绝时未读请求体，带未读数据关 socket 触发 TCP RST 冲掉 401 响应——新增 `_discard_body()` 在拒绝前排空有界请求体，超大请求置 `close_connection`，并补回归测试。新增 7 项测试（SSE 正常流/首块前降级/全失败 JSON 502/中途 error/拒图/无提供商 503/大请求体 401）。版本 1.6.11→1.6.12，三处文档测试数 224→231 | 231 | 服务端异步任务队列、Ollama 接入、三条免费线路仍缺 Key
