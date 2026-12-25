/* QQ 消息台前端逻辑：全部消息文本走 textContent，避免群内容注入 HTML。 */
const S = { view: 'hits', group: 0, days: 7, streamDays: 9999, min: 75, q: '', offset: 0, hitGen: 0, streamGen: 0, cfg: null, status: null, groups: [], groupsAll: [], groupsAllReady: false,
  hitFilters: { starred: false, unread: false, feedback: '' }, adv: { who: '', note: '', date_from: '', date_to: '' },
  hitCursor: null, batch: false, batchSel: new Set(), batchRows: new Map(),
  notifySeq: localStorage.getItem('qqnotifyseq'),
  notifyReady: localStorage.getItem('qqnotifyseq') !== null,
  wbStatus: 'failed', wbOffset: 0, wbSel: new Set(), wbData: null, topicOpen: '', topicHours: 0,
  mediaOcrQ: '', ocrResult: null };
/* 桌面壳里页面走 qqmon:// 自定义协议，location.origin 未必带 host，绝对地址统一用这个拼 */
const APP_ORIGIN = location.protocol === 'qqmon:' ? 'qqmon://' + location.host : location.origin;
const V = document.getElementById('view');
const TB = document.getElementById('toolbar');
const CH = document.getElementById('chips');

/* 本机回环会随机把某条连接卡住十几秒（实测同一响应 60ms 与 19s 交替）。
   GET 是幂等的，超时后重试；POST 有副作用，只限时不重试。 */
const REQ_TIMEOUT = 9000;
async function reqRaw(u, init, retries, timeout) {
  let err = new Error('请求失败');
  for (let i = 0; i <= retries; i++) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeout || REQ_TIMEOUT);
    try {
      const r = await fetch(u, Object.assign({ cache: 'no-store', signal: ctl.signal }, init));
      return await r.json();
    } catch (e) {
      err = e;
    } finally {
      clearTimeout(timer);
    }
  }
  throw err;
}
const jget = (u) => reqRaw(u, null, 2).then((data) => {
  // 后端出错时返回 {error:...}，不能让它被当成空列表显示成「没有命中」
  if (data && !Array.isArray(data) && data.error) throw new Error(data.error);
  return data;
});
// ComfyUI 的 /object_info 全量有 15MB，实测要 20-30 秒，9 秒默认超时会误报失败
const SLOW_REQ_TIMEOUT = 90000;
const jpost = (u, body = {}, timeout = 0) => reqRaw(u, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
}, 0, timeout).then((data) => {
  if (!data || !data.ok) throw new Error((data && data.error) || '请求失败');
  return data;
});
let groupsAllPromise = null;
function ensureGroupsAll() {
  if (S.groupsAllReady) return Promise.resolve(S.groupsAll);
  if (!groupsAllPromise) {
    groupsAllPromise = jget('/api/groups_all').then((rows) => {
      S.groupsAll = rows;
      S.groupsAllReady = true;
      return rows;
    }).catch((error) => {
      groupsAllPromise = null;
      throw error;
    });
  }
  return groupsAllPromise;
}
function showToast(text) {
  let box = document.getElementById('appToast');
  if (!box) {
    box = el('div', 'app-toast');
    box.id = 'appToast';
    document.body.append(box);
  }
  box.textContent = text;
  box.classList.add('show');
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => box.classList.remove('show'), 3200);
}
async function refreshUserStats() {
  try {
    const stats = await jget('/api/feedback_stats');
    const badge = document.getElementById('navSaved');
    badge.textContent = stats.starred || '';
    badge.hidden = !stats.starred;
    if (!S.status) S.status = {};
    S.status.unread_hits = stats.unread || 0;
    const hits = document.getElementById('navHits');
    hits.textContent = stats.unread || 0;
    hits.hidden = !stats.unread;
  } catch { /* 状态统计失败不影响消息浏览 */ }
}
async function setMsgState(row, patch) {
  const r = await fetch('/api/msg_state', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ rowid: String(row.rowid), ...patch }),
  }).then(x => x.json());
  if (!r.ok) { showToast('保存失败：' + (r.error || '未知错误')); return false; }
  const wasRead = !!row.is_read;
  Object.assign(row, r.state);
  if (patch.is_read !== undefined && !!patch.is_read !== wasRead) {
    const delta = patch.is_read ? -1 : 1;
    if (!S.status) S.status = {};
    S.status.unread_hits = Math.max(0, Number(S.status.unread_hits || 0) + delta);
    const group = S.groups.find(g => g.code === row.code);
    if (group) {
      group.unread = Math.max(0, Number(group.unread || 0) + delta);
      const badge = document.querySelector(`#sessionItems .session-item[data-code="${row.code}"] .session-badge`);
      if (badge) {
        badge.textContent = group.unread > 999 ? '999+' : group.unread;
        badge.hidden = !group.unread;
        badge.classList.toggle('hot', group.unread > 0);
      }
    }
  }
  syncMsgNode(row);
  refreshUserStats();
  return true;
}
function syncMsgNode(row) {
  const node = document.querySelector(`.msg-hit[data-rowid="${row.rowid}"]`);
  if (!node) return;
  node.dataset.unread = row.is_read ? '0' : '1';
  node.dataset.manualUnread = row.manual_unread ? '1' : '0';
  const labels = [
    ['收藏 / 取消收藏', row.starred ? '★ 已收藏' : '☆ 收藏'],
    ['切换已读状态', row.is_read ? '✓ 已读' : '标为已读'],
    ['标记为有用', row.feedback === 1 ? '✓ 有用' : '有用'],
    ['标记为误报', row.feedback === -1 ? '✓ 误报' : '误报'],
  ];
  for (const [title, text] of labels) {
    const button = node.querySelector(`.msg-action[title="${title}"]`);
    if (button) button.textContent = text;
  }
  let tag = node.querySelector('.tag-chip');
  if (row.tags && !tag) {
    tag = el('span', 'ct-chip tag-chip');
    node.querySelector('.msg-meta-row')?.append(tag);
  }
  if (tag) {
    tag.textContent = row.tags;
    tag.hidden = !row.tags;
  }
  let note = node.querySelector('.msg-note');
  const noteButton = node.querySelector('.msg-action[title="编辑备注"]');
  if (noteButton) noteButton.textContent = row.note ? '备注●' : '备注';
  if (row.note && !note) {
    note = el('div', 'msg-note');
    node.querySelector('.msg-body')?.append(note);
  }
  if (note) {
    note.textContent = row.note;
    note.hidden = !row.note;
  }
}
function inQuietHours(notice) {
  const hour = new Date().getHours();
  const start = +notice.quiet_start, end = +notice.quiet_end;
  if (start === end) return false;
  return start < end ? hour >= start && hour < end : hour >= start || hour < end;
}
async function pollNotifications() {
  const notice = S.cfg && S.cfg.notifications;
  if (!notice) return;
  const groups = (notice.groups || []).join(',');
  try {
    if (S.notifySeq === null || S.notifySeq === undefined || S.notifySeq === '') {
      const base = await jget(`/api/new_hits?baseline=1&min=0&groups=`);
      const seq = base.length ? String(base[0].seq || 0) : '0';
      S.notifySeq = seq;
      localStorage.setItem('qqnotifyseq', seq);
      S.notifyReady = true;
      return;
    }
    let after = /^\d+$/.test(String(S.notifySeq)) ? String(S.notifySeq) : '0';
    const rows = await jget(`/api/new_hits?after=${encodeURIComponent(after)}&min=${notice.min_score || 0}&groups=${encodeURIComponent(groups)}`);
    if (!rows.length) { S.notifyReady = true; return; }
    const maxSeq = rows.reduce((m, r) => {
      const n = BigInt(String(r.seq ?? 0));
      return n > BigInt(m) ? String(n) : m;
    }, after);
    S.notifySeq = maxSeq;
    localStorage.setItem('qqnotifyseq', maxSeq);
    if (!S.notifyReady) { S.notifyReady = true; return; }
    if (!notice.enabled || inQuietHours(notice) || typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
    for (const row of rows.slice().reverse()) {
      const text = (row.text || '').replace(/\s+/g, ' ').slice(0, 100);
      const n = new Notification(`${row.name || '群消息'} · ${row.score} 分`, { body: text, tag: 'qq-hit-' + String(row.rowid) });
      n.onclick = () => { window.focus(); location.hash = 'hits'; };
    }
  } catch { /* 通知轮询失败时静默重试 */ }
}
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = String(text);
  return n;
}
function fmtTime(ts, withDate) {
  const d = new Date(ts * 1000);
  const p = (x) => String(x).padStart(2, '0');
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
  return withDate ? `${d.getMonth() + 1}/${p(d.getDate())} ${hm}` : hm;
}
const dayKey = (ts) => new Date(ts * 1000).toDateString();
function fmtAgo(seconds) {
  if (seconds == null) return '—';
  if (seconds < 60) return `${seconds} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
}

/* ===== 顶栏状态 ===== */
function renderChips() {
  const st = S.status || {};
  CH.innerHTML = '';
  const snap = st.snapshot && st.snapshot.pct < 100 ? st.snapshot : null;
  const items = [
    ['最后轮询', st.last_poll || '—'],
    ['最新消息', fmtAgo(st.lag)],
    snap ? ['磁盘占用', `${snap.stage} ${snap.pct}%`]
         : ['采集耗时', st.cycle_secs == null ? '—' : st.cycle_secs + ' 秒'],
    ['今日精品', st.hits_today],
    ['待打分', st.pending],
  ];
  for (const [k, v] of items) {
    const c = el('span', 'ct-chip');
    c.append(el('span', null, k + ' '), el('b', null, v == null ? '—' : v));
    CH.append(c);
  }
  // 侧栏：计数徽章（0 时隐藏）、在线点、状态胶囊、用户卡片
  const badge = document.getElementById('navHits');
  const n = st.unread_hits == null ? 0 : st.unread_hits;
  badge.textContent = n > 999 ? '999+' : n;
  badge.hidden = !n;
  badge.title = '未读精品消息';
  const dot = document.getElementById('userDot');
  dot.className = 'user-dot' + (st.running ? '' : ' off');
  dot.title = st.running ? '监控运行中' : '监控未响应';
  const pill = document.getElementById('runPill');
  pill.textContent = st.running ? '监控中' : '已停止';
  pill.className = 'pill-flag' + (st.running ? '' : ' off');
  const name = st.account_nick || st.account || '本机 QQ';
  document.getElementById('userName').textContent = name;
  document.getElementById('userInitial').textContent = String(name).slice(0, 1).toUpperCase();
}

/* ===== 会话列表 ===== */
let sessionSig = '';
function renderSessions() {
  const box = document.getElementById('sessionItems');
  const kw = document.getElementById('sessionSearch').value.trim();
  const list = S.groups.filter(g => !kw || (g.name || '').includes(kw) || String(g.code).includes(kw));
  document.getElementById('sessionCount').textContent = `${list.length} / ${S.groups.length}`;
  // 15 秒轮询会反复调用：数据没变就不重建，变了也保留滚动位置
  const sig = S.group + '|' + kw + '|' + list.map(g => `${g.code}:${g.unread || 0}:${g.last || 0}:${g.name || ''}`).join(',');
  if (sig === sessionSig && box.childElementCount) return;
  sessionSig = sig;
  const top = box.scrollTop;
  box.innerHTML = '';
  const items = document.createDocumentFragment();
  for (const g of list) {
    const b = el('button', 'session-item' + (S.group === g.code ? ' active' : ''));
    b.dataset.code = String(g.code);
    const av = el('div', 'avatar', (g.name || '?').slice(0, 1));
    const meta = el('div', 'session-meta');
    meta.append(el('b', null, g.name || `群 ${g.code}`), el('span', null, `${g.code} · ${fmtTime(g.last, true)}`));
    const badge = el('div', 'session-badge' + (g.unread > 0 ? ' hot' : ''), g.unread > 999 ? '999+' : (g.unread || 0));
    badge.title = '未读精品消息';
    badge.hidden = !g.unread;
    b.append(av, meta, badge);
    b.onclick = () => { S.group = S.group === g.code ? 0 : g.code; S.offset = 0; paint(); };
    items.append(b);
  }
  box.append(items);
  box.scrollTop = top;
}

/* ===== 工具栏 ===== */
function toolbarHits(saved = false) {
  TB.innerHTML = '';
  const sel = el('select', 'ct-select');
  sel.style.width = '190px';
  const groupOptions = document.createDocumentFragment();
  groupOptions.append(opt(0, '全部群'));
  for (const g of S.groups) groupOptions.append(opt(g.code, g.name || `群 ${g.code}`));
  sel.append(groupOptions);
  sel.value = S.group;
  sel.onchange = () => { S.group = +sel.value; S.offset = 0; paint(); };
  const days = el('select', 'ct-select');
  days.style.width = '104px';
  for (const [v, t] of [[1, '今天'], [3, '近3天'], [7, '近7天'], [30, '近30天'], [9999, '全部']]) days.append(opt(v, t));
  days.value = S.days;
  days.onchange = () => { S.days = +days.value; S.offset = 0; paint(); };
  const min = el('input', 'ct-input');
  min.type = 'number'; min.min = 0; min.max = 100; min.value = S.min; min.style.width = '82px';
  const q = el('input', 'ct-input');
  q.placeholder = '全文搜正文/理由/图片文字'; q.value = S.q; q.style.width = '190px';
  const go = el('button', 'ct-btn ct-btn-primary', '筛选');
  go.onclick = () => { S.min = +min.value || 0; S.q = q.value.trim(); S.hitCursor = null; S.offset = 0; paint(); };
  q.onkeydown = (e) => { if (e.key === 'Enter') go.click(); };
  const starred = el('label', 'ct-switch');
  const starCb = el('input'); starCb.type = 'checkbox'; starCb.checked = saved || S.hitFilters.starred; starCb.disabled = saved;
  starred.append(starCb, el('span'), document.createTextNode(' 只看收藏'));
  starCb.onchange = () => { S.hitFilters.starred = starCb.checked; S.hitCursor = null; S.offset = 0; paint(); };
  const unread = el('label', 'ct-switch');
  const unreadCb = el('input'); unreadCb.type = 'checkbox'; unreadCb.checked = S.hitFilters.unread;
  unread.append(unreadCb, el('span'), document.createTextNode(' 未读'));
  unreadCb.onchange = () => { S.hitFilters.unread = unreadCb.checked; S.hitCursor = null; S.offset = 0; paint(); };
  const feedback = el('select', 'ct-select');
  feedback.style.width = '100px';
  feedback.append(opt('', '全部反馈'), opt('1', '有用'), opt('-1', '误报'));
  feedback.value = S.hitFilters.feedback;
  feedback.onchange = () => { S.hitFilters.feedback = feedback.value; S.hitCursor = null; S.offset = 0; paint(); };
  const advActive = !!(S.adv.who || S.adv.note || S.adv.date_from || S.adv.date_to);
  const advBtn = el('button', 'ct-btn' + (advActive ? ' ct-btn-primary' : ''), advActive ? '高级筛选 ●' : '高级筛选');
  advBtn.onclick = openAdvDialog;
  const batchBtn = el('button', 'ct-btn' + (S.batch ? ' ct-btn-primary' : ''), S.batch ? '退出批量' : '批量整理');
  batchBtn.onclick = () => {
    S.batch = !S.batch;
    S.batchSel = new Set();
    S.hitCursor = null;
    paint();
  };
  TB.append(label('群', sel), label('时间', days), label('最低分', min), label('关键词', q), go,
    starred, unread, label('反馈', feedback), advBtn);
  if (advActive) {
    const clearAdv = el('button', 'ct-btn', '清除高级');
    clearAdv.onclick = () => {
      S.adv = { who: '', note: '', date_from: '', date_to: '' };
      S.hitCursor = null; S.offset = 0; paint();
    };
    TB.append(clearAdv);
  }
  if (!saved) TB.append(batchBtn);
}
function toolbarStream() {
  TB.innerHTML = '';
  if (!S.group) { TB.append(el('span', 'ct-hint', '先在左边选一个群')); return; }
  const days = el('select', 'ct-select');
  days.style.width = '120px';
  for (const [v, t] of [[1, '今天'], [3, '近3天'], [7, '近7天'], [30, '近30天'], [9999, '全部']]) days.append(opt(v, t));
  days.value = S.streamDays;
  days.onchange = () => { S.streamDays = +days.value; S.offset = 0; paint(); };
  const only = el('label', 'ct-switch');
  const cb = el('input'); cb.type = 'checkbox'; cb.checked = S.onlyHits;
  const sp = el('span');
  only.append(cb, sp, document.createTextNode(' 只看精品'));
  cb.onchange = () => { S.onlyHits = cb.checked; S.offset = 0; paint(); };
  const rematch = el('button', 'ct-btn', '重新匹配本地图片');
  rematch.type = 'button';
  rematch.onclick = async () => {
    rematch.disabled = true;
    rematch.textContent = '正在扫描本机缓存…';
    try {
      const r = await fetch('/api/media/resolve', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }).then(x => x.json());
      if (!r.ok) throw new Error(r.error || '匹配接口返回失败');
      dialog('本地图片匹配完成', `补灌 ${r.scanned || 0} 条，待匹配 ${r.pending ?? 0} 个，新匹配上 ${r.resolved ?? 0} 个，回链补文件 ${r.relinked ?? 0} 个。`);
      paint();
    } catch (e) {
      dialog('匹配失败', e.message);
    } finally {
      rematch.disabled = false;
      rematch.textContent = '重新匹配本地图片';
    }
  };
  TB.append(label('时间', days), only, rematch,
    el('span', 'ct-hint', '灰底=被判过但没到线；蓝边=已进精品；图片懒加载，视频不自动缓存'));
}
function opt(v, t) { const o = el('option'); o.value = v; o.textContent = t; return o; }
function label(text, node) {
  const w = el('span', null);
  w.style.cssText = 'display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary)';
  w.append(el('span', null, text), node);
  return w;
}

/* ===== 气泡 ===== */
function humanBytes(n) {
  n = +n || 0;
  if (n >= 2 ** 20) return (n / 2 ** 20).toFixed(n >= 2 ** 30 ? 0 : 1) + ' MB';
  if (n >= 2 ** 10) return (n / 2 ** 10).toFixed(0) + ' KB';
  return n + ' B';
}

function renderMessageMedia(row) {
  const items = row.media || [];
  if (!items.length) return null;
  const box = el('div', 'msg-media');
  const images = items.filter(x => x.kind === 'image');
  const cached = images.filter(x => x.hash);
  const missing = images.filter(x => !x.hash);
  if (cached.length) {
    const grid = el('div', 'msg-media-grid');
    let expanded = false;
    const fill = () => {
      grid.innerHTML = '';
      for (const item of expanded ? cached : cached.slice(0, 4)) {
        const btn = el('button', 'msg-media-thumb');
        btn.type = 'button';
        btn.title = item.name;
        btn.onclick = () => previewImage(item.hash, item.name);
        const im = el('img');
        im.src = '/api/media/' + item.hash + '?thumb=1';
        im.alt = item.name;
        im.loading = 'lazy';
        im.decoding = 'async';
        if (item.width > 0 && item.height > 0 && item.width < 50000 && item.height < 50000) {
          im.style.aspectRatio = item.width + ' / ' + item.height;
        }
        im.onerror = () => { btn.textContent = '原图加载失败'; btn.classList.add('failed'); };
        btn.append(im);
        grid.append(btn);
      }
    };
    fill();
    box.append(grid);
    if (cached.length > 4) {
      const more = el('button', 'msg-media-more', `展开其余 ${cached.length - 4} 张`);
      more.type = 'button';
      more.onclick = () => { expanded = !expanded; more.textContent = expanded ? '收起图片' : `展开其余 ${cached.length - 4} 张`; fill(); };
      box.append(more);
    }
  }
  if (missing.length) {
    const grid = el('div', 'msg-media-grid');
    for (const item of missing.slice(0, 4)) {
      const tile = el('button', 'msg-media-thumb msg-media-placeholder');
      tile.type = 'button';
      tile.title = `${item.name}\n点击尝试下载原图；也可以在 QQ 里打开这条消息，缓存后会自动补上`;
      tile.append(el('span', null, '图片未缓存'), el('span', 'msg-media-hint', '点击下载原图'));
      tile.onclick = () => fetchMissingImage(tile, row.rowid, item);
      grid.append(tile);
    }
    box.append(grid);
  }
  if (images.length > cached.length) {
    box.append(el('div', 'msg-media-missing',
      `${images.length - cached.length} 张图片本机 QQ 尚未下载；点占位图可尝试下载原图，或在 QQ 里打开这条消息后自动补上`));
  }
  for (const item of items.filter(x => x.kind === 'video')) {
    const card = el('div', 'msg-media-video');
    card.append(el('span', 'msg-media-play', '▶'), el('b', null, item.name));
    card.append(el('span', 'ct-hint', item.bytes ? humanBytes(item.bytes) : '视频'));
    card.append(el('span', 'ct-hint', '仅显示卡片，不自动下载或缓存'));
    box.append(card);
  }
  return box;
}

function editNoteDialog(row) {
  document.getElementById('dialogTitle').textContent = '消息备注';
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const ta = el('textarea', 'ct-textarea');
  ta.rows = 6;
  ta.value = row.note || '';
  ta.placeholder = '写下这条消息为什么值得保留、后续要做什么…';
  const save = el('button', 'ct-btn ct-btn-primary', '保存备注');
  save.onclick = async () => {
    save.disabled = true;
    const ok = await setMsgState(row, { note: ta.value });
    if (ok) document.getElementById('dialog').close();
    else save.disabled = false;
  };
  body.append(ta, save);
  document.getElementById('dialog').showModal();
}

function renderVoiceMessage(row) {
  const voice = row.voice;
  if (!voice || !voice.id) return null;
  const box = el('div', 'msg-voice');
  const top = el('div', 'msg-voice-top');
  const play = el('button', 'msg-voice-play', '▶');
  play.type = 'button';
  play.title = voice.playable ? '播放本机语音' : '本机没有可播放的语音缓存';
  play.disabled = !voice.playable;
  const audio = new Audio(`/api/voice/audio?id=${encodeURIComponent(voice.id)}`);
  audio.preload = 'none';
  play.onclick = () => {
    if (!audio.paused) { audio.pause(); return; }
    audio.play().catch(() => showToast('语音暂时无法播放，可能是本机音频缓存已移除'));
  };
  audio.onplay = () => { play.textContent = 'Ⅱ'; };
  audio.onpause = () => { play.textContent = '▶'; };
  audio.onended = () => { play.textContent = '▶'; audio.currentTime = 0; };
  const name = el('span', null, voice.duration ? `语音 ${voice.duration}"` : '语音');
  top.append(play, name);
  box.append(top);
  if (voice.text) {
    box.append(el('div', 'msg-voice-text', voice.text));
    const copy = el('button', 'msg-voice-copy', '复制文本');
    copy.type = 'button';
    copy.onclick = async () => {
      try { await navigator.clipboard.writeText(voice.text); showToast('语音文本已复制'); }
      catch { showToast('复制失败，请手动选择文本'); }
    };
    box.append(copy);
    if (!voice.playable) {
      const badge = el('span', 'msg-voice-status', 'QQ 已提供语音文本');
      badge.title = '这条消息自带转写文本，无需本地语音模型';
      box.append(badge);
      return box;
    }
  } else {
    const status = el('span', 'msg-voice-status', voice.status === 'done' ? '未识别到语音内容'
      : voice.status === 'error' ? '转写失败，可重新转写'
      : voice.status === 'missing' ? '本机没有这段语音的 AMR 缓存' : '等待本地转写');
    box.append(status);
  }
  const retry = el('button', 'msg-voice-retry', voice.text ? '重新转写' : voice.status === 'missing' ? '重新扫描缓存' : '开始转写');
  retry.type = 'button';
  retry.onclick = () => {
    if (voice.status === 'missing') {
      retry.disabled = true;
      retry.textContent = '扫描本机缓存…';
      jpost('/api/voice/backfill', {}).then((r) => {
        showToast(`扫描完成：匹配 ${r.matched || 0} 条，本机可用语音 ${r.available || 0} 条`);
        paint();
      }).catch((e) => {
        retry.disabled = false;
        retry.textContent = '重新扫描缓存';
        showToast(e.message || '语音缓存扫描失败');
      });
      return;
    }
    voiceStatusJob(voice.id, retry);
  };
  box.append(retry);
  return box;
}

function voiceStatusJob(id, button) {
  if (button._voiceTimer) return;
  button.disabled = true;
  button.textContent = '已提交…';
  let stopped = false;
  const stop = (text) => {
    stopped = true;
    button._voiceTimer = null;
    button.disabled = false;
    button.textContent = text;
  };
  const check = async () => {
    if (stopped) return;
    try {
      const r = await jget(`/api/voice/status?id=${encodeURIComponent(id)}`);
      if (r.status === 'done' || r.status === 'error') {
        stop(r.status === 'done' ? '已完成' : '重试');
        paint();
        return;
      }
      if (r.status === 'missing') {
        stop('重新扫描');
        showToast(r.error || '本机没有这段语音缓存');
        paint();
        return;
      }
      button.textContent = r.status === 'running' ? '转写中…' : '排队中…';
    } catch { button.textContent = '查询失败'; }
    if (!stopped) button._voiceTimer = setTimeout(check, 1500);
  };
  jpost('/api/voice/transcribe', { id }).then((r) => {
    if (r.status === 'missing') {
      stop('重新扫描');
      showToast(r.error || '本机没有这段语音缓存');
      paint();
    }
  }).catch((e) => {
    stop('提交失败，重试');
    showToast(e.message || '语音转写提交失败');
  });
  if (!stopped) button._voiceTimer = setTimeout(check, 800);
}

