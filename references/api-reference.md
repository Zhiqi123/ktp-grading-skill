# 课堂派底层接口参考（经前端 JS 源码与在线只读实测核对）

## 1. 域名与认证

- **前端地址 origin**：如 `https://kt.jmu.edu.cn`（校级私有部署）、`https://www.ketangpai.com`（官方 SaaS）。
- **API base URL 发现顺序**（`scripts/ktp_common.py: candidate_api_bases`；控制台版 `getApiBase` 同一规则）：
  1. `GET {origin}/ktp-config.js` 中 `window.__KTP_CONFIG__.url`（私有部署配置文件）；
  2. 若 origin 属于 `ketangpai.com` / `ketangpai.cn`：`https://openapiv5.ketangpai.com/`；
  3. 常见命名规则：`https://kt.xxx.edu.cn` → `https://ktopenapi.xxx.edu.cn/`（仅对域名成立，保留非标准端口；IP 地址部署不套用）；
  4. origin 本身（IP 部署、`ktopenapi` 域名时，API 与前端同源）。
- **请求方式**：一律 `POST {api_base}{path}`，Header：`Content-Type: application/json`、`token: <token>`、`Origin: <origin>`、`Referer: <origin>/`；JSON body 附带 `reqtimestamp: <毫秒时间戳>`。
- **成功判据**：响应体 `status == 1`（或 `code == 10000` 且 `status` 为 1/缺省）。前端响应拦截器默认只把 `data` 字段交给调用方（`allData:true` 才返回整包）。`code == 20003` 表示登录过期，需重新取 token。
- **token 来源**：页面 `localStorage` 中 `userInfo` JSON 的 `token` 字段（64 位 hex）；Cookie `token` 同步。自动提取脚本扫描 Chromium leveldb（含 UTF-16LE 编码）与 Firefox sqlite 并用 `UserApi/getUserInfo` 实测验证。
- **平台 `*Api` 包装路径大小写**：部分接口路径首字母大小写混用（如 `/FutureV2/CourseMeans/getCourseContent` 与 `Futurev2/CourseMeans/getAllEventList` 均在线路由可用；文档统一写实际验证通过的写法）。前缀 `/` 可有可无（后端等价处理）。

## 2. 课程与活动发现

- 学期列表：`CourseApi/semesterList {}` → `data.semester: [{semester:"2026-2027", term:"1"}]`。
- 按学期课程：`CourseApi/semesterCourseList {semester, term, page, limit}` → `data` 为数组（含 `id`=courseid、`coursename`、`role`）。
- 课程标签设置：`Futurev2/CourseTemplate/getSetting {courseid}` → `data.navigation: [{contenttype, title_cn}]`。
  - `contenttype`：`3`=互动答题，`4`=作业，`6`=测试/考试，`5`=话题，`7`=公告，`2,8`（数组 `["2","8"]`）=资料，`0`=目录，`25`=案例学习。
- **课程活动列表**：`FutureV2/CourseMeans/getCourseContent` body：
  `{courseid, contenttype: <3|4|6，或数组["2","8"]>, dirid: 0, lessonlink: [], sort: [], page: 1, limit: 200, desc: 3, courserole: 1, vtr_type: ""}`。
  - **注意**：`desc` 必须为 `3`（扁平标签列表）；`desc=2`/`dirid=0` 在目录标签下会返回章目录而非活动卡片。
  - 返回 `data.list`（另有 `data.total`：符合条件的总条数，可信，可用于分页判断）：
    - 互动：`id`（=stepid）、`title`、`ispublish`（`"1"`已发布 / `"0"`草稿）、`testpaperScore`（满分）、`markCount`/`nomarkCount`（已批/未批）、`submitCount`/`nosubmitCount`、`over`。
    - 作业：`id`（=homeworkid）、`title`、`type`（作业子类型：`"0"`个人、`"1"`小组、`"2"`评审型、`"3"`AI编程、`"4"`AI写作、`"5"`作答型）、`fullscore`、`endtime`、`isallowdelay`（是否允许补交）、`ispublish`。
    - 测试：`id`（=testpaperid）、`title`、`ispublish`、`endtime`。

## 3. 四类批阅接口对照表

### A. 个人作业 `homework`（含子类型 0/2/3/4/5；主键 `homeworkid`）
- 学生列表：`ReviewApi/getlistByhomework` `{homeworkid, pageSize: 200, currentPage: 1, search: "", sort: ""}` → `data.list`。
  - 字段：`id`(uid)、`username`、`stno`、`tag`、`mstatus`（`"1"`已交未批 / `"2"`已批 / `"3"`已打回）、`grade`（`"未批"`/`"未交"`/数值）、`sumbitState`（`按时交`/`超时交`/`--`，**判未交只看它**）、`isdelay`（`"2"`超时）、`tcomment`、`createtime`、`sim`。
  - `data.total` 是总人数（可信）；`data.homework.fullscore` 是作业自身满分（不依赖 courseid，脚本用它做分数上限校验）。
