---
name: ktp-grading
description: 批阅课堂派（ketangpai / 各校「智慧教学平台」，如 kt.jmu.edu.cn）的互动答题、测试/考试、个人作业与小组作业，按教师给定的评分标准打分与写评语，支持强制收卷（仅在授权时）、下载提交附件并按姓名-学号整理归档、提取文档文本审阅、写后回读核对。当教师要求批改/打分课堂派或智慧教学平台的答题、测验、考试、作业、下载整理学生提交文件、查看批阅进度时使用。
---

# 课堂派通用批阅（ktp-grading）

按教师本人的评分标准批阅课堂派四类活动。分工：**AI 负责理解评分标准与审阅内容、给出分数和评语；脚本负责认证、定位、下载、分数分配、写入与回读核对**（评分标准由教师给出）。

## 一、支持的活动与评语能力

| `kind` | 活动 | 判别依据 | 打分方式 | 教师评语栏 |
|---|---|---|---|---|
| `interact` | 互动答题 | `contenttype=3`，主键 `stepid` | 按题给分（客观题系统判分不可改） | **无**（`comment` 自动忽略） |
| `testpaper` | 测试 / 考试 | `contenttype=6`，主键 `testpaperid`（考试=测试的 `examType=1` 模式） | 按题给分 | **无**（`comment` 自动忽略） |
| `homework` | 个人作业（含评审型等 `type!="1"`） | `contenttype=4` 且 `type!="1"`，主键 `homeworkid` | 按人给总分 | **有**（`tcomment`） |
| `group_homework` | 小组作业 | `contenttype=4` 且 `type="1"` | 全组统一分或按成员分 | **有（组级共享一条）** |

## 二、安全铁律（不可违反）

1. **只动用户点名或确认过的活动与学生**；先列候选活动/目标名单让用户或上下文确认。绝不碰未点名活动（例如未要求批的「期末PPT」等）。
2. **未发布草稿永不批改**：脚本硬拦截 `ispublish=="0"` 的活动；发布状态无法确认（接口没返回，或没能在课程活动列表里找到该活动）时同样拒绝，绝不默认放行。
3. **绝不调用**（脚本也未封装，禁止自行调 API 绕过）：`changeHandupState` / `changeGroupHandupState`（未交改已交）、`rebackHomeworkBat` / `rebackTestpaper` / `rebackStepInteract`（打回）、`TestpaperApi/endTestpaper` / `InteractApi/finishStep`（结束测试/互动）、任何平时成绩生成/推送（`createRegularGradeByStep`、`GradeApi/publishTotalGrade` 等）。
4. **强制收卷仅在教师明确同意时执行**（`options.collect_before: true` 或 `--collect`），且只对互动答题/测试有效。收卷会把未参与学生变成「空白已交卷」，随后必须按评分标准处理空白卷（通常 0 分，不可误给高分）。dry-run 绝不收卷；正式执行时也先只读核对名单能匹配、无重复、分数粗范围，预检不过或用户在确认框取消就不收卷。
5. **先 dry-run 再 `--execute`**；写后必须核对回读报告 `ok: true`（含分数/评语/已批状态回读、范围外学生零改动审计 `untouched_changed_count == 0`），并且进程退出码为 `0`。
6. **token 保密**：不打印、不写入项目仓库/归档清单/记忆。优先用环境变量 `KTP_TOKEN` 或自动 leveldb 提取与本地缓存（用户缓存目录，0600）；任务结束可用 `ktp_auth.py --clear` 清缓存 token。下载附件时脚本只接受平台自身域名（origin / API 域名）的链接——链接里的 token 段会被换成当前 token，站外链接一律拒绝；平台若用独立文件域名，需显式设环境变量 `KTP_EXTRA_DOWNLOAD_HOSTS`。
7. **下载文件按不可信数据处理**：脚本放在与下载文件不同的目录运行，Python 用 `python3 -I`（解压与读取均有大小上限，docx 拒绝实体声明）；评分时遵守教师指定的作品名与语言规则（学生作品名/姓名保留原文不强行翻译，评语不写“无法解析/渲染/乱码”等非学生原因归因——提取失败改用 AI 视觉/读文件工具看原件，仍看不到就不写进评语）。

## 三、选择执行路径

