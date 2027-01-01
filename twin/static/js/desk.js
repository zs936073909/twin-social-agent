/**
 * Twin 回复台（/static/js/desk.js）
 *
 * 设计目标：把「她发来消息 → Twin 问你这条想怎么回 → 你告诉它 → 它拟一版 → 你点确认 → 微信发出」
 * 做成一条对话流。只依赖 /api/desk 轻量快照与既有的 draft / generate / send 接口，
 * 不改引擎语义：确认模式下永远不会自动发送。
 */
const $ = (sel) => document.querySelector(sel);

const S = {
  token: '',
  wxid: '',
  mode: 'confirm',
  wechatLive: false,
  inboundTotal: 0,
  contacts: [],
  thread: [],
  draft: null,
  draftId: '',
  draftText: '',
  pending: null,
  working: false,
  sending: false,
  logs: {},        // wxid -> [{ k: 'ask'|'you'|'twin'|'ok'|'err'|'info', text, time }]
  baseline: {},    // wxid -> 已向用户播报过的最大入站消息 id
  inited: {},      // wxid -> 该联系人是否已初始化基线
  lastSig: '',
  lastPoll: 0,
  polling: false,
  alive: true,
};

const QUICK = [
  { label: '你先拟一版', act: 'draft' },
  { label: '换一版', act: 'regen' },
  { label: '再自然点', text: '再自然一点，像平时说话那样，别像客服' },
  { label: '短一点', text: '短一点，别写太满，最多两句' },
  { label: '别太热情', text: '收着点，别太热情，平淡一点' },
  { label: '问问我再发', act: 'focus', text: '' },
];

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function fmtTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const now = new Date();
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  if (d.toDateString() === now.toDateString()) return hm;
  return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

function dayKey(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
}

function dayLabel(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const same = d.toDateString() === now.toDateString();
  if (same) return '今天';
  const y = new Date(now.getTime() - 86400000);
  if (d.toDateString() === y.toDateString()) return '昨天';
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
}

async function api(path, body) {
  const opt = { method: body ? 'POST' : 'GET', headers: {} };
  if (S.token) opt.headers['X-Twin-Token'] = S.token;
  if (body) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  let data = null;
  try { data = await r.json(); } catch (e) { data = { ok: false, error: `HTTP ${r.status}` }; }
  if (!r.ok && data && data.ok === undefined) data.ok = false;
  if (data && data.ok === undefined && r.status >= 400) data.ok = false;
  return data || {};
}

function logs(wxid) {
  if (!S.logs[wxid]) S.logs[wxid] = [];
  return S.logs[wxid];
}

function pushLog(wxid, k, text) {
  logs(wxid).push({ k, text, time: Date.now() / 1000 });
}

/* ---------------- 侧栏 ---------------- */
function renderContacts() {
  const el = $('#contacts');
  const list = S.contacts || [];
  if (!list.length) {
    el.innerHTML = '<div class="empty" style="padding:26px 10px;font-size:12px">还没有监听的联系人<br>去「高级控制台」加一个白名单好友</div>';
    return;
  }
  el.innerHTML = list.map((c) => {
    const on = c.wxid === S.wxid;
    const hasDraft = on && !!S.draft;
    let badge = '';
    if (hasDraft) badge = '<span class="badge">待确认</span>';
    else if (c.pending_count > 0) badge = `<span class="badge">${c.pending_count}</span>`;
    return `<div class="ct ${on ? 'on' : ''}" data-wxid="${esc(c.wxid)}" role="button" tabindex="0">
      <div class="av">${esc(c.initial || '?')}</div>
      <div class="meta">
        <div class="name"><b>${esc(c.label)}</b><time>${esc(fmtTime(c.last_time))}</time></div>
        <div class="prev">${esc(c.last_text || '（还没有消息）')}</div>
      </div>
      ${badge}
    </div>`;
  }).join('');
}