function bubble(row, isHit, hideGroup) {
  const wrap = el('div', 'msg' + (row.mine ? ' mine' : '') + (isHit ? ' msg-hit' : ''));
  wrap.dataset.rowid = String(row.rowid);
  wrap.dataset.code = String(row.code || 0);
  wrap.dataset.unread = isHit && !row.is_read ? '1' : '0';
  wrap.dataset.manualUnread = row.manual_unread ? '1' : '0';
  wrap._row = row;
  if (S.batch && isHit) {
    wrap.classList.add('batch-on');
    const check = el('label', 'msg-check');
    const cb = el('input');
    cb.type = 'checkbox';
    cb.checked = S.batchSel.has(String(row.rowid));
    cb.onchange = () => {
      const id = String(row.rowid);
      if (cb.checked) S.batchSel.add(id); else S.batchSel.delete(id);
      updateBatchBar();
    };
    check.append(cb);
    wrap.append(check);
  }
  wrap.append(el('div', 'avatar', (row.who || '?').slice(0, 1)));
  const body = el('div', 'msg-body');
  const head = el('div', 'msg-head');
  head.append(el('b', null, row.who || '(未知)'), el('span', null, fmtTime(row.ts, true)));
  if (!hideGroup && !row.mine && row.gname) head.append(el('span', null, '·'), el('span', null, row.gname));
  const copy = el('button', 'msg-copy', '复制');
  copy.type = 'button';
  copy.title = '复制这条消息的完整文本';
  copy.disabled = !(row.text || '').trim();
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(row.text || '');
      copy.textContent = '已复制';
      setTimeout(() => { copy.textContent = '复制'; }, 1500);
    } catch {
      showToast('复制失败，请手动选择文本');
    }
  };
  const comfyBtn = el('button', 'msg-copy msg-comfy', '出图');
  comfyBtn.type = 'button';
  comfyBtn.title = '把这条消息的文本当提示词，直接发给 ComfyUI 工作流';
  comfyBtn.disabled = !(row.text || '').trim();
  comfyBtn.onclick = () => openComfy((row.text || '').trim());
  const acts = el('div', 'msg-tools');
  acts.append(copy, comfyBtn);
  body.append(head, acts);
  const bub = el('div', 'bubble');
  const media = renderMessageMedia(row);
  const voice = renderVoiceMessage(row);
  const mediaOnly = media && !(row.text || '').replace(/\[(图片|视频)\]/g, '').trim();
  const voiceRemainder = (row.text || '').replace(/\[语音\]\s*\d*\s*["″]?/g, '').trim();
  const voiceOnly = voice && (!voiceRemainder || (voice.text && voiceRemainder === voice.text.trim()));
  if (!mediaOnly && !voiceOnly) bub.textContent = row.text || '(空)';
  if (!mediaOnly && !voiceOnly) body.append(bub);
  if (voice) body.append(voice);
  if (media) body.append(media);
  if (isHit) {
    const meta = el('div', 'msg-meta-row');
    const pill = el('span', 'score-pill' + (row.score >= 85 ? '' : row.score >= 75 ? ' mid' : ' low'), row.score);
    meta.append(pill, el('span', 'why', row.why || ''));
    for (const sig of (row.sig || '').split('/').filter(Boolean)) meta.append(el('span', 'ct-chip', sig));
    const btn = el('button', 'ct-btn', '看上下文');
    const box = el('div', 'ctx-box');
    btn.onclick = async () => {
      box.classList.toggle('open');
      if (box.childElementCount || !box.classList.contains('open')) return;
      box.append(el('div', 'ct-hint', '加载中…'));
      const rows = await jget(`/api/context?code=${row.code}&ts=${row.ts}`);
      box.innerHTML = '';
      if (!rows.length) { box.append(el('div', 'ct-hint', '这个时间点没有本地记录')); return; }
      for (const r of rows) {
        const line = el('div', 'ctx-line' + (r.hit ? ' hit' : ''));
        line.append(el('span', 't', fmtTime(r.ts)), el('b', null, r.who || '?'), el('span', 'x', r.text || ''));
        box.append(line);
      }
    };
    meta.append(btn);
    if (row.tags) meta.append(el('span', 'ct-chip tag-chip', row.tags));
    const actions = el('div', 'msg-actions');
    const action = (text, title, fn) => {
      const b = el('button', 'msg-action', text);
      b.type = 'button';
      b.title = title;
      b.onclick = fn;
      actions.append(b);
      return b;
    };
    action(row.starred ? '★ 已收藏' : '☆ 收藏', '收藏 / 取消收藏', () => setMsgState(row, { starred: row.starred ? 0 : 1 }));
    action(row.is_read ? '✓ 已读' : '标为已读', '切换已读状态', () => setMsgState(row, { is_read: row.is_read ? 0 : 1 }));
    action(row.feedback === 1 ? '✓ 有用' : '有用', '标记为有用', () => setMsgState(row, { feedback: 1, feedback_reason: '有用' }));
    action(row.feedback === -1 ? '✓ 误报' : '误报', '标记为误报', () => setMsgState(row, { feedback: -1, feedback_reason: '误报' }));
    action('标签', '编辑标签', () => {
      const value = prompt('标签（多个用逗号分隔）', row.tags || '');
      if (value !== null) setMsgState(row, { tags: value });
    });
    action(row.note ? '备注●' : '备注', '编辑备注', () => editNoteDialog(row));
    if (row.note) body.append(el('div', 'msg-note', row.note));
    body.append(meta, actions, box);
  }
  wrap.append(body);
  return wrap;
}

const pendingAutoRead = new Map();
let autoReadTimer = 0;
let autoReadObserver = null;
function applyAutoRead(id, code) {
  const node = document.querySelector(`.msg-hit[data-rowid="${id}"]`);
  if (node) {
    node.dataset.unread = '0';
    node.dataset.manualUnread = '0';
    if (node._row) {
      node._row.is_read = 1;
      node._row.manual_unread = 0;
    }
    const action = node.querySelector('.msg-action[title="切换已读状态"]');
    if (action) action.textContent = '✓ 已读';
  }
  if (!S.status) S.status = {};
  S.status.unread_hits = Math.max(0, Number(S.status.unread_hits || 0) - 1);
  const top = document.getElementById('navHits');
  top.textContent = S.status.unread_hits > 999 ? '999+' : S.status.unread_hits;
  top.hidden = !S.status.unread_hits;
  const group = S.groups.find(g => g.code === code);
  if (group) group.unread = Math.max(0, Number(group.unread || 0) - 1);
  const badge = document.querySelector(`#sessionItems .session-item[data-code="${code}"] .session-badge`);
  if (badge) {
    const n = group ? group.unread : 0;
    badge.textContent = n > 999 ? '999+' : n;
    badge.hidden = !n;
    badge.classList.toggle('hot', n > 0);
  }
}
async function flushAutoRead() {
  autoReadTimer = 0;
  if (!pendingAutoRead.size) return;
  const batch = [...pendingAutoRead.values()];
  pendingAutoRead.clear();
  try {
    const result = await jpost('/api/read', { rowids: batch.map(x => x.id) });
    for (const id of result.rowids || []) {
      const item = batch.find(x => x.id === id);
      if (item) applyAutoRead(id, item.code);
    }
  } catch { /* 下一次重绘会再次观察未读消息 */ }
}
function observeHitReads() {
  if (!autoReadObserver) {
    autoReadObserver = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting || entry.intersectionRect.height < 120) continue;
        const node = entry.target;
        if (node.dataset.manualUnread === '1') continue;
        const id = node.dataset.rowid;
        autoReadObserver.unobserve(node);
        if (!pendingAutoRead.has(id)) pendingAutoRead.set(id, { id, code: Number(node.dataset.code || 0), node });
      }
      if (pendingAutoRead.size) {
        clearTimeout(autoReadTimer);
        autoReadTimer = setTimeout(flushAutoRead, 250);
      }
    }, { root: V, threshold: 0 });
  }
  for (const node of V.querySelectorAll('.msg-hit[data-unread="1"][data-manual-unread="0"]')) autoReadObserver.observe(node);
}

function bindAutoLoad(button, loader) {
  let loading = false;
  let observer = null;
  const run = async () => {
    if (loading) return;
    let failed = false;
    loading = true;
    button.disabled = true;
    if (observer) observer.disconnect();
    try {
      await loader();
    } catch (e) {
      failed = true;
      showToast('加载失败：' + (e.message || e));
    } finally {
      loading = false;
      if (failed && button.isConnected) {
        button.disabled = false;
        if (observer) observer.observe(button);
      } else if (button.isConnected) {
        button.closest('.more')?.remove();
      }
    }
  };
  button.onclick = run;
  if ('IntersectionObserver' in window) {
    observer = new IntersectionObserver((entries) => {
      if (entries.some(entry => entry.isIntersecting)) run();
    }, { rootMargin: '500px 0px' });
    observer.observe(button);
  }
}

function hitDayLabel(ts) {
  return fmtTime(ts, true).split(' ')[0] + ' ' + new Date(ts * 1000).toLocaleDateString('zh-CN', { weekday: 'long' });
}

function renderBatchBar() {
  const bar = el('div', 'batch-bar');
  const count = el('span', 'batch-count', '已选 0 条');
  count.id = 'batchCount';
  const btn = (text, fn, cls) => {
    const b = el('button', 'ct-btn' + (cls ? ' ' + cls : ''), text);
    b.type = 'button';
    b.onclick = fn;
    return b;
  };
  const all = btn('全选已加载', () => batchSelectAll(true));
  const none = btn('清空', () => batchSelectAll(false));
  const star = btn('收藏', () => batchApply({ starred: 1 }));
  const unstar = btn('取消收藏', () => batchApply({ starred: 0 }));
  const read = btn('标为已读', () => batchApply({ is_read: 1 }));
  const unread = btn('标为未读', () => batchApply({ is_read: 0 }));
  const useful = btn('有用', () => batchApply({ feedback: 1 }));
  const noise = btn('误报', () => batchApply({ feedback: -1 }));
  const tagAdd = btn('加标签', () => batchTags(true));
  const tagDel = btn('移标签', () => batchTags(false));
  const exp = btn('导出选中', batchExport, 'ct-btn-primary');
  const exit = btn('退出批量', () => {
    S.batch = false; S.batchSel.clear(); S.hitCursor = null; paint();
  });
  bar.append(count, all, none, el('span', 'batch-sep'), star, unstar, read, unread, el('span', 'batch-sep'),
    useful, noise, tagAdd, tagDel, exp, el('span', 'batch-sep'), exit);
  return bar;
}

function updateBatchBar() {
  const count = document.getElementById('batchCount');
  if (count) count.textContent = `已选 ${S.batchSel.size} 条`;
}

function batchSelectAll(checked) {
  for (const id of S.batchRows.keys()) {
    if (checked) S.batchSel.add(id); else S.batchSel.delete(id);
  }
  for (const cb of V.querySelectorAll('.msg-check input')) cb.checked = checked;
  updateBatchBar();
}

async function batchApply(patch) {
  const ids = [...S.batchSel];
  if (!ids.length) { showToast('先勾选要处理的消息'); return; }
  try {
    const r = await jpost('/api/msg_state/batch', { rowids: ids, ...patch });
    for (const st of r.states || []) {
      const row = S.batchRows.get(String(st.rowid));
      if (row) { Object.assign(row, st); syncMsgNode(row); }
    }
    refreshUserStats().catch(() => {});
    paint();
    showToast(`已更新 ${r.updated || 0} 条`);
  } catch (e) {
    showToast('批量操作失败：' + (e.message || e));
  }
}

async function batchTags(add) {
  const ids = [...S.batchSel];
  if (!ids.length) { showToast('先勾选要处理的消息'); return; }
  const raw = prompt(add ? '要给选中消息添加的标签（多个用逗号分隔）' : '要从选中消息移除的标签（多个用逗号分隔）', '');
  if (raw === null) return;
  const tags = raw.split(/[,，;；\n]+/).map(x => x.trim()).filter(Boolean).slice(0, 20);
  if (!tags.length) { showToast('没有输入标签'); return; }
  await batchApply(add ? { tags_add: tags } : { tags_remove: tags });
}

function batchExport() {
  const ids = [...S.batchSel];
  if (!ids.length) { showToast('先勾选要导出的消息'); return; }
  const a = el('a');
  a.href = '/api/export?fmt=csv&rowids=' + encodeURIComponent(ids.join(','));
  a.download = 'QQ精品消息-选中.csv';
  document.body.append(a); a.click(); a.remove();
}

async function viewHitList(saved = false, append = false) {
  if (saved && S.batch) { S.batch = false; S.batchSel.clear(); }
  if (append !== true) {
    S.hitGen++;
    autoReadObserver?.disconnect();
    pendingAutoRead.clear();
    clearTimeout(autoReadTimer);
    S.hitCursor = null;
    S.batchRows.clear();
    toolbarHits(saved);
    V.innerHTML = '';
    if (S.batch) V.append(renderBatchBar());
  }
  const generation = S.hitGen;
  const expectedView = saved ? 'saved' : 'hits';
  const params = new URLSearchParams({
    group: String(S.group), days: String(S.days), min: String(S.min),
    q: S.q, offset: '0',
    starred: saved || S.hitFilters.starred ? '1' : '0',
    unread: S.hitFilters.unread ? '1' : '0', feedback: S.hitFilters.feedback,
    who: S.adv.who, note: S.adv.note, date_from: S.adv.date_from, date_to: S.adv.date_to,
  });
  if (append === true && S.hitCursor) {
    params.set('before_ts', String(S.hitCursor.ts));
    params.set('before_rowid', String(S.hitCursor.rowid));
  }
  const rows = await jget('/api/hits?' + params.toString());
  if (S.view !== expectedView || S.hitGen !== generation) return;
  if (!rows.length) {
    if (append) V.append(el('div', 'ct-hint', '没有更多了。'));
    else V.append(el('div', 'ct-empty', saved ? '还没有收藏。点精品消息里的「☆ 收藏」即可出现在这里。' : '这个条件下没有命中。放宽最低分、换群，或等下一轮打分。'));
    updateBatchBar();
    return;
  }
  let last = null;
  if (append) {
    const seps = V.querySelectorAll('.day-sep');
    if (seps.length) last = seps[seps.length - 1]._dayKey || seps[seps.length - 1].textContent;
  }
  const items = document.createDocumentFragment();
  for (const r of rows) {
    S.batchRows.set(String(r.rowid), r);
    const label = hitDayLabel(r.ts);
    if (label !== last) {
      const sep = el('div', 'day-sep', label);
      sep._dayKey = label;
      items.append(sep);
      last = label;
    }
    items.append(bubble(r, true));
  }
  if (append !== true) {
    for (const id of [...S.batchSel]) if (!S.batchRows.has(id)) S.batchSel.delete(id);
  }
  V.append(items);
  observeHitReads();
  const tail = rows[rows.length - 1];
  S.hitCursor = { ts: tail.ts, rowid: String(tail.rowid) };
  S.offset += rows.length;
  updateBatchBar();
  if (rows.length < 50) {
    V.append(el('div', 'ct-hint', '没有更多了。'));
    return;
  }
  for (const old of V.querySelectorAll('.more')) old.remove();
  const more = el('button', 'ct-btn', '继续往下加载');
  const box = el('div', 'more');
  box.append(more);
  V.append(box);
  bindAutoLoad(more, () => viewHitList(saved, true));
}

async function viewHits() { return viewHitList(false); }
async function viewSaved() { return viewHitList(true); }

async function viewStream(append = false) {
  if (append !== true) {
    S.streamGen++;
    autoReadObserver?.disconnect();
    pendingAutoRead.clear();
    clearTimeout(autoReadTimer);
    toolbarStream();
    V.innerHTML = '';
  }
  const generation = S.streamGen;
  if (!S.group) { if (append !== true) V.append(el('div', 'ct-empty', '左边选一个群来看它的完整消息流')); return; }
  const qs = `?group=${S.group}&days=${S.streamDays}&onlyHits=${S.onlyHits ? 1 : 0}&offset=${S.offset}`;
  const rows = await jget('/api/stream' + qs);
  if (S.view !== 'stream' || S.streamGen !== generation) return;
  const moreBox = el('div', 'more');
  for (const old of V.querySelectorAll('.more')) old.remove();
  if (!rows.length) {
    if (append) { moreBox.append(el('span', 'ct-hint', '没有更多了。')); V.append(moreBox); }
    else V.append(el('div', 'ct-hint', '这段时间没有记录（本机库只存同步到这台机器的消息）'));
    return;
  }
  let last = null;
  const items = document.createDocumentFragment();
  for (const r of rows) {
    if (dayKey(r.ts) !== last) { items.append(el('div', 'day-sep', new Date(r.ts * 1000).toLocaleDateString('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' }))); last = dayKey(r.ts); }
    items.append(bubble(r, !!r.hit, true));
  }
  V.append(items);
  observeHitReads();
  S.offset += rows.length;
  if (rows.length < 200) {
    moreBox.append(el('span', 'ct-hint', '没有更多了。'));
    V.append(moreBox);
    return;
  }
  const more = el('button', 'ct-btn', '加载更早的');
  bindAutoLoad(more, async () => {
    await viewStream(true);
  });
  moreBox.append(more);
  V.append(moreBox);
}

let streamRefreshing = false;
async function refreshStream() {
  if (streamRefreshing || S.view !== 'stream' || !S.group || V.scrollTop > 80) return;
  const first = V.querySelector('.msg');
  if (!first || !first._row) return;
  const generation = S.streamGen;
  streamRefreshing = true;
  try {
    const rows = await jget(`/api/stream?group=${S.group}&days=${S.streamDays}&onlyHits=${S.onlyHits ? 1 : 0}&offset=0&after=${first._row.ts}`);
    if (S.view !== 'stream' || generation !== S.streamGen || !rows.length) return;
    const existing = new Set([...V.querySelectorAll('.msg')].map(node => node.dataset.rowid));
    const fresh = rows.filter(row => !existing.has(String(row.rowid)));
    if (!fresh.length) return;
    let last = dayKey(first._row.ts);
    const items = document.createDocumentFragment();
    for (const row of fresh) {
      if (dayKey(row.ts) !== last) {
        items.append(el('div', 'day-sep', new Date(row.ts * 1000).toLocaleDateString('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' })));
        last = dayKey(row.ts);
      }
      items.append(bubble(row, !!row.hit, true));
    }
    V.prepend(items);
    S.offset += fresh.length;
    observeHitReads();
  } catch (_) {
  } finally {
    streamRefreshing = false;
  }
}

async function viewRules() {
  TB.innerHTML = '';
  const cfg = S.cfg || await jget('/api/config');
  if (S.view !== 'rules') return;
  S.cfg = cfg;
  V.innerHTML = '';
  const grid = el('div', 'grid2');

  const c1 = card('基本阈值与节拍');
  c1.append(field('精品过线分 score_min', num(cfg.score_min, 0, 100, v => cfg.score_min = v), '分越高越少越准'));
  c1.append(field('轮询间隔 poll_seconds', num(cfg.poll_seconds, 20, 3600, v => cfg.poll_seconds = v), '秒'));
  c1.append(field('每模型调用条数 batch', num(cfg.batch, 1, 60, v => cfg.batch = v)));
  c1.append(field('每轮最多调用次数 max_batches', num(cfg.max_batches, 1, 200, v => cfg.max_batches = v), '防止跑飞'));
  c1.append(field('长文直通阈值 long_len', num(cfg.long_len, 10, 500, v => cfg.long_len = v), '超过就直接进候选'));
  c1.append(field('短候选阈值 rich_len', num(cfg.rich_len, 5, 200, v => cfg.rich_len = v), '需再命中主题词'));
  c1.append(field('复读判定窗口 repeat_window', num(cfg.repeat_window, 0, 86400, v => cfg.repeat_window = v), '秒'));
  grid.append(c1);

  const c2 = card('监控范围（勾选即纳入监控）');
  const boxes = el('div');
  boxes.style.cssText = 'display:flex;flex-direction:column;gap:2px;max-height:300px;overflow:auto';
  boxes.classList.add('ct-scroll');
  const set = new Set(cfg.groups);
  const tools = el('div');
  tools.style.cssText = 'display:flex;gap:8px;align-items:center;margin-bottom:6px';
  const search = el('input', 'ct-input');
  search.placeholder = '搜群名或群号';
  search.style.cssText = 'flex:1;min-width:0;padding:5px 10px;font-size:13px';
  const only = el('label', 'ct-switch');
  const onlyCb = el('input'); onlyCb.type = 'checkbox';
  only.append(onlyCb, el('span'), document.createTextNode(' 只看已选'));
  tools.append(search, only);
  let gkw = '';
  let onlyChecked = false;
  const drawGroups = () => {
    boxes.innerHTML = '';
    if (!S.groupsAllReady) {
      boxes.append(el('div', 'ct-hint', '正在后台加载近 90 天群统计，不影响其他页面…'));
      return;
    }
    const low = gkw.toLowerCase();
    const list = S.groupsAll.filter(g => (!onlyChecked || set.has(g.code))
      && (!low || String(g.name || '').toLowerCase().includes(low) || String(g.code).includes(low)));
    if (!list.length) { boxes.append(el('div', 'ct-hint', '没有匹配的群')); return; }
    for (const g of list) {
      const lab = el('label', 'ct-checkbox');
      const cb = el('input'); cb.type = 'checkbox'; cb.checked = set.has(g.code);
      cb.onchange = () => {
        cb.checked ? cfg.groups.push(g.code) : cfg.groups.splice(cfg.groups.indexOf(g.code), 1);
        if (onlyChecked) drawGroups();
      };
      lab.append(cb, el('span', null, `${g.name || '群 ' + g.code}`), el('span', 'ct-hint', ` 近90天${g.recent}`));
      boxes.append(lab);
    }
  };
  search.oninput = () => { gkw = search.value.trim(); drawGroups(); };
  onlyCb.onchange = () => { onlyChecked = onlyCb.checked; drawGroups(); };
  drawGroups();
  if (!S.groupsAllReady) {
    ensureGroupsAll().then(() => {
      if (boxes.isConnected) drawGroups();
    }).catch((error) => {
      if (!boxes.isConnected) return;
      boxes.innerHTML = '';
      boxes.append(el('div', 'ct-hint err', '群统计加载失败：' + error.message));
    });
  }
  c2.append(tools, boxes);
  const count = el('div', 'ct-hint', `已选 ${cfg.groups.length} 个群`);
  boxes.addEventListener('change', () => { count.textContent = `已选 ${cfg.groups.length} 个群`; });
  c2.append(count);
  grid.append(c2);

  const c3 = card('主题词表 signal_words（命中两个以上短消息也进候选）');
  const sw = el('textarea', 'ct-textarea');
  sw.value = (cfg.signal_words || []).join('\n');
  sw.rows = 9;
  sw.oninput = () => cfg.signal_words = sw.value.split(/\n|,|，/).map(x => x.trim()).filter(Boolean);
  c3.append(sw);
  const c5 = card('非文本消息标记 media_marks（识别到就交给模型判定，别当空消息丢掉）');
  const mm = el('textarea', 'ct-textarea');
  mm.value = (cfg.media_marks || []).join('\n');
  mm.rows = 4;
  mm.oninput = () => cfg.media_marks = mm.value.split(/\n|,|，/).map(x => x.trim()).filter(Boolean);
  c5.append(mm);
  const c4 = card('广告/废话词表 ad_words（直接丢弃）');
  const aw = el('textarea', 'ct-textarea');
  aw.value = (cfg.ad_words || []).join('\n');
  aw.rows = 9;
  aw.oninput = () => cfg.ad_words = aw.value.split(/\n|,|，/).map(x => x.trim()).filter(Boolean);
  c4.append(aw);
  grid.append(c3, c5, c4);

  const override = card('单群覆盖（只填要改的，留空=跟随全局）');
  override.style.gridColumn = '1 / -1';
  const groupPick = el('select', 'ct-select');
  groupPick.style.width = '260px';
  const groupNames = new Map(S.groups.map(g => [g.code, g.name]));
  const pickCodes = [...new Set([...cfg.groups, ...Object.keys(cfg.group_rules || {}).map(Number)])];
  for (const code of pickCodes) {
    groupPick.append(opt(code, (groupNames.get(code) || `群 ${code}`) + (set.has(code) ? '' : '（不在监控范围）')));
  }
  if (!pickCodes.length) groupPick.append(opt('', '（还没勾选监控群）'));
  const edit = el('div');
  edit.style.cssText = 'margin-top:12px';
  const drawOverride = () => {
    edit.innerHTML = '';
    const code = +groupPick.value;
    if (!code) { edit.append(el('div', 'ct-hint', '先选择一个监控群。')); return; }
    const current = cfg.group_rules?.[code] || {};
    const draft = JSON.parse(JSON.stringify(current));
    const commit = () => {
      cfg.group_rules = cfg.group_rules || {};
      if (Object.keys(draft).length) cfg.group_rules[code] = draft;
      else delete cfg.group_rules[code];
    };
    for (const [key, name, lo, hi] of [
      ['score_min', '过线分', 0, 100], ['long_len', '长文阈值', 10, 500],
      ['rich_len', '短候选阈值', 5, 200], ['repeat_window', '复读窗口（秒）', 0, 86400],
    ]) {
      const input = el('input', 'ct-input');
      input.type = 'number'; input.min = lo; input.max = hi; input.value = current[key] ?? '';
      input.placeholder = `跟随全局 ${cfg[key]}`; input.style.width = '150px';
      input.oninput = () => {
        if (input.value === '') delete draft[key]; else draft[key] = +input.value;
        commit();
      };
      edit.append(setRow(name, input));
    }
    const sw = el('textarea', 'ct-textarea');
    sw.rows = 3; sw.placeholder = '留空=跟随全局主题词'; sw.value = (current.signal_words || []).join('\n');
    sw.oninput = () => {
      if (sw.value.trim()) draft.signal_words = sw.value.split(/\n|,|，/).map(x => x.trim()).filter(Boolean);
      else delete draft.signal_words;
      commit();
    };
    const aw = el('textarea', 'ct-textarea');
    aw.rows = 3; aw.placeholder = '留空=跟随全局广告词'; aw.value = (current.ad_words || []).join('\n');
    aw.oninput = () => {
      if (aw.value.trim()) draft.ad_words = aw.value.split(/\n|,|，/).map(x => x.trim()).filter(Boolean);
      else delete draft.ad_words;
      commit();
    };
    edit.append(field('覆盖主题词（可选）', sw), field('覆盖广告词（可选）', aw));
    const clear = el('button', 'ct-btn', '清除此群覆盖');
    clear.onclick = () => {
      delete cfg.group_rules?.[code];
      drawOverride();
      dialog('已清除', '点页面下方「保存配置」后生效。');
    };
    edit.append(clear);
  };
  groupPick.onchange = drawOverride;
  override.append(groupPick, edit);
  if (pickCodes.length) groupPick.value = String(pickCodes[0]);
  drawOverride();
  grid.append(override);
  V.append(grid);

  const save = el('button', 'ct-btn ct-btn-primary', '保存配置');
  save.onclick = async () => {
    save.disabled = true;
    const r = await fetch('/api/config', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cfg) }).then(x => x.json());
    save.disabled = false;
    dialog(r.ok ? '已保存' : '保存失败', r.ok
      ? `已写入 work/config.json，并在原文件留了备份。<br>监控每轮开始都会重读配置，<b>下一轮（≤${cfg.poll_seconds}秒）自动生效</b>，不用重启。`
      : `<span class="err">${r.error || '未知错误'}</span>`);
    if (r.ok) { S.cfg = r.cfg; paint(); }
  };
  const box = el('div', null);
  box.style.cssText = 'display:flex;gap:8px;align-items:center;margin-top:14px';
  box.append(save, el('span', 'ct-hint', '词表改动建议先跑一次 rules 自检看漏斗：src/rules.py'));
  V.append(box);
}
function num(value, lo, hi, setter) {
  const i = el('input', 'ct-input');
  i.type = 'number'; i.min = lo; i.max = hi; i.value = value;
  i.oninput = () => setter(+i.value);
  return i;
}
function card(title) {
  const c = el('div', 'ct-card');
  c.append(el('div', 'ct-title', title));
  return c;
}
function field(name, node, hint) {
  const w = el('div', 'field');
  w.append(el('label', 'ct-label', name), node);
  if (hint) w.append(el('span', 'ct-hint', hint));
  return w;
}

const LOG_ERR = /不可用|异常|错误|失败|超时|error|traceback|exception/i;
async function viewLogs() {
  TB.innerHTML = '';
  const refresh = el('button', 'ct-btn', '刷新');
  refresh.onclick = () => viewLogs();
  const onlySw = el('label', 'ct-switch');
  const onlyCb = el('input'); onlyCb.type = 'checkbox'; onlyCb.checked = !!S.logOnlyErr;
  onlySw.append(onlyCb, el('span'), document.createTextNode(' 只看异常'));
  onlyCb.onchange = () => { S.logOnlyErr = onlyCb.checked; viewLogs(); };
  TB.append(refresh, onlySw, el('span', 'ct-hint', '每次打开/刷新取最近 60 轮；备注含「不可用 / 异常 / 错误」的行标红'));
  const rows = await jget('/api/logs');
  if (S.view !== 'logs') return;
  V.innerHTML = '';
  const errRows = rows.filter(r => LOG_ERR.test(r.note || ''));
  const list = S.logOnlyErr ? errRows : rows;
  const wrap = el('div', 'ct-table-wrap');
  const t = el('table', 'ct-table');
  t.innerHTML = '<thead><tr><th>时间</th><th>新增消息</th><th>进候选</th><th>新增精品</th>'
    + '<th>数据落后</th><th>本轮用时</th><th>批次 / 异常</th></tr></thead>';
  const tb = el('tbody');
  for (const r of list) {
    const tr = el('tr');
    const bad = LOG_ERR.test(r.note || '');
    for (const v of [fmtTime(r.ts, true), r.added, r.cand, r.hits, r.lag == null ? '—' : r.lag + 's',
                     (r.secs || 0).toFixed(1) + 's']) tr.append(el('td', null, v));
    tr.append(el('td', bad ? 'log-err' : null, r.note || '—'));
    tb.append(tr);
  }
  if (!list.length) {
    const tr = el('tr');
    const td = el('td', 'ct-hint', S.logOnlyErr ? '最近 60 轮没有异常记录。' : '还没有运行日志。');
    td.colSpan = 7;
    tr.append(td);
    tb.append(tr);
  }
  t.append(tb);
  wrap.append(t);
  V.append(wrap, el('div', 'ct-hint',
    `最近 ${rows.length} 轮，其中异常/模型不可用 ${errRows.length} 轮。备注里出现「模型不可用」说明打分模型服务没起来（当前 ${(S.status || {}).model_base || '未配置'}）。`));
}