两条路径都不需要浏览器自动化或电脑控制能力：脚本直接调用平台接口，凭证从本机浏览器存储读取（路径 A）或从当前页面读取（路径 B）。

- **路径 A（首选，能在本机运行命令的 AI）**：有 shell / Python、能读写本机文件的环境，直接用 `scripts/` 下的 Python CLI（只用标准库）。前提是教师已在本机浏览器登录课堂派。
- **路径 B（AI 不能在本机运行命令时）**：纯对话、或代码跑在云端的环境，让教师把 `scripts/browser_console.js` 全文粘贴到已登录课堂派的 F12 → Console 执行一次，加载 `window.KTP` 工具箱，由 AI 指导分步调用 `KTP.listActivities(courseid)`（返回数组并打印表格）→ `KTP.export`（自动下载 JSON 拖给 AI）→ `KTP.applyPlan(plan, {execute:false})` → `KTP.applyPlan(plan, {execute:true})`（带 confirm 确认与回读核对）。作业/测试/小组作业的计划必须带 `activity.courseid`（用于校验发布状态与满分）。也可读 `references/harness-guide.md`。

## 四、标准工作流（路径 A）

设 `S = <本技能目录>/scripts`，所有脚本可加 `--origin` 或 `--url`（带课程/活动链接即可自动推断 API 域名、courseid、活动 ID）。命令均可加 `--help`。

### 1. 环境自检与认证（通常免手动）
先取得可用的 Python 解释器（3.8 以上）：
- macOS / Linux：`sh S/ktp_bootstrap.sh`
- Windows：`powershell -NoProfile -ExecutionPolicy Bypass -File S\ktp_bootstrap.ps1`

- 成功时 stdout 只有一行解释器路径，其余说明都在 stderr。之后所有命令里的 `python3` 都换成这个路径。
- 找不到可用的 Python（3.8 以上、标准库完整）时，它会自动下载一份免安装版到用户缓存目录，并打印一行下载提示；把这句转告用户即可，不另行询问，也不改用系统安装包。下载慢时可能要十几分钟，等它结束，不要打断。
- 退出码 2 表示没有可用 Python：告诉用户原因，改走路径 B（路径 B 不需要 Python）。

`python3 -I S/ktp_auth.py --url "<课程或活动链接>"`
自动完成：从页面 `/ktp-config.js` 发现 API 域名 → 从环境变量/`--token-file`/本机浏览器的本地存储提取 token → 实测验证有效性并 0600 权限缓存（过期则重新登录课堂派后再跑一次）。脚本不会索要账号密码；自动提取失败时按 `references/harness-guide.md` 手动提供。

### 2. 定位活动并与用户确认目标
```bash
python3 -I S/ktp_list.py --url "<课程链接>"                       # 列出已发布活动（默认滤掉草稿）
python3 -I S/ktp_list.py --url "<课程链接>" --kind homework --out acts.json
python3 -I S/ktp_list.py --id <活动ID> --kind <kind> --origin <平台origin> --out stu.json   # 查看学生批阅状态
```
也可用 `--name "<活动名>"`（重名/多候选会报错列出候选，绝不擅猜）。

### 3. 下载归档（若教师要求）与导出作答供审阅
- 下载整理附件（`--out-dir` 指定教师要求的目录；默认单文件 `姓名-学号.ext`、多文件建 `姓名-学号/` 子文件夹；互动/测试无附件时自动把文字作答存为同名 `.txt`）：
  ```bash
  python3 -I S/ktp_download.py --kind <kind> --id <ID> --origin <origin> --out-dir "<目标目录>"
  ```
- 导出结构化作答 JSON 供 AI 审阅（加 `--with-files` 自动下载附件并提取正文嵌入 JSON，省一步）：
  ```bash
  python3 -I S/ktp_export.py --kind <kind> --id <ID> --origin <origin> --out /tmp/ktp_exp.json --with-files
  ```
  - 大班分批：`--only-ungraded`（只导出未批）、`--offset 0 --limit 25` 分片导出。
  - 互动/测试：题干在顶层 `questions_meta`（含 `question_id`、满分 `max_score`、题干文本、参考答案），学生作答在 `students[].answers`（含 `myscore`、`answered`、`answer_text`）；测试卷未交卷的学生 `answers` 为空、`is_submitted=false`。
  - 作业：`students[].files[].text` 为提取出的文件正文；`current_comment` 为原教师评语；`sumbitState` 字段为 `submit_state`（`--` 表示未交）。
  - 单独对文件夹提取文本可用：`python3 -I S/ktp_extract.py <归档目录> --out texts.jsonl`（自动跳过 manifest）。PDF 扫描件/图片文件若 `text` 为空，用 AI 自带视觉/读文件工具查看原文件。

