"""课堂派批阅领域逻辑层：活动定位、列表与答卷拉取、字段规范化、分数分配。"""
import math
from concurrent.futures import ThreadPoolExecutor

import ktp_common as C
from ktp_common import to_float, is_graded_score

VALID_KINDS = ("interact", "testpaper", "homework", "group_homework")

KIND_NAMES = {
    "interact": "互动答题",
    "testpaper": "测试/考试",
    "homework": "个人作业",
    "group_homework": "小组作业",
}

KIND_CONTENT_TYPE = {"interact": 3, "testpaper": 6, "homework": 4, "group_homework": 4}


def paginate(fetch_page, page_size=200, max_pages=60):
    """通用分页拉取：fetch_page(page, page_size) -> (rows_list, total_or_None)。
    total 必须是「符合条件的总条数」（拿不准就传 None）；按行 id/groupid 去重保留首次出现。
    自动防止死循环：某页没有新增行、或已拉满 total、或服务端返回空页时停止。"""
    out = []
    seen = set()
    for page in range(1, max_pages + 1):
        rows, total = fetch_page(page, page_size)
        if not rows:
            break
        added = 0
        for r in rows:
            rid = str(r.get("id") or r.get("groupid") or r.get("uid") or id(r))
            if rid in seen:
                continue
            seen.add(rid)
            out.append(r)
            added += 1
        if added == 0:
            # 服务端忽略分页参数反复返回同一页时防止死循环
            break
        if len(rows) < page_size:
            # 本页不满：若服务端把每页条数限制得比请求值小（且给了可信总数、还没拉全），继续翻页
            try:
                total_n = int(total)
            except (TypeError, ValueError):
                total_n = None
            if total_n is None or len(out) >= total_n:
                break
    return out


# ---------------------------------------------------------------------------
# 课程与活动发现
# ---------------------------------------------------------------------------
def list_courses(client, semester=None, term=None):
    """列出教师课程 [{courseid, coursename, semester, term, role, teacher}]。"""
    courses = []
    seen = set()

    def add_list(lst):
        if not isinstance(lst, list):
            return
        for c in lst:
            if not isinstance(c, dict):
                continue
            cid = c.get("id") or c.get("courseid")
            if not cid or str(cid) in seen:
                continue
            seen.add(str(cid))
            courses.append({
                "courseid": str(cid),
                "coursename": c.get("coursename") or c.get("title") or c.get("name") or "",
                "semester": c.get("semester", ""),
                "term": c.get("term", ""),
                "role": c.get("role", 1),
                "teacher": c.get("username", ""),
            })

    if semester and term:
        d = client.post_data("CourseApi/semesterCourseList", {
            "semester": str(semester), "term": str(term), "page": 1, "limit": 300, "pageSize": 300,
        })
        add_list(d if isinstance(d, list) else (d.get("list") if isinstance(d, dict) else []))
        return courses

    # 先拉学期列表，再逐学期拉（准确覆盖当前与历史学期）；失败时回退简单课程列表
    sem_data = client.post_data("CourseApi/semesterList", {})
    sem_list = []
    if isinstance(sem_data, dict):
        sem_list = sem_data.get("semester") or []
    for s in sem_list:
        if not isinstance(s, dict):
            continue
        sv, tv = s.get("semester"), s.get("term")
        if sv and tv:
            try:
                d = client.post_data("CourseApi/semesterCourseList", {
                    "semester": str(sv), "term": str(tv), "page": 1, "limit": 300, "pageSize": 300,
                })
                add_list(d if isinstance(d, list) else (d.get("list") if isinstance(d, dict) else []))
            except Exception:
                pass
    if not courses:
        d = client.post_data("CourseApi/getSimpleSemesterMyTeachCourseList", {"page": 1, "limit": 200})
        add_list(d if isinstance(d, list) else [])
    return courses


