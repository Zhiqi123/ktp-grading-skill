#!/usr/bin/env python3
"""提交文件文本提取器（纯 Python 标准库实现核心逻辑，零第三方依赖）。

- .docx：直接读取 word/document.xml，遍历所有 w:p 且排除内层 w:p 子树（兼容 w:sdt/文本框嵌套且不重复）；
  绕开内嵌媒体坏 CRC 问题（只读 XML 不读媒体；必要时按 ZIP Local File Header 原始 zlib 解压）。
- .pptx：按幻灯片页码顺序提取 ppt/slides/slideN.xml 文本。
- .pdf：优先系统 pdftotext（保留版面文字层）-> 可选 PyMuPDF(fitz)（若环境已装）-> 纯 Python Flate 流兜底；
  扫描件/图片型 PDF 提取不足时如实给出 warning 提示 AI 用视觉/读文件工具查看原件，绝不伪造文本。
- 纯文本类（txt/md/csv/json/html 等）直接解码读取。
"""
import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"

# AI 阅读用提示（统一引导：技术提取失败不归咎学生、不写进评语）
EXTRACT_FAIL_HINT = "本地文本提取不完整或失败，请改用 AI 自带的读文件/视觉能力查看原件；不要在教师评语中写“无法解析/打不开/乱码”等表述。"

TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log", ".py", ".js", ".html", ".htm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}

# 学生提交的文件是不可信数据：解压/读取一律设上限，防止压缩炸弹或超大文件耗尽内存
MAX_MEMBER_BYTES = 64 * 1024 * 1024      # 单个 ZIP 成员（document.xml / slideN.xml 等）解压上限
MAX_TEXT_FILE_BYTES = 16 * 1024 * 1024   # 纯文本文件读取上限
MAX_PDF_BYTES = 256 * 1024 * 1024        # 内置 PDF 流兜底读取上限


class _MemberTooLarge(Exception):
    """ZIP 成员解压后超过上限（疑似压缩炸弹）。"""