async function viewReports() {
  TB.innerHTML = '';
  V.innerHTML = '';
  const days = el('select', 'ct-select');
  days.style.width = '120px';
  for (const [v, t] of [[1, '近24小时'], [7, '近7天'], [30, '近30天'], [9999, '全部']]) days.append(opt(v, t));
  days.value = S.reportDays || 7;
  days.onchange = () => { S.reportDays = +days.value; viewReports(); };
  const min = el('input', 'ct-input'); min.type = 'number'; min.min = 0; min.max = 100; min.value = S.min; min.style.width = '80px';
  const group = el('select', 'ct-select'); group.style.width = '190px'; group.append(opt(0, '全部群'));
  for (const g of S.groups) group.append(opt(g.code, g.name || `群 ${g.code}`));
  group.value = S.reportGroup || 0;
  const query = () => `days=${S.reportDays || 7}&min=${+min.value || 0}&group=${+group.value || 0}`;
  const dl = (url, name) => {
    const a = el('a'); a.href = url; a.download = name; document.body.append(a); a.click(); a.remove();
  };
  const csv = el('button', 'ct-btn ct-btn-primary', '导出 CSV');
  csv.onclick = () => dl('/api/export?' + query() + '&fmt=csv', 'QQ精品消息.csv');
  const md = el('button', 'ct-btn', '导出 Markdown');
  md.onclick = () => dl('/api/export?' + query() + '&fmt=md', 'QQ精品消息.md');
  const backup = el('button', 'ct-btn', '备份整理数据');
  backup.onclick = () => dl('/api/backup', 'QQ消息台备份.json');
  TB.append(label('时间', days), label('最低分', min), label('群', group), csv, md, backup,
    el('span', 'ct-hint', '导出最多 2 万条；备份只含收藏/反馈/转写/配置，不含聊天原文'));
  const grid = el('div', 'grid2');
  const c1 = card('日报 / 周报摘要');
  const hours = el('select', 'ct-select');
  for (const [v, t] of [[24, '近24小时'], [168, '近7天']]) hours.append(opt(v, t));
  const gen = el('button', 'ct-btn ct-btn-primary', '生成摘要');
  const daily = el('button', 'ct-btn', '生成今日日报文件');
  const pre = el('pre', 'ct-code report-preview', '选择时间范围后生成。摘要按群汇总，并挑出分数最高的 10 条。');
  gen.onclick = async () => {
    gen.disabled = true; pre.textContent = '正在汇总…';
    try {
      const r = await jget('/api/report?kind=digest&hours=' + hours.value);
      pre.textContent = r.markdown;
      dl('data:text/markdown;charset=utf-8,' + encodeURIComponent(r.markdown), 'QQ群精品摘要.md');
    } catch (e) { pre.textContent = '生成失败：' + e.message; }
    finally { gen.disabled = false; }
  };
  daily.onclick = async () => {
    daily.disabled = true;
    try {
      const r = await jpost('/api/digest/run', {});
      const box = el('div');
      box.append(el('div', null, '已生成到：' + r.dir));
      const ul = el('ul');
      ul.style.cssText = 'margin:8px 0 0;padding-left:18px';
      for (const f of r.files || []) ul.append(el('li', null, f));
      box.append(ul);
      dialogNode('今日日报已生成', [box]);
    } catch (e) { dialogNode('生成失败', [el('div', 'err', e.message || String(e))]); }
    finally { daily.disabled = false; }
  };
  const row = el('div'); row.style.cssText = 'display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px'; row.append(hours, gen, daily);
  c1.append(row, pre);
  const c2 = card('相似消息 / 转发聚类');
  const simBtn = el('button', 'ct-btn ct-btn-primary', '扫描近期精品');
  const sim = el('div', 'report-clusters', '按字符 3-gram 召回、序列相似度复核，只做本地计算。');
  simBtn.onclick = async () => {
    simBtn.disabled = true; sim.textContent = '正在聚类…';
    try {
      const r = await jget('/api/report?kind=similar&days=' + (S.reportDays || 7));
      sim.innerHTML = '';
      sim.append(el('div', 'ct-hint', `扫描 ${r.scanned} 条，发现 ${r.clusters.length} 组相似/转发消息`));
      for (const group of r.clusters) {
        const box = el('div', 'report-cluster');
        box.append(el('b', null, `${group.count} 条相似消息`));
        for (const m of group.messages) box.append(el('div', 'report-cluster-line',
          `${m.score}分 · ${m.name} · ${m.who}：${(m.text || '').slice(0, 150)}`));
        sim.append(box);
      }
      if (!r.clusters.length) sim.append(el('div', 'ct-hint', '没有达到 0.72 相似度的组。'));
    } catch (e) { sim.textContent = '扫描失败：' + e.message; }
    finally { simBtn.disabled = false; }
  };
  c2.append(simBtn, sim);
  const c3 = card('一键诊断');
  c3.style.gridColumn = '1 / -1';
  const diagBtn = el('button', 'ct-btn', '开始诊断');
  const diag = el('div', 'report-health', '检查数据库结构、监控进程、模型密钥与连通性、缩略图缓存、语音模型。不会读取 QQ 网络。');
  diagBtn.onclick = async () => {
    diagBtn.disabled = true; diag.textContent = '正在检查…';
    try {
      const r = await jget('/api/report?kind=health');
      diag.innerHTML = '';
      for (const check of r.checks) {
        const line = el('div', 'health-line ' + (check.ok ? 'ok' : 'bad'));
        line.append(el('b', null, check.ok ? '正常' : '需处理'), el('span', null, check.name + '：' + check.detail));
        if (check.hint) line.append(el('span', 'ct-hint', check.hint));
        diag.append(line);
      }
    } catch (e) { diag.textContent = '诊断失败：' + e.message; }
    finally { diagBtn.disabled = false; }
  };
  c3.append(diagBtn, diag);
  const c4 = card('备份与恢复');
  c4.style.gridColumn = '1 / -1';
  const bkTop = el('div', 'backup-top');
  const pickBtn = el('button', 'ct-btn ct-btn-primary', '从备份文件恢复…');
  const fileInput = el('input');
  fileInput.type = 'file'; fileInput.accept = '.json,application/json'; fileInput.hidden = true;
  pickBtn.onclick = () => fileInput.click();
  fileInput.onchange = async () => {
    const f = fileInput.files && fileInput.files[0];
    fileInput.value = '';
    if (!f) return;
    if (f.size > 28 * 1024 * 1024) { dialogNode('备份文件太大', [el('div', 'err', '备份文件超过 28MB，无法通过面板上传恢复。')]); return; }
    try {
      const text = await new Promise((res, rej) => {
        const fr = new FileReader();
        fr.onload = () => res(String(fr.result || ''));
        fr.onerror = () => rej(fr.error || new Error('读取文件失败'));
        fr.readAsText(f, 'utf-8');
      });
      const data = JSON.parse(text);
      await openRestorePreview({ data }, f.name);
    } catch (e) {
      dialogNode('无法读取备份', [el('div', 'err', '备份文件不是合法 JSON：' + (e.message || e))]);
    }
  };
  const refreshBk = el('button', 'ct-btn', '刷新列表');
  refreshBk.onclick = () => loadBackups();
  bkTop.append(pickBtn, refreshBk, fileInput,
    el('span', 'ct-hint', '备份只含收藏/反馈/备注/语音转写/配置，不含聊天原文和 API Key'));
  const bkList = el('div', 'backup-list');
  const loadBackups = async () => {
    bkList.innerHTML = '';
    bkList.append(el('div', 'ct-hint', '正在读取本地备份…'));
    try {
      const r = await jget('/api/backups');
      bkList.innerHTML = '';
      bkList.append(el('div', 'ct-hint', '本地自动备份目录：' + r.dir + '（在「设置 → 监控与打分」可开关每日自动备份）'));
      if (!(r.items || []).length) {
        bkList.append(el('div', 'ct-hint', '还没有本地自动备份。先点上方「备份整理数据」下载一份，或在设置里开启每日自动备份。'));
        return;
      }
      for (const it of r.items) {
        const line = el('div', 'backup-line');
        line.append(el('b', null, it.name),
          el('span', 'ct-hint', `${humanBytes(it.bytes)} · ${fmtTime(it.mtime, true)}`));
        const view = el('button', 'ct-btn', '预览恢复');
        view.onclick = () => openRestorePreview({ file: it.name }, it.name);
        line.append(view);
        bkList.append(line);
      }
    } catch (e) {
      bkList.innerHTML = '';
      bkList.append(el('div', 'err', '读取备份列表失败：' + (e.message || e)));
    }
  };
  c4.append(bkTop, bkList);
  loadBackups();
  grid.append(c1, c2, c3, c4);
  V.append(grid);
}

async function openRestorePreview(payload, sourceLabel) {
  let info;
  try {
    info = await jpost('/api/backup/restore/preview', payload, SLOW_REQ_TIMEOUT);
  } catch (e) {
    dialogNode('无法预览恢复', [el('div', 'err', e.message || String(e))]);
    return;
  }
  const wrap = el('div', 'restore-form');
  const st = info.state || {};
  const vo = info.voice || {};
  wrap.append(el('div', 'ct-hint',
    `来源：${sourceLabel || payload.file || '上传的备份文件'} · 备份版本 ${info.version || '旧版'} · 导出时间 ${info.exported ? fmtTime(info.exported, true) : '未知'}`));
  wrap.append(el('div', 'restore-line',
    `整理状态：共 ${st.total || 0} 条（新增 ${st.new || 0}，有变化 ${st.changed || 0}，相同 ${st.same || 0}）`));
  wrap.append(el('div', 'restore-line',
    `语音转写：共 ${vo.total || 0} 条（新增 ${vo.new || 0}，有变化 ${vo.changed || 0}，相同 ${vo.same || 0}）`));
  if (info.orphan) wrap.append(el('div', 'ct-hint', `注意：其中 ${info.orphan} 条整理状态对应不到当前工作库里的消息，恢复时会跳过。`));
  let mode = 'overwrite';
  const modes = el('div', 'restore-modes');
  for (const [v, text] of [['overwrite', '覆盖已有记录（以备份为准）'], ['missing', '只补缺失（不覆盖当前整理）']]) {
    const lab = el('label', 'ct-radio');
    const rb = el('input');
    rb.type = 'radio'; rb.name = 'restoremode'; rb.value = v; rb.checked = v === mode;
    rb.onchange = () => { if (rb.checked) mode = v; };
    lab.append(rb, el('span', null, text));
    modes.append(lab);
  }
  wrap.append(el('div', 'ct-label', '冲突处理'), modes);
  const hasCfg = !!(info.config && info.config.present);
  let restoreConfig = false;
  if (hasCfg) {
    const cfgLab = el('label', 'ct-checkbox');
    const cfgCb = el('input'); cfgCb.type = 'checkbox';
    cfgCb.onchange = () => { restoreConfig = cfgCb.checked; };
    cfgLab.append(cfgCb, el('span', null, `同时恢复配置（${info.config.keys} 项：阈值/词表/专题等，不含密钥）`));
    wrap.append(cfgLab);
  }
  const acts = el('div', 'adv-actions');
  const ok = el('button', 'ct-btn ct-btn-primary', '确认恢复');
  ok.onclick = async () => {
    ok.disabled = true; ok.textContent = '正在恢复…';
    try {
      const body = Object.assign({}, payload, { mode, restore_config: restoreConfig && hasCfg });
      const r = await jpost('/api/backup/restore', body, SLOW_REQ_TIMEOUT);
      const box = el('div', 'restore-form');
      box.append(el('div', 'restore-line', `整理状态：写入 ${r.state || 0} 条，跳过 ${r.state_skipped || 0} 条`));
      box.append(el('div', 'restore-line', `语音转写：写入 ${r.voice || 0} 条，跳过 ${r.voice_skipped || 0} 条`));
      if (restoreConfig && hasCfg) {
        box.append(el('div', r.config_restored ? 'restore-line' : 'err',
          r.config_restored ? '配置已恢复，监控下一轮自动生效。' : ('配置未恢复：' + (r.config_note || '未知原因'))));
      }
      const done = el('button', 'ct-btn', '关闭');
      done.onclick = () => document.getElementById('dialog').close();
      box.append(done);
      dialogNode('恢复完成', [box]);
      try {
        S.cfg = await jget('/api/config');
        S.min = S.cfg.score_min;
        setCfg = null;
      } catch (_) {}
      refreshUserStats().catch(() => {});
      if (S.view === 'hits' || S.view === 'saved' || S.view === 'stream') paint();
    } catch (e) {
      ok.disabled = false; ok.textContent = '确认恢复';
      dialogNode('恢复失败', [el('div', 'err', e.message || String(e))]);
    }
  };
  acts.append(ok);
  wrap.append(acts);
  dialogNode('恢复预览', [wrap]);
}

let statusReloadTimer = 0;
async function viewStatus() {
  clearTimeout(statusReloadTimer);
  TB.innerHTML = '';
  const refresh = el('button', 'ct-btn', '刷新');
  refresh.onclick = () => viewStatus();
  TB.append(refresh, el('span', 'ct-hint', '漏斗与排行在进入本页时计算一次，点刷新可重算'));
  const f = await jget('/api/funnel');
  if (S.view !== 'status') return;
  V.innerHTML = '';
  const grid = el('div', 'grid2');
  const c = card('漏斗（当前监控范围）');
  c.style.gridColumn = '1 / -1';
  const stats = el('div');
  stats.style.cssText = 'display:flex;flex-wrap:wrap;gap:28px;margin-top:6px';
  for (const [k, v] of [['本机总消息', f.total_all], ['监控群历史消息', f.total_watch],
                        ['窗口内消息', f.watch_window], ['窗口内候选', f.cand], ['精品', f.hit],
                        ['候选率', f.cand_rate + '%'], ['精品率（占候选）', f.hit_rate + '%']]) {
    const s = el('div', 'stat');
    const loadingTotal = f.totals_loading && (k === '本机总消息' || k === '监控群历史消息');
    s.append(el('b', null, loadingTotal ? '统计中' : (v ?? 0).toLocaleString()), el('span', null, k));
    stats.append(s);
  }
  c.append(stats);
  if (f.totals_loading) c.append(el('div', 'ct-hint', '消息总数正在后台更新，当前先显示上次缓存；其他统计不受影响。'));
  c.append(el('div', 'ct-hint',
    `候选率与精品率都只按监控器启动以来的 ${f.window_hours} 小时窗口算（分母=窗口内监控群消息 ${f.watch_window.toLocaleString()} 条）。`
    + `用全部历史当分母会被稀释成没意义的数。`));
  grid.append(c);

  const c2 = card('最近 24 小时精品产出');
  c2.style.gridColumn = '1 / -1';
  if (!f.hours.length) c2.append(el('div', 'ct-hint', '还没有数据'));
  else {
    const chart = el('div', 'ct-chart');
    chart.style.height = '110px';
    const maxv = Math.max(...f.hours.map(x => x.n), 1);
    for (const h of f.hours) {
      const col = el('div', 'ct-chart-col');
      const bar = el('div', 'ct-chart-bar');
      bar.style.height = (h.n / maxv * 74) + '%';
      col.title = `${h.label} 点：${h.n} 条`;
      col.append(el('div', 'ct-chart-value', h.n || ''), bar, el('div', 'ct-chart-label', h.label));
      chart.append(col);
    }
    c2.append(chart);
  }
  grid.append(c2);

  const c2b = card('近 24 小时群精品排行');
  for (const g of f.group_hits || []) {
    const line = el('div', 'trend-line');
    line.append(el('span', 'trend-name', g.name || g.code), el('span', 'trend-value', `${g.n} 条`));
    c2b.append(line);
  }
  if (!(f.group_hits || []).length) c2b.append(el('div', 'ct-hint', '近 24 小时还没有精品'));
  const c2c = card('近 24 小时高产出贡献者');
  for (const p of f.contributors || []) {
    const line = el('div', 'trend-line');
    line.append(el('span', 'trend-name', p.who), el('span', 'trend-value', `${p.n} 条 · 均分 ${p.avg}`));
    c2c.append(line);
  }
  if (!(f.contributors || []).length) c2c.append(el('div', 'ct-hint', '近 24 小时还没有精品'));
  grid.append(c2b, c2c);

  const c2d = card('用户整理与语音转写');
  const fb = f.feedback || {};
  const voice = f.voice || {};
  const stateStats = el('div');
  stateStats.style.cssText = 'display:flex;gap:22px;flex-wrap:wrap;margin-top:8px';
  for (const [k, v] of [['收藏', fb.starred || 0], ['未读', fb.unread || 0], ['有用', fb.useful || 0],
                        ['误报', fb.noise || 0], ['语音记录', voice.total || 0], ['已转写', voice.done || 0], ['转写排队', voice.queued || 0]]) {
    const s = el('div', 'stat');
    s.append(el('b', null, v), el('span', null, k));
    stateStats.append(s);
  }
  c2d.append(stateStats);
  grid.append(c2d);

  const c3 = card('链路与时延');
  for (const [k, v] of [['模型地址', f.model_base], ['模型', f.model_name],
                        ['密钥', f.key_present ? '已从环境变量读到（不显示内容）' : '未读到，打分不可用'],
                        ['数据库', f.db_path], ['库大小', (f.db_mb || 0) + ' MB'],
                        ['采集方式', f.collector || '—'],
                        ['目录监听', f.watch_mode ? `${f.watch_mode} / ${f.watch_events ?? 0} 次事件` : '—'],
                        ['快照同步（近轮）', f.copy_secs == null ? '—' : f.copy_secs + 's'],
                        ['兜底间隔', f.poll_seconds == null ? '—' : f.poll_seconds + 's']]) {
    const line = el('div', null);
    line.style.cssText = 'display:flex;gap:8px;font-size:13px;margin:5px 0';
    line.append(el('span', 'ct-hint', k), el('span', null, String(v ?? '—')));
    c3.append(line);
  }
  const c4 = card('怎么读这些数');
  c4.append(el('div', 'ct-code', [
    '数据落后 = 现在时间 - 库里最新一条消息的时间。',
    '  它由 QQ 自己落库/checkpoint 的节奏决定，不是监控卡住。',
    '候选 = 过了结构粗筛、准备交给模型判定的消息。',
    '待打分 = 还没送去模型的数量；持续增大说明 max_batches 太小。',
    '备注「模型不可用」= 打分模型服务没响应，候选不会丢，起来后自动补判。',
  ].join('\n')));
  grid.append(c3, c4);
  V.append(grid);
  if (f.totals_loading) {
    statusReloadTimer = setTimeout(() => {
      if (S.view === 'status') viewStatus().catch(() => {});
    }, 5000);
  }
}

/* ===== CT-Agent ===== */
S.agent = [];
S.agentCtx = localStorage.getItem('qqagentctx') !== '0';
S.agentApproval = localStorage.getItem('qqagentapproval') || 'on-request';
if (!['on-request', 'risk-based', 'full-access'].includes(S.agentApproval)) S.agentApproval = 'on-request';
S.agentApprovalRequest = null;
S.agentBusy = false;
S.agentPrefill = '';

const AGENT_APPROVALS = {
  'on-request': {
    label: '请求批准',
    tone: '',
    icon: 'hand',
    description: '引入文件或文件夹、导出、清空会话、读取敏感文件前，逐项询问。',
  },
  'risk-based': {
    label: '替我审批',
    tone: 'risk',
    icon: 'shield-alert',
    description: '普通文本和引用自动放行；清空会话、敏感文件等高危操作仍会询问。',
  },
  'full-access': {
    label: '完全访问',
    tone: 'full',
    icon: 'shield-check',
    description: '本界面内的文件与会话操作不再询问；不会获得任意代码执行能力。',
  },
};

function agentApprovalIcon(name, size = 15) {
  const paths = {
    hand: '<path d="M8 12V5.5a1.5 1.5 0 0 1 3 0V11 3.5a1.5 1.5 0 0 1 3 0V11 5a1.5 1.5 0 0 1 3 0v7c0 4-2.5 6-6 6h-1c-2 0-3.2-.8-4.3-2.3L3 12.4a1.6 1.6 0 0 1 2.4-2.1L8 13"/>',
    'shield-alert': '<path d="M12 3 4.5 6v5c0 4.7 3 8 7.5 10 4.5-2 7.5-5.3 7.5-10V6L12 3Z"/><path d="M12 8v4m0 3v.1"/>',
    'shield-check': '<path d="M12 3 4.5 6v5c0 4.7 3 8 7.5 10 4.5-2 7.5-5.3 7.5-10V6L12 3Z"/><path d="m8.5 11.5 2.2 2.2 4.8-5"/>',
    chevron: '<path d="m7 10 5 5 5-5"/>',
    check: '<path d="m5 12 4 4L19 6"/>',
  };
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] || paths['shield-alert']}</svg>`;
}

function agentApprovalMenu() {
  const current = AGENT_APPROVALS[S.agentApproval];
  const wrap = el('div', 'agent-approval-wrap');
  const button = el('button', `agent-approval-trigger ${current.tone}`.trim());
  button.type = 'button';
  button.title = '如何批准 Agent 的高风险操作？';
  button.setAttribute('aria-haspopup', 'menu');
  button.setAttribute('aria-expanded', 'false');
  button.innerHTML = `${agentApprovalIcon(current.icon)}<span>${current.label}</span>${agentApprovalIcon('chevron', 13)}`;

  const popover = el('div', 'agent-approval-pop');
  popover.setAttribute('role', 'menu');
  popover.append(el('div', 'agent-approval-heading', '如何批准 Agent 的高风险操作？'));
  for (const [value, option] of Object.entries(AGENT_APPROVALS)) {
    const selected = value === S.agentApproval;
    const item = el('button', `agent-approval-option ${option.tone}`.trim());
    item.type = 'button';
    item.setAttribute('role', 'menuitemradio');
    item.setAttribute('aria-checked', String(selected));
    item.innerHTML = `<span class="agent-approval-icon">${agentApprovalIcon(option.icon, 17)}</span><span class="agent-approval-copy"><b>${option.label}</b><span>${option.description}</span></span><span class="agent-approval-check">${selected ? agentApprovalIcon('check', 16) : ''}</span>`;
    item.onclick = () => {
      S.agentApproval = value;
      localStorage.setItem('qqagentapproval', value);
      wrap.classList.remove('open');
      paint();
    };
    popover.append(item);
  }
  button.onclick = (event) => {
    event.stopPropagation();
    const open = wrap.classList.toggle('open');
    button.setAttribute('aria-expanded', String(open));
  };
  popover.onclick = (event) => event.stopPropagation();
  wrap.append(button, popover);
  return wrap;
}

document.addEventListener('click', (event) => {
  for (const wrap of document.querySelectorAll('.agent-approval-wrap.open')) {
    if (wrap.contains(event.target)) continue;
    wrap.classList.remove('open');
    wrap.querySelector('.agent-approval-trigger')?.setAttribute('aria-expanded', 'false');
  }
});
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  for (const wrap of document.querySelectorAll('.agent-approval-wrap.open')) {
    wrap.classList.remove('open');
    wrap.querySelector('.agent-approval-trigger')?.setAttribute('aria-expanded', 'false');
  }
});

function renderAgentApprovalBar() {
  const bar = document.getElementById('agentApprovalBar');
  if (!bar) return;
  const request = S.agentApprovalRequest;
  bar.innerHTML = '';
  bar.style.display = request ? 'flex' : 'none';
  if (!request) return;
  const copy = el('div', 'agent-approval-bar-copy');
  copy.append(el('strong', null, '等待你的批准'), el('span', null, request.description));
  const reject = el('button', 'agent-approval-reject', '拒绝');
  const approve = el('button', 'agent-approval-approve', '确认执行');
  reject.type = approve.type = 'button';
  reject.onclick = () => settleAgentApproval(false);
  approve.onclick = () => settleAgentApproval(true);
  bar.append(copy, reject, approve);
}

function requestAgentApproval(description, highRisk = false) {
  if (S.agentApproval === 'full-access') return Promise.resolve(true);
  if (S.agentApproval === 'risk-based' && !highRisk) return Promise.resolve(true);
  if (S.agentApprovalRequest) return Promise.resolve(false);
  return new Promise((resolve) => {
    S.agentApprovalRequest = { description, resolve };
    renderAgentApprovalBar();
  });
}

function settleAgentApproval(approved) {
  const request = S.agentApprovalRequest;
  if (!request) return;
  S.agentApprovalRequest = null;
  renderAgentApprovalBar();
  request.resolve(approved);
}

/* 助手回复的迷你 markdown：只建 DOM 节点，绝不拼 HTML 字符串 */
function inlineMd(text, parent) {
  const re = /(`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|~~[^~\n]+~~|\*[^*\n]+\*|\[[^\]\n]+\]\((https?:\/\/[^)\s]+)\))/g;
  let last = 0;
  let m;
  while ((m = re.exec(text))) {
    if (m.index > last) parent.append(document.createTextNode(text.slice(last, m.index)));
    const tok = m[0];
    if (tok[0] === '`') parent.append(el('code', null, tok.slice(1, -1)));
    else if (tok.startsWith('**') || tok.startsWith('__')) parent.append(el('strong', null, tok.slice(2, -2)));
    else if (tok.startsWith('~~')) parent.append(el('del', null, tok.slice(2, -2)));
    else if (tok[0] === '[') {
      const mm = /^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/.exec(tok);
      const a = el('a', null, mm[1]);
      a.href = mm[2];
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      parent.append(a);
    } else parent.append(el('em', null, tok.slice(1, -1)));
    last = re.lastIndex;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}

function renderMarkdown(text) {
  const frag = document.createDocumentFragment();
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  const para = [];
  const flushPara = () => {
    if (!para.length) return;
    const p = el('p');
    para.forEach((line, idx) => { if (idx) p.append(el('br')); inlineMd(line, p); });
    frag.append(p);
    para.length = 0;
  };
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = /^\s*(```|~~~)/.exec(line);
    if (fence) {
      flushPara();
      const mark = fence[1];
      const code = [];
      i++;
      while (i < lines.length && !lines[i].trimStart().startsWith(mark)) { code.push(lines[i]); i++; }
      if (i < lines.length) i++;
      const pre = el('pre');
      pre.append(el('code', null, code.join('\n')));
      frag.append(pre);
      continue;
    }
    if (!line.trim()) { flushPara(); i++; continue; }
    const h = /^\s*(#{1,6})\s+(.*)$/.exec(line);
    if (h) {
      flushPara();
      const head = el('div', 'agent-h agent-h' + Math.min(h[1].length, 4));
      inlineMd(h[2].trim(), head);
      frag.append(head);
      i++;
      continue;
    }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) { flushPara(); frag.append(el('hr')); i++; continue; }
    if (/^\s*[-*+]\s+/.test(line)) {
      flushPara();
      const ul = el('ul');
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const li = el('li');
        inlineMd(lines[i].replace(/^\s*[-*+]\s+/, ''), li);
        ul.append(li);
        i++;
      }
      frag.append(ul);
      continue;
    }
    if (/^\s*\d+[.)]\s+/.test(line)) {
      flushPara();
      const ol = el('ol');
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        const li = el('li');
        inlineMd(lines[i].replace(/^\s*\d+[.)]\s+/, ''), li);
        ol.append(li);
        i++;
      }
      frag.append(ol);
      continue;
    }
    if (/^\s*>\s?/.test(line)) {
      flushPara();
      const bq = el('blockquote');
      let first = true;
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        if (!first) bq.append(el('br'));
        first = false;
        inlineMd(lines[i].replace(/^\s*>\s?/, ''), bq);
        i++;
      }
      frag.append(bq);
      continue;
    }
    if (line.includes('|') && /^\s*\|?.+\|.+\|?\s*$/.test(line)
        && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])) {
      flushPara();
      const cells = (s) => s.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(x => x.trim());
      const table = el('table', 'agent-table');
      const thead = el('thead');
      const trh = el('tr');
      for (const c of cells(line)) { const th = el('th'); inlineMd(c, th); trh.append(th); }
      thead.append(trh);
      const tbody = el('tbody');
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        const tr = el('tr');
        const cs = cells(lines[i]);
        for (let c = 0; c < Math.max(cs.length, 1); c++) { const td = el('td'); inlineMd(cs[c] || '', td); tr.append(td); }
        tbody.append(tr);
        i++;
      }
      table.append(thead, tbody);
      frag.append(table);
      continue;
    }
    para.push(line);
    i++;
  }
  flushPara();
  return frag;
}

function fillAgentBubble(bubble, role, text) {
  if (role === 'user') { bubble.classList.remove('md'); bubble.textContent = text || ''; return; }
  bubble.classList.add('md');
  bubble.textContent = '';
  bubble.append(renderMarkdown(text || ''));
}

function agentBubble(role, text, files) {
  const wrap = el('div', 'agent-msg' + (role === 'user' ? ' user' : ''));
  wrap.append(el('div', 'avatar', role === 'user' ? '我' : 'AI'));
  const body = el('div', 'agent-body');
  const bubble = el('div', 'agent-bubble');
  fillAgentBubble(bubble, role, text || '');
  body.append(bubble);
  for (const f of files || []) {
    if (f.hash) {
      const im = el('img', 'att-thumb');
      im.src = '/api/media/' + f.hash;
      im.title = f.name;
      im.onclick = () => previewImage(f.hash, f.name);
      body.append(im);
    } else {
      body.append(el('span', 'att-tag', `${f.name} ${(f.bytes / 1024).toFixed(0)}KB`));
    }
  }
  wrap.append(body);
  return { wrap, bubble };
}

async function viewAgent() {
  TB.innerHTML = '';
  V.innerHTML = '';
  titleActions([
    ['会话历史', 'history', () => toggleDrawer()],
    ['清空当前会话', 'trash', agentClear],
    ['导出为 Markdown', 'export', agentExport],
    ['独立窗口打开', 'popup', () => window.open(
      `${APP_ORIGIN}/?theme=${document.documentElement.dataset.theme}&group=${S.group}#agent`,
      '_blank', 'width=1000,height=780')],
    ['新建会话', 'edit', agentNew],
  ]);
  if (!S.agentSid && !S.agent.length) {
    const res = await sessionsApi({ action: 'list' });
    const act = res.brief && res.brief.active;
    if (act) {
      const r = await sessionsApi({ action: 'open', id: act });
      if (r.ok) applySession(r.session);
    }
  }
  const wrapEl = el('div', 'agent-wrap');
  const log = el('div', 'agent-log ct-scroll');
  if (!S.agent.length) {
    const c = el('div', 'agent-center');
    c.append(el('div', 'agent-welcome', 'Welcome'));
    c.append(el('div', 'agent-hint', '问问你监控的群：今天哪个群有料、某件事群里是怎么聊的'));
    const tools = el('div', 'agent-tool-hints', '可查询：监控状态 · 精品搜索 · 近期群消息 · 漏斗统计（只读）');
    c.append(tools);
    log.append(c);
  } else {
    for (const m of S.agent) log.append(agentBubble(m.role, m.content, m.files).wrap);
  }
  wrapEl.append(log);
  const approvalBar = el('div', 'agent-approval-bar');
  approvalBar.id = 'agentApprovalBar';
  approvalBar.style.display = 'none';
  wrapEl.append(approvalBar);

  const box = el('div', 'composer');
  const filesRow = el('div', 'agent-files');
  filesRow.id = 'agentFilesRow';
  const ta = el('textarea');
  ta.rows = 1;
  ta.placeholder = '问问你的监控群消息，Enter 发送，Shift + Enter 换行…';
  ta.value = S.agentPrefill;
  S.agentPrefill = '';
  const row = el('div', 'composer-row');
  if (!S.agentSkills) S.agentSkills = await jget('/api/skills');
  const plus = el('input');
  plus.type = 'file';
  plus.multiple = true;
  plus.style.display = 'none';
  plus.onchange = () => { uploadAgentFiles(plus.files); plus.value = ''; };
  const plusMenu = menu('+', '添加内容', [
    ['引用选中群今天的消息', () => agentQuote(ta)],
    ['上传文件 / 图片…', () => plus.click()],
    ['从文件夹引入文件…', () => dirDialog(S.agentWorkdir || '', false)],
    ['设置本会话工作目录…', () => dirDialog(S.agentWorkdir || '', true)],
  ]);
  const spark = menu('✨', '技能', S.agentSkills.map((s) => [s.name, () => { ta.value = s.prompt; ta.focus(); }]));
  const slash = menu('/', '快捷命令', [
    ['清空当前会话', agentClear],
    ['导出为 Markdown', agentExport],
    ['打开会话历史', () => toggleDrawer(true)],
  ]);
  const at = menu('@', '指定群并把该群今天的消息带进输入框',
    S.groups.slice(0, 14).map((g) => [g.name || String(g.code), () => agentQuote(ta, g.code)]));
  const ctxMenu = menu(S.agentCtx ? '带上下文' : '不带上下文', '是否把监控群相关消息放进上下文', [
    ['带上下文（推荐）', () => { S.agentCtx = true; localStorage.setItem('qqagentctx', '1'); paint(); }],
    ['不带上下文', () => { S.agentCtx = false; localStorage.setItem('qqagentctx', '0'); paint(); }],
  ]);
  const approvalMenu = agentApprovalMenu();
  const levelMenu = menu(LEVELS[S.agentLevel][0], '输出档位（温度 / 最大长度）',
    Object.keys(LEVELS).map((k) => [`${LEVELS[k][0]}　温度 ${LEVELS[k][1]} · 上限 ${LEVELS[k][2]}`,
      () => { S.agentLevel = k; localStorage.setItem('qqagentlevel', k); paint(); }]));
  const prov = await agentProviders();
  const modelMenu = menu(prov.label, '对话模型供应商（设置-AI接入 里可增删）', prov.items);
  const send = el('button', 'send-btn');
  send.title = '发送 / 停止';
  setSend(send, false);
  row.append(plusMenu, spark, slash, at, ctxMenu, approvalMenu, levelMenu, modelMenu, el('span', 'spacer'), send);
  box.append(filesRow, ta, row);
  wrapEl.append(box);
  V.append(wrapEl);
  V.append(plus);
  renderAgentFiles(filesRow);
  bindAgentFiles(box, ta);
  renderAgentApprovalBar();

  ta.oninput = () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 160) + 'px'; };
  ta.onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send.click(); } };
  send.onclick = () => S.agentBusy ? agentStop() : agentSend(ta, send, log);
  if (ta.value) send.click();
  ta.focus();
  if (new URLSearchParams(location.search).has('drawer')) toggleDrawer(true);
}