def normalize_activity_item(raw, kind_hint=None):
    ct = str(raw.get("contenttype") or "")
    hw_type = str(raw.get("type")) if raw.get("type") is not None else "0"
    if ct == "3":
        kind = "interact"
    elif ct == "6":
        kind = "testpaper"
    elif ct == "4":
        kind = "group_homework" if hw_type == "1" else "homework"
    else:
        kind = kind_hint or ct
    pub_raw = raw.get("ispublish")
    is_pub = (str(pub_raw) == "1") if pub_raw is not None else None  # 字段缺失 = 发布状态未知（绝不默认放行）
    fullscore = to_float(raw.get("testpaperScore") or raw.get("fullscore"), 0)
    label = KIND_NAMES.get(kind, kind)
    if kind == "homework" and hw_type in C.HOMEWORK_SUBTYPE_NAMES and hw_type != "0":
        label = C.HOMEWORK_SUBTYPE_NAMES[hw_type]
    return {
        "id": str(raw.get("id") or raw.get("stepid") or raw.get("testpaperid") or raw.get("homeworkid") or ""),
        "title": raw.get("title") or raw.get("name") or "",
        "kind": kind,
        "kind_label": label,
        "contenttype": raw.get("contenttype"),
        "hw_type": hw_type if ct == "4" else None,
        "courseid": str(raw.get("courseid") or ""),
        "ispublish": str(pub_raw) if pub_raw is not None else None,
        "is_published": is_pub,
        "fullscore": fullscore,
        "begintime": raw.get("begintime") or raw.get("starttime"),
        "endtime": raw.get("endtime"),
        "submitCount": raw.get("submitCount"),
        "markCount": raw.get("markCount"),
        "nomarkCount": raw.get("nomarkCount"),
        "nosubmitCount": raw.get("nosubmitCount"),
    }


def list_course_activities(client, courseid, kind=None, include_unpublished=False, courserole=1):
    """拉取课程内容页活动卡片列表（按标签 contenttype 分页，desc=3, dirid=0）。
    kind: None/'all_gradable' 拉全部可批类型(3,4,6)，或指定 interact/testpaper/homework/group_homework。
    """
    if kind in (None, "all", "all_gradable"):
        cts = [3, 4, 6]
    elif kind == "homework_all":
        cts = [4]
    else:
        if kind not in KIND_CONTENT_TYPE:
            raise C.KtpError(f"未知活动类型 kind={kind}，可选: interact / testpaper / homework / group_homework")
        cts = [KIND_CONTENT_TYPE[kind]]

    items = []
    seen = set()
    for ct in cts:
        def _fetch(page, size, ct=ct):
            d = client.post_data("FutureV2/CourseMeans/getCourseContent", {
                "courseid": str(courseid), "contenttype": ct, "dirid": 0,
                "lessonlink": [], "sort": [], "page": page, "limit": size,
                "desc": 3, "courserole": int(courserole), "vtr_type": "",
            })
            if isinstance(d, dict):
                return d.get("list") or [], d.get("total")
            if isinstance(d, list):
                return d, None
            return [], None

        rows = paginate(_fetch, page_size=200)
        for r in rows:
            norm = normalize_activity_item(r)
            if kind == "homework" and norm["kind"] != "homework":
                continue
            if kind == "group_homework" and norm["kind"] != "group_homework":
                continue
            if not include_unpublished and norm["is_published"] is not True:
                continue
            key = (norm["kind"], norm["id"])
            if norm["id"] and key not in seen:
                seen.add(key)
                items.append(norm)
    return items


def _find_activity_card(client, courseid, kind, activity_id):
    """在课程活动列表（含未发布草稿）中按 ID 找活动卡片；找不到返回 None。"""
    list_kind = "homework_all" if kind in ("homework", "group_homework") else kind
    for it in list_course_activities(client, courseid, kind=list_kind, include_unpublished=True):
        if it["id"] == activity_id:
            return it
    return None


def discover_activity(client, kind, activity_id):
    """未提供 courseid 时，扫描教师课程定位活动所属课程，返回 (courseid, 卡片)；找不到返回 (None, None)。"""
    try:
        courses = list_courses(client)
    except Exception:
        return None, None
    for c in courses:
        try:
            it = _find_activity_card(client, c["courseid"], kind, activity_id)
        except Exception:
            continue
        if it:
            return c["courseid"], it
    return None, None


