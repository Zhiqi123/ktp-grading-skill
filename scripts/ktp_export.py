#!/usr/bin/env python3
"""导出课堂派活动的提交/作答详情供 AI 审阅打分（只读，绝不改成绩）。

设计特点：
- 互动/测试的题干与参考答案只存一份在顶层 questions_meta（因答卷 lists 顺序随机，按 question_id 关联），
  大幅减小导出文件体积，避免重复题干撑爆上下文。
- 不输出含 token 的附件 URL；可用 --with-files 自动下载附件到本地并嵌入提取出的文本供 AI 直接阅读。
- 支持 --offset/--limit 分批导出大班学生，配合多份计划合并打分。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ktp_common as C  # noqa: E402
import ktp_ops as O  # noqa: E402
import ktp_extract as E  # noqa: E402
import ktp_download as D  # noqa: E402


def _download_and_extract(client, meta, uid_or_gid, atts, files_dir, group=False):
    out = []
    os.makedirs(files_dir, exist_ok=True)
    for idx, a in enumerate(atts):
        url = a.get("url")
        if not url:
            continue
        name = D._clean_att_name(a)
        ext = D._clean_ext(name, a.get("ext_type"))
        sub_name = f"{uid_or_gid}_{idx+1}{ext}" if group else f"{uid_or_gid}_{name}"
        # 同一学生/组内重名用序号避免碰撞
        safe_fn = C.sanitize_filename(sub_name, max_len=100)
        fp = os.path.join(files_dir, safe_fn)
        n = 2
        while os.path.exists(fp):
            b, e = os.path.splitext(safe_fn)
            fp = os.path.join(files_dir, f"{b}_{n}{e}")
            n += 1
        info = {"file_name": name, "saved_path": fp, "ext": ext.lstrip("."), "size_expected": C.to_float(a.get("orgin_size"), 0)}
        try:
            data = C.download_bytes(url, client.token, client.origin, api_base=getattr(client, "api_base", None))
            with open(fp, "wb") as f:
                f.write(data)
            ext_res = E.extract_file(fp)
            info["bytes"] = len(data)
            info["text"] = ext_res["text"]
            info["char_count"] = ext_res["char_count"]
            info["latin_words"] = ext_res["latin_words"]
            info["cjk_chars"] = ext_res["cjk_chars"]
            info["extract_method"] = ext_res["method"]
            info["warnings"] = ext_res["warnings"]
        except Exception as e:
            info["error"] = C.redact(str(e))
            info["text"] = ""
            info["warnings"] = ["附件下载未完成，可在本地稍后重试下载；不要在教师评语中写无法打开/解析。"]
        out.append(info)
    return out


def export_homework(client, meta, args):
    rows = O.list_homework_students(client, meta["id"])
    rows, _ = _filter_rows(rows, args, graded_flag=lambda r: r["is_graded"])
    stus = []
    files_root = args.files_dir or (os.path.abspath(args.out) + ".files")
    for r in rows:
        entry = {k: r.get(k) for k in ("uid", "stno", "username", "tag", "is_submitted", "submit_state", "is_late", "is_graded", "grade", "score_num", "tcomment")}
        entry["current_comment"] = r.get("tcomment") or ""
        entry["student_message"] = ""
        entry["files"] = []
        if r["is_submitted"]:
            d = O.get_homework_detail(client, meta["id"], r["uid"])
            entry["student_message"] = C.html_to_text(d.get("comment")) if d.get("comment") else ""
            atts = d.get("attachment") or []
            entry["attachment_count"] = len(atts)
            if args.with_files and atts:
                entry["files"] = _download_and_extract(client, meta, r["stno"] or r["uid"], atts, files_root)
            else:
                entry["files"] = [{"file_name": a.get("name"), "ext": a.get("ext_type"), "size": a.get("size")} for a in atts]
        stus.append(entry)
    return stus, None


def export_group_homework(client, meta, args):
    groups = O.list_group_homework_groups(client, meta["id"])
    out = []
    files_root = args.files_dir or (os.path.abspath(args.out) + ".files")
    for g in groups:
        if args.only_ungraded and g["is_graded"]:
            continue
        d = O.get_group_homework_detail(client, meta["id"], g["groupid"])
        members = [{"uid": str(m.get("uid") or m.get("id") or ""), "stno": str(m.get("stno") or ""),
                    "username": m.get("username") or "", "grade": m.get("grade")} for m in (d.get("studentList") or [])]
        atts = d.get("attachment") or []
        files = []
        if args.with_files and atts:
            files = _download_and_extract(client, meta, f"group_{g['groupid'][-6:]}", atts, files_root, group=True)
        else:
            files = [{"file_name": a.get("name"), "ext": a.get("ext_type"), "size": a.get("size")} for a in atts]
        out.append({
            "groupid": g["groupid"], "group_name": g.get("group_name") or "", "mstatus": str(d.get("mstatus") or g.get("mstatus")),
            "current_comment": d.get("tcomment") or "", "members": members, "files": files,
            "attachment_count": len(atts),
        })
    return out, None


def export_qa(client, meta, args):
    kind = meta["kind"]
    if kind == "interact":
        rows = O.list_interact_students(client, meta["id"])
        unsubmitted = int(C.to_float((O.get_interact_overview(client, meta["id"]) or {}).get("noHandup"), 0))
    else:
        rows = O.list_testpaper_students(client, meta["id"], meta.get("courseid"))
        unsubmitted = sum(1 for r in rows if not r["is_submitted"])
    rows, _ = _filter_rows(rows, args, graded_flag=lambda r: r["is_graded"])

    qmeta_map = {}
    files_root = args.files_dir or (os.path.abspath(args.out) + ".files")
    entries_raw = []

    def fetch_one(r):
        if kind == "testpaper" and not r.get("is_submitted", True):
            return r, None  # 未交卷的学生没有答卷可拉
        det = O.fetch_questions_detail(client, kind, meta["id"], meta.get("courseid"), r["uid"])
        return r, det

    results = O.parallel_map(fetch_one, rows, workers=args.workers)
    for item in results:
        if isinstance(item, Exception):
            entries_raw.append({"error": C.redact(str(item))})
            continue
        r, det = item
        if det is None:
            e = {k: r.get(k) for k in ("uid", "stno", "username", "tag", "state", "is_graded")}
            e.update({"testgrade": r.get("testgrade"), "lastgrade": r.get("lastgrade"),
                      "fullscore": r.get("fullscore") or meta.get("fullscore"), "is_submitted": False, "answers": []})
            entries_raw.append(e)
            continue
        q_ans = []
        for q in det["questions"]:
            qid = q["id"]
            if qid not in qmeta_map:
                qmeta_map[qid] = {
                    "question_id": qid, "sort": q["sort"], "type": q["type"], "type_label": q["type_label"],
                    "max_score": q["max_score"], "is_manual_default": q["is_manual"],
                    "question_text": q["question_text"], "options_text": q["options_text"],
                    "reference_answer": q["reference_answer"],
                }
            ans = {
                "question_id": qid,
                "myscore": q["myscore"],
                "answered": q["answered"],
                "answer_text": q["answer_text"],
            }
            if q.get("answer_attachments"):
                ans["attachment_count"] = len(q["answer_attachments"])
                if args.with_files:
                    ans["files"] = _download_and_extract(client, meta, r["stno"] or r["uid"], q["answer_attachments"], files_root)
            # 若 myanswer 含图片/公式标签，提示 AI 必要时在网页查看原图
            raw_html_indicators = len(q.get("answer_text", "")) == 0 and q["answered"]
            if raw_html_indicators:
                ans["note"] = "作答包含图片/公式/媒体内容（纯文本为空但非空白），如需细看可在平台批阅页查看。"
            q_ans.append(ans)
        q_ans.sort(key=lambda x: qmeta_map.get(x["question_id"], {}).get("sort", 0))
        e = {k: r.get(k) for k in ("uid", "stno", "username", "tag", "state", "is_graded")}
        e.update({"testgrade": det["testgrade"], "lastgrade": det["lastgrade"], "fullscore": r.get("fullscore") or meta.get("fullscore")})
        if kind == "testpaper":
            e["is_submitted"] = r.get("is_submitted", True)
        e["answers"] = q_ans
        entries_raw.append(e)

    qmeta_list = sorted(qmeta_map.values(), key=lambda x: (x["sort"], x["question_id"]))
    for i, q in enumerate(qmeta_list, 1):
        q["index"] = i
    extra = {"unsubmitted_count_hint": unsubmitted}
    return entries_raw, (qmeta_list, extra)


def _filter_rows(rows, args, graded_flag):
    if args.only_ungraded:
        rows = [r for r in rows if not graded_flag(r)]
    if args.students_filter:
        keys = {x.strip() for x in args.students_filter.split(",") if x.strip()}
        rows = [r for r in rows if str(r.get("stno")) in keys or str(r.get("uid")) in keys or str(r.get("username")) in keys]
    total_matched = len(rows)
    start = max(0, args.offset or 0)
    end = start + args.limit if args.limit and args.limit > 0 else None
    return rows[start:end], total_matched


def main():
    p = argparse.ArgumentParser(description="导出活动提交/作答详情供 AI 审阅（只读）")
    p.add_argument("--url", help="活动链接")
    p.add_argument("--origin", help="平台前端地址")
    p.add_argument("--api-base", help="API 根地址（可选）")
    p.add_argument("--token", help="token（推荐用环境变量 KTP_TOKEN 或缓存）")
    p.add_argument("--token-file", help="token 文件路径")
    p.add_argument("--kind", choices=list(O.VALID_KINDS) + ["auto"], default="auto", help="活动类型")
    p.add_argument("--id", help="活动 ID")
    p.add_argument("--name", help="活动名称（配合 --courseid）")
    p.add_argument("--courseid", help="课程 ID")
    p.add_argument("--out", required=True, help="导出 JSON 文件路径")
    p.add_argument("--only-ungraded", action="store_true", help="只导出当前未批的学生/小组")
    p.add_argument("--students-filter", help="只导出匹配的学号/uid/姓名，逗号分隔")
    p.add_argument("--offset", type=int, default=0, help="筛选后跳过前 N 条（分批用）")
    p.add_argument("--limit", type=int, default=0, help="最多导出 N 条（0=全部）")
    p.add_argument("--with-files", action="store_true", help="下载学生附件并提取文本嵌入导出 JSON（便于 AI 直接阅读文件内容）")
    p.add_argument("--files-dir", help="--with-files 时附件保存目录（默认 <out>.files）")
    p.add_argument("--workers", type=int, default=4, help="并发拉取答卷数（默认 4，最大 8）")
    args = p.parse_args()

    try:
        ui = C.parse_courseware_url(args.url) if args.url else {}
        origin = args.origin or ui.get("origin")
        client = C.resolve_client(origin=origin, api_base=args.api_base, token=args.token, token_file=args.token_file)
        kind = None if args.kind in ("auto", None) else args.kind
        meta = O.resolve_target_activity(
            client, kind=kind, activity_id=args.id,
            courseid=args.courseid or ui.get("courseid"), name=args.name, url=args.url,
        )
        meta["courseid"] = meta.get("courseid") or args.courseid or ui.get("courseid")

        # 计算未截断的总匹配数用于分页信息
        if meta["kind"] == "homework":
            all_rows = O.list_homework_students(client, meta["id"])
            _, total_matched = _filter_rows(all_rows, args, lambda r: r["is_graded"])
            students, extra = export_homework(client, meta, args)
        elif meta["kind"] == "group_homework":
            students, extra = export_group_homework(client, meta, args)
            total_matched = len(students)
        else:
            _, total_matched = _filter_rows(
                O.list_interact_students(client, meta["id"]) if meta["kind"] == "interact" else O.list_testpaper_students(client, meta["id"], meta.get("courseid")),
                args, lambda r: r["is_graded"],
            )
            students, extra = export_qa(client, meta, args)

        result = {"activity": meta, "exported_count": len(students), "matched_total": total_matched,
                  "offset": args.offset, "limit": args.limit}
        if meta["kind"] in ("interact", "testpaper") and extra:
            result["questions_meta"] = extra[0]
            result.update(extra[1])
            result["students"] = students
        elif meta["kind"] == "group_homework":
            result["groups"] = students
        else:
            result["students"] = students

        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        print(json.dumps({
            "ok": True, "out": os.path.abspath(args.out), "activity": meta,
            "exported_count": len(students), "matched_total": total_matched,
            "with_files": bool(args.with_files),
            "note": "AI 请读取该 JSON 文件审阅（questions_meta 为题目说明，students[].answers 内 question_id 与之对应），随后生成打分计划并用 ktp_grade.py 先 dry-run 再 --execute。",
        }, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"ok": False, "error": C.redact(str(e))}, ensure_ascii=False))
        sys.exit(2)


if __name__ == "__main__":
    main()
