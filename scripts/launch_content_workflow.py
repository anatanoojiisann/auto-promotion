"""Launch the local content service with the existing AP operator credential."""

import os
import subprocess
from pathlib import Path

from auto_promotion.config import database_path, load_environment


def main():
    project = Path(__file__).resolve().parents[1]
    workflow = project.parent / "content-workflow-go"
    binary = workflow / "bin" / "workflow.exe"
    if not binary.is_file():
        raise SystemExit("内容工作台尚未构建，请查看 docs/content-workflow-integration.md。")
    os.chdir(project)
    load_environment(project / ".env")
    token = os.getenv("AP_API_TOKEN")
    if not token:
        key = database_path().parent / "operator.key"
        if not key.is_file():
            raise SystemExit("请先启动 Auto Promotion 工作台，等待本机访问密钥创建。")
        token = key.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit("本机工作台访问密钥为空。")
    env = os.environ.copy()
    env["WF_AP_TOKEN"] = token
    env["WF_AP_URL"] = "http://127.0.0.1:8791"
    log_dir = workflow / "data" / "local"
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / "service.log").open("ab") as log:
        subprocess.Popen(
            [str(binary), "serve", "-data", "data/local", "-addr", "127.0.0.1:8788"],
            cwd=workflow,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    print("内容工作台已启动。")


if __name__ == "__main__":
    main()