def _own_homework_fullscore(client, kind, activity_id):
    """从批阅列表接口读取作业自身满分（不依赖 courseid）。读取失败返回 0。"""
    try:
        if kind == "group_homework":
            d = client.post_data("ReviewGroupApi/lists", {
                "homeworkid": activity_id, "share": "", "state": "", "sim": "", "words": "",
                "grade": "", "search": "", "pageSize": 1, "currentPage": 1,
            })
        else:
            d = client.post_data("ReviewApi/getlistByhomework", {
                "homeworkid": activity_id, "pageSize": 1, "currentPage": 1, "search": "", "sort": "",
            })
        hw = d.get("homework") if isinstance(d, dict) else None
        return to_float(hw.get("fullscore"), 0) if isinstance(hw, dict) else 0
    except Exception:
        return 0


def get_activity_meta(client, kind, activity_id, courseid=None):
    """获取单个活动元数据（用于校验发布状态、满分与标题）。

    is_published 取值：True 已发布 / False 草稿 / None 无法确认（接口没返回、或没能在课程活动列表里找到）。
    写入方（ktp_grade.py）必须把 None 当作「不安全」拒绝执行，不能默认放行。
    """
    activity_id = str(activity_id)
    courseid = str(courseid or "")
    meta = {
        "kind": kind, "id": activity_id, "title": "", "courseid": courseid,
        "fullscore": 0.0, "is_published": None, "hw_type": None, "kind_label": KIND_NAMES.get(kind, kind),
    }
    if kind == "interact":
        info = client.post_data("InteractApi/getInteractQuestionInfo", {"stepid": activity_id})
        if isinstance(info, dict) and info.get("id"):
            meta["title"] = info.get("title", "")
            pub = info.get("ispublish")
            meta["ispublish"] = str(pub) if pub is not None else None
            meta["is_published"] = (str(pub) == "1") if pub is not None else None
            meta["fullscore"] = to_float(info.get("testpaperScore"), 0)
            meta["courseid"] = str(info.get("courseid") or courseid or "")
            meta["endtime"] = info.get("endtime")
            meta["begintime"] = info.get("begintime")
        return meta

    if kind == "testpaper":
        api_pub = None
        try:
            info = client.post_data("TestpaperApi/getTestpaper",
                                    {"testpaperid": activity_id, "courseid": courseid},
                                    )
            # 部分部署返回双层 data：smart_unwrap 已尝试处理，再兜底找含 title 的 dict
            if isinstance(info, dict) and not info.get("title") and isinstance(info.get("data"), dict):
                info = info["data"]
            if isinstance(info, dict):
                meta["title"] = info.get("title") or info.get("name") or ""
                meta["fullscore"] = to_float(info.get("fullscore") or info.get("testpaperScore") or info.get("score"), 0)
                pub = info.get("ispublish", info.get("isPublish"))
                if pub is not None:
                    api_pub = str(pub) != "0"
                meta["courseid"] = str(info.get("courseid") or courseid or "")
                meta["endtime"] = info.get("endtime")
                meta["examType"] = info.get("examType")
        except Exception:
            pass
        # 课程活动列表是已在线验证过的发布状态来源，优先采用它的 ispublish
        if courseid:
            try:
                card = _find_activity_card(client, courseid, "testpaper", activity_id)
            except Exception:
                card = None
            if card:
                if card.get("title"):
                    meta["title"] = card["title"]
                if card.get("fullscore"):
                    meta["fullscore"] = card["fullscore"]
                meta["ispublish"] = card["ispublish"]
                meta["is_published"] = card["is_published"]
                meta["endtime"] = card.get("endtime") or meta.get("endtime")
                return meta
        meta["is_published"] = api_pub
        return meta

    # homework / group_homework
    own_fs = _own_homework_fullscore(client, kind, activity_id)
    card = None
    if courseid:
        try:
            card = _find_activity_card(client, courseid, kind, activity_id)
        except Exception:
            card = None
    else:
        cid, card = discover_activity(client, kind, activity_id)
        if cid:
            courseid = cid
    if card:
        meta.update({
            "title": card["title"], "is_published": card["is_published"], "ispublish": card["ispublish"],
            "hw_type": card["hw_type"], "courseid": courseid,
        })
        if card.get("kind") == "group_homework" and kind == "homework":
            meta["kind"] = "group_homework"
            meta["kind_label"] = KIND_NAMES["group_homework"]
    else:
        meta["courseid"] = courseid
    meta["fullscore"] = to_float(card.get("fullscore"), 0) if card and card.get("fullscore") else own_fs
    return meta