async function agentSend(ta, send, log) {
  const text = ta.value.trim();
  if (!text || S.agentBusy) return;
  S.agentBusy = true;
  setSend(send, true);
  ta.value = '';
  ta.style.height = 'auto';
  const center = log.querySelector('.agent-center');
  if (center) center.remove();
  const atts = S.agentFiles.map((f) => ({ name: f.name, bytes: f.bytes, hash: f.hash || null }));
  S.agent.push({ role: 'user', content: text, files: atts.length ? atts : null });
  log.append(agentBubble('user', text, atts).wrap);  const asst = agentBubble('assistant', '');
  asst.bubble.classList.remove('md');
  asst.bubble.classList.add('streaming');
  log.append(asst.wrap);
  log.scrollTop = log.scrollHeight;
  S.agent.push({ role: 'assistant', content: '' });
  const slot = S.agent[S.agent.length - 1];
  try {
    S.agentAbort = new AbortController();
    const resp = await fetch('/api/agent', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: S.agentAbort.signal,
      body: JSON.stringify({
        history: S.agent.slice(0, -1),
        context: S.agentCtx,
        approval: S.agentApproval,
        sid: S.agentSid,
        opts: { temperature: LEVELS[S.agentLevel][1], max_tokens: LEVELS[S.agentLevel][2] },
      }),
    });
    if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    for (;;) {
      const r = await reader.read();
      if (r.done) break;
      buf += dec.decode(r.value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!line.startsWith('data:')) continue;
        const payload = line.slice(5).trim();
        if (!payload || payload === '[DONE]') continue;
        let obj;
        try { obj = JSON.parse(payload); } catch { continue; }
        if (obj.error) throw new Error(obj.error);
        if (obj.tool) {
          const line = el('div', 'agent-tool-line', obj.tool.status === 'running'
            ? `正在查询：${obj.tool.name}` : `已完成只读查询：${obj.tool.name}`);
          log.append(line);
          log.scrollTop = log.scrollHeight;
          continue;
        }
        const delta = obj.choices && obj.choices[0] && obj.choices[0].delta;
        if (delta && delta.content) {
          slot.content += delta.content;
          asst.bubble.textContent = slot.content;
          log.scrollTop = log.scrollHeight;
        }
      }
    }
  } catch (e) {
    const note = (e && e.name === 'AbortError') ? '（已停止）' : '（出错：' + e + '）';
    slot.content += (slot.content ? '\n' : '') + note;
    asst.bubble.textContent = slot.content;
  }
  fillAgentBubble(asst.bubble, 'assistant', slot.content);
  asst.bubble.classList.remove('streaming');
  S.agentBusy = false;
  S.agentAbort = null;
  setSend(send, false);
  log.scrollTop = log.scrollHeight;
  await agentPersist();
  if (S.agentFiles.length) {
    S.agentFiles = [];
    const row = document.getElementById('agentFilesRow');
    if (row) renderAgentFiles(row);
  }
}

/* ===== CT-Agent 会话与输入卡控件 ===== */
S.agentLevel = localStorage.getItem('qqagentlevel') || 'mid';
S.agentFiles = [];
S.agentWorkdir = '';
S.agentSkills = null;
S.agentBrief = null;
S.agentAbort = null;
const LEVELS = { low: ['低', 0.2, 800], mid: ['中', 0.4, 1500], high: ['高', 0.7, 2600] };
const T_ICONS = {
  history: '<path d="M3 12a9 9 0 1 0 3.5-7.1L3 8"/><path d="M3 3v5h5"/><path d="M12 8v4.2l3.2 1.9"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  export: '<path d="M14 3v5h5"/><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M9 13h6M9 17h4"/>',
  popup: '<path d="M14 4h6v6"/><path d="M10 14 20 4"/><path d="M19 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h5"/>',
  edit: '<path d="M4 20h4L18 10l-4-4L4 16z"/><path d="M13.5 6.5 17.5 10.5"/>',
};

const sessionsApi = (body) => fetch('/api/sessions', {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
}).then((x) => x.json());

function titleActions(items) {
  const box = document.getElementById('titleActions');
  box.innerHTML = '';
  for (const [t, icon, fn] of items) {
    const b = el('button', 'round-btn');
    b.title = t;
    b.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${T_ICONS[icon]}</svg>`;
    b.onclick = fn;
    box.append(b);
  }
}

function menu(label, title, items) {
  const det = el('details', 'ct-menu');
  const sum = el('summary', 'ct-btn ct-btn-ghost menu-sum');
  sum.title = title;
  sum.textContent = label;
  const panel = el('div', 'ct-menu-panel');
  for (const [text, fn] of items) {
    const b = el('button', 'ct-menu-item', text);
    b.onclick = () => { det.open = false; fn(); };
    panel.append(b);
  }
  det.append(sum, panel);
  return det;
}

function setSend(send, busy) {
  send.classList.toggle('stop', busy);
  send.innerHTML = busy
    ? '<svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>'
    : '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg>';
}

function agentStop() {
  if (S.agentAbort) S.agentAbort.abort();
}

async function agentPersist() {
  if (!S.agent.length) return;
  if (!S.agentSid) S.agentSid = (await sessionsApi({ action: 'new' })).id;
  const r = await sessionsApi({ action: 'save', id: S.agentSid, messages: S.agent });
  if (r.brief) S.agentBrief = r.brief;
}

async function agentNew() {
  await agentPersist();
  const r = await sessionsApi({ action: 'new' });
  S.agentSid = r.id;
  S.agent = [];
  S.agentFiles = [];
  S.agentWorkdir = '';
  S.agentBrief = r.brief;
  toggleDrawer(false);
  await paint();
}

async function agentOpenSession(id) {
  await agentPersist();
  const r = await sessionsApi({ action: 'open', id });
  if (!r.ok) { dialog('打不开', `<span class="err">${r.error}</span>`); return; }
  S.agentSid = id;
  applySession(r.session);
  await sessionsApi({ action: 'activate', id });
  toggleDrawer(false);
  await paint();
}

async function agentClear() {
  if (!await requestAgentApproval('清空当前会话。清空后，本会话中的消息将不能恢复。', true)) return;
  if (S.agentSid) await sessionsApi({ action: 'clear', id: S.agentSid });
  S.agent = [];
  await paint();
}

async function agentExport() {
  const r = await sessionsApi({ action: 'open', id: S.agentSid });
  const msgs = (r.ok && r.session.messages) || S.agent;
  if (!msgs.length) { dialog('没有内容', '当前会话还没有消息。'); return; }
  if (!await requestAgentApproval('把当前会话导出为 Markdown 文件并下载到本机。')) return;
  const title = (r.ok && r.session.title) || '对话';
  const md = `# ${title}\n\n` + msgs.map((m) => `**${m.role === 'user' ? '我' : 'CT-Agent'}** · ${fmtTime(m.ts || Math.floor(Date.now() / 1000), true)}\n\n${m.content}\n`).join('\n---\n\n');
  const a = el('a');
  a.href = URL.createObjectURL(new Blob([md], { type: 'text/markdown;charset=utf-8' }));
  a.download = `${title.replace(/[\\/:*?"<>|]/g, '_').slice(0, 30)}.md`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}

function toggleDrawer(on) {
  const d = document.getElementById('agentDrawer');
  const open = on === undefined ? !d.classList.contains('open') : on;
  d.classList.toggle('open', open);
  if (open) renderDrawer();
}

async function renderDrawer() {
  const d = document.getElementById('agentDrawer');
  const res = await sessionsApi({ action: 'list' });
  const brief = res.brief || { sessions: [], active: null };
  S.agentBrief = brief;
  d.innerHTML = '';
  const head = el('div', 'drawer-head');
  head.append(el('b', null, '会话历史'));
  const nb = el('button', 'ct-btn ct-btn-primary', '新建');
  nb.onclick = agentNew;
  head.append(nb);
  d.append(head);
  const list = el('div', 'drawer-list ct-scroll');
  if (!brief.sessions.length) list.append(el('div', 'ct-hint', '还没有会话，发一条消息就自动生成。'));
  for (const s of brief.sessions) {
    const row = el('div', 'drawer-item' + (s.id === brief.active ? ' active' : ''));
    const main = el('button', 'drawer-main');
    main.append(el('b', null, s.title || '新对话'), el('span', null, `${s.count} 条 · ${fmtTime(s.updated, true)}`));
    main.onclick = () => agentOpenSession(s.id);
    const ren = el('button', 'drawer-act', '改名');
    ren.onclick = async () => {
      const t = prompt('会话标题', s.title);
      if (t === null) return;
      const r = await sessionsApi({ action: 'rename', id: s.id, title: t });
      if (r.brief) { S.agentBrief = r.brief; renderDrawer(); }
    };
    const del = el('button', 'drawer-act', '删除');
    del.onclick = async () => {
      if (!await requestAgentApproval(`删除会话「${s.title || '新对话'}」，其中消息会一起删除且不能恢复。`, true)) return;
      const r = await sessionsApi({ action: 'delete', id: s.id });
      if (s.id === S.agentSid) { S.agentSid = null; S.agent = []; }
      if (r.brief) { S.agentBrief = r.brief; renderDrawer(); }
      if (!S.agentSid) paint();
    };
    row.append(main, ren, del);
    list.append(row);
  }
  d.append(list);
}

async function agentProviders() {
  const data = S.providers || (S.providers = await jget('/api/providers'));
  const cur = data.providers.find((p) => p.id === data.active) || data.providers[0];
  const items = data.providers.map((p) => [`${p.label} · ${p.model || '(未填模型)'}`, async () => {
    const r = await fetch('/api/providers', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        active: p.id,
        providers: data.providers.map((x) => ({ ...x, key: x.key_set ? '__keep__' : '' })),
      }),
    }).then((x) => x.json());
    if (!r.ok) { dialog('切换失败', `<span class="err">${r.error}</span>`); return; }
    S.providers = await jget('/api/providers');
    paint();
  }]);
  return { label: cur.model || cur.label, items };
}

async function agentQuote(ta, code) {
  const g = code || S.group;
  if (!g) { dialog('先选个群', '点 + 之前先在左边选一个群，或用 @ 直接指定。'); return; }
  const rows = await jget(`/api/stream?group=${g}&days=1&onlyHits=0&offset=0`);
  if (!rows.length) { dialog('没有消息', '这个群今天还没有本地记录。'); return; }
  const lines = rows.slice(0, 14).reverse().map((r) => `${r.who || '?'}：${(r.text || '').replace(/\s+/g, ' ').slice(0, 120)}`);
  ta.value = `【引用 ${rows[0].gname || rows[0].name || g} 今天的 ${lines.length} 条】\n${lines.join('\n')}\n\n${ta.value}`;
  ta.focus();
  ta.dispatchEvent(new Event('input'));
}

const IMG_EXT = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp'];
const TEXT_EXT = ['.txt', '.md', '.py', '.js', '.ts', '.json', '.csv', '.log', '.yaml', '.yml',
  '.ini', '.cfg', '.conf', '.html', '.css', '.go', '.java', '.c', '.h', '.cpp',
  '.sh', '.bat', '.ps1', '.xml', '.sql', '.toml', '.srt', '.ass'];

function guessKind(name) {
  const ext = (name.match(/\.[^.]*$/) || [''])[0].toLowerCase();
  if (IMG_EXT.includes(ext)) return 'image';
  if (TEXT_EXT.includes(ext)) return 'text';
  return 'binary';
}

function applySession(s) {
  S.agentSid = s.id;
  S.agent = (s.messages || []).map((m) => ({ role: m.role, content: m.content, ts: m.ts, files: m.files || null }));
  S.agentFiles = (s.files || []).slice();
  S.agentWorkdir = s.workdir || '';
}

/* ===== 一键送 ComfyUI 出图 ===== */
function comfyViewUrl(im) {
  const qs = new URLSearchParams({
    filename: im.filename || '', subfolder: im.subfolder || '', type: im.type || 'output',
  });
  return '/api/comfy/view?' + qs.toString();
}

async function pollComfy(promptId, box, seed) {
  const token = (box.__poll = (box.__poll || 0) + 1);
  box.innerHTML = '';
  const line = el('div', 'ct-hint');
  const head = '任务 #' + promptId.slice(0, 8) + (seed != null ? ' · 种子 ' + seed : '');
  line.textContent = head;
  box.append(line);
  const deadline = Date.now() + 15 * 60 * 1000;
  let misses = 0;
  while (Date.now() < deadline) {
    if (!document.getElementById('dialog').open) return;
    let r = null;
    try {
      r = await jpost('/api/comfy/status', { prompt_id: promptId });
    } catch (e) {
      line.textContent = head + ' · 查询失败（重试中）：' + (e.message || e);
    }
    if (box.__poll !== token) return;
    if (r) {
      if (r.state === 'done') {
        line.textContent = head + ' · 出图完成';
        const imgs = (r.images || []).slice(0, 8);
        if (imgs.length) {
          const grid = el('div', 'comfy-imgs');
          for (const im of imgs) {
            const a = el('a', 'comfy-img');
            a.href = im.url; a.target = '_blank'; a.rel = 'noopener';
            a.title = (im.type === 'output' ? '最终图' : '预览图') + ' · ' + im.filename + '（点击看大图）';
            const img = el('img');
            img.src = comfyViewUrl(im); img.loading = 'lazy'; img.alt = im.filename;
            a.append(img);
            grid.append(a);
          }
          box.append(grid);
        }
        if (r.error) box.append(el('div', 'ct-hint err', '有一处节点执行报错：' + r.error));
        if (!imgs.length && !r.error) box.append(el('div', 'ct-hint', '没有输出图片（工作流里没接保存/预览节点？）'));
        return;
      }
      if (r.state === 'error') {
        line.textContent = head + ' · 失败：' + (r.error || '未知错误');
        return;
      }
      if (r.state === 'unknown') {
        misses += 1;
        if (misses >= 3) {
          line.textContent = head + ' · ComfyUI 里查不到这个任务了（服务可能重启过，或历史被清空）';
          return;
        }
      } else {
        misses = 0;
      }
      line.textContent = r.state === 'running' ? head + ' · 生成中…'
        : r.state === 'queued' ? head + ' · 排队中' + (r.position ? '（第 ' + r.position + ' 位）' : '') + '…'
        : head + ' · 等待 ComfyUI 回应…';
    }
    await new Promise((res) => setTimeout(res, 2500));
  }
  line.textContent = head + ' · 等了 15 分钟还没完，去 ComfyUI 看吧';
}

async function openComfy(text) {
  document.getElementById('dialogTitle').textContent = '发送到 ComfyUI';
  const dlg = document.getElementById('dialog');
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const prompt = el('textarea', 'ct-textarea comfy-prompt');
  prompt.rows = 3;
  prompt.value = text;
  prompt.placeholder = '提示词（已预填消息正文，可以改）';
  body.append(prompt);
  let info;
  try {
    info = await jget('/api/comfy');
  } catch (e) {
    body.append(el('div', 'ct-empty err', '读工作流失败：' + (e.message || e)));
    if (!dlg.open) dlg.showModal();
    return;
  }
  // 服务地址：在线探测 + 界面里改（写进 work/config.json 的 comfy_server）
  const srv = el('div', 'comfy-server');
  srv.append(el('span', 'comfy-server-url', '服务：' + info.server));
  const pingBtn = el('button', 'ct-btn comfy-link comfy-ping', '测在线');
  pingBtn.type = 'button';
  pingBtn.title = '请求 /system_stats 看 ComfyUI 是否在线';
  pingBtn.onclick = async () => {
    pingBtn.disabled = true; pingBtn.textContent = '探测中…';
    pingBtn.classList.remove('ok', 'err');
    try {
      const r = await jpost('/api/comfy/ping', {});
      if (r.online) {
        pingBtn.textContent = '在线 · ' + r.ms + 'ms';
        pingBtn.title = r.version ? 'ComfyUI ' + r.version : '在线';
        pingBtn.classList.add('ok');
      } else {
        pingBtn.textContent = '连不上';
        pingBtn.title = r.error || '连不上';
        pingBtn.classList.add('err');
      }
    } catch (e) {
      pingBtn.textContent = '连不上';
      pingBtn.title = String((e && e.message) || e);
      pingBtn.classList.add('err');
    }
    pingBtn.disabled = false;
  };
  const editBtn = el('button', 'ct-btn comfy-link', '改地址');
  editBtn.type = 'button';
  editBtn.title = '改 ComfyUI 服务地址（保存到配置，所有工作流共用）';
  editBtn.onclick = () => {
    if (srv.querySelector('.comfy-srv-edit')) return;
    const box = el('div', 'comfy-srv-edit');
    const inp = el('input', 'ct-input');
    inp.value = info.server;
    inp.placeholder = 'http://127.0.0.1:8188';
    const saveBtn = el('button', 'ct-btn', '保存地址');
    saveBtn.type = 'button';
    saveBtn.onclick = async () => {
      saveBtn.disabled = true;
      try {
        await jpost('/api/config', { comfy_server: inp.value.trim() });
        showToast('ComfyUI 地址已保存');
        openComfy(prompt.value);
      } catch (e) {
        showToast('保存失败：' + (e.message || e));
        saveBtn.disabled = false;
      }
    };
    const cancel = el('button', 'ct-btn', '取消');
    cancel.type = 'button';
    cancel.onclick = () => box.remove();
    box.append(inp, saveBtn, cancel);
    srv.append(box);
    inp.focus();
    inp.select();
  };
  srv.append(pingBtn, editBtn);
  body.append(srv);

  const jobs = (info.jobs || []).slice(0, 10);
  const jobsWrap = el('div', 'comfy-jobs');
  const renderJobs = () => {
    jobsWrap.innerHTML = '';
    if (!jobs.length) return;
    const jhead = el('div', 'comfy-jobs-head');
    jhead.append(el('b', null, '最近出图（' + jobs.length + '）'));
    const clr = el('button', 'ct-btn comfy-link', '清空记录');
    clr.type = 'button';
    clr.title = '只清这里的记录，不删 ComfyUI 里的历史和图';
    clr.onclick = async () => {
      try {
        await jpost('/api/comfy/jobs_clear', {});
        jobs.length = 0;
        renderJobs();
      } catch (e) {
        showToast('清空失败：' + (e.message || e));
      }
    };
    jhead.append(clr);
    jobsWrap.append(jhead);
    for (const j of jobs) {
      const jr = el('div', 'comfy-job');
      const meta = el('div', 'comfy-job-meta');
      if (j.ts) meta.append(el('span', 'comfy-job-time', fmtTime(j.ts, true)));
      meta.append(el('b', null, j.workflow || '工作流'));
      if (j.seed != null) meta.append(el('span', 'ct-hint', '种子 ' + j.seed));
      if (j.text) meta.append(el('span', 'comfy-job-text', '「' + j.text + '」'));
      const look = el('button', 'ct-btn', '看结果');
      look.type = 'button';
      look.title = '重新查这个任务的结果图（任务 #' + String(j.prompt_id || '').slice(0, 8) + '）';
      const jout = el('div', 'comfy-result');
      look.onclick = () => pollComfy(String(j.prompt_id || ''), jout, j.seed);
      jr.append(meta, look, jout);
      jobsWrap.append(jr);
    }
  };

  if (!info.workflows.length) {
    body.append(el('div', 'ct-empty', '还没有工作流。在上面填 ComfyUI 导出的 API 格式 JSON 文件路径，点「导入工作流」。'));
  }
  const list = el('div', 'comfy-list');
  for (const w of info.workflows) {
    const row = el('div', 'comfy-row');
    const head = el('div', 'comfy-head');
    head.append(el('b', null, w.name));
    const tnodes = w.text_nodes || [];
    if (tnodes.length > 1) {
      const pick = el('select', 'ct-select comfy-node-pick');
      pick.title = '工作流里有多个文本节点，选哪个当提示词';
      for (const t of tnodes) {
        const opt = el('option', null, '提示词节点 #' + t[0] + ' ' + t[1] + (t[2] ? ' · ' + t[2] : ''));
        opt.value = String(t[0]);
        pick.append(opt);
      }
      pick.value = String(w.prompt_node || '');
      if (!pick.value) pick.value = String(tnodes[0][0]);
      pick.onchange = async () => {
        pick.disabled = true;
        try {
          await jpost('/api/comfy/node', { id: w.id, prompt_node: pick.value });
          w.prompt_node = pick.value;
          showToast('提示词节点已改成 #' + pick.value);
        } catch (e) {
          showToast('改节点失败：' + (e.message || e));
          pick.value = String(w.prompt_node || '');
        }
        pick.disabled = false;
      };
      head.append(pick);
    } else {
      head.append(el('span', 'ct-hint', ' 提示词节点 ' + (w.prompt_node || '未指定')));
    }
    if (!w.exists) head.append(el('span', 'ct-hint err', ' · 文件丢失'));
    row.append(head);
    const ctl = {};
    const kn = w.knobs || [];
    const dup = {};
    for (const k of kn) dup[k.label] = (dup[k.label] || 0) + 1;
    if (kn.length) {
      const knobsBox = el('div', 'comfy-knobs');
      for (const k of kn) {
        const cell = el('label', 'comfy-knob');
        if (k.kind === 'enum') cell.classList.add('comfy-knob-wide');
        if (k.title) cell.title = k.title + '（节点 #' + k.nid + '）';
        cell.append(el('span', 'comfy-knob-label', k.label + (dup[k.label] > 1 ? ' #' + k.nid : '')));
        let inp;
        if (k.kind === 'enum') {
          inp = el('select', 'ct-select');
          for (const o of k.options || []) {
            const opt = el('option', null, o);
            opt.value = o;
            inp.append(opt);
          }
          inp.value = k.current;
        } else if (k.kind === 'seed') {
          inp = el('input', 'ct-input');
          inp.type = 'number'; inp.min = '0'; inp.step = '1';
          inp.placeholder = '留空 = 每次随机';
          if (k.current >= 0) inp.value = String(k.current);
          inp.title = k.current < 0
            ? '工作流里是 -1（ComfyUI 前端的随机标记）；提交时由本工具滚一个随机种子，用完会显示'
            : '留空 = 用工作流里固定的种子';
        } else {
          inp = el('input', 'ct-input');
          inp.type = 'number';
          inp.step = k.kind === 'int' ? '1' : '0.1';
          if (k.min !== undefined) inp.min = String(k.min);
          if (k.max !== undefined) inp.max = String(k.max);
          inp.value = String(k.current);
        }
        cell.append(inp);
        knobsBox.append(cell);
        ctl[k.nid + '|' + k.field] = { k, inp };
      }
      row.append(knobsBox);
    }
    const out = el('div', 'comfy-result');
    const send = el('button', 'ct-btn ct-btn-primary comfy-send', '发送出图');
    send.onclick = async () => {
      const txt = prompt.value.trim();
      if (!txt) { showToast('提示词是空的'); prompt.focus(); return; }
      const overrides = {};
      let seed = null, bad = '';
      for (const key of Object.keys(ctl)) {
        const { k, inp } = ctl[key];
        const raw = String(inp.value).trim();
        if (k.kind === 'seed') {
          if (raw === '') continue;
          const n = Number(raw);
          if (!Number.isInteger(n) || n < 0) { bad = '种子要填非负整数'; break; }
          seed = n;
        } else if (k.kind === 'enum') {
          (overrides[k.nid] = overrides[k.nid] || {})[k.field] = raw;
        } else {
          const n = Number(raw);
          if (raw === '' || Number.isNaN(n)) { bad = k.label + ' 不是数字'; break; }
          (overrides[k.nid] = overrides[k.nid] || {})[k.field] = k.kind === 'int' ? Math.round(n) : n;
        }
      }
      if (bad) { showToast(bad); return; }
      send.disabled = true; send.textContent = '提交中…';
      try {
        const r = await jpost('/api/comfy/send', { id: w.id, text: txt, overrides, seed }, SLOW_REQ_TIMEOUT);
        if (!r.ok) throw new Error(r.error || '提交失败');
        send.disabled = false; send.textContent = '发送出图';
        showToast('已提交 ComfyUI：' + r.prompt_id);
        window.__comfyLast = { promptId: r.prompt_id, server: info.server, seed: r.seed };
        const job = r.job || { prompt_id: r.prompt_id, workflow: r.workflow || w.name, wf_id: w.id,
          seed: r.seed, text: txt.slice(0, 80), ts: Math.floor(Date.now() / 1000) };
        jobs.unshift(job);
        if (jobs.length > 10) jobs.length = 10;
        renderJobs();
        pollComfy(r.prompt_id, out, r.seed);
      } catch (e) {
        send.textContent = '失败';
        out.innerHTML = '';
        const tip = el('div', 'ct-empty err');
        tip.textContent = e.message || String(e);
        out.append(tip);
        setTimeout(() => { send.disabled = false; send.textContent = '发送出图'; }, 1500);
      }
    };
    const check = el('button', 'ct-btn', '检查节点');
    check.onclick = async () => {
      check.disabled = true; check.textContent = '检查中…'; check.title = '只比对节点清单，不会提交任务';
      try {
        const r = await jpost('/api/comfy/check', { id: w.id }, SLOW_REQ_TIMEOUT);
        check.textContent = r.missing && r.missing.length ? '缺 ' + r.missing.length + ' 个节点' : '节点齐全';
        check.title = (r.missing && r.missing.length) ? '缺少：' + r.missing.join('、') : '这台 ComfyUI 都有';
      } catch (e) {
        check.textContent = '检查失败';
        check.title = String((e && e.message) || e);
      }
      check.disabled = false;
    };
    const del = el('button', 'ct-btn', '删除');
    del.onclick = async () => {
      if (!confirm('删除工作流「' + w.name + '」？只删本工具里的登记，不动你的原始文件。')) return;
      await jpost('/api/comfy/del', { id: w.id }).catch(() => {});
      row.remove();
    };
    row.append(send, check, del, out);
    list.append(row);
  }
  body.append(list);
  body.append(jobsWrap);
  renderJobs();
  const form = el('div', 'comfy-add');
  form.append(el('div', 'ct-hint', '导入新工作流（ComfyUI 菜单「导出（API）」保存的 JSON 文件）：'));
  const file = el('input', 'comfy-file');
  file.type = 'file';
  file.accept = '.json,application/json';
  const path = el('input', 'ct-input');
  path.placeholder = '或者填 JSON 文件的完整路径';
  path.style.width = '100%';
  const name = el('input', 'ct-input');
  name.placeholder = '名字（留空用文件名）';
  const fileHint = el('div', 'ct-hint');
  const add = el('button', 'ct-btn', '导入工作流');
  let picked = null;
  file.onchange = async () => {
    picked = null;
    const f = file.files && file.files[0];
    if (!f) { fileHint.textContent = ''; return; }
    try {
      picked = { json: await f.text(), name: f.name.replace(/\.json$/i, '') };
      path.value = '';
      name.placeholder = '名字（留空用文件名：' + picked.name + '）';
      fileHint.textContent = '已选文件：' + f.name + '（点「导入工作流」提交）';
    } catch (e) {
      fileHint.textContent = '';
      showToast('读文件失败：' + (e.message || e));
    }
  };
  path.oninput = () => {
    if (path.value.trim() && picked) {
      picked = null;
      file.value = '';
      fileHint.textContent = '';
      name.placeholder = '名字（留空用文件名）';
    }
  };
  add.onclick = async () => {
    const p = path.value.trim();
    if (!p && !picked) { showToast('先选择 JSON 文件，或填文件完整路径'); return; }
    add.disabled = true; add.textContent = '导入中…';
    try {
      await jpost('/api/comfy/add', {
        path: p,
        json: p ? '' : picked.json,
        name: name.value.trim() || (p ? '' : picked.name),
      });
      openComfy(prompt.value);
    } catch (e) {
      add.textContent = '导入失败'; add.title = e.message || String(e);
      showToast('导入失败：' + (e.message || e));
      setTimeout(() => { add.disabled = false; add.textContent = '导入工作流'; }, 1500);
    }
  };
  form.append(file, path, name, fileHint, add);
  // 导入表单放服务行下面、工作流列表上面，不用滚到底
  body.insertBefore(form, list);
  if (!dlg.open) dlg.showModal();
  prompt.focus();
}

