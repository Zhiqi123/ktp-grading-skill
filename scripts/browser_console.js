/**
 * 课堂派通用批阅工具箱（浏览器控制台版）—— 供没有本地终端/脚本权限的 AI 平台使用。
 *
 * 用法：老师在【已登录课堂派教师账号】的浏览器页面按 F12 -> Console（控制台），
 * 粘贴本文件全部代码并回车，即可在 window.KTP 上使用以下方法：
 *   await KTP.listActivities(courseid)                 // 列出课程下已发布活动（返回数组并打印表格）
 *   await KTP.export({ kind, id, courseid, onlyUngraded: true })  // 导出作答 JSON 到下载目录供 AI 审阅
 *   await KTP.applyPlan(plan, { execute: false })      // dry-run 预检（绝不写分）
 *   await KTP.applyPlan(plan, { execute: true })       // 弹 confirm 确认后写入并回读核对，下载报告
 *   KTP.downloadJson(filename, obj)                    // 把任意结果另存为 JSON 文件
 *
 * 安全设计：自动从当前页面读取登录 token（不打印 token）；拒绝未发布草稿与发布状态不明的活动；
 * 分数与满分/未交边界校验；作业先分后评且保留原评语；按题给分回读自愈合；范围外学生零改动审计。
 * 学生作答 HTML 一律用 DOMParser 解析到惰性文档，绝不写入当前页面 DOM（防止学生用 onerror 等注入脚本）。
 *
 * 与 scripts/ktp_*.py 的关系：本文件是「路径 B（无终端）」的等价实现，判空、分配与给分规则与 Python 版逐行对应，
 * tests/test_browser_console.js 会校验两者结果一致。修改评分算法时两边必须同步。
 */
