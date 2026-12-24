# 打分计划（plan.json）规范

AI 阅读教师评分标准并审阅作答后，生成计划 JSON 交给 `scripts/ktp_grade.py` 执行。脚本不做主观评分，只做确定性校验与精确写入。

## 顶层结构

| 字段 | 必填 | 说明 |
|---|---|---|
| `activity.type` | 是 | `interact`（互动答题）/ `testpaper`（测试或考试）/ `homework`（个人作业等）/ `group_homework`（小组作业） |
| `activity.id` | 是 | 活动主键：`stepid` / `testpaperid` / `homeworkid` |
| `activity.courseid` | 条件 | 测试/考试必填；互动可省（接口自动补齐）；作业/小组作业可省——脚本会扫描教师课程自动定位活动，找不到就拒绝打分（浏览器控制台版 `browser_console.js` 必须提供） |
| `options` | 否 | 见下表 |
| `students` | 个人类必填 | 学生条目数组（小组作业请用 `groups`，不可混用） |
| `groups` | 小组必填 | 小组条目数组 |

## `options`（所有项可选）

| 键 | 默认 | 说明 |
|---|---|---|
| `collect_before` | `false` | 互动/测试专用：打分前先强制全班收卷（`--collect` 等价）。**会生成空白已交卷，需教师明确同意** |
| `blank_score` | 不启用 | 互动/测试专用：设为 0~满分之间的数值（常用 `0`），所有计分题均未作答（无文字/图片/附件作答）的**纯空白卷**自动按该分值给分，其余参与者按各自 `score`/`percent` 给分；dry-run 会报告匹配到的空白卷人数 |
| `only_ungraded` | `false` | 跳过服务端当前已批的学生/小组（`--only-ungraded` 等价） |
| `allow_unsubmitted_zero` | `true` | 允许给未交学生打 `0` 分（未交状态保持 `--` 不变） |
| `allow_unsubmitted_nonzero` | `false` | 允许给未交学生打非 0 分（防呆默认关闭） |
| `allow_decimal` | `false` | 作业分数允许小数；默认四舍五入为整数 |
| `skip_missing` | `false` | 计划中有学生找不到时跳过并记 warning；默认报错整批拒绝执行 |
| `manual_types` | 互动 `["4","9"]`；测试 `["4","5","7","9"]` | 互动/测试参与目标分配的手动题型集合（如不想改系统判分的填空题，测试可设为 `["4","7","9"]`）。只能包含主观题题型，填入客观题或不计分题会被拒绝 |

## 学生条目（`students[]`）

匹配字段（可写在条目顶层或放在 `"match": {...}` 内）：
- `stno`：学号（推荐）；`uid`：平台内部用户 ID；`name`：姓名（**遇重名报错**，须改用 `stno`/`uid`）。

个人作业条目：`score`（数字，0~满分）+ 可选 `comment`（字符串，教师评语，写入 `tcomment`）。计划不写 `comment` 时，改分后脚本自动写回该生原 `tcomment` 防止被清空。

互动/测试条目（三种给分方式任选其一）：
1. `"score": 卷面目标总分`（0~可给分上限，按各手动题满分上限分配整数分，精确命中目标总和）；
2. `"percent": 百分制数值`（0~100，如 `95` 表示卷面满分的约 95%，折算后按上法分配）；
3. `"questions": {"<题目ID>": 分数, ...}`（显式按题给分，只给列出的题打分，其余不动）。

> **`score` / `percent` 是「卷面目标总分」，不是「内容评价」**：脚本会在全部手动题之间分摊这个总分（已作答题权重 5，未作答题权重 1），只保证命中总分，不判断内容好坏。目标接近满分时，没作答的题也会分到高分。按内容给分请用 `questions` 逐题给分，或给一个已经反映内容水平的总分。

> **边界与拦截**：
> - `score` 超过可给分上限（全部计分题满分之和与平台满分取较小者，两者不一致时超出任一个都写不进去）→ 整批报错（不做静默截断）；`percent` 必须在 0~100。
> - 目标总分低于客观题已得固定分时无法达成，脚本会截断并在 dry-run 警告（`clamped: true`）。
> - `questions` 不能给客观题（互动 `1/2/3`；测试 `1/2/3/6`）或不计分题打分，会被拒绝。
> - `questions` 只覆盖部分手动题、而该生原本未批时，平台不会把他标为已批：dry-run 会警告，执行后该生记 `state_note`（逐题分数本身仍核对通过），退出码为 4。
> - 互动/测试没有教师文字评语栏，`comment` 会被忽略并提示一次。

