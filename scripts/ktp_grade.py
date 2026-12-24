#!/usr/bin/env python3
"""课堂派通用打分执行器（按教师评分标准产出的计划 JSON 执行）。

安全铁律（脚本硬编码，不可绕过）：
1. 默认 dry-run：不加 --execute 绝不发送任何写请求（也不发送强制收卷）。
2. 绝不批改未发布草稿（ispublish == '0'）；发布状态无法确认时同样拒绝（绝不默认放行）；
   绝不调用 变更已交/打回/结束测试/推送平时成绩 接口。
3. 全量预检通过后才执行任何打分：学生匹配唯一（重名报错）、分数在 [0, 满分] 内
   （作业按作业满分；互动/测试按全部计分题满分之和，超出即报错而非静默截断）、未交默认只允许打 0 分。
4. 个人作业改分必须先 giveScoreBat 再 giveComment（giveScoreBat 会清空 tcomment）：
   - 若计划未给新评语但该生原 tcomment 非空，改分后自动写回原评语，绝不弄丢评语；
   - 只改评语（分未变）时只调 giveComment，不动分数。
5. 强制收卷仅在 options.collect_before=true 或 --collect 明确授权时执行（互动 collectInteractStep / 测试 collectTestpaper）。
   互动答题与测试无教师文字评语栏，计划里的 comment 会被忽略并在报告中提示一次。
6. 互动/测试打分按题写入并按 id 对齐回读，未达标题自动补写（最多 3 轮），最终核对已批状态。
7. 执行前后对比未列入本次写入的学生/小组快照，自动审计范围外分数/评语零改动。

退出码：0 成功；2 致命错误（含安全拦截）；3 预检未通过（未写入任何分数；但计划要求收卷且已通过收卷前预检时，收卷已执行）；
4 已执行但有未达预期项（写入核对失败、范围外被改动、或有学生未被平台标为已批）。
"""
import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ktp_common as C  # noqa: E402
import ktp_ops as O  # noqa: E402


# ---------------------------------------------------------------------------
# 计划加载与归一化
# ---------------------------------------------------------------------------
def load_plans(paths):
    plans = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, list):
            plans.extend(obj)
        elif isinstance(obj, dict):
            plans.append(obj)
        else:
            raise C.KtpError(f"计划文件格式错误（应为对象或对象数组）: {p}")
    return plans


def merge_plans(plans):
    if not plans:
        raise C.KtpError("未提供有效计划（--plan）")
    act = {}
    options = {}
    students = []
    groups = []
    for pl in plans:
        a = pl.get("activity") or {}
        for k in ("type", "id", "courseid"):
            if a.get(k):
                if act.get(k) and str(act[k]) != str(a[k]):
                    raise C.KtpError(f"多份计划的 activity.{k} 不一致: {act[k]} vs {a[k]}")
                act[k] = a[k]
        options.update(pl.get("options") or {})
        students.extend(pl.get("students") or [])
        groups.extend(pl.get("groups") or [])
    return {"activity": act, "options": options, "students": students, "groups": groups}


def _norm_match_fields(entry):
    """从计划条目中兼容提取匹配条件 {uid?, stno?, name?}。"""
    m = entry.get("match")
    if isinstance(m, str):
        m = {"key": m}
    m = dict(m or {}) if isinstance(m, dict) else {}
    out = {}
    for src_keys, dst in ((("uid", "studentid", "id"), "uid"), (("stno", "student_number"), "stno"), (("name", "username"), "name")):
        for sk in src_keys:
            v = m.get(sk)
            if v is None or str(v).strip() == "":
                v = entry.get(sk)
            if v is not None and str(v).strip() != "":
                out[dst] = str(v).strip()
                break
    # 支持 {"match": "学号字符串"} 形式：交给外部按 stno/uid/name 顺序匹配
    if not out and isinstance(m.get("key"), str):
        out["key"] = m["key"].strip()
    return out


def resolve_student(rows, match, kind):
    """在白名单 rows 中唯一匹配学生。返回 (row_or_None, err_or_None)。"""
    uid = match.get("uid")
    stno = match.get("stno")
    name = match.get("name")
    generic = match.get("key")

    def by_pred(pred):
        return [r for r in rows if pred(r)]

    if uid:
        c = by_pred(lambda r: str(r.get("uid")) == uid)
        if len(c) == 1:
            return c[0], None
        return None, f"uid={uid} 在学生列表中不存在（共匹配 {len(c)} 人）"
    if stno:
        c = by_pred(lambda r: str(r.get("stno")) == stno)
        if len(c) == 1:
            return c[0], None
        return None, f"学号 stno={stno} 匹配到 {len(c)} 人（应为 1 人），请核对"
    if generic:
        c = by_pred(lambda r: str(r.get("stno")) == generic or str(r.get("uid")) == generic)
        if len(c) == 1:
            return c[0], None
        if len(c) > 1:
            return None, f"标识「{generic}」匹配多人"
        c = by_pred(lambda r: str(r.get("username")) == generic)
        if len(c) == 1:
            return c[0], None
        if len(c) > 1:
            opts = ", ".join(f"{x['username']}(学号{x.get('stno')},uid={x['uid']})" for x in c)
            return None, f"姓名「{generic}」重名 {len(c)} 人，必须改用学号 stno 或 uid 指定：{opts}"
        return None, f"未找到学生「{generic}」"
    if name:
        c = by_pred(lambda r: str(r.get("username")) == name)
        if len(c) == 1:
            return c[0], None
        if len(c) > 1:
            opts = ", ".join(f"{x['username']}(学号{x.get('stno')},uid={x['uid']})" for x in c)
            return None, f"姓名「{name}」重名 {len(c)} 人，必须改用学号 stno 或 uid 指定：{opts}"
        return None, f"姓名「{name}」在学生列表中不存在（若未交卷请确认是否需要 collect_before 收卷）"
    return None, f"条目缺少可匹配的 uid/stno/name: {match}"