def resolve_target_activity(client, kind=None, activity_id=None, courseid=None, name=None, url=None):
    """按 URL / 显式 ID / 名称定位目标活动；名称多候选时报错列出候选，绝不擅自猜选。"""
    ui = C.parse_courseware_url(url) if url else {}
    courseid = str(courseid or ui.get("courseid") or "")
    activity_id = activity_id or ui.get("stepid") or ui.get("testpaperid") or ui.get("homeworkId") or ui.get("contentid")

    if not kind:
        if ui.get("stepid"):
            kind = "interact"
        elif ui.get("testpaperid"):
            kind = "testpaper"
        elif ui.get("homeworkId") or ui.get("contentid"):
            sub = str(ui.get("submodulename") or "")
            kind = "interact" if sub == "3" else "testpaper" if sub == "6" else "homework"
    if kind not in VALID_KINDS:
        raise C.KtpError(f"无法确定活动类型 kind={kind}。请显式指定 --kind（interact/testpaper/homework/group_homework）。")

    if activity_id:
        meta = get_activity_meta(client, kind, str(activity_id), courseid=courseid)
        if not courseid and meta.get("courseid"):
            courseid = meta["courseid"]
        return meta

    if not courseid:
        raise C.KtpError("按名称查找活动需要 courseid：请提供 --courseid 或带 courseid 的 --url。")
    if not name:
        raise C.KtpError("请通过 --id、--url 或 --name 指定具体活动。")

    candidates = list_course_activities(client, courseid, kind="all_gradable" if kind is None else kind,
                                        include_unpublished=False)
    # 若 kind 是 group_homework 已在上面筛好；若用户未传 kind（此处已兜底非空），按候选精确过滤
    exact = [a for a in candidates if a["title"] == name]
    pool = exact or [a for a in candidates if name.lower() in a["title"].lower()]
    if len(pool) == 1:
        return pool[0]
    if len(pool) == 0:
        near = [f"{a['title']}({a['kind_label']}, id={a['id']})" for a in candidates[:40]]
        raise C.KtpError(f"未找到名称包含「{name}」的已发布活动。该课程已发布活动参考：\n  " + "\n  ".join(near))
    opts = "\n  ".join(f"- {a['title']} [{a['kind_label']}] id={a['id']}" for a in pool)
    raise C.KtpError(f"名称「{name}」匹配到 {len(pool)} 个已发布活动，请用 --id 明确指定：\n  {opts}")


# ---------------------------------------------------------------------------
# 提交/作答列表与详情
# ---------------------------------------------------------------------------
def list_homework_students(client, homeworkid):
    def _fetch(page, size):
        d = client.post_data("ReviewApi/getlistByhomework", {
            "homeworkid": str(homeworkid), "pageSize": size, "currentPage": page,
            "search": "", "sort": "",
        })
        if isinstance(d, dict):
            rows = d.get("list") or []
            total = d.get("total") or d.get("count")
            return rows, total
        return (d or []), None

    rows = paginate(_fetch, page_size=200)
    out = []
    for r in rows:
        gs = str(r.get("sumbitState", ""))
        mstatus = str(r.get("mstatus", ""))
        out.append({
            "uid": str(r.get("id") or r.get("uid") or ""),
            "username": r.get("username") or "",
            "stno": str(r.get("stno") or ""),
            "tag": r.get("tag") or "",
            "mstatus": mstatus,
            "is_submitted": gs != "--",           # 铁律：未交只看 sumbitState
            "submit_state": gs or ("按时交" if is_graded_score(r.get("grade")) or mstatus in ("1", "2") else "--"),
            "is_late": gs == "超时交" or str(r.get("isdelay", "")) == "2",
            "is_graded": mstatus == "2",
            "grade": r.get("grade"),
            "score_num": to_float(r.get("grade"), None) if is_graded_score(r.get("grade")) else None,
            "tcomment": r.get("tcomment") or "",
            "createtime": r.get("createtime"),
            "words": r.get("words"),
        })
    return out


