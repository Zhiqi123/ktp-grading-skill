#!/usr/bin/env python3
"""课堂派提交附件下载与规范归档（支持个人作业、小组作业、互动答题、测试/考试）。

默认命名规则（--mode name-stno）：
- 单文件学生：直接保存为 <目录>/<姓名>-<学号>.<原扩展名>
- 多文件学生：建立 <目录>/<姓名>-<学号>/ 子文件夹，内部保留清晰的原始文件名（同名自动加序号）
小组作业：每个小组一个「<组名>」子文件夹存放小组共享提交文件。
互动答题/测试（若学生无附件但写了文字答案）：默认将文字作答保存为同名 .txt 文件，便于本地整理与阅读（--no-text-answers 关闭）。
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ktp_common as C  # noqa: E402
import ktp_ops as O  # noqa: E402


def _safe_out_dir(path):
    p = os.path.realpath(os.path.expanduser(path))
    home = os.path.realpath(os.path.expanduser("~"))
    drive_root = os.path.abspath(os.sep)
    if p in (drive_root, home):
        raise C.KtpError(f"拒绝把根目录或用户主目录作为归档目录：{p}。请指定一个具体的子文件夹。")
    os.makedirs(p, exist_ok=True)
    return p


def _clean_ext(name, ext_type):
    _, ext = os.path.splitext(name or "")
    if ext and re.fullmatch(r"\.[A-Za-z0-9]{1,10}", ext):
        return ext
    et = str(ext_type or "").strip().lstrip(".").lower()
    if re.fullmatch(r"[a-z0-9]{1,10}", et):
        return "." + et
    return ".bin"


def _clean_att_name(att):
    name = str(att.get("name") or "").strip()
    ext = _clean_ext(name, att.get("ext_type"))
    if not name or not os.path.splitext(name)[1]:
        return f"attachment{ext}"
    return C.sanitize_filename(name, fallback=f"attachment{ext}")


def _dedup_name_in_batch(clean_name, used_set):
    if clean_name not in used_set:
        used_set.add(clean_name)
        return clean_name
    base, ext = os.path.splitext(clean_name)
    n = 2
    while f"{base}_{n}{ext}" in used_set:
        n += 1
    new_name = f"{base}_{n}{ext}"
    used_set.add(new_name)
    return new_name


def _csv_safe(v):
    """CSV 单元格防公式注入：文件名等学生可控内容若以 = + - @ 开头，会被 Excel 当公式执行；
    前面加单引号后 Excel 视作纯文本（显示时不会出现单引号）。"""
    s = "" if v is None else str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_one(client, url, target_path, expected_size, overwrite):
    """返回 (status_str, actual_bytes, sha256_or_None, err_or_None)。原子写入 .part -> 目标文件。"""
    if os.path.exists(target_path) and not overwrite:
        sz = os.path.getsize(target_path)
        size_ok = (expected_size <= 0 or abs(sz - expected_size) <= 1)
        if sz > 0 and size_ok:
            return "skipped_existing", sz, _sha256_file(target_path), None
    try:
        data = C.download_bytes(url, client.token, client.origin, api_base=getattr(client, "api_base", None))
        tmp = target_path + f".part.{os.getpid()}"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, target_path)
        mismatch = expected_size > 0 and abs(len(data) - expected_size) > 1
        return ("downloaded_size_mismatch" if mismatch else "downloaded"), len(data), _sha256_bytes(data), None
    except Exception as e:
        return "failed", 0, None, C.redact(str(e))


def _format_answer_txt(questions):
    lines = []
    for i, q in enumerate(questions, 1):
        if q["type"] == "10":
            continue
        lines.append(f"【第 {i} 题｜{q['type_label']}｜满分 {q['max_score']:g}】")
        qt = (q.get("question_text") or "").strip()
        if qt:
            lines.append("题目：" + (qt[:600] + ("…" if len(qt) > 600 else "")))
        lines.append("作答：")
        at = (q.get("answer_text") or "").strip()
        lines.append(at if at else "（未填写文字内容）")
        if q.get("answer_attachments"):
            lines.append(f"[本题另含 {len(q['answer_attachments'])} 个附件]")
        lines.append("")
    body = ("\n".join(lines)).strip() + "\n"
    return body, body.encode("utf-8")


def _count_att_like(questions):
    return sum(len(q.get("answer_attachments") or []) for q in questions)


def process_person(client, meta, person, out_dir, mode, overwrite, save_text_answers, include_text_when_attachments):
    """处理单个学生（或一个小组），下载附件并返回归档记录列表（不含未脱敏 URL）。"""
    records = []
    person_key = person["key"]
    kind = person["kind"]

    def fetch_fresh():
        """重新拉取最新附件列表（用于链接过期自动刷新）"""
        if kind == "group":
            d = O.get_group_homework_detail(client, meta["id"], person["groupid"])
            return list(d.get("attachment") or [])
        if kind == "student":
            d = O.get_homework_detail(client, meta["id"], person["uid"])
            return list(d.get("attachment") or [])
        det = O.fetch_questions_detail(client, meta["kind"], meta["id"], meta.get("courseid"), person["uid"])
        atts = []
        for q in det["questions"]:
            atts.extend(q.get("answer_attachments") or [])
        return atts

    def build_from_detail():
        if kind == "group":
            d = O.get_group_homework_detail(client, meta["id"], person["groupid"])
            atts = list(d.get("attachment") or [])
            return atts, None
        if kind == "student":
            d = O.get_homework_detail(client, meta["id"], person["uid"])
            return list(d.get("attachment") or []), None
        det = O.fetch_questions_detail(client, meta["kind"], meta["id"], meta.get("courseid"), person["uid"])
        atts = []
        for q in det["questions"]:
            for a in q.get("answer_attachments") or []:
                a2 = dict(a)
                a2["_qid"] = q["id"]
                atts.append(a2)
        return atts, det

    atts, det = build_from_detail()
    # 标准化附件对象
    norm_atts = []
    seen_att = set()
    for a in atts:
        name = _clean_att_name(a)
        ext_type = a.get("ext_type") or os.path.splitext(name)[1].lstrip(".")
        url = a.get("url") or a.get("rurl") or a.get("uri")
        if not url:
            continue
        key = (a.get("fileid") or "", str(url).split("?")[0])
        if key in seen_att:
            continue
        seen_att.add(key)
        norm_atts.append({"name": name, "ext_type": ext_type, "url": url, "orgin_size": C.to_float(a.get("orgin_size"), 0),
                          "fileid": str(a.get("fileid") or "")})

    # 生成目标相对路径映射（同批次内防重名）
    used_names = set()
    planned = []
    if kind == "group":
        base_dir = C.safe_join(out_dir, person_key)
        os.makedirs(base_dir, exist_ok=True)
        for a in norm_atts:
            nm = _dedup_name_in_batch(a["name"], used_names)
            planned.append((a, os.path.join(base_dir, nm), os.path.relpath(os.path.join(base_dir, nm), out_dir)))
    elif len(norm_atts) == 0:
        pass
    elif len(norm_atts) == 1 and mode == "name-stno":
        a = norm_atts[0]
        ext = _clean_ext(a["name"], a["ext_type"])
        # 若原文件名本身就规范（或含中文名），单文件统一命名为 姓名-学号.ext（与原定归档规则一致）
        fp = C.safe_join(out_dir, person_key + ext)
        planned.append((a, fp, os.path.basename(fp)))
    else:
        sub = C.safe_join(out_dir, person_key)
        os.makedirs(sub, exist_ok=True)
        for a in norm_atts:
            nm = _dedup_name_in_batch(a["name"], used_names)
            fp = C.safe_join(out_dir, person_key, nm)
            planned.append((a, fp, os.path.join(person_key, nm)))

    n_saved = 0
    for a, fp, rel in planned:
        st, size, sha, err = _download_one(client, a["url"], fp, a["orgin_size"], overwrite)
        if st == "failed" or st == "downloaded_size_mismatch":
            # 尝试刷新签名 URL 再下一次（仅 failed 且尚无有效非空文件时）
            if st == "failed":
                try:
                    fresh_atts = fetch_fresh()
                    match = None
                    for fa in fresh_atts:
                        if a["fileid"] and str(fa.get("fileid")) == a["fileid"]:
                            match = fa
                            break
                    if match is None and fresh_atts:
                        # 按文件名匹配
                        for fa in fresh_atts:
                            if _clean_att_name(fa) == a["name"]:
                                match = fa
                                break
                    new_url = (match or {}).get("url") if match else None
                    if new_url:
                        st, size, sha, err = _download_one(client, new_url, fp, a["orgin_size"], True)
                except Exception:
                    pass
        rec = {
            "archive_key": person_key,
            "uid": person.get("uid", ""),
            "stno": person.get("stno", ""),
            "username": person.get("username", ""),
            "group_name": person.get("group_name", ""),
            "file_name": os.path.basename(rel),
            "relative_path": rel.replace(os.sep, "/"),
            "bytes": size,
            "sha256": sha,
            "status": st,
            "url_redacted": C.redact(a["url"]),
        }
        if err:
            rec["error"] = err
        if st in ("downloaded", "skipped_existing"):
            n_saved += 1
        records.append(rec)

    # 纯文字作答或无附件文本补充（互动/测试）
    if kind == "student_qa" and save_text_answers and det is not None:
        att_count = _count_att_like(det["questions"])
        if att_count == 0 or include_text_when_attachments:
            body, raw = _format_answer_txt(det["questions"])
            if mode == "name-stno" and att_count == 0:
                rel_txt = f"{person_key}.txt"
                fp_txt = C.safe_join(out_dir, rel_txt)
            else:
                os.makedirs(C.safe_join(out_dir, person_key), exist_ok=True)
                rel_txt = os.path.join(person_key, f"{person_key}-作答文本.txt")
                fp_txt = C.safe_join(out_dir, rel_txt)
            if not os.path.exists(fp_txt) or overwrite:
                with open(fp_txt, "wb") as f:
                    f.write(raw)
            n_saved += 1
            records.append({
                "archive_key": person_key, "uid": person.get("uid", ""),
                "stno": person.get("stno", ""), "username": person.get("username", ""),
                "file_name": os.path.basename(rel_txt), "relative_path": rel_txt.replace(os.sep, "/"),
                "bytes": len(raw), "sha256": _sha256_bytes(raw), "status": "saved_text_answer",
            })

    if not records:
        records.append({
            "archive_key": person_key, "uid": person.get("uid", ""),
            "stno": person.get("stno", ""), "username": person.get("username", ""),
            "group_name": person.get("group_name", ""),
            "file_name": "", "relative_path": "", "bytes": 0, "sha256": None,
            "status": "no_attachment_or_empty" if kind != "student" else "submitted_but_no_file",
        })
    return records


def main():
    p = argparse.ArgumentParser(description="下载学生提交文件并按姓名-学号规范归档")
    p.add_argument("--url", help="活动链接（自动识别 origin/courseid/活动ID）")
    p.add_argument("--origin", help="平台前端地址")
    p.add_argument("--api-base", help="可选 API 根地址")
    p.add_argument("--token", help="可选 token（推荐环境变量 KTP_TOKEN）")
    p.add_argument("--token-file", help="可选 token 文件")
    p.add_argument("--kind", choices=list(O.VALID_KINDS) + ["auto"], default="auto",
                   help="活动类型（默认 auto：按 URL 或列表自动识别；小组作业为 group_homework）")
    p.add_argument("--id", help="活动 ID")
    p.add_argument("--name", help="活动名称（配合 --courseid）")
    p.add_argument("--courseid", help="课程 ID")
    p.add_argument("--out-dir", required=True, help="归档根目录（将在此创建整理后的文件）")
    p.add_argument("--mode", choices=["name-stno", "subdir"], default="name-stno",
                   help="name-stno（默认）：单文件 姓名-学号.ext、多文件建子文件夹；subdir：所有学生一律建子文件夹")
    p.add_argument("--only-ungraded", action="store_true", help="只下载当前未批学生的文件")
    p.add_argument("--overwrite", action="store_true", help="覆盖已存在的同名归档文件（默认大小相符则跳过实现幂等）")
    p.add_argument("--no-text-answers", action="store_true", help="互动/测试作答无附件时不额外保存文字作答 .txt")
    p.add_argument("--text-also-with-attachments", action="store_true", help="互动/测试即使有附件也额外保存一份文字作答汇总 txt")
    p.add_argument("--workers", type=int, default=4, help="并发学生数（默认 4，最大 8）")
    p.add_argument("--stno-list", help="只下载指定学号（逗号分隔），默认全部")
    args = p.parse_args()

    try:
        ui = C.parse_courseware_url(args.url) if args.url else {}
        origin = args.origin or ui.get("origin")
        client = C.resolve_client(origin=origin, api_base=args.api_base, token=args.token, token_file=args.token_file)
        out_dir = _safe_out_dir(args.out_dir)

        kind = None if args.kind in ("auto", None) else args.kind
        meta = O.resolve_target_activity(
            client, kind=kind, activity_id=args.id,
            courseid=args.courseid or ui.get("courseid"), name=args.name, url=args.url,
        )
        courseid = meta.get("courseid") or args.courseid or ui.get("courseid")
        meta["courseid"] = courseid

        stno_filter = {x.strip() for x in args.stno_list.split(",") if x.strip()} if args.stno_list else None

        if meta["kind"] == "homework":
            rows = O.list_homework_students(client, meta["id"])
            unsubmitted = sum(1 for r in rows if not r["is_submitted"])
            targets = []
            for r in rows:
                if not r["is_submitted"]:
                    continue
                if args.only_ungraded and r["is_graded"]:
                    continue
                if stno_filter and r["stno"] not in stno_filter:
                    continue
                targets.append({
                    "kind": "student", "key": C.person_folder_name(r["username"], r["stno"], r["uid"]),
                    "uid": r["uid"], "stno": r["stno"], "username": r["username"],
                })
            for t in targets:
                t["group_name"] = ""
        elif meta["kind"] == "group_homework":
            groups = O.list_group_homework_groups(client, meta["id"])
            unsubmitted = sum(1 for g in groups if str(g.get("mstatus")) not in ("1", "2"))
            targets = []
            used_gnames = set()
            for g in groups:
                if str(g.get("mstatus")) not in ("1", "2"):
                    continue
                if args.only_ungraded and g["is_graded"]:
                    continue
                base_gn = C.sanitize_filename(g.get("group_name") or f"小组-{g['groupid'][-6:]}", fallback=f"小组-{g['groupid'][-6:]}")
                gn = base_gn if base_gn not in used_gnames else f"{base_gn}-{g['groupid'][-4:]}"
                used_gnames.add(gn)
                targets.append({
                    "kind": "group", "key": gn, "groupid": g["groupid"], "group_name": gn,
                    "uid": "", "stno": "", "username": "",
                })
        else:
            rows = O.list_interact_students(client, meta["id"]) if meta["kind"] == "interact" else O.list_testpaper_students(client, meta["id"], courseid)
            unsubmitted = 0
            targets = []
            for r in rows:
                if meta["kind"] == "testpaper" and not r.get("is_submitted", True):
                    unsubmitted += 1
                    continue
                if args.only_ungraded and r["is_graded"]:
                    continue
                if stno_filter and r["stno"] not in stno_filter:
                    continue
                targets.append({
                    "kind": "student_qa", "key": C.person_folder_name(r["username"], r["stno"], r["uid"]),
                    "uid": r["uid"], "stno": r["stno"], "username": r["username"], "group_name": "",
                })
            if meta["kind"] == "interact":
                try:
                    ov = O.get_interact_overview(client, meta["id"])
                    unsubmitted = int(C.to_float(ov.get("noHandup"), 0))
                except Exception:
                    unsubmitted = 0

        def work(t):
            try:
                return process_person(
                    client, meta, t, out_dir, args.mode, args.overwrite,
                    save_text_answers=not args.no_text_answers,
                    include_text_when_attachments=args.text_also_with_attachments,
                )
            except Exception as e:
                return [{
                    "archive_key": t["key"], "uid": t.get("uid", ""), "stno": t.get("stno", ""),
                    "username": t.get("username", ""), "file_name": "", "relative_path": "",
                    "bytes": 0, "sha256": None, "status": "error", "error": C.redact(str(e)),
                }]

        w = max(1, min(args.workers, 8))
        all_records = []
        with ThreadPoolExecutor(max_workers=w) as ex:
            for recs in ex.map(work, targets):
                all_records.extend(recs)

        manifest = {
            "activity": {"kind": meta["kind"], "id": meta["id"], "title": meta["title"], "courseid": courseid},
            "archive_mode": args.mode,
            "target_people": len(targets),
            "unsubmitted_skipped_count": unsubmitted,
            "records": all_records,
        }
        mjson = os.path.join(out_dir, "manifest.json")
        with open(mjson, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        # CSV 用 UTF-8 BOM，教师双击 Excel 打开中文不乱码
        mcsv = os.path.join(out_dir, "manifest.csv")
        with open(mcsv, "w", encoding="utf-8-sig", newline="") as f:
            wcsv = csv.writer(f)
            wcsv.writerow(["归档名称/文件夹", "姓名", "学号", "文件名", "相对路径", "字节数", "状态", "SHA256"])
            for r in all_records:
                wcsv.writerow([_csv_safe(r.get("archive_key", "")), _csv_safe(r.get("username", "")), _csv_safe(r.get("stno", "")),
                               _csv_safe(r.get("file_name", "")), _csv_safe(r.get("relative_path", "")),
                               r.get("bytes", 0), r.get("status", ""), r.get("sha256") or ""])

        status_counts = {}
        for r in all_records:
            status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
        print(json.dumps({
            "ok": True,
            "activity": manifest["activity"],
            "out_dir": out_dir,
            "processed_units": len(targets),
            "unsubmitted_skipped_count": unsubmitted,
            "status_counts": status_counts,
            "manifest_json": mjson,
            "manifest_csv": mcsv,
            "note": "manifest 内 URL 已脱敏不含 token。可用 ktp_extract.py 对归档目录提取全文供审阅。",
        }, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"ok": False, "error": C.redact(str(e))}, ensure_ascii=False))
        sys.exit(2)


if __name__ == "__main__":
    main()