function renderHeader() {
  const c = (S.contacts || []).find((x) => x.wxid === S.wxid);
  $('#roomTitle').textContent = c ? c.label : '回复台';
  const bits = [];
  if (S.wechatLive) bits.push('微信已连接 · 自动监听中');
  else bits.push('未检测到微信窗口（只读本地库，不会发送）');
  if (S.pending && S.pending.count) bits.push(`她连发了 ${S.pending.count} 条等你回`);
  $('#roomSub').textContent = bits.join(' · ') || '…';

  const dot = $('#liveDot');
  dot.className = 'dot ' + (S.wechatLive ? 'on' : 'warn');
  $('#liveText').textContent = S.wechatLive ? '微信已连接 · 自动同步' : '微信未就绪 · 仅本地同步';
  $('#chipMode').textContent = S.mode === 'confirm' ? '确认模式 · 只出草稿' : '自动模式';
  $('#chipMode').className = 'chip ' + (S.mode === 'confirm' ? '' : 'green');
  $('#chipCount').textContent = `已识别微信消息 ${S.inboundTotal} 条`;
}

/* ---------------- 消息流 ---------------- */
function askText(msgs) {
  const items = msgs.map((m) => m.content || `[${m.msg_type}]`).filter(Boolean);
  if (!items.length) return '她发来一条新消息。这条你想怎么回？';
  if (items.length === 1) return `她发来：「${items[0]}」\n\n这条你想怎么回？告诉我你的意思，我来拟；也可以让我先拟一版。`;
  return `她连发了 ${items.length} 条：\n${items.map((x, i) => `${i + 1}. ${x}`).join('\n')}\n\n这条你想怎么回？`;
}

function row(kind, label, text, time) {
  // kind: them | me | twin | you
  const av = kind === 'them' ? `<div class="av2 them">${esc((label || '她').slice(0, 1))}</div>`
    : kind === 'twin' ? '<div class="av2 twin">T</div>' : '';
  const who = kind === 'them' ? (label || '她') : kind === 'twin' ? 'Twin' : kind === 'me' ? '我（微信里回的）' : '你 → Twin';
  const cls = kind === 'twin' ? 'twin' : kind === 'you' ? 'you' : kind === 'me' ? 'me' : 'them';
  const meta = `<div class="meta-line"><span>${esc(who)}</span><span>${esc(fmtTime(time))}</span></div>`;
  return `<div class="row ${cls}">${av}<div class="col">${meta}<div class="bubble">${esc(text)}</div></div></div>`;
}

function draftCard(d) {
  const label = d.kind === 'proactive' ? '主动开场版' : '回复草稿';
  return `<div class="draft" id="draftCard">
    <div class="draft-head"><b>Twin 拟的${label === '主动开场版' ? '开场' : '回复'}</b><span>可以直接改字</span><span class="kind">${d.local ? '手动版（未经模型校验）' : esc(label)}</span></div>
    <textarea id="draftText" spellcheck="false" placeholder="在这里改，或直接在下面告诉 Twin 怎么改">${esc(S.draftText)}</textarea>
    <div class="draft-actions">
      <span class="draft-note">${d.photo_action && d.photo_action !== 'none' ? '附带照片策略：' + esc(d.photo_action) : '确认后才会真的从微信发出'}</span>
      <button class="btn" type="button" data-act="regen">换一版</button>
      <button class="btn" type="button" data-act="dismiss">先不用</button>
      <button class="btn ok" type="button" data-act="confirm" ${S.sending ? 'disabled' : ''}>${S.sending ? '正在发出…' : '确认发送'}</button>
    </div>
  </div>`;
}

function feedSignature() {
  const t = S.thread || [];
  const lastIds = t.slice(-3).map((m) => m.id).join(',');
  const lg = logs(S.wxid);
  const lastLog = lg.length ? lg[lg.length - 1].text.slice(0, 20) : '';
  return [S.wxid, t.length, lastIds, lg.length, lastLog, S.draftId, S.working ? 1 : 0, S.sending ? 1 : 0, (S.contacts || []).length].join('|');
}