# ---------------------------------------------------------------------------
# 拉取各类活动的学生列表并记录快照
# ---------------------------------------------------------------------------
def fetch_rows_for_kind(client, kind, activity_id, courseid):
    if kind == "homework":
        return O.list_homework_students(client, activity_id)
    if kind == "interact":
        return O.list_interact_students(client, activity_id)
    if kind == "testpaper":
        return O.list_testpaper_students(client, activity_id, courseid)
    raise C.KtpError(f"fetch_rows_for_kind 不适用 {kind}")


def rows_snapshot(rows, kind):
    snap = {}
    for r in rows:
        uid = str(r["uid"])
        if kind == "homework":
            snap[uid] = (str(r.get("grade")), str(r.get("tcomment") or ""))
        elif kind == "interact":
            snap[uid] = (str(r.get("lastgrade")), str(r.get("state")))
        elif kind == "testpaper":
            snap[uid] = (str(r.get("lastgrade")), str(r.get("state")))
    return snap


def _precheck_before_collect(client, kind, activity_id, courseid, plan, popts, meta):
    """收卷前的只读预检：名单能否匹配、有无重复、分数粗范围、blank_score 范围。不拉答卷详情。
    收卷是不可逆的班级级写操作，必须排在这些最便宜的校验之后。"""
    errs = []
    entries = plan.get("students") or []
    if not entries:
        return ["students 计划为空，没有需要批改的学生。"]
    fs = C.to_float(meta.get("fullscore"), 0.0)
    bs = popts.get("blank_score")
    if bs is not None:
        try:
            bsf = float(bs)
            if not math.isfinite(bsf) or bsf < 0 or (fs > 0 and bsf > fs):
                errs.append(f"options.blank_score={bs} 非法：必须是 0~满分（{fs:g}）之间的数字。")
        except Exception:
            errs.append(f"options.blank_score={bs} 非数字。")
    try:
        rows = fetch_rows_for_kind(client, kind, activity_id, courseid)
    except Exception as e:
        return [f"收卷前无法读取学生名单：{C.redact(str(e))}"]
    seen = set()
    for entry in entries:
        match = _norm_match_fields(entry)
        row, err = resolve_student(rows, match, kind)
        if err or row is None:
            errs.append(f"{err}（match={match}）")
            continue
        if row["uid"] in seen:
            errs.append(f"同一学生 {row['username']}(uid={row['uid']}) 在计划中重复出现，请合并为一条。")
            continue
        seen.add(row["uid"])
        if entry.get("percent") is not None:
            pct = C.to_float(entry.get("percent"), None)
            if pct is None or pct < 0 or pct > 100:
                errs.append(f"{row['username']} percent 必须在 0~100 之间: {entry.get('percent')}")
        elif entry.get("score") is not None and not entry.get("questions"):
            sc = C.to_float(entry.get("score"), None)
            if sc is None or sc < 0 or (fs > 0 and sc > fs):
                errs.append(f"{row['username']} score={entry.get('score')} 非法或超过活动满分 {fs:g}")
    return errs