(function (global) {
  'use strict';
  if (global.KTP && global.KTP.__version) {
    console.log('KTP 工具箱已加载，版本', global.KTP.__version);
    return;
  }

  const VERSION = '1.1.0';
  const NONSCORE_INTERACT = new Set(['5', '6', '7', '8', '10']);
  const MANUAL_DEFAULT = { interact: ['4', '9'], testpaper: ['4', '5', '7', '9'] };
  const OBJECTIVE_TYPES = { interact: ['1', '2', '3'], testpaper: ['1', '2', '3', '6'] };
  const TYPE_LABELS = {
    interact: { 1: '判断题', 2: '单选题', 3: '多选题', 4: '简答题', 5: '投票单选', 6: '投票多选', 7: '数值评价', 8: '匿名开放', 9: '拍照题', 10: '段落说明' },
    testpaper: { 1: '判断题', 2: '单选题', 3: '多选题', 4: '简答题', 5: '填空题', 6: '不定项题', 7: '文件题', 8: '匿名开放', 9: '拍照题', 10: '段落说明' },
  };
  const HOMEWORK_SUBTYPE_NAMES = { 0: '个人作业', 1: '小组作业', 2: '评审型作业', 3: 'AI编程作业', 4: 'AI写作作业', 5: '作答型作业' };
  const KIND_NAMES = { interact: '互动答题', testpaper: '测试/考试', homework: '个人作业', group_homework: '小组作业' };
  const CONTENT_TYPE = { interact: 3, testpaper: 6, homework: 4, group_homework: 4 };

  function getOrigin() {
    return location.origin && location.origin.startsWith('http') ? location.origin : '';
  }

  function getApiBase() {
    if (global.__KTP_CONFIG__ && typeof global.__KTP_CONFIG__.url === 'string' && global.__KTP_CONFIG__.url.startsWith('http')) {
      return global.__KTP_CONFIG__.url.replace(/\/+$/, '') + '/';
    }
    const host = location.hostname;
    if (host.includes('ketangpai.com') || host.includes('ketangpai.cn')) return 'https://openapiv5.ketangpai.com/';
    const parts = host.split('.');
    // kt.xxx.edu.cn -> ktopenapi.xxx.edu.cn 只对域名成立；IP 地址部署不套用（用 location.host 保留端口）
    const isIp = host.includes(':') || parts.every(p => /^\d+$/.test(p));
    if (parts.length >= 3 && parts[0] !== 'ktopenapi' && !isIp) {
      // 与 Python 版一致：保留非标准端口
      return location.protocol + '//ktopenapi.' + parts.slice(1).join('.') + (location.port ? ':' + location.port : '') + '/';
    }
    return location.protocol + '//' + location.host + '/';
  }

  function getToken() {
    try {
      const raw = localStorage.getItem('userInfo');
      if (raw) {
        const u = JSON.parse(raw);
        if (u && u.token) return u.token;
      }
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        const v = localStorage.getItem(k) || '';
        const m = v.match(/"token"\s*:\s*"([0-9a-fA-F]{32,64})"/);
        if (m) return m[1];
      }
    } catch (e) { /* ignore */ }
    const cm = document.cookie.match(/(?:^|;\s*)token=([^;]+)/);
    return cm ? decodeURIComponent(cm[1]) : '';
  }

  const TOKEN = getToken();
  const API_BASE = getApiBase();
  const ORIGIN = getOrigin();

  function toNum(v, def = 0) {
    if (v === null || v === undefined) return def;
    const s = String(v).trim();
    if (s === '' || s === '--' || s === '未批' || s === '未交' || s === 'None') return def;
    const n = Number(s);
    return Number.isFinite(n) ? n : def;
  }

  function isScored(v) {
    if (v === null || v === undefined) return false;
    const s = String(v).trim();
    if (s === '' || s === '--' || s === '未批' || s === '未交' || s === 'None') return false;
    return Number.isFinite(Number(s));
  }

  /** 分数取整：四舍五入（.5 进位），与 ktp_ops.round_half_up 一致。 */
  function roundHalfUp(x) {
    return Math.floor(toNum(x, 0) + 0.5);
  }

  /**
   * HTML -> 纯文本。用 DOMParser 解析到惰性文档：脚本不执行、图片不加载、事件处理器不触发。
   * 绝不能用 innerHTML 写入当前页面——学生作答里的 onerror 之类会在教师登录态下执行。
   */
  function htmlToText(html) {
    if (html === null || html === undefined) return '';
    const s = String(html);
    if (s.indexOf('<') === -1 && s.indexOf('&') === -1) return s;
    let doc;
    try {
      doc = new DOMParser().parseFromString(s, 'text/html');
    } catch (e) {
      return s.replace(/<[^>]+>/g, ' ');
    }
    const body = doc.body;
    if (!body) return '';
    body.querySelectorAll('script,style').forEach(el => el.remove());
    body.querySelectorAll('p,div,li,tr,h1,h2,h3,h4,section').forEach(el => {
      el.prepend(doc.createTextNode('\n'));
      el.append(doc.createTextNode('\n'));
    });
    body.querySelectorAll('br').forEach(el => { el.append(doc.createTextNode('\n')); });
    return (body.textContent || '').replace(/\xa0/g, ' ').replace(/[ \t]+/g, ' ').replace(/\n\s*\n+/g, '\n').trim();
  }

  function isBlankAnswer(html) {
    if (!html) return true;
    const s = String(html);
    if (/<(img|svg|math|iframe|video|audio|embed|object)\b/i.test(s)) return false;
    return htmlToText(s).replace(/[\s\u200b\u200c\u200d\ufeff]+/g, '').length === 0;
  }

  function cleanRefAnswer(raw) {
    if (raw === null || raw === undefined) return '';
    let s = String(raw);
    // 后端有时把 JSON 字符串又编码了一层，如 '"35130630"'
    if (s.startsWith('"') && s.endsWith('"')) {
      try { const v = JSON.parse(s); if (typeof v === 'string') s = v; } catch (e) { /* keep */ }
    }
    return htmlToText(s);
  }

  function formatOptions(options) {
    if (!options) return '';
    if (typeof options === 'string') {
      try { options = JSON.parse(options); } catch (e) { return htmlToText(options); }
    }
    if (!Array.isArray(options)) return String(options);
    return options.map((op, i) => {
      const txt = (op && typeof op === 'object') ? htmlToText(op.title || op.name || op.text || '') : htmlToText(op);
      return String.fromCharCode(65 + i) + '. ' + txt;
    }).join('\n');
  }

  function scoreStr(v) {
    const f = Number(v);
    return Math.abs(f - Math.round(f)) < 1e-9 ? String(Math.round(f)) : String(Math.round(f * 100) / 100);
  }

  function downloadJson(filename, obj) {
    const blob = new Blob([JSON.stringify(obj, null, 2)], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 2000);
    console.log('已触发下载文件：' + filename);
  }

  async function post(path, payload, retries = 3) {
    const url = API_BASE + String(path).replace(/^\/+/, '');
    const body = Object.assign({}, payload || {}, { reqtimestamp: Date.now() });
    let lastErr = null;
    for (let i = 0; i < retries; i++) {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 25000);
      let fatal = false;
      try {
        const resp = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'token': TOKEN },
          body: JSON.stringify(body),
          signal: ctrl.signal,
        });
        clearTimeout(timer);
        const j = await resp.json();
        if (j && (j.status === 1 || (j.code === 10000 && j.status === undefined))) return j;
        const msg = (j && j.message) ? String(j.message) : '未知错误';
        fatal = true;  // 业务错误是确定性的，不重试
        if ((j && j.code) === 20003 || /过期|未登录/.test(msg)) {
          throw new Error('登录已过期（code=' + (j && j.code) + ' ' + msg + '），请刷新课堂派页面后重新粘贴加载 KTP 工具箱');
        }
        throw new Error('接口 ' + path + ' 返回失败 code=' + (j && j.code) + ' msg=' + msg);
      } catch (e) {
        clearTimeout(timer);
        if (fatal) throw e;
        lastErr = e;  // 网络异常 / 超时 / 非 JSON 响应：退避后重试
      }
      if (i < retries - 1) await new Promise(r => setTimeout(r, 600 * (i + 1)));
    }
    throw lastErr || new Error('请求失败 ' + path);
  }

  function unwrap(j) {
    return j && j.data !== undefined ? j.data : j;
  }

  async function pool(items, limit, worker) {
    const results = new Array(items.length);
    let idx = 0;
    const workers = [];
    const n = Math.max(1, Math.min(limit || 4, 10));
    for (let w = 0; w < Math.min(n, items.length); w++) {
      workers.push((async () => {
        while (idx < items.length) {
          const cur = idx++;
          try { results[cur] = await worker(items[cur], cur); }
          catch (e) { results[cur] = { __error: String((e && e.message) || e), ok: false, status: 'error', item: items[cur] }; }
        }
      })());
    }
    await Promise.all(workers);
    return results;
  }

  /**
   * 有界整数配额分配：把整数目标总分精确分到若干题，保证 0 <= 每题得分 <= 该题满分。
   * 与 ktp_common.allocate_scores 逐行一致：先按整数权重比例向下取整预分配，
   * 再把零头逐 1 分给「权重更大、剩余容量更多」的题（轮转补齐）。
   * 权重必须是整数：浮点权重求和会因各语言求和精度不同而算出不同配额。
   */
  function allocateScores(items, targetSum) {
    if (!items.length) return {};
    const n = items.length;
    const caps = items.map(it => Math.max(0, Math.floor(toNum(it.max, 0) + 1e-9)));
    const mins = items.map((it, i) => Math.min(caps[i], Math.max(0, Math.floor(toNum(it.min, 0) + 1e-9))));
    const weights = items.map(it => Math.max(0, Math.round(toNum(it.weight, 1))));
    const lo = mins.reduce((a, b) => a + b, 0);
    const hi = caps.reduce((a, b) => a + b, 0);
    const target = Math.max(lo, Math.min(hi, roundHalfUp(targetSum)));
    const x = mins.slice();
    const diff = target - lo;
    if (diff <= 0) {
      const out0 = {};
      items.forEach((it, i) => { out0[it.id] = x[i]; });
      return out0;
    }
    let tw = weights.reduce((a, b) => a + b, 0);
    const w = tw > 0 ? weights : items.map(() => 1);
    if (tw <= 0) tw = n;
    for (let i = 0; i < n; i++) {
      x[i] += Math.min(caps[i] - x[i], Math.floor(diff * w[i] / tw));
    }
    let rem = target - x.reduce((a, b) => a + b, 0);
    const order = items.map((_, i) => i).sort((a, b) => (w[b] - w[a]) || ((caps[b] - x[b]) - (caps[a] - x[a])) || (a - b));
    let idx = 0;
    let guard = n * (hi + 10);
    while (rem > 0 && guard-- > 0) {
      const i = order[idx % n];
      if (x[i] < caps[i]) { x[i]++; rem--; }
      idx++;
    }
    const out = {};
    items.forEach((it, i) => { out[it.id] = x[i]; });
    return out;
  }

  function manualTypes(kind, override) {
    if (override && override.length) return override.map(String);
    return MANUAL_DEFAULT[kind] || ['4', '9'];
  }

  function typeLabel(kind, t) {
    const m = TYPE_LABELS[kind] || TYPE_LABELS.interact;
    return m[t] || ('题型' + t);
  }

  function extractAttUrls(q) {
    const out = [];
    for (const key of ['answerAttachment', 'attachment_answer']) {
      let v = q[key];
      if (!v) continue;
      if (typeof v === 'string') { try { v = JSON.parse(v); } catch (e) { /* keep */ } }
      const arr = Array.isArray(v) ? v : [v];
      for (const item of arr) {
        if (item && typeof item === 'object' && (item.name || item.url || item.rurl)) {
          out.push({ name: item.name || 'attachment', fileid: item.fileid || '' });
        }
      }
    }
    return out;
  }

  /** 该题是否作答：非计分题（段落说明、互动投票/评价）返回 null，不参与空白卷判定。 */
  function questionAnswered(q, kind) {
    const t = String(q.type);
    if (t === '10' || (kind === 'interact' && NONSCORE_INTERACT.has(t))) return null;
    if (!isBlankAnswer(q.myanswer)) return true;
    if (extractAttUrls(q).length > 0) return true;
    const ma = String(q.myanswer === null || q.myanswer === undefined ? '' : q.myanswer).trim();
    if ((OBJECTIVE_TYPES[kind] || ['1', '2', '3']).includes(t) && ma && ma.toLowerCase() !== 'null' && ma.toLowerCase() !== 'none') return true;
    return false;
  }

  function isAllBlank(detail, kind) {
    const flags = detail.lists.map(q => questionAnswered(q, kind)).filter(a => a !== null);
    return flags.length > 0 && !flags.some(Boolean);
  }

  async function fetchCourseCards(courseid, contenttype) {
    const out = [];
    for (let page = 1; page <= 50; page++) {
      const d = unwrap(await post('FutureV2/CourseMeans/getCourseContent', {
        courseid: String(courseid), contenttype, dirid: 0, lessonlink: [], sort: [],
        page, limit: 200, desc: 3, courserole: 1, vtr_type: '',
      })) || {};
      const list = d.list || [];
      out.push(...list);
      if (list.length < 200 && out.length >= toNum(d.total, out.length)) break;
    }
    return out;
  }

  function cardToActivity(r, ct) {
    // 卡片缺 ispublish = 发布状态未知（null），绝不默认当作已发布
    const pub = r.ispublish === undefined || r.ispublish === null ? null : String(r.ispublish);
    let kind;
    if (ct === 3) kind = 'interact';
    else if (ct === 6) kind = 'testpaper';
    else kind = String(r.type) === '1' ? 'group_homework' : 'homework';
    const hwType = ct === 4 ? String(r.type === undefined || r.type === null ? '0' : r.type) : null;
    let label = KIND_NAMES[kind];
    if (kind === 'homework' && hwType !== '0' && HOMEWORK_SUBTYPE_NAMES[hwType]) label = HOMEWORK_SUBTYPE_NAMES[hwType];
    return {
      kind, kind_label: label, id: String(r.id), title: r.title || '', ispublish: pub, is_published: pub === null ? null : pub === '1',
      fullscore: toNum(r.testpaperScore || r.fullscore, 0), hw_type: hwType,
      markCount: r.markCount, nomarkCount: r.nomarkCount, submitCount: r.submitCount, nosubmitCount: r.nosubmitCount,
      endtime: r.endtime,
    };
  }

  async function listActivities(courseid, includeUnpublished = false) {
    const out = [];
    for (const ct of [3, 4, 6]) {
      for (const r of await fetchCourseCards(courseid, ct)) {
        const a = cardToActivity(r, ct);
        if (!includeUnpublished && a.is_published !== true) continue;
        out.push(a);
      }
    }
    console.table(out.map(a => ({ 类型: a.kind_label, 标题: a.title, 满分: a.fullscore, 已批: a.markCount, 未批: a.nomarkCount, ID: a.id })));
    console.log('共 ' + out.length + ' 个' + (includeUnpublished ? '活动（含草稿）' : '已发布活动') + '；可用 KTP.downloadJson("activities.json", 结果) 另存为文件。');
    return out;
  }

  /** 校验活动存在与是否已发布，并取得满分。发布状态不明（null）时调用方必须拒绝打分。 */
  async function checkActivity(kind, id, courseid) {
    if (kind === 'interact') {
      const info = unwrap(await post('InteractApi/getInteractQuestionInfo', { stepid: id })) || {};
      if (!info.id) return { ok: false, error: '互动答题不存在或无权限（getInteractQuestionInfo 未返回活动）' };
      const pub = info.ispublish;
      return {
        ok: true, title: info.title || '', fullscore: toNum(info.testpaperScore, 0),
        is_published: (pub === undefined || pub === null) ? null : String(pub) === '1', kind: 'interact',
      };
    }
    if (!courseid) return { ok: false, error: KIND_NAMES[kind] + ' 必须提供 activity.courseid（用于校验是否已发布与满分）' };
    const ct = CONTENT_TYPE[kind];
    const cards = (await fetchCourseCards(courseid, ct)).map(r => cardToActivity(r, ct)).filter(a => a.id === id);
    if (cards.length !== 1) return { ok: false, error: '在课程活动列表中未找到该活动（id=' + id + '），无法确认是否已发布' };
    const c = cards[0];
    // 实际类型一并返回，由 applyPlan 在发布状态检查之后核对（先报「未发布」，再报「类型不符」）
    return { ok: true, title: c.title, fullscore: c.fullscore, is_published: c.is_published, hw_type: c.hw_type, kind: c.kind };
  }

  async function fetchRows(kind, id, courseid) {
    const rows = [];
    const seen = new Set();
    const push = r => { if (!seen.has(r.uid)) { seen.add(r.uid); rows.push(r); } };
    if (kind === 'homework') {
      for (let page = 1; page <= 50; page++) {
        const d = unwrap(await post('ReviewApi/getlistByhomework', { homeworkid: String(id), pageSize: 200, currentPage: page, search: '', sort: '' })) || {};
        const list = d.list || [];
        list.forEach(r => {
          const ss = String(r.sumbitState || '');
          push({
            uid: String(r.id), username: r.username || '', stno: String(r.stno || ''), tag: r.tag || '',
            is_submitted: ss !== '--', submit_state: ss, is_late: ss === '超时交',
            mstatus: String(r.mstatus), is_graded: String(r.mstatus) === '2',
            grade: r.grade, score_num: isScored(r.grade) ? toNum(r.grade) : null, tcomment: r.tcomment || '',
          });
        });
        if (list.length < 200 && rows.length >= toNum(d.total, rows.length)) break;
      }
    } else if (kind === 'interact') {
      for (let page = 1; page <= 50; page++) {
        const d = unwrap(await post('ReviewInteractApi/search', { stepid: String(id), txt: '', status: '', page, size: 200 })) || {};
        const list = d.list || [];
        list.forEach(r => push({
          uid: String(r.id), username: r.username || '', stno: String(r.stno || ''), tag: r.tag || '',
          state: String(r.state), is_graded: String(r.state) === '2',
          testgrade: toNum(r.testgrade, 0), lastgrade: isScored(r.lastgrade) ? toNum(r.lastgrade) : null, fullscore: toNum(r.fullscore, 0),
        }));
        if (list.length < 200 && rows.length >= toNum(d.studentCount, rows.length)) break;
      }
    } else if (kind === 'testpaper') {
      for (let page = 1; page <= 50; page++) {
        const d = unwrap(await post('ReviewTestpaperApi/search', { testpaperid: String(id), courseid: String(courseid || ''), txt: '', grade: '', page, size: 200 })) || {};
        const list = d.lists || d.list || [];
        list.forEach(r => {
          const st = r.state === null || r.state === undefined ? '0' : String(r.state);
          push({
            uid: String(r.id), username: r.username || '', stno: String(r.stno || ''), tag: r.tag || '',
            state: st, is_submitted: st === '1' || st === '2', is_graded: st === '2',
            testgrade: isScored(r.testgrade) ? toNum(r.testgrade) : 0, lastgrade: isScored(r.lastgrade) ? toNum(r.lastgrade) : null, fullscore: toNum(r.fullscore, 0),
          });
        });
        if (list.length < 200 && rows.length >= toNum(d.total, rows.length)) break;
      }
    }
    return rows;
  }

  async function fetchGroups(id) {
    const out = [];
    const seen = new Set();
    for (let page = 1; page <= 50; page++) {
      const d = unwrap(await post('ReviewGroupApi/lists', { homeworkid: String(id), share: '', state: '', sim: '', words: '', grade: '', search: '', pageSize: 200, currentPage: page })) || {};
      const list = d.list || [];
      let added = 0;
      for (const g of list) {
        const gid = String(g.groupid || g.id);
        if (seen.has(gid)) continue;
        seen.add(gid);
        added++;
        out.push({
          groupid: gid, group_name: g.groupname || g.groupName || g.name || g.title || '',
          mstatus: String(g.mstatus === undefined || g.mstatus === null ? '' : g.mstatus),
          is_graded: String(g.mstatus) === '2', grade: g.grade, tcomment: g.tcomment || '',
        });
      }
      if (!list.length || added === 0) break;
      if (list.length < 200 && out.length >= toNum(d.total, out.length)) break;
    }
    return out;
  }

  async function getDetail(kind, id, courseid, uid) {
    if (kind === 'homework') {
      return unwrap(await post('ReviewApi/getStudentHomework', { homeworkid: String(id), uid: String(uid) })) || {};
    }
    const path = kind === 'interact' ? 'ReviewInteractApi/getStudentStep' : 'ReviewTestpaperApi/getStudentTestpaper';
    const payload = kind === 'interact'
      ? { stepid: String(id), studentid: String(uid) }
      : { testpaperid: String(id), courseid: String(courseid || ''), studentid: String(uid), grade: '' };
    const d = unwrap(await post(path, payload)) || {};
    const qs = (d.lists || []).map(q => ({
      id: String(q.id), type: String(q.type), score: toNum(q.score, 0), myscore: q.myscore,
      title: q.title, options: q.options, answer: q.answer,
      myanswer: q.myanswer, answerAttachment: q.answerAttachment, attachment_answer: q.attachment_answer,
      orginIndex: q.orginIndex, sort: q.sort,
    }));
    qs.sort((a, b) => (toNum(a.orginIndex, toNum(a.sort, 0)) - toNum(b.orginIndex, toNum(b.sort, 0))) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
    return { lists: qs, gradeInfo: d.gradeInfo || {} };
  }

  /**
   * 计算互动/测试某学生的目标分数。与 ktp_ops.compute_question_targets 逐行一致。
   * 返回 { targets: {题目id: 分数}, info }。
   */
  function computeQATargets(kind, detail, entry, fullscore, popts) {
    const mts = manualTypes(kind, popts.manual_types);
    const objSet = new Set(OBJECTIVE_TYPES[kind] || ['1', '2', '3']);
    const isNonscore = t => t === '10' || (kind === 'interact' && NONSCORE_INTERACT.has(t));
    const qs = detail.lists.map(q => ({
      id: q.id, type: String(q.type), max: toNum(q.score, 0), myscore: q.myscore, answered: questionAnswered(q, kind),
    }));
    const qmap = {};
    qs.forEach(q => { qmap[q.id] = q; });
    const badTypes = mts.filter(t => objSet.has(t) || isNonscore(t));
    if (badTypes.length) throw new Error('options.manual_types 不能包含系统判分的客观题或不计分题型: ' + badTypes.join(','));

    // 1) 显式按题给分
    if (entry.questions && Object.keys(entry.questions).length) {
      const out = {};
      const errs = [];
      for (const [qid0, v0] of Object.entries(entry.questions)) {
        const qid = String(qid0);
        const q = qmap[qid];
        if (!q) { errs.push('题号不存在: ' + qid); continue; }
        if ((objSet.has(q.type) || isNonscore(q.type)) && !mts.includes(q.type)) {
          errs.push('题目 ' + qid + ' 是' + typeLabel(kind, q.type) + '（系统判分或不计分），不能手动给分');
          continue;
        }
        const val = toNum(v0, NaN);
        if (!Number.isFinite(val) || val < 0 || val > q.max + 1e-6) { errs.push('题目 ' + qid + ' 分数 ' + v0 + ' 超出 [0, ' + q.max + ']'); continue; }
        out[qid] = Math.abs(val - Math.round(val)) < 1e-6 ? Math.round(val) : Math.round(val * 100) / 100;
      }
      if (errs.length) throw new Error('按题给分非法: ' + errs.join('; '));
      const left = qs.filter(q => mts.includes(q.type) && !isScored(q.myscore) && !(q.id in out)).map(q => q.id);
      return { targets: out, info: { mode: 'explicit_questions', ungraded_manual_left: left } };
    }

    // 2) 目标总分 / 百分制折算
    const hasPct = entry.percent !== undefined && entry.percent !== null;
    const hasScore = entry.score !== undefined && entry.score !== null;
    if (!hasPct && !hasScore) throw new Error('计划条目缺少 score / percent / questions');
    let objMax = 0, manualMax = 0, otherMax = 0;
    for (const q of qs) {
      if (mts.includes(q.type)) manualMax += q.max;
      else if (objSet.has(q.type)) objMax += q.max;
      else if (!isNonscore(q.type)) otherMax += q.max;
    }
    const computedFs = objMax + manualMax + otherMax;
    const detailFs = (fullscore && fullscore > 0) ? fullscore : computedFs;
    // 可给分上限：计分题满分之和与平台满分取较小者（两者不一致时，超出任何一个都写不进去）
    const bound = (computedFs > 0 && detailFs > 0) ? Math.min(computedFs, detailFs) : Math.max(computedFs, detailFs);
    let target;
    if (hasPct) {
      const pct = toNum(entry.percent, NaN);
      if (!Number.isFinite(pct) || pct < 0 || pct > 100) throw new Error('percent 必须在 0~100 之间: ' + entry.percent);
      target = roundHalfUp(detailFs * pct / 100);
    } else {
      const sc = toNum(entry.score, NaN);
      if (!Number.isFinite(sc) || sc < 0) throw new Error('score 必须是非负数字: ' + entry.score);
      if (bound > 0 && sc > bound + 1e-6) throw new Error('score=' + entry.score + ' 超过该活动可给分上限 ' + bound + '（计分题满分之和 ' + computedFs + '，平台满分 ' + detailFs + '，取较小者）');
      target = roundHalfUp(sc);
    }
    target = Math.max(0, Math.min(roundHalfUp(detailFs), target));

    const testgrade = toNum(detail.gradeInfo.testgrade, 0);
    let fixedOther = 0;
    const allocItems = [];
    for (const q of qs) {
      // 已作答 : 未作答 = 5 : 1（整数权重，与 ktp_ops.compute_question_targets 一致）
      if (mts.includes(q.type)) allocItems.push({ id: q.id, max: q.max, weight: q.answered ? 5 : 1 });
      else if (objSet.has(q.type) || isNonscore(q.type)) continue;
      else if (isScored(q.myscore)) fixedOther += toNum(q.myscore, 0);
    }
    const fixedSum = testgrade + fixedOther;
    const subRaw = roundHalfUp(target - fixedSum);
    const sub = Math.max(0, subRaw);
    const targets = allocateScores(allocItems, sub);
    const capsSum = allocItems.reduce((a, it) => a + Math.max(0, Math.floor(toNum(it.max, 0) + 1e-9)), 0);
    // 实际分出去的分数以分配结果为准（没有任何可分配题时是 0，而不是目标值）
    const allocSum = Object.values(targets).reduce((a, b) => a + b, 0);
    return {
      targets,
      info: {
        mode: 'target_total', target_total_requested: target, expected_total: Math.round((fixedSum + allocSum) * 100) / 100,
        detail_fullscore: detailFs, bound, fixed_objective_and_kept_score: Math.round(fixedSum * 100) / 100,
        alloc_sub_target: sub, clamped: subRaw < 0 || sub > capsSum,
      },
    };
  }

  async function exportData(opts) {
    const { kind, id, courseid = '' } = opts;
    const onlyUngraded = opts.onlyUngraded !== false;
    if (kind === 'group_homework') {
      const groups = await fetchGroups(id);
      const res = await pool(groups.filter(g => !onlyUngraded || !g.is_graded), 4, async g => {
        const d = unwrap(await post('ReviewGroupApi/getGroupHomework', { homeworkid: String(id), groupid: g.groupid })) || {};
        return {
          groupid: g.groupid, group_name: g.group_name, mstatus: String(d.mstatus || ''),
          current_comment: d.tcomment || '',
          members: (d.studentList || []).map(m => ({ uid: String(m.uid || m.id), stno: String(m.stno || ''), username: m.username || '', grade: m.grade })),
          files: (d.attachment || []).map(a => ({ name: a.name, ext_type: a.ext_type, size: a.size })),
        };
      });
      downloadJson('ktp_export_' + kind + '_' + id + '.json', { activity: { kind, id, courseid }, exportedAt: new Date().toISOString(), groups: res });
      console.log('小组作业导出完成：' + res.length + ' 组，已下载 JSON 文件，可拖给 AI 审阅。');
      return { ok: true, count: res.length };
    }

    let rows = await fetchRows(kind, id, courseid);
    if (onlyUngraded) rows = rows.filter(r => !r.is_graded);
    const out = { activity: { kind, id, courseid }, exportedAt: new Date().toISOString(), students: [] };
    if (kind === 'homework') {
      const res = await pool(rows, 4, async r => {
        const e = Object.assign({}, r);
        e.files = [];
        e.student_message = '';
        e.current_comment = r.tcomment || '';
        if (r.is_submitted) {
          const d = await getDetail('homework', id, courseid, r.uid);
          e.files = (d.attachment || []).map(a => ({ name: a.name, ext_type: a.ext_type, size: a.size }));
          e.student_message = htmlToText(d.comment || '');
        }
        return e;
      });
      out.students = res;
    } else {
      // 题目信息只存一份（答卷 lists 每次顺序随机，按 question_id 关联）
      const qmap = {};
      const res = await pool(rows, 4, async r => {
        const base = {
          uid: r.uid, stno: r.stno, username: r.username, tag: r.tag, state: r.state, is_graded: r.is_graded,
          testgrade: r.testgrade, lastgrade: r.lastgrade, fullscore: r.fullscore || toNum(opts.fullscore, 0),
        };
        if (kind === 'testpaper') base.is_submitted = r.is_submitted;
        if (kind === 'testpaper' && !r.is_submitted) return Object.assign(base, { answers: [] });
        const d = await getDetail(kind, id, courseid, r.uid);
        const answers = d.lists.map(q => {
          if (!qmap[q.id]) {
            qmap[q.id] = {
              question_id: q.id, _sort: toNum(q.orginIndex, toNum(q.sort, 0)), type: q.type, type_label: typeLabel(kind, q.type),
              max_score: q.score, is_manual_default: manualTypes(kind).includes(q.type),
              question_text: htmlToText(q.title), options_text: formatOptions(q.options), reference_answer: cleanRefAnswer(q.answer),
            };
          }
          const answered = questionAnswered(q, kind);
          const ans = { question_id: q.id, myscore: q.myscore, answered, answer_text: htmlToText(q.myanswer) };
          const att = extractAttUrls(q);
          if (att.length) ans.attachment_count = att.length;
          if (answered === true && !ans.answer_text) ans.note = '作答包含图片/公式/媒体内容（纯文本为空但非空白），如需细看可在平台批阅页查看。';
          return ans;
        });
        return Object.assign(base, { answers });
      });
      const qmeta = Object.values(qmap).sort((a, b) => (a._sort - b._sort) || (a.question_id < b.question_id ? -1 : a.question_id > b.question_id ? 1 : 0));
      qmeta.forEach((q, i) => { q.index = i + 1; delete q._sort; });
      out.questions_meta = qmeta;
      out.students = res;
    }
    downloadJson('ktp_export_' + kind + '_' + id + '.json', out);
    console.log('导出完成：共 ' + out.students.length + ' 条，已下载 JSON 文件，可拖给 AI 审阅打分。');
    return { ok: true, count: out.students.length };
  }

  function normMatch(entry) {
    const m = (entry.match && typeof entry.match === 'object') ? entry.match : {};
    const get = keys => {
      for (const k of keys) {
        if (m[k] !== undefined && String(m[k]).trim() !== '') return String(m[k]).trim();
        if (entry[k] !== undefined && String(entry[k]).trim() !== '') return String(entry[k]).trim();
      }
      return '';
    };
    // 与 Python 版 _norm_match_fields 一致：uid ← uid/studentid/id，stno ← stno/student_number，name ← name/username；
    // match 为字符串时作为通用标识 key（条目顶层的 uid/stno/name 仍然优先）
    return {
      uid: get(['uid', 'studentid', 'id']), stno: get(['stno', 'student_number']), name: get(['name', 'username']),
      key: typeof entry.match === 'string' ? entry.match.trim() : '',
    };
  }

  function resolveStu(rows, match) {
    if (match.uid) {
      const c = rows.filter(r => r.uid === match.uid);
      return c.length === 1 ? c[0] : { __err: 'uid=' + match.uid + ' 匹配 ' + c.length + ' 人' };
    }
    if (match.stno) {
      const c = rows.filter(r => r.stno === match.stno);
      return c.length === 1 ? c[0] : { __err: '学号 ' + match.stno + ' 匹配 ' + c.length + ' 人' };
    }
    if (match.name) {
      // 显式姓名：只按姓名匹配，重名即报错
      const c = rows.filter(r => r.username === match.name);
      if (c.length === 1) return c[0];
      return { __err: c.length > 1 ? '姓名「' + match.name + '」重名 ' + c.length + ' 人，必须改用学号 stno 或 uid 指定' : '姓名「' + match.name + '」在学生列表中不存在（若未交卷请确认是否需要 collect_before 收卷）' };
    }
    if (match.key) {
      // 通用标识：先按学号/uid；匹配到多人立即报错，绝不继续按姓名猜
      let c = rows.filter(r => r.stno === match.key || r.uid === match.key);
      if (c.length === 1) return c[0];
      if (c.length > 1) return { __err: '标识「' + match.key + '」匹配多人' };
      c = rows.filter(r => r.username === match.key);
      if (c.length === 1) return c[0];
      return { __err: c.length > 1 ? '姓名「' + match.key + '」重名 ' + c.length + ' 人，必须改用学号 stno 或 uid 指定' : '未找到学生「' + match.key + '」（若未交请先收卷）' };
    }
    return { __err: '缺少 uid/stno/name' };
  }

  /** 收卷前的只读预检：名单能否匹配、有无重复、分数粗范围、blank_score 范围。与 Python 版 _precheck_before_collect 对应。 */
  function precheckBeforeCollect(rows, entries, popts, fullscore) {
    const errs = [];
    if (!entries.length) return ['students 计划为空，没有需要批改的学生。'];
    if (popts.blank_score !== undefined && popts.blank_score !== null) {
      const b = Number(popts.blank_score);
      if (!Number.isFinite(b) || b < 0 || (fullscore > 0 && b > fullscore)) errs.push('options.blank_score=' + popts.blank_score + ' 非法：必须是 0~满分（' + fullscore + '）之间的数字');
    }
    const seen = new Set();
    for (const e of entries) {
      const row = resolveStu(rows, normMatch(e));
      if (!row || row.__err) { errs.push((row && row.__err) || '匹配失败'); continue; }
      if (seen.has(row.uid)) { errs.push('计划中重复学生: ' + row.username); continue; }
      seen.add(row.uid);
      if (e.percent !== undefined && e.percent !== null) {
        const pct = toNum(e.percent, NaN);
        if (!Number.isFinite(pct) || pct < 0 || pct > 100) errs.push(row.username + ' percent 必须在 0~100 之间: ' + e.percent);
      } else if (e.score !== undefined && e.score !== null && !e.questions) {
        const sc = toNum(e.score, NaN);
        if (!Number.isFinite(sc) || sc < 0 || (fullscore > 0 && sc > fullscore)) errs.push(row.username + ' score=' + e.score + ' 非法或超过活动满分 ' + fullscore);
      }
    }
    return errs;
  }

  async function doCollect(kind, id, courseid) {
    if (kind === 'interact') {
      const r = await post('ReviewInteractApi/collectInteractStep', { stepid: id, courseid });
      await new Promise(r2 => setTimeout(r2, 1200));
      return { called: 'collectInteractStep', code: r.code };
    }
    const r = await post('ReviewTestpaperApi/collectTestpaper', { testpaperid: id, courseid });
    await new Promise(r2 => setTimeout(r2, 1200));
    return { called: 'collectTestpaper', code: r.code };
  }

  /** 结果条目的学生/小组标识（写入失败的结果也要能定位到人）。 */
  function resultKey(x) {
    if (!x) return '';
    if (x.uid) return x.uid;
    if (x.groupid) return x.groupid;
    const it = x.item;
    if (it && it.row) return it.row.uid;
    if (it && it.grow) return it.grow.groupid;
    return '';
  }

  /** 写入报告里的结果条目：失败项补上学生/小组标识与错误信息。 */
  function publicResult(x) {
    if (x && x.__error) {
      const who = (x.item && (x.item.row || x.item.grow)) || {};
      return {
        uid: who.uid || undefined, groupid: who.groupid || undefined,
        username: who.username || who.group_name || undefined, status: 'error', ok: false, error: x.__error,
      };
    }
    return x;
  }

  function snapshotKey(kind, r) {
    return kind === 'homework' ? JSON.stringify([String(r.grade), r.tcomment || '']) : JSON.stringify([String(r.lastgrade), String(r.state)]);
  }

  async function applyGroupPlan(c) {
    const { execute, kind, id, title, fullscore, popts, plan, forceWrite, collectReport } = c;
    const groupsNow = await fetchGroups(id);
    const errors = [];
    const warnings = [];
    const planned = [];
    const seen = new Set();
    if ((plan.students || []).length) errors.push('小组作业请使用 groups 数组（不要用 students，避免组内成员评语互相覆盖）。');
    for (const ge of (plan.groups || [])) {
      const gid = String(ge.groupid || (ge.match && ge.match.groupid) || '');
      const gname = ge.group_name || (ge.match && ge.match.group_name) || '';
      const cands = groupsNow.filter(x => (gid && x.groupid === gid) || (gname && x.group_name === gname));
      if (cands.length !== 1) { errors.push('小组定位失败（groupid=' + gid + ', group_name=' + gname + '）：匹配到 ' + cands.length + ' 个小组'); continue; }
      const grow = cands[0];
      if (seen.has(grow.groupid)) { errors.push('小组重复出现在计划中: ' + grow.groupid); continue; }
      seen.add(grow.groupid);
      if (popts.only_ungraded && grow.is_graded && !forceWrite) { warnings.push('已批且 only_ungraded=true，跳过小组 ' + (grow.group_name || grow.groupid)); continue; }
      const checks = [['score', ge.score]].concat(Object.entries(ge.member_scores || {}));
      for (const [label, v] of checks) {
        if (v === undefined || v === null) continue;
        const f = Number(v);
        if (!Number.isFinite(f) || f < 0 || f > fullscore) errors.push('小组 ' + (grow.group_name || grow.groupid) + ' ' + label + '=' + v + ' 超出 [0, ' + fullscore + ']');
      }
      planned.push({ grow, ge });
    }
    if (errors.length) {
      console.error('预检未通过，未写入任何分数。错误如下：', errors);
      return { ok: false, mode: execute ? 'EXECUTE' : 'DRY-RUN', kind, id, title, errors };
    }
    if (!execute) {
      console.table(planned.map(x => ({ 小组: x.grow.group_name, groupid: x.grow.groupid, 当前分: x.grow.grade, 统一分: x.ge.score, 成员分: JSON.stringify(x.ge.member_scores || {}), 新评语: x.ge.comment || '' })));
      console.log('DRY-RUN 预检通过，共 ' + planned.length + ' 个小组待处理。确认无误后执行：KTP.applyPlan(plan, {execute:true})');
      return { ok: true, mode: 'DRY-RUN', kind, id, title, fullscore, planned_count: planned.length, warnings, collect_report: collectReport };
    }
    if (!global.confirm('确认写入课堂派分数？\n活动：' + (title || kind) + '\n小组数：' + planned.length + '\n（建议先确认已做过 dry-run）')) {
      console.warn('用户取消了写入，未做任何修改。');
      return { ok: false, cancelled: true };
    }
    const results = await pool(planned, 3, async item => {
      const gid = item.grow.groupid;
      const ge = item.ge;
      const d0 = unwrap(await post('ReviewGroupApi/getGroupHomework', { homeworkid: id, groupid: gid })) || {};
      const ms = d0.studentList || [];
      const oldComment = d0.tcomment || '';
      const hasNewComment = ge.comment !== undefined && ge.comment !== null;
      const wroteScore = (ge.score !== undefined && ge.score !== null) || Object.keys(ge.member_scores || {}).length > 0;
      if (!wroteScore && !hasNewComment) return { groupid: gid, group_name: item.grow.group_name, status: 'unchanged', ok: true };
      // 1) 先给分：全组统一分（不传 studentid），再给指定成员差异分
      if (ge.score !== undefined && ge.score !== null) {
        await post('ReviewGroupApi/giveScore', { homeworkid: id, groupid: gid, score: scoreStr(ge.score) });
      }
      for (const [mkey, mval] of Object.entries(ge.member_scores || {})) {
        const m = ms.find(x => String(x.stno || '') === String(mkey) || String(x.uid || x.id || '') === String(mkey));
        if (!m) throw new Error('组内找不到成员 ' + mkey);
        await post('ReviewGroupApi/giveScore', { homeworkid: id, groupid: gid, studentid: String(m.uid || m.id), score: scoreStr(mval) });
      }
      // 2) 后写组评语：有新评语写新的；没给新评语但动了分数时把原评语写回（防止 giveScore 清空组评语）
      const expCm = hasNewComment ? String(ge.comment) : oldComment;
      if (hasNewComment) await post('ReviewGroupApi/giveComment', { homeworkid: id, groupid: gid, comment: expCm });
      else if (wroteScore && oldComment) await post('ReviewGroupApi/giveComment', { homeworkid: id, groupid: gid, comment: oldComment });
      // 3) 回读核对
      const d1 = unwrap(await post('ReviewGroupApi/getGroupHomework', { homeworkid: id, groupid: gid })) || {};
      let ok = (d1.tcomment || '') === expCm;
      const members = {};
      for (const m of (d1.studentList || [])) {
        const mu = String(m.uid || m.id || '');
        let exp = null;
        if (ge.score !== undefined && ge.score !== null) exp = Number(ge.score);
        for (const [mkey, mval] of Object.entries(ge.member_scores || {})) {
          if (String(mkey) === mu || String(mkey) === String(m.stno || '')) exp = Number(mval);
        }
        const mok = exp === null || (isScored(m.grade) && Math.abs(toNum(m.grade) - exp) < 1e-4);
        members[mu] = { grade: m.grade, expected: exp, ok: mok };
        if (!mok) ok = false;
      }
      return { groupid: gid, group_name: item.grow.group_name, status: ok ? 'ok' : 'verify_mismatch', ok, tcomment: d1.tcomment || '', members };
    });
    // 范围外小组零改动审计
    const groupsAfter = await fetchGroups(id);
    const snap = g => JSON.stringify([String(g.grade), g.tcomment || '']);
    const afterMap = {};
    groupsAfter.forEach(g => { afterMap[g.groupid] = g; });
    const touched = new Set(results.filter(x => x && x.status !== 'unchanged' && x.status !== 'skipped').map(resultKey));
    let untouchedChanged = 0;
    for (const b of groupsNow) {
      if (touched.has(b.groupid)) continue;
      const a = afterMap[b.groupid];
      if (!a || snap(a) !== snap(b)) untouchedChanged++;  // 写后列表里消失也算变更
    }
    const bad = results.filter(x => !x || !x.ok).map(publicResult);
    const report = {
      ok: bad.length === 0 && untouchedChanged === 0, mode: 'EXECUTE', kind, id, title, fullscore, collect_report: collectReport,
      total: results.length, failed: bad.length, bad, untouched_changed_count: untouchedChanged, results: results.map(publicResult),
    };
    downloadJson('ktp_grade_report_' + id + '.json', report);
    console.log(report.ok ? '全部回读核对通过！报告已下载。' : '存在未达预期项，请查看下载的报告文件。', report);
    return report;
  }

  async function applyStudentPlan(c) {
    const { execute, kind, id, courseid, title, fullscore, popts, plan, forceWrite } = c;
    let collectReport = c.collectReport;
    const entries = plan.students || [];
    let rows = await fetchRows(kind, id, courseid);
    // 收卷是不可逆的班级级写操作：先只读核对名单能匹配、无重复、分数粗范围，再单独 confirm，最后才收卷
    if (execute && collectReport && collectReport.will_collect) {
      const preErrs = precheckBeforeCollect(rows, entries, popts, fullscore);
      if (preErrs.length) {
        console.error('收卷前预检未通过：未执行强制收卷，也未写入任何分数。', preErrs);
        return { ok: false, mode: 'EXECUTE', kind, id, title, errors: preErrs, collect_report: { blocked_by_precheck: true } };
      }
      if (!global.confirm('即将强制全班收卷（不可撤销）：未交/未参与的学生会被系统生成空白已交卷。\n活动：' + (title || kind) + '\n确认继续？')) {
        console.warn('用户取消了强制收卷，未做任何修改。');
        return { ok: false, cancelled: true };
      }
      collectReport = await doCollect(kind, id, courseid);
      rows = await fetchRows(kind, id, courseid);
    }
    const planned = [];
    const errors = [];
    const warnings = [];
    const seen = new Set();
    let ignoredComments = 0;

    if ((kind === 'interact' || kind === 'testpaper') && popts.blank_score !== undefined && popts.blank_score !== null) {
      const b = Number(popts.blank_score);
      if (!Number.isFinite(b) || b < 0 || (fullscore > 0 && b > fullscore)) errors.push('options.blank_score=' + popts.blank_score + ' 非法：必须是 0~满分（' + fullscore + '）之间的数字');
    }

    for (const e of entries) {
      const row = resolveStu(rows, normMatch(e));
      if (!row || row.__err) { errors.push((row && row.__err) || '匹配失败'); continue; }
      if (seen.has(row.uid)) { errors.push('计划中重复学生: ' + row.username); continue; }
      seen.add(row.uid);

      if (kind === 'homework') {
        const sc = Number(e.score);
        if (e.score === undefined || e.score === null || !Number.isFinite(sc) || sc < 0 || sc > fullscore) {
          errors.push(row.username + ' 分数越界: ' + e.score + '（满分 ' + fullscore + '）'); continue;
        }
        if (!row.is_submitted && sc > 0 && !popts.allow_unsubmitted_nonzero) {
          errors.push(row.username + ' 未交，默认只能给 0 分，计划给了 ' + sc); continue;
        }
        const target = popts.allow_decimal ? sc : Math.floor(sc + 0.5);
        if (popts.only_ungraded && row.is_graded && !forceWrite) continue;
        planned.push({ row, entry: Object.assign({}, e, { _score: target }) });
      } else {
        if (e.comment) ignoredComments++;
        if (popts.only_ungraded && row.is_graded && !forceWrite) continue;
        if (kind === 'testpaper' && !row.is_submitted) {
          warnings.push(row.username + ' 当前未交卷，执行时会被跳过（不会写任何分数）');
          continue;
        }
        try {
          const det = await getDetail(kind, id, courseid, row.uid);
          const allBlank = isAllBlank(det, kind);
          const effEntry = (popts.blank_score !== undefined && popts.blank_score !== null && !e.questions && allBlank)
            ? Object.assign({}, e, { score: popts.blank_score, percent: undefined }) : e;
          const { targets, info } = computeQATargets(kind, det, effEntry, fullscore || row.fullscore, popts);
          const needAll = !row.is_graded || forceWrite;
          const writeMap = {};
          const qmap = {};
          det.lists.forEach(q => { qmap[q.id] = q; });
          for (const [qid, val] of Object.entries(targets)) {
            const ms = qmap[qid] && qmap[qid].myscore;
            if (needAll || !isScored(ms) || Math.abs(toNum(ms) - val) > 1e-6) writeMap[qid] = val;
          }
          if (info.clamped) warnings.push(row.username + ' 目标总分受客观题固定分或满分上限约束发生截断：' + JSON.stringify(info));
          if (info.ungraded_manual_left && info.ungraded_manual_left.length && !row.is_graded) {
            warnings.push(row.username + ' 尚未批阅，按题给分只覆盖了部分手动题（还有 ' + info.ungraded_manual_left.length + ' 道未给分），写入后平台可能不会把该生标为已批');
          }
          planned.push({ row, entry: e, writeMap, info, allBlank, det });
        } catch (err) {
          errors.push(row.username + ' 预检失败: ' + err.message);
        }
      }
    }

    if (ignoredComments > 0) console.warn('互动答题/测试没有教师文字评语栏，已忽略 ' + ignoredComments + ' 条 comment。');
    if (errors.length) {
      const collected = !!(collectReport && collectReport.called);
      console.error('预检未通过，未写入任何分数。' + (collected ? '（注意：强制收卷已执行，不可撤销）' : ''), errors);
      return { ok: false, mode: execute ? 'EXECUTE' : 'DRY-RUN', kind, id, title, errors, collect_report: collectReport };
    }
    if (!execute) {
      console.table(planned.slice(0, 30).map(p => ({
        姓名: p.row.username, 学号: p.row.stno,
        当前分: kind === 'homework' ? p.row.grade : p.row.lastgrade,
        目标: kind === 'homework' ? p.entry._score : (p.allBlank && popts.blank_score !== undefined && popts.blank_score !== null && !p.entry.questions ? '空白卷 -> ' + popts.blank_score : JSON.stringify(p.writeMap)),
        新评语: p.entry.comment || '',
      })));
      console.log('DRY-RUN 预检通过，共 ' + planned.length + ' 人待处理。确认无误后执行：KTP.applyPlan(plan, {execute:true})');
      return { ok: true, mode: 'DRY-RUN', kind, id, title, fullscore, planned_count: planned.length, warnings, collect_report: collectReport };
    }

    const scoreRange = planned.length
      ? (kind === 'homework' ? Math.min(...planned.map(p => p.entry._score)) + '~' + Math.max(...planned.map(p => p.entry._score)) : '按各计划分值/比例') : '0';
    if (!global.confirm('确认写入课堂派分数？\n活动：' + (title || kind) + '\n人数：' + planned.length + '\n目标分值范围：' + scoreRange + '\n（建议先确认已做过 dry-run）')) {
      console.warn('用户取消了写入，未做任何修改。');
      return { ok: false, cancelled: true };
    }

    const results = await pool(planned, 3, async item => {
      const r = item.row;
      if (kind === 'homework') {
        const oldScore = r.score_num;
        const newScore = item.entry._score;
        const hasCm = item.entry.comment !== undefined && item.entry.comment !== null;
        const newCm = hasCm ? String(item.entry.comment) : '';
        const scoreDiff = oldScore === null || Math.abs(oldScore - newScore) > 1e-6;
        const cmDiff = hasCm && newCm !== r.tcomment;
        const expCm = hasCm ? newCm : r.tcomment;
        let wrote = false;
        if (scoreDiff || forceWrite) {
          // 铁律：先 giveScoreBat（会清空评语），再 giveComment（没给新评语就写回原评语）
          await post('ReviewApi/giveScoreBat', { homeworkid: id, students: r.uid, score: scoreStr(newScore) });
          if (expCm) await post('ReviewApi/giveComment', { homeworkid: id, studentid: r.uid, comment: expCm });
          wrote = true;
        } else if (cmDiff) {
          // 只改评语时绝不调 giveScoreBat
          await post('ReviewApi/giveComment', { homeworkid: id, studentid: r.uid, comment: newCm });
          wrote = true;
        }
        if (!wrote) return { uid: r.uid, username: r.username, status: 'unchanged', ok: true, grade: r.grade, tcomment: r.tcomment };
        const d = await getDetail('homework', id, courseid, r.uid);
        const ok = String(d.mstatus) === '2' && isScored(d.grade) && Math.abs(toNum(d.grade) - newScore) < 1e-4 && (d.tcomment || '') === expCm;
        return { uid: r.uid, username: r.username, status: ok ? 'ok' : 'verify_mismatch', ok, grade: d.grade, tcomment: d.tcomment || '' };
      }
      // 互动/测试按题写入自愈合（最多 3 轮）
      const writeCount = Object.keys(item.writeMap).length;
      if (!writeCount && r.is_graded && !forceWrite) {
        return { uid: r.uid, username: r.username, status: 'unchanged', ok: true, lastgrade: r.lastgrade };
      }
      const path = kind === 'interact' ? 'ReviewInteractApi/giveSubjectScore' : 'ReviewTestpaperApi/giveSubjectScore';
      let pending = Object.assign({}, item.writeMap);
      let det = item.det;
      for (let round = 1; round <= 3 && Object.keys(pending).length; round++) {
        for (const [qid, val] of Object.entries(pending)) {
          const payload = { subjectid: qid, studentid: r.uid, score: scoreStr(val) };
          if (kind === 'testpaper') payload.courseid = courseid;
          await post(path, payload);
          await new Promise(rr => setTimeout(rr, 40));
        }
        await new Promise(rr => setTimeout(rr, 300));
        det = await getDetail(kind, id, courseid, r.uid);
        const qmap = {};
        det.lists.forEach(q => { qmap[q.id] = q; });
        const bad = {};
        for (const [qid, val] of Object.entries(pending)) {
          const ms = qmap[qid] && qmap[qid].myscore;
          if (!qmap[qid] || !isScored(ms) || Math.abs(toNum(ms) - val) > 1e-4) bad[qid] = val;
        }
        pending = bad;
      }
      const qOk = Object.keys(pending).length === 0;
      // 已批状态回读：先看答卷 gradeInfo.state，仍不是 2 再查列表
      let stateAfter = String((det.gradeInfo && det.gradeInfo.state) === undefined || det.gradeInfo.state === null ? '' : det.gradeInfo.state);
      if (stateAfter !== '2' || kind === 'testpaper') {
        const rowsNow = await fetchRows(kind, id, courseid);
        const rowNow = rowsNow.find(x => x.uid === r.uid);
        if (rowNow) stateAfter = String(rowNow.state);
      }
      const left = (item.info && item.info.ungraded_manual_left) || [];
      let note = null;
      if (stateAfter !== '2' && qOk && left.length) note = '仍有 ' + left.length + ' 道手动题未给分，平台未把该生标为已批';
      const ok = qOk && (stateAfter === '2' || note !== null);
      const res = { uid: r.uid, username: r.username, status: ok ? 'ok' : 'verify_mismatch', ok, unresolved: pending, state_after: stateAfter };
      if (note) res.state_note = note;
      return res;
    });

    // 范围外学生零改动审计 + 未交打 0 后提交状态复查
    const rowsAfter = await fetchRows(kind, id, courseid);
    const afterMap = {};
    rowsAfter.forEach(r => { afterMap[r.uid] = r; });
    const touched = new Set(results.filter(x => x && x.status !== 'unchanged' && x.status !== 'skipped').map(resultKey));
    let untouchedChanged = 0;
    for (const b of rows) {
      if (touched.has(b.uid)) continue;
      const a = afterMap[b.uid];
      if (!a || snapshotKey(kind, a) !== snapshotKey(kind, b)) untouchedChanged++;  // 写后列表里消失也算变更
    }
    let unsubmittedFlagBad = 0;
    if (kind === 'homework') {
      for (const p of planned) {
        const a = afterMap[p.row.uid];
        if (!p.row.is_submitted && p.entry._score === 0 && a && a.submit_state !== '--') unsubmittedFlagBad++;
      }
    }
    const bad = results.filter(x => !x || !x.ok).map(publicResult);
    const stateNotGraded = results.filter(x => x && x.state_note).map(x => ({ uid: x.uid, username: x.username, state_after: x.state_after, note: x.state_note }));
    const report = {
      ok: bad.length === 0 && untouchedChanged === 0 && unsubmittedFlagBad === 0, all_graded: stateNotGraded.length === 0,
      mode: 'EXECUTE', kind, id, title, fullscore, collect_report: collectReport,
      total: results.length, failed: bad.length, bad, untouched_changed_count: untouchedChanged, unsubmitted_zero_flag_bad: unsubmittedFlagBad,
      state_not_graded: stateNotGraded, results: results.map(publicResult),
    };
    if (stateNotGraded.length) console.warn('有 ' + stateNotGraded.length + ' 名学生未被平台标为已批（按题给分只覆盖了部分手动题），详见报告 state_not_graded。');
    downloadJson('ktp_grade_report_' + id + '.json', report);
    console.log(report.ok ? (stateNotGraded.length ? '所有写入均已核对通过，但有学生未被平台标为已批。报告已下载。' : '全部回读核对通过！报告已下载。') : '存在未达预期项，请查看下载的报告文件。', report);
    return report;
  }

  async function applyPlan(plan, opts = {}) {
    const execute = opts.execute === true;
    const activity = (plan && plan.activity) || {};
    const kind = activity.type || opts.kind;
    const id = String(activity.id || opts.id || '');
    const courseid = String(activity.courseid || opts.courseid || '');
    const popts = Object.assign({}, plan.options || {});
    if (opts.collect === true) popts.collect_before = true;

    if (!TOKEN) { console.error('未获取到登录 token，请先确认已登录课堂派教师账号。'); return { ok: false, error: 'no token' }; }
    if (!['interact', 'testpaper', 'homework', 'group_homework'].includes(kind)) {
      console.error('kind 必须是 interact / testpaper / homework / group_homework 之一');
      return { ok: false, error: 'unsupported kind' };
    }
    if (!id) { console.error('计划缺少 activity.id'); return { ok: false, error: 'missing activity id' }; }

    // 校验活动存在、已发布，并取得满分（发布状态不明同样拒绝）
    let act;
    try {
      act = await checkActivity(kind, id, courseid);
    } catch (e) {
      console.error('读取活动信息失败：', e.message);
      return { ok: false, error: String((e && e.message) || e) };
    }
    if (!act.ok) { console.error(act.error); return { ok: false, error: act.error }; }
    if (act.is_published !== true) {
      console.error('拒绝给未发布或发布状态不明的活动打分：' + (act.title || id));
      return { ok: false, error: 'unpublished activity' };
    }
    if (act.kind && act.kind !== kind) {
      // 计划类型与活动实际类型不符（如把个人作业计划用到小组作业上）：拒绝，绝不按错的接口写入
      console.error('该活动是' + KIND_NAMES[act.kind] + '（type=' + act.hw_type + '），与计划的' + KIND_NAMES[kind] + '不符；请修正 plan.activity.type');
      return { ok: false, error: 'kind mismatch' };
    }
    if ((kind === 'homework' || kind === 'group_homework') && !(act.fullscore > 0)) {
      console.error('无法获取该作业的满分，为防止超满分写入，拒绝执行');
      return { ok: false, error: 'unknown fullscore' };
    }

    let collectReport = null;
    if ((kind === 'interact' || kind === 'testpaper') && popts.collect_before) {
      // execute 时只标记「待收卷」：真正收卷在 applyStudentPlan 里、名单预检通过并单独 confirm 之后才发生
      collectReport = execute
        ? { will_collect: true }
        : { dry_run_only: true, will_collect: true, warning: '若加 execute:true 将强制全班收卷：未交学生会被系统生成空白已交卷！' };
    }

    const ctx = { execute, kind, id, courseid, title: act.title, fullscore: act.fullscore, popts, plan: plan || {}, forceWrite: opts.forceWrite === true, collectReport };
    return kind === 'group_homework' ? applyGroupPlan(ctx) : applyStudentPlan(ctx);
  }

  global.KTP = {
    __version: VERSION,
    apiBase: API_BASE,
    post, listActivities, export: exportData, applyPlan, downloadJson,
    // 供测试与排错使用的内部函数（不属于对外用法）
    _internals: { allocateScores, computeQATargets, htmlToText, isBlankAnswer, questionAnswered, isAllBlank, cleanRefAnswer, formatOptions, roundHalfUp },
  };
  console.log('%cKTP 批阅工具箱 v' + VERSION + ' 已加载', 'color:#2b7de9;font-weight:bold');
  console.log('可用方法：KTP.listActivities(courseid) | KTP.export({kind, id, courseid}) | KTP.applyPlan(plan, {execute})');
  console.log('API_BASE=' + API_BASE + '，登录 token ' + (TOKEN ? '已就绪（不显示内容）' : '未找到，请先登录课堂派！'));
})(window);
