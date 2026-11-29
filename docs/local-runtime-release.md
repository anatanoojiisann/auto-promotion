# Auto Promotion 本机运行版本

本机发布版本使用工作台、MCP、浏览器执行器和持久化队列。任务唤醒可以安排草稿复核或续跑一条 X 搜索。AuraX 的纽约时间窗口、纽约和洛杉矶静默时段及候选优先级随应用打包。旧的手机任务记录可以查看，手机任务由独立项目处理。

## 隔离验证

安装项目的开发、浏览器和 MCP 依赖后，可以运行：

```powershell
python -m unittest discover -s tests -p test_aurax_local_round.py
python -m unittest discover -s tests -p test_local_wake.py
python -m unittest discover -s tests -p test_local_release_launcher.py
node --test tests/test_x_observer.mjs tests/test_facebook_executor_identity.cjs tests/test_facebook_executor_dialog.cjs
```

AuraX 轮次的模拟入口为 `python -m auto_promotion.aurax_round_simulation --help`。模拟使用独立数据库和合成账号。

## 本机版本目录

固定入口 `scripts/local_release_launcher.py` 从相邻的 `outputs/<release>` 目录加载封存版本。该目录需要 `launch.py`、`app/src/auto_promotion` 和 `browser-observer`。使用 `scripts/local_release_entrypoint.py` 作为 `launch.py`，从当前提交复制应用源码和浏览器观察器。账号配置、数据库和扩展安装状态由现有本机工作区提供。

对现有数据库执行 `python scripts/local_release_launcher.py preflight --release <release>` 可以核对源码指纹、数据库架构和 MCP 注册。生产版本通过现有封存、排空和切换流程加载。若部署提供独立内容服务或告警凭据，分别沿用工作区配置和 `AP_ALERT_ENV_FILE`。