# ---------------------------------------------------------------------------
# 打分写入函数
# ---------------------------------------------------------------------------
def score_to_str(v):
    f = float(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return str(round(f, 2))


def exec_homework_student(client, homeworkid, row, entry, opts, force_write):
    """执行单个学生作业打分。返回结果记录 dict。"""
    uid = row["uid"]
    old_score = row.get("score_num")
    old_comment = row.get("tcomment") or ""
    comment_given = "comment" in entry and entry.get("comment") is not None
    new_comment = str(entry.get("comment")) if comment_given else None
    target_score = entry["_score_norm"]
    only_ungraded = opts.get("only_ungraded", False)

    if only_ungraded and row["is_graded"] and not force_write:
        return {"uid": uid, "username": row["username"], "status": "skipped", "reason": "已批且 only_ungraded=true"}

    score_differs = (old_score is None) or abs(to_float_val(old_score) - target_score) > 1e-6
    comment_differs = comment_given and (new_comment != old_comment)

    do_score = score_differs or force_write
    do_comment = comment_differs or (force_write and comment_given)

    # 若计划没给 comment 但要改分，原评语非空则自动保留写回（防 giveScoreBat 清空）
    preserve_comment = old_comment if (do_score and not comment_given and old_comment) else None

    if not do_score and not do_comment and not force_write:
        return {"uid": uid, "username": row["username"], "status": "unchanged", "grade": old_score,
                "tcomment": old_comment}
    try:
        if do_score:
            # 铁律：先 giveScoreBat
            client.post("ReviewApi/giveScoreBat", {
                "homeworkid": str(homeworkid), "students": str(uid), "score": score_to_str(target_score),
            })
            # 再补评语（新评语优先，否则恢复原评语）
            cm_to_write = new_comment if new_comment else preserve_comment
            if cm_to_write:
                client.post("ReviewApi/giveComment", {
                    "homeworkid": str(homeworkid), "studentid": str(uid), "comment": cm_to_write,
                })
        elif do_comment:
            # 只改评语时绝不调 giveScoreBat
            client.post("ReviewApi/giveComment", {
                "homeworkid": str(homeworkid), "studentid": str(uid), "comment": new_comment or "",
            })

        # 回读核对（重试防服务端最终一致性延迟；单次读取异常不中断，3 次都读不到才判失败）
        if comment_given:
            expected_comment = new_comment or ""      # 计划给了评语（含空串=显式清空）就以它为准
        elif do_score:
            expected_comment = preserve_comment or ""  # giveScoreBat 会清空评语：没给新评语时应只剩写回的原评语
        else:
            expected_comment = old_comment
        g_ok = c_ok = ms_ok = False
        g = mstatus = tcomment = None
        read_ok = False
        for attempt in range(3):
            try:
                d = O.get_homework_detail(client, homeworkid, uid)
                mstatus = str(d.get("mstatus"))
                g = d.get("grade")
                tcomment = d.get("tcomment") or ""
            except Exception:
                time.sleep(0.6 * (attempt + 1))
                continue
            read_ok = True
            if do_score:
                g_ok = C.is_graded_score(g) and abs(to_float_val(g) - target_score) < 1e-4
            else:
                g_ok = (old_score is None) or (C.is_graded_score(g) and abs(to_float_val(g) - old_score) < 1e-4)
            c_ok = (tcomment == expected_comment)
            ms_ok = (mstatus == "2")
            if g_ok and c_ok and ms_ok:
                break
            time.sleep(0.6 * (attempt + 1))
        if not read_ok:
            return {"uid": uid, "username": row["username"], "status": "verify_failed", "verified": False,
                    "error": "写入后回读作业详情连续 3 次失败，无法确认结果，请重跑核对",
                    "expected_grade": target_score, "expected_comment": expected_comment}
        verified = bool(g_ok and c_ok and ms_ok)
        return {
            "uid": uid, "username": row["username"], "status": "ok" if verified else "verify_mismatch",
            "verified": verified, "grade": g, "mstatus": mstatus, "tcomment": tcomment,
            "expected_grade": target_score, "expected_comment": expected_comment,
        }
    except Exception as e:
        return {"uid": uid, "username": row["username"], "status": "error", "error": C.redact(str(e))}


def _brief_alloc_info(info):
    d = {"mode": info.get("mode")}
    if "expected_total" in info:
        d["expected_total"] = info["expected_total"]
        d["clamped"] = info["clamped"]
    return d


def to_float_val(v):
    return float(str(v).strip())


def exec_group(client, homeworkid, group_row, g_entry, opts, force_write):
    gid = group_row["groupid"]
    comment = g_entry.get("comment")
    score_all = g_entry.get("score")
    member_scores = g_entry.get("member_scores") or {}

    try:
        d0 = O.get_group_homework_detail(client, homeworkid, gid)
        members0 = d0.get("studentList") or []

        # 若设置了 only_ungraded 且全组已批 -> 跳过
        if opts.get("only_ungraded") and str(d0.get("mstatus")) == "2" and not force_write:
            return {"groupid": gid, "status": "skipped", "reason": "已批且 only_ungraded=true"}

        did_any = False
        # 1) 先给分：全组统一分给分（不传 studentid），或指定成员给分
        if score_all is not None:
            client.post("ReviewGroupApi/giveScore", {
                "homeworkid": str(homeworkid), "groupid": str(gid), "score": score_to_str(score_all),
            })
            did_any = True
        for mkey, mscore in member_scores.items():
            # 在成员中匹配学号或 uid
            target_uid = None
            for m in members0:
                mu = str(m.get("uid") or m.get("id") or "")
                if str(mkey) in (mu, str(m.get("stno") or "")):
                    target_uid = mu
                    break
            if not target_uid:
                raise C.KtpError(f"小组 {gid} 内未找到成员 {mkey}（member_scores 键需为组内成员学号或 uid）")
            client.post("ReviewGroupApi/giveScore", {
                "homeworkid": str(homeworkid), "groupid": str(gid),
                "studentid": str(target_uid), "score": score_to_str(mscore),
            })
            did_any = True
        # 2) 后写组评语：有新评语写新的；没给新评语但动了分数时把原评语写回（防止 giveScore 清空组评语）
        old_comment = d0.get("tcomment") or ""
        expected_comment = old_comment
        if comment is not None:
            expected_comment = str(comment)
            client.post("ReviewGroupApi/giveComment", {
                "homeworkid": str(homeworkid), "groupid": str(gid), "comment": expected_comment,
            })
        elif did_any and old_comment:
            client.post("ReviewGroupApi/giveComment", {
                "homeworkid": str(homeworkid), "groupid": str(gid), "comment": old_comment,
            })
        if not did_any and comment is None:
            return {"groupid": gid, "status": "unchanged"}

        # 3) 回读核对
        d1 = O.get_group_homework_detail(client, homeworkid, gid)
        ms1 = d1.get("studentList") or []
        member_check = {}
        all_ok = ((d1.get("tcomment") or "") == expected_comment)
        for m in ms1:
            mu = str(m.get("uid") or m.get("id") or "")
            mg = m.get("grade")
            exp_g = None
            if score_all is not None:
                exp_g = float(score_all)
            # 若该成员在 member_scores 指定了单独分，以其为准
            for mkey, mscore in member_scores.items():
                if str(mkey) in (mu, str(m.get("stno") or "")):
                    exp_g = float(mscore)
            ok = True if exp_g is None else (C.is_graded_score(mg) and abs(to_float_val(mg) - exp_g) < 1e-4)
            member_check[mu] = {"grade": mg, "expected": exp_g, "ok": ok}
            if not ok:
                all_ok = False
        return {
            "groupid": gid, "status": "ok" if all_ok else "verify_mismatch",
            "verified": bool(all_ok), "mstatus": str(d1.get("mstatus")),
            "tcomment": d1.get("tcomment") or "", "members": member_check,
        }
    except Exception as e:
        return {"groupid": gid, "status": "error", "error": C.redact(str(e))}


def _is_all_blank_detail(det):
    """判断答卷是否全部题目均未作答（投票/段落说明等非计分题 answered 为 None 不计入）。"""
    qs = det.get("questions") or []
    scored_flags = [q.get("answered") for q in qs if q.get("answered") is not None]
    if not scored_flags:
        return False
    return not any(scored_flags)


def exec_qa_student(client, scene, activity_id, courseid, row, entry, meta, opts, force_write):
    """互动/测试按学生给分（内部逐题串行写 + 多轮回读自愈合）。"""
    uid = row["uid"]
    if opts.get("only_ungraded") and row["is_graded"] and not force_write:
        return {"uid": uid, "username": row["username"], "status": "skipped", "reason": "已批且 only_ungraded=true"}
    if scene == "testpaper" and not row.get("is_submitted", True):
        return {"uid": uid, "username": row["username"], "status": "skipped_unsubmitted", "reason": "未交卷（未授权收卷或收卷后仍未交）"}

    try:
        det = O.fetch_questions_detail(client, scene, activity_id, courseid, uid)
        is_blank_sub = _is_all_blank_detail(det)
        if opts.get("blank_score") is not None and not entry.get("questions") and is_blank_sub:
            entry = dict(entry)
            entry["score"] = opts["blank_score"]
            entry.pop("percent", None)
        # 未批学生必须写全部计划题以触发已批状态流转；已批学生只写与目标不同的题
        need_all = (not row["is_graded"]) or force_write
        targets, info = O.compute_question_targets(
            scene, det, entry, meta.get("fullscore") or row.get("fullscore") or 0,
            options=opts, manual_types=opts.get("manual_types"), include_unchanged=need_all,
        )
        if not targets and row["is_graded"] and not force_write:
            # 已批且每题目标分都与现状一致：无需任何写入
            return {"uid": uid, "username": row["username"], "status": "unchanged", "verified": True,
                    "is_blank_submission": bool(is_blank_sub), "question_targets": {},
                    "questions_written_planned": 0, "rounds": 0, "state_after": str(row.get("state") or ""),
                    "lastgrade": row.get("lastgrade")}
        # 显式按题给分时，若学生未批且给的题不足使服务端判已批，至少确保写的题执行
        path = "ReviewInteractApi/giveSubjectScore" if scene == "interact" else "ReviewTestpaperApi/giveSubjectScore"
        pending = dict(targets)
        final_detail = det
        rounds_used = 0
        for r in range(1, 4):
            rounds_used = r
            if not pending:
                break
            for qid, val in list(pending.items()):
                payload = {"subjectid": str(qid), "studentid": str(uid), "score": score_to_str(val)}
                if scene == "testpaper":
                    payload["courseid"] = str(courseid or "")
                client.post(path, payload)
                time.sleep(0.04)
            # 服务端按题写分后成绩字段有短暂刷新延迟，稍候再回读可减少无效补写
            time.sleep(0.25)
            # 回读核对（按 q.id 对齐，不依赖 lists 顺序）
            final_detail = O.fetch_questions_detail(client, scene, activity_id, courseid, uid)
            qmap = {q["id"]: q for q in final_detail["questions"]}
            still_bad = {}
            for qid, val in pending.items():
                q = qmap.get(qid)
                ms = q["myscore"] if q else None
                if (not q) or (not C.is_graded_score(ms)) or abs(to_float_val(ms) - float(val)) > 1e-4:
                    still_bad[qid] = val
            pending = still_bad
            if pending:
                time.sleep(0.5 * r)

        verified_questions = (len(pending) == 0)
        state_after = str(final_detail.get("state") or "")
        # 重新拉列表确认 state==2（gradeInfo.state 或 search 列表 state）
        st_ok = True
        if scene == "interact":
            # gradeInfo.state 为 '2' 即已批；部分场景 gradeInfo 未返回 state，再查列表确认
            if state_after != "2":
                time.sleep(0.4)
                st_list = O.list_interact_students(client, activity_id)
                st_row = next((x for x in st_list if x["uid"] == uid), None)
                state_after = st_row["state"] if st_row else state_after
            st_ok = (state_after == "2")
        else:
            st_list = O.list_testpaper_students(client, activity_id, courseid)
            st_row = next((x for x in st_list if x["uid"] == uid), None)
            if st_row is not None:
                state_after = st_row["state"]
            st_ok = (state_after == "2")

        total_check = None
        lastgrade_after = final_detail.get("lastgrade")
        if info.get("mode") == "target_total" and lastgrade_after is not None and not info.get("clamped"):
            diff = abs(to_float_val(lastgrade_after) - info["expected_total"])
            total_check = {"expected_total": info["expected_total"], "actual_lastgrade": lastgrade_after, "diff": round(diff, 3)}

        # 按题给分只覆盖了部分手动题时，平台不会把该生置为已批：这不是写入失败，但要如实记录
        state_note = None
        if not st_ok and verified_questions and (info.get("ungraded_manual_left") or []):
            state_note = f"仍有 {len(info['ungraded_manual_left'])} 道手动题未给分，平台未把该生标为已批"
        all_ok = verified_questions and (st_ok or state_note is not None)
        qmap_final = {q["id"]: q for q in final_detail["questions"]}
        actual_map = {qid: (qmap_final[qid]["myscore"] if qid in qmap_final else None) for qid in targets}
        result = {
            "uid": uid, "username": row["username"], "status": "ok" if all_ok else "verify_mismatch",
            "verified": all_ok, "is_blank_submission": bool(is_blank_sub), "question_targets": targets, "question_myscore_after": actual_map,
            "questions_written_planned": len(targets), "rounds": rounds_used,
            "unresolved_questions": pending, "state_after": state_after, "lastgrade": lastgrade_after,
            "total_check": total_check, "alloc_info": _brief_alloc_info(info),
        }
        if state_note:
            result["state_note"] = state_note
        return result
    except Exception as e:
        return {"uid": uid, "username": row["username"], "status": "error", "error": C.redact(str(e))}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description="课堂派通用打分执行器（默认 dry-run，--execute 才写入）")
    p.add_argument("--plan", action="append", required=True, help="打分计划 JSON 路径（可多次指定合并分批计划）")
    p.add_argument("--url", help="活动链接（用于补齐定位与 origin）")
    p.add_argument("--origin", help="平台前端地址")
    p.add_argument("--api-base", help="API 根地址（可选）")
    p.add_argument("--token", help="token（推荐环境变量 KTP_TOKEN 或缓存）")
    p.add_argument("--token-file", help="token 文件路径")
    p.add_argument("--kind", choices=list(O.VALID_KINDS) + ["auto"], default="auto", help="活动类型（默认以计划/链接为准）")
    p.add_argument("--id", help="活动 ID（默认取计划 activity.id）")
    p.add_argument("--courseid", help="课程 ID")
    p.add_argument("--execute", action="store_true", help="真正写入分数/评语（不加则仅 dry-run 预览）")
    p.add_argument("--force-write", action="store_true", help="即使分数与评语和当前一致也强制执行写入链路（测试/刷新用）")
    p.add_argument("--only-ungraded", action="store_true", help="跳过服务端已批的学生（不覆盖已批成绩）")
    p.add_argument("--collect", action="store_true", help="授权在打分前强制全班收卷（仅互动答题/测试；效果等同于计划 options.collect_before=true）")
    p.add_argument("--workers", type=int, default=3, help="同时处理的学生并发数（默认 3，最大 6；同一学生内部严格串行）")
    p.add_argument("--report", help="将完整报告写入 JSON 文件路径")
    args = p.parse_args()

    execute = bool(args.execute)
    try:
        plans = load_plans(args.plan)
        plan = merge_plans(plans)
        popts = plan.get("options") or {}
        if args.only_ungraded:
            popts["only_ungraded"] = True
        if args.collect:
            popts["collect_before"] = True

        act_in = plan.get("activity") or {}
        kind = args.kind if args.kind != "auto" else (act_in.get("type") or None)
        activity_id = args.id or act_in.get("id")
        if not activity_id and not args.url:
            raise C.KtpError("计划中缺少 activity.id（活动 ID），且未通过 --id 或 --url 提供。")
        courseid = args.courseid or act_in.get("courseid")

        ui = C.parse_courseware_url(args.url) if args.url else {}
        origin = args.origin or ui.get("origin") or popts.get("origin")
        client = C.resolve_client(origin=origin, api_base=args.api_base, token=args.token, token_file=args.token_file)

        meta = O.resolve_target_activity(
            client, kind=kind, activity_id=activity_id,
            courseid=courseid or ui.get("courseid"), name=None, url=args.url,
        )
        kind = meta["kind"]
        activity_id = meta["id"]
        courseid = str(meta.get("courseid") or courseid or ui.get("courseid") or "")

        # 硬安全门 1：未发布草稿永不批改；发布状态无法确认时同样拒绝（绝不默认放行）
        if meta.get("is_published") is not True:
            if meta.get("is_published") is False:
                raise C.KtpError(f"安全拦截：活动「{meta.get('title')}」尚未发布（ispublish=0），脚本拒绝给未发布草稿打分。")
            raise C.KtpError(
                f"安全拦截：无法确认活动（id={activity_id}）是否已发布——没能在课程活动列表里找到它，或列表读取失败。"
                "脚本不会给发布状态不明的活动打分；请提供带 courseid 的 --url 或 --courseid 后重试。"
            )
        # 硬安全门 2：小组作业计划不能用在个人作业上
        if kind == "group_homework" and meta.get("hw_type") not in (None, "1"):
            raise C.KtpError(
                f"活动「{meta.get('title')}」是个人作业（type={meta.get('hw_type')}），不是小组作业；"
                "请把计划 activity.type 改为 homework 并改用 students 数组。"
            )
        if kind == "testpaper" and not courseid:
            raise C.KtpError("测试/考试打分需要 courseid（用于接口参数与定位），请提供 --courseid 或带 courseid 的 --url。")
        if courseid:
            meta["courseid"] = courseid

        warnings = []
        url_aid = ui.get("stepid") or ui.get("testpaperid") or ui.get("homeworkId") or ui.get("contentid")
        if url_aid and activity_id and str(url_aid) != str(activity_id):
            warnings.append(
                f"--url 指向的活动 ID（{url_aid}）与计划/--id 的活动 ID（{activity_id}）不一致，已按计划/--id 执行；请确认没有拿错计划。"
            )
        report = {
            "mode": "EXECUTE" if execute else "DRY-RUN",
            "activity": {"kind": kind, "id": activity_id, "title": meta.get("title"), "courseid": courseid, "fullscore": meta.get("fullscore")},
            "options": {k: v for k, v in popts.items() if k != "token"},
        }

        # 强制收卷（仅互动/测试，execute + collect_before）
        # 收卷是不可逆的班级级写操作：先做不依赖答卷的预检（名单匹配、重复、分数粗范围），
        # 预检不过就不收卷；收卷后若详细预检仍不过，报告如实写明「已收卷、未打分」。
        collect_report = None
        collected = False
        if kind in ("interact", "testpaper") and popts.get("collect_before"):
            if execute:
                pre_errors = _precheck_before_collect(client, kind, activity_id, courseid, plan, popts, meta)
                if pre_errors:
                    report["collect_report"] = {"dry_run_only": True, "will_collect": True, "blocked_by_precheck": True}
                    report["errors"] = pre_errors
                    report["warnings"] = warnings
                    report["ok"] = False
                    report["message"] = "收卷前预检未通过：未执行强制收卷，也未写入任何分数。请修正 errors 后重试。"
                    _emit(report, args.report, execute_started=False)
                    sys.exit(3)
                before_ov = None
                if kind == "interact":
                    before_ov = O.get_interact_overview(client, activity_id)
                    client.post("ReviewInteractApi/collectInteractStep", {"stepid": activity_id, "courseid": courseid})
                    time.sleep(1.2)
                    after_ov = O.get_interact_overview(client, activity_id)
                    collect_report = {"type": "interact", "before_overview": before_ov, "after_overview": after_ov}
                    if C.to_float(after_ov.get("noHandup"), 0) > 0:
                        warnings.append(f"强制收卷后仍有 noHandup={after_ov.get('noHandup')} 人未交（可能已被禁考或网络延迟）。")
                else:
                    client.post("ReviewTestpaperApi/collectTestpaper", {"testpaperid": activity_id, "courseid": courseid})
                    time.sleep(1.2)
                    collect_report = {"type": "testpaper", "message": "已调用全班强制收卷接口 ReviewTestpaperApi/collectTestpaper"}
                collected = True
            else:
                pending_count = None
                if kind == "interact":
                    ov = O.get_interact_overview(client, activity_id)
                    pending_count = int(C.to_float(ov.get("noHandup"), 0))
                    collect_report = {"dry_run_only": True, "will_collect_interact": True, "current_noHandup": pending_count,
                                      "warning": "若加 --execute 将执行强制全班收卷：所有未交/未参与学生会被系统生成空白已交卷！"}
                else:
                    stus_now = O.list_testpaper_students(client, activity_id, courseid)
                    unsub = sum(1 for s in stus_now if not s["is_submitted"])
                    collect_report = {"dry_run_only": True, "will_collect_testpaper": True, "current_unsubmitted_in_list": unsub,
                                      "warning": "若加 --execute 将执行强制全班收卷（collectTestpaper）！"}
        report["collect_report"] = collect_report

        results = []
        errors = []

        # ------------------------------------------------------------------
        # 小组作业
        # ------------------------------------------------------------------
        if kind == "group_homework":
            if plan.get("students"):
                errors.append("小组作业请使用 groups 数组（不要用 students，避免组内成员评语互相覆盖）。")
            groups_now = O.list_group_homework_groups(client, activity_id)
            snap_before = {g["groupid"]: (str(g.get("grade")), str(g.get("tcomment") or "")) for g in groups_now}
            g_entries = plan.get("groups") or []
            if not g_entries and not errors:
                raise C.KtpError("groups 计划为空，没有需要批改的小组。")

            planned = []  # (group_row, g_entry)
            seen_gids = set()
            # 满分取自作业自身信息；取不到就拒绝，避免无上限写入
            fs = C.to_float(meta.get("fullscore"), 0.0)
            if fs <= 0:
                errors.append("无法获取该作业的满分，为防止超满分写入，整批拒绝执行。")
            for g in g_entries:
                gid = g.get("groupid") or (g.get("match") or {}).get("groupid")
                gname = g.get("group_name") or (g.get("match") or {}).get("group_name")
                cands = [x for x in groups_now if (gid and str(x["groupid"]) == str(gid)) or (gname and str(x["group_name"]) == str(gname))]
                if len(cands) != 1:
                    errors.append(f"小组定位失败（groupid={gid}, group_name={gname}）：匹配到 {len(cands)} 个小组。")
                    continue
                grow = cands[0]
                if grow["groupid"] in seen_gids:
                    errors.append(f"小组重复出现在计划中: groupid={grow['groupid']}")
                    continue
                seen_gids.add(grow["groupid"])
                # 分数边界校验
                sc = g.get("score")
                if sc is not None:
                    try:
                        scf = float(sc)
                        if not math.isfinite(scf) or scf < 0 or (fs > 0 and scf > fs):
                            errors.append(f"小组 {grow['group_name'] or grow['groupid']} score={sc} 超出 [0, {fs:g}]")
                    except Exception:
                        errors.append(f"小组 score 非数字: {sc}")
                ms = g.get("member_scores") or {}
                for mk, mv in ms.items():
                    try:
                        mvf = float(mv)
                        if not math.isfinite(mvf) or mvf < 0 or (fs > 0 and mvf > fs):
                            errors.append(f"小组成员 {mk} 分数 {mv} 超出 [0, {fs:g}]")
                    except Exception:
                        errors.append(f"小组成员分数非数字: {mk}={mv}")
                planned.append((grow, g))

            report["errors"] = errors
            report["warnings"] = warnings
            report["preview"] = [
                {"groupid": gr["groupid"], "group_name": gr.get("group_name"), "is_graded": gr.get("is_graded"),
                 "old_grade": gr.get("grade"), "old_comment": gr.get("tcomment"),
                 "new_score_all": ge.get("score"), "member_scores": ge.get("member_scores"), "new_comment": ge.get("comment")}
                for gr, ge in planned
            ]
            if errors:
                report["ok"] = False
                _emit(report, args.report, execute_started=False)
                sys.exit(3)
            if not execute:
                report["ok"] = True
                report["message"] = "DRY-RUN 预检通过：未发送任何写入请求。确认无误后加 --execute 执行。"
                _emit(report, args.report, execute_started=False)
                return

            def run_g(item):
                gr, ge = item
                return exec_group(client, activity_id, gr, ge, popts, args.force_write)

            w = max(1, min(args.workers, 4))
            with ThreadPoolExecutor(max_workers=w) as ex:
                results = list(ex.map(run_g, planned))
            report["results"] = results
            ok_n = sum(1 for r in results if r.get("status") in ("ok", "unchanged", "skipped"))
            # 范围外小组零改动审计：对比写入前后的小组列表（组分数与组评语）
            groups_after = O.list_group_homework_groups(client, activity_id)
            snap_after = {g["groupid"]: (str(g.get("grade")), str(g.get("tcomment") or "")) for g in groups_after}
            touched = {str(r.get("groupid")) for r in results if r.get("status") in ("ok", "verify_mismatch", "error")}
            untouched_changed = [
                {"groupid": gid, "before": before, "after": snap_after.get(gid)}
                for gid, before in snap_before.items()
                if gid not in touched and snap_after.get(gid) != before
            ]
            report["summary"] = {
                "total_planned": len(planned), "ok_or_skipped": ok_n, "problems": len(results) - ok_n,
                "untouched_groups_checked": len(snap_before) - len(touched),
                "untouched_changed_count": len(untouched_changed),
            }
            report["ok"] = (report["summary"]["problems"] == 0 and not untouched_changed)
            if untouched_changed:
                report["untouched_changed_detail"] = untouched_changed[:20]
            report["note"] = "范围外小组未做任何打分或评语写入；审计依据小组列表接口返回的组分数与组评语字段。"
            _emit(report, args.report, execute_started=True)
            if not report["ok"]:
                sys.exit(4)
            return

        # ------------------------------------------------------------------
        # 个人作业 / 互动答题 / 测试考试
        # ------------------------------------------------------------------
        rows = fetch_rows_for_kind(client, kind, activity_id, courseid)
        snap_before = rows_snapshot(rows, kind)
        s_entries = plan.get("students") or []
        if not s_entries:
            raise C.KtpError("students 计划为空，没有需要批改的学生。")

        fs = C.to_float(meta.get("fullscore"), 0.0)
        if kind == "homework" and fs <= 0:
            raise C.KtpError("无法获取该作业的满分，为防止超满分写入，拒绝执行。")
        allow_dec = bool(popts.get("allow_decimal", False))
        allow_unsub_zero = bool(popts.get("allow_unsubmitted_zero", True))
        allow_unsub_nonzero = bool(popts.get("allow_unsubmitted_nonzero", False))
        skip_missing = bool(popts.get("skip_missing", False))
        if kind in ("interact", "testpaper") and popts.get("blank_score") is not None:
            bs = popts.get("blank_score")
            try:
                bsf = float(bs)
            except Exception:
                bsf = None
            if bsf is None or not math.isfinite(bsf) or bsf < 0 or (fs > 0 and bsf > fs):
                raise C.KtpError(f"options.blank_score={bs} 非法：必须是 0~满分（{fs:g}）之间的数字。")

        planned = []  # (row, entry)
        seen_uids = set()
        comment_ignored_count = 0
        blank_matched_count = 0
        unsubmitted_skip_count = 0

        for entry in s_entries:
            match = _norm_match_fields(entry)
            row, err = resolve_student(rows, match, kind)
            if err or row is None:
                if skip_missing:
                    warnings.append(f"跳过未匹配学生 {match}: {err}")
                    continue
                errors.append(f"{err}（match={match}）")
                continue
            uid = row["uid"]
            if uid in seen_uids:
                errors.append(f"同一学生 {row['username']}(uid={uid}) 在计划中重复出现，请合并为一条，避免覆盖冲突。")
                continue
            seen_uids.add(uid)

            if kind in ("interact", "testpaper"):
                if entry.get("comment"):
                    comment_ignored_count += 1
                if kind == "testpaper" and not row.get("is_submitted", True):
                    # 未交卷的学生没有答卷可批：执行时跳过，预检也不拉答卷（避免无谓的接口报错）
                    unsubmitted_skip_count += 1
                    entry["_score_desc"] = "未交卷（执行时跳过）"
                    planned.append((row, entry))
                    continue
                # 按题给分边界在 compute_question_targets 内校验（dry-run 下也预演一遍确保预检拦截错误）
                try:
                    det = O.fetch_questions_detail(client, kind, activity_id, courseid, uid)
                    eval_entry = entry
                    if popts.get("blank_score") is not None and not entry.get("questions") and _is_all_blank_detail(det):
                        blank_matched_count += 1
                        eval_entry = dict(entry)
                        eval_entry["score"] = popts["blank_score"]
                        eval_entry.pop("percent", None)
                    _, info = O.compute_question_targets(
                        kind, det, eval_entry, meta.get("fullscore") or row.get("fullscore") or 0,
                        options=popts, manual_types=popts.get("manual_types"), include_unchanged=False,
                    )
                    entry["_preview_info"] = info
                    if info.get("clamped"):
                        warnings.append(f"学生 {row['username']} 目标总分受客观题固定分或满分上限约束发生截断：{info}")
                    if info.get("ungraded_manual_left") and not row["is_graded"]:
                        warnings.append(
                            f"学生 {row['username']} 尚未批阅，按题给分只覆盖了部分手动题（还有 {len(info['ungraded_manual_left'])} 道未给分），"
                            "写入后平台可能不会把该生标为已批。"
                        )
                except Exception as e:
                    errors.append(f"学生 {row['username']} 互动/测试计划预检失败: {C.redact(str(e))}")
                    continue
                if eval_entry is not entry:
                    entry["_score_desc"] = f"空白卷 -> {eval_entry.get('score')}"
                elif entry.get("questions"):
                    entry["_score_desc"] = "explicit_questions"
                elif entry.get("percent") is not None:
                    entry["_score_desc"] = f"{entry['percent']}% -> 约 {entry.get('_preview_info', {}).get('target_total_requested')}"
                else:
                    entry["_score_desc"] = eval_entry.get("score")
            else:
                # homework 分数校验
                sc = entry.get("score")
                if sc is None:
                    errors.append(f"作业计划缺少 score: {row['username']}")
                    continue
                try:
                    scf = float(sc)
                except Exception:
                    errors.append(f"{row['username']} score 非数字: {sc}")
                    continue
                if math.isnan(scf) or math.isinf(scf) or scf < 0:
                    errors.append(f"{row['username']} score 非法（负数/NaN）: {sc}")
                    continue
                if fs > 0 and scf > fs:
                    errors.append(f"{row['username']} score={sc} 超过活动满分 {fs:g}")
                    continue
                if not row["is_submitted"] and scf > 0 and not allow_unsub_nonzero:
                    errors.append(f"{row['username']} 当前为未交状态（sumbitState=--），计划分数 {scf:g} 非 0；如需给未交打 0 请给 score=0，确需打非 0 请在 options 设 allow_unsubmitted_nonzero=true。")
                    continue
                if not row["is_submitted"] and scf == 0 and not allow_unsub_zero:
                    errors.append(f"{row['username']} 未交打 0 被 options.allow_unsubmitted_zero=false 禁止。")
                    continue
                if abs(scf - round(scf)) > 1e-6 and not allow_dec:
                    sc_int = int(math.floor(scf + 0.5))
                    warnings.append(f"{row['username']} 分数 {scf} 已按默认整数规则四舍五入为 {sc_int}（如需小数设 options.allow_decimal=true）。")
                    scf = float(sc_int)
                entry["_score_norm"] = scf
            planned.append((row, entry))

        if comment_ignored_count > 0:
            warnings.append(f"互动答题/测试没有教师文字评语栏：计划中有 {comment_ignored_count} 条 comment 已自动忽略，仅按题给分。")
        will_skip_graded = sum(1 for r, _e in planned if popts.get("only_ungraded") and r["is_graded"])
        if will_skip_graded:
            warnings.append(f"options.only_ungraded=true：计划中有 {will_skip_graded} 名学生已批，执行时会被跳过（不覆盖已批成绩）。")
        if unsubmitted_skip_count > 0:
            warnings.append(
                f"测试卷有 {unsubmitted_skip_count} 名学生当前未交卷，执行时会被跳过（不会写任何分数）；"
                "如需给他们打分，请先在平台收卷并授权 collect_before。"
            )
        to_process = len(planned) - will_skip_graded - unsubmitted_skip_count

        report["warnings"] = warnings
        report["errors"] = errors
        report["planned_count"] = len(planned)
        report["will_skip"] = {"already_graded": will_skip_graded, "unsubmitted": unsubmitted_skip_count, "to_process": to_process}
        if popts.get("blank_score") is not None and kind in ("interact", "testpaper"):
            report["blank_score_policy"] = {"blank_score": popts["blank_score"], "matched_all_blank_students": blank_matched_count}
        report["preview_sample"] = [
            {
                "name": r["username"], "stno": r.get("stno"), "old_grade": r.get("grade") if kind == "homework" else r.get("lastgrade"),
                "target": e.get("_score_desc") if kind != "homework" else e.get("_score_norm"),
                "new_comment": e.get("comment"),
            }
            for r, e in planned[:15]
        ]
        if errors:
            report["ok"] = False
            report["message"] = (
                "已执行强制收卷，但预检未通过，未写入任何分数。收卷不可撤销；请修正 errors 后重试。"
                if collected else "预检未通过，未执行任何打分写入。请修正 errors 后重试。"
            )
            _emit(report, args.report, execute_started=False)
            sys.exit(3)
        if not execute:
            report["ok"] = True
            report["message"] = f"DRY-RUN 预检全部通过（计划 {len(planned)} 人，实际待处理 {to_process} 人），未发送任何写入请求。确认后加 --execute 执行。"
            _emit(report, args.report, execute_started=False)
            return

        # 正式执行（学生间受控并发，单生内严格串行）
        def run_one(item):
            row, entry = item
            if kind == "homework":
                return exec_homework_student(client, activity_id, row, entry, popts, args.force_write)
            return exec_qa_student(client, kind, activity_id, courseid, row, entry, meta, popts, args.force_write)

        w = max(1, min(args.workers, 6))
        with ThreadPoolExecutor(max_workers=w) as ex:
            results = list(ex.map(run_one, planned))

        # 事后全量回读审计：范围外学生零改动 + 未交学生提交状态未伪造
        rows_after = fetch_rows_for_kind(client, kind, activity_id, courseid)
        snap_after = rows_snapshot(rows_after, kind)
        # error 的学生可能部分写入（例如分写上了但评语失败），把 error 的 uid 也归入 touched 避免误报为 untouched 改动：
        touched_final = {str(r.get("uid")) for r in results if r.get("status") in ("ok", "verify_mismatch", "error")}

        untouched_changed = []
        for uid, before_val in snap_before.items():
            if uid in touched_final:
                continue
            if snap_after.get(uid) != before_val:
                untouched_changed.append({"uid": uid, "before": before_val, "after": snap_after.get(uid)})

        # 作业未交保护复查：本次对未交学生打 0 分的，sumbitState 是否仍为 '--'
        unsubmitted_flag_check = []
        if kind == "homework":
            before_map = {r["uid"]: r for r in rows}
            after_map = {r["uid"]: r for r in rows_after}
            for row, entry in planned:
                uid = row["uid"]
                b = before_map.get(uid)
                a = after_map.get(uid)
                if b and a and (not b["is_submitted"]) and entry.get("_score_norm") == 0:
                    still_unsub = (a["submit_state"] == "--")
                    unsubmitted_flag_check.append({"uid": uid, "username": b["username"], "submit_state_after": a["submit_state"], "ok": still_unsub})
        flag_bad = [x for x in unsubmitted_flag_check if not x["ok"]]

        status_counts = {}
        for r in results:
            st = r.get("status", "?")
            status_counts[st] = status_counts.get(st, 0) + 1

        problems = sum(v for k, v in status_counts.items() if k not in ("ok", "unchanged", "skipped", "skipped_unsubmitted"))
        state_not_graded = [
            {"uid": r.get("uid"), "username": r.get("username"), "state_after": r.get("state_after"), "note": r.get("state_note")}
            for r in results if r.get("state_note")
        ]
        report["results"] = results
        report["summary"] = {
            "total_planned": len(planned), "status_counts": status_counts,
            "problems": problems,
            "untouched_people_checked": len(snap_before) - len(touched_final),
            "untouched_changed_count": len(untouched_changed),
            "unsubmitted_zero_flag_ok": len(flag_bad) == 0,
            "state_not_graded_count": len(state_not_graded),
        }
        report["ok"] = (problems == 0 and len(untouched_changed) == 0 and len(flag_bad) == 0)
        report["all_graded"] = len(state_not_graded) == 0
        if untouched_changed:
            report["untouched_changed_detail"] = untouched_changed[:20]
        if state_not_graded:
            report["state_not_graded"] = state_not_graded
            report["message"] = (
                f"所有写入均已核对通过，但有 {len(state_not_graded)} 名学生未被平台标为已批"
                "（按题给分只覆盖了部分手动题），详见 state_not_graded。"
            )
        _emit(report, args.report, execute_started=True)
        if not report["ok"] or state_not_graded:
            sys.exit(4)
    except Exception as e:
        print(json.dumps({"ok": False, "mode": "EXECUTE" if execute else "DRY-RUN", "fatal_error": C.redact(str(e))}, ensure_ascii=False, indent=2))
        sys.exit(2)


def _emit(report, report_path, execute_started):
    if report_path:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    # stdout 精简输出：避免几百人明细刷屏，完整结果已存 report_path 或摘要内
    to_print = dict(report)
    if len(report.get("results", [])) > 40:
        rs = report["results"]
        bad = [r for r in rs if r.get("status") not in ("ok", "unchanged", "skipped", "skipped_unsubmitted")]
        to_print["results_note"] = f"完整 {len(rs)} 条明细已写入 --report 文件" if report_path else "共 %d 条结果（加 --report 保存完整明细）" % len(rs)
        to_print["results"] = bad[:50] if bad else rs[:10]
    print(json.dumps(to_print, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
