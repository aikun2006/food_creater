# 料理劫案现场 · AI 侦探会诊

照片在本机预览，食材由人填写并确认。默认用本地规则生成做饭计划，云端模式由 AgentArts 上的五角色工作流完成会诊。

参加第十一届华为 ICT 大赛中国创新赛赛题二，可从 [初赛提交与演示](docs/初赛提交与演示.md) 查看官方模板、填表草稿和云端录制流程。

## 本机运行（Windows）

本项目实测 Python 3.13.9、Node.js 24.15.0 和 pnpm 11.7.0。在 PowerShell 中进入项目根目录。首次安装 pnpm 时可以运行 `npm.cmd install --global pnpm@11.7.0`。

```powershell
python.exe -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
pnpm.cmd --dir frontend install --frozen-lockfile
pnpm.cmd --dir frontend run build
$env:MEAL_PLAN_PROVIDER = "demo"
.\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

打开 [本地 Demo](http://127.0.0.1:8765/)，点「用示例试试」，核对食材、生成做饭计划并勾选步骤。案例存在后端进程内，重启后可重新开案。

开发前端时可以另开终端运行 `pnpm.cmd --dir frontend run dev`，打开 Vite 输出的地址。接口默认代理到本机 8765 端口。

## 试运行（一条命令）

两个脚本覆盖两种模式，首次运行会自动构建前端：

```powershell
# 本地演示模式（不需要云端账号，立刻可演示）
powershell -ExecutionPolicy Bypass -File scripts\run-demo.ps1

# 云端会诊模式（真实五角色工作流）
# 首次配置时复制模板。启动前填好调用地址与 API Key。
if (-not (Test-Path agentarts.env.ps1)) {
    Copy-Item agentarts.env.example.ps1 agentarts.env.ps1
}
powershell -ExecutionPolicy Bypass -File scripts\run-agentarts.ps1
```

联调云端前可先直连自检（不打开网页，直接打印工作流返回的结构）：

```powershell
. .\agentarts.env.ps1
.\.venv\Scripts\python.exe scripts\smoke_test.py
```

## 验证与资料

```powershell
.\\.venv\\Scripts\\python.exe -m unittest discover -s tests -v
pnpm.cmd --dir frontend run build
```

- [AgentArts 升级包：角色提示词、知识库与开发方案](docs/agentarts-v2/README.md)
- [项目交接说明](项目交接.md)
- [AgentArts 主厨与管家工作流](参赛资料/AgentArts/主厨与管家工作流.md)
- [参赛资料索引](参赛资料/索引.md)
- [Flash 安装说明](tools/flash-executor/安装说明.md)
