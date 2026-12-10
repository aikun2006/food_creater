# 回归结果

[`scripts/regress.py`](../../../scripts/regress.py) 从 FastAPI 的开案与确认接口运行五个固定案例，包含真实 AgentArts 调用和保存情况待核对时的本地分支。每次运行生成 `regress-YYYYMMDD-HHMMSS.json`。报告保存业务状态、用料编号、排除原因、角色覆盖和确认接口用时。以实际部署信息填写版本选项，便于复核。

```powershell
. .\agentarts.env.ps1
.\.venv\Scripts\python.exe scripts\regress.py --workflow-version '发布版本' --model '模型版本' --knowledge-version '知识库版本'
```

角色覆盖根据工作流返回的五个角色名核对。工作流节点执行和知识库检索的证据可从对应运行记录核对。回归案例使用固定清单，结果用于验证本项目的行为契约与记录耗时。识别准确率、真人完成率等指标使用独立标注与实测数据。