async function fetchMissingImage(tile, rowid, item) {
  if (tile.dataset.busy === '1') return;
  tile.dataset.busy = '1';
  tile.classList.add('loading');
  tile.innerHTML = '';
  tile.append(el('span', null, '正在尝试下载原图…'));
  let r = null;
  try {
    r = await reqRaw('/api/media/fetch', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rowid, idx: item.idx }),
    }, 0, 60000);
  } catch (e) {
    r = { ok: false, reason: 'network', error: '请求监控服务失败：' + (e.message || e) };
  }
  tile.dataset.busy = '';
  tile.classList.remove('loading');
  if (r && r.ok && r.hash) {
    item.hash = r.hash;
    tile.classList.remove('msg-media-placeholder');
    tile.title = item.name || '';
    tile.innerHTML = '';
    const im = el('img');
    im.src = '/api/media/' + r.hash + '?thumb=1';
    im.alt = item.name || '';
    tile.append(im);
    tile.onclick = () => previewImage(r.hash, item.name);
    const mediaBox = tile.closest('.msg-media');
    const hint = mediaBox ? mediaBox.querySelector('.msg-media-missing') : null;
    if (hint) {
      const left = mediaBox.querySelectorAll('.msg-media-placeholder').length;
      if (left) hint.textContent = `${left} 张图片本机 QQ 尚未下载；点占位图可尝试下载原图，或在 QQ 里打开这条消息后自动补上`;
      else hint.remove();
    }
    previewImage(r.hash, item.name);
    return;
  }
  tile.innerHTML = '';
  tile.append(el('span', null, '图片未缓存'), el('span', 'msg-media-hint', '点击重试'));
  imageFetchFailed(item, r || {});
}

function imageFetchFailed(item, r) {
  const dlg = document.getElementById('dialog');
  document.getElementById('dialogTitle').textContent = '这张图暂时下载不了';
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const box = el('div', 'imgfail');
  box.append(el('p', null, r.error || '下载原图失败'));
  const steps = el('ol', 'imgfail-steps');
  steps.append(
    el('li', null, '在 QQ 里打开这条消息所在的群，找到这条消息，点一下图片或「查看原图」，QQ 会把原图存到本机缓存。'),
    el('li', null, '回到这里再点一次这张占位图（监控会先重查本地缓存），或者等下一轮自动回补。'),
  );
  box.append(steps);
  const meta = [item.name, item.bytes ? humanBytes(item.bytes) : '',
    item.width && item.height ? `${item.width}×${item.height}` : ''].filter(Boolean).join(' · ');
  if (meta) box.append(el('div', 'ct-hint', meta));
  body.append(box);
  if (!dlg.open) dlg.showModal();
}