## 小组条目（`groups[]`）

| 键 | 说明 |
|---|---|
| `groupid` / `match.groupid` 或 `group_name` / `match.group_name` | 小组 ID 或组名（须唯一匹配一个小组） |
| `score` | 可选：全组统一总分（先对所有成员打该分） |
| `member_scores` | 可选：`{"学号或uid": 分数}` 对指定成员单独给分（在全组分之后执行，实现个别差异分） |
| `comment` | 可选：组级评语（整组共享一条 `tcomment`）。没给 `comment` 但动了分数时，脚本自动把原组评语写回（防止打分接口清空评语） |

## 多份计划合并

大班分批审阅时可生成多个 plan 文件，执行时连续传 `--plan p1.json --plan p2.json` 合并。`activity` 必须一致，同一学生不可重复出现在多份计划里（防止分数覆盖冲突）。

## 完整示例

### 个人作业
```json
{
  "activity": { "type": "homework", "id": "MDAwMDAwMDAwMLxxxxxx", "courseid": "MDAwMDAwMDAwMLyyyyyy" },
  "options": { "only_ungraded": false },
  "students": [
    { "stno": "2024000001", "score": 93, "comment": "选题清晰、论证完整；参考文献著录格式需统一。" },
    { "stno": "2024000002", "score": 85, "comment": "按时完成基本内容，论述深度与篇幅偏浅，超时提交已酌情扣分。" },
    { "stno": "2024000003", "score": 0, "comment": "未在规定时间内提交作业。" }
  ]
}
```

### 互动答题（满分 40，授权强制收卷；参与者给约 95%、纯空白未参与卷给 0）
```json
{
  "activity": { "type": "interact", "id": "<stepid>", "courseid": "<courseid>" },
  "options": { "collect_before": true, "blank_score": 0 },
  "students": [
    { "stno": "2024000001", "percent": 95 },
    { "stno": "2024000002", "percent": 95 }
  ]
}
```
提示：开启 `collect_before` 前先用 `ktp_list.py` 查看 `nosubmitCount` 估算未交人数；dry-run 输出中的 `blank_score_policy.matched_all_blank_students` 可用于核对空白卷人数是否符合预期。若教师选择不强制收卷，未交学生不在可批列表中，计划里应只列已交学生或配合 `skip_missing: true`。

### 测试 / 考试（满分 100）
```json
{
  "activity": { "type": "testpaper", "id": "<testpaperid>", "courseid": "<courseid>" },
  "students": [
    { "stno": "2024000001", "questions": { "<简答题id>": 18, "<文件题id>": 26 } },
    { "stno": "2024000002", "score": 90 }
  ]
}
```

### 小组作业
```json
{
  "activity": { "type": "group_homework", "id": "<homeworkid>", "courseid": "<courseid>" },
  "groups": [
    { "groupid": "<小组ID>", "score": 90, "member_scores": { "2024000002": 84 }, "comment": "小组展示逻辑清晰、分工合理。" }
  ]
}
```

## 执行与退出码

`ktp_grade.py --plan plan.json [--execute] [--report result.json]`：
- 不加 `--execute` 为 dry-run：只做预检与预览，不发送任何写请求。
- 退出码：`0` 成功；`2` 致命错误或安全拦截（未发布/发布状态不明/满分未知等）；`3` 预检未通过（未写入任何分数；若计划要求收卷且已通过收卷前预检，则收卷已执行，报告会写明）；`4` 已执行但有未达预期项（写入核对失败、范围外被改动、或有学生未被平台标为已批；看 `--report` 里的 `results` 与 `summary`）。
- 执行后报告里 `ok: true` 才算写入全部核对通过；`summary.untouched_changed_count` 必须是 `0`；有学生未被平台标为已批时 `all_graded` 为 `false`（退出码 4）。
- 强制收卷（`collect_before`）排在收卷前预检之后：名单匹配不上、有重复、分数粗范围越界或 `blank_score` 越界时，脚本不收卷、也不打分（退出码 3）。