def _inflate_limited(comp, limit=MAX_MEMBER_BYTES):
    """raw deflate 解压并限制输出大小。"""
    d = zlib.decompressobj(-15)
    out = d.decompress(comp, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise _MemberTooLarge(f"解压后超过上限 {limit} 字节")
    return out + d.flush()


def _read_zip_member_raw(zf, member):
    """读取 ZIP 成员并限制解压后大小（声明大小可伪造，所以流式读取、实时累计）。
    标准读取遇到 CRC 错误（通常是内嵌图片损坏）以外的成员读取异常时，
    通过 Local File Header 偏移手动定位并用 zlib raw deflate 解压该成员字节。"""
    info = zf.getinfo(member)
    if info.file_size > MAX_MEMBER_BYTES:
        raise _MemberTooLarge(f"ZIP 成员 {member} 声明解压后 {info.file_size} 字节，超过上限 {MAX_MEMBER_BYTES}")
    try:
        with zf.open(member) as f:
            chunks = []
            total = 0
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_MEMBER_BYTES:
                    raise _MemberTooLarge(f"ZIP 成员 {member} 解压后超过上限 {MAX_MEMBER_BYTES} 字节")
                chunks.append(chunk)
        return b"".join(chunks)
    except _MemberTooLarge:
        raise
    except Exception:
        with open(zf.filename, "rb") as f:
            f.seek(info.header_offset)
            hdr = f.read(30)
            if len(hdr) < 30:
                raise
            fields = struct.unpack("<IHHHHHIIIHH", hdr)
            fname_len, extra_len = fields[9], fields[10]
            f.seek(info.header_offset + 30 + fname_len + extra_len)
            comp = f.read(info.compress_size)
        if info.compress_type == 0:  # STORED
            if len(comp) > MAX_MEMBER_BYTES:
                raise _MemberTooLarge(f"ZIP 成员 {member} 超过上限 {MAX_MEMBER_BYTES} 字节")
            return comp
        if info.compress_type == 8:  # DEFLATE
            return _inflate_limited(comp)
        raise


def _w_p_own_text(p_elem):
    """收集单个 w:p 的文本（遇到内部嵌套 w:p 时剪枝不深入，避免外层重复计数）。"""
    parts = []

    def walk(node):
        for child in list(node):
            tag = child.tag
            if tag == W_NS + "p":
                continue  # 内层段落由外层 .iter 单独处理
            if tag == W_NS + "t":
                if child.text:
                    parts.append(child.text)
            elif tag == W_NS + "tab":
                parts.append("\t")
            elif tag in (W_NS + "br", W_NS + "cr"):
                parts.append("\n")
            else:
                walk(child)

    walk(p_elem)
    return "".join(parts)


def extract_docx(path):
    warnings = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            try:
                xml_bytes = _read_zip_member_raw(zf, "word/document.xml")
            except Exception as e:
                return "", "docx_failed", [f"无法读取 word/document.xml: {type(e).__name__}: {e}", EXTRACT_FAIL_HINT]
            # 正文 XML 不应包含实体声明；拒绝解析以防实体展开攻击（billion laughs）
            if b"<!ENTITY" in xml_bytes:
                return "", "docx_xml_error", ["正文 XML 含 <!ENTITY 实体声明，已拒绝解析", EXTRACT_FAIL_HINT]
            # 兼容坏成员引发的中央目录/ZIP 报错之外的异常
            try:
                root = ET.fromstring(xml_bytes)
            except ET.ParseError as e:
                return "", "docx_xml_error", [f"正文 XML 解析异常: {e}", EXTRACT_FAIL_HINT]

            paras = []
            for p in root.iter(W_NS + "p"):
                txt = _w_p_own_text(p).strip()
                if txt:
                    paras.append(txt)
            full = "\n".join(paras)
            return full, "docx_xml", warnings
    except zipfile.BadZipFile:
        # 尝试修复中央目录偏移后读取（某些工具生成的伪 docx）
        return _extract_docx_repair(path)
    except Exception as e:
        return "", "docx_error", [f"{type(e).__name__}: {e}", EXTRACT_FAIL_HINT]


def _extract_docx_repair(path):
    """对中央目录损坏但本地文件头完整的 docx，扫描本地文件头找回 word/document.xml。"""
    try:
        if os.path.getsize(path) > MAX_MEMBER_BYTES * 2:
            return "", "docx_repair_skipped", [f"文件超过 {MAX_MEMBER_BYTES * 2} 字节，跳过容错扫描", EXTRACT_FAIL_HINT]
        with open(path, "rb") as f:
            raw = f.read()
        pos = 0
        xml_data = None
        while True:
            i = raw.find(b"PK\x03\x04", pos)
            if i < 0 or i + 30 > len(raw):
                break
            try:
                fields = struct.unpack("<IHHHHHIIIHH", raw[i:i + 30])
            except Exception:
                break
            method, csize, namelen, extralen = fields[3], fields[7], fields[9], fields[10]
            name_bytes = raw[i + 30:i + 30 + namelen]
            try:
                name = name_bytes.decode("utf-8", "replace")
            except Exception:
                name = ""
            data_start = i + 30 + namelen + extralen
            if name == "word/document.xml":
                if fields[2] & 0x08 or csize == 0:  # data descriptor 流式写法，用流式解压
                    chunk = raw[data_start:data_start + MAX_MEMBER_BYTES]
                    xml_data = _inflate_limited(chunk)
                else:
                    comp = raw[data_start:data_start + min(csize, MAX_MEMBER_BYTES)]
                    if method == 0:
                        if len(comp) > MAX_MEMBER_BYTES:
                            raise _MemberTooLarge(f"超过上限 {MAX_MEMBER_BYTES} 字节")
                        xml_data = comp
                    else:
                        xml_data = _inflate_limited(comp)
                break
            pos = i + 4
        if xml_data and b"<!ENTITY" in xml_data:
            return "", "docx_xml_error", ["正文 XML 含 <!ENTITY 实体声明，已拒绝解析", EXTRACT_FAIL_HINT]
        if xml_data:
            root = ET.fromstring(xml_data)
            paras = [_w_p_own_text(p).strip() for p in root.iter(W_NS + "p")]
            paras = [x for x in paras if x]
            return "\n".join(paras), "docx_local_header_scan", ["ZIP 中央目录异常，已通过本地文件头容错恢复正文"]
        return "", "docx_not_zip", ["不是有效的 ZIP/docx 结构", EXTRACT_FAIL_HINT]
    except Exception as e:
        return "", "docx_repair_failed", [f"{type(e).__name__}: {e}", EXTRACT_FAIL_HINT]


def extract_pptx(path):
    try:
        slides = []
        with zipfile.ZipFile(path, "r") as zf:
            slide_names = []
            for n in zf.namelist():
                m = re.match(r"ppt/slides/slide(\d+)\.xml$", n)
                if m:
                    slide_names.append((int(m.group(1)), n))
            slide_names.sort(key=lambda x: x[0])
            for num, n in slide_names:
                try:
                    xml_bytes = _read_zip_member_raw(zf, n)
                    if b"<!ENTITY" in xml_bytes:
                        # 与 docx 一致：幻灯片 XML 不应包含实体声明，拒绝解析以防实体展开攻击
                        slides.append(f"[第{num}页] (本页含 XML 实体声明，已拒绝解析)")
                        continue
                    root = ET.fromstring(xml_bytes)
                    texts = [t.text for t in root.iter(A_NS + "t") if t.text and t.text.strip()]
                    slides.append(f"[第{num}页] " + " | ".join(texts))
                except Exception:
                    slides.append(f"[第{num}页] (本页读取异常)")
        full = "\n".join(slides)
        return full, "pptx_xml", [f"共 {len(slide_names)} 页幻灯片"]
    except Exception as e:
        return "", "pptx_error", [f"{type(e).__name__}: {e}", EXTRACT_FAIL_HINT]


def _extract_pdf_pymupdf(path):
    try:
        import fitz  # type: ignore
    except Exception:
        return None
    try:
        doc = fitz.open(path)
        pages = [page.get_text("text") for page in doc]
        doc.close()
        return "\n".join(pages), len(pages)
    except Exception:
        return None


def _pdf_unescape_literal(s):
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(s):
            break
        nxt = s[i + 1]
        mapping = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "(": "(", ")": ")", "\\": "\\"}
        if nxt in mapping:
            out.append(mapping[nxt])
            i += 2
        elif nxt in "01234567":
            m = re.match(r"[0-7]{1,3}", s[i + 1:i + 4])
            oct_s = m.group(0)
            out.append(chr(int(oct_s, 8)))
            i += 1 + len(oct_s)
        elif nxt == "\n":
            i += 2
        else:
            out.append(nxt)
            i += 2
    return "".join(out)


