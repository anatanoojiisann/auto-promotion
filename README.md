# Auto Promotion

在本机管理社交账号、审核推广内容、追踪任务和核对发布回执。**AuraX 桌面流程已包含在 `main`**，可在没有真实账号的环境中完成安装验证、模拟审核与故障恢复。

[给接手 AI 的一段话](docs/AI_START.md) · [AI 执行规则](AGENTS.md) · [桌面接入](integrations/desktop-runtime/README.md) · [号池与活动参考](docs/aurax-field-guide.md)

## 先选入口

| 现在要做什么 | 从哪里开始 |
| --- | --- |
| 让新电脑或其他 AI 接手 AuraX | 先按下文离线验收，再核对已连接的本机 `auto-promotion` MCP |
| 配置产品介绍、账号定位、目标用户和推广内容 | [AuraX 业务参考](docs/aurax-field-guide.md) 和 [工作台号池与活动](docs/account-pools.md) |
| 在 X、Facebook 或 Instagram 找帖、复核和拟稿 | [桌面操作指南](integrations/desktop-runtime/README.md) 使用已登记、获授权的本机账号 |
| 预览已审核任务、查询执行状态或核验回执 | [桌面审核与交付](integrations/desktop-delivery/README.md) 使用原计划、原任务和绑定记录 |
| 使用基础 Web 工作台、API、统计或其他平台 | [工作台手册](docs/workbench.md)、[基础 MCP](docs/mcp.md)、[平台接入](docs/platforms.md) |
| 开发手机、云端或测试组件 | [手机任务](docs/PHONE_ROUNDS.md)、[云端执行池](docs/cloudflare-execution.md)、[开发测试](docs/testing.md) |

## 从 main 开始

首次获取项目，在空目录的上一级执行。已有干净的 `main` 可在原仓库执行 `git pull --ff-only origin main`。若有本地改动或正在使用其他分支，保留现场，另选空目录克隆。

```sh
git clone --branch main --single-branch https://github.com/anatanoojiisann/auto-promotion.git
cd auto-promotion
git status --short --branch
git log -1 --oneline
```

AI 先读 [AGENTS.md](AGENTS.md)。以下使用 Python 3.12 和全新的 `.venv-desktop`。用虚拟环境的解释器直接运行，无需激活脚本、安装基础工作台、准备账号或配置 xAI API 密钥。首次安装依赖需要可用的软件包源。已有专用环境时先核对版本与依赖，不覆盖其他项目的环境。

### macOS / Linux

```sh
python3.12 --version
python3.12 -m venv .venv-desktop
.venv-desktop/bin/python -m pip install -r integrations/desktop-runtime/requirements.txt
.venv-desktop/bin/python -m pip check
.venv-desktop/bin/python -B integrations/desktop-runtime/verify.py --all
```

### Windows PowerShell

```powershell
python --version
python -m venv .venv-desktop
.\.venv-desktop\Scripts\python.exe -m pip install -r integrations/desktop-runtime/requirements.txt
.\.venv-desktop\Scripts\python.exe -m pip check
.\.venv-desktop\Scripts\python.exe -B integrations/desktop-runtime/verify.py --all
```

若 Windows 的 `python` 指向其他版本，可用 `py -3.12 --version` 核实后执行 `py -3.12 -m venv .venv-desktop`。也可用系统已安装的 Python 3.12 绝对路径创建环境。命令报错先处理该步，避免用系统 Python 顶替后续的虚拟环境。

### 怎样判断接手成功

`verify.py --all` 在临时目录完成四组检查。最后输出 `Desktop offline checks passed. No live platform access tested.` 且退出码为 0 时，说明本机可以运行离线流程。

1. 校验源码清单，安装临时桌面服务，分别用空库和模拟只读账号请求 MCP。检查版本、停发、账号、号池、活动、任务、看板和 AuraX 规则。
2. 运行 DBOS 交付测试，验证时间窗、队列、清单和回执保护。
3. 建立模拟审核计划，验证候选去重、原帖证据、复核和草稿预览。
4. 模拟四种中断与恢复。每个场景应有 `real_calls=0`，回执不明保留 `unknown`。

**临时验收结束后不会留下运行中的服务。** 需要正式接入时，先复用已核实的桌面服务。新机按[安装和连接](integrations/desktop-runtime/README.md#安装和连接)把服务装在仓库外，绑定本机角色。Windows 已完成离线验证，Mac 的真实浏览器登录以及其他平台能力按目标设备实测。

## 实际工作边界

- 先检查本机 MCP 的 `local_release_status`、`system_status`、`promotion_readiness` 和 `list_accounts`。新安装默认停发，真实写入关闭。空号池或空活动属于新机状态，原设备的数据不会随代码迁移。
- X 找帖先检查获授权的已登录 X 账号内 Grok，单独报告入口、查询、读取原帖和发布资格。独立站状态及 API 密钥不能替代这项检查。
- 找帖或拟稿止于证据和草稿。用户明确要求启动指定任务后，仍须核对账号、授权渠道、清单、时效、静默期和历史绑定。回执不明只查原任务，不重发。
- 私有配置、会话、密钥和真实数据库留在本机。开发改动不会自动更新已安装服务。新旧版本不得并行接管同一批任务。

## 维护入口

基础服务位于 [src/auto_promotion](src/auto_promotion)，桌面安装器和独立源码位于 [desktop-runtime](integrations/desktop-runtime)，审核及交付组件位于 [desktop-delivery](integrations/desktop-delivery)。基础服务和桌面服务都能使用 MCP 名称 `auto-promotion`，以实际加载版本及工具清单辨别。

其他资料包括 [社媒互动效果](docs/engagement-effects.md)、[业务增长](docs/business-growth.md)、[任务工具](docs/task-tools.md)、[X 自有内容](docs/x-original-posts.md)、[Meta 浏览器](docs/meta-browser-integration.md)、[TikTok](docs/tiktok.md)、[Telegram](docs/prepared-telegram-replies.md)、[执行通道](docs/execution-channels.md)和[测试说明](docs/testing.md)。
