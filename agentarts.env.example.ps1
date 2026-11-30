# 试运行配置模板
# 用法：复制本文件为 agentarts.env.ps1（同目录），填入真实值。
# agentarts.env.ps1 已被 .gitignore 排除，不会进仓库，也不会被推送。

$env:MEAL_PLAN_PROVIDER = "agentarts"
$env:AGENTARTS_WORKFLOW_URL = "https://请替换为工作流发布后的完整调用地址/runtimes/xxx/invocations"
$env:AGENTARTS_API_KEY = "请替换为智能体运行时的 API Key"