function previewImage(hash, name, title) {
  const dlg = document.getElementById('dialog');
  dlg.classList.add('imgview-dialog');
  document.getElementById('dialogTitle').textContent = title || ('图片预览 · ' + (name || ''));
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const wrap = el('div', 'imgview');
  const bar = el('div', 'imgview-bar');
  const mk = (text, tip) => { const b = el('button', 'ct-btn', text); b.type = 'button'; b.title = tip; return b; };
  const btnOut = mk('− 缩小', '滚轮向下也能缩小');
  const btnIn = mk('+ 放大', '滚轮向上也能放大');
  const btnFit = mk('适应窗口', '完整显示整张图');
  const btnOne = mk('1:1', '按原始像素显示');
  const pct = el('span', 'imgview-pct', '');
  bar.append(btnOut, btnIn, btnFit, btnOne, pct);
  const stage = el('div', 'imgview-stage');
  const img = el('img', 'imgview-img');
  img.alt = name || '';
  img.draggable = false;
  stage.append(img);
  wrap.append(bar, stage);
  body.append(wrap);
  if (!dlg.open) dlg.showModal();

  const view = { s: 1, x: 0, y: 0, fit: 1, w: 0, h: 0 };
  const apply = () => {
    img.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.s})`;
    pct.textContent = Math.round(view.s * 100) + '%';
  };
  const centerOn = (s) => {
    const sw = stage.clientWidth, sh = stage.clientHeight;
    view.s = Math.min(Math.max(s, 0.05), 16);
    view.x = (sw - view.w * view.s) / 2;
    view.y = (sh - view.h * view.s) / 2;
    apply();
  };
  const fit = () => {
    const sw = stage.clientWidth, sh = stage.clientHeight;
    if (!sw || !sh || !view.w || !view.h) return;
    view.fit = Math.min(Math.max(Math.min(sw / view.w, sh / view.h), 0.05), 1);
    centerOn(view.fit);
  };
  const zoomAt = (cx, cy, factor) => {
    const ns = Math.min(Math.max(view.s * factor, 0.05), 16);
    if (ns === view.s) return;
    const k = ns / view.s;
    view.x = cx - (cx - view.x) * k;
    view.y = cy - (cy - view.y) * k;
    view.s = ns;
    apply();
  };
  const center = () => [stage.clientWidth / 2, stage.clientHeight / 2];
  btnOut.onclick = () => zoomAt(...center(), 1 / 1.25);
  btnIn.onclick = () => zoomAt(...center(), 1.25);
  btnFit.onclick = fit;
  btnOne.onclick = () => centerOn(1);
  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    const rect = stage.getBoundingClientRect();
    zoomAt(e.clientX - rect.left, e.clientY - rect.top, e.deltaY < 0 ? 1.16 : 1 / 1.16);
  }, { passive: false });
  let drag = null;
  stage.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    drag = { px: e.clientX, py: e.clientY, x: view.x, y: view.y };
    stage.setPointerCapture(e.pointerId);
    stage.classList.add('dragging');
  });
  stage.addEventListener('pointermove', (e) => {
    if (!drag) return;
    view.x = drag.x + (e.clientX - drag.px);
    view.y = drag.y + (e.clientY - drag.py);
    apply();
  });
  const stopDrag = (e) => {
    if (!drag) return;
    drag = null;
    stage.classList.remove('dragging');
    try { stage.releasePointerCapture(e.pointerId); } catch (_) { /* 指针已释放 */ }
  };
  stage.addEventListener('pointerup', stopDrag);
  stage.addEventListener('pointercancel', stopDrag);
  stage.addEventListener('dblclick', (e) => {
    const rect = stage.getBoundingClientRect();
    if (Math.abs(view.s - view.fit) < 0.01) {
      zoomAt(e.clientX - rect.left, e.clientY - rect.top, (view.fit >= 0.99 ? 2 : 1) / view.s);
    } else {
      fit();
    }
  });
  img.onload = () => {
    view.w = img.naturalWidth || 1;
    view.h = img.naturalHeight || 1;
    fit();
  };
  img.onerror = () => {
    stage.innerHTML = '';
    stage.append(el('div', 'ct-empty', '原图加载失败'));
  };
  img.src = '/api/media/' + hash;
  if (img.complete && img.naturalWidth) img.onload();
}

function renderAgentFiles(box) {
  box.innerHTML = '';
  const wd = el('button', 'wd-chip');
  wd.title = '设置本会话的工作目录（模型会看到目录顶层清单）';
  wd.textContent = S.agentWorkdir ? '工作目录：' + S.agentWorkdir.split(/[\\/]/).pop() : '设置工作目录';
  wd.onclick = () => dirDialog(S.agentWorkdir || '', true);
  box.append(wd);
  for (const f of S.agentFiles || []) {
    const chip = el('span', 'att-chip');
    if (f.hash) {
      const im = el('img');
      im.src = '/api/media/' + f.hash;
      im.title = f.name;
      im.onclick = () => previewImage(f.hash, f.name);
      chip.append(im);
    } else {
      chip.append(el('b', null, f.name), el('span', null, (f.bytes / 1024).toFixed(0) + 'KB'));
    }
    const x = el('button', 'att-x', '×');
    x.title = '移除';
    x.onclick = async () => {
      if (S.agentSid) await sessionsApi({ action: 'detach', id: S.agentSid, name: f.name });
      S.agentFiles = S.agentFiles.filter((y) => y.name !== f.name);
      renderAgentFiles(box);
    };
    chip.append(x);
    box.append(chip);
  }
}

const AGENT_SENSITIVE_EXT = ['.env', '.key', '.pem', '.p12', '.pfx', '.kdbx', '.db', '.sqlite', '.sqlite3'];

function isHighRiskAgentFile(file) {
  const name = String(file.name || '').toLowerCase();
  const path = String(file.path || '').toLowerCase();
  return AGENT_SENSITIVE_EXT.some((ext) => name.endsWith(ext))
    || /(^|[\\/])(\.ssh|\.aws|\.gnupg|appdata|microsoft|windows)([\\/]|$)/.test(path)
    || Number(file.bytes || file.size || 0) > 20 * 1024 * 1024;
}

async function uploadAgentFiles(list) {
  const files = [...list].slice(0, 8);
  if (!files.length) return;
  const highRisk = files.some(isHighRiskAgentFile);
  const names = files.map((f) => f.name || '粘贴图片').join('、');
  if (!await requestAgentApproval(`向当前会话引入 ${files.length} 个文件：${names}${highRisk ? '（含敏感类型或大文件）' : ''}。`, highRisk)) return;
  if (!S.agentSid) S.agentSid = (await sessionsApi({ action: 'new' })).id;
  for (const f of files) {
    const name = f.name || '粘贴图片.png';
    const r = await fetch(`/api/upload?sid=${encodeURIComponent(S.agentSid)}&name=${encodeURIComponent(name)}`,
      { method: 'POST', body: f }).then((x) => x.json()).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) { dialog('上传失败', `<span class="err">${name}：${r.error}</span>`); continue; }
    await sessionsApi({ action: 'attach', id: S.agentSid, file: r.file });
    S.agentFiles.push(r.file);
  }
  const box = document.getElementById('agentFilesRow');
  if (box) renderAgentFiles(box);
}

function bindAgentFiles(composer, ta) {
  ta.onpaste = (e) => {
    const fs = e.clipboardData ? [...e.clipboardData.files] : [];
    if (!fs.length) return;
    e.preventDefault();
    uploadAgentFiles(fs);
  };
  composer.ondragover = (e) => { e.preventDefault(); composer.classList.add('drop'); };
  composer.ondragleave = () => composer.classList.remove('drop');
  composer.ondrop = (e) => {
    e.preventDefault();
    composer.classList.remove('drop');
    uploadAgentFiles(e.dataTransfer.files);
  };
}

async function dirDialog(startPath, pickDir) {
  const d = document.getElementById('dialog');
  document.getElementById('dialogTitle').textContent = '浏览本机目录（只列名字，不读内容）';
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const bar = el('div', 'dir-bar');
  const inp = el('input', 'ct-input');
  inp.value = startPath || 'C:\\';
  inp.placeholder = '例如 C:\\ 或 D:\\QQ数据';
  const go = el('button', 'ct-btn', '跳转');
  bar.append(inp, go);
  if (pickDir) {
    const set = el('button', 'ct-btn ct-btn-primary', '设为本会话工作目录');
    set.onclick = async () => {
      const path = inp.value.trim();
      if (!path) return;
      d.close();
      if (!await requestAgentApproval(`把「${path}」设为本会话工作目录，模型将能看到该目录顶层的文件名和大小。`)) return;
      const sid = S.agentSid || (await sessionsApi({ action: 'new' })).id;
      const r = await sessionsApi({ action: 'setdir', id: sid, workdir: path });
      if (!r.ok) { dialog('设置失败', `<span class="err">${r.error}</span>`); return; }
      S.agentSid = sid;
      S.agentWorkdir = path;
      const box = document.getElementById('agentFilesRow');
      if (box) renderAgentFiles(box);
      d.close();
    };
    bar.append(set);
  }
  const list = el('div', 'dir-list ct-scroll');
  body.append(bar, list);
  d.showModal();

  async function load(p) {
    list.innerHTML = '';
    const r = await jget('/api/dir?path=' + encodeURIComponent(p || inp.value.trim()));
    if (!r.ok) { list.append(el('div', 'ct-hint err', r.error)); return; }
    inp.value = r.path;
    if (r.parent) {
      const up = el('button', 'ct-btn', '↑ 上一级');
      up.onclick = () => load(r.parent);
      list.append(up);
    }
    for (const it of r.items) {
      const row = el('div', 'dir-item');
      row.append(el('span', 'nm', (it.dir ? '📁 ' : '📄 ') + it.name));
      if (it.dir) {
        const b = el('button', 'ct-btn', '进入');
        b.onclick = () => load(r.path + '\\' + it.name);
        row.append(b);
      } else {
        row.append(el('span', 'sz', (it.bytes / 1024).toFixed(0) + 'KB'));
        const b = el('button', 'ct-btn', '引入');
        b.onclick = async () => {
          const file = { name: it.name, path: r.path + '\\' + it.name, kind: guessKind(it.name), bytes: it.bytes };
          d.close();
          if (!await requestAgentApproval(`从「${r.path}」引入文件「${it.name}」到当前会话${isHighRiskAgentFile(file) ? '（敏感类型或大文件）' : ''}。`, isHighRiskAgentFile(file))) return;
          const sid = S.agentSid || (await sessionsApi({ action: 'new' })).id;
          S.agentSid = sid;
          const res = await sessionsApi({
            action: 'attach', id: sid,
            file,
          });
          if (!res.ok) { dialog('引入失败', `<span class="err">${res.error}</span>`); return; }
          S.agentFiles = (res.session.files || []).slice();
          const box = document.getElementById('agentFilesRow');
          if (box) renderAgentFiles(box);
          b.textContent = '已引入';
        };
        row.append(b);
      }
      list.append(row);
    }
  }
  go.onclick = () => load();
  load(startPath || undefined);
}

async function cacheDirDialog(target) {
  const d = document.getElementById('dialog');
  document.getElementById('dialogTitle').textContent = '选择缓存根目录（只列目录，不读文件）';
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  const bar = el('div', 'dir-bar');
  const inp = el('input', 'ct-input');
  inp.value = target.value || 'E:\\';
  const go = el('button', 'ct-btn', '跳转');
  const choose = el('button', 'ct-btn ct-btn-primary', '选择此文件夹');
  choose.onclick = () => {
    target.value = inp.value.trim();
    d.close();
  };
  bar.append(inp, go, choose);
  const list = el('div', 'dir-list ct-scroll');
  body.append(bar, list);
  d.showModal();

  async function load(path) {
    list.innerHTML = '';
    const r = await jget('/api/dir?path=' + encodeURIComponent(path || inp.value.trim()));
    if (!r.ok) { list.append(el('div', 'ct-hint err', r.error)); return; }
    inp.value = r.path;
    if (r.parent) {
      const up = el('button', 'ct-btn', '↑ 上一级');
      up.onclick = () => load(r.parent);
      list.append(up);
    }
    for (const item of r.items.filter(x => x.dir)) {
      const row = el('div', 'dir-item');
      row.append(el('span', 'nm', item.name));
      const enter = el('button', 'ct-btn', '进入');
      enter.onclick = () => load(r.path + '\\' + item.name);
      row.append(enter);
      list.append(row);
    }
    if (!r.items.some(x => x.dir)) list.append(el('div', 'ct-hint', '这个文件夹没有子目录，可以直接点“选择此文件夹”。'));
  }
  go.onclick = () => load();
  load(inp.value);
}

/* ===== MCP & Skills ===== */
async function viewMcp() {
  TB.innerHTML = '';
  V.innerHTML = '';
  const c1 = card('MCP 工具（只读）');
  c1.append(el('div', 'ct-hint', '桌面版不监听任何端口，没有可供外部客户端接入的 MCP 地址；下面这些工具供内置 CT-Agent 调用，只读监控库，不会写。'));
  const tools = el('div');
  tools.append(el('div', 'ct-hint', '工具列表加载中…'));
  c1.append(tools);
  V.append(c1);

  const c2 = card('Skills（一键丢给 CT-Agent 跑）');
  c2.append(el('div', 'ct-hint', '技能=一段写好的提问，点运行会跳到 CT-Agent 并自动发送。'));
  const skillsBox = el('div');
  c2.append(skillsBox);
  V.append(c2);

  try {
    const r = await fetch('/mcp', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' }),
    }).then(x => x.json());
    tools.innerHTML = '';
    for (const t of (r.result && r.result.tools) || []) {
      const row = el('div', 'mcp-tool');
      row.append(el('code', null, t.name), el('span', null, t.description));
      tools.append(row);
    }
    if (!tools.childElementCount) tools.append(el('div', 'ct-hint', '没有工具'));
  } catch (e) {
    tools.innerHTML = '';
    tools.append(el('div', 'ct-hint err', '工具列表读取失败：' + e));
  }
  for (const s of await jget('/api/skills')) {
    const row = el('div', 'skill-card');
    const meta = el('div', 'meta');
    meta.append(el('b', null, s.name), el('p', null, s.desc));
    const run = el('button', 'ct-btn', '运行');
    run.onclick = () => { S.agentPrefill = s.prompt; go('agent'); };
    row.append(meta, run);
    skillsBox.append(row);
  }
}

/* ===== 本机 API ===== */
const API_DOCS = [
  ['GET', '/api/status', '监控状态：最后轮询、落后秒数、今日精品、待打分、模型地址与密钥是否在'],
  ['GET', '/api/config', '当前监控配置全文'],
  ['GET', '/api/groups', '全部群列表（含未读精品、最后消息时间）'],
  ['GET', '/api/groups_all', '全部群 + 近 90 天消息量'],
  ['GET', '/api/hits?group=0&days=7&min=75&q=&offset=0', '精品命中列表（群/天数/最低分/关键词/分页）'],
  ['GET', '/api/new_hits?after=0&min=85', '比 after（hit rowid）更新的精品，轻量轮询用'],
  ['GET', '/api/stream?group=123456789&days=7&onlyHits=0&offset=0', '某个群的完整消息流（参数是 group，不是 code）'],
  ['GET', '/api/context?code=123456789&ts=0', '某条消息前后约 20 分钟的上下文'],
  ['GET', '/api/feedback_stats', '收藏 / 未读 / 有用 / 误报计数'],
  ['GET', '/api/group_rules', '各监控群的单群覆盖与生效参数'],
  ['GET', '/api/logs', '最近 60 轮运行日志'],
  ['GET', '/api/funnel', '漏斗统计与最近 24 小时逐小时精品数'],
  ['GET', '/api/report?kind=digest&hours=24', '报表：digest 摘要 / similar 相似聚类 / health 一键诊断'],
  ['GET', '/api/media?days=30&limit=120', '图片墙索引（按时间去重后的图片清单）'],
  ['GET', '/api/voice_stats', '语音转写统计'],
  ['GET', '/api/providers', '模型供应商配置（密钥已脱敏）'],
  ['GET', '/api/comfy', 'ComfyUI 出图服务器、工作流与最近任务'],
  ['GET', '/api/skills', '技能清单'],
  ['GET', '/api/plugins', '已装插件清单'],
  ['GET', '/api/dir?path=', '列本机目录（留空=用户主目录，只读不写）'],
  ['GET', '/api/disk', '可清理的中间件清单（加密库副本、快照目录）'],
  ['GET', '/api/cache', '缓存根目录、各类缓存实际路径与磁盘用量'],
];

async function viewApi() {
  TB.innerHTML = '';
  V.innerHTML = '';
  const c = card('本机 API（进程内路由）');
  c.append(el('div', 'ct-hint',
    `基地址 ${APP_ORIGIN}，由桌面壳在进程内直接交给 src/panel.py 的路由处理，不监听任何端口、无鉴权、不对外暴露。`
    + 'POST：/api/agent（SSE 流式对话）、/api/config（保存配置）、/api/msg_state（收藏/已读/反馈）、/api/read、'
    + '/api/upload、/api/export、/api/backup、/api/comfy/{ping,node,check,send,status,del}、/api/media/resolve、/mcp（MCP JSON-RPC）等，详见 src/panel.py。'));
  const wrap = el('div', 'ct-table-wrap');
  const t = el('table', 'ct-table api-table');
  t.innerHTML = '<thead><tr><th>方法</th><th>路径</th><th>说明</th><th></th></tr></thead>';
  const tb = el('tbody');
  for (const [m, p, d] of API_DOCS) {
    const tr = el('tr');
    tr.append(el('td', null, m), el('td', null, p), el('td', null, d));
    const td = el('td');
    const btn = el('button', 'ct-btn', '试一下');
    const pre = el('pre', 'ct-code api-pre');
    pre.style.display = 'none';
    const tr2 = el('tr');
    tr2.style.display = 'none';
    const td2 = el('td');
    td2.colSpan = 4;
    td2.append(pre);
    tr2.append(td2);
    btn.onclick = async () => {
      const open = pre.style.display !== 'none';
      pre.style.display = open ? 'none' : '';
      tr2.style.display = open ? 'none' : '';
      btn.textContent = open ? '试一下' : '收起';
      if (open) return;
      pre.textContent = '加载中…';
      try {
        pre.textContent = JSON.stringify(await jget(p), null, 1).slice(0, 20000);
      } catch (e) {
        pre.textContent = '失败：' + e;
      }
    };
    td.append(btn);
    tr.append(td);
    tb.append(tr, tr2);
  }
  t.append(tb);
  wrap.append(t);
  c.append(wrap);
  V.append(c);
}

/* ===== 图片墙 ===== */
function highlightOcr(text, kw) {
  const box = el('div', 'ocr-text');
  const s = String(text || '').slice(0, 600);
  if (!kw) { box.textContent = s; return box; }
  const low = s.toLowerCase();
  const k = kw.toLowerCase();
  let pos = 0;
  while (pos < s.length) {
    const idx = low.indexOf(k, pos);
    if (idx < 0) { box.append(document.createTextNode(s.slice(pos))); break; }
    if (idx > pos) box.append(document.createTextNode(s.slice(pos, idx)));
    box.append(el('mark', null, s.slice(idx, idx + kw.length)));
    pos = idx + kw.length;
  }
  return box;
}

async function viewMedia() {
  TB.innerHTML = '';
  V.innerHTML = '';
  const daysVal = S.mediaDays || 30;
  const bar = el('div', null);
  bar.style.cssText = 'display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px';
  const days = el('select', 'ct-select');
  days.style.width = '120px';
  for (const [v, t] of [[7, '近7天'], [30, '近30天'], [90, '近90天'], [9999, '全部']]) days.append(opt(v, t));
  days.value = daysVal;
  days.onchange = () => { S.mediaDays = +days.value; viewMedia(); };
  const scan = el('button', 'ct-btn', '怎么生成索引');
  scan.onclick = () => dialog('图片索引怎么生成',
    '跑一次：<code>.venv\\Scripts\\python.exe src\\scan_media.py [天数]</code><br>'
    + '它读 QQ 原图目录（只读），按内容 sha256 去重入库，同卷用<b>硬链接</b>存进当前缓存目录，'
    + '重复图片（转发/跨月重存）只占一份空间。缓存目录可在「设置 → 缓存位置」修改。消息图片关联由 <code>src\\msg_media.py backfill</code> 建立。');
  bar.append(label('时间', days), scan);
  V.append(bar);

  const ocrBar = el('div', 'ocr-bar');
  const ocrInput = el('input', 'ct-input');
  ocrInput.value = S.mediaOcrQ || '';
  ocrInput.placeholder = '搜图里识别出的文字（如：报价、配置、报名）';
  ocrInput.style.width = '280px';
  const ocrSearch = el('button', 'ct-btn ct-btn-primary', '搜图片文字');
  const ocrScan = el('button', 'ct-btn', '识别新图文字');
  const ocrRetry = el('button', 'ct-btn', '重试失败');
  ocrRetry.hidden = true;
  ocrBar.append(ocrInput, ocrSearch, ocrScan, ocrRetry);
  V.append(ocrBar);
  const ocrInfo = el('div', 'ocr-info');
  const ocrHits = el('div', 'ocr-results');
  V.append(ocrInfo, ocrHits);

  const renderOcrInfo = (info) => {
    ocrInfo.innerHTML = '';
    const st = info || {};
    const line = el('div', 'ocr-stats');
    line.append(el('b', null, '图片文字识别'),
      el('span', null, `已识别 ${st.done ?? 0} / ${st.total ?? 0}（有文字 ${st.with_text ?? 0}，失败 ${st.failed ?? 0}，待识别 ${st.pending ?? 0}）`),
      el('span', 'ct-hint', 'OCR 服务：' + (st.url || 'http://127.0.0.1:1224') + '（默认本机 Umi-OCR，不联网）'));
    ocrInfo.append(line);
    ocrRetry.hidden = !(st.failed > 0);
    ocrHits.innerHTML = '';
    if (!S.mediaOcrQ) return;
    const items = st.items || [];
    ocrHits.append(el('div', 'ct-hint', `「${S.mediaOcrQ}」命中 ${items.length} 张图片（最多显示 60 张）`));
    if (!items.length) {
      ocrHits.append(el('div', 'ct-empty', (st.done ? '没有匹配的图片文字。' : '还没有识别过图片文字。')
        + '可以先点「识别新图文字」把已缓存图片识别一遍，默认只在本机 Umi-OCR 运行。'));
      return;
    }
    const grid = el('div', 'ocr-grid');
    for (const it of items) {
      const card = el('div', 'ocr-card');
      const img = el('img');
      img.loading = 'lazy'; img.decoding = 'async';
      img.src = '/api/media/' + it.hash + '?thumb=1';
      img.title = '点击放大';
      img.onclick = () => previewImage(it.hash, '', `图片文字命中 · ${it.name || ''} ${it.who || ''}`.trim());
      const body = el('div', 'ocr-card-body');
      const meta = el('div', 'ocr-meta');
      meta.append(el('b', null, it.name || `群 ${it.code || ''}`), el('span', null, it.who || '(未知)'),
        el('span', null, fmtTime(it.ts || it.mtime || 0, true)));
      body.append(meta, highlightOcr(it.text || '', S.mediaOcrQ));
      card.append(img, body);
      grid.append(card);
    }
    ocrHits.append(grid);
  };

  const refreshOcr = async () => {
    try {
      const q = S.mediaOcrQ ? '&q=' + encodeURIComponent(S.mediaOcrQ) : '';
      const info = await jget('/api/ocr?days=' + daysVal + q);
      if (S.view !== 'media') return;
      S.ocrResult = info;
      renderOcrInfo(info);
    } catch (e) {
      if (S.view !== 'media') return;
      ocrInfo.textContent = 'OCR 状态读取失败：' + (e.message || e);
    }
  };
  ocrSearch.onclick = () => { S.mediaOcrQ = ocrInput.value.trim(); viewMedia(); };
  ocrInput.onkeydown = (e) => { if (e.key === 'Enter') { S.mediaOcrQ = ocrInput.value.trim(); viewMedia(); } };
  ocrScan.onclick = async () => {
    ocrScan.disabled = true; ocrRetry.disabled = true; ocrSearch.disabled = true;
    let total = 0, textCount = 0, failed = 0;
    try {
      for (let guard = 0; guard < 100; guard++) {
        if (S.view !== 'media') return;
        ocrScan.textContent = `识别中… 已处理 ${total}`;
        const r = await jpost('/api/ocr/scan', {
          limit: 10, days: daysVal === 9999 ? 0 : daysVal,
        }, 120000);
        total += r.processed || 0; textCount += r.with_text || 0; failed += r.failed || 0;
        ocrScan.textContent = `识别中… 已处理 ${total}，剩 ${r.remaining ?? 0}`;
        if (!r.remaining || !r.processed) {
          if (r.errors && r.errors.length) showToast('部分图片识别失败：' + r.errors[0]);
          break;
        }
      }
      showToast(`文字识别完成：处理 ${total} 张，有文字 ${textCount} 张，失败 ${failed} 张`);
    } catch (e) {
      dialogNode('文字识别失败', [el('div', 'err', e.message || String(e))]);
    } finally {
      ocrScan.disabled = false; ocrRetry.disabled = false; ocrSearch.disabled = false;
      ocrScan.textContent = '识别新图文字';
    }
    if (S.view === 'media') viewMedia();
  };
  ocrRetry.onclick = async () => {
    ocrScan.disabled = true; ocrRetry.disabled = true; ocrSearch.disabled = true;
    try {
      const r = await jpost('/api/ocr/scan', {
        limit: 30, force: true, days: daysVal === 9999 ? 0 : daysVal,
      }, 120000);
      dialogNode('重试失败图片', [el('div', null,
        `本轮处理 ${r.processed || 0} 张：有文字 ${r.with_text || 0}，无文字 ${r.empty || 0}，仍失败 ${r.failed || 0}，剩余待识别 ${r.remaining ?? 0}。`
        + ((r.errors && r.errors.length) ? '\n' + r.errors.join('\n') : ''))]);
    } catch (e) {
      dialogNode('重试失败', [el('div', 'err', e.message || String(e))]);
    } finally {
      ocrScan.disabled = false; ocrRetry.disabled = false; ocrSearch.disabled = false;
    }
    if (S.view === 'media') viewMedia();
  };

  await refreshOcr();
  const f = await jget('/api/media?days=' + daysVal + '&limit=120');
  if (S.view !== 'media') return;
  V.append(el('div', 'ct-hint',
    `唯一 ${f.unique} 张 / 原始文件 ${f.files} 份 / 合计 ${humanBytes(f.bytes)}；`
    + `缩略图缓存 ${humanBytes(f.thumb_bytes)} / ${humanBytes(f.thumb_limit)}，超出自动淘汰最旧项。`
    + `图片目录：${f.media_dir}；缩略图目录：${f.thumb_dir}。`
    + '语音只读本机 AMR，转写文本按 SHA-256 缓存；视频不复制，仅显示元数据卡片。'));
  if (!f.items.length) {
    V.append(el('div', 'ct-empty', '这个时间段还没有索引。先跑一次 src\\scan_media.py，再点刷新。'));
    return;
  }
  const grid = el('div', 'media-grid');
  const moreBox = el('div', 'more');
  let shown = 0;
  const addImages = (count) => {
    const end = Math.min(f.items.length, shown + count);
    const frag = document.createDocumentFragment();
    for (; shown < end; shown++) {
      const it = f.items[shown];
      const img = el('img');
      img.loading = 'lazy';
      img.decoding = 'async';
      img.width = 240;
      img.height = 150;
      img.src = '/api/media/' + it.hash + '?thumb=1';
      img.title = `${(it.bytes / 1024).toFixed(0)} KB · 出现 ${it.copies} 次 · ${fmtTime(it.mtime, true)}`;
      img.onclick = () => previewImage(it.hash, it.name,
        `图片预览 · 出现 ${it.copies} 次 · ${(it.bytes / 1024).toFixed(0)} KB`);
      frag.append(img);
    }
    grid.append(frag);
  };
  // 增量追加：点「加载更多」只渲染新 8 张，已有图片不重建、不闪烁
  const drawMore = () => {
    addImages(8);
    moreBox.innerHTML = '';
    if (shown < f.items.length) {
      const more = el('button', 'ct-btn', `加载更多（还有 ${f.items.length - shown} 张）`);
      more.onclick = drawMore;
      moreBox.append(more);
    } else if (f.items.length > 8) {
      moreBox.append(el('span', 'ct-hint', `已显示全部 ${f.items.length} 张`));
    }
  };
  drawMore();
  V.append(grid, moreBox);
}

/* ===== 打分工作台 ===== */
function downloadText(name, text, mime) {
  const blob = new Blob([text], { type: mime || 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = el('a');
  a.href = url; a.download = name;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

async function wbRequeue(payload) {
  const r = await jpost('/api/score/requeue', payload);
  S.wbSel.clear();
  showToast(`已重排 ${r.requeued} 条，待后台重新打分`);
  await viewWorkbench();
}

async function viewWorkbench() {
  TB.innerHTML = '';
  const refresh = el('button', 'ct-btn', '刷新');
  refresh.onclick = () => viewWorkbench();
  const retryAll = el('button', 'ct-btn', '重试全部失败');
  retryAll.onclick = async () => {
    if (!confirm('把全部判分失败的候选重置为待打分？后台监控进程会在后续轮次重新调用模型。')) return;
    retryAll.disabled = true;
    try { await wbRequeue({ all: true }); }
    catch (e) { retryAll.disabled = false; dialogNode('重试失败', [el('div', 'err', e.message || String(e))]); }
  };
  TB.append(refresh, retryAll, el('span', 'ct-hint', '重评只重置候选状态，由后台监控进程在后续轮次重新调用模型；提示词改动同样在下一轮生效'));
  let data;
  try {
    data = await jget(`/api/workbench?status=${encodeURIComponent(S.wbStatus)}&limit=50&offset=${S.wbOffset || 0}`);
  } catch (e) {
    V.innerHTML = '';
    V.append(el('div', 'ct-empty err', '加载失败：' + (e.message || e)));
    return;
  }
  if (S.view !== 'workbench') return;
  S.wbData = data;
  V.innerHTML = '';
  const counts = data.counts || {};
  const tabs = el('div', 'wb-tabs');
  for (const [k, title] of [['failed', '判分失败'], ['pending', '待打分'], ['done', '已完成']]) {
    const b = el('button', 'wb-tab' + (S.wbStatus === k ? ' active' : ''), `${title} ${counts[k] ?? 0}`);
    b.type = 'button';
    b.onclick = () => { if (S.wbStatus !== k) { S.wbStatus = k; S.wbOffset = 0; S.wbSel.clear(); viewWorkbench(); } };
    tabs.append(b);
  }
  tabs.append(el('span', 'ct-hint', `精品总数 ${counts.hits ?? 0} · 打分模型 ${data.model?.name || '—'} @ ${data.model?.base || '—'}`));
  V.append(tabs);

  const pCard = card('判定提示词');
  pCard.append(el('div', 'ct-hint', '留空使用内置默认提示词；自定义提示词必须包含 {、score、why 三个占位符。保存后监控下一轮生效。'));
  const ta = el('textarea', 'ct-textarea wb-prompt');
  ta.rows = 8;
  ta.value = data.prompt || '';
  ta.placeholder = '留空使用内置默认判定提示词。\n默认提示词开头：\n' + String(data.default_prompt || '').slice(0, 260);
  const pActs = el('div', 'wb-actions');
  const saveP = el('button', 'ct-btn ct-btn-primary', '保存提示词');
  saveP.onclick = async () => {
    saveP.disabled = true;
    try {
      const r = await jpost('/api/config', { score_prompt: ta.value.trim() });
      S.cfg = r.cfg;
      data.prompt = r.cfg.score_prompt || '';
      showToast(ta.value.trim() ? '自定义判定提示词已保存' : '已恢复使用内置默认提示词');
    } catch (e) {
      dialogNode('保存失败', [el('div', 'err', e.message || String(e))]);
    } finally { saveP.disabled = false; }
  };
  const resetP = el('button', 'ct-btn', '填入默认');
  resetP.onclick = () => { ta.value = data.default_prompt || ''; showToast('已填入默认提示词，点保存提示词生效'); };
  const clearP = el('button', 'ct-btn', '清空');
  clearP.onclick = () => { ta.value = ''; };
  const prevBtn = el('button', 'ct-btn', '预览调整效果');
  const out = el('div', 'wb-preview');
  prevBtn.onclick = async () => {
    prevBtn.disabled = true; prevBtn.textContent = '模型判定中…';
    out.innerHTML = '';
    out.append(el('div', 'ct-hint', '正在调用模型预览当前列表前几条（可能要几十秒）…'));
    try {
      const r = await jpost('/api/score/preview', { prompt: ta.value.trim(), status: S.wbStatus, limit: 5 }, 150000);
      out.innerHTML = '';
      out.append(el('div', 'ct-hint', `预览 ${r.items.length} 条 · 提示词：${r.prompt_used ? '自定义' : '内置默认'}`));
      for (const it of r.items) {
        const row = el('div', 'wb-preview-row');
        const head = el('div', 'wb-preview-head');
        head.append(el('b', null, `${it.name} · ${it.who || '未知'} · ${it.old_score == null ? '旧：未打分' : '旧：' + it.old_score + ' 分'} → ${it.missing ? '新：漏答' : '新：' + it.new_score + ' 分'}`));
        const badge = el('span', 'wb-badge ' + (it.new_hit ? 'hit' : 'miss'),
          it.new_hit ? '会进精品' : (it.old_hit ? '将掉出精品' : '不进精品'));
        head.append(badge);
        row.append(head);
        row.append(el('div', 'wb-preview-text', (it.text || '').slice(0, 160)));
        row.append(el('div', 'ct-hint', `旧理由：${it.old_why || '—'}`));
        row.append(el('div', 'ct-hint', `新理由：${it.missing ? '模型漏答了这条消息' : (it.new_why || '—')}`));
        out.append(row);
      }
    } catch (e) {
      out.innerHTML = '';
      out.append(el('div', 'err', '预览失败：' + (e.message || e)));
    } finally { prevBtn.disabled = false; prevBtn.textContent = '预览调整效果'; }
  };
  pActs.append(saveP, resetP, clearP, prevBtn);
  pCard.append(ta, pActs, out);
  V.append(pCard);

  const labelMap = { failed: '判分失败', pending: '待打分', done: '已完成' };
  const rCard = card(`候选列表 · ${labelMap[S.wbStatus] || S.wbStatus}`);
  const rows = data.rows || [];
  const selCount = el('span', 'ct-hint', `已选 ${S.wbSel.size} 条`);
  const requeueSel = el('button', 'ct-btn', '重评选中');
  requeueSel.disabled = !S.wbSel.size;
  requeueSel.onclick = async () => {
    if (!S.wbSel.size) return;
    requeueSel.disabled = true;
    try { await wbRequeue({ rowids: [...S.wbSel] }); }
    catch (e) { requeueSel.disabled = false; dialogNode('重评失败', [el('div', 'err', e.message || String(e))]); }
  };
  const headRow = el('div', 'wb-list-head');
  headRow.append(el('span', 'ct-hint', `共 ${counts[S.wbStatus] ?? rows.length} 条，当前显示 ${rows.length} 条`), selCount, requeueSel);
  rCard.append(headRow);
  if (!rows.length) {
    rCard.append(el('div', 'ct-hint', S.wbStatus === 'failed' ? '没有判分失败的候选。'
      : (S.wbStatus === 'pending' ? '当前没有等待打分的候选。' : '还没有已完成的候选。')));
  }
  for (const row of rows) {
    const rid = String(row.rowid);
    const line = el('div', 'wb-row');
    const cb = el('input');
    cb.type = 'checkbox'; cb.checked = S.wbSel.has(rid); cb.title = '勾选后可批量重评';
    cb.onchange = () => {
      if (cb.checked) S.wbSel.add(rid); else S.wbSel.delete(rid);
      selCount.textContent = `已选 ${S.wbSel.size} 条`;
      requeueSel.disabled = !S.wbSel.size;
    };
    const main = el('div', 'wb-main');
    const meta = el('div', 'wb-meta');
    meta.append(el('b', null, row.name || `群 ${row.code}`), el('span', null, row.who || '(未知)'),
      el('span', null, fmtTime(row.ts, true)));
    if (row.score) meta.append(el('span', 'wb-score', `${row.score} 分`));
    if (row.tries) meta.append(el('span', null, `尝试 ${row.tries} 次`));
    if (row.err) meta.append(el('span', 'wb-err', row.err));
    main.append(meta, el('div', 'wb-text', (row.text || '').slice(0, 300)));
    if (row.why) main.append(el('div', 'ct-hint', '理由：' + row.why));
    const btn = el('button', 'ct-btn', '重评');
    btn.type = 'button';
    btn.title = '重置为待打分，由后台重新调用模型';
    btn.onclick = async () => {
      btn.disabled = true;
      try { await wbRequeue({ rowids: [rid] }); }
      catch (e) { btn.disabled = false; dialogNode('重评失败', [el('div', 'err', e.message || String(e))]); }
    };
    line.append(cb, main, btn);
    rCard.append(line);
  }
  const total = counts[S.wbStatus] ?? 0;
  const offset = S.wbOffset || 0;
  if (total > 50) {
    const pager = el('div', 'wb-pager');
    const prev = el('button', 'ct-btn', '上一页'); prev.disabled = offset <= 0;
    prev.onclick = () => { S.wbOffset = Math.max(0, offset - 50); viewWorkbench(); };
    const next = el('button', 'ct-btn', '下一页'); next.disabled = offset + rows.length >= total;
    next.onclick = () => { S.wbOffset = offset + 50; viewWorkbench(); };
    pager.append(prev, el('span', 'ct-hint', `第 ${offset + 1}–${offset + rows.length} 条 / 共 ${total} 条`), next);
    rCard.append(pager);
  }
  V.append(rCard);
}

/* ===== 专题订阅与日报 ===== */
function topicKeywords(t) {
  if (Array.isArray(t.keywords)) return t.keywords.map(x => String(x).trim()).filter(Boolean);
  return String(t.keywords || '').split(/[,，;；\n]+/).map(x => x.trim()).filter(Boolean);
}

function topicSummary(t) {
  const kw = topicKeywords(t);
  const groups = (t.groups || []).map(Number).filter(Boolean);
  const names = groups.map(code => {
    const g = (S.groups || []).find(x => x.code === code) || (S.groupsAll || []).find(x => x.code === code);
    return g && g.name ? g.name : String(code);
  });
  const parts = [kw.length ? '关键词：' + kw.join('、') : '不限关键词'];
  parts.push(names.length ? '群：' + names.slice(0, 4).join('、') + (names.length > 4 ? ` 等 ${names.length} 个` : '') : '全部监控群');
  parts.push('最低分 ' + (Number(t.min_score) || 0));
  parts.push(`近 ${Number(t.days) || 7} 天`);
  return parts.join(' · ');
}

async function runDigestDialog(btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await jpost('/api/digest/run', {});
    const box = el('div');
    box.append(el('div', null, '已生成到：' + r.dir));
    const ul = el('ul');
    ul.style.cssText = 'margin:8px 0 0;padding-left:18px';
    for (const f of r.files || []) ul.append(el('li', null, f));
    box.append(ul);
    dialogNode('今日日报已生成', [box]);
  } catch (e) {
    dialogNode('生成失败', [el('div', 'err', e.message || String(e))]);
  } finally { if (btn) btn.disabled = false; }
}

async function viewTopics() {
  TB.innerHTML = '';
  if (S.topicOpen) {
    const back = el('button', 'ct-btn', '← 返回专题列表');
    back.onclick = () => { S.topicOpen = ''; S.topicHours = 0; S.view = 'topics'; viewTopics(); };
    const refresh = el('button', 'ct-btn', '刷新');
    refresh.onclick = () => viewTopics();
    const daily = el('button', 'ct-btn', '生成今日日报文件');
    daily.onclick = () => runDigestDialog(daily);
    TB.append(back, refresh, daily, el('span', 'ct-hint', '专题摘要实时计算；「看上下文」可展开引用对应的原始消息'));
    let data;
    try {
      data = await jget('/api/topic?name=' + encodeURIComponent(S.topicOpen)
        + (S.topicHours > 0 ? '&hours=' + S.topicHours : ''));
    } catch (e) {
      if (S.view !== 'topics') return;
      V.innerHTML = '';
      V.append(el('div', 'ct-empty err', '加载专题失败：' + (e.message || e)));
      return;
    }
    if (S.view !== 'topics') return;
    V.innerHTML = '';
    const t = data.topic || {};
    const headCard = card('专题 · ' + (t.name || S.topicOpen));
    headCard.append(el('div', 'ct-hint', topicSummary(t)));
    const acts = el('div', 'wb-actions');
    const hoursSel = el('select', 'ct-select');
    hoursSel.style.width = '150px';
    for (const [v, txt] of [[0, `按专题设置（${t.days || 7}天）`], [24, '只看近24小时'], [168, '只看近7天'], [720, '只看近30天']]) hoursSel.append(opt(v, txt));
    hoursSel.value = S.topicHours || 0;
    hoursSel.onchange = () => { S.topicHours = +hoursSel.value; viewTopics(); };
    const dlBtn = el('button', 'ct-btn', '下载 Markdown');
    dlBtn.onclick = () => downloadText(`专题-${t.name || '摘要'}.md`, data.markdown || '', 'text/markdown;charset=utf-8');
    acts.append(hoursSel, dlBtn);
    headCard.append(acts);
    V.append(headCard);
    const mdCard = card('专题摘要');
    const md = el('div', 'agent-bubble md topic-md');
    md.append(renderMarkdown(data.markdown || ''));
    mdCard.append(md);
    V.append(mdCard);
    const msgCard = card(`引用消息（${data.count || 0} 条，点击「看上下文」回到原消息）`);
    if (!(data.rows || []).length) msgCard.append(el('div', 'ct-hint', '这个条件下没有命中消息。'));
    for (const row of data.rows || []) msgCard.append(bubble(row, true, true));
    V.append(msgCard);
    observeHitReads();
    return;
  }
  const add = el('button', 'ct-btn ct-btn-primary', '＋ 新建专题');
  add.onclick = () => openTopicDialog(null);
  const daily = el('button', 'ct-btn', '生成今日日报文件');
  daily.onclick = () => runDigestDialog(daily);
  const refresh = el('button', 'ct-btn', '刷新');
  refresh.onclick = () => viewTopics();
  TB.append(add, daily, refresh, el('span', 'ct-hint', '专题保存筛选条件；查看时实时计算摘要与引用消息，不重复存内容'));
  V.innerHTML = '';
  const topics = Array.isArray(S.cfg?.topics) ? S.cfg.topics : [];
  if (!topics.length) {
    V.append(el('div', 'ct-empty', '还没有专题。点「＋ 新建专题」保存一组关键词 / 群 / 最低分 / 天数，之后可一键看摘要和引用消息。'));
    return;
  }
  const grid = el('div', 'grid2');
  for (const t of topics) {
    const c = card(t.name || '未命名专题');
    c.append(el('div', 'ct-hint', topicSummary(t)));
    const row = el('div', 'topic-actions');
    const view = el('button', 'ct-btn ct-btn-primary', '查看摘要');
    view.onclick = () => { S.topicOpen = t.name; S.topicHours = 0; viewTopics(); };
    const edit = el('button', 'ct-btn', '编辑');
    edit.onclick = () => openTopicDialog(t);
    const del = el('button', 'ct-btn', '删除');
    del.onclick = async () => {
      if (!confirm(`删除专题「${t.name}」？`)) return;
      del.disabled = true;
      try {
        const next = (S.cfg.topics || []).filter(x => x.name !== t.name);
        const r = await jpost('/api/config', { topics: next });
        S.cfg = r.cfg;
        showToast('专题已删除');
        viewTopics();
      } catch (e) { del.disabled = false; dialogNode('删除失败', [el('div', 'err', e.message || String(e))]); }
    };
    row.append(view, edit, del);
    c.append(row);
    grid.append(c);
  }
  V.append(grid);
}

async function openTopicDialog(existing) {
  if (!S.groupsAllReady) { try { await ensureGroupsAll(); } catch (_) {} }
  const sourceGroups = S.groupsAllReady ? S.groupsAll : (S.groups || []);
  const old = existing || { name: '', keywords: '', groups: [], min_score: 0, days: 7 };
  const wrap = el('div', 'topic-form');
  const mk = (labelText, node, hint) => {
    const w = el('div', 'field');
    w.append(el('span', 'ct-label', labelText), node);
    if (hint) w.append(el('span', 'ct-hint', hint));
    return w;
  };
  const fName = el('input', 'ct-input');
  fName.value = old.name || ''; fName.placeholder = '例如：AI 工具、API 优惠、独立开发'; fName.maxLength = 40;
  const fKw = el('input', 'ct-input');
  fKw.value = topicKeywords(old).join('，'); fKw.placeholder = '多个关键词用逗号分隔，例如：提示词，工作流，部署';
  const fMin = num(old.min_score == null ? 0 : old.min_score, 0, 100, () => {});
  const fDays = num(old.days == null ? 7 : old.days, 1, 30, () => {});
  fMin.style.width = '100px'; fDays.style.width = '100px';
  const groupBox = el('div', 'topic-groups');
  const selected = new Set((old.groups || []).map(Number));
  for (const g of sourceGroups) {
    const lab = el('label', 'ct-checkbox');
    const cb = el('input'); cb.type = 'checkbox'; cb.checked = selected.has(g.code);
    cb.onchange = () => { if (cb.checked) selected.add(g.code); else selected.delete(g.code); };
    lab.append(cb, el('span', null, g.name || `群 ${g.code}`));
    groupBox.append(lab);
  }
  if (!sourceGroups.length) groupBox.append(el('div', 'ct-hint', '还没有群列表数据，可先留空（=全部监控群）。'));
  wrap.append(mk('专题名称', fName), mk('关键词', fKw, '任意一个关键词命中即可，与群/最低分条件同时生效'),
    mk('最低分', fMin, '精品分数低于此值的消息不计入'), mk('最近天数', fDays, '1–30 天'),
    mk('监控群', groupBox, '不勾选 = 全部监控群'));
  const acts = el('div', 'adv-actions');
  const save = el('button', 'ct-btn ct-btn-primary', existing ? '保存修改' : '创建专题');
  save.onclick = async () => {
    const name = fName.value.trim();
    if (!name) { showToast('请填写专题名称'); return; }
    const others = (S.cfg.topics || []).filter(x => !existing || x.name !== existing.name).map(x => x.name);
    if (others.includes(name)) { showToast('已有同名专题'); return; }
    const keywords = fKw.value.split(/[,，;；\n]+/).map(x => x.trim()).filter(Boolean);
    const topic = {
      name, keywords, groups: [...selected].sort((a, b) => a - b),
      min_score: Math.max(0, Math.min(100, +fMin.value || 0)),
      days: Math.max(1, Math.min(30, +fDays.value || 7)),
    };
    if (!keywords.length && !topic.groups.length && !topic.min_score) {
      showToast('至少填写关键词、勾选群或设置最低分之一'); return;
    }
    const next = (S.cfg.topics || []).filter(x => !existing || x.name !== existing.name);
    next.push(topic);
    save.disabled = true;
    try {
      const r = await jpost('/api/config', { topics: next });
      S.cfg = r.cfg;
      document.getElementById('dialog').close();
      showToast('专题已保存');
      if (S.topicOpen && existing && S.topicOpen === existing.name && existing.name !== name) S.topicOpen = '';
      if (S.view === 'topics') viewTopics();
    } catch (e) {
      save.disabled = false;
      dialogNode('保存失败', [el('div', 'err', e.message || String(e))]);
    }
  };
  const cancel = el('button', 'ct-btn', '取消');
  cancel.onclick = () => document.getElementById('dialog').close();
  acts.append(save, cancel);
  wrap.append(acts);
  dialogNode(existing ? '编辑专题' : '新建专题', [wrap]);
}

/* ===== 首次使用向导 ===== */
function openExportHelp() {
  const wrap = el('div', 'setup-help');
  wrap.append(el('div', null, '首次导出明文工作库：'));
  const ol = el('ol');
  ol.style.cssText = 'margin:8px 0;padding-left:20px';
  for (const line of [
    '保持 QQ 已登录；如果还没提取解密密钥，先完成「解密 QQ 数据库」步骤。',
    '双击项目目录里的 export_history.bat，等待全量导出完成。',
    '回到本页面点顶部「重新检测」。',
  ]) ol.append(el('li', null, line));
  wrap.append(ol);
  wrap.append(el('div', 'ct-hint', '导出只读取 QQ 本机数据，不会发送任何网络请求。'));
  dialogNode('首次导出方法', [wrap]);
}

function setupActionButton(step) {
  const labels = {
    'settings:cache': '去设置缓存位置', 'settings:decrypt': '去设置解密', 'export_help': '查看导出方法',
    'view:rules': '去选群', 'settings:ai': '去配置模型', 'settings:qq': '去定位 QQ 目录',
  };
  const action = step.action || '';
  if (!labels[action]) return null;
  const b = el('button', 'ct-btn' + (step.ok ? '' : ' ct-btn-primary'), step.ok ? '查看' : labels[action]);
  b.type = 'button';
  b.onclick = () => {
    if (action === 'settings:cache') { setSection = 'cache'; openSettings(); }
    else if (action === 'settings:decrypt' || action === 'settings:qq') { setSection = 'decrypt'; openSettings(); }
    else if (action === 'settings:ai') { setSection = 'ai'; aiTab = 'score'; openSettings(); }
    else if (action === 'view:rules') { go('rules'); }
    else if (action === 'export_help') { openExportHelp(); }
  };
  return b;
}

async function viewSetup() {
  TB.innerHTML = '';
  const recheck = el('button', 'ct-btn ct-btn-primary', '重新检测');
  recheck.onclick = () => viewSetup();
  TB.append(recheck, el('span', 'ct-hint', '向导只做本机检查，不会修改 QQ 数据'));
  let info;
  try {
    info = await jget('/api/setup?probe=1');
  } catch (e) {
    V.innerHTML = '';
    V.append(el('div', 'ct-empty err', '检测失败：' + (e.message || e)));
    return;
  }
  if (S.view !== 'setup') return;
  V.innerHTML = '';
  const steps = info.steps || [];
  const done = steps.filter(s => s.ok).length;
  const hero = card(info.ok ? '首次使用配置已就绪' : '首次使用向导');
  hero.append(el('div', 'setup-progress', `${done} / ${steps.length} 项已就绪`));
  const bar = el('div', 'setup-bar');
  const fill = el('div', 'setup-bar-fill');
  fill.style.width = (steps.length ? Math.round(done / steps.length * 100) : 0) + '%';
  bar.append(fill);
  hero.append(bar);
  hero.append(el('div', 'ct-hint', `工作目录：${info.work || '—'}${info.key_present ? ' · 解密密钥已就绪' : ' · 尚未取得解密密钥'}`));
  const heroActs = el('div', 'wb-actions');
  const goHits = el('button', 'ct-btn ct-btn-primary', '进入精品消息');
  goHits.onclick = () => go('hits');
  heroActs.append(goHits);
  const dismissBtn = el('button', 'ct-btn');
  const syncDismiss = () => {
    const off = localStorage.getItem('qqsetupdismiss') === '1';
    dismissBtn.textContent = off ? '恢复首次启动自动打开' : '不再自动打开';
    dismissBtn.onclick = () => {
      if (off) {
        localStorage.removeItem('qqsetupdismiss');
        showToast('已恢复自动打开向导');
      } else {
        localStorage.setItem('qqsetupdismiss', '1');
        showToast('以后不再自动打开，可随时在左侧「首次向导」进入');
      }
      syncDismiss();
    };
  };
  syncDismiss();
  heroActs.append(dismissBtn);
  hero.append(heroActs);
  V.append(hero);

  const stepsBox = el('div', 'setup-steps');
  for (const step of steps) {
    const c = el('div', 'setup-step' + (step.ok ? ' ok' : ''));
    const head = el('div', 'setup-step-head');
    head.append(el('span', 'setup-dot', step.ok ? '✓' : '!'), el('b', null, step.title),
      el('span', 'setup-state', step.ok ? '已完成' : '待处理'));
    c.append(head);
    c.append(el('div', 'setup-detail', step.detail || ''));
    const btn = setupActionButton(step);
    if (btn) {
      const acts = el('div', 'wb-actions');
      acts.append(btn);
      c.append(acts);
    }
    stepsBox.append(c);
  }
  V.append(stepsBox);
  V.append(el('div', 'ct-hint', '完成每一步后再点顶部「重新检测」。设置类修改记得在窗口右下角保存。'));
}

/* ===== 插件：manifest + 沙箱 iframe + postMessage 桥 ===== */
S.plugins = [];

function pluginViews() {
  const out = [];
  for (const p of S.plugins) {
    if (!p.enabled) continue;
    for (const v of p.views || []) {
      const vid = v.id || 'index';
      out.push({ pid: p.id, vid, key: `plugin:${p.id}:${vid}`, label: v.label || vid });
    }
  }
  return out;
}

function renderPluginTabs() {
  const nav = document.getElementById('nav');
  for (const old of nav.querySelectorAll('.nav-tab.plugin')) old.remove();
  const anchor = document.getElementById('navRulesTab');
  for (const v of pluginViews()) {
    const a = el('a', 'nav-tab plugin');
    a.href = '#' + v.key;
    a.dataset.view = v.key;
    a.innerHTML = '<span class="nav-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M14 7l3 3M5 21l4-1 11-11a2.1 2.1 0 0 0-3-3L6 17z"/></svg></span>';
    a.append(el('span', 'nav-label', v.label));
    a.onclick = (e) => { e.preventDefault(); go(v.key); };
    nav.insertBefore(a, anchor);
  }
}

async function viewPlugin(key) {
  TB.innerHTML = '';
  V.innerHTML = '';
  const v = pluginViews().find(x => x.key === key);
  if (!v) { V.append(el('div', 'ct-empty', '插件视图不存在或已停用，去「设置-插件」里看看')); return; }
  const f = el('iframe', 'plugin-frame');
  f.src = `/plugin/${v.pid}/index.html?theme=${document.documentElement.dataset.theme}#/${v.vid}`;
  f.setAttribute('sandbox', 'allow-scripts');
  f.setAttribute('title', v.label);
  V.append(f);
}