function renderFeed(force) {
  const sig = feedSignature();
  if (!force && sig === S.lastSig) return;
  S.lastSig = sig;
  const feed = $('#feed');
  const keepBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 160 || force;
  const c = (S.contacts || []).find((x) => x.wxid === S.wxid);
  const name = c ? c.label : '她';
  const parts = [];
  let lastDay = '';

  for (const m of S.thread || []) {
    const day = dayKey(m.created_at || 0);
    if (day && day !== lastDay) {
      parts.push(`<div class="day">${esc(dayLabel(m.created_at || 0))}</div>`);
      lastDay = day;
    }
    if (m.is_recalled) { parts.push('<div class="sys">（对方撤回了一条消息）</div>'); continue; }
    const text = (m.content || '').trim() || `[${m.msg_type || '消息'}]`;
    if (m.direction === 'in') parts.push(row('them', name, text, m.created_at));
    else if (m.direction === 'out_owner') parts.push(row('me', '我', text, m.created_at));
    else if (m.direction === 'out_twin') parts.push(row('twin', 'Twin', text, m.created_at));
  }

  for (const e of logs(S.wxid)) {
    if (e.k === 'ask') {
      parts.push(`<div class="row twin ask"><div class="av2 twin">T</div><div class="col">
        <div class="meta-line"><span>Twin</span><span>${esc(fmtTime(e.time))}</span></div>
        <div class="bubble">${esc(e.text)}<div class="ask-actions">
          <button class="btn sm" type="button" data-act="draft">你先拟一版</button>
          <button class="btn sm" type="button" data-act="focus">我来告诉你怎么回</button>
        </div></div></div></div>`);
    } else if (e.k === 'you') {
      parts.push(row('you', '你', e.text, e.time));
    } else if (e.k === 'twin') {
      parts.push(row('twin', 'Twin', e.text, e.time));
    } else if (e.k === 'ok') {
      parts.push(`<div class="sys">✓ ${esc(e.text)}</div>`);
    } else if (e.k === 'err') {
      parts.push(`<div class="err-tip">${esc(e.text)}</div>`);
    } else {
      parts.push(`<div class="sys">${esc(e.text)}</div>`);
    }
  }

  if (S.draft) parts.push(draftCard(S.draft));
  if (S.working) {
    parts.push(`<div class="row twin"><div class="av2 twin">T</div><div class="col">
      <div class="meta-line"><span>Twin</span><span>正在想怎么回…</span></div>
      <div class="bubble"><span class="typing"><i></i><i></i><i></i></span></div></div></div>`);
  }

  if (!parts.length) {
    parts.push(`<div class="empty"><b>这里还很安静</b>${name} 发来新消息时，Twin 会在这条对话里问你「这条想怎么回」。<br>你也可以直接在下面告诉它你想怎么讲。</div>`);
  }

  feed.innerHTML = `<div class="feed-in">${parts.join('')}</div>`;
  if (keepBottom) requestAnimationFrame(() => { feed.scrollTop = feed.scrollHeight; });
  const ta = $('#draftText');
  if (ta) {
    ta.addEventListener('input', () => {
      S.draftText = ta.value;
      ta.style.height = 'auto';
      ta.style.height = Math.min(200, ta.scrollHeight + 2) + 'px';
    });
    ta.style.height = 'auto';
    ta.style.height = Math.min(200, ta.scrollHeight + 2) + 'px';
  }
}

function renderAll(force) {
  renderContacts();
  renderHeader();
  renderFeed(force);
  renderQuick();
}

function renderQuick() {
  $('#quick').innerHTML = QUICK
    .filter((q) => !(q.act === 'regen' && !S.draft))
    .map((q) => `<button class="qbtn" type="button" data-q="${esc(q.act)}" data-text="${esc(q.text || '')}">${esc(q.label)}</button>`)
    .join('');
}