- 详情：`ReviewApi/getStudentHomework` `{homeworkid, uid}` → `data`：`attachment`（附件数组）、`grade`、`tcomment`、`mstatus`、`fullscore`、`comment`（学生留言）、`studentInfo`。
- **打分**：`ReviewApi/giveScoreBat` `{homeworkid, students: "<uid>", score: "<分数字符串>"}` → 已批 `mstatus="2"`；未交打 `0` 时 `mstatus="2"`、`grade=0` 但 `sumbitState` 仍为 `--`。**会清空 `tcomment`！**
- **评语**：`ReviewApi/giveComment` `{homeworkid, studentid: "<uid>", comment: "<评语>"}` → 写入 `tcomment`（`giveComment` 参数名虽叫 `comment` 但落库到 `tcomment`）。

### B. 小组作业 `group_homework`（子类型 `type="1"`；主键 `homeworkid` + `groupid`）
- 小组列表：`ReviewGroupApi/lists` `{homeworkid, share:"", state:"", sim:"", words:"", grade:"", search:"", pageSize:200, currentPage:1}` → `data.list`，组 `id` 即 `groupid`（组名在 `groupname` 等字段）。
- 小组详情：`ReviewGroupApi/getGroupHomework` `{homeworkid, groupid}` → `data`：`studentList`（成员 `{uid, username, stno, grade}`）、`attachment`、`tcomment`（组评语）、`mstatus`。
- `lists` 返回的 `data.homework.fullscore` 同样是作业自身满分。`giveScore` 是否清空组评语未能线上验证（账号无小组作业实例），脚本按「会清空」处理：只打分未给新评语时把原组评语写回。
- 打分（全组统一分）：`ReviewGroupApi/giveScore` `{homeworkid, groupid, score}`（**不传 `studentid`**）。
- 打分（指定成员分）：`ReviewGroupApi/giveScore` `{homeworkid, groupid, studentid: "<成员uid>", score}`。
- 评语（组级）：`ReviewGroupApi/giveComment` `{homeworkid, groupid, comment}`。
- 同样遵循**先打分后评语**顺序并回读 `getGroupHomework` 核对成员 `grade` 与组 `tcomment`。

### C. 互动答题 `interact`（主键 `stepid`）
- 活动信息：`InteractApi/getInteractQuestionInfo` `{stepid}` → `data`：`title`、`ispublish`、`publishState`、`testpaperScore`（满分）、`begintime`、`endtime`、`courseid`、`testInfo`（`{state}`）。
- 学生列表：`ReviewInteractApi/search` `{stepid, txt: "", status: "", page: 1, size: 200}` → `data`：`list`、`studentOverview: {total, reveiew(拼写如此), wait, noHandup}`、`objectiveCount`、`subjectCount`。
  - `data.studentCount` 是总人数；`data.currentCount` 只是本页条数（实测 size=50 时为 50），**不能当总数用**。
  - `list` 行：`id`(uid)、`username`、`stno`、`tag`、`state`（`2`已批，`1`待批）、`testgrade`(客观分)、`subgrade`(主观分)、`lastgrade`(总分)、`fullscore`（**各活动满分不同：100/40/30/3/1 均可能**）。
- 答卷详情：`ReviewInteractApi/getStudentStep` `{stepid, studentid}` → `data`：`lists`（题目数组，**每次请求顺序随机打乱，必须按 `q.id` 对齐**）、`gradeInfo`、`studentName`。
- 强制全班收卷：`ReviewInteractApi/collectInteractStep` `{stepid, courseid}`。会把未参与（含草稿未提交）学生强制生成已交空白卷；已结束的活动也可收卷使未交可批；已全员收齐时无需重复收。

### D. 测试 / 考试 `testpaper`（主键 `testpaperid`；考试只是 `examType="1"` 模式，接口相同）
- 试卷详情：`TestpaperApi/getTestpaper` `{testpaperid, courseid}`（后端根据 `testpaperid` 定位试卷；实测传不存在的 ID 返回业务错误 `code=30201`「没有指定的课程id值」。本技能当前账号无已发布测试实例，此接口的返回字段未验证——**发布状态以课程活动列表为准**，接口失败或列表里找不到时按「无法确认」拒绝打分）。
- 学生列表：`ReviewTestpaperApi/search` `{testpaperid, courseid, txt: "", grade: "", page: 1, size: 200}` → `data.lists`（**复数 `lists`**，区别于互动的 `list`）、`data.currentCount`（语义未验证，同互动很可能只是本页条数，脚本不把它当总数）。
  - 行字段：`id`(uid)、`username`、`stno`、`tag`、`state`（`"0"`或`null`未交、`"1"`已交待批、`"2"`已批）、`rehandup`（`"1"`曾被打回）、`testgrade`、`subgrade`、`lastgrade`（`"--"`无分；总分允许最多 1 位小数）、`createtime`、`timeline`、`screenCutCount`（`-1`不显示）。
