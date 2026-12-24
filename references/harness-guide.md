# 接入与排错指南

本技能只用 Python 标准库，支持 macOS / Windows / Linux。控制台方式需要较新的浏览器。

两种接入方式都不需要 AI 会操作浏览器或控制电脑：脚本直接调用平台接口，控制台方式由你自己粘贴。

## 一、把技能目录交给 AI

AI 拿到本目录的路径后，先读 `SKILL.md`，再按自己的平台选一种加载方式：

- **平台有技能目录**：把本目录复制或软链接过去，命名为 `ktp-grading`。软链接的好处是这里更新后立即生效。
- **平台用项目规则文件**（如 `AGENTS.md`、`.cursorrules` 或系统提示词）：加一行引用——
  > 批阅课堂派任务时，阅读 `<本目录绝对路径>/SKILL.md`，并按它的流程调用 `<本目录绝对路径>/scripts/` 下的脚本（用 `python3 -I` 运行）。
- **平台没有长期记忆**：每次新对话开头告诉 AI 技能目录的路径，让它先读 `SKILL.md`。

技能运行时不往本目录写任何东西。登录状态缓存在用户缓存目录（macOS `~/Library/Caches/ktp-grading`、Linux `~/.cache/ktp-grading`、Windows `%LOCALAPPDATA%\ktp-grading\cache`），`ktp_auth.py --clear` 会连同旧版临时目录一起清理。

如果 AI 的代码跑在云端沙箱里，它读不到你本机浏览器的登录状态，也写不到你本机的文件夹，请改用下面的控制台方式。

## 二、浏览器控制台方式

控制台负责执行，AI 负责判断。你只做两件事：在控制台粘贴命令，把下载的 JSON 文件拖给 AI。打分由已登录的课堂派页面完成，并自动回读核对。

1. 在浏览器里登录课堂派教师端，打开该课程页面（最好是对应的互动答题 / 作业 / 测试列表页）。
2. 按 `F12`（Mac 为 `Cmd + Option + I`）→ 切到 **Console（控制台）** 标签。若浏览器提示禁止粘贴，按提示输入 `allow pasting` 后回车。
3. 打开本技能目录下的 `scripts/browser_console.js`，复制全部内容粘贴进 Console 回车。控制台出现 `KTP 批阅工具箱 v… 已加载` 即成功（它直接从当前页面 localStorage 读取登录 token，不会显示 token）。
4. 在 Console 调用以下命令（AI 可帮你写好这些调用代码）：
   - 列出课程下已发布活动（返回数组并在控制台打印表格；想存成文件再调 `KTP.downloadJson("activities.json", 结果)`）：
     `await KTP.listActivities("课程ID")`
   - 导出作答数据为 JSON 下载到电脑（拖给 AI 审阅）：
     `await KTP.export({kind: "interact", id: "活动ID", courseid: "课程ID", onlyUngraded: true})`
     （`kind` 取 `interact` / `testpaper` / `homework` / `group_homework`；`onlyUngraded` 默认 true；作业附件较多时可先用本地下载器归档，或仅按作业说明 / 字数规则评分。）
5. 把评分标准告诉 AI。AI 看完导出的 JSON 后给出 `plan` JSON（作业 / 测试 / 小组作业的 `plan.activity` 必须带 `courseid`：控制台版靠它校验活动是否已发布并取得满分）。先在 Console 预览：
   `await KTP.applyPlan(plan, { execute: false })`
   确认无误后执行（会弹 `confirm` 确认框，写完后自动下载核对报告 JSON，可拖回给 AI 检查）：
   `await KTP.applyPlan(plan, { execute: true })`

## 三、没有 Python 时（自动补齐）

方式一需要 Python 3.8 以上，方式二不需要。AI 第一次运行时先执行引导脚本：

- macOS / Linux：`sh <技能目录>/scripts/ktp_bootstrap.sh`
- Windows：`powershell -NoProfile -ExecutionPolicy Bypass -File <技能目录>\scripts\ktp_bootstrap.ps1`

它先找可用的 Python（3.8 以上、标准库完整才算可用；PATH、常见安装位置都找；macOS 上会避开没装命令行工具时的占位命令，Windows 上会避开 Microsoft Store 目录里的 python.exe）。找不到就下载一份免安装版，核对大小和 SHA-256 后解压到用户缓存目录，验证能运行，再输出路径。成功时 stdout 只有一行解释器路径，说明都在 stderr；退出码 2 表示没有可用 Python。