/* ---------------- 轮询 ---------------- */
function processData(d) {
  if (!d || d.ok === false && !d.contacts) return;
  if (d.wxid && S.wxid && d.wxid !== S.wxid) return; // 切换联系人后的过期响应，整包丢弃
  S.mode = d.mode || S.mode;
  S.wechatLive = !!d.wechat_live;
  S.inboundTotal = Number(d.inbound_total || 0);
  S.contacts = d.contacts || [];
  S.thread = d.thread || [];
  S.pending = d.pending || null;
  if (!S.wxid) S.wxid = d.wxid || (S.contacts[0] && S.contacts[0].wxid) || '';

  // 草稿同步：只有服务端草稿换了 id 才覆盖编辑框内容
  if (d.draft) {
    if (d.draft.draft_id !== S.draftId) {
      S.draft = d.draft;
      S.draftId = d.draft.draft_id;
      S.draftText = d.draft.text || '';
    } else {
      S.draft = d.draft;
    }
  } else if (S.draftId && !S.draft?.local) {
    S.draft = null;
    S.draftId = '';
    S.draftText = '';
  }

  if (!S.wxid) return;

  // 入站消息播报：首轮只建基线；若启动时已有待回消息也向用户提问
  const inbound = S.thread.filter((m) => m.direction === 'in');
  const maxIn = inbound.length ? inbound[inbound.length - 1].id : 0;
  if (!S.inited[S.wxid]) {
    S.inited[S.wxid] = true;
    S.baseline[S.wxid] = maxIn;
    if (S.pending && S.pending.count && inbound.length) {
      pushLog(S.wxid, 'ask', askText([inbound[inbound.length - 1]]));
    }
  } else if (maxIn > (S.baseline[S.wxid] || 0)) {
    const fresh = inbound.filter((m) => m.id > (S.baseline[S.wxid] || 0));
    S.baseline[S.wxid] = maxIn;
    if (fresh.length) {
      pushLog(S.wxid, 'ask', askText(fresh));
      S.draft = null; S.draftId = ''; S.draftText = ''; // 新消息到了，旧草稿作废
    }
  }
  renderAll(false);
}

async function poll() {
  if (S.polling || !S.alive) return;
  S.polling = true;
  try {
    const q = S.wxid ? `?wxid=${encodeURIComponent(S.wxid)}` : '';
    const d = await api('/api/desk' + q);
    S.lastPoll = Date.now();
    if (d && d.contacts) processData(d);
  } catch (e) {
    // 服务暂不可达：保留画面，稍后重试
  } finally {
    S.polling = false;
  }
}

function loop() {
  if (!S.alive) return;
  poll().finally(() => setTimeout(loop, 2000));
}

/* ---------------- 动作 ---------------- */
function setWorking(v) {
  S.working = v;
  $('#input').disabled = v;
  $('#sendBtn').disabled = v;
  $('#sendBtn').textContent = v ? 'Twin 在想…' : '交给 Twin';
}

function draftIntro(d) {
  if (d.is_proactive) return '我主动拟了一版开场，你看行不行：';
  return d.instruction ? '按你说的拟好了，你看这版行不行：' : '我先拟了一版，你看行不行：';
}

async function generate(instruction, regenerate) {
  if (!S.wxid || S.working) return;
  const wxid = S.wxid;
  const ins = (instruction || '').trim();
  if (ins) pushLog(wxid, 'you', ins);
  else if (regenerate) pushLog(wxid, 'you', '换一版，换个说法。');
  setWorking(true);
  renderAll(false);
  try {
    const r = await api('/api/draft/generate', { wxid, kind: 'reply', instruction: ins, regenerate: !!regenerate });
    if (r.ok && r.draft) {
      S.draft = r.draft;
      S.draftId = r.draft.draft_id;
      S.draftText = r.draft.text || '';
      pushLog(wxid, 'twin', draftIntro(r.draft));
    } else if (r.ok && r.status === 'escalated_preview') {
      const why = r.escalate_reason ? `：${r.escalate_reason}` : '';
      pushLog(wxid, 'twin', `这条我没敢替你拟（${r.escalate_kind || '底线拦截'}${why}）。\n要是你自己想好了，直接把话写进下面输入框发给我，我照样能帮你发。`);
      if (r.draft_for_owner) {
        S.draft = { draft_id: '', local: true, kind: 'reply', is_proactive: false, text: r.draft_for_owner, photo_action: r.photo_action || 'none' };
        S.draftText = r.draft_for_owner;
      }
    } else if (r.ok && r.status === 'waiting_fact_preview') {
      pushLog(wxid, 'twin', `我想先确认一件事：${r.missing_fact_question || ''}\n你可以在下面直接告诉我，或者去高级控制台补一条事实。`);
    } else if (r.ok && r.draft_for_owner) {
      S.draft = { draft_id: '', local: true, kind: 'reply', is_proactive: false, text: r.draft_for_owner, photo_action: r.photo_action || 'none' };
      S.draftText = r.draft_for_owner;
      pushLog(wxid, 'twin', '先给你一个版本，你看看：');
    } else {
      pushLog(wxid, 'err', r.error || '没生成出来，可能是模型接口暂时不通，稍后再试一次。');
    }
  } catch (e) {
    pushLog(wxid, 'err', '请求失败：' + (e && e.message ? e.message : e));
  } finally {
    setWorking(false);
    await poll();
    renderAll(true);
  }
}

