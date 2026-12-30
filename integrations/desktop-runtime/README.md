# AuraX 桌面操作指南

[从 main 安装依赖和验收](../../README.md) · [发给 AI 的说明](../../docs/AI_START.md) · [运营参考](../../docs/aurax-field-guide.md) · [交付组件](../desktop-delivery/README.md)

当前桌面版本为 `desktop-r73-portable-v1`。审核 CLI 和 MCP 配套使用。只接手代码时，完成根目录的 `verify.py --all` 和已有环境检查即可。该测试使用临时目录、模拟身份及浏览器返回值，不会打开真实网页、登记实际账号或启动发送服务。

## R73 的适用范围

此版本包含桌面执行、回执、调度和只读统计组件。安装后仍保持全局停发，已有账号和任务不会自动切换。仓库沿用原有的找帖入口和读号范围。设备上的目标模式、搜索授权、临时时段和定时任务均不随代码迁移。

新任务显式指定 `aurax_r73=true`、讨论根键 `aurax_r73_root` 和来源票据 `search_round_ticket`。每次交给一个账号一条已审内容，按账号保留 20–70 分钟间隔，单账号目标为 8 条。无需先备齐 8 条。旧任务保留原绑定、哈希和回执。完成数按证据统计，预演容量只表示上限。

| 场景 | 行为 |
| --- | --- |
| X 提交或 Meta 评论 | 先保存原尝试及可见证据。点击、回复链接或页面可见都不能单独证明平台确认。详情页读取遇到 403 时保留读取异常 |
| `r73_reconcile_once` | 对原条目在空闲时核对一次。发送临近或进行中时延后，不消耗核对机会。核对无结论转人工，保留原目标去重，不重发 |
| `r73_mark_manual` | 只在用户明确核对后，用原条目、尝试标识和核对依据登记。人工确认单列，平台原状态保留 |
| `get_task` | 符合条件的历史任务提供 `r73_history_check`。对其他讨论是否阻塞仍由执行时的身份、风控、历史和去重检查决定 |
| `r73_retime` | 先预览已启动任务，获准后再传入相同预览摘要。只能收窄原许可范围，保留静默期、原账号等待时间和冻结清单 |
| Meta 扩展 | 仅在授权登记新执行器时可选 `prepare_desktop_executor(r73=true)`。对应版本为 `1.3.12`，旧版扩展不能领取新 R73 工作。不会自动安装或替换已有绑定 |

[只读报表](../desktop-delivery/operator_src/r73_report.py)按账号和原计划区分未读、待审、证据不足、备选和已选。原任务的独立确认、人工核对和可见待核分别统计。报表函数不会创建或启动任务。

在仓库根目录运行 `python -B integrations/desktop-runtime/verify.py --all`。离线测试在临时安装中检查回执、历史阻塞、调度、扩展指纹、浏览器模拟和讨论去重。真实登录状态、扩展加载和平台提交结果需要在目标设备单独核实。

## 已有环境先检查

先查看客户端是否已有 `auto-promotion`。如果已接通，在该实例做下表的只读核验，不重复安装或添加同名服务器。记录实际版本和状态，不把其他设备上的成功记录当作本机能力。

| MCP 工具 | 核验内容 |
| --- | --- |
| `local_release_status` | `loaded_release` 与 `release.active` 应一致。`idle` 只说明版本未切换。保留 `runtime.source_fingerprint` 供本机核对 |
| `system_status` | 新环境应为 `global_stop=true`、`live_writes_enabled=false`。不得为了测试改开关 |
| `list_accounts`、`promotion_readiness` | 核实读号、发言账号、资源、限制及权限。账号为空时先做离线工作 |
| `list_account_pools`、`get_account_profile` | 核实号池、真实关系与人设版本。新增读号和已获回复权限的账号分开看 |
| `list_campaigns`、`get_campaign`、`list_tasks`、`get_task` | 回查原活动、任务、绑定及回执。`list_tasks` 给最近任务摘要，不能据此宣称已完成全历史去重 |
| `get_aurax_promotion_policy(platform="x")`、`daily_promotion_board` | 核实品牌规则和计划日。看板新稿估算只统计最近 24 小时内未绑定的已审核稿，较早稿件另看审核预览 |
| `promotion_discussion_bindings(keys=[...])` | 用 `x.com#帖子ID` 等讨论键核对实际任务绑定。换机未接入历史时，仅做研究并注明去重覆盖范围 |