/* 插件 iframe 是 opaque origin，只能 postMessage 求助宿主；宿主再按 manifest 权限代打 /api/bridge */
addEventListener('message', async (e) => {
  const d = e.data || {};
  if (d.qq !== 1 || !d.method || !e.source) return;
  const frame = [...document.querySelectorAll('.plugin-frame')].find(x => x.contentWindow === e.source);
  if (!frame) return;
  const m = frame.src.match(/\/plugin\/([^/]+)\//);
  let reply;
  try {
    const r = await fetch('/api/bridge', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plugin: m && m[1], method: d.method, params: d.params || {} }),
    }).then(x => x.json());
    reply = { qq: 1, id: d.id, ok: !!r.ok, data: r.data, error: r.error };
  } catch (err) {
    reply = { qq: 1, id: d.id, ok: false, error: String(err) };
  }
  e.source.postMessage(reply, '*');
});

/* ===== 设置弹窗 ===== */
const SET_ICONS = {
  look: '<circle cx="12" cy="12" r="9"/><circle cx="9" cy="10" r="1"/><circle cx="14" cy="9" r="1"/><circle cx="15.5" cy="13" r="1"/>',
  monitor: '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
  fetch: '<path d="M12 3v12M7 10l5 5 5-5M4 20h16"/>',
  notify: '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/>',
  ai: '<path d="M12 3l1.8 4.6L18 9.4l-4.2 1.8L12 16l-1.8-4.8L6 9.4l4.2-1.8z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9z"/>',
  decrypt: '<circle cx="8" cy="14" r="4"/><path d="M11 11l8-8M16 6l3 3M13 9l2 2"/>',
  cache: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 11v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/>',
  disk: '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  plugins: '<path d="M10 4a2 2 0 1 1 4 0v1h3a1 1 0 0 1 1 1v3h-1a2 2 0 1 0 0 4h1v3a1 1 0 0 1-1 1h-3v-1a2 2 0 1 0-4 0v1H7a1 1 0 0 1-1-1v-3H5a2 2 0 1 1 0-4h1V6a1 1 0 0 1 1-1h3z"/>',
  about: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
};
const SET_SECTIONS = [
  ['look', '外观'], ['monitor', '监控与打分'], ['fetch', '图片自动下载'], ['notify', '桌面通知'], ['ai', 'AI 接入'],
  ['decrypt', '数据解密'], ['cache', '缓存位置'], ['disk', '数据管理'], ['plugins', '插件'], ['about', '关于'],
];
let setSection = 'look';
let setCfg = null;

function setRow(key, valueNode) {
  const r = el('div', 'set-row');
  r.append(el('span', 'k', key));
  const v = el('span', 'v');
  if (valueNode instanceof Node) v.append(valueNode); else v.textContent = valueNode;
  r.append(v);
  return r;
}

function setSelect(options, current, onchange) {
  const s = el('select', 'ct-select');
  s.style.width = '150px';
  for (const [v, t] of options) s.append(opt(v, t));
  s.value = current;
  s.onchange = () => onchange(s.value);
  return s;
}

function renderSettingsNav() {
  const nav = document.getElementById('settingsNav');
  nav.innerHTML = '';
  for (const [id, name] of SET_SECTIONS) {
    const b = el('button', id === setSection ? 'active' : '');
    b.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${SET_ICONS[id]}</svg>`;
    b.append(el('span', null, name));
    b.onclick = () => { setSection = id; renderSettingsNav(); renderSettingsSection(); };
    nav.append(b);
  }
}

function markDirty() {
  document.getElementById('settingsSave').disabled = false;
}

async function renderSettingsSection() {
  const box = document.getElementById('settingsContent');
  box.innerHTML = '';
  if (setSection === 'look') {
    const c = card('主题与导航');
    const themeNow = localStorage.getItem('qqtheme') || 'system';
    c.append(setRow('主题模式', setSelect(
      [['light', '浅色'], ['dark', '深色'], ['system', '跟随系统']], themeNow,
      (v) => applyTheme(v))));
    c.append(setRow('侧栏默认', setSelect(
      [['open', '展开'], ['collapsed', '收起']], localStorage.getItem('qqside') || 'open',
      (v) => { localStorage.setItem('qqside', v); setSidebar(v === 'collapsed'); })));
    box.append(c);
    box.append(el('div', 'ct-hint', '这两项即时生效并记住，下次打开照旧。'));
    return;
  }
  if (setSection === 'monitor') {
    if (!setCfg) setCfg = JSON.parse(JSON.stringify(S.cfg || await jget('/api/config')));
    const c = card('核心阈值与节拍');
    for (const [key, name, lo, hi, hint] of [
      ['score_min', '精品过线分', 0, 100, '分越高越少越准'],
      ['poll_seconds', '兜底检查间隔（秒）', 20, 3600, '文件通知失效时才需要'],
      ['batch', '每次模型调用条数', 1, 60, ''],
      ['max_batches', '每轮最多调用次数', 1, 200, '防止跑飞'],
    ]) {
      const i = num(setCfg[key], lo, hi, (v) => { setCfg[key] = v; markDirty(); });
      i.style.width = '110px';
      c.append(setRow(name + (hint ? `（${hint}）` : ''), i));
    }
    box.append(c);
    const auto = card('定时备份与每日摘要');
    const mkSw = (key, name) => {
      const sw = el('label', 'ct-switch');
      const cb = el('input'); cb.type = 'checkbox'; cb.checked = !!setCfg[key];
      sw.append(cb, el('span'), document.createTextNode(' 启用'));
      cb.onchange = () => { setCfg[key] = cb.checked; markDirty(); };
      auto.append(setRow(name, sw));
    };
    mkSw('backup_auto', '每天自动备份状态');
    const keep = num(setCfg.backup_keep == null ? 7 : setCfg.backup_keep, 1, 60,
      (v) => { setCfg.backup_keep = v; markDirty(); });
    keep.style.width = '90px';
    auto.append(setRow('保留最近几份备份', keep));
    mkSw('digest_auto', '到点自动生成每日摘要');
    const hour = setSelect(Array.from({ length: 24 }, (_, i) => [String(i), `${String(i).padStart(2, '0')}:00`]),
      String(setCfg.digest_hour == null ? 9 : setCfg.digest_hour),
      (v) => { setCfg.digest_hour = +v; markDirty(); });
    auto.append(setRow('每日摘要生成时间', hour));
    box.append(auto);
    box.append(el('div', 'ct-hint',
      '自动备份写到 work/backups/，只含收藏、已读/标签/备注、转写与识别文字等状态，不含 QQ 原始聊天记录。'
      + '每日摘要写到 work/digests/。定时动作由监控进程在后台执行，改完点右下角保存。'));
    box.append(el('div', 'ct-hint', '监控范围与词表在「监控规则」页改；这里改完要点右下角保存，下一轮自动生效。'));
    return;
  }
  if (setSection === 'fetch') {
    if (!setCfg) setCfg = JSON.parse(JSON.stringify(S.cfg || await jget('/api/config')));
    if (!S.status) { try { S.status = await jget('/api/status'); } catch (_) {} }
    const af = (S.status && S.status.auto_fetch) || {};
    const c = card('新图片自动下载原图');
    const sw = el('label', 'ct-switch');
    const swCb = el('input'); swCb.type = 'checkbox'; swCb.checked = !!setCfg.auto_fetch_images;
    sw.append(swCb, el('span'), document.createTextNode(' 启用'));
    swCb.onchange = () => { setCfg.auto_fetch_images = swCb.checked; markDirty(); };
    const iv = num(setCfg.auto_fetch_interval == null ? 3 : setCfg.auto_fetch_interval, 1, 300,
      v => { setCfg.auto_fetch_interval = v; markDirty(); });
    iv.style.width = '90px';
    c.append(setRow('开关', sw), setRow('每张间隔（秒）', iv));
    const since = Number(setCfg.auto_fetch_since) || af.since || 0;
    if (since) {
      const t = new Date(since * 1000);
      const p2 = n => String(n).padStart(2, '0');
      c.append(setRow('生效起点', `${t.getFullYear()}-${p2(t.getMonth() + 1)}-${p2(t.getDate())} ${p2(t.getHours())}:${p2(t.getMinutes())}（只下载这之后的新图）`));
    }
    if (af.today_total != null) c.append(setRow('今日自动下载', `成功 ${af.today_ok ?? 0} 张 / 尝试 ${af.today_total} 张`));
    box.append(c);
    const ocr = card('图片文字识别（OCR）服务');
    const ocrUrl = el('input', 'ct-input');
    ocrUrl.value = setCfg.ocr_url || '';
    ocrUrl.placeholder = '默认 http://127.0.0.1:1224（本机 Umi-OCR）';
    ocrUrl.style.width = '320px';
    ocrUrl.oninput = () => { setCfg.ocr_url = ocrUrl.value.trim(); markDirty(); };
    ocr.append(setRow('Umi-OCR HTTP 接口地址', ocrUrl));
    box.append(ocr);
    box.append(el('div', 'ct-hint', '图片文字识别默认只走本机 Umi-OCR，不联网；留空即用 http://127.0.0.1:1224。识别在「图片墙」页按需触发。'));
    box.append(el('div', 'ct-hint', '只处理「监控规则」里勾选的群、且只处理开启之后新落库的图片消息：每张图最多请求一次（先匿名直链，被拒才带只读取得的 rkey），失败的不会自动重试（仍可手动点占位图重试）。开启期间监控进程会向 QQ 图床发请求，请留意频率与风控；关闭后立即停止。改完点右下角保存，下一轮生效。'));
    return;
  }
  if (setSection === 'notify') {
    if (!setCfg) setCfg = JSON.parse(JSON.stringify(S.cfg || await jget('/api/config')));
    const notice = { enabled: false, min_score: 85, groups: [], quiet_start: 23, quiet_end: 8, ...(setCfg.notifications || {}) };
    setCfg.notifications = notice;
    const c = card('高分消息桌面通知');
    const enabled = el('label', 'ct-switch');
    const enabledCb = el('input'); enabledCb.type = 'checkbox'; enabledCb.checked = notice.enabled;
    enabled.append(enabledCb, el('span'), document.createTextNode(' 启用'));
    enabledCb.onchange = () => { notice.enabled = enabledCb.checked; markDirty(); };
    const min = num(notice.min_score, 0, 100, v => { notice.min_score = v; markDirty(); });
    min.style.width = '100px';
    const start = setSelect(Array.from({ length: 24 }, (_, i) => [String(i), `${String(i).padStart(2, '0')}:00`]), String(notice.quiet_start), v => { notice.quiet_start = +v; markDirty(); });
    const end = setSelect(Array.from({ length: 24 }, (_, i) => [String(i), `${String(i).padStart(2, '0')}:00`]), String(notice.quiet_end), v => { notice.quiet_end = +v; markDirty(); });
    c.append(setRow('开关', enabled), setRow('最低分', min), setRow('免打扰开始', start), setRow('免打扰结束', end));
    const groups = el('div');
    groups.style.cssText = 'display:flex;flex-direction:column;gap:2px;max-height:240px;overflow:auto';
    const selected = new Set(notice.groups || []);
    for (const g of S.groups) {
      const lab = el('label', 'ct-checkbox');
      const cb = el('input'); cb.type = 'checkbox'; cb.checked = selected.has(g.code);
      cb.onchange = () => {
        if (cb.checked) selected.add(g.code); else selected.delete(g.code);
        notice.groups = [...selected];
        markDirty();
      };
      lab.append(cb, el('span', null, g.name || `群 ${g.code}`));
      groups.append(lab);
    }
    c.append(el('div', 'ct-label', '只通知这些群（不勾选=全部监控群）'), groups);
    const permission = el('button', 'ct-btn', '授权桌面通知');
    permission.onclick = async () => {
      if (typeof Notification === 'undefined') { showToast('当前浏览器不支持桌面通知'); return; }
      const result = await Notification.requestPermission();
      permission.textContent = result === 'granted' ? '已授权，可测试' : '通知权限：' + result;
    };
    const test = el('button', 'ct-btn', '发送测试通知');
    test.onclick = async () => {
      if (typeof Notification === 'undefined') { showToast('当前浏览器不支持桌面通知'); return; }
      if (Notification.permission !== 'granted') {
        const result = await Notification.requestPermission();
        if (result !== 'granted') { showToast('没有获得通知权限'); return; }
      }
      new Notification('QQ 消息台测试', { body: '桌面通知已正常工作。' });
    };
    const actions = el('div');
    actions.style.cssText = 'display:flex;gap:8px;margin-top:12px';
    actions.append(permission, test);
    c.append(actions);
    box.append(c, el('div', 'ct-hint', '通知只在本面板页面打开时检查新精品；不会访问 QQ 网络。免打扰跨夜时段按开始时间到次日结束时间计算。'));
    return;
  }
  if (setSection === 'ai') {
    if (!S.providers) S.providers = await jget('/api/providers');
    renderAi(box);
    return;
  }
  if (setSection === 'decrypt') {
    const [f, status, qq] = await Promise.all([
      jget('/api/funnel').catch(() => ({})), jget('/api/status'), jget('/api/qq_dir'),
    ]);
    S.status = status;
    const st = status || {};
    const dirCard = card('QQ 数据目录（nt_qq）');
    const input = el('input', 'ct-input');
    input.value = qq.config || qq.effective || '';
    input.placeholder = '例如 D:\\QQ_file\\<你的QQ号>\\nt_qq';
    const browse = el('button', 'ct-btn', '浏览…');
    browse.onclick = () => cacheDirDialog(input);
    const apply = el('button', 'ct-btn ct-btn-primary', '应用目录');
    const detect = el('button', 'ct-btn', qq.detected ? '用自动探测结果' : '重新探测');
    const save = async (path) => {
      apply.disabled = detect.disabled = true;
      try {
        const r = await jpost('/api/config', { qq_root: path });
        S.cfg = r.cfg;
        if (setCfg) setCfg.qq_root = r.cfg.qq_root;
        showToast(path ? 'QQ 数据目录已保存，重启监控后完全生效' : '已清空，改由自动探测定位');
        await renderSettingsSection();
      } catch (e) {
        showToast('保存失败：' + (e.message || e));
        apply.disabled = detect.disabled = false;
      }
    };
    apply.onclick = () => save(input.value.trim());
    detect.onclick = () => {
      if (qq.detected) { input.value = qq.detected; return save(qq.detected); }
      save('');
    };
    const actions = el('div', 'cache-actions');
    actions.append(browse, apply, detect);
    dirCard.append(setRow('当前生效', qq.effective || '没定位到'), setRow('配置路径', input), actions);
    dirCard.append(setRow('加密库 nt_db', qq.db_exists ? '在' : '缺失'));
    dirCard.append(setRow('文本索引 group_msg_fts.db', qq.fts_exists ? '在' : '缺失（首次要先跑全量导出）'));
    dirCard.append(el('div', 'ct-hint',
      '优先级：环境变量 QQ_NT_QQ_DIR → 这里填的 qq_root → 自动探测常见安装位置。'
      + '换目录后请重启监控进程，正在跑的监听句柄才会指向新位置。'));
    box.append(dirCard);

    const c = card('QQ 本地库解密链路');
    c.append(setRow('明文工作库', f.db_path ? `${f.db_path}（${f.db_mb} MB）` : '还没有（先跑首次导出）'));
    c.append(setRow('密钥', st.db_key_present ? '在（从 QQ 进程内存只读提取，不显示内容）' : '缺失，监控无法读加密库'));
    c.append(setRow('采集方式', f.collector || '—'));
    c.append(setRow('目录监听', f.watch_mode ? `${f.watch_mode} / ${f.watch_events ?? 0} 次事件` : '—'));
    c.append(setRow('最近一次快照同步', f.copy_secs == null ? '—' : f.copy_secs + ' 秒'));
    c.append(setRow('最后轮询', st.last_poll || '—'));
    box.append(c);
    box.append(el('div', 'ct-hint', '全程只读 QQ 的库：文件通知触发 + 持久快照增量同步 WAL，不发任何网络请求到 QQ。'));
    return;
  }
  if (setSection === 'cache') {
    const info = await jget('/api/cache');
    S.cache = info;
    const c = card('缓存根目录');
    const input = el('input', 'ct-input cache-path-input');
    input.value = info.root;
    input.placeholder = '例如 E:\\QQ消息缓存';
    const browse = el('button', 'ct-btn', '浏览…');
    browse.onclick = () => cacheDirDialog(input);
    const apply = el('button', 'ct-btn ct-btn-primary', '应用位置');
    const reset = el('button', 'ct-btn', '恢复默认');
    const save = async (path) => {
      apply.disabled = reset.disabled = true;
      try {
        const r = await jpost('/api/config', { cache_dir: path });
        S.cfg = r.cfg;
        if (setCfg) setCfg.cache_dir = r.cfg.cache_dir;
        showToast(path ? '缓存位置已保存，新缓存将写入所选文件夹' : '已恢复默认缓存位置');
        await renderSettingsSection();
      } catch (e) {
        showToast('保存失败：' + (e.message || e));
      } finally {
        apply.disabled = reset.disabled = false;
      }
    };
    apply.onclick = () => save(input.value.trim());
    reset.onclick = () => save('');
    const actions = el('div', 'cache-actions');
    actions.append(browse, apply, reset);
    c.append(setRow('新缓存写入', input), actions);
    c.append(setRow('当前模式', info.configured ? '自定义目录' : '默认（项目 work）'));
    c.append(setRow('磁盘剩余', `${humanBytes(info.free_bytes)} / ${humanBytes(info.total_bytes)}`));
    box.append(c);
    const paths = card('各类缓存的实际位置');
    for (const [key, label] of [['media', '图片媒体'], ['thumbs', '缩略图'], ['voice_wav', '语音临时音频'], ['uploads', '对话上传']]) {
      const used = info.usage[key] || { files: 0, bytes: 0 };
      paths.append(setRow(label, `${info.paths[key]} · ${used.files} 个文件 / ${humanBytes(used.bytes)}`));
    }
    box.append(paths);
    box.append(el('div', 'ct-hint',
      '只影响之后新写入的缓存。已有图片仍按数据库记录的原路径读取，不会自动搬迁或删除；'
      + '缩略图和语音临时音频会按需重建。数据库、配置、日志和语音模型仍保留在项目 work 目录。'));
    return;
  }
  if (setSection === 'disk') {
    const rows = await jget('/api/disk');
    const c = card('可清理的中间件');
    if (!rows.length) c.append(el('div', 'ct-hint', '没有可清理的中间件，work/ 很干净。'));
    for (const d of rows) {
      const del = el('button', 'ct-btn', '删除');
      del.onclick = async () => {
        if (!confirm(`删除 ${d.name}（${d.mb} MB）？导出历史已完成，删了不影响监控与查询。`)) return;
        del.disabled = true;
        const r = await fetch('/api/disk', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ delete: [d.name] }),
        }).then(x => x.json());
        dialog(r.ok ? '已删除' : '删除失败', r.ok ? `${d.name} 已删除，释放约 ${d.mb} MB。` : `<span class="err">${r.error}</span>`);
        if (r.ok) renderSettingsSection();
        else del.disabled = false;
      };
      c.append(setRow(`${d.name} · ${d.kind}（${d.mb} MB）`, del));
    }
    box.append(c);
    box.append(el('div', 'ct-hint', '只列出加密库副本与快照目录；work/ 里其它文件（库、配置、日志）不会出现在这里。'));
    return;
  }
  if (setSection === 'plugins') {
    const c = card('已安装的插件');
    c.append(el('div', 'ct-hint', '把带 manifest.json 的文件夹放进项目 plugins/ 目录，刷新页面即出现新导航项。停用只隐藏入口，不删文件。'));
    if (!S.plugins.length) c.append(el('div', 'ct-hint', 'plugins/ 下还没有插件。'));
    for (const p of S.plugins) {
      const row = el('div', 'skill-card');
      const meta = el('div', 'meta');
      meta.append(el('b', null, `${p.name} ${p.version}`), el('p', null, p.description || p.id));
      meta.append(el('p', null, '权限：' + (p.permissions.join('、') || '无')));
      const sw = el('label', 'ct-switch');
      const cb = el('input'); cb.type = 'checkbox'; cb.checked = p.enabled;
      sw.append(cb, el('span'), document.createTextNode(p.enabled ? ' 启用中' : ' 已停用'));
      cb.onchange = async () => {
        cb.disabled = true;
        await fetch('/api/plugins', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: p.id, enabled: cb.checked }),
        });
        S.plugins = await jget('/api/plugins');
        renderPluginTabs();
        renderSettingsSection();
        paint();
      };
      row.append(meta, sw);
      c.append(row);
    }
    box.append(c);
    return;
  }
  const c = card('关于');
  c.append(setRow('版本', 'QQ 消息台 1.5.0-oss（界面仿 CipherTalk 2026.1020）'));
  c.append(setRow('项目目录', 'E:\\all_data\\整理资料\\qq监控'));
  c.append(setRow('说明文档', '同目录 使用说明.md'));
  c.append(setRow('数据口径', '只统计本机 QQ 同步到这台机器的消息；候选队列从监控器启动时开始装'));
  box.append(c);
}

/* ===== 设置-AI 接入（照 CipherTalk 版式：tabs + 接入参数 + 摘要卡） ===== */
let aiTab = 'chat';
let aiEditId = null;
let aiDraft = null;
let aiModels = null;
let aiShowKey = false;
let aiSum = {};

const AI_ICONS = {
  eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/>',
  eyeOff: '<path d="M4 4l16 16"/><path d="M9.6 5.2A10 10 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.3 4.2M6.2 8A16 16 0 0 0 2 12s3.6 7 10 7a10 10 0 0 0 3-.4"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/>',
  help: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.7"/><path d="M12 17h.01"/>',
};

async function aiSavePayload(active, providers) {
  const r = await fetch('/api/providers', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ active: active, providers: providers }),
  }).then((x) => x.json());
  if (!r.ok) { dialog('保存失败', `<span class="err">${r.error}</span>`); return false; }
  S.providers = await jget('/api/providers');
  return true;
}

/* 表单里没改过的 key 一律送 __keep__，让后端保留原值，避免掩码回传把密钥抹空 */
function aiProvidersForSave() {
  return S.providers.providers.map((p) => {
    const row = {
      id: p.id, label: p.label, base: p.base, model: p.model,
      protocol: p.protocol || 'openai', local_key: !!p.local_key,
      ctx_window: p.ctx_window, temperature: p.temperature,
      max_tokens: p.max_tokens, timeout: p.timeout, key: '__keep__',
    };
    if (p.id === aiEditId) {
      Object.assign(row, {
        label: aiDraft.label, base: aiDraft.base, model: aiDraft.model,
        protocol: aiDraft.protocol, ctx_window: aiDraft.ctx_window,
        temperature: aiDraft.temperature, max_tokens: aiDraft.max_tokens,
        timeout: aiDraft.timeout,
      });
      if (aiDraft.key) row.key = aiDraft.key;
    }
    return row;
  });
}

function aiFind(id) {
  return S.providers.providers.find((p) => p.id === id) || null;
}

function aiLoadDraft(id) {
  const p = aiFind(id) || S.providers.providers[0];
  aiEditId = p.id;
  aiDraft = {
    label: p.label, base: p.base, model: p.model || '', protocol: p.protocol || 'openai',
    key: '', key_set: !!p.key_set, key_tail: p.key_tail || '', local_key: !!p.local_key,
    ctx_window: p.ctx_window || '', temperature: p.temperature == null ? '' : p.temperature,
    max_tokens: p.max_tokens || '', timeout: p.timeout || '',
  };
  aiModels = null;
  aiShowKey = false;
}

function aiField(name, node) {
  const w = el('div', 'ai-field');
  w.append(el('label', 'ct-label', name), node);
  return w;
}

function aiText(key, ph) {
  const i = el('input', 'ct-input');
  i.value = aiDraft[key] || '';
  i.placeholder = ph;
  i.style.width = '100%';
  i.oninput = () => { aiDraft[key] = i.value.trim(); aiRefreshSummary(); };
  return i;
}

function aiNum(key, ph, step) {
  const i = el('input', 'ct-input');
  i.type = 'number';
  i.step = step || 1;
  i.value = aiDraft[key] === '' || aiDraft[key] == null ? '' : aiDraft[key];
  i.placeholder = ph;
  i.style.width = '100%';
  i.oninput = () => { aiDraft[key] = i.value.trim(); };
  return i;
}

function aiIcon(svg, title, fn) {
  const b = el('button', 'ai-icon');
  b.title = title;
  b.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${svg}</svg>`;
  b.onclick = fn;
  return b;
}

function aiRefreshSummary() {
  if (!aiSum.proto) return;
  aiSum.proto.textContent = aiDraft.protocol === 'anthropic' ? 'Anthropic Messages' : 'OpenAI Compatible';
  aiSum.model.textContent = aiDraft.model || '(未填)';
  aiSum.auth.textContent = aiDraft.key ? '••••' + aiDraft.key.slice(-4)
    : (aiDraft.key_set ? aiDraft.key_tail : '未设置');
  aiSum.url.textContent = aiDraft.base || '(未填)';
}

function aiSummaryCard() {
  const c = el('div', 'ct-card ai-sum-card');
  const head = el('div', 'ai-sum-head');
  head.append(el('span', 'ai-sum-star', '✦'));
  const t = el('div', null);
  t.append(el('b', null, aiDraft.label || '未命名'),
    el('span', null, '自定义 OpenAI、Anthropic 或本地 llama.cpp'));
  head.append(t);
  c.append(head);
  const rows = el('div', 'ai-sum-rows');
  aiSum = {};
  for (const [k, name] of [['proto', '协议'], ['model', '模型'], ['auth', '认证'], ['url', '地址']]) {
    const r = el('div', 'sum-row');
    const v = el('span', k === 'proto' ? 'v chip-accent' : 'v');
    r.append(el('span', 'k', name), v);
    aiSum[k] = v;
    rows.append(r);
  }
  c.append(rows);
  aiRefreshSummary();
  return c;
}

function aiProviderSelect() {
  const s = el('select', 'ct-select');
  s.style.width = '100%';
  for (const p of S.providers.providers) s.append(opt(p.id, p.label + (p.id === S.providers.active ? '（在用）' : '')));
  s.value = aiEditId;
  s.onchange = () => { aiLoadDraft(s.value); renderSettingsSection(); };
  return s;
}

function aiKeyInput() {
  const wrap = el('div', 'ai-pwd');
  const i = el('input', 'ct-input');
  i.type = aiShowKey ? 'text' : 'password';
  i.value = aiDraft.key || '';
  i.placeholder = aiDraft.key_set ? '已保存 ' + aiDraft.key_tail + '（留空=不改动）' : 'sk-…';
  i.style.width = '100%';
  i.oninput = () => { aiDraft.key = i.value.trim(); aiRefreshSummary(); };
  wrap.append(i, aiIcon(aiShowKey ? AI_ICONS.eyeOff : AI_ICONS.eye,
    aiShowKey ? '隐藏密钥' : '显示密钥', () => { aiShowKey = !aiShowKey; renderSettingsSection(); }));
  return wrap;
}

function aiProtoSelect() {
  const s = el('select', 'ct-select');
  s.style.width = '100%';
  s.append(opt('openai', 'OpenAI Compatible'), opt('anthropic', 'Anthropic Messages'));
  s.value = aiDraft.protocol;
  s.onchange = () => { aiDraft.protocol = s.value; aiRefreshSummary(); };
  return s;
}

function aiModelRow() {
  const row = el('div', 'ai-model-row');
  const det = el('details', 'ct-menu');
  det.style.flex = '1';
  const sum = el('summary', 'ct-btn');
  sum.style.cssText = 'width:100%;text-align:left';
  sum.textContent = aiDraft.model || '选择模型';
  const panel = el('div', 'ct-menu-panel');
  panel.style.cssText = 'width:100%;max-height:280px;overflow:auto';
  if (!aiModels) panel.append(el('button', 'ct-menu-item', '还没有列表，点右边刷新拉取'));
  else if (!aiModels.length) panel.append(el('button', 'ct-menu-item', '这家返回空列表，可手动填模型名'));
  else for (const m of aiModels) {
    const b = el('button', 'ct-menu-item', m);
    b.onclick = () => { det.open = false; aiDraft.model = m; renderSettingsSection(); };
    panel.append(b);
  }
  det.append(sum, panel);
  row.append(det, aiIcon(AI_ICONS.refresh, '拉取模型列表', async () => {
    const r = await fetch('/api/providers/models', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: aiEditId }),
    }).then((x) => x.json()).catch((e) => ({ ok: false, error: String(e) }));
    if (!r.ok) { dialog('拉不到模型列表', `<span class="err">${r.error}</span>`); return; }
    aiModels = r.models;
    renderSettingsSection();
  }));
  return row;
}