def list_group_homework_groups(client, homeworkid):
    def _fetch(page, size):
        d = client.post_data("ReviewGroupApi/lists", {
            "homeworkid": str(homeworkid), "share": "", "state": "", "sim": "",
            "words": "", "grade": "", "search": "", "pageSize": size, "currentPage": page,
        })
        if isinstance(d, dict):
            rows = d.get("list") or []
            return rows, d.get("total") or d.get("count")
        return (d or []), None

    rows = paginate(_fetch, page_size=200)
    groups = []
    for r in rows:
        gid = str(r.get("groupid") or r.get("id") or "")
        groups.append({
            "groupid": gid,
            "id": gid,
            "group_name": r.get("groupname") or r.get("groupName") or r.get("name") or r.get("title") or "",
            "mstatus": str(r.get("mstatus", "")),
            "is_graded": str(r.get("mstatus")) == "2",
            "grade": r.get("grade"),
            "tcomment": r.get("tcomment") or "",
            "raw_student_list": r.get("studentList") if isinstance(r.get("studentList"), list) else None,
        })
    return groups


def get_homework_detail(client, homeworkid, uid):
    return client.post_data("ReviewApi/getStudentHomework", {"homeworkid": str(homeworkid), "uid": str(uid)})


def get_group_homework_detail(client, homeworkid, groupid):
    return client.post_data("ReviewGroupApi/getGroupHomework", {"homeworkid": str(homeworkid), "groupid": str(groupid)})


def list_interact_students(client, stepid):
    def _fetch(page, size):
        d = client.post_data("ReviewInteractApi/search", {
            "stepid": str(stepid), "txt": "", "status": "", "page": page, "size": size,
        })
        if isinstance(d, dict):
            # studentCount 是总人数；currentCount 只是本页条数，不能当总数用
            return d.get("list") or [], d.get("studentCount")
        return [], None

    rows = paginate(_fetch, page_size=200)
    out = []
    for r in rows:
        st = str(r.get("state"))
        out.append({
            "uid": str(r.get("id") or ""),
            "username": r.get("username") or "",
            "stno": str(r.get("stno") or ""),
            "tag": r.get("tag") or "",
            "state": st,
            "is_graded": st == "2",
            "testgrade": to_float(r.get("testgrade"), 0.0),
            "subgrade": to_float(r.get("subgrade"), 0.0),
            "lastgrade": to_float(r.get("lastgrade"), None) if is_graded_score(r.get("lastgrade")) else None,
            "fullscore": to_float(r.get("fullscore"), 0.0),
            "createtime": r.get("createtime"),
        })
    return out


def get_interact_overview(client, stepid):
    d = client.post_data("ReviewInteractApi/search", {"stepid": str(stepid), "txt": "", "status": "", "page": 1, "size": 1})
    return (d or {}).get("studentOverview") or {} if isinstance(d, dict) else {}


