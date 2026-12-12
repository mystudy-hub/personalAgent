"""Headless end-to-end workbench checks with a temporary project and a local model fixture."""

import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.api import create_app
from core.model_adapter import ModelReply
from core.memory_gateway import MemoryGateway
from core.task_manager import TaskManager
from tests.test_cloud_memory import FixtureCloud
from tests.test_workbench_constraints import CONFIG, ResearchSpy, _init_repo


def check_workbench(page, manager, pid, original, cloud):
    def button(text):
        return page.get_by_role("button", name=text, exact=True)

    button("记忆库 (0)").click()
    button("+ 新增记忆").click()
    page.locator("#memory-key-input").fill("lang")
    content = page.locator("#memory-content-input")
    content.fill("中文")
    button("保存").click()
    expect(page.get_by_text("当前为 v1。", exact=False)).to_be_visible()
    content.fill("中文")
    button("保存").click()
    expect(page.get_by_text("记忆未变化，已保留原版本。")).to_be_visible()
    memory = MemoryGateway(manager.database)
    first, = memory.search(include_archived=True)
    current = memory.update(first["id"], content="English")
    content.fill("已过期的修改")
    button("保存").click()
    expect(page.get_by_text("同键记忆已变化", exact=False)).to_be_visible()
    assert memory.search() == [current]
    page.get_by_label("关闭错误提示").click()
    button("搜索").click()
    expect(page.get_by_text("当前为 v2。", exact=False)).to_be_visible()
    page.locator(".cloud-memory > summary").click()
    button("启用手动同步").click()
    expect(button("对比云端")).to_be_visible()
    assert not cloud.calls
    button("对比云端").click()
    button("确认上传到云端").click()
    expect(page.get_by_text("已核对并关联本地 v2。")).to_be_visible()
    assert json.loads(next(iter(cloud.nodes.values())))["content"] == "English"
    cloud.edit(content="云端更新")
    button("查看云端目录").click()
    button("预览云端条目").click()
    expect(page.get_by_text("云端更新", exact=True)).to_be_visible()
    assert memory.search() == [current]
    button("确认导入本地").click()
    expect(page.get_by_text("已核对并关联本地 v3。")).to_be_visible()
    assert memory.search()[0]["content"] == "云端更新"
    button("开启自动备份").click()
    expect(button("切换手动同步")).to_be_visible()
    button("关闭云端同步").click()
    expect(button("启用手动同步")).to_be_visible()
    assert len(cloud.nodes) == 1
    plan_requests = []
    page.on("request", lambda req: plan_requests.append(req.url.split("/")[-1])
            if req.url.endswith(("/plans/generate", "/plans/preflight")) else None)
    button("任务与编排").click()
    button("+ 新建任务").click()
    goal = page.locator("#composer-goal")
    goal.fill("Rename helper")
    page.locator("#readonly-extras").fill("tests/")
    page.get_by_text("文件操作与联合验证 · 仅本次", exact=True).click()
    button("添加文件操作").click()
    page.get_by_label("操作类型").select_option("rename")
    page.get_by_label("文件相对路径").fill("src/calc.py")
    page.get_by_label("重命名目标").fill("src/maths.py")
    page.locator("#extra-tests").fill("python3 -B -m unittest -v")
    page.get_by_label("批准后复测交付提交").check()
    button("预检并确认范围").click()
    expect(page.get_by_text("批准后将对交付提交再次运行以上命令。")).to_be_visible()
    expect(button("确认派发")).to_be_disabled()
    page.get_by_text("已核对原路径", exact=False).click()
    expect(button("确认派发")).to_be_enabled()
    page.locator("#extra-tests").fill("")
    expect(button("预检并确认范围")).to_be_visible()
    button("取消").click()
    assert not manager.list_tasks(10) and manager.get_project_config(pid) == original

    button("+ 新建任务").click()
    text = "请只分析 src/calc.py，不要修改代码"
    goal.fill(text)
    button("智能分析任务").click()
    expect(button("刷新智能分析")).to_be_visible()
    page.locator("#readonly-extras").fill("tests/")
    limit = page.get_by_label("模型调用上限")
    limit.fill("2")
    button("保存草稿").click()
    limit.fill("3")
    goal.fill("修改")
    button("恢复草稿").click()
    expect(goal).to_have_value(text)
    expect(limit).to_have_value("2")
    button("预检并确认范围").click()
    expect(page.get_by_text("首次执行预计调用 1 次 · 任务上限 2 次", exact=False).first).to_be_visible()
    limit.fill("1")
    button("预检并确认范围").click()
    expect(page.get_by_text("首次执行预计调用 1 次 · 任务上限 1 次", exact=False).first).to_be_visible()
    assert plan_requests[-2:] == ["generate", "preflight"], plan_requests
    expect(page.get_by_text("可写 无（只读）", exact=True)).to_be_visible()
    assert not manager.list_tasks(10) and manager.get_project_config(pid) == original
    button("取消").click()
    button("+ 新建任务").click()
    button("恢复草稿").click()
    expect(limit).to_have_value("2")
    button("预检并确认范围").click()
    button("确认派发").click()
    expect(goal).not_to_be_visible()
    expect(page.get_by_text("调研结论", exact=True).first).to_be_visible(timeout=15000)
    task, = manager.list_tasks(10)
    assert task["status"] == "SUCCEEDED" and manager.get_project_config(pid) == original
    assert not manager.summary(task["id"])["deliveries"]
    page.get_by_role("tab", name="报告", exact=True).click()
    usage = page.get_by_role("region", name="任务模型用量")
    expect(usage).to_contain_text("模型调用 · 1 / 2 次")
    expect(usage).to_contain_text("输入 100 · 输出 10 · 估算 $0.00025")
    usage.get_by_text("按角色和引擎查看 Token 用量").click()
    expect(usage.get_by_text("host_model", exact=True)).to_be_visible()


