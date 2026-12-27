# AuraX 桌面工作流交接

## 给同事 AI 的工作说明

> 请先读当前分支的 `AGENTS.md` 和 `integrations/desktop-runtime/README.md`，用本机 `auto-promotion` MCP 核对版本、就绪状态、账号和 AuraX 规则。找 X 帖子时，先在获授权且已登录的 X 账号内用 `inspect_x_grok_entry` 检查 Grok。缺少 `XAI_API_KEY` 或独立站打不开，都不能据此判断账号内入口不可用。按本次授权范围查找，逐条核对原帖和可见讨论，跨账号去重，按真实人设拟稿。遇阻请报告具体工具、错误和还能完成的部分。只要求找帖或拟稿时，交付链接、依据和草稿就停。只有用户明确指定任务并要求启动，且账号、渠道和审核条件都满足时，才可执行。回执不明只核验原任务，不重发。

这套代码把桌面服务、审核账本和交付组件放在同一分支。新安装默认全局停发、关闭真实写入，无账号、无定时任务。安装不占用 HTTP 端口。全新安装不会迁移其他电脑的已发记录。跨设备首次接手前，先与原负责人核对已有任务、讨论绑定和未知回执，缺少历史时只做研究。MCP 通过标准输入输出连接，`idle` 只表示版本没有切换。登录、找帖、审核、启动和回执各有独立证据。

## 在同事电脑上检查环境

先检查已有的 `auto-promotion` 工具列表。能连到匹配的桌面服务时，保留已有工作目录和账号，核对下面的就绪条件。仅有仓库根目录的基础服务或旧分支启动器时，另选私有目录安装。不要覆盖原有运行时，不要把两套服务同时注册成同名 MCP。

以下命令在仓库根目录执行，使用 Python 3.12。建议固定同一个虚拟环境供安装、MCP 和审核工具使用。Windows 已做离线验收。macOS 提供 Chrome 默认应用路径，仍需在目标 Mac 验证。Edge、Tabbit、部分 Meta 连接和 PowerShell 辅助读取有 Windows 依赖。

**macOS**

```sh
python3.12 -m venv .venv-desktop
source .venv-desktop/bin/activate
export DATA="$HOME/.aurax-desktop"
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv-desktop
.\.venv-desktop\Scripts\Activate.ps1
$DATA = Join-Path $HOME '.aurax-desktop'
```

先做离线验收。第一行安装第三方依赖，需要可用的软件包源。其余验收命令均使用临时数据库，不登录账号，不发送消息。

```sh
python -m pip install -r integrations/desktop-runtime/requirements.txt
python -B integrations/desktop-runtime/verify.py
python -B integrations/desktop-delivery/operate.py test
python -B integrations/desktop-delivery/tests/verify_review_setup.py
python -B integrations/desktop-delivery/tests/verify_delivery_recovery.py
```

- `verify.py` 检查空环境和模拟只读账号两种情形，逐项调用本机接口，同时核对 `start_task` 的清单参数。登录身份由测试替身提供。
- `verify_review_setup.py` 用虚构线索走完审核流程，验证 Windows 虚拟环境的子进程身份和 Playwright 导入。恢复测试中的 `real_calls` 应全部为 0。
- 安装器校验 [sources.txt](sources.txt) 中每份来源文件的 SHA-256，按 LF 换行计算。共享代码来自根目录 `src`，桌面版本来自 `overlay`，仅把清单内代码装入新目录。清单不匹配时先核实代码版本，避免混用旧分支。Facebook 公共 Reel 元数据的可选解析器需另备 `yt_dlp-2026.12.12-py3-none-any.whl`，安装时可加 `--wheel` 和文件路径。安装器校验文件名及摘要。

## 首次安装和连接

仅首次在仓库外的空目录执行以下命令。工作台数据和审核账本分开保存，安装器拒绝覆盖已有数据。

```sh
python -B integrations/desktop-runtime/install.py "$DATA"
python -c "import sys; print(sys.executable)"
```