`main` 的代码更新不会热替换本机服务。v2 给可核实的 X 原帖返回读号与本次读取标识，并兼容按秒记录的原帖时间。若使用 v1 或旧服务，先确认缺少的字段。在独立空目录安装新版验证，保留原库和原队列。不要把空库当作原设备的延续，不要让两套发送服务接管同一任务。没有做业务数据迁移时，继续在原服务核对历史任务。

## 安装和连接

仅在需要持久接入且没有兼容服务时安装。先完成[根目录安装和验收](../../README.md)。以下命令在仓库根目录执行。私有目录应在仓库外且为空，已有数据时另选路径。将终端和 MCP 客户端都指向同一个配置文件。

**macOS / Linux**

```sh
PY="$PWD/.venv-desktop/bin/python"
DATA="$HOME/.aurax-desktop-v2"
"$PY" -B integrations/desktop-runtime/install.py "$DATA"
export AP_DESKTOP_DELIVERY_CONFIG="$DATA/desktop.json"
"$PY" -B "$DATA/service/scripts/local_release_launcher.py" status
```

**Windows PowerShell**

```powershell
$PY = (Resolve-Path .\.venv-desktop\Scripts\python.exe).Path
$DATA = Join-Path $HOME '.aurax-desktop-v2'
& $PY -B integrations/desktop-runtime/install.py $DATA
$env:AP_DESKTOP_DELIVERY_CONFIG = Join-Path $DATA 'desktop.json'
& $PY -B (Join-Path $DATA 'service/scripts/local_release_launcher.py') status
```

`status` 返回本机已登记的服务版本，不检查浏览器或发送进程。安装器不占用 HTTP 端口。新终端中重新设置 `PY`、`DATA` 和配置环境变量，跳过 `install.py`。

| 私有目录内的路径 | 用途 |
| --- | --- |
| `desktop.json` | 服务路径、数据路径、角色、用户名及实例映射 |
| `service/scripts/local_release_launcher.py` | 桌面 MCP 启动器。使用 `mcp` 启动 stdio 连接 |
| `service/var/auto-promotion.db` | 本机账号、任务和实际回执 |
| `var/research/operations.sqlite3` | 计划、候选和审核决定。首次执行 `review.py init` 才建立 |
| `rounds/<计划日>/` | 计划日工作目录。交付工作流数据只留在该设备 |

### 客户端配置

支持 TOML 的客户端可参考下例。其他客户端使用相同的 `command`、`args` 和环境变量。用上面得到的 `PY` 和 `DATA` 实际绝对路径替换示例。Windows 使用 `.venv-desktop/Scripts/python.exe`，路径可写正斜线。不要把变量名写进不做变量展开的配置。

```toml
[mcp_servers.auto-promotion]
command = "/absolute/checkout/.venv-desktop/bin/python"
args = ["-B", "/absolute/private/service/scripts/local_release_launcher.py", "mcp"]

[mcp_servers.auto-promotion.env]
AP_DESKTOP_DELIVERY_CONFIG = "/absolute/private/desktop.json"
AUTO_PROMOTION_LIVE_WRITES = "0"
```

保存后重连 MCP，执行上方只读核验。只有终端环境变量不会自动更新已经打开的客户端。基础版 `auto-promotion-mcp` 和桌面启动器有不同的工具集。

## 账号与角色

