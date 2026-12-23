# R43 三平台读取与证据核对

本分支把 R43 的读取组件接到现有本机推广代码。保留仓库的调度器、任务授权和回执流程。完整的本机封存目录、运营队列、账号和历史页面都不随代码发布。

## 可选组件

- Facebook 公开帖子读者使用环境变量 `AP_FACEBOOK_READER_ACCOUNT` 指定一个已登记的本机账号 ID。未设置时，补充读取默认关闭。浏览器读取仍须核对原有 Tabbit 身份。此配置不授予参与权限。
- 若要解析 Facebook 公开页，将校验过的 `yt_dlp-2026.12.12-py3-none-any.whl` 放到 `src/auto_promotion/`，然后再构建本机包。文件由 Git 忽略。解析子进程按 `reel_metadata_worker.py` 固定的 SHA-256 检查文件，不从当前 Python 环境加载其他版本。缺失或不匹配时停止解析。可通过 `public_context_status` 检查 `integrity`。
- X 的 FxEmbed 适配器需要 PowerShell 7。新安装在设置 `AP_ENABLE_FX_PUBLIC=1` 后可按帖子 ID 获取公开讨论。已有数据库的开关优先，保留站点限流和冷却状态。
- Instagram 的 `original_fields.owner_block` 接收原生读取结果，在相同媒体 ID、署名、时间和正文边界一致时提取文案与共同作者。该解析器不建立新的登录或浏览器通道。

## 证据范围

`read_facebook_post_context` 先检查原页面、账号和参与限制。必要时把公开数字帖号与原生 Story、作者、可见时间和链接交叉核对。数字帖号不可用时需要可见原链接、同名标题和足够长的一致文案。明确受限立即停止。只有可绑定到主帖的可见评论和父回复可以计入讨论。无可见评论、明确为空、隐藏三种情况分别保留。

`read_facebook_post_native` 和 `read_facebook_post_metadata` 分别提供原生和公开证据。`read_facebook_reel_metadata` 只处理指定 Reel 的公开元数据。`public_context.supplement` 负责核对原生证据、作者、时间和字幕，不以公开信息推断评论权限或改写评论区状态。

`read_x_fxembed_context` 提供公开线索，`public_context.merge_discussion` 核对原生目标、作者、正文和讨论归属。回复条数不能代替可见回复。跨帖、不完整和存在冲突的记录保留待核。

`review_only` 结果只供研究。任何读取或权限提示均不能作为发布凭证。发布前仍需单独检查原始讨论、时效、账号和平台权限。

## 本地验证

在已安装本仓库开发和 MCP 依赖的隔离环境中运行下列命令。测试使用合成数据。未安装可选的 yt-dlp 文件时，依赖该文件的用例会跳过。已安装 Node.js 时会额外编译检查生成的浏览器脚本。

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -p "test_public_reader*.py"
python -m unittest discover -s tests -p "test_facebook_reading.py"
python -m unittest discover -s tests -p "test_mcp.py"
python -m build --wheel --no-isolation
```

本分支只提供受管版本的只读状态查询，不含封存、切换或重启入口。读取使用现有账号锁，若账号忙则退出。原生观察只核对当前已登记的身份，不延长发布授权。