把打印出的 Python 绝对路径填入 MCP 客户端。将下例两个路径前缀换为私有目录，Windows 也可用正斜线。客户端环境和终端环境需分别设置。

```toml
[mcp_servers.auto-promotion]
command = "/absolute/path/to/.venv-desktop/bin/python"
args = ["-B", "/absolute/private/service/scripts/local_release_launcher.py", "mcp"]

[mcp_servers.auto-promotion.env]
AP_DESKTOP_DELIVERY_CONFIG = "/absolute/private/desktop.json"
AUTO_PROMOTION_LIVE_WRITES = "0"
```

终端在 macOS 用 `export AP_DESKTOP_DELIVERY_CONFIG="$DATA/desktop.json"`，PowerShell 用 `$env:AP_DESKTOP_DELIVERY_CONFIG = Join-Path $DATA 'desktop.json'`。重连 MCP 后依次核对以下结果。

| 检查 | 新安装应看到的结果 |
| --- | --- |
| `local_release_status` | `loaded_release` 与 `release.active` 都为 `desktop-r57-portable-v1`，阶段为 `idle` |
| `system_status` | `global_stop=true` 且 `live_writes_enabled=false` |
| `list_accounts`、`promotion_readiness` | 初次为空。已配置环境核对实际账号、受限状态、浏览器资源和可用动作 |
| `get_aurax_promotion_policy(platform="x")` | 读取当前品牌与平台规则。用 `list_tasks` 和 `get_task` 查询原任务 |
| `daily_promotion_board`、`promotion_discussion_bindings` | 检查计划和历史绑定。看板只将最近 24 小时的未绑定审核稿计入新稿估算。较早稿件需另看 `prepare` 的活跃证据 |

工具缺失时，记录服务名、启动器路径、分支、版本和具体报错。先处理配置或版本差异。遇到 `Transport closed` 先重连并核验版本，勿重放外部请求。

## 登记本机角色

优先复用已注册、身份和权限均匹配的账号。新机不会继承其他机器上的登录态。用户明确要求接入新 X 账号后，可调用 `connect_x_chrome_account(username=用户名, step="open_login")`。用户在独立 Chrome 窗口内自行登录并关闭该窗口，随后用同一用户名和 `step="register_reader"` 验证只读身份。不要读取密码、复制浏览器目录、关闭沙箱或将账号注册为回复账号。登录失效、出现验证或平台限制时保留现场，交给用户处理。

用 `list_accounts` 返回的本机账号 ID 填写安装生成的 `desktop.json`。保留原有两个绝对路径。只修改实际使用的角色，例如下面三个字段。占位符须替换，用户名小写且不带 @。

```json
{
  "roles": {"x_reader_a": "<本机已登记的账号 ID>"},
  "x_handles": {"x_reader_a": "<对应的 X 用户名>"},
  "instances": {}
}
```

保存后重连 MCP。Chrome 读号为 `x_reader_a`、`x_reader_b`。已单独接入的 Edge 角色为 `x_delegated`、`x_brand`、`x_secondary`，后两者仅用于 AuraX。官方号 @AuraxAILab 仅可绑定 `x_brand`。Facebook 的 `fb_primary` 要填对应 Tabbit 实例，`fb_secondary` 的实例值为 `chrome`。Instagram 对应 `ig_primary`。角色映射不能代替浏览器登记、身份验证或授权。私有配置、凭证、数据库、审核原文和本机授权记录均保留在各自设备上。

## X 找帖和审核

1. 确认用户本次要做的品牌、账号、范围和计划日。北京时间 23 点起算，例如 12 月 27 日 11 点仍属于 12 月 26 日的计划。用实际日期替换下方 `YYYY-MM-DD`。同一计划只初始化一次。
2. 找帖先检查已登录 X 账号的 `inspect_x_grok_entry(account_id=本机读号ID)`。检查结果只证明当时入口状态。入口可见、可提交查询、取得结果、原帖可读、具备发布权限应分别报告。Grok 独立站、API 凭证与 X 内入口分别检查，不把网页订阅当作 API 凭证。
3. 下列命令只在本地建立审核计划和预留一次查找名额。仅在用户已要求找帖、入口和使用权限均核实后预留。每计划跨账号最多 3 次，票据 600 秒内用于首次请求。只有后续 `x_grok_supplement` 的 `mode="new"` 向 Grok 提交查找。传同一账号、返回的 `ticket` 和已排除公开帖链接 `exclusions`。需要续查用同一票据的 `mode="read"`，回执不明确时先核原请求。不要启用旧定时搜索或另写网页脚本。

