#!/usr/bin/env python3
"""课堂派 token 认证与连通性检查（绝不打印 token 本体）。"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ktp_common as C  # noqa: E402


def main():
    p = argparse.ArgumentParser(description="课堂派 token 获取/自检/清理缓存（token 本体永不打印）")
    p.add_argument("--url", help="课堂派课程/活动链接（用于推断平台 origin）")
    p.add_argument("--origin", help="平台前端地址，如 https://kt.xxx.edu.cn 或 https://www.ketangpai.com")
    p.add_argument("--api-base", help="可选：手动指定 API 根地址（自动发现失败时使用）")
    p.add_argument("--token", help="可选：直接指定 token（也可用环境变量 KTP_TOKEN，避免出现在 shell 历史中）")
    p.add_argument("--token-file", help="可选：存放 token 的本地文件路径")
    p.add_argument("--stdin", action="store_true", help="从标准输入读取一行 token（适合安全管道传入）")
    p.add_argument("--clear", action="store_true", help="删除本机缓存的 token 文件并退出")
    p.add_argument("--no-cache", action="store_true", help="验证通过但不写入本地缓存文件")
    args = p.parse_args()

    if args.clear:
        n = C.clear_cached_tokens()
        print(json.dumps({"ok": True, "cleared_cache_files": n}, ensure_ascii=False))
        return

    tok = args.token
    if args.stdin and not tok:
        tok = sys.stdin.readline().strip()

    ui = C.parse_courseware_url(args.url) if args.url else {}
    origin = args.origin or ui.get("origin")
    try:
        client = C.resolve_client(
            origin=origin, api_base=args.api_base, token=tok, token_file=args.token_file,
            save_cache=not args.no_cache,
        )
        info = getattr(client, "user_info", None) or client.verify_token()
        print(json.dumps({
            "ok": True,
            "origin": client.origin,
            "api_base": client.api_base,
            "account": {"name": info.get("username"), "school": info.get("school")},
            "note": "token 验证有效。调用其他脚本时可加同样的 --origin/--url，会自动复用缓存 token。",
        }, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"ok": False, "error": C.redact(str(e))}, ensure_ascii=False))
        sys.exit(2)


if __name__ == "__main__":
    main()
