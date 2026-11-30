# 试运行配置模板
# 用法：复制本文件为 agentarts.env.ps1（同目录），填入真实值。
# agentarts.env.ps1 已被 .gitignore 排除，不会进仓库，也不会被推送。
#
# 重要：部署工作流时「入站身份认证」必须选 API Key。
#   - 默认是 IAM 认证，IAM 认证下用 API Key 调用一定 401；
#   - 该选项仅第一次部署时可选，选错需要复制工作流重新部署。

$env:MEAL_PLAN_PROVIDER = "agentarts"
$env:AGENTARTS_WORKFLOW_URL = "https://请替换为工作流发布后的完整调用地址/runtimes/xxx/invocations"
$env:AGENTARTS_API_KEY = "请替换为部署时配置的密钥值"

# 可选：部署时若自定义了鉴权 Header（默认 Authorization + Bearer 前缀）
# 示例：键名 X-Api-Key、值为原始密钥（无前缀）
# $env:AGENTARTS_AUTH_HEADER = "X-Api-Key"
# $env:AGENTARTS_AUTH_PREFIX = ""