```sh
python -B integrations/desktop-delivery/review.py init --round YYYY-MM-DD --roles x_reader_a
python -B integrations/desktop-delivery/review.py reserve-grok --round YYYY-MM-DD --role x_reader_a
```

4. 每次目标 100 条，按实际返回数报告。合格目标不足时，在原账号有权限的情况下按项目规则从 For You 补查 5 至 7 页。原帖、目标评论、作者、各自发布时间和可见回复需逐一核实。每个讨论只选一个位置，跨账号和历史任务去重。评论里已有明确指向 AuraX 的内容时跳过。缺证据时保留待核。
5. [单账号离线示例](../desktop-delivery/tests/verify_review_setup.py)展示每步 JSON 的字段。仅使用本机真实观察填入正式账本，不把示例作为业务数据。各命令均为 `python -B integrations/desktop-delivery/review.py <操作> --round YYYY-MM-DD --file <私有JSON路径>`。

| 操作 | 输入与结果 |
| --- | --- |
| `intake` | `planning_date`、`search_strategy="reach_v1"` 和 1 至 20 条 `candidates`。每条保留来源、账号、品牌、目标链接和查找方向。评论保留父帖。导入后都待核 |
| `observe` | `planning_date`、`root` 和本机 MCP 原帖 `observation`。需匹配读号、链接、可见讨论和原文。搜索摘要不能代替原帖 |
| `preview` | `planning_date` 和逐条填写的 `decision` 对象。检查原文、时间、权限、去重、贡献和人设，不保存决定 |
| `decide` | 使用审核后的同一格式。可记录普通稿、推荐稿、待核或跳过。推荐另核产品依据与关系披露 |
| `close` | 不带 `--file`。仅结束已完成的研究计划，保留历史和绑定。若有待处理工作或回执，先核实原任务 |

用 `python -B integrations/desktop-delivery/operate.py prepare --round YYYY-MM-DD` 预览。只有查找或拟稿需求时到此停止。该入口支持 AuraX 公开帖审核，受限小组、缺少父帖或讨论不可见的内容不能直接通过。

## 号池、人设与活动参考

- AuraX 面向图片转视频和 AI 视频创作者。品牌号如实说明身份，个人号按真实关系和实测记录表达，不假装独立消费者。只描述已核实用途，不编造效果、价格或个人体验。需要且允许提供入口时使用 [AuraX 落地页](https://app.aurax.one/)。当前审核工具的互动稿禁止放链接。
- 受众包括关注原创角色与审美的观众、用宠物或旅行照片创作的普通用户、遇到工具问题的使用者和比较制作流程的创作者。优先美国、加拿大，其次澳大利亚、新西兰，地区未知单列。看相关性和具体贡献，不设最低播放量或粉丝数。
- 按[查找模板](overlay/auto_promotion/grok_discovery_prompt.txt)覆盖增长、兴趣、讨论、需求、探索五类。先讲作品细节或可操作的方法，再单独判断产品适配。普通交流不附品牌或链接。例如宠物照片可以建议固定镜头，只让耳朵轻轻动一下，便于观察表情是否改变。
- 发布需另行核验用户指定的任务、获授权渠道、账号、清单、静默期和去重状态。纽约或洛杉矶任一地在 01:00 至 09:00 前停发。具体流程见[交付组件](../desktop-delivery/README.md)。审核通过、模拟成功、能搜索都不代表已获发布许可。禁止向陌生人批量发送未经请求的推广回复。
