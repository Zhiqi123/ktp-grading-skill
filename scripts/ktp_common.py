"""课堂派（KTP）批阅通用核心库 —— 仅依赖 Python 标准库（Python 3.8+）。

安全约定：
- token 永不打印到 stdout/stderr，也不写入下载归档清单或日志。
- 所有写操作均由上层脚本显式触发（--execute），默认 dry-run。
"""
import hashlib
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SAAS_API_BASE = "https://openapiv5.ketangpai.com/"
DEFAULT_TIMEOUT = 20
MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 单个附件下载上限（1 GiB），防止超大文件耗尽内存

# 课程标签 contenttype -> 活动大类（由前端 /Futurev2/CourseTemplate/getSetting 与路由表交叉验证）
CONTENT_TYPE_MAP = {
    "3": ("interact", "互动答题"),
    "4": ("homework", "作业"),  # type=='1' 时进一步归为 group_homework
    "6": ("testpaper", "测试/考试"),
}

HOMEWORK_SUBTYPE_NAMES = {
    "0": "个人作业",
    "1": "小组作业",
    "2": "评审型作业",
    "3": "AI编程作业",
    "4": "AI写作作业",
    "5": "作答型作业",
}

# 题型映射（同一 type 在互动试卷 testpaperType=2/3 与测试试卷 testpaperType=1 下含义不同）
QTYPE_LABELS_INTERACT = {
    "1": "判断题", "2": "单选题", "3": "多选题", "4": "简答题",
    "5": "投票单选", "6": "投票多选", "7": "数值评价", "8": "匿名开放",
    "9": "拍照题", "10": "段落说明",
}
QTYPE_LABELS_TEST = {
    "1": "判断题", "2": "单选题", "3": "多选题", "4": "简答题",
    "5": "填空题", "6": "不定项题", "7": "文件题", "8": "匿名开放",
    "9": "拍照题", "10": "段落说明",
}

# 默认手动给分题型（与官方批阅列表「客观题/主观题说明」及批阅组件完全一致）
# 互动：客观 1/2/3；主观手动 4(简答)、9(拍照)；5/6/7/8 投票/评价/开放不计分
# 测试：客观 1/2/3/6(含不定项)；主观手动 4(简答)、5(填空)、7(文件)、9(拍照)
DEFAULT_MANUAL_TYPES = {
    "interact": ("4", "9"),
    "testpaper": ("4", "5", "7", "9"),
}
# 各场景系统客观判分题型（计入 testgrade，默认不改）
OBJECTIVE_TYPES_BY_SCENE = {
    "interact": ("1", "2", "3"),
    "testpaper": ("1", "2", "3", "6"),
}
# 不计分题型（互动投票/评价/开放，段落说明）
NONSCORE_TYPES = ("5", "6", "7", "8", "10")


class KtpError(Exception):
    pass


class _DownloadTooLarge(Exception):
    """附件超过下载上限（确定性错误，调用方不重试）。"""


class KtpApiError(KtpError):
    def __init__(self, code, message, path="", status=None):
        super().__init__(f"接口错误 {path}: code={code} status={status} message={redact(str(message))}")
        self.code = code
        self.status = status
        self.message = str(message)


def redact(text):
    """对输出文本脱敏：去除 64 位十六进制 token 及 URL 中的 token 段。"""
    s = str(text)
    s = re.sub(r"/token/[0-9a-fA-F]{16,}/", "/token/<REDACTED>/", s)
    s = re.sub(r"([?&](?:token|access_token)=)[0-9a-fA-F]{16,}", r"\1<REDACTED>", s)
    s = re.sub(r'"token"\s*:\s*"[0-9a-fA-F]{16,}"', '"token":"<REDACTED>"', s)
    return s


def _hostname(url):
    try:
        return (urllib.parse.urlparse(str(url)).hostname or "").lower()
    except Exception:
        return ""


def allowed_download_hosts(origin=None, api_base=None):
    """允许下载附件的域名集合：平台前端 origin 与 API 域名，外加环境变量 KTP_EXTRA_DOWNLOAD_HOSTS。"""
    hosts = set()
    for u in (origin, api_base):
        if not u:
            continue
        u = str(u).strip()
        if "://" not in u:
            u = "https://" + u
        h = _hostname(u)
        if h:
            hosts.add(h)
    for extra in (os.environ.get("KTP_EXTRA_DOWNLOAD_HOSTS") or "").split(","):
        extra = extra.strip().lower()
        if extra:
            hosts.add(extra)
    return hosts