def main():
    if not (ROOT / "frontend/dist/index.html").is_file():
        raise SystemExit("Run npm run build --prefix frontend first")
    with TemporaryDirectory(prefix="pa-browser-") as temp, socket.socket() as listener:
        repo = Path(temp, "repo")
        _init_repo(repo)
        manager = TaskManager(Path(temp, "pa.db"))
        manager.migrate()
        pid = manager.register_project("Sample", repo)["id"]
        original = manager.set_project_config(pid, **CONFIG, allowed_paths=["src/calc.py"])
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        spy = ResearchSpy()

        async def ask(instructions, message, **kwargs):
            if "identify the root cause" in instructions:
                reply = await ResearchSpy.ask(spy, instructions, message)
                return ModelReply(reply, {"input_tokens": 100, "output_tokens": 10})
            return "{}"

        spy.ask = ask
        token = secrets.token_hex()
        env = {k: v for k, v in os.environ.items() if not k.startswith("PA_")}
        env.update(PA_PORT=str(port), PA_WIN_TRUSTED_DIRECT="0", PA_DB_PATH=str(manager.database),
                   PA_MODEL_PRICES_USD=json.dumps({"host_model": {"input": 2, "output": 5}}),
                   PA_SESSION_TOKEN=token, PA_REVIEW_DIFF_ENDPOINTS=json.dumps({pid: spy.endpoint}),
                   PA_WSL_WORKER_DISTRO="fixture", PA_WSL_WORKER_USER="worker", PA_WSL_CLAUDE_ENABLED="1")
        cloud = FixtureCloud()
        with (patch.dict(os.environ, env, clear=True),
              patch("core.api.ResponsesModel.from_environment", return_value=spy),
              patch("core.api.AISoulKeeper.from_environment", return_value=cloud)):
            app = create_app()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                for _ in range(200):
                    if server.started or not thread.is_alive():
                        break
                    time.sleep(.05)
                if not server.started:
                    raise RuntimeError("Temporary workbench did not start")
                with sync_playwright() as api:
                    chrome = shutil.which("google-chrome") or shutil.which("chromium")
                    browser = api.chromium.launch(headless=True, executable_path=chrome)
                    page = browser.new_page(viewport={"width": 1360, "height": 930})
                    page.set_default_timeout(10000)
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.add_init_script(f"sessionStorage.setItem('pa_token','{token}')")
                    page.goto(f"http://127.0.0.1:{port}/")
                    check_workbench(page, manager, pid, original, cloud)
                    assert not errors, errors
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(10)
    print("PASS memory version conflict, cloud preview/push/pull/revoke, file operation confirmation, recheck, draft, cancellation, read-only dispatch, budget and usage report")


if __name__ == "__main__":
    main()