| 系统 | 免安装版来源 | 安装目录 |
|---|---|---|
| Windows | python.org 官方 embeddable zip 3.13.17；华为镜像优先，python.org 兜底 | `%LOCALAPPDATA%\ktp-grading\python` |
| macOS | python-build-standalone 3.12.16（uv 用的同一套构建）；npmmirror 镜像优先，GitHub 兜底 | `~/Library/Caches/ktp-grading/python` |
| Linux | 同上，按架构与 libc（glibc / musl）自动选择 | `~/.cache/ktp-grading/python`（设了 `XDG_CACHE_HOME` 时在它下面） |

- 不需要管理员密码，也不影响系统里已有的 Python。删掉安装目录就完全移除。
- 版本、大小、SHA-256 都固定在脚本里，每个地址下载后逐项核对；传输失败或核对不上就换下一个地址，都不行才放弃安装。
- 想换位置：设环境变量 `KTP_PYTHON_HOME`（它就是安装目录，免安装版放在它下面的 `python/` 里）。想强制只用免安装版：加 `--portable-only`（Windows 是 `-PortableOnly`）。只检测不下载：加 `--check`（`-Check`）。看说明：加 `--help`（`-Help`）。
- macOS 版已实测；Windows 和 Linux 版没有在真实系统上运行过。

## 四、手动提供登录凭证

自动提取失败时（例如使用 Safari，或浏览器存储权限受限），在已登录课堂派的标签页按 F12 → Console，输入 `JSON.parse(localStorage.getItem('userInfo')).token` 回车，复制得到的字符串。任选一种方式交给脚本：

- **存成文件（推荐）**：把字符串存进一个只有你自己可读的文件，把路径告诉 AI，让它用 `--token-file <路径>` 运行脚本。不要把 token 本身发进对话。
  ```bash
  # macOS / Linux：粘贴后回车，token 不会留在命令历史里
  read -rs TOK && printf '%s' "$TOK" > ~/.ktp_token && chmod 600 ~/.ktp_token
  ```
- **环境变量**：自己运行脚本时，在终端里执行 `read -rs KTP_TOKEN && export KTP_TOKEN`（Windows PowerShell：`$env:KTP_TOKEN="..."`），粘贴后回车。

Windows 上把命令里的 `python3` 换成 `python` 或 `py -3`。

## 常见排错

| 现象 | 处理 |
|---|---|
| `code=20003` / 提示登录过期 | 在浏览器里重新登录课堂派，再运行 `ktp_auth.py --clear` 清缓存，然后重跑 |
| 找到多个账号的 token / 串学校 | 用 `--token-file` 或环境变量 `KTP_TOKEN` 指定要用的账号，并核对 `--url` / `--origin` 是同一学校域名 |
| 按姓名匹配报错「重名 N 人」 | 改用学号 `stno` 或 `uid`（名单里已列出同名学生的学号） |
| 提示「尚未发布（ispublish=0）」拒绝 | 该活动还是草稿：先在网页端发布给学生，确认学生已提交后再批 |
| 互动答题改了分数显示没变 | 平台按「各题得分之和」或「满分占比」展示。`score` / `percent` 指卷面总分，脚本已按 `fullscore` 折算分配；按题给分时核对每题的满分 `score` 字段 |
| 下载的 PDF 提取不到文字 | 多半是扫描图片版：用能看图的 AI 直接看原文件，不要因提取为空扣「未作答」分，评语也不要写「无法解析」 |
| 提示「无法确认是否已发布」 | 作业没给 `courseid` 且在课程列表里找不到它（可能是别的老师的课）：在链接或计划里补上 `courseid` |
| 提示「超过计分题满分之和」 | 互动 / 测试的 `score` 以各题满分之和为准，可能与网页显示的满分不同：改用 `percent` 或逐题 `questions` |
| 按题给分后学生仍显示「待批」 | 只给了部分手动题分数时，平台不会把该生置为已批：补齐其余手动题，或接受报告里的 `state_note` |
| 拒绝下载非平台域名的附件链接 | 平台用了独立文件域名：把该域名加入环境变量 `KTP_EXTRA_DOWNLOAD_HOSTS`（逗号分隔）后重试 |
