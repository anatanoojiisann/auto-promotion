# 基础工作台操作参考

本页说明仓库根目录的 CLI、Web、统计和配置。AuraX 桌面审核请用[桌面服务](../integrations/desktop-runtime/README.md)。两种入口有各自的数据目录和启动方式。

## 本机预览

在独立工作目录和全新虚拟环境中安装基础包。先确认没有指向业务数据库、账号或线上服务的环境设置。CLI 会读取当前目录的 .env 文件，请勿在真实工作目录直接播种演示数据。

```sh
python -m pip install -e '.[all]'
auto-promotion --help
auto-promotion --db var/demo/auto-promotion.db seed-simulation
auto-promotion --db var/demo/auto-promotion.db serve --no-worker --port 8780
```

使用浏览器打开 `http://127.0.0.1:8780`。如果端口已占用，在命令和地址中使用同一个空闲端口。`--no-worker` 关闭调度和报告进程。需要内置浏览器时另执行 `python -m playwright install chromium`。使用真实账号前查[平台接入](platforms.md)与[任务规则](../AGENTS.md)。模拟记录使用 `simulation://`，不能计入真实发布。

Windows 的 `install.ps1`、`start.cmd` 和 macOS/Linux 的 `start.sh` 面向基础工作台。启动脚本可能使用已有配置和后台调度。基础 MCP 配置见 [MCP 安装](mcp.md)。只想了解功能时保持全局停发。

## 配置

可复制 `.env.example` 为 `.env`。CLI 读取**当前工作目录**中的 `.env`，已有环境变量优先。不会执行 shell 展开。数据路径相对当前工作目录解析。

| 配置 | 默认值 / 用途 |
| --- | --- |
| `AP_DB` | `var/auto-promotion.db` |
| `AP_API_TOKEN` | 可选。缺省时自动生成 `var/operator.key` |
| `AUTO_PROMOTION_LIVE_WRITES` | `0`，关闭真实外发 |
| `AP_ACCOUNTS_DIR` | 数据库同级 `accounts/`。本机私密账号、会话、浏览器及回执 |
| `AP_<PLATFORM>_BACKEND` | `builtin`。只有明确设为 `legacy` 才调用旧工程 |
| `AUTO_PROMOTION_WORKSPACE` | 当前工作目录的父目录。仅用于旧工程兼容模式及历史索引 |
| `AP_<PLATFORM>_OWNER` | 缺省为空。接管后设为 `auto-promotion` |
| `AP_<PLATFORM>_PYTHON` | 仅旧工程兼容模式使用。默认按操作系统选择解释器路径 |

登录账号的本机标签与工作台登记保持一致。密钥、令牌和会话不随源码迁移。不要为了接入别的机器而更改通道所有权。

## 任务和执行

- 通过 Codex 的明确发送／互动指令，或客户端“开始发送”按钮启动任务。不再需要两阶段审批或确认短语。草稿、导入和预览不会自动发送。
- 启动时自动固定清单，绑定账号、目标、完整内容、媒体哈希、计划时间、顺序及限额。变更已固定清单需要新任务。
- 启动发送、入群及恢复任务前自动只读检查所有关联账号。显式启动会刷新正常账号的状态。人机验证、平台限制、登录失效、冷却或无法确认状态都会阻止启动，并在任务详情显示账号、原因及检查时间。处理后重新检查并启动。失败探测遵守短暂退避，冷却或停用期间不探测，不自动处理验证码。检查结果写入任务日志，失败不会冻结清单或新增发送尝试。
- 任务最小间隔跨账号生效。创建任务时可选择严格按清单顺序，或让各账号独立执行。后一方式仍保持同一账号内的顺序。执行方式属于任务范围，冻结后不可更改。
- 清单编辑器可在同平台健康账号间轮流分配，也可按已经通过资格筛选的目标匹配账号。分配后的完整账号、目标和时间仍在发送清单中展示。
- 每项只尝试一次。提交后断线或超过 300 秒的执行租约记为 `unknown`，不自动重发。核对未得到确证时继续保留未知状态。
- `scheduled` 表示 Telegram 已接受并核验排期，**不等于已经投递**。暂停或取消本地任务不会撤回平台已接受的排期。
- 账号、任务、用户、目标和全局限额共同生效。日额度按 UTC 自然日计算，页面显示北京时间。原生排期也预留投递日额度。普通任务超过计划时间 15 分钟后标记 `missed`。
- 真实写入需要本机登录、连接检查、执行配置和有效任务启动同时成立。停止、冷却与各级限额继续生效。
- 同一平台身份只能绑定一个真实账号记录。账号显示名和限额可编辑，但未结束任务正在使用的账号须先结束旧任务。连接进度在重启后保留，中断的登录需要重新连接。

执行诊断记录浏览器最后执行步骤、步骤开始时间、是否已开始提交，以及脱敏后的异常类型和项目内调用栈。调用栈只包含源码文件名、函数名和行号，不保存异常原文、页面正文、Cookie 或局部变量。发布回执会先持久保存。诊断更新不会覆盖它，未知结果仍不自动重发。API 中心将未知结果和错误类型单独显示，不再把后端正常返回的未知结果显示为调用成功。