def list_testpaper_students(client, testpaperid, courseid):
    def _fetch(page, size):
        d = client.post_data("ReviewTestpaperApi/search", {
            "testpaperid": str(testpaperid), "courseid": str(courseid or ""),
            "txt": "", "grade": "", "page": page, "size": size,
        })
        if isinstance(d, dict):
            # 测试列表键为 lists（互动为 list）。currentCount 语义未验证（同互动很可能只是本页条数），不当作总数
            return d.get("lists") or d.get("list") or [], d.get("total")
        return [], None

    rows = paginate(_fetch, page_size=200)
    out = []
    for r in rows:
        st = str(r.get("state")) if r.get("state") is not None else "0"
        out.append({
            "uid": str(r.get("id") or ""),
            "username": r.get("username") or "",
            "stno": str(r.get("stno") or ""),
            "tag": r.get("tag") or "",
            "state": st,
            "is_submitted": st in ("1", "2"),
            "is_graded": st == "2",
            "is_returned": str(r.get("rehandup")) == "1" and st == "0",
            "testgrade": to_float(r.get("testgrade"), 0.0) if is_graded_score(r.get("testgrade")) else 0.0,
            "subgrade": to_float(r.get("subgrade"), 0.0) if is_graded_score(r.get("subgrade")) else None,
            "lastgrade": to_float(r.get("lastgrade"), None) if is_graded_score(r.get("lastgrade")) else None,
            "createtime": r.get("createtime"),
            "timeline": r.get("timeline"),
        })
    return out


def clean_ref_answer(raw):
    if raw is None:
        return ""
    s = str(raw)
    # 后端有时把 JSON 字符串又编码了一层，如 '"35130630"'
    if s.startswith('"') and s.endswith('"'):
        import json
        try:
            v = json.loads(s)
            if isinstance(v, str):
                s = v
        except Exception:
            pass
    return C.html_to_text(s)


def normalize_question(q, scene, manual_types=None):
    qid = str(q.get("id"))
    t = str(q.get("type"))
    att = C.attachment_urls_from_answer(q)
    answered = C.question_answered(q, scene, manual_types)
    is_man = C.is_manual_question(q, scene, manual_types)
    myscore = q.get("myscore")
    # 排序键用于恢复题目展示顺序（lists 每次请求顺序随机）
    sort_val = q.get("orginIndex") if q.get("orginIndex") is not None else q.get("sort")
    try:
        sort_key = float(sort_val)
    except Exception:
        sort_key = 0.0
    return {
        "id": qid,
        "sort": sort_key,
        "type": t,
        "type_label": C.question_type_label(t, scene),
        "max_score": to_float(q.get("score"), 0.0),
        "myscore": myscore,
        "myscore_num": to_float(myscore, None) if is_graded_score(myscore) else None,
        "is_manual": is_man,
        "is_objective": t in C.objective_types_for(scene),
        "answered": answered,
        "answer_text": C.html_to_text(q.get("myanswer")),
        "answer_attachments": att,
        "question_text": C.html_to_text(q.get("title")),
        "reference_answer": clean_ref_answer(q.get("answer")),
        "options_text": _format_options(q.get("options")),
        "_sort_tiebreak": qid,
    }


def _format_options(options):
    if not options:
        return ""
    if isinstance(options, str):
        import json
        try:
            options = json.loads(options)
        except Exception:
            return C.html_to_text(options)
    if isinstance(options, list):
        lines = []
        for i, op in enumerate(options):
            label = chr(ord("A") + i)
            if isinstance(op, dict):
                txt = C.html_to_text(op.get("title") or op.get("name") or op.get("text") or "")
            else:
                txt = C.html_to_text(op)
            lines.append(f"{label}. {txt}")
        return "\n".join(lines)
    return str(options)


def fetch_questions_detail(client, scene, activity_id, courseid, student_id):
    if scene == "interact":
        d = client.post_data("ReviewInteractApi/getStudentStep", {
            "stepid": str(activity_id), "studentid": str(student_id),
        })
    elif scene == "testpaper":
        d = client.post_data("ReviewTestpaperApi/getStudentTestpaper", {
            "testpaperid": str(activity_id), "courseid": str(courseid or ""),
            "studentid": str(student_id), "grade": "",
        })
    else:
        raise C.KtpError(f"fetch_questions_detail 仅适用于互动/测试，收到 {scene}")
    d = d or {}
    raw_lists = d.get("lists") or []
    qs = [normalize_question(q, scene) for q in raw_lists if isinstance(q, dict)]
    qs.sort(key=lambda x: (x["sort"], x["id"]))
    gi = d.get("gradeInfo") or {}
    return {
        "uid": str(student_id),
        "student_name": d.get("studentName") or gi.get("username") or "",
        "state": str(gi.get("state")) if gi.get("state") is not None else None,
        "testgrade": to_float(gi.get("testgrade"), 0.0),
        "lastgrade": to_float(gi.get("lastgrade"), None) if is_graded_score(gi.get("lastgrade")) else None,
        "questions": qs,
    }