def _extract_pdf_streams_fallback(path):
    try:
        if os.path.getsize(path) > MAX_PDF_BYTES:
            return "", 0
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return "", 0
    texts = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        chunk = m.group(1)
        decompressed = None
        try:
            decompressed = zlib.decompress(chunk)
        except Exception:
            continue
        # 提取 BT ... ET 块内的 Tj / TJ 字符串
        for bt in re.finditer(rb"BT(.*?)ET", decompressed, re.S):
            seg = bt.group(1)
            parts = []
            for tm in re.finditer(rb"\((?:\\.|[^\\()])*\)", seg):
                raw_s = tm.group(0)[1:-1].decode("latin-1", "replace")
                parts.append(_pdf_unescape_literal(raw_s))
            if parts:
                texts.append("".join(parts))
    joined = "\n".join(t for t in texts if t.strip())
    return joined, 0


def extract_pdf(path):
    warnings = []
    # 1. pdftotext（poppler / xpdf，跨平台常见）
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            proc = subprocess.run(
                [pdftotext, "-layout", path, "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45, check=False,
            )
            txt = proc.stdout.decode("utf-8", "replace")
            if proc.returncode == 0 and len(txt.strip()) >= 20:
                return txt, "pdftotext", warnings
        except Exception:
            pass
    # 2. PyMuPDF（若环境已安装）
    r = _extract_pdf_pymupdf(path)
    if r and len(r[0].strip()) >= 20:
        return r[0], "pymupdf", warnings
    # 3. 纯 Python 流兜底
    txt, _ = _extract_pdf_streams_fallback(path)
    cjk_or_word = len(re.findall(r"[一-鿿]|[A-Za-z]{3,}", txt))
    if cjk_or_word >= 10:
        warnings.append("PDF 使用内置流兜底提取，排版可能错乱，如需精确版面请核对原文件")
        return txt, "pdf_stream_fallback", warnings
    warnings.append("PDF 文字层为空或字体为嵌入子集编码（常见于扫描件/图片型 PDF），文本提取不完整。" + EXTRACT_FAIL_HINT)
    return "", "pdf_text_insufficient", warnings


def read_text_file(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            return raw.decode(enc), []
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), ["文件编码非标准 UTF-8/GBK，已用替换字符解码"]


def extract_file(path):
    """返回 dict: {path, ext, text, char_count, cjk_chars, latin_words, method, warnings}"""
    # 用绝对路径：避免以 - 开头的相对文件名被 pdftotext 等外部命令当成选项
    path = os.path.abspath(path)
    ext = os.path.splitext(path)[1].lower()
    base = os.path.basename(path)
    warnings = []
    try:
        if ext == ".docx":
            text, method, warns = extract_docx(path)
        elif ext == ".pptx":
            text, method, warns = extract_pptx(path)
        elif ext == ".pdf":
            text, method, warns = extract_pdf(path)
        elif ext in TEXT_EXTS:
            if os.path.getsize(path) > MAX_TEXT_FILE_BYTES:
                text, method = "", "text_too_large"
                warns = [f"文本文件超过读取上限（{MAX_TEXT_FILE_BYTES // (1024 * 1024)} MB），未读取。" + EXTRACT_FAIL_HINT]
            else:
                text, warns = read_text_file(path)
                if ext in (".html", ".htm"):
                    import ktp_common as C  # 同目录下运行时可用
                    text = C.html_to_text(text)
                method = "text_decode"
        elif ext in IMAGE_EXTS:
            text, method = "", "image_needs_vision"
            warns = ["图片文件，请使用 AI 视觉能力查看图片内容，勿因无文字层扣分。"]
        else:
            text, method = "", "unsupported_ext"
            warns = [f"暂不直接提取 .{ext.lstrip('.')} 格式文本，请根据需要使用专用工具或视觉查看。" + EXTRACT_FAIL_HINT]
        warnings.extend(warns)
    except Exception as e:
        text, method = "", "exception"
        warnings.append(f"{type(e).__name__}: {e}。" + EXTRACT_FAIL_HINT)

    cjk = len(re.findall(r"[一-鿿]", text))
    words = len(re.findall(r"[A-Za-z]+(?:[-'][A-Za-z]+)*", text))
    return {
        "file_name": base,
        "path": os.path.abspath(path),
        "ext": ext.lstrip("."),
        "text": text,
        "char_count": len(text.strip()),
        "cjk_chars": cjk,
        "latin_words": words,
        "method": method,
        "warnings": warnings,
    }


def iter_files(targets):
    skip_names = {"manifest.json", "manifest.csv"}
    seen = set()
    for t in targets:
        if os.path.isdir(t):
            for root, dirs, files in os.walk(t):
                dirs.sort()
                for fn in sorted(files):
                    if fn in skip_names or fn.startswith("~$") or fn.startswith(".") or ".part." in fn:
                        continue
                    fp = os.path.abspath(os.path.join(root, fn))
                    if fp not in seen:
                        seen.add(fp)
                        yield fp
        elif os.path.isfile(t):
            fp = os.path.abspath(t)
            if fp not in seen:
                seen.add(fp)
                yield fp
        else:
            sys.stderr.write(f"[warn] 路径不存在已跳过: {t}\n")


def main():
    # 若作为独立脚本运行，保证同目录导入可用（-I 模式下手动加入脚本所在目录）
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    p = argparse.ArgumentParser(description="提取作业文件文本为 JSONL（每行一条 JSON）")
    p.add_argument("paths", nargs="+", help="要提取的文件或目录路径（可多个）")
    p.add_argument("--out", required=True, help="输出 .jsonl 文件路径")
    p.add_argument("--exts", help="只提取指定扩展名，逗号分隔，如 docx,pdf,txt（默认全部支持类型）")
    args = p.parse_args()

    allow_exts = None
    if args.exts:
        allow_exts = {"." + x.strip().lower().lstrip(".") for x in args.exts.split(",") if x.strip()}

    n = 0
    with open(args.out, "w", encoding="utf-8") as out:
        for fp in iter_files(args.paths):
            if allow_exts and os.path.splitext(fp)[1].lower() not in allow_exts:
                continue
            rec = extract_file(fp)
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    print(json.dumps({"ok": True, "extracted_files": n, "out": os.path.abspath(args.out)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
