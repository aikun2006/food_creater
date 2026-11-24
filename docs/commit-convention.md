# 提交规范与协作规则

依据《开发方案》第 12 节整理，从首次提交起生效。三人共用一套，省得互相看不懂历史。

## 分支模型

| 分支 | 用途 | 规则 |
| --- | --- | --- |
| `main` | 提审分支，评委看到的就是它 | 永远能跑通最小路径；只从 `dev` 合入；谁弄挂谁修，修不好就回滚 |
| `dev` | 集成分支 | 每轮合流后从各 feature 分支合入 |
| `feat/<线>-<功能>` | 日常开发 | 例：`feat/orchestrator-agentarts-publish`、`feat/web-deploy` |
| `fix/<问题>` | 修 bug | 当天合 |

分支名里的"线"对应开发方案第 9 节的三条线：感知与数据（卢）、智能体与编排（刘）、界面与评测（柳）。

## 提交信息格式

```
类型(范围): 一句话说清做了什么
```

- **类型只用六个**：`feat` `fix` `docs` `refactor` `test` `chore`
- **范围**：`app` / `frontend` / `tests` / `tools` / `docs` / `参赛资料`
- **正文（可选）**：写清"改了什么 / 跑了哪几个案例 / 动了哪个契约"
- **禁止**："update"、"修改一下"、"final"——一周后自己都看不懂

示例：

```
feat(app): agentarts 适配器支持 outputs.result_json 包装
fix(frontend): SSE 重放时按事件标识去重，修复恢复案例时重复渲染
docs: 新增 AgentArts 发布操作清单
test: 补管家驳回路径的单测
chore: 建仓，纳入提交规范
```

## 每天的固定动作

| 时间 | 动作 | 谁 |
| --- | --- | --- |
| 09:30 | 站会 15 分钟：昨天 / 今天 / 卡点 | 三人 |
| 中午前 | 从 `dev` 拉一次，减少晚上的冲突 | 三人 |
| 18:30 | `git push origin <自己的分支>`，做没做完都推 | 三人 |

推分支不等于合分支。推了大家才看得到进度，第二天早上不用互相问。

## 合并与评审

1. 功能能跑 → 提 PR（`feat/xxx → dev`），描述写三行：改了什么 / 跑了哪几个案例 / 动了哪个契约
2. 找另一人 review，重点看两件事：有没有密钥、有没有改别人的目录
3. `Squash and merge`，删 feature 分支
4. 每轮合流通过后 `dev → main`，打 tag：`v0.1-r1`、`v0.2-r2`……

## 目录所有权：谁的地盘谁改

| 目录 | 归谁 | 其他人 |
| --- | --- | --- |
| `app/` | 刘彬彬（编排） | 只读、提 issue |
| `frontend/` `tests/` | 柳浩冉（界面与评测） | 只读、提 issue |
| `参赛资料/`（知识库、案例集） | 卢妙音（数据） | 只读、提 issue |
| `docs/` `.gitignore` 等公共文件 | 三人共同 | 改之前先说一声 |

跨目录改动必须先打招呼，不许直接改。

## 红线（提交前自查）

**绝对不能提交的东西**：

- `.env`、任何 API Key / Bearer 凭证（AgentArts、MaaS、Flash 的 `settings.json`）
- 华为云代金券、订单截图
- 家里冰箱照片原图（可能含人脸、门牌、小区名）
- 判例里写真实地址、真实人名的记录
- 大文件：视频素材、30 张冰箱照（放 OBS 或网盘，仓库只留缩略图 + README 链接）

提交前跑一遍密钥扫描：

```powershell
git log -p --all | findstr /i "api_key secret sk- bearer"
```

有命中说明泄过：**换 Key**，再清理历史（`git filter-repo`），别只删文件。

## 换行符与编码

- 仓库根加 `.gitattributes`：`* text=auto eol=lf`（避免 Windows CRLF 导致整文件变红）
- 所有 `open()` 显式 `encoding="utf-8"`；CSV 用 `utf-8-sig`