- 答卷详情：`ReviewTestpaperApi/getStudentTestpaper` `{testpaperid, courseid, studentid, grade: ""}` → `data`：`lists`（题目）、`gradeInfo`、`studentName`、`studenttestAll`（全班 uid）。
- 按题打分：`ReviewTestpaperApi/giveSubjectScore` `{courseid, subjectid: "<q.id>", studentid: "<uid>", score: "<分值>"}`（注意测试前端封装带 `courseid`，而互动不带 `courseid`！）→ 全部应批题都有分后自动置已批（`state=2`）。
- 总分直接调整（慎用，一般优先按题打分）：`/newTestpaper/totalScore` `{testpaperid, courseid, studentid, lastgrade}`。
- 强制收卷：全班 `ReviewTestpaperApi/collectTestpaper` `{testpaperid, courseid}`；单生 `ReviewTestpaperApi/collectStudentTestpaper` `{testpaperid, studentid}`。**与 `TestpaperApi/endTestpaper`（结束测试，学生不能继续作答）不同，默认禁止调 `endTestpaper`！**

## 4. 题目对象字段与题型映射

题目（`lists[i]`）关键字段：
- `id`（题目 ID，打分参数 `subjectid`）、`type`（题型代码字符串）、`score`（**本题满分**）、`myscore`（学生该题得分：`"未批"`、`""` 或数值字符串/`0`）。
- `title`（题干 HTML，阅读材料题可能很长）、`options`（选项数组）、`answer`（参考答案，可能二次 JSON 编码如 `'"选项id"'`）、`myanswer`（学生作答 HTML；客观题为选项 ID 字符串；若含 `<img>`/`<math>` 则非空但纯文本为空）。
- 学生作答附件：`answerAttachment`（或 `attachment_answer`）。**`attachment` 是教师出题附件，切勿误当学生作业下载！**

题型 `type` 按场景区分（官方 `typeName` switch 与「客观题/主观题说明」文案）：

| `type` | 互动答题 | 测试 / 考试 | 是否系统客观判分 |
|---|---|---|---|
| 1 | 判断题 | 判断题 | 是（改不动） |
| 2 | 单选题 | 单选题 | 是（改不动） |
| 3 | 多选题 | 多选题 | 是（改不动） |
| 4 | 简答题 | 简答题 | 否（手动给分） |
| 5 | 投票单选（不计分） | **填空题**（主观题，计入 subgrade） | 互动不计分；测试归主观手动给分 |
| 6 | 投票多选（不计分） | **不定项题**（客观题，计入 testgrade） | 测试是客观题！ |
| 7 | 数值评价（不计分） | **文件题**（主观题，学生传附件作答） | 互动不计分；测试手动给分 |
| 8 | 匿名开放题（不计分） | — | 不计分 |
| 9 | 拍照题 | 拍照题 | 否（手动给分） |
| 10 | 段落说明（不计分） | 段落说明（不计分） | 不计分 |

## 5. 教师 UI「历史评语」与 blur 陷阱

- 教师批阅页评语输入框绑定了 `blur` 自动保存：点「历史评语」按钮只把文字填入输入框，再点别处就会触发保存覆盖该生当前评语（分数不变）。
- 历史评语按钮列表（`commentList`/`commentLists`）只是教师最近保存过的约 20 条评语快捷短语；学生端成绩卡片只显示 `fullscore`、`grade` 与本人的 `tcomment`，**看不到历史评语列表**。
- 批量写评语（`giveComment`）也会进入教师自己的快捷历史列表，不影响学生。若手动误覆盖，只需对该生单独调 `giveComment` 写回正确评语（不要调 `giveScoreBat`）。

## 6. 附件下载 URL

- 作业附件 `url` 形如 `https://ktopenapi.<school>/File/download/id/<fileid>/expires/<ts>/sign/<sign>/token/<64hex>/uid/<uid>.html`。
- 路径中的 `token/<hex>` 替换为当前有效 token 后直接 GET 即可下载；`expires` 有时效（数小时），若下载返回 HTML 或失败需重新拉详情获取新签名 URL 重试。
- **域名白名单**：脚本只接受 origin / API 域名的链接（`ktp_common.check_download_url`）。因为 token 会被换进 URL 路径再请求，学生作答里伪造的站外 `/File/download/.../token/...` 链接会把教师 token 发给第三方，必须在发请求前拒绝。平台若用独立文件域名，设 `KTP_EXTRA_DOWNLOAD_HOSTS`。
- 单个附件下载上限 1 GiB；解压与文本读取另有上限（`ktp_extract.py`）。
- 本地清单记录 URL 时必须脱敏（去掉 token），防止 token 同步到网盘泄露。