发送进程每 10 秒写入独立心跳，超过 60 秒未更新显示“发送心跳超时”。正常退出保存原因和退出时间。任务中心分别显示任务状态和进程执行状态，数据库 `active` 不再作为进程在线的依据。后台服务和 `worker-once` 均接入监测。专用批次脚本使用父进程监督，可记录子进程被终止时的实际退出码。如果整个应用或电脑一起停止，恢复查看时只能确定心跳超时，不能据此编造操作系统终止原因。

## 功能索引

| 需求 | 入口 |
| --- | --- |
| 复用任务与导出审阅清单 | [任务工具](task-tools.md)。按新账号和日期生成独立草稿，不复用原任务的启动状态 |
| 号池、人设、共享内容和推广计划 | [号池与活动](account-pools.md) |
| 下载、付费和后续回复待办 | [业务增长](business-growth.md) |
| X 自有内容和发布依赖 | [原创发布](x-original-posts.md) |
| Telegram 精确回复、登录和云端执行 | [已准备的内容](prepared-telegram-replies.md)、[执行器](telegram-cloud-executor.md) |
| 旧版周期扫描和可选策略 | [高频互动](high-frequency-interactions.md)、[联合观察](joint-readonly-observer.md)、[按账号结束后扫描的示例](../examples/completion-cycle-policy.json)、[联合示例](../examples/aigram-aurax-joint.json)。历史定时任务保持原状态，默认不从桌面找帖入口启动 |
| 云端队列与持久化执行 | [执行池](cloudflare-execution.md)、[双通道](execution-channels.md)、[云端活动工作流](complete-cloud-workflow.md) |

## API

本机服务提供 `/docs`、`/openapi.json`、`GET /health`。业务入口包括 `/api/accounts`、`/api/tasks`、`/api/services`、`/api/calls` 和 `/api/audit`。API 使用 Bearer token，网页使用 HttpOnly 会话。保留回环监听和 Host、Origin 校验，不把本机服务直接暴露到公网。历史账号标签导入不会转移登录凭据、未完成任务或发布权限。

## 互动统计与报告

“互动统计”汇总全部真实账号和任务，模拟数据不进入真实效果统计。成功发布必须有已核验的外部引用。当日归属使用平台实际发布时间，缺失时间的已确认记录单独列出，不用计划时间或复核时间代替。已排期、未知、失败、取消各自保留状态。

收到回复总条数按回复发生时间统计。“有回复的互动”按原互动实际发布时间统计，仅计算他人直接回复。点赞和转发不进入回复率分母。尚未采集、分页尚未完成、采集失败或覆盖不到报告截止时间时，回复指标为 `null`（页面显示“不可统计”），另列已观察到的数量。

工作台报告调度独立于外发停止开关。每三小时（北京时间 00/03/06/09/12/15/18/21 点）保存区间和当日累计。每天 20:00 保存截至当时的当日累计，次日 00:00 保存前一天完整自然日。报告按类型和截止时间去重，数据库保存补跑进度。迟到核验和回复记录会修订原报告，保留版本号。长时间离线每轮补跑最多 31 天，后续轮次继续。电脑和服务需要保持运行，离线期间恢复后补跑。

Telegram 文本原生排期增加投递后只读核验。在计划时间附近查找唯一、内容相同且由本账号从排期发送的消息，再独立读取实际消息 ID。找不到、匹配不唯一、扫描截断时保留待核验状态。文件排期暂需更强的回执映射。已确认的 Telegram 消息按保存的游标分页读取群消息，仅保留直接回复的标识和时间，排除本账号回复，不保存回复正文。每个三小时、20:00 和午夜边界自动采集一次，遵守账号冷却。X、Reddit、Instagram、Discord 的回复采集尚未接入，页面明确显示缺少数据。

```sh
auto-promotion statistics --day 2026-10-12
auto-promotion statistics --all
auto-promotion report-once
auto-promotion collect-statistics
auto-promotion serve --reports-only
```

`report-once` 仅根据本地证据生成报告。`collect-statistics` 只读取 Telegram 实际投递和回复。`--reports-only` 启动工作台及报告调度、Telegram 只读采集，不运行外发调度。报告保存在本机工作台。这些命令不会创建或恢复 Codex 聊天通知任务。从项目父级工作目录启动时，默认使用 `auto-promotion/var/auto-promotion.db`，显式 `AP_DB` 或 `--db` 仍优先。

可用接口包括 `GET /api/statistics?day=YYYY-MM-DD`、`GET /api/statistics/reports`、`POST /api/statistics/run`、`POST /api/items/{item_id}/feedback`。MCP 提供只读 `interaction_statistics` 和 `statistical_reports`，与页面、命令行共用统计逻辑。

[观看、点赞与回复的定期快照](engagement-metrics.md)按已核验发布的互动，每三小时读取 X、Telegram 的可用指标，保存累计值、变化和历史。未接入的平台或缺失指标保持未知，私信不适用公开指标。