function aiStepper() {
  const row = el('div', 'ai-stepper');
  const val = el('span', 'step-val');
  const cur = () => +aiDraft.ctx_window || 128000;
  const paint = () => {
    val.textContent = (aiDraft.ctx_window ? (+aiDraft.ctx_window).toLocaleString() : '自动：128,000');
    hint.textContent = `当前 ${Math.round(cur() / 1000)}K`
      + (aiDraft.ctx_window ? '' : '（未设置，用默认值）')
      + '；发给模型的上下文按它截断，太长的旧问答会先丢。';
  };
  row.append(el('button', 'step-btn', '−'), val, el('button', 'step-btn', '＋'));
  row.firstChild.onclick = () => { aiDraft.ctx_window = Math.max(0, cur() - 32000) || ''; paint(); aiRefreshSummary(); };
  row.lastChild.onclick = () => { aiDraft.ctx_window = cur() + 32000; paint(); aiRefreshSummary(); };
  const wrap = el('div', null);
  const hint = el('div', 'ct-hint');
  wrap.append(row, hint);
  paint();
  return wrap;
}

function aiAdvanced() {
  const det = el('details', 'ai-adv');
  const sum = el('summary', null, '高级选项');
  const body = el('div', 'ai-adv-body');
  const cols = el('div', 'ai-adv-grid');
  const c1 = el('div', null); c1.append(aiField('温度覆盖', aiNum('temperature', '留空=用输入卡档位', 0.05)));
  const c2 = el('div', null); c2.append(aiField('最大输出 token', aiNum('max_tokens', '1500')));
  const c3 = el('div', null); c3.append(aiField('超时秒数', aiNum('timeout', '300')));
  cols.append(c1, c2, c3);
  body.append(cols);
  body.append(el('div', 'ct-hint', '留空的项按默认：温度走输入卡档位（低/中/高），超时 300 秒。'));
  det.append(sum, body);
  return det;
}

async function aiTest(btn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '测试中…';
  const r = await fetch('/api/providers/test', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: aiEditId }),
  }).then((x) => x.json()).catch((e) => ({ ok: false, error: String(e) }));
  btn.disabled = false;
  btn.textContent = old;
  dialog(r.ok ? '连通' : '不通', r.ok
    ? `协议 ${r.protocol}，${r.ms}ms，回了「${r.reply}」<br><span class="ct-hint">测试不带对话内容，只发一句“回复两个字：在的”。</span>`
    : `<span class="err">${r.error}</span>`);
}

async function aiCommit(btn) {
  btn.disabled = true;
  const ok = await aiSavePayload(S.providers.active, aiProvidersForSave());
  btn.disabled = false;
  if (!ok) return;
  aiLoadDraft(aiEditId);
  renderSettingsSection();
  dialog('已保存', `「${aiDraft.label}」的参数已写入本机 work/ai_providers.json。<br>在用供应商没变，要切换请在 CT-Agent 输入卡的模型下拉里选。`);
}

function aiManageDialog() {
  document.getElementById('dialogTitle').textContent = '供应商管理';
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  for (const p of S.providers.providers) {
    const row = el('div', 'skill-card');
    const meta = el('div', 'meta');
    meta.append(el('b', null, p.label + (p.id === S.providers.active ? '（在用）' : '')),
      el('p', null, `${p.base} · ${p.model || '未填模型'} · ${p.protocol || 'openai'}`));
    const btns = el('div', 'prov-btns');
    const use = el('button', 'ct-btn', '设为在用');
    use.disabled = p.id === S.providers.active;
    use.onclick = async () => {
      if (await aiSavePayload(p.id, aiProvidersForSave())) {
        aiLoadDraft(p.id);
        document.getElementById('dialog').close();
        renderSettingsSection();
      }
    };
    const edit = el('button', 'ct-btn', '编辑');
    edit.onclick = () => { aiLoadDraft(p.id); document.getElementById('dialog').close(); renderSettingsSection(); };
    const del = el('button', 'ct-btn ct-btn-ghost', '删除');
    del.onclick = async () => {
      if (S.providers.providers.length <= 1) { dialog('不能删', '<span class="err">至少保留一个供应商。</span>'); return; }
      if (!confirm(`删除「${p.label}」？`)) return;
      const rest = S.providers.providers.filter((x) => x.id !== p.id);
      const active = S.providers.active === p.id ? rest[0].id : S.providers.active;
      const payload = rest.map((x) => ({ ...x, key: '__keep__' }));
      if (await aiSavePayload(active, payload)) {
        aiLoadDraft(active);
        document.getElementById('dialog').close();
        renderSettingsSection();
      }
    };
    btns.append(use, edit, del);
    row.append(meta, btns);
    body.append(row);
  }
  document.getElementById('dialog').showModal();
}

function aiExport() {
  const dump = {
    active: S.providers.active,
    providers: S.providers.providers.map((p) => ({ ...p, key: '' })),
    _note: '导出文件不含 API Key，换机器后导入再逐个填 key',
  };
  const a = el('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(dump, null, 2)], { type: 'application/json' }));
  a.download = 'ai_providers_无密钥.json';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
  dialog('已导出', '导出内容<b>不含 API Key</b>，免得把密钥带到别的地方或提交进仓库。');
}

function aiImport() {
  const inp = el('input');
  inp.type = 'file';
  inp.accept = '.json,application/json';
  inp.style.display = 'none';
  inp.onchange = async () => {
    const f = inp.files[0];
    if (!f) return;
    let data;
    try { data = JSON.parse(await f.text()); } catch (e) { dialog('导入失败', `<span class="err">不是合法 JSON：${e}</span>`); return; }
    if (!data || !Array.isArray(data.providers) || !data.providers.length) {
      dialog('导入失败', '<span class="err">文件里没有 providers 列表</span>');
      return;
    }
    const merged = S.providers.providers.slice();
    for (const p of data.providers) {
      const row = {
        id: p.id, label: p.label || p.id, base: p.base || '', model: p.model || '',
        protocol: p.protocol || 'openai', local_key: !!p.local_key,
        ctx_window: p.ctx_window, temperature: p.temperature, max_tokens: p.max_tokens,
        timeout: p.timeout, key: p.key || '__keep__',
      };
      const i = merged.findIndex((x) => x.id === p.id);
      if (i >= 0) merged[i] = row; else merged.push(row);
    }
    const active = merged.some((x) => x.id === data.active) ? data.active : S.providers.active;
    if (await aiSavePayload(active, merged)) {
      dialog('导入完成', `已合并 ${data.providers.length} 个供应商（同 id 覆盖，新 id 追加）。`);
      aiLoadDraft(aiEditId);
      renderSettingsSection();
    }
  };
  document.body.append(inp);
  inp.click();
  setTimeout(() => inp.remove(), 60000);
}

function renderAiScore(box) {
  const st = S.status || {};
  const grid = el('div', 'ai-grid');
  const left = el('div', 'ct-card');
  left.append(el('div', 'ct-title', '打分链路（监控复核专用）'));
  const rows = el('div', 'ai-sum-rows');
  for (const [k, v] of [['服务地址', st.model_base || '—'], ['模型', st.model_name || '—'],
                        ['密钥', st.key_present ? '已从环境变量读到（不显示内容）' : '未读到，打分不可用'],
                        ['每批条数', st.batch == null ? '—' : st.batch],
                        ['轮询间隔', (st.poll_seconds || 90) + ' 秒']]) {
    const r = el('div', 'sum-row');
    r.append(el('span', 'k', k), el('span', 'v', v));
    rows.append(r);
  }
  left.append(rows);
  left.append(el('label', 'ct-label', '判定提示词（留空用内置默认；需保留 JSON 输出要求，含 {、score、why）'));
  const pta = el('textarea', 'ct-textarea');
  pta.rows = 8;
  pta.value = (S.cfg && S.cfg.score_prompt) || '';
  pta.placeholder = '留空即使用内置默认判定提示词；完整默认内容可在「打分工作台」页点「填入默认」查看。';
  left.append(pta);
  const pacts = el('div', 'ai-acts');
  const psave = el('button', 'ct-btn', '保存判定提示词');
  psave.onclick = async () => {
    psave.disabled = true;
    const r = await fetch('/api/config', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ score_prompt: pta.value.trim() }),
    }).then((x) => x.json()).catch((e) => ({ ok: false, error: String(e) }));
    psave.disabled = false;
    if (r.ok) {
      S.cfg = r.cfg || S.cfg;
      if (setCfg) setCfg.score_prompt = r.cfg ? r.cfg.score_prompt : pta.value.trim();
      showToast(pta.value.trim() ? '判定提示词已保存' : '已清空，恢复内置默认提示词');
    } else {
      dialog('保存失败', `<span class="err">${r.error || '未知错误'}</span>`);
    }
  };
  const pdef = el('button', 'ct-btn', '清空用默认');
  pdef.onclick = () => { pta.value = ''; };
  pacts.append(psave, pdef);
  left.append(pacts);
  left.append(el('label', 'ct-label', '自检样本'));
  const ta = el('textarea', 'ct-textarea');
  ta.rows = 3;
  ta.value = '备案要提前多久准备？我们这边主体是个体户，流程上有什么坑';
  left.append(ta);
  const run = el('button', 'ct-btn ct-btn-primary', '跑一次打分自检');
  const out = el('pre', 'ct-code api-pre');
  out.style.display = 'none';
  run.onclick = async () => {
    run.disabled = true;
    run.textContent = '模型响应中…';
    const r = await fetch('/api/score_test', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: ta.value, prompt: pta.value.trim() }),
    }).then((x) => x.json()).catch((e) => ({ ok: false, error: String(e) }));
    run.disabled = false;
    run.textContent = '跑一次打分自检';
    out.style.display = '';
    out.textContent = r.ok
      ? `分数 ${r.score}${r.missing ? '（模型漏答此条）' : ''}｜理由 ${r.why}｜用时 ${r.secs}s\n地址 ${r.base}｜模型 ${r.model}｜提示词 ${r.prompt_used ? '自定义' : '内置默认'}`
      : '不通：' + r.error;
  };
  left.append(run, out);
  const right = el('div', 'ai-right');
  const note = el('div', 'ct-card');
  note.append(el('div', 'ct-title', '为什么打分不跟着供应商切换'));
  note.append(el('div', 'ct-hint',
    '监控每轮要判上千条候选，走按量计费的外部接口会真花钱，也受跨境网络抖动影响，所以打分固定走局域网 llama.cpp。'
    + '要换地址或模型：改环境变量 LLAMA_BASE / LLAMA_MODEL / LLAMA_API_KEY，再重启监控进程。'));
  right.append(note);
  grid.append(left, right);
  box.append(grid);
}

function renderAi(box) {
  const t = new URLSearchParams(location.search).get('aitab');
  if (t === 'score' || t === 'chat') { aiTab = t; history.replaceState(null, '', location.href.replace(/[?&]aitab=(score|chat)/, '')); }
  box.innerHTML = '';
  aiSum = {};
  const tabs = el('div', 'ai-tabs');
  for (const [k, t] of [['chat', '大模型'], ['score', '打分模型']]) {
    const b = el('button', 'ai-tab' + (aiTab === k ? ' active' : ''), t);
    b.onclick = () => { aiTab = k; renderAi(box); };
    tabs.append(b);
  }
  box.append(tabs);
  if (aiTab === 'score') { renderAiScore(box); return; }
  if (!S.providers.providers.length) { box.append(el('div', 'ct-empty', '一个供应商都没有，先添加一个。')); return; }
  if (!aiEditId || !aiFind(aiEditId)) aiLoadDraft(S.providers.active || S.providers.providers[0].id);

  const bar = el('div', 'ai-bar');
  const add = el('button', 'ct-btn ct-btn-primary', '＋ 添加供应商');
  add.onclick = async () => {
    const id = 'custom-' + Date.now().toString(36);
    const np = { id, label: '自定义 ' + (S.providers.providers.length + 1), base: 'https://',
                 model: '', protocol: 'openai', key: '', key_set: false, key_tail: '' };
    const payload = aiProvidersForSave().concat([{ ...np, key: '' }]);
    if (await aiSavePayload(S.providers.active, payload)) {
      aiLoadDraft(id);
      renderSettingsSection();
    }
  };
  const manage = el('button', 'ct-btn', '供应商管理');
  manage.onclick = aiManageDialog;
  const exp = el('button', 'ct-btn', '↑ 导出配置');
  exp.onclick = aiExport;
  const imp = el('button', 'ct-btn', '↓ 导入配置');
  imp.onclick = aiImport;
  bar.append(add, manage, el('span', 'spacer'), exp, imp);
  box.append(bar);

  const banner = el('div', 'ai-banner');
  const btxt = el('div', 'ai-banner-text');
  btxt.append(el('b', null, aiDraft.key_set ? '当前服务商：' + aiDraft.label : '还没有 API Key？'),
    el('span', null, aiDraft.key_set
      ? '密钥只存在本机 work/ai_providers.json，界面只显示后四位。'
      : '可以先用局域网的本地 llama.cpp，打分链路也用它，不花外部额度。'));
  const useLocal = el('button', 'ct-btn ct-btn-primary', '用本地模型');
  useLocal.onclick = async () => {
    if (!aiFind('local')) { dialog('没有本地项', '<span class="err">本地 llama.cpp 供应商已被删除，去「供应商管理」里加一条 base 为 http://127.0.0.1:8000/v1 的自定义项。</span>'); return; }
    if (await aiSavePayload('local', aiProvidersForSave())) { aiLoadDraft('local'); renderSettingsSection(); }
  };
  banner.append(btxt, useLocal);
  box.append(banner);

  const grid = el('div', 'ai-grid');
  const left = el('div', 'ct-card');
  left.append(el('div', 'ct-title', '接入参数'));
  left.append(aiField('服务商', aiProviderSelect()));
  const urlWrap = el('div', 'ai-with-icon');
  urlWrap.append(aiText('base', 'http(s)://地址/v1'),
    aiIcon(AI_ICONS.help, 'OpenAI 兼容填到 /v1 即可；Anthropic 填 https://api.anthropic.com/v1',
      () => dialog('服务地址怎么填',
        'OpenAI 兼容：到 <code>/v1</code> 为止，例 <code>https://api.deepseek.com/v1</code>、<code>http://127.0.0.1:8000/v1</code>。<br>'
        + 'Anthropic：到 <code>/v1</code> 为止，例 <code>https://api.anthropic.com/v1</code>。<br>'
        + '只在本机调用，不做任何转发。')));
  left.append(aiField('服务地址', urlWrap));
  left.append(aiField('API 密钥', aiKeyInput()));
  const two = el('div', 'ai-two-col');
  const c1 = el('div', null);
  c1.append(aiField('协议', aiProtoSelect()));
  const c2 = el('div', null);
  c2.append(aiField('模型', aiModelRow()));
  two.append(c1, c2);
  left.append(two);
  left.append(aiField('上下文窗口（token）', aiStepper()));
  left.append(aiAdvanced());
  const acts = el('div', 'ai-acts');
  const test = el('button', 'ct-btn', '⚡ 测试连接');
  test.onclick = () => aiTest(test);
  const save = el('button', 'ct-btn ct-btn-primary', '保存当前服务商');
  save.onclick = () => aiCommit(save);
  acts.append(test, save);
  left.append(acts);

  const right = el('div', 'ai-right');
  right.append(aiSummaryCard());
  const note = el('div', 'ct-card');
  note.append(el('div', 'ct-title', '本地保存'));
  note.append(el('div', 'ct-hint', 'API 密钥仅保存在本地。连接测试与模型刷新会向当前服务商发起请求；对话内容只有你发给 CT-Agent 的才出去。'));
  right.append(note);
  grid.append(left, right);
  box.append(grid);
}

async function openSettings() {
  setCfg = null;
  // 深链 ?settings=xxx 可能在 boot 拉完数据前就打开，这里兜底补一次
  if (!S.plugins.length) { try { S.plugins = await jget('/api/plugins'); renderPluginTabs(); } catch { /* 面板没起来就算了 */ } }
  document.getElementById('settingsSave').disabled = true;
  renderSettingsNav();
  renderSettingsSection();
  const dlg = document.getElementById('settingsDialog');
  if (!dlg.open) dlg.showModal();
}

/* ===== 对话框 ===== */
function dialog(title, html) {
  document.getElementById('dialogTitle').textContent = title;
  document.getElementById('dialogBody').innerHTML = html;
  const dlg = document.getElementById('dialog');
  if (!dlg.open) dlg.showModal();
}

function dialogNode(title, nodes) {
  document.getElementById('dialogTitle').textContent = title;
  const body = document.getElementById('dialogBody');
  body.innerHTML = '';
  for (const n of nodes) if (n) body.append(n);
  const dlg = document.getElementById('dialog');
  if (!dlg.open) dlg.showModal();
}

function openAdvDialog() {
  const wrap = el('div', 'adv-form');
  const mk = (labelText, value, placeholder) => {
    const lab = el('label', 'field');
    lab.append(el('span', 'ct-label', labelText));
    const inp = el('input', 'ct-input');
    inp.value = value || '';
    inp.placeholder = placeholder || '';
    lab.append(inp);
    wrap.append(lab);
    return inp;
  };
  const who = mk('发送者', S.adv.who, '按发送者昵称包含匹配');
  const note = mk('备注关键词', S.adv.note, '按你写的备注内容匹配');
  const row = el('div', 'adv-dates');
  const mkDate = (labelText, value) => {
    const lab = el('label', 'field');
    lab.append(el('span', 'ct-label', labelText));
    const inp = el('input', 'ct-input');
    inp.type = 'date';
    inp.value = value || '';
    lab.append(inp);
    row.append(lab);
    return inp;
  };
  const from = mkDate('开始日期', S.adv.date_from);
  const to = mkDate('结束日期', S.adv.date_to);
  wrap.append(row);
  const acts = el('div', 'adv-actions');
  const apply = el('button', 'ct-btn ct-btn-primary', '应用筛选');
  apply.onclick = () => {
    S.adv = { who: who.value.trim(), note: note.value.trim(), date_from: from.value, date_to: to.value };
    S.hitCursor = null;
    S.offset = 0;
    document.getElementById('dialog').close();
    paint();
  };
  const clear = el('button', 'ct-btn', '清空条件');
  clear.onclick = () => {
    S.adv = { who: '', note: '', date_from: '', date_to: '' };
    S.hitCursor = null;
    S.offset = 0;
    document.getElementById('dialog').close();
    paint();
  };
  acts.append(apply, clear);
  wrap.append(acts);
  wrap.append(el('div', 'ct-hint', '发送者、备注和日期范围会与顶栏的群/时间/最低分/关键词一起生效。'));
  dialogNode('高级筛选', [wrap]);
}

/* ===== 主流程 ===== */
const VIEWS = { hits: viewHits, saved: viewSaved, stream: () => viewStream(false), rules: viewRules, logs: viewLogs,
                reports: viewReports, status: viewStatus, agent: viewAgent, mcp: viewMcp, api: viewApi, media: viewMedia,
                workbench: viewWorkbench, topics: viewTopics, setup: viewSetup };
const TITLES = { hits: '精品消息', saved: '我的收藏', stream: '群消息流', rules: '监控规则', logs: '运行日志',
                 reports: '报表与诊断', status: '运行状态', agent: 'CT-Agent', mcp: 'MCP & Skills', api: '本机 API',
                 media: '图片墙', workbench: '打分工作台', topics: '专题日报', setup: '首次向导' };

/* 选中项背后的白色胶囊按 offsetTop 平移，复刻宿主 Tabs.Indicator 的滑动效果 */
function moveIndicator() {
  const tabs = [...document.querySelectorAll('.nav-tab')];
  const cur = tabs.find(b => b.dataset.view === S.view);
  const ind = document.getElementById('navIndicator');
  if (cur && ind) ind.style.translate = `0 ${cur.offsetTop}px`;
}

let painting = false;
let paintPending = false;
let paintGeneration = 0;
function markView() {
  document.getElementById('viewTitle').textContent =
    TITLES[S.view] || (pluginViews().find(x => x.key === S.view) || {}).label || S.view;
  for (const b of document.querySelectorAll('.nav-tab')) b.classList.toggle('active', b.dataset.view === S.view);
  moveIndicator();
}
async function paint() {
  if (painting) { paintPending = true; return; }
  painting = true;
  const generation = ++paintGeneration;
  try {
    do {
      paintPending = false;
      markView();
      const showSessions = (S.view === 'hits' || S.view === 'saved' || S.view === 'stream');
      document.getElementById('sessionList').style.display = showSessions ? '' : 'none';
      document.getElementById('titleActions').innerHTML = '';
      document.getElementById('agentDrawer').classList.remove('open');
      if (showSessions) renderSessions();
      else document.getElementById('sessionItems').innerHTML = '';
      const view = S.view;
      const fn = VIEWS[view] || viewPlugin;
      try {
        await fn(view);
        if (generation !== paintGeneration && paintPending) break;
      } catch (e) {
        if (generation === paintGeneration && !paintPending) {
          V.innerHTML = '';
          V.append(el('div', 'ct-empty err', '加载失败：' + (e && e.message ? e.message : e)));
        }
      }
    } while (paintPending);
  } finally {
    painting = false;
  }
}

async function boot() {
  void jget('/api/status').then((status) => {
    S.status = status;
    renderChips();
  }).catch(() => {});
  // allSettled：三个请求里任何一个被本机回环吃掉，都不该连累另外两个
  const settled = await Promise.allSettled([
    jget('/api/config'), jget('/api/groups'), jget('/api/plugins'),
  ]);
  const cfg = settled[0].status === 'fulfilled' ? settled[0].value : null;
  const groups = settled[1].status === 'fulfilled' ? settled[1].value : S.groups;
  const plugins = settled[2].status === 'fulfilled' ? settled[2].value : [];
  if (!cfg) throw new Error('没拿到监控配置');
  S.cfg = cfg;
  S.min = cfg.score_min;
  S.groups = groups;
  S.plugins = plugins;
  renderPluginTabs();
  const gq = +(new URLSearchParams(location.search).get('group') || 0);
  if (gq && S.groups.some(g => g.code === gq)) S.group = gq;
  const hp = location.hash.slice(1);
  if (TITLES[hp] || (hp.startsWith('plugin:') && pluginViews().some(v => v.key === hp))) S.view = hp;
  if (!hp && localStorage.getItem('qqsetupdismiss') !== '1') {
    try {
      const setup = await jget('/api/setup?probe=0');
      if (setup && !setup.ok) S.view = 'setup';
    } catch (_) { /* 向导探测失败不影响主界面 */ }
  }
  renderChips();
  await paint();
  refreshUserStats().catch(() => {});
  void ensureGroupsAll().catch(() => {});
}

function go(view) {
  if (!TITLES[view] && !view.startsWith('plugin:')) return;
  S.view = view;
  S.offset = 0;
  markView();
  if (location.hash.slice(1) !== view) location.hash = view;
  paint();
}
for (const b of document.querySelectorAll('.nav-tab')) {
  b.onclick = (e) => { e.preventDefault(); go(b.dataset.view); };
}
addEventListener('hashchange', () => {
  const v = location.hash.slice(1);
  if ((TITLES[v] || v.startsWith('plugin:')) && v !== S.view) go(v);
});
document.getElementById('refreshBtn').onclick = boot;
document.getElementById('settingsBtn').onclick = openSettings;
document.getElementById('sessionSearch').oninput = () => renderSessions();

function setSidebar(collapsed) {
  const sb = document.getElementById('sidebar');
  sb.classList.toggle('collapsed', collapsed);
  document.querySelector('#collapseBtn svg').style.transform = collapsed ? 'rotate(180deg)' : '';
  requestAnimationFrame(moveIndicator);
}
document.getElementById('collapseBtn').onclick = () => {
  const collapsed = !document.getElementById('sidebar').classList.contains('collapsed');
  setSidebar(collapsed);
  localStorage.setItem('qqside', collapsed ? 'collapsed' : 'open');
};

function applyTheme(mode, persist) {
  const dark = mode === 'dark' || (mode !== 'light' && matchMedia('(prefers-color-scheme:dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  if (persist !== false) localStorage.setItem('qqtheme', mode);
}
document.getElementById('themeBtn').onclick = () => {
  applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
};
// 支持 ?theme=dark 直接开深色（固定地址用），否则用上次选择，再否则跟随系统
applyTheme(new URLSearchParams(location.search).get('theme')
  || localStorage.getItem('qqtheme') || 'system', false);
if (localStorage.getItem('qqside') === 'collapsed') setSidebar(true);

document.getElementById('settingsClose').onclick = () => document.getElementById('settingsDialog').close();
document.getElementById('settingsSave').onclick = async () => {
  const btn = document.getElementById('settingsSave');
  btn.disabled = true;
  const r = await fetch('/api/config', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(setCfg || {}),
  }).then(x => x.json());
  if (r.ok) {
    S.cfg = r.cfg;
    S.min = r.cfg.score_min;
    dialog('已保存', '配置已写入 work/config.json，监控下一轮自动生效。');
    paint();
  } else {
    dialog('保存失败', `<span class="err">${r.error || '未知错误'}</span>`);
    btn.disabled = false;
  }
};
const h0 = location.hash.slice(1);
if (TITLES[h0]) S.view = h0;
const SP = new URLSearchParams(location.search);
if (SP.has('settings')) {
  if (SET_SECTIONS.some(s => s[0] === SP.get('settings'))) setSection = SP.get('settings');
  addEventListener('load', openSettings);
}
document.querySelectorAll('[data-close]').forEach(b => { b.onclick = () => document.getElementById('dialog').close(); });
const mainDialog = document.getElementById('dialog');
mainDialog.addEventListener('close', () => mainDialog.classList.remove('imgview-dialog'));
/* boot 失败过一次就永远停在空白是原来最坑的地方：这里重试到成功为止 */
(function bootTry(n) {
  Promise.resolve().then(boot).catch(() => {
    if (n < 20) setTimeout(() => bootTry(n + 1), 3000);
  });
})(0);
setInterval(async () => {
  try {
    S.status = await jget('/api/status');
    renderChips();
  } catch (_) {}
}, 5000);
setInterval(async () => {
  try {
    S.groups = await jget('/api/groups');
    if (S.view === 'hits' || S.view === 'saved' || S.view === 'stream') renderSessions();
  } catch (_) {}
  refreshUserStats().catch(() => {});
}, 15000);
setInterval(() => { refreshStream().catch(() => {}); }, 5000);
setInterval(() => { pollNotifications().catch(() => {}); }, 12000);
/* 丢连接由 reqRaw 的超时重试兜住。这里不要再调 paint()：反复重画会递增 hitGen/streamGen，
   把已经到达的在途响应判成过期丢掉，页面反而永远空白。 */