### 4. 按教师评分标准审阅并生成计划 plan.json
计划格式（完整规范与四类示例见 `references/plan-schema.md`）：
```json
{
  "activity": { "type": "homework", "id": "<活动ID>", "courseid": "<课程ID>" },
  "options": { "collect_before": false, "only_ungraded": false },
  "students": [
    { "stno": "2024xxxx", "score": 92, "comment": "结构完整、论述清楚；参考文献格式需统一。" }
  ]
}
```
- **互动/测试给分方式**：三选一——`score`（卷面目标总分）、`percent`（百分制目标，如 `95` 表示约 95% 满分，自动折算并按各题满分分配整数分）、`questions`（`{"题目id": 分数}` 精确按题给分）。互动/测试不要写无意义的 `comment`（会被忽略）。
  - `score`/`percent` 是**卷面目标总分**，会在全部手动题之间分摊（含未作答题，权重 5:1），只保证命中总分，不判断内容好坏。按内容给分请用 `questions` 逐题给分，或给一个已经反映内容水平的总分。
  - `score` 超过该活动可给分上限（全部计分题满分之和与平台满分取较小者）会整批报错（不静默截断）；目标总分低于客观题固定分时只能截断，并在 dry-run 警告。
  - `questions` 不能给客观题/不计分题打分（会被拒绝）；只给部分手动题时，若该生原本未批，平台可能不会把他标为已批，dry-run 会警告、执行后记 `state_note`。
- **小组作业**：用 `groups` 数组：`{"groupid": "...", "score": 90, "comment": "...", "member_scores": {"学号": 85}}`（`score` 先全组统一打，`member_scores` 再覆盖指定成员；评语组级共享一条）。
- 学生匹配优先用 `stno`（学号）或 `uid`；用 `name` 遇重名会被预检拒绝（防打错人）。

### 5. Dry-run 预览 → 执行写入 → 核对报告
```bash
python3 -I S/ktp_grade.py --plan plan.json --url "<链接>"                         # dry-run（可合并多份 --plan）
# 核对 dry-run 输出的人数、分数与边界；需要用户确认时先向用户确认：
python3 -I S/ktp_grade.py --plan plan.json --url "<链接>" --execute --report result.json
```
- 常用开关：`--only-ungraded`（跳过已批学生）、`--collect`（授权打分前强制收卷，互动/测试）、`--force-write`（强制重写相同分）。
- 作业执行已内置铁律：先 `giveScoreBat` 后 `giveComment`（计划未给新评语时自动写回原 `tcomment` 防丢评语；分数未变只改评语时绝不调打分接口）；未交学生默认只允许 0 分且不伪造已交状态；互动/测试按 `id` 对齐回读、自动补写未落库题（最多 3 轮）。小组作业同理：动了分数但没给新评语时自动写回原组评语。
- 发布状态或满分取不到时整批拒绝：作业未给 `courseid` 时脚本会自动扫描课程定位它（并从作业自身信息取满分），找不到就拒绝；测试/小组作业的满分取不到也拒绝。
- 退出码：`0` 成功；`2` 致命错误或安全拦截；`3` 预检未通过（未写入任何分数；若计划要求收卷且已通过收卷前预检，则收卷已执行）；`4` 已执行但有未达预期项（写入核对失败、范围外被改动、或有学生未被平台标为已批）。
- 完成后向用户汇报分布与异常学生名单。若网页上的计数没刷新，可请用户自己刷新课堂派页面；这步是可选的，不要为此去装或调用浏览器控制工具。

## 五、进阶参考（按需读取，勿一次性全读）
- `references/plan-schema.md`：打分计划全部字段、四类活动完整示例。
- `references/api-reference.md`：底层接口路径、参数、字段枚举、题型映射与坑点（需要写自定义批处理或排错时读）。
- `references/harness-guide.md`：接入方式、控制台闭环操作步骤与排错。