def check_download_url(url, origin=None, api_base=None):
    """附件链接必须指向平台自身域名，否则拒绝下载。

    安全原因：下载时会把链接路径里的 token 段换成教师当前 token 再请求。
    学生可以在作答里放一个站外的伪造链接（形如 /File/download/.../token/xxx/），
    若不校验域名，教师的 token 就会被发到攻击者的服务器。因此只允许 origin / API 域名；
    平台若使用独立文件域名，教师需显式把它加入 KTP_EXTRA_DOWNLOAD_HOSTS。
    """
    u = str(url or "")
    if not u.startswith(("http://", "https://")):
        raise KtpError("附件链接不是 http(s) 地址，已拒绝下载")
    hosts = allowed_download_hosts(origin, api_base)
    h = _hostname(u)
    if not hosts or h not in hosts:
        raise KtpError(
            f"拒绝下载非平台域名的附件链接（域名 {h or '未知'}）。"
            f"下载时会附带教师登录 token，只允许 {sorted(hosts)}；"
            "若这确实是平台的文件域名，请把它加入环境变量 KTP_EXTRA_DOWNLOAD_HOSTS（逗号分隔）。"
        )


def to_float(v, default=0.0):
    if v is None:
        return default
    s = str(v).strip()
    if s in ("", "--", "未批", "未交", "None"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def is_graded_score(v):
    """判断分数/题目得分字段是否为已给出的有效分数（排除 未批/未交/--/None/空）。"""
    if v is None:
        return False
    s = str(v).strip()
    if s in ("", "--", "未批", "未交", "None", "null"):
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def is_blank_text(html):
    """判断作答文本是否实质为空：忽略 HTML 标签、实体、空白与零宽字符；
    含图片/公式/MathML/媒体标签视为非空（学生可能以图片或公式作答）。"""
    if html is None:
        return True
    s = str(html).strip()
    if not s:
        return True
    if re.search(r"<(img|svg|math|iframe|video|audio|embed|object)\b", s, re.I):
        return False
    txt = html_to_text(s)
    txt = re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", txt)
    return len(txt) == 0


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip_depth += 1
        if tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip_depth > 0:
            self.skip_depth -= 1
        if tag in ("p", "div", "li", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip_depth == 0 and data:
            self.parts.append(data)


def html_to_text(html):
    if html is None:
        return ""
    s = str(html)
    if "<" not in s and "&" not in s:
        return s
    p = _TextExtractor()
    try:
        p.feed(s)
        p.close()
    except Exception:
        s2 = re.sub(r"<[^>]+>", " ", s)
        return re.sub(r"\n{3,}", "\n\n", s2)
    txt = "".join(p.parts).replace("\xa0", " ")
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt.strip()


def extract_urls_from_html(html):
    if not html:
        return []
    urls = re.findall(r'(?:src|href)\s*=\s*["\'](https?://[^"\']+)["\']', str(html), re.I)
    return urls


def question_type_label(qtype, scene):
    t = str(qtype)
    m = QTYPE_LABELS_TEST if scene == "testpaper" else QTYPE_LABELS_INTERACT
    return m.get(t, f"题型{t}")


def manual_types_for(scene, override=None):
    if override:
        return tuple(str(x) for x in override)
    return DEFAULT_MANUAL_TYPES.get(scene, ("4", "9"))


def objective_types_for(scene):
    return OBJECTIVE_TYPES_BY_SCENE.get(scene, ("1", "2", "3"))


def is_manual_question(q, scene, manual_types=None):
    mts = set(manual_types_for(scene, manual_types))
    return str(q.get("type")) in mts


def attachment_urls_from_answer(q):
    """从题目对象提取【学生作答】附件列表 [{name, url, ext_type, orgin_size}]。
    注意：q['attachment'] 是教师出题附件，绝不能当学生提交文件。"""
    out = []
    seen = set()
    candidates = []
    for key in ("answerAttachment", "attachment_answer"):
        val = q.get(key)
        if not val:
            continue
        if isinstance(val, str):
            vs = val.strip()
            if vs.startswith("{") or vs.startswith("["):
                try:
                    val = json.loads(vs)
                except Exception:
                    pass
            if isinstance(val, str) and val.startswith("http"):
                candidates.append({"url": val, "name": os.path.basename(urllib.parse.urlparse(val).path) or "attachment"})
        if isinstance(val, dict):
            candidates.append(val)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    candidates.append(item)
                elif isinstance(item, str) and item.startswith("http"):
                    candidates.append({"url": item, "name": os.path.basename(urllib.parse.urlparse(item).path)})
    # 有些作答把文件链接直接放进 myanswer 的 <a href> 或 <img src>
    for u in extract_urls_from_html(q.get("myanswer")):
        if any(ext in u.lower() for ext in (".docx", ".doc", ".pdf", ".pptx", ".ppt", ".zip", ".xlsx")) or "/File/download/" in u:
            candidates.append({"url": u, "name": ""})
    for c in candidates:
        u = c.get("url") or c.get("rurl") or c.get("uri") or c.get("downurl") or ""
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        key = (c.get("fileid") or "", u.split("?")[0])
        if key in seen:
            continue
        seen.add(key)
        name = c.get("name") or c.get("filename") or c.get("title") or ""
        ext = c.get("ext_type") or c.get("ext") or ""
        if not name and ext:
            name = f"file.{str(ext).lstrip('.')}"
        out.append({
            "name": str(name or "attachment"),
            "url": u,
            "ext_type": str(ext or os.path.splitext(name)[1].lstrip(".") or "").lower(),
            "orgin_size": to_float(c.get("orgin_size") or c.get("size"), 0),
        })
    return out


def question_answered(q, scene, manual_types=None):
    """判断某题学生是否作答（用于统计作答情况，不直接决定给分）。"""
    t = str(q.get("type"))
    if t == "10" or (t in NONSCORE_TYPES and scene == "interact"):
        return None  # 段落说明/互动投票评价等非计分题不纳入空白判定
    if not is_blank_text(q.get("myanswer")):
        return True
    if attachment_urls_from_answer(q):
        return True
    # 客观题：myanswer 常是选项 ID，非空即算作答
    ma = str(q.get("myanswer") or "").strip()
    if t in objective_types_for(scene) and ma and ma.lower() not in ("null", "none"):
        return True
    return False


# ---------------------------------------------------------------------------
# 有界整数配额分配算法
# ---------------------------------------------------------------------------
def allocate_scores(items, target_sum):
    """将整数目标总分 target_sum 精确分配到若干题目，保证 0 <= 每题得分 <= 该题满分。

    items: [{"id": ..., "max": 满分, "weight": 相对权重(非负整数，默认1), "min": 可选最小分(默认0)}]
    返回 (分配字典 {id: int_score}, 实际总和 actual_sum, 是否被边界截断 clamped)。
    算法：先取最小下界，再按权重比例向下取整预分配，最后把零头逐 1 分给
    「权重更大、剩余容量更多」的题（轮转补齐），严格保证 sum == actual_sum。
    目标值取整用四舍五入（.5 进位）。权重必须是整数：浮点权重求和会因各语言的求和精度不同
    （如 Python 3.12+ 的 sum 用了补偿求和）算出不同的配额，所以与 browser_console.js 统一用整数权重。
    """
    if not items:
        return {}, 0, target_sum != 0
    caps = []
    mins = []
    weights = []
    ids = []
    for it in items:
        c = max(0, int(math.floor(to_float(it.get("max"), 0) + 1e-9)))
        m = max(0, int(math.floor(to_float(it.get("min"), 0) + 1e-9)))
        m = min(m, c)
        w = max(0, int(math.floor(to_float(it.get("weight"), 1) + 0.5)))  # 四舍五入，与 JS Math.round 一致
        ids.append(it["id"])
        caps.append(c)
        mins.append(m)
        weights.append(w)
    lo, hi = sum(mins), sum(caps)
    t = int(math.floor(to_float(target_sum, 0) + 0.5))
    clamped = t < lo or t > hi
    target = max(lo, min(hi, t))
    x = list(mins)
    diff = target - lo
    if diff <= 0 or not ids:
        return {i: v for i, v in zip(ids, x)}, sum(x), clamped

    # 先按权重比例预分配（不超过剩余容量），再精确收尾
    total_w = sum(weights)
    if total_w <= 0:
        weights = [1] * len(ids)
        total_w = len(ids)
    for i in range(len(ids)):
        share = (diff * weights[i]) // total_w
        room = caps[i] - x[i]
        x[i] += min(room, share)
    rem = target - sum(x)
    # 剩余零头逐 1 补齐（数量级很小），优先分给尚有剩余容量且权重较大的题
    order = sorted(range(len(ids)), key=lambda i: (-weights[i], -(caps[i] - x[i]), i))
    idx = 0
    n = len(ids)
    while rem > 0:
        i = order[idx % n]
        if x[i] < caps[i]:
            x[i] += 1
            rem -= 1
        idx += 1
        # 安全护栏（理论上 target<=hi 必然收敛）
        if idx > n * (sum(caps) + 10):
            break
    result = {qid: int(v) for qid, v in zip(ids, x)}
    assert sum(result.values()) == target, "allocation invariant violated"
    assert all(mins[i] <= result[ids[i]] <= caps[i] for i in range(n))
    return result, target, clamped


# ---------------------------------------------------------------------------
# URL 与路径处理
# ---------------------------------------------------------------------------
def parse_courseware_url(raw_url):
    """解析课堂派活动/课程链接（支持 #/ 哈希路由和普通 query），返回 origin 与各参数。"""
    u = (raw_url or "").strip()
    if not u:
        return {}
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    parsed = urllib.parse.urlparse(u)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    qs = {}
    # 合并 location.search 与 hash 内的 query（hash 路由参数在 # 后）
    for part in (parsed.query, parsed.fragment.split("?", 1)[1] if "?" in parsed.fragment else ""):
        for k, v in urllib.parse.parse_qsl(part, keep_blank_values=True):
            qs[k] = v
    # 也支持路径参数形式如 /homeworkId/xxx（少见）
    info = {"origin": origin, "query": qs}
    for key in ("courseid", "stepid", "testpaperid", "homeworkId", "homeworkid", "contentid",
                "interactid", "id", "submodulename", "modulename", "courserole"):
        if key in qs and qs[key] != "":
            info[key] = qs[key]
    if "homeworkid" in info and "homeworkId" not in info:
        info["homeworkId"] = info["homeworkid"]
    return info


_WIN_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def sanitize_filename(name, max_len=120, fallback="file"):
    """清洗不可信文件名：防路径穿越、去控制字符与非法字符、限长、避开 Windows 保留设备名。"""
    s = str(name or "").strip().replace("\x00", "")
    s = s.replace("\\", "/").split("/")[-1]
    s = re.sub(r'[<>:"|?*\x00-\x1f]', "_", s)
    s = s.strip(" .")
    if s in ("", ".", ".."):
        s = fallback
    if len(s) > max_len:
        base, ext = os.path.splitext(s)
        ext = ext[:20]
        s = base[: max(1, max_len - len(ext))] + ext
    # Windows 下 CON.docx / NUL.txt 这类名字无法创建（与扩展名无关），加前缀规避
    if s.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
        s = "_" + s
    return s


def safe_join(base_dir, *parts):
    """安全拼接子路径，确保解析后的绝对路径严格位于 base_dir 内。"""
    base_abs = os.path.realpath(base_dir)
    candidate = os.path.realpath(os.path.join(base_abs, *parts))
    if candidate != base_abs and not candidate.startswith(base_abs + os.sep):
        raise KtpError(f"拒绝越界路径: {candidate}")
    return candidate


def unique_path(directory, filename):
    """若目标文件已存在，返回不冲突的新文件名（追加 (2), (3)...）。"""
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    n = 2
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{base}({n}){ext}")
        n += 1
    return candidate


def person_folder_name(username, stno, uid):
    """学生归档标识：优先 姓名-学号；学号缺失时用 uid 保证唯一不串号。"""
    nm = sanitize_filename(username, max_len=40, fallback="未命名")
    num = sanitize_filename(stno, max_len=32, fallback="") if stno and str(stno).strip() not in ("", "--") else ""
    if not num:
        num = f"uid{str(uid)[-8:]}" if uid else "noID"
    return f"{nm}-{num}"


# ---------------------------------------------------------------------------
# API 域名发现与客户端
# ---------------------------------------------------------------------------
def candidate_api_bases(origin):
    origin = (origin or "").rstrip("/")
    bases = []
    # 1. 私有部署配置文件 /ktp-config.js 中的 url
    try:
        req = urllib.request.Request(origin + "/ktp-config.js", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            txt = r.read().decode("utf-8", "replace")
        m = re.search(r'(?<![A-Za-z0-9_])url\s*:\s*["\']([^"\']+)["\']', txt)
        if m and m.group(1).startswith("http"):
            bases.append(m.group(1).rstrip("/") + "/")
    except Exception:
        pass
    # 2. 官方 SaaS 域名
    if "ketangpai.com" in origin or "ketangpai.cn" in origin:
        bases.append(SAAS_API_BASE)
    # 3. 校级私有部署常见规则：https://kt.xxx.edu.cn -> https://ktopenapi.xxx.edu.cn/（仅对域名成立，IP 地址不套用）
    parsed = urllib.parse.urlparse(origin)
    scheme, netloc = parsed.scheme, parsed.netloc
    hostname = (parsed.hostname or "").lower()
    parts = hostname.split(".")
    is_ip = ":" in hostname or all(p.isdigit() for p in parts)
    is_saas = "ketangpai.com" in hostname or "ketangpai.cn" in hostname
    if len(parts) >= 3 and parts[0] != "ktopenapi" and not is_ip and not is_saas:
        try:
            port = f":{parsed.port}" if parsed.port else ""
        except ValueError:  # 端口不是数字（如 https://kt.x.edu.cn:abc/）：不带端口
            port = ""
        bases.append(f"{scheme}://ktopenapi.{'.'.join(parts[1:])}{port}/")
    # 4. 兜底：API 与前端同源（IP 部署、ktopenapi 域名、或以上规则都不适用时）
    if is_ip or hostname.startswith("ktopenapi"):
        bases.append(f"{scheme}://{netloc}/")
    # 去重保序
    out = []
    for b in bases:
        if b and b not in out:
            out.append(b)
    return out


class KtpClient:
    def __init__(self, api_base, origin, token, timeout=DEFAULT_TIMEOUT, max_retries=3):
        self.api_base = api_base.rstrip("/") + "/"
        self.origin = origin.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_retries = max_retries

    def post(self, path, payload=None, timeout=None):
        url = self.api_base + path.lstrip("/")
        body = dict(payload or {})
        body.setdefault("reqtimestamp", int(time.time() * 1000))
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "token": self.token,
            "Origin": self.origin,
            "Referer": self.origin + "/",
            "User-Agent": "Mozilla/5.0",
        }
        last_err = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                try:
                    obj = json.loads(raw)
                except Exception:
                    raise KtpError(f"接口返回非 JSON（{path}），可能被重定向到登录页或服务异常")
                st = obj.get("status")
                code = obj.get("code")
                # 课堂派成功判据：status == 1（前端拦截器以 1 === s.data.status 判断）
                if st == 1 or (code == 10000 and st in (1, None)):
                    return obj
                msg = str(obj.get("message", ""))
                if code == 20003 or "未登录" in msg or ("过期" in msg and "token" in msg.lower()):
                    raise KtpApiError(code, "登录状态已过期，请重新登录课堂派后获取新 token", path, st)
                raise KtpApiError(code, msg, path, st)
            except urllib.error.HTTPError as e:
                body_txt = ""
                try:
                    body_txt = e.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                last_err = KtpError(f"HTTP {e.code} {path} {redact(body_txt)}")
                if e.code in (400, 401, 403, 404):
                    raise last_err
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                last_err = KtpError(f"网络异常 {path}: {redact(str(e))}")
            if attempt < self.max_retries - 1:
                time.sleep(min(8, 0.8 * (2 ** attempt)))
        raise last_err or KtpError(f"请求失败 {path}")

    def post_data(self, path, payload=None, timeout=None):
        """返回解包后的数据对象（智能处理 data / data.data 嵌套）。"""
        obj = self.post(path, payload, timeout=timeout)
        return smart_unwrap(obj)

    def verify_token(self):
        obj = self.post("UserApi/getUserInfo", {})
        d = obj.get("data") or {}
        return d if isinstance(d, dict) else {}


def smart_unwrap(obj, must_have_keys=None):
    """从响应 JSON 中智能取出真正的业务数据 dict/list：
    - 响应外层 {status, code, data} -> data；若 data 内仍嵌套 {data, status/code} 包装，自动再下探。
    must_have_keys: 可选，期望业务对象具备的键名列表，用于跳过中间包装层。
    """
    cur = obj
    if isinstance(cur, dict) and "data" in cur and ("status" in cur or "code" in cur):
        cur = cur["data"]
    for _ in range(3):
        if must_have_keys and isinstance(cur, dict):
            if any(k in cur for k in must_have_keys):
                return cur
        # 仅当 cur 本身像一层「响应包装」（含 data 且含 status/code/message）才继续下探，避免误伤业务字段
        if isinstance(cur, dict) and isinstance(cur.get("data"), (dict, list)) and any(k in cur for k in ("status", "code")):
            nxt = cur["data"]
            if must_have_keys and isinstance(nxt, dict) and any(k in nxt for k in must_have_keys):
                return nxt
            cur = nxt
            continue
        break
    return cur


def download_bytes(url, token, origin, timeout=45, retries=3, api_base=None):
    """下载附件字节。自动把 URL 路径中的旧 token 替换为当前 token。
    仅接受平台自身域名（origin / api_base）的链接，见 check_download_url。
    返回 bytes。调用方负责校验大小与重试（链接过期时可刷新详情拿新 URL 后重调）。"""
    check_download_url(url, origin, api_base)
    u = url
    if token:
        u = re.sub(r"/token/[0-9a-fA-F]{16,}/", f"/token/{token}/", u)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0", "Referer": origin.rstrip("/") + "/"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                chunks = []
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise _DownloadTooLarge(f"附件超过 {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB 上限，已中止下载")
                    chunks.append(chunk)
                data = b"".join(chunks)
            if len(data) == 0:
                raise KtpError("下载内容为空")
            # 若返回 HTML 登录页而非文件（以 .html 结尾的 download URL 也可能是正常响应头 text/html？稳妥检查魔数与 <!DOCTYPE）
            head = data[:512].lstrip().lower()
            if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
                raise KtpError("下载返回 HTML 页面（可能登录态或链接已过期）")
            return data
        except _DownloadTooLarge as e:
            raise KtpError(str(e))  # 确定性错误，不重试
        except Exception as e:
            last_err = KtpError(redact(str(e)))
            if attempt < retries - 1:
                time.sleep(0.6 * (attempt + 1))
    raise last_err or KtpError("下载失败")


# ---------------------------------------------------------------------------
# Token 多途径安全提取（macOS / Windows / Linux；Chromium leveldb / Firefox sqlite）
# ---------------------------------------------------------------------------
def _legacy_cache_dir():
    """旧版缓存位置（系统临时目录）。仅用于清理与回退。"""
    return os.path.join(tempfile.gettempdir(), "ktp_skill_cache")


def _user_cache_dir():
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Caches", "ktp-grading")
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return os.path.join(base, "ktp-grading", "cache")
    base = os.environ.get("XDG_CACHE_HOME") or ""
    if not base or not os.path.isabs(base):
        base = os.path.join(home, ".cache")
    return os.path.join(base, "ktp-grading")


def _ensure_private_dir(d):
    os.makedirs(d, mode=0o700, exist_ok=True)
    if os.name == "posix":
        os.chmod(d, 0o700)
    return d


def cache_dir():
    """token 缓存目录（权限 0700）。

    放在用户专属的缓存目录而不是系统临时目录：多用户 Linux 的 /tmp 是全局可写的，
    别人可以预先放置同名目录或符号链接，诱导脚本把 token 写进他可读的位置。
    用户缓存目录不可用时回退到临时目录；两处都不可写时只返回路径（不创建），由调用方按「目录不存在」处理。
    本函数保证不抛异常：缓存只是加速手段，不应让 --clear 或认证流程崩溃。
    """
    for d in (_user_cache_dir(), _legacy_cache_dir()):
        try:
            return _ensure_private_dir(d)
        except Exception:
            continue
    return _legacy_cache_dir()


def _chromium_user_data_roots():
    home = os.path.expanduser("~")
    roots = []
    patterns = []
    if sys.platform == "darwin":
        base = os.path.join(home, "Library", "Application Support")
        patterns = ["Google/Chrome*", "Chromium", "Microsoft Edge", "BraveSoftware/Brave-Browser", "Arc/User Data"]
        roots = [os.path.join(base, p) for p in patterns]
    elif sys.platform.startswith("win"):
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        patterns = ["Google/Chrome*/User Data", "Microsoft/Edge/User Data", "BraveSoftware/Brave-Browser/User Data", "Chromium/User Data"]
        roots = [os.path.join(local, p) for p in patterns]
    else:
        patterns = [".config/google-chrome*", ".config/chromium", ".config/microsoft-edge", ".config/BraveSoftware/Brave-Browser"]
        roots = [os.path.join(home, p) for p in patterns]
    out = []
    import glob
    for r in roots:
        for matched in glob.glob(r):
            if os.path.isdir(matched):
                out.append(matched)
    return out


def scan_leveldb_tokens(origin=None, limit_files=80):
    """扫描本机 Chromium 系浏览器 Local Storage leveldb，返回候选 token 列表（不打印）。
    兼容 LevelDB UTF-8(\x01) 与 UTF-16LE(\x00) 两种字符串编码。"""
    import glob
    cands = []  # list of (score, token) 分数越高越优先（与目标 origin 同记录）
    seen_t = set()
    # UTF-16LE 模式：每个字符后带 \x00
    u16_token = '"token":"'.encode("utf-16-le")
    u16_suffix = '"'.encode("utf-16-le")

    files = []
    for root in _chromium_user_data_roots():
        lvl_dirs = glob.glob(os.path.join(root, "*", "Local Storage", "leveldb")) + glob.glob(os.path.join(root, "Local Storage", "leveldb"))
        for ld in lvl_dirs:
            for ext in ("*.log", "*.ldb", "*.sst"):
                files.extend(glob.glob(os.path.join(ld, ext)))
    files.sort(key=lambda f: os.path.getmtime(f) if os.path.exists(f) else 0, reverse=True)
    origin_bytes = (origin or "").encode("utf-8")

    for fp in files[:limit_files]:
        try:
            with open(fp, "rb") as _f:
                raw = _f.read()
        except Exception:
            continue
        if b"token" not in raw and u16_token not in raw:
            continue
        # 1) ASCII 匹配（要求上下文里有 token 字段名或 userInfo，减少误匹配哈希）
        for m in re.finditer(rb'.{0,160}"token"\s*:\s*"([0-9a-fA-F]{32,64})"', raw, re.S):
            tok = m.group(1).decode("ascii")
            if tok in seen_t:
                continue
            seen_t.add(tok)
            score = 0
            if origin_bytes and origin_bytes in raw[max(0, m.start() - 4000):m.end() + 200]:
                score += 100
            cands.append((score, tok))
        # 2) UTF-16LE 匹配
        start = 0
        while True:
            i = raw.find(u16_token, start)
            if i < 0:
                break
            end = raw.find(u16_suffix, i + len(u16_token), i + len(u16_token) + 200)
            if end > i:
                hex_bytes = raw[i + len(u16_token):end]
                try:
                    tok = hex_bytes.decode("utf-16-le")
                    if re.fullmatch(r"[0-9a-fA-F]{32,64}", tok) and tok not in seen_t:
                        seen_t.add(tok)
                        score = 90 if (origin_bytes and origin_bytes in raw[max(0, i - 4000):end + 200]) else 10
                        cands.append((score, tok))
                except Exception:
                    pass
            start = i + len(u16_token)
    cands.sort(key=lambda x: -x[0])
    return [t for _, t in cands]


def scan_firefox_tokens(origin=None, limit=30):
    cands = []
    seen = set()
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        roots = [os.path.join(home, "Library", "Application Support", "Firefox", "Profiles")]
    elif sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming"))
        roots = [os.path.join(appdata, "Mozilla", "Firefox", "Profiles")]
    else:
        roots = [os.path.join(home, ".mozilla", "firefox")]
    for r in roots:
        if not os.path.isdir(r):
            continue
        for prof in os.listdir(r):
            db = os.path.join(r, prof, "storage", "default")
            if not os.path.isdir(db):
                continue
            for origin_dir in os.listdir(db):
                if origin and origin not in origin_dir and "ketangpai" not in origin_dir:
                    continue
                sqlite_path = os.path.join(db, origin_dir, "ls", "data.sqlite")
                if not os.path.exists(sqlite_path):
                    continue
                try:
                    tmp_copy = os.path.join(cache_dir(), f"ff_ls_{os.getpid()}.sqlite")
                    shutil.copy2(sqlite_path, tmp_copy)
                    con = sqlite3.connect(tmp_copy)
                    cur = con.cursor()
                    cur.execute("SELECT key, value FROM data")
                    for k, v in cur.fetchall():
                        if k and "token" in str(k).lower():
                            if isinstance(v, bytes):
                                try:
                                    v = v.decode("utf-8")
                                except Exception:
                                    try:
                                        v = v.decode("utf-16-le")
                                    except Exception:
                                        continue
                            s = str(v).strip().strip('"')
                            for m in re.finditer(r"[0-9a-fA-F]{64}", s):
                                t = m.group(0)
                                if t not in seen:
                                    seen.add(t)
                                    cands.append(t)
                    con.close()
                except Exception:
                    pass
                finally:
                    try:
                        os.remove(tmp_copy)
                    except Exception:
                        pass
            if len(cands) >= limit:
                return cands
    return cands


def collect_candidate_tokens(explicit_token=None, token_file=None, origin=None):
    """按优先级汇总候选 token（顺序即尝试顺序）：
    1. explicit_token / 环境变量 KTP_TOKEN
    2. token_file 指定文件 / 环境变量 KTP_TOKEN_FILE
    3. 本地缓存中已验证过的 token 文件
    4. 本机浏览器自动扫描（leveldb / Firefox sqlite）
    """
    tokens = []
    seen = set()

    def add(t):
        if not t:
            return
        t = str(t).strip()
        m = re.fullmatch(r"[0-9a-fA-F]{32,64}", t)
        if m and t.lower() not in seen:
            seen.add(t.lower())
            tokens.append(t)

    add(explicit_token or os.environ.get("KTP_TOKEN"))
    tf = token_file or os.environ.get("KTP_TOKEN_FILE")
    if tf and os.path.isfile(tf):
        with open(tf, encoding="utf-8") as _tf_f:
            add(_tf_f.read().strip())
    # 缓存 token（文件名 token_<hash>.json）
    try:
        cdir = cache_dir()
        cached_files = sorted(
            [os.path.join(cdir, f) for f in os.listdir(cdir) if f.startswith("token_") and f.endswith(".json")],
            key=os.path.getmtime, reverse=True,
        )
        for cf in cached_files[:10]:
            try:
                with open(cf, encoding="utf-8") as _cf_f:
                    obj = json.load(_cf_f)
                if isinstance(obj, dict) and (not origin or obj.get("origin", "").rstrip("/") == origin.rstrip("/")):
                    add(obj.get("token"))
            except Exception:
                pass
    except Exception:
        pass
    for t in scan_leveldb_tokens(origin=origin):
        add(t)
    for t in scan_firefox_tokens(origin=origin):
        add(t)
    return tokens


def save_cached_token(origin, token, api_base):
    """把验证通过的 token 写入 0600 权限的本地缓存；缓存不可用时静默跳过（不影响本次使用）。"""
    try:
        key = hashlib.sha256(origin.rstrip("/").encode("utf-8")).hexdigest()[:16]
        path = os.path.join(cache_dir(), f"token_{key}.json")
        payload = {"origin": origin.rstrip("/"), "api_base": api_base.rstrip("/") + "/", "token": token, "saved_at": int(time.time())}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        if os.name == "posix":
            os.chmod(path, 0o600)
        return path
    except Exception:
        return None


def clear_cached_tokens():
    """删除本机缓存的 token 文件（当前缓存目录与旧版临时目录都清理）。"""
    removed = 0
    for cdir in {cache_dir(), _legacy_cache_dir()}:
        if not os.path.isdir(cdir):
            continue
        for f in os.listdir(cdir):
            if f.startswith("token_") and f.endswith(".json"):
                try:
                    os.remove(os.path.join(cdir, f))
                    removed += 1
                except Exception:
                    pass
    return removed


def resolve_client(origin=None, api_base=None, token=None, token_file=None,
                   timeout=DEFAULT_TIMEOUT, save_cache=True, print_progress=None):
    """统一入口：自动发现 API 域名 + 验证 token，返回可用 KtpClient。
    若有多枚不同有效 token（例如两个账号），默认选择第一个，并可通过 verbose 回调说明。
    """
    log = print_progress or (lambda msg: None)
    origins_to_try = []
    if origin:
        origins_to_try.append(origin.rstrip("/"))

    explicit_tok = token or os.environ.get("KTP_TOKEN")
    explicit_file = token_file or os.environ.get("KTP_TOKEN_FILE")

    # 若未给 origin 但有 token，先尝试常见 origin 无意义——要求提供 origin 或活动 URL（教师场景必有）
    if not origins_to_try:
        # 尝试从缓存中找最近使用的 origin
        try:
            cdir = cache_dir()
            cached_files = sorted(
                [os.path.join(cdir, f) for f in os.listdir(cdir) if f.startswith("token_") and f.endswith(".json")],
                key=os.path.getmtime, reverse=True,
            )
            for cf in cached_files:
                try:
                    with open(cf, encoding="utf-8") as _cf_f:
                        obj = json.load(_cf_f)
                    o = obj.get("origin")
                    if o and o not in origins_to_try:
                        origins_to_try.append(o)
                except Exception:
                    pass
        except Exception:
            pass
    if not origins_to_try:
        raise KtpError("缺少平台网址 origin：请提供 --origin（如 https://kt.xxx.edu.cn 或 https://www.ketangpai.com）或课程/活动链接 --url。")

    tokens = collect_candidate_tokens(explicit_token=explicit_tok, token_file=explicit_file, origin=origins_to_try[0])
    if not tokens:
        raise KtpError(
            "未找到可用 token。请任选一种方式提供：\n"
            "  1) 在已登录课堂派的浏览器按 F12 -> Console 输入 JSON.parse(localStorage.getItem('userInfo')).token 回车，把得到的字符串传给 --token；\n"
            "  2) 把 token 写入本地文件（chmod 600）后用 --token-file 指定；\n"
            "  3) 确保本机 Chrome/Edge/Firefox 已登录课堂派后重试自动提取。"
        )

    last_error = None
    for o in origins_to_try:
        bases = [api_base.rstrip("/") + "/"] if api_base else candidate_api_bases(o)
        if not bases:
            bases = candidate_api_bases(o)
        for b in bases:
            for t in tokens[:20]:
                c = KtpClient(b, o, t, timeout=timeout, max_retries=2)
                try:
                    info = c.verify_token()
                    if info and (info.get("id") or info.get("username")):
                        if save_cache:
                            save_cached_token(o, t, b)
                        c.user_info = info
                        log(f"认证成功：学校={info.get('school', '')} 账号={info.get('username', '')} API={b}")
                        return c
                except Exception as e:
                    last_error = e
                    continue
    raise KtpError(f"所有候选 token 均未通过 {origins_to_try} 的登录验证（可能未登录或 token 已过期）。最后错误：{redact(str(last_error))}")