优先复用已注册且状态允许的账号。用户明确要求登记新 X 账号时，调用 `connect_x_chrome_account(username=用户名, step="open_login")`。用户在专用 Chrome 窗口自行登录并关闭窗口，然后用相同用户名与 `step="register_reader"` 核实只读身份。只做研究时不要登记回复能力。出现验证码或身份不符时停在受阻步骤，保留浏览器沙箱和原会话，不读取密码或导出登录态。

用 `list_accounts` 返回的实际 ID 修改 `desktop.json` 中下列字段，**保留安装生成的 `data_root`、`service_root` 以及其他既有角色**。用户名小写且不带 @。下面是字段示意，不能整段覆盖配置或直接使用占位符。

```json
{
  "roles": {"x_reader_a": "<本机已登记的账号 ID>"},
  "x_handles": {"x_reader_a": "<对应的 X 用户名>"},
  "instances": {}
}
```

- `x_reader_a`、`x_reader_b` 是已登记的 Chrome 读号。`x_delegated` 是单独接入的 Edge 角色。只有配置匹配、已登录且允许使用的这些角色才可检查账号内 Grok。
- `x_brand`、`x_secondary` 仅用于 AuraX。官方账号 @AuraxAILab 仅绑定 `x_brand`。不同发言人与读号需要额外核实发言人本人的控件和许可。
- Facebook 的 `fb_primary` 填对应 Tabbit 实例，`fb_secondary` 的实例值为 `chrome`。Instagram 对应 `ig_primary`。映射不能替代本机浏览器登记与授权。Mac 提供 Chrome 默认应用路径。Edge、Tabbit、部分 Meta 连接和 PowerShell 辅助读取有 Windows 依赖。

重连后复查账号身份、资源、人设和限制。角色缺失时不要用虚构 ID、测试身份或其他人的会话代替。`roles` 为空时服务可运行，正式审核 CLI 会拒绝建计划。

## 按本次授权找帖

1. 先确认品牌、平台、账号和计划日。北京时间 23 点开始一个计划日。例如 12 月 27 日 11 点属于 12 月 26 日。用实际 `YYYY-MM-DD` 替换下方日期。新机不继承旧设备的查找次数、已发记录和未知回执，接续旧轮须先核对原记录。
2. 用户要求查找 X 时，先调用 `inspect_x_grok_entry(account_id=已登记读号ID)`。检查现有登录态、入口与空输入框。独立站不可达或没有 `XAI_API_KEY` 都不能替代该检查，也不要把订阅当作 API 凭证。区分入口可见、查询已提交、结果已取得、原帖可读及发布权限。
3. 只在没有当前计划且确需开展这轮审核时执行 `init`。已有计划用 `operate.py prepare` 查缺额。确认需要一次新查询且账号具备权限后，再单独执行 `reserve-grok`。预留会消耗本计划一次名额，不会向平台提交。不要为排查连接消耗名额。

下表中命令使用上文的 `PY`。macOS / Linux 在命令前加 `"$PY" -B`，PowerShell 加 `& $PY -B`。

| 目的 | 脚本和参数 |
| --- | --- |
| 首次建立 AuraX 计划 | `integrations/desktop-delivery/review.py init --round YYYY-MM-DD --roles x_reader_a` |
| 查看准备状态 | `integrations/desktop-delivery/operate.py prepare --round YYYY-MM-DD` |
| 预留一次授权的 Grok 查找 | `integrations/desktop-delivery/review.py reserve-grok --round YYYY-MM-DD --role x_reader_a` |

### 取得并核实结果