async function confirmSend() {
  if (!S.wxid || S.sending) return;
  const wxid = S.wxid;
  const text = (S.draftText || '').trim();
  if (!text) { pushLog(wxid, 'err', '草稿是空的，先写点内容或让我拟一版。'); renderAll(true); return; }
  S.sending = true;
  renderAll(true);
  try {
    const r = await api('/api/draft/send', {
      wxid,
      text,
      draft_id: S.draftId || '',
      is_proactive: !!(S.draft && S.draft.is_proactive),
    });
    if (r.ok) {
      pushLog(wxid, 'ok', r.deduped ? '这条刚才已经发过了，没有重复发送' : '已通过微信发出');
      S.draft = null; S.draftId = ''; S.draftText = '';
    } else if (r.code === 'stale_draft' || r.code === 'stale_thread') {
      pushLog(wxid, 'err', r.error || '对话有新变化，已经帮你刷新，请再确认一次。');
    } else {
      pushLog(wxid, 'err', '没发出去：' + (r.error || r.code || '未知原因'));
    }
  } catch (e) {
    pushLog(wxid, 'err', '发送请求失败：' + (e && e.message ? e.message : e));
  } finally {
    S.sending = false;
    await poll();
    renderAll(true);
  }
}

async function dismissDraft() {
  if (!S.wxid) return;
  const wxid = S.wxid;
  try {
    await api('/api/draft/dismiss', { wxid, clear_pending: false });
    pushLog(wxid, 'info', '这版先不用，草稿已清掉。');
  } catch (e) { /* ignore */ }
  S.draft = null; S.draftId = ''; S.draftText = '';
  await poll();
  renderAll(true);
}

function submitInstruction() {
  const ta = $('#input');
  const text = (ta.value || '').trim();
  if (!text) { ta.focus(); return; }
  ta.value = ''; ta.style.height = 'auto';
  generate(text, false);
}

function switchContact(wxid) {
  if (!wxid || wxid === S.wxid) return;
  S.wxid = wxid;
  S.draft = null; S.draftId = ''; S.draftText = '';
  S.lastSig = '';
  $('#feed').innerHTML = '';
  renderAll(true);
  poll();
}

/* ---------------- 绑定 ---------------- */
function bind() {
  $('#contacts').addEventListener('click', (e) => {
    const ct = e.target.closest('.ct');
    if (ct) switchContact(ct.dataset.wxid);
  });
  $('#contacts').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const ct = e.target.closest('.ct');
    if (ct) { e.preventDefault(); switchContact(ct.dataset.wxid); }
  });

  $('#feed').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-act]');
    if (!btn) return;
    const act = btn.dataset.act;
    if (act === 'draft') generate('', false);
    else if (act === 'regen') generate('', true);
    else if (act === 'confirm') confirmSend();
    else if (act === 'dismiss') dismissDraft();
    else if (act === 'focus') $('#input').focus();
  });

  $('#quick').addEventListener('click', (e) => {
    const b = e.target.closest('.qbtn');
    if (!b) return;
    const act = b.dataset.q;
    const text = b.dataset.text || '';
    if (act === 'draft') generate('', false);
    else if (act === 'regen') generate('', true);
    else if (act === 'focus') $('#input').focus();
    else if (text) generate(text, false);
  });

  const ta = $('#input');
  ta.addEventListener('input', () => {
    ta.style.height = 'auto';
    ta.style.height = Math.min(120, ta.scrollHeight) + 'px';
  });
  ta.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      submitInstruction();
    }
  });
  $('#form').addEventListener('submit', (e) => {
    e.preventDefault();
    submitInstruction();
  });
}

async function boot() {
  bind();
  renderQuick();
  try {
    const b = await api('/api/bootstrap');
    S.token = b.token || '';
    S.version = b.version || '';
  } catch (e) {
    $('#roomSub').textContent = '连不上 Twin 面板，请确认 start.bat 已在运行';
  }
  await poll();
  // 默认选中第一个有未回/最近消息的联系人
  renderAll(true);
  loop();
}

boot();
