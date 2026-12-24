#!/usr/bin/env python3
"""课堂派课程与活动列表查询、学生提交/批阅状态查看（纯只读）。"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ktp_common as C  # noqa: E402
import ktp_ops as O  # noqa: E402


def add_common_args(p):
    p.add_argument("--url", help="课堂派课程或活动链接（自动提取 origin、courseid 及活动 ID）")
    p.add_argument("--origin", help="平台前端地址（未给 --url 时必填）")
    p.add_argument("--api-base", help="可选：API 根地址（默认自动从 /ktp-config.js 等发现）")
    p.add_argument("--token-file", help="可选：token 文件路径")
    p.add_argument("--token", help="可选：直接传 token（不推荐写进命令历史，建议用 KTP_TOKEN 环境变量或 --token-file）")


def main():
    p = argparse.ArgumentParser(description="课堂派课程/活动/学生批阅状态查询（只读）")
    add_common_args(p)
    p.add_argument("--courses", action="store_true", help="列出教师课程")
    p.add_argument("--semester", help="学期学年，如 2026-2027（配合 --term）")
    p.add_argument("--term", help="学期序号：1 或 2")
    p.add_argument("--courseid", help="课程 ID")
    p.add_argument("--kind", choices=list(O.VALID_KINDS) + ["all"], default="all",
                   help="活动类型：interact 互动答题 / testpaper 测试或考试 / homework 个人作业 / group_homework 小组作业 / all 全部")
    p.add_argument("--id", help="活动 ID（查看该活动学生列表）")
    p.add_argument("--name", help="按活动名称查找（精确或子串；多个匹配会列出候选）")
    p.add_argument("--include-unpublished", action="store_true", help="列出活动时包含未发布草稿（仅展示，打分脚本永远拒绝草稿）")
    p.add_argument("--out", help="将完整 JSON 结果写入指定文件")
    args = p.parse_args()

    ui = C.parse_courseware_url(args.url) if args.url else {}
    origin = args.origin or ui.get("origin")
    courseid = args.courseid or ui.get("courseid")

    try:
        client = C.resolve_client(origin=origin, api_base=args.api_base, token=args.token, token_file=args.token_file)

        if args.courses:
            courses = O.list_courses(client, args.semester, args.term)
            result = {"ok": True, "count": len(courses), "courses": courses}
        elif args.id or args.name or ui.get("stepid") or ui.get("testpaperid") or ui.get("homeworkId") or ui.get("contentid"):
            kind = None if args.kind == "all" else args.kind
            meta = O.resolve_target_activity(
                client, kind=kind, activity_id=args.id, courseid=courseid, name=args.name, url=args.url,
            )
            act_id, act_kind = meta["id"], meta["kind"]
            courseid = meta.get("courseid") or courseid
            out = {"ok": True, "activity": meta}
            if act_kind == "homework":
                stus = O.list_homework_students(client, act_id)
                out["students"] = stus
                out["summary"] = _summary_students(stus)
            elif act_kind == "group_homework":
                groups = O.list_group_homework_groups(client, act_id)
                out["groups"] = groups
                out["summary"] = {"groups_total": len(groups), "groups_graded": sum(1 for g in groups if g["is_graded"])}
            elif act_kind == "interact":
                stus = O.list_interact_students(client, act_id)
                ov = O.get_interact_overview(client, act_id)
                out["students"] = stus
                out["student_overview"] = ov
                out["summary"] = _summary_inter_test(stus, "lastgrade")
            elif act_kind == "testpaper":
                stus = O.list_testpaper_students(client, act_id, courseid)
                out["students"] = stus
                out["summary"] = _summary_test(stus)
            result = out
        elif courseid:
            kind = None if args.kind == "all" else args.kind
            acts = O.list_course_activities(client, courseid, kind=kind, include_unpublished=args.include_unpublished)
            # 用 tab 名补充未显式返回 courseid 的卡片
            for a in acts:
                if not a.get("courseid"):
                    a["courseid"] = courseid
            result = {"ok": True, "courseid": courseid, "count": len(acts), "activities": acts}
        else:
            raise C.KtpError("请提供 --courses、--courseid 或 --url 指定查询范围。")
    except Exception as e:
        result = {"ok": False, "error": C.redact(str(e))}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(2)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    # stdout 始终打印 JSON；若数据量大（如带完整 students 列表），stdout 只打印摘要与文件路径，避免刷屏
    to_print = result
    if args.out and ("students" in result or "groups" in result or "activities" in result):
        to_print = {k: v for k, v in result.items() if k not in ("students", "groups")}
        if "activities" in result:
            to_print["activities"] = result["activities"]
    print(json.dumps(to_print, ensure_ascii=False, indent=2))


def _summary_students(stus):
    return {
        "total": len(stus),
        "submitted": sum(1 for s in stus if s["is_submitted"]),
        "unsubmitted": sum(1 for s in stus if not s["is_submitted"]),
        "graded": sum(1 for s in stus if s["is_graded"]),
        "ungraded": sum(1 for s in stus if not s["is_graded"]),
        "late": sum(1 for s in stus if s["is_late"]),
    }


def _summary_inter_test(stus, key):
    return {
        "in_list": len(stus),
        "graded": sum(1 for s in stus if s["is_graded"]),
        "ungraded": sum(1 for s in stus if not s["is_graded"]),
    }


def _summary_test(stus):
    return {
        "in_list": len(stus),
        "submitted": sum(1 for s in stus if s["is_submitted"]),
        "unsubmitted": sum(1 for s in stus if not s["is_submitted"]),
        "graded": sum(1 for s in stus if s["is_graded"]),
        "ungraded_submitted": sum(1 for s in stus if s["is_submitted"] and not s["is_graded"]),
    }


if __name__ == "__main__":
    main()