def parallel_map(fn, items, workers=4):
    """有界并发映射，保持输入顺序返回 [(item, result_or_exc)]。"""
    results = [None] * len(items)
    if not items:
        return results
    w = max(1, min(int(workers or 4), 12))
    with ThreadPoolExecutor(max_workers=w) as ex:
        fut_map = {ex.submit(fn, it): i for i, it in enumerate(items)}
        for fut, i in fut_map.items():
            try:
                results[i] = fut.result()
            except Exception as e:
                results[i] = e
    return results


# ---------------------------------------------------------------------------
# 目标分数计算（互动/测试按题给分）
# ---------------------------------------------------------------------------
def round_half_up(x):
    """分数取整规则：四舍五入（.5 进位）。与 browser_console.js 的 Math.floor(x + 0.5) 逐行一致。"""
    return int(math.floor(to_float(x, 0) + 0.5))


def compute_question_targets(scene, detail, student_entry, fullscore, options=None, manual_types=None, include_unchanged=False):
    """根据计划条目计算该生可分配题的 target 分数 {qid: score}。
    - 若条目含 questions：按 {题目id: 分数} 精确给这些题打分（其余题不动），不做总分凑和。
      客观题与不计分题由系统判分，不允许手动给分（除非该题型被 manual_types 显式纳入）。
    - 否则按 score（卷面总分）或 percent（百分制 0~100）计算目标总分：
      * 手动题集合 = manual_types（默认互动 4/9；测试 4/5/7/9），默认统筹全部手动题以精确命中目标总分；
      * 固定分 = 客观题得分 testgrade + 未纳入手动题集合的其他计分题当前得分（如被手动排除的填空题）；
      * 分配结果保证各题 0 <= 分 <= 满分，且 固定分 + 分配总和 = expected_total；
      * score 超过「全部计分题满分之和」直接报错（与作业一致，不做静默截断）。
    返回 (targets_dict(仅含需要改写的题), info_dict)。
    """
    options = options or {}
    mts = C.manual_types_for(scene, options.get("manual_types") or manual_types)
    obj_types = C.objective_types_for(scene)
    qs = detail["questions"]

    def is_nonscore(qtype):
        return qtype == "10" or (scene == "interact" and qtype in C.NONSCORE_TYPES)

    bad_types = [t for t in mts if t in obj_types or is_nonscore(t)]
    if bad_types:
        raise C.KtpError(f"options.manual_types 不能包含系统判分的客观题或不计分题型: {bad_types}")

    # 1) 显式按题指定分数优先
    explicit_q = student_entry.get("questions") or {}
    if explicit_q:
        qmap = {q["id"]: q for q in qs}
        targets = {}
        errs = []
        for qid, val in explicit_q.items():
            qid_s = str(qid)
            q = qmap.get(qid_s)
            if q is None:
                errs.append(f"题号不存在: {qid_s}")
                continue
            if (q["type"] in obj_types or is_nonscore(q["type"])) and q["type"] not in mts:
                errs.append(f"题目 {qid_s} 是{q['type_label']}（系统判分或不计分），不能手动给分")
                continue
            v = to_float(val, None)
            if v is None or v < 0 or v > q["max_score"] + 1e-6:
                errs.append(f"题目 {qid_s} 分数 {val} 超出 [0, {q['max_score']}]")
                continue
            v = int(round(v)) if abs(v - round(v)) < 1e-6 else round(v, 2)
            cur_scored = is_graded_score(q["myscore"])
            if include_unchanged or not cur_scored or abs(to_float(q["myscore"]) - v) > 1e-6:
                targets[qid_s] = v
        if errs:
            raise C.KtpError(f"学生 {student_entry.get('match')} 按题给分非法: " + "; ".join(errs))
        # 尚未给分、又不在计划里的手动题：写入后平台不会把该生置为已批，提醒调用方
        left = [q["id"] for q in qs if q["type"] in mts and not is_graded_score(q["myscore"]) and q["id"] not in targets]
        return targets, {"mode": "explicit_questions", "ungraded_manual_left": left}

    # 2) 目标总分 / 百分制折算
    has_score = student_entry.get("score") is not None
    has_pct = student_entry.get("percent") is not None
    if not has_score and not has_pct:
        raise C.KtpError(f"计划条目缺少 score / percent / questions: {student_entry}")

    obj_max_sum = manual_max_sum = other_scored_max_sum = 0.0
    for q in qs:
        t = q["type"]
        if t in mts:
            manual_max_sum += q["max_score"]
        elif t in obj_types:
            obj_max_sum += q["max_score"]
        elif not is_nonscore(t):
            other_scored_max_sum += q["max_score"]
    computed_fs = obj_max_sum + manual_max_sum + other_scored_max_sum
    detail_fullscore = fullscore if (fullscore and fullscore > 0) else computed_fs
    # 可给分上限 = 全部计分题满分之和 与 平台满分 取较小者：两者不一致时，超出任何一个都写不进去
    _pos = [x for x in (computed_fs, detail_fullscore) if x > 0]
    bound = min(_pos) if _pos else 0.0

    if has_pct:
        pct = to_float(student_entry.get("percent"), None)
        if pct is None or pct < 0 or pct > 100:
            raise C.KtpError(f"percent 必须在 0~100 之间: {student_entry.get('percent')}")
        target_total = round_half_up(detail_fullscore * pct / 100.0)
    else:
        sc = to_float(student_entry.get("score"), None)
        if sc is None or sc < 0:
            raise C.KtpError(f"score 必须是非负数字: {student_entry.get('score')}")
        if bound > 0 and sc > bound + 1e-6:
            raise C.KtpError(
                f"score={student_entry.get('score')} 超过该活动可给分上限 {bound:g}"
                f"（计分题满分之和 {computed_fs:g}，平台满分 {detail_fullscore:g}，取较小者）"
            )
        target_total = round_half_up(sc)

    target_total = max(0, min(round_half_up(detail_fullscore), target_total))

    obj_score = to_float(detail.get("testgrade"), 0.0)
    fixed_other = 0.0
    alloc_qs = []
    for q in qs:
        t = q["type"]
        if t in mts:
            # 已作答 : 未作答 = 5 : 1（整数权重；目标总分接近满分时未作答题也会分到分，这是「命中目标总分」语义的固有结果）
            w = 5 if q["answered"] else 1
            alloc_qs.append({"id": q["id"], "max": q["max_score"], "weight": w})
        elif t in obj_types:
            continue  # 客观题得分已由 testgrade 汇总，不重复累加
        elif is_nonscore(t):
            continue
        else:
            if is_graded_score(q["myscore"]):
                fixed_other += to_float(q["myscore"], 0.0)

    fixed_sum = obj_score + fixed_other
    sub_target_raw = round_half_up(target_total - fixed_sum)
    sub_target = max(0, sub_target_raw)
    alloc_map, actual_sub, clamped = C.allocate_scores(alloc_qs, sub_target)

    targets = {}
    for q in qs:
        qid = q["id"]
        if qid in alloc_map:
            desired = alloc_map[qid]
            cur_scored = is_graded_score(q["myscore"])
            if include_unchanged or not cur_scored or abs(to_float(q["myscore"]) - desired) > 1e-6:
                targets[qid] = desired

    expected_total = round(fixed_sum + actual_sub, 2)
    info = {
        "mode": "target_total",
        "target_total_requested": target_total,
        "expected_total": expected_total,
        "detail_fullscore": detail_fullscore,
        "bound": bound,
        "fixed_objective_and_kept_score": round(fixed_sum, 2),
        "alloc_sub_target": sub_target,
        "clamped": bool(clamped or sub_target_raw < 0),
    }
    return targets, info