1. 使用 `x_grok_supplement(account_id=同一读号ID, ticket=返回的票据, mode="new", exclusions=已排除的公开帖链接列表)`。票据自预留起 600 秒内首次使用。仅续读原结果时用同一票据和 `mode="read"`。遇到结果不明先核原请求，禁止反复新建。整个计划所有账号合计最多 3 次，每次目标 100 条，报告实际返回数。
2. 合格目标仍不足且具备权限时，在原账号调用 `search_x_content`，查询值为 `__AUTO_PROMOTION_FOR_YOU__`。这是[本机阅读器](overlay/auto_promotion/x_reading.py)的专用入口，最多观察 7 页。记录实际覆盖，不启动旧的自动找帖批次。遇到限制或验证时停止受阻动作。
3. X 用 `read_x_public_post(account_id, post_id, source_author=原帖用户名)` 核实原文和可见回复。Facebook 用 `facebook_read(account_id, instance, target=原帖链接)`，Instagram 用 `instagram_read(account_id, target=作品链接)`。先看准确目标与主帖，再看相关子讨论。按[运营参考](../../docs/aurax-field-guide.md)评估受众、贡献与产品适配。

## 记录审核

使用 `integrations/desktop-delivery/review.py <操作> --round YYYY-MM-DD --file <私有JSON路径>`。所有输入都要带同一 `planning_date`。可参考[单账号离线示例](../desktop-delivery/tests/verify_review_setup.py)的字段结构，正式数据只取本机真实观察。

| 操作 | 输入与结果 |
| --- | --- |
| `intake` | `search_strategy="reach_v1"`、1 至 20 条 `candidates`，带来源、账号、品牌、目标链接、查找方向。评论保留父帖。返回 `held` 中的讨论键。按实际查找次数计数，分段导入不另计 |
| `observe` | `root` 和完整 `observation`。核对读号、目标、读取标识、原文、时间和可见讨论。目标是评论时保留独立的 `parent_read`。缺字段时待核，禁止补造。读取标识用于关联本机观察，不能代替平台发布回执 |
| `preview` | 用 `decision` 对象检查原文、时间、许可、去重、贡献和人设，不保存决定 |
| `decide` | 同一结构记录普通稿、推荐稿、待核或跳过。推荐另核产品证据与关系披露。用户只要求预览时不保存 |
| `close` | 不传 `--file`。明确结束已完成的研究计划时使用。保留历史和绑定，有待处理工作或回执时先核原任务 |

本机审核计划仅支持 AuraX。`operate.py prepare` 是本地预览。`prepare_task` 会冻结指定任务清单，两者副作用不同。仅查找或拟稿时交付证据、草稿和缺额，不建发送队列。真实执行按[任务与回执规则](../../AGENTS.md)和[交付流程](../desktop-delivery/README.md)处理。

## 常见问题

| 现象 | 下一步 |
| --- | --- |
| `No installed Python found` 或缺少模块 | 核对 Python 3.12 的实际路径。用同一虚拟环境的 `-m pip check` 检查依赖。下载超时先查软件包源和网络，不据此断定版本不存在 |
| 工具缺失或 `Transport closed` | 对照启动器路径、配置文件、加载版本与源码指纹，重连同一实例，先读原任务再继续。不要重放外部操作 |
| `Unknown or missing roles` 或 `GrokReaderScope` | 先核登记、用户名、账号 ID、读号角色与浏览器。保存正确配置后重连 |
| `GrokReservationRequired` 或 `GrokRequestAlreadyUsed` | 核计划日、当前选中的计划、账号和原票据。只续读原请求，不为绕过上限建新计划 |
| `Existing operations ledger required` | 核对两端是否共用同一私有目录。旧机器上先找原账本，新计划才执行 `init`。不要复制空表或覆盖已有库 |
| `Source does not match the release manifest` | 检查主分支完整性和本地修改。按 [sources.txt](sources.txt) 中的来源与 LF 换行核实 SHA-256，不能跳过校验 |
| 缺少可选 Facebook Reel 解析器 | 如需该能力，首次安装可用 `--wheel` 指定 `yt_dlp-2026.12.12-py3-none-any.whl`。安装器验证文件名与摘要。该文件不随仓库分发 |
