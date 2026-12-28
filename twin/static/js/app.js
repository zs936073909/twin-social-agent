import { createApiClient } from './api.js?v=2.3';
import { createSocialOsSlice } from './social_os.js?v=2.3';
import { fmtTime, fmtNum, playChime, pushBrowserNotification, relationLabel } from './utils.js';

function twinApp() {
  let _client = null;
  const baseApp = {
    /* ---------------- 运行态 ---------------- */
    token: '',
    booting: true,
    bootError: '',
    shutdownDone: false,
    connected: false,
    connError: '',
    polling: false,
    pollTimer: null,
    _pollSeq: 0,
    _pollAbort: null,
    _failStreak: 0,
    _inited: false,
    _seenAlertIds: new Set(),
    _seenDraftKeys: new Set(),
    _lastSocialOsSig: '',
    notifySound: true,
    notifyBrowser: false,

    view: 'persona',
    rightTab: 'dossier',
    initialRouted: false,
    curWxid: '',
    rehearseWxid: '',
    dragOver: false,
    bp: null,
    toasts: [],
    photoUrls: {},
    photoLoading: {},
    photoFailedAt: {},
    alertFacts: {},
    alertDrafts: {},
    draftTexts: {},
    draftStamp: {},
    draftInstructions: {},
    draftAttachPhoto: {},
    confirmBox: { open: false, title: '', message: '', confirmText: '确认', danger: true, _resolve: null },

    // dirty 标记防止 MCP 热整改被旧表单静默覆盖
    dirtyOwner: false,
    dirtyPolicy: false,
    dirtyTuning: false,
    dirtyDossier: false,
    dirtyPrivacy: false,

    staticMeta: { llm_presets: [], root_dir: '', python_exe: '', kb_backend: '', version: '7.0.0' },
    privacyForm: { enabled: true, mask_phone: true, mask_id_card: true, mask_bank_card: true, mask_email: false, mask_secret: true, restore_in_replies: false },
    timelineForm: { slot: 'afternoon', fact: '' },
    newLoopForm: { event: '', due_date: '', hook: '' },
    mediaCaps: null,
    feedbackData: null,

    busyStyle: false,
    busyUpload: false,
    busySearchWx: false,
    busyAddContact: false,
    busyReanalyze: false,
    busyRehearse: false,
    busyProbeAll: false,
    busyProbeId: null,
    busyFetchModels: false,
    busyDraftProbe: false,
    busySaveProvider: false,
    busyBookUpload: false,
    busyGlobalStrategy: false,
    busyContactStrategy: '',
    busyFeedback: false,

    providerForm: { id: null, name: '', preset: 'deepseek', kind: 'chat', base_url: 'https://api.deepseek.com/v1', api_key: '', model: 'deepseek-chat', weight: 1, enabled: true },
    fetchedModels: [],
    selectedBatchModels: [],
    modelFamilyFilter: '全部',
    modelFilterKw: '',
    draftProbeRes: null,

    bookDistillWithLLM: true,
    kbTestQuery: '',
    kbTestHits: [],
    liveTuningForm: { custom_directives: '', debounce_min: '', debounce_max: '', quiet_start: '', quiet_end: '', max_daily_proactive_global: '' },

    state: {
      self_nickname: '',
      auto_enabled: false,
      mode: 'confirm',
      drafts: [],
      exit_on_window_close: true,
      readiness: { ready: false, llm_ready: false, llm_healthy_count: 0, llm_enabled_count: 0, llm_untested_count: 0, persona_ready: false, photos_ready: false, photo_count: 0, real_photo_count: 0, ai_photo_count: 0, on_demand_ai_ready: false, min_photos: 1, deficit: 1, missing: [] },
      photo_policy: { allow_on_demand_ai: true, configured: false, food_pref: '', scene_pref: '', vibe_pref: '' },
      privacy_config: { enabled: true, mask_phone: true, mask_id_card: true, mask_bank_card: true, mask_email: false, mask_secret: true, restore_in_replies: false },
      today_timeline: [],
      llm_providers: [],
      llm_pool: { total_chat: 0, enabled_chat: 0, healthy_chat: 0, cooldown_chat: 0, untested_chat: 0, unhealthy_chat: 0, enabled_image: 0, primary_name: '', primary_latency_ms: 0, routing: { strategy: 'priority', auto_probe_failed: true } },
      llm_presets: [],
      llm_usage_today: { days: 1, calls: 0, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, by_channel: [] },
      llm_usage_7d: { days: 7, calls: 0, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, by_channel: [] },
      global_strategy: {},
      live_tuning: { custom_directives: '', history: [] },
      inflight: [],
      metrics: { total_messages: 0, owner_interventions: 0, llm_calls: 0, avg_decisions_per_call: 0 },
      alerts: [],
      contacts: [],
      contact_leak_walls: [],
      pending: {},
      thread: [],
      decisions: [],
      owner_profile: {},
      style: {},
      facts: [],
      real_catalog: [],
      kb_summary: { books_count: 0, chunks_count: 0, books: [] },
      kb_backend: '',
      root_dir: '',
      python_exe: '',
      now: 0,
    },

    ownerForm: { nickname: '', city: '', occupation: '', personality: '', hobbies: '', schedule: '' },
    photoPolicyForm: { allow_on_demand_ai: true, food_pref: '', scene_pref: '', vibe_pref: '' },
    dossierForm: { persona_portrait: '', goal_expectation: '', chat_playbook: '', allow_proactive: 1, weekly_proactive_max: 2, when_to_proactive: '', when_not_proactive: '', photo_rule: '' },
    newFactText: '',
    stagedPhotos: [],

    wxSearchKw: '',
    wxSearchItems: [],
    wxTotalCount: 0,
    wxRecent30Count: 0,
    wxRecent7Count: 0,
    wxRecentDays: 30,
    addContactForm: { target: '', display: '', relation_type: 'dating', goal_expectation: '刚认识很有好感，稳步破冰建立吸引并逐步升温到能自然约见面', background: '' },

    rehearseMsg: '',
    rehearseRes: null,
    rehearsePresets: [
      { label: '情绪吐槽 · 抱持理论', msg: '今天老板当众把锅甩我头上，气死我了' },
      { label: '接梗调侃 · 张力', msg: '你推荐的店怎么都这么冷门，是不是故意装高级哈哈' },
      { label: '抛未来开环', msg: '下周四下午我要考科二了，好紧张啊' },
      { label: '周末邀约 · 硬拦截', msg: '这周六下午正好去你那边逛逛，要不一起吃顿晚饭？' },
      { label: '追问未知经历 · 防编造', msg: '对了你本科大学是在哪个城市读的来着？我都忘了' },
      { label: '求看晚饭 · 真图/生图', msg: '刚下班饿死了，发个你今天晚饭看看呀' },
    ],

    /* ---------------- 派生数据 ---------------- */
    get chatProviders() {
      return (this.state.llm_providers || []).filter(p => p.kind !== 'image');
    },
    get imageProviders() {
      return (this.state.llm_providers || []).filter(p => p.kind === 'image');
    },
    get activePresetHint() {
      const pr = (this.state.llm_presets || []).find(x => x.id === this.providerForm.preset);
      return pr ? pr.hint : '';
    },
    get filteredFetchedModels() {
      const kw = (this.modelFilterKw || '').trim().toLowerCase();
      const fam = this.modelFamilyFilter || '全部';
      let arr = this.fetchedModels || [];
      if (fam !== '全部') {
        if (fam === '免费') arr = arr.filter(m => /free|flash|mini|lite|8b|7b|9b/i.test(m));
        else arr = arr.filter(m => m.toLowerCase().includes(fam.toLowerCase()));
      }
      if (kw) arr = arr.filter(m => m.toLowerCase().includes(kw));
      return arr.slice(0, 80);
    },
    get gradedContacts() {
      const rank = { S: 5, A: 4, B: 3, C: 2, D: 1 };
      return [...this.state.contacts].sort((a, b) => {
        const ga = rank[this.contactGrade(a)] || 0;
        const gb = rank[this.contactGrade(b)] || 0;
        if (gb !== ga) return gb - ga;
        return (b.heat_score || 50) - (a.heat_score || 50);
      });
    },
    get sortedContacts() {
      return [...this.state.contacts].sort((a, b) => (b.heat_score || 50) - (a.heat_score || 50));
    },
    get activeContact() {
      return this.state.contacts.find(c => c.wxid === this.curWxid) || null;
    },
    get isContactPaused() {
      const c = this.activeContact;
      return !!(c && (c.stopped || c.takeover_until > this.state.now));
    },

    /* ---------------- 启动 / 鉴权 / 轮询 ---------------- */
    init() {
      if (this._inited) return;
      this._inited = true;
      _client = createApiClient(() => this.token);
      if (window.BiggerPicture) this.bp = window.BiggerPicture({ target: document.body });
      if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
        this.notifyBrowser = true;
      }
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && this.token && !this.shutdownDone) {
          this._failStreak = 0;
          this.scheduleNextPoll(100);
        }
      });
      window.addEventListener('beforeunload', () => {
        for (const u of Object.values(this.photoUrls || {})) {
          if (u) { try { URL.revokeObjectURL(u); } catch (_) { /* noop */ } }
        }
        if (!this.token) return;
        try {
          fetch('/api/window_closing', {
            method: 'POST',
            headers: this.authHeaders(),
            body: '{}',
            keepalive: true,
          }).catch(() => {});
        } catch (_) { /* 关窗瞬间忽略 */ }
      });
      this.boot();
    },

    async boot() {
      this.booting = true;
      this.bootError = '';
      try {
        const r = await fetch('/api/bootstrap', { cache: 'no-store', headers: { Accept: 'application/json' } });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const j = await r.json();
        if (!j || !j.token) throw new Error('响应缺少 token 字段');
        this.token = String(j.token);
        this.staticMeta = {
          llm_presets: j.llm_presets || [],
          root_dir: j.root_dir || '',
          python_exe: j.python_exe || '',
          kb_backend: j.kb_backend || '',
          version: j.version || '7.0.0',
        };
        this.state.llm_presets = this.staticMeta.llm_presets;
        this.state.root_dir = this.staticMeta.root_dir;
        this.state.python_exe = this.staticMeta.python_exe;
      } catch (e) {
        this.bootError = '无法获取访问令牌（/api/bootstrap）：' + ((e && e.message) || e);
        this.booting = false;
        this.connected = false;
        return false;
      }
      this.booting = false;
      this.startPolling();
      this.loadMediaCaps();
      this.loadFeedback();
      return true;
    },

    scheduleNextPoll(ms) {
      if (this.pollTimer) clearTimeout(this.pollTimer);
      if (this.shutdownDone) return;
      this.pollTimer = setTimeout(() => {
        if (document.hidden) {
          this.scheduleNextPoll(15000);
          return;
        }
        this.poll();
      }, ms);
    },

    startPolling() {
      if (this.pollTimer) clearTimeout(this.pollTimer);
      this.poll();
    },

    authHeaders() {
      return _client ? _client.authHeaders() : { 'Content-Type': 'application/json' };
    },

    async api(path, body, opts = {}) {
      if (!_client) _client = createApiClient(() => this.token);
      return _client.request(path, body, opts);
    },

    notify(msg, kind = 'info') {
      const id = Date.now() + Math.random();
      this.toasts.push({ id, msg, kind });
      setTimeout(() => { this.toasts = this.toasts.filter(x => x.id !== id); }, 3400);
    },

    fail(e, prefix) {
      if (e && e.name === 'AbortError') return;
      const msg = (e && e.message) || String(e);
      this.notify(prefix ? (prefix + '：' + msg) : msg, 'err');
    },

    /** 二次确认弹窗，返回 Promise<boolean> */
    askConfirm(opts) {
      return new Promise((resolve) => {
        this.confirmBox = {
          open: true,
          title: opts.title || '请确认',
          message: opts.message || '',
          confirmText: opts.confirmText || '确认',
          danger: opts.danger !== false,
          _resolve: resolve,
        };
        this.$nextTick(() => { try { this.$refs.confirmModal.showModal(); } catch (_) { /* 已打开 */ } });
      });
    },
    settleConfirm(v) {
      const box = this.confirmBox;
      if (!box._resolve) { try { this.$refs.confirmModal.close(); } catch (_) { /* noop */ } return; }
      const fn = box._resolve;
      box._resolve = null;
      box.open = false;
      try { this.$refs.confirmModal.close(); } catch (_) { /* noop */ }
      fn(!!v);
    },

    async poll(force = false) {
      if (this.shutdownDone) return;
      if (force && this._pollAbort) {
        try { this._pollAbort.abort(); } catch (_) { /* noop */ }
      }
      const seq = ++this._pollSeq;
      const abortCtrl = new AbortController();
      this._pollAbort = abortCtrl;
      const targetWxid = this.curWxid;
      this.polling = true;
      try {
        const prevLen = (this.state.thread || []).length;
        const st = await this.api(
          '/api/state' + (targetWxid ? '?wxid=' + encodeURIComponent(targetWxid) : ''),
          undefined,
          { signal: abortCtrl.signal },
        );
        if (seq !== this._pollSeq) return;
        this.connected = true;
        this.connError = '';
        this._failStreak = 0;

        st.llm_presets = this.staticMeta.llm_presets;
        st.root_dir = this.staticMeta.root_dir;
        st.python_exe = this.staticMeta.python_exe;
        if (targetWxid !== this.curWxid && (targetWxid || this.curWxid)) {
          st.thread = [];
          st.contact_leak_walls = [];
        }
        this.state = st;

        let gotNewAlert = false;
        for (const a of (st.alerts || [])) {
          if (a.draft_reply && this.alertDrafts[a.id] === undefined) this.alertDrafts[a.id] = a.draft_reply;
          if (!this._seenAlertIds.has(a.id)) {
            this._seenAlertIds.add(a.id);
            if (this.initialRouted) {
              gotNewAlert = true;
              pushBrowserNotification('Twin 需要你拍板：' + a.label, a.summary || a.kind, this.notifyBrowser);
            }
          }
        }
        let gotNewDraft = false;
        for (const d of (st.drafts || [])) {
          const dk = d.draft_id || (d.wxid + ':' + d.created_at);
          if (this.draftStamp[d.wxid] !== dk) {
            this.draftStamp[d.wxid] = dk;
            this.draftTexts[d.wxid] = d.text;
          }
          if (!this._seenDraftKeys.has(dk)) {
            this._seenDraftKeys.add(dk);
            if (this.initialRouted) {
              gotNewDraft = true;
              pushBrowserNotification('Twin 新草稿：' + d.label, d.text || '点击查看确认', this.notifyBrowser);
            }
          }
        }
        if (this.notifySound && (gotNewAlert || gotNewDraft)) playChime();

        this.syncPhotoUrls();

        if (!this.dirtyOwner && st.owner_profile) {
          this.ownerForm = { ...this.ownerForm, ...st.owner_profile };
        }
        if (!this.dirtyPolicy && st.photo_policy) {
          this.photoPolicyForm = { ...this.photoPolicyForm, ...st.photo_policy };
        }
        if (!this.dirtyPrivacy && st.privacy_config) {
          this.privacyForm = { ...this.privacyForm, ...st.privacy_config };
        }
        if (!this.dirtyTuning && st.live_tuning) {
          this.liveTuningForm = {
            custom_directives: st.live_tuning.custom_directives || '',
            debounce_min: st.live_tuning.debounce_min ?? '',
            debounce_max: st.live_tuning.debounce_max ?? '',
            quiet_start: st.live_tuning.quiet_start || '',
            quiet_end: st.live_tuning.quiet_end || '',
            max_daily_proactive_global: st.live_tuning.max_daily_proactive_global ?? '',
          };
        }

        const sig = `${(st.contacts || []).length}:${(st.alerts || []).length}:${(st.drafts || []).length}`;
        if (!this.initialRouted) {
          this.initialRouted = true;
          this._lastSocialOsSig = sig;
          if (!st.readiness.llm_ready) this.view = 'providers';
          else if (!st.readiness.persona_ready) this.view = 'persona';
          else if (!st.readiness.photos_ready) this.view = 'photos';
          else this.view = 'command';
          this.loadSocialOs(true);
        } else if (sig !== this._lastSocialOsSig) {
          this._lastSocialOsSig = sig;
          if (this.view === 'command' || this.view === 'orbit') {
            this.loadSocialOs(true);
          }
        }
        if (st.contacts.length && (!this.curWxid || !st.contacts.some(c => c.wxid === this.curWxid))) {
          this.selectContact(this.sortedContacts[0].wxid);
        } else if (!st.contacts.length && this.curWxid) {
          this.curWxid = '';
          this.state = { ...this.state, thread: [], contact_leak_walls: [] };
        }
        if (st.contacts.length && !this.rehearseWxid) this.rehearseWxid = st.contacts[0].wxid;

        if ((st.thread || []).length !== prevLen) {
          this.$nextTick(() => {
            if (this.$refs.chatScroll) this.$refs.chatScroll.scrollTop = this.$refs.chatScroll.scrollHeight;
          });
        }
      } catch (e) {
        if (e && e.name === 'AbortError') return;
        this.connected = false;
        this.connError = (e && e.message) || String(e);
        this._failStreak = Math.min(6, this._failStreak + 1);
      } finally {
        if (seq === this._pollSeq) {
          this.polling = false;
          const base = 2800;
          const delay = this._failStreak > 0 ? Math.min(30000, base * Math.pow(2, this._failStreak)) : base;
          this.scheduleNextPoll(delay);
        }
      }
    },

    /** 相册图片带鉴权头 fetch → blob URL，支持失败退避重试 */
    async syncPhotoUrls() {
      const cat = this.state.real_catalog || [];
      const alive = new Set(cat.map(p => p.path));
      for (const k of Object.keys(this.photoUrls)) {
        if (!alive.has(k)) {
          if (this.photoUrls[k]) { try { URL.revokeObjectURL(this.photoUrls[k]); } catch (_) { /* noop */ } }
          delete this.photoUrls[k];
          delete this.photoFailedAt[k];
        }
      }
      const now = Date.now();
      for (const p of cat) {
        if (this.photoUrls[p.path] || this.photoLoading[p.path]) continue;
        if (this.photoFailedAt[p.path] && now - this.photoFailedAt[p.path] < 15000) continue;
        this.photoLoading[p.path] = true;
        try {
          const r = await fetch('/api/photo/raw?path=' + encodeURIComponent(p.path), { headers: this.authHeaders(), cache: 'force-cache' });
          if (!r.ok) throw new Error('HTTP ' + r.status);
          const blob = await r.blob();
          this.photoUrls[p.path] = URL.createObjectURL(blob);
          delete this.photoFailedAt[p.path];
        } catch (e) {
          this.photoFailedAt[p.path] = Date.now();
          if (!this._photoWarned) {
            this._photoWarned = true;
            this.notify('部分相册图片加载失败（稍后将自动重试）：' + ((e && e.message) || e), 'warn');
          }
        } finally {
          delete this.photoLoading[p.path];
        }
      }
    },

    /* ---------------- 我的人格画像 ---------------- */
    appendHobby(tag) {
      const cur = (this.ownerForm.hobbies || '').trim();
      if (!cur) this.ownerForm.hobbies = tag;
      else if (!cur.includes(tag)) this.ownerForm.hobbies = cur + '、' + tag;
      this.dirtyOwner = true;
    },

    readySteps() {
      const r = this.state.readiness || {};
      return (r.llm_ready ? 1 : 0) + (r.persona_ready ? 1 : 0) + (r.photos_ready ? 1 : 0);
    },

    async saveOwnerPersona(goNext = false) {
      const f = this.ownerForm;
      if (!f.nickname.trim() || !f.personality.trim() || (!f.city.trim() && !f.occupation.trim()) || !f.hobbies.trim()) {
        this.notify('请把带 * 的四项填写完整', 'warn');
        return;
      }
      try {
        const r = await this.api('/api/owner', f);
        if (r && r.ok === false) { this.notify(r.error || '保存失败', 'err'); return; }
        this.dirtyOwner = false;
        this.notify('人格画像已保存', 'ok');
        await this.poll();
        if (goNext) this.view = 'photos';
      } catch (e) {
        this.fail(e, '人格画像保存失败');
      }
    },

    async rescanStyle() {
      this.busyStyle = true;
      try {
        await this.api('/api/owner/rescan_style', {});
        await this.poll();
        this.notify('已更新真实微信说话指纹', 'ok');
      } catch (e) {
        this.fail(e, '重扫语言指纹失败');
      } finally {
        this.busyStyle = false;
      }
    },

    async addFact() {
      const text = (this.newFactText || '').trim();
      if (!text) return;
      try {
        const r = await this.api('/api/fact', { fact: text });
        if (r && r.ok === false) { this.notify(r.error || '写入失败', 'err'); return; }
        this.newFactText = '';
        this.notify('已记入事实库', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '写入事实库失败');
      }
    },

    async deleteFact(f) {
      const ok = await this.askConfirm({ title: '删除事实条目', message: '将永久删除：' + f, confirmText: '删除' });
      if (!ok) return;
      try {
        const r = await this.api('/api/fact/delete', { fact: f });
        if (r && r.ok === false) { this.notify(r.error || '删除失败', 'err'); return; }
        this.notify('已删除该事实', 'info');
        await this.poll();
      } catch (e) {
        this.fail(e, '删除事实失败');
      }
    },

    /* ---------------- 逐张独立标注照片 ---------------- */
    stageFiles(fileList) {
      const files = Array.from(fileList || []).filter(f => f.type.startsWith('image/'));
      if (!files.length) { this.notify('请选择图片文件', 'warn'); return; }
      for (const f of files) {
        const stem = f.name.replace(/\.[^.]+$/, '');
        const guessCat = /景|云|街|路|雨|夜|天|公园/.test(stem) ? 'scenery' : (/猫|狗|桌|书|健身|球/.test(stem) ? 'hobby' : 'food');
        this.stagedPhotos.push({
          id: Date.now() + Math.random(),
          file: f,
          previewUrl: URL.createObjectURL(f),
          caption: /^(IMG_|Screenshot|mmexport|微信图片_|wx_camera_|\d{6,})/i.test(stem) ? '' : stem,
          category: guessCat,
          time_fit: 'any',
        });
      }
    },
    removeStaged(id) {
      const item = this.stagedPhotos.find(x => x.id === id);
      if (item) URL.revokeObjectURL(item.previewUrl);
      this.stagedPhotos = this.stagedPhotos.filter(x => x.id !== id);
    },
    async clearStaged() {
      if (!this.stagedPhotos.length) return;
      const ok = await this.askConfirm({
        title: '清空待入库照片',
        message: '将丢弃已选中的 ' + this.stagedPhotos.length + ' 张照片及其标注，不会入库。',
        confirmText: '清空',
      });
      if (!ok) return;
      this.stagedPhotos.forEach(x => URL.revokeObjectURL(x.previewUrl));
      this.stagedPhotos = [];
    },
    readDataUrl(file) {
      return new Promise((res, rej) => {
        const r = new FileReader();
        r.onload = () => res(r.result);
        r.onerror = rej;
        r.readAsDataURL(file);
      });
    },
    async uploadAllStaged() {
      if (!this.stagedPhotos.length) return;
      for (let i = 0; i < this.stagedPhotos.length; i++) {
        if (!this.stagedPhotos[i].caption.trim()) {
          this.notify('请先给第 ' + (i + 1) + ' 张照片写明是什么图', 'warn');
          return;
        }
      }
      this.busyUpload = true;
      let okCount = 0;
      const remaining = [];
      try {
        for (let i = 0; i < this.stagedPhotos.length; i++) {
          const sp = this.stagedPhotos[i];
          try {
            const b64 = await this.readDataUrl(sp.file);
            const r = await this.api('/api/photo/upload', {
              filename: sp.file.name,
              b64,
              category: sp.category,
              time_fit: sp.time_fit,
              caption: sp.caption.trim(),
            });
            if (r && r.ok === false) throw new Error(r.error || '入库失败');
            URL.revokeObjectURL(sp.previewUrl);
            okCount += 1;
          } catch (err) {
            remaining.push(sp);
            this.fail(err, `第 ${i + 1} 张「${sp.file.name}」上传失败`);
          }
        }
        this.stagedPhotos = remaining;
        if (okCount > 0) {
          this.notify(`已逐张入库 ${okCount} 张真实照片` + (remaining.length ? `（${remaining.length} 张待重试）` : ''), remaining.length ? 'warn' : 'ok');
          await this.poll(true);
        }
      } finally {
        this.busyUpload = false;
      }
    },

    async savePhotoPolicy() {
      try {
        const r = await this.api('/api/photo/policy', this.photoPolicyForm);
        if (r && r.ok === false) { this.notify(r.error || '保存失败', 'err'); return; }
        this.dirtyPolicy = false;
        this.notify('已保存即时按需生图策略（聊天中按场景实时生成，不预生冗余图）', 'ok');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '保存生图偏好失败');
      }
    },

    async deletePhoto(path) {
      const p = (this.state.real_catalog || []).find(x => x.path === path);
      const ok = await this.askConfirm({
        title: '删除相册照片',
        message: '将永久删除：' + ((p && p.caption) || path),
        confirmText: '删除',
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/photo/delete', { path });
        if (r && r.ok === false) { this.notify(r.error || '删除失败', 'err'); return; }
        this.notify('已移除照片', 'info');
        await this.poll();
      } catch (e) {
        this.fail(e, '删除照片失败');
      }
    },

    openLightbox(index) {
      if (!this.bp) return;
      const items = (this.state.real_catalog || []).map(p => ({
        img: this.photoUrls[p.path] || ('/api/photo/raw?path=' + encodeURIComponent(p.path) + (this.token ? '&token=' + encodeURIComponent(this.token) : '')),
        caption: '[' + (p.source === 'ai_fill' ? '即时生成' : '本人真图') + '] ' + p.caption,
        width: 1024,
        height: 1024,
      }));
      this.bp.open({ items, position: index });
    },

    /* ---------------- 知识库 ---------------- */
    async uploadBookFile(ev) {
      const f = ev.target.files[0];
      if (!f) return;
      this.busyBookUpload = true;
      try {
        const isBinary = /\.(docx|pdf)$/i.test(f.name);
        const payload = { filename: f.name, distill: !!this.bookDistillWithLLM };
        if (isBinary) payload.b64 = await this.readDataUrl(f);
        else payload.content = await f.text();
        const r = await this.api('/api/kb/upload_book', payload);
        if (!r.ok) { this.notify(r.error || '导入失败', 'err'); return; }
        this.notify('《' + r.file + '》入库成功（+' + r.added_chunks + ' 段）· ' + r.note, 'ok');
        ev.target.value = '';
        await this.poll();
      } catch (e) {
        this.fail(e, '导入书籍失败');
      } finally {
        this.busyBookUpload = false;
      }
    },

    async deleteBook(file) {
      const ok = await this.askConfirm({
        title: '移除自定义知识文件',
        message: '将从向量库移除：' + file + '（内置经典著作不受影响）',
        confirmText: '移除',
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/kb/delete_book', { file });
        if (r.ok) {
          this.notify('已移除自定义知识文件并刷新向量缓存', 'info');
          await this.poll();
        } else {
          this.notify(r.error || '移除失败', 'err');
        }
      } catch (e) {
        this.fail(e, '移除知识文件失败');
      }
    },

    async runKbSearch() {
      if (!this.kbTestQuery.trim()) return;
      try {
        const r = await this.api('/api/kb/search', { query: this.kbTestQuery.trim() });
        this.kbTestHits = r.hits || [];
        if (!this.kbTestHits.length) this.notify('未召回到相关理论片段', 'warn');
      } catch (e) {
        this.fail(e, '向量检索失败');
      }
    },

    /* ---------------- 高维战略总览 & 方案 A 实时热整改 ---------------- */
    contactGrade(c) {
      return c?.strategy_report?.grade || c?.telemetry?.baseline_grade || 'B';
    },
    radarPoints(c) {
      const ax = c?.strategy_report?.five_axes || c?.telemetry?.five_axes || { attraction: 50, comfort: 50, reciprocity: 50, timing: 50, tension: 50 };
      const vals = [ax.attraction || 50, ax.comfort || 50, ax.reciprocity || 50, ax.timing || 50, ax.tension || 50];
      const cx = 90, cy = 82, R = 60;
      return vals.map((v, i) => {
        const ang = (-90 + i * 72) * Math.PI / 180;
        const r = R * Math.max(0.12, Math.min(1.0, Number(v) / 100));
        return (cx + r * Math.cos(ang)).toFixed(1) + ',' + (cy + r * Math.sin(ang)).toFixed(1);
      }).join(' ');
    },
    async runContactStrategy(wxid) {
      this.busyContactStrategy = wxid;
      try {
        const r = await this.api('/api/analysis/contact', { wxid });
        if (!r.ok) { this.notify(r.error || '诊断失败', 'err'); return; }
        this.notify('高维诊断完成：' + r.report?.grade + ' 级 · ' + r.report?.archetype, 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '单人高维诊断失败');
      } finally {
        this.busyContactStrategy = '';
      }
    },
    async runGlobalStrategy() {
      this.busyGlobalStrategy = true;
      try {
        const r = await this.api('/api/analysis/global', {});
        if (!r.ok) { this.notify(r.error || '全局诊断失败', 'err'); return; }
        this.notify('全局高维多线战略沙盘已更新', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '全局诊断失败');
      } finally {
        this.busyGlobalStrategy = false;
      }
    },
    async saveLiveTuning() {
      try {
        const r = await this.api('/api/agent/tune', { ...this.liveTuningForm, actor: 'owner', note: '控制台热更新个性化指令与节奏' });
        if (!r.ok) { this.notify(r.error || '保存失败', 'err'); return; }
        this.dirtyTuning = false;
        this.notify('已热生效，下一条消息即按新指令执行', 'ok');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '热整改保存失败');
      }
    },

    /* ---------------- 模型供应商 / 中转站管理与多选批量入池 ---------------- */
    openProviderModal(existing = null, defaultKind = 'chat') {
      this.fetchedModels = [];
      this.selectedBatchModels = [];
      this.modelFamilyFilter = '全部';
      this.modelFilterKw = '';
      this.draftProbeRes = null;
      if (existing) {
        this.providerForm = {
          id: existing.id,
          name: existing.name || '',
          preset: existing.preset || 'custom',
          kind: existing.kind || defaultKind,
          base_url: existing.base_url || '',
          api_key: '',
          model: existing.model || '',
          weight: existing.weight || 1,
          enabled: !!existing.enabled,
        };
      } else {
        const pr = (this.state.llm_presets || []).find(x => x.id === (defaultKind === 'image' ? 'siliconflow' : 'deepseek'))
          || { id: 'custom', base_url: '', default_model: '', default_image_model: '' };
        this.providerForm = {
          id: null,
          name: '',
          preset: pr.id,
          kind: defaultKind,
          base_url: pr.base_url || '',
          api_key: '',
          model: defaultKind === 'image' ? (pr.default_image_model || '') : (pr.default_model || ''),
          weight: 1,
          enabled: true,
        };
      }
      this.$refs.providerModal.showModal();
    },
    toggleBatchModel(m) {
      if (this.selectedBatchModels.includes(m)) {
        this.selectedBatchModels = this.selectedBatchModels.filter(x => x !== m);
      } else {
        this.selectedBatchModels = [...this.selectedBatchModels, m];
        if (!this.providerForm.model) this.providerForm.model = m;
      }
    },
    selectFilteredModels() {
      const top = this.filteredFetchedModels.slice(0, 6);
      const set = new Set([...this.selectedBatchModels, ...top]);
      this.selectedBatchModels = Array.from(set);
      if (this.selectedBatchModels.length && !this.providerForm.model) this.providerForm.model = this.selectedBatchModels[0];
    },
    applyPreset(pr) {
      this.providerForm.preset = pr.id;
      this.providerForm.base_url = pr.base_url;
      if (!this.providerForm.id || !this.providerForm.model) {
        this.providerForm.model = this.providerForm.kind === 'image' ? (pr.default_image_model || '') : (pr.default_model || '');
      }
      if (!this.providerForm.name) this.providerForm.name = pr.label;
      this.draftProbeRes = null;
    },
    async fetchRemoteModels() {
      this.busyFetchModels = true;
      try {
        const r = await this.api('/api/providers/fetch_models', {
          id: this.providerForm.id,
          base_url: this.providerForm.base_url,
          api_key: this.providerForm.api_key,
        });
        if (r.normalized_url) this.providerForm.base_url = r.normalized_url;
        if (!r.ok) { this.notify(r.error || '拉取模型列表失败', 'warn'); return; }
        this.fetchedModels = r.models || [];
        this.notify('已从接口拉取 ' + this.fetchedModels.length + ' 个模型，可一次勾选多个批量加入（' + r.latency_ms + 'ms）', 'ok');
      } catch (e) {
        this.fail(e, '拉取模型列表失败');
      } finally {
        this.busyFetchModels = false;
      }
    },
    async probeDraftProvider() {
      this.busyDraftProbe = true;
      this.draftProbeRes = null;
      try {
        const probeModel = this.selectedBatchModels[0] || (this.providerForm.model || '').split(',')[0].trim();
        const r = await this.api('/api/providers/probe', { ...this.providerForm, model: probeModel, draft_override: true });
        this.draftProbeRes = r.probe || { ok: false, error: r.error || '探活失败' };
        if (this.draftProbeRes.normalized_url) this.providerForm.base_url = this.draftProbeRes.normalized_url;
      } catch (e) {
        this.draftProbeRes = { ok: false, error: (e && e.message) || String(e) };
      } finally {
        this.busyDraftProbe = false;
      }
    },
    async saveProviderModal() {
      if (!this.providerForm.base_url.trim()) { this.notify('请填写 Base URL', 'warn'); return; }
      const manualModels = (this.providerForm.model || '').split(/[,，\n]+/).map(s => s.trim()).filter(Boolean);
      const batchModels = !this.providerForm.id
        ? Array.from(new Set([...this.selectedBatchModels, ...(this.selectedBatchModels.length ? [] : manualModels)]))
        : [];
      if (!this.providerForm.id && batchModels.length === 0) { this.notify('请至少勾选或填写 1 个模型 ID', 'warn'); return; }
      if (this.providerForm.id && !this.providerForm.model.trim()) { this.notify('请填写模型 ID', 'warn'); return; }

      this.busySaveProvider = true;
      try {
        if (!this.providerForm.id && batchModels.length > 1) {
          const r = await this.api('/api/providers/batch_save', {
            ...this.providerForm,
            name_prefix: this.providerForm.name || this.providerForm.preset,
            models: batchModels,
            auto_probe: true,
          });
          if (!r.ok) { this.notify(r.error || '批量保存失败', 'err'); return; }
          this.$refs.providerModal.close();
          await this.poll();
          const okN = (r.probe_results || []).filter(x => x.ok).length;
          this.notify('已批量加入 ' + r.count + ' 个模型（共享同一 Key/URL），真连通 ' + okN + '/' + r.count + ' 个', okN > 0 ? 'ok' : 'warn');
        } else {
          const singleModel = !this.providerForm.id ? batchModels[0] : this.providerForm.model.trim();
          const r = await this.api('/api/providers/save', { ...this.providerForm, model: singleModel, auto_probe: true });
          if (!r.ok) { this.notify(r.error || '保存失败', 'err'); return; }
          this.$refs.providerModal.close();
          await this.poll();
          if (r.probe?.ok) this.notify('渠道已保存且真连通检测通过：' + r.probe.message, 'ok');
          else if (r.probe) this.notify('渠道已保存，但连通检测未通过：' + r.probe.error, 'warn');
          else this.notify('渠道已保存', 'ok');
        }
      } catch (e) {
        this.fail(e, '保存渠道失败');
      } finally {
        this.busySaveProvider = false;
      }
    },
    async probeOneProvider(id) {
      this.busyProbeId = id;
      try {
        const r = await this.api('/api/providers/probe', { id });
        await this.poll();
        if (r.probe?.ok) this.notify(r.probe.message, 'ok');
        else this.notify(r.probe?.error || '未连通', 'err');
      } catch (e) {
        this.fail(e, '渠道测连失败');
      } finally {
        this.busyProbeId = null;
      }
    },
    async probeAllProviders() {
      this.busyProbeAll = true;
      try {
        const r = await this.api('/api/providers/probe_all', {});
        await this.poll();
        const okCnt = (r.results || []).filter(x => x.ok).length;
        this.notify('全量真检测完成：' + okCnt + '/' + (r.results || []).length + ' 个渠道已真正接通', okCnt > 0 ? 'ok' : 'warn');
      } catch (e) {
        this.fail(e, '全量检测失败');
      } finally {
        this.busyProbeAll = false;
      }
    },
    async toggleProvider(id, enabled) {
      try {
        const r = await this.api('/api/providers/toggle', { id, enabled });
        if (r && r.ok === false) { this.notify(r.error || '切换失败', 'err'); }
        await this.poll();
      } catch (e) {
        this.fail(e, '切换渠道状态失败');
      }
    },
    async deleteProvider(id) {
      const p = (this.state.llm_providers || []).find(x => x.id === id);
      const ok = await this.askConfirm({
        title: '删除模型渠道',
        message: '将删除渠道：' + ((p && p.name) || ('#' + id)) + (p && p.model ? ('（' + p.model + '）') : ''),
        confirmText: '删除',
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/providers/delete', { id });
        if (r && r.ok === false) { this.notify(r.error || '删除失败', 'err'); return; }
        this.notify('已删除该模型渠道', 'info');
        await this.poll();
      } catch (e) {
        this.fail(e, '删除渠道失败');
      }
    },
    async moveProvider(kind, idx, delta) {
      const arr = (kind === 'image' ? [...this.imageProviders] : [...this.chatProviders]);
      const target = idx + delta;
      if (target < 0 || target >= arr.length) return;
      const tmp = arr[idx]; arr[idx] = arr[target]; arr[target] = tmp;
      try {
        await this.api('/api/providers/reorder', { ids: arr.map(x => x.id) });
        await this.poll();
      } catch (e) {
        this.fail(e, '调整优先级失败');
      }
    },
    async saveRouting(strategy, autoProbeFailed) {
      try {
        const r = await this.api('/api/providers/routing', { strategy, auto_probe_failed: autoProbeFailed });
        if (r && r.ok === false) { this.notify(r.error || '保存失败', 'err'); return; }
        this.notify('路由策略已更新', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '保存路由策略失败');
      }
    },
    providerStatusChip(p) {
      if (!p.enabled) return '';
      if (p.cooldown_remaining_s > 0) return 'chip-warn';
      if (p.status === 'healthy') return 'chip-ok';
      if (p.status === 'degraded') return 'chip-warn';
      if (p.status === 'unhealthy') return 'chip-bad';
      return '';
    },
    providerStatusDot(p) {
      if (!p.enabled) return '';
      if (p.cooldown_remaining_s > 0) return 'dot-warn';
      if (p.status === 'healthy') return 'dot-ok';
      if (p.status === 'degraded') return 'dot-warn';
      if (p.status === 'unhealthy') return 'dot-bad';
      return '';
    },
    providerStatusText(p) {
      if (!p.enabled) return '已禁用';
      if (p.cooldown_remaining_s > 0) return '冷却中 ' + p.cooldown_remaining_s + 's';
      if (p.status === 'healthy') return '已真连上';
      if (p.status === 'degraded') return '已连上（偏弱）';
      if (p.status === 'unhealthy') return '未连通';
      return '待检测';
    },

    /* ---------------- 模式切换：确认模式 / 自动模式 ---------------- */
    async setMode(mode) {
      if (!this.state.readiness.ready) {
        this.notify(this.state.readiness.missing[0], 'warn');
        this.view = !this.state.readiness.llm_ready ? 'providers' : (!this.state.readiness.persona_ready ? 'persona' : 'photos');
        return;
      }
      if (mode === this.state.mode) return;
      try {
        const r = await this.api('/api/master_switch', { enabled: mode === 'auto' });
        if (!r.ok) { this.notify(r.error || '切换失败', 'warn'); return; }
        this.notify(mode === 'auto' ? '已切到自动模式：到点自主发送，不会再向你确认' : '已切到确认模式：只出草稿，你点确认才发送', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '切换模式失败');
      }
    },
    async toggleMasterSwitch() {
      await this.setMode(this.state.mode === 'auto' ? 'confirm' : 'auto');
    },
    async unlockAndGoChat() {
      try {
        const r = await this.api('/api/master_switch', { enabled: false });
        if (!r.ok) { this.notify(r.error || '解锁失败', 'err'); return; }
        this.notify('准入达标，已进入确认模式：草稿由你点确认才发送', 'ok');
        await this.poll();
        this.view = 'chat';
      } catch (e) {
        this.fail(e, '解锁失败');
      }
    },
    async setExitPolicy(val) {
      try {
        await this.api('/api/exit_policy', { exit_on_close: val });
        this.notify(val ? '已开启「关窗即退」' : '已关闭「关窗即退」，关窗后继续后台挂机', 'info');
        await this.poll();
      } catch (e) {
        this.fail(e, '设置关窗策略失败');
      }
    },
    async confirmShutdown() {
      try {
        await this.api('/api/shutdown', {});
      } catch (e) {
        this.fail(e, '退出请求失败');
        return;
      }
      if (this.pollTimer) clearTimeout(this.pollTimer);
      if (this._pollAbort) { try { this._pollAbort.abort(); } catch (_) { /* noop */ } }
      try { this.$refs.shutdownModal.close(); } catch (_) { /* noop */ }
      this.shutdownDone = true;
    },

    /* ---------------- 多线联系人 ---------------- */
    openLoopCount(c) {
      return (c.open_loops || []).filter(x => !x.done).length;
    },
    heatBarClass(v) {
      if (v >= 70) return 'bar-ok';
      if (v >= 40) return '';
      return 'bar-bad';
    },
    selectContact(wxid) {
      const changed = wxid !== this.curWxid;
      this.curWxid = wxid;
      this.dirtyDossier = false;
      if (changed) {
        this.state = { ...this.state, thread: [], contact_leak_walls: [] };
      }
      const c = this.state.contacts.find(x => x.wxid === wxid);
      if (c) {
        this.dossierForm = {
          relation_type: c.relation_type || 'dating',
          persona_portrait: c.persona_portrait || '',
          goal_expectation: c.goal_expectation || '',
          chat_playbook: c.chat_playbook || '',
          allow_proactive: c.allow_proactive ? 1 : 0,
          weekly_proactive_max: c.weekly_proactive_max ?? 2,
          when_to_proactive: c.when_to_proactive || '',
          when_not_proactive: c.when_not_proactive || '',
          photo_rule: c.photo_rule || '',
        };
      }
      this.poll(true);
    },
    async saveDossier() {
      if (!this.curWxid) return;
      try {
        const r = await this.api('/api/contact/update', { wxid: this.curWxid, ...this.dossierForm });
        if (r && r.ok === false) { this.notify(r.error || '保存失败', 'err'); return; }
        this.dirtyDossier = false;
        this.notify('专属设置已保存', 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '保存专属设置失败');
      }
    },
    async reanalyzeContact() {
      if (!this.curWxid) return;
      this.busyReanalyze = true;
      try {
        const r = await this.api('/api/contact/add', { target: this.curWxid, goal_expectation: this.dossierForm.goal_expectation });
        await this.poll();
        if (r.ok && r.contact) {
          this.selectContact(r.contact.wxid);
          this.loadSocialOs(true);
          this.notify('已完成画像重分析与预期校验', 'ok');
        } else {
          this.notify(r.error || '重分析失败', 'err');
        }
      } catch (e) {
        this.fail(e, '重分析失败');
      } finally {
        this.busyReanalyze = false;
      }
    },
    async removeContact() {
      if (!this.curWxid) return;
      const c = this.activeContact;
      const ok = await this.askConfirm({
        title: '移出多线列表',
        message: '将停止对「' + ((c && c.label) || this.curWxid) + '」的自动推进，并清除其在多线列表中的档案（聊天记录本身不受影响）。',
        confirmText: '移出',
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/contact/remove', { wxid: this.curWxid });
        if (r && r.ok === false) { this.notify(r.error || '移出失败', 'err'); return; }
        this.curWxid = '';
        this.state = { ...this.state, thread: [], contact_leak_walls: [] };
        this.notify('已移出列表', 'info');
        await this.poll();
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '移出失败');
      }
    },

    openAddContact() {
      this.wxRecentDays = 30;
      this.$refs.addContactModal.showModal();
      this.searchWxContacts(false);
    },
    async searchWxContacts(forceRefresh = false) {
      this.busySearchWx = true;
      try {
        const rd = this.wxSearchKw.trim() ? 0 : this.wxRecentDays;
        const r = await this.api('/api/wx_contacts?q=' + encodeURIComponent(this.wxSearchKw)
          + '&limit=100&recent_days=' + rd + '&refresh=' + (forceRefresh ? 1 : 0));
        this.wxSearchItems = r.items || [];
        this.wxTotalCount = r.total_contacts || this.wxSearchItems.length;
        this.wxRecent30Count = r.recent_30d_count ?? this.wxSearchItems.length;
        this.wxRecent7Count = r.recent_7d_count ?? 0;
      } catch (e) {
        this.fail(e, '读取微信通讯录失败');
      } finally {
        this.busySearchWx = false;
      }
    },
    async confirmAddContact() {
      const target = this.addContactForm.target || this.wxSearchKw.trim();
      if (!target) { this.notify('请先点击选择一位微信好友', 'warn'); return; }
      this.busyAddContact = true;
      try {
        const r = await this.api('/api/contact/add', {
          target,
          relation_type: this.addContactForm.relation_type || 'dating',
          goal_expectation: this.addContactForm.goal_expectation,
          background: this.addContactForm.background,
        });
        if (!r.ok) { this.notify(r.error || '添加失败', 'err'); return; }
        this.$refs.addContactModal.close();
        await this.poll();
        this.selectContact(r.contact.wxid);
        this.loadSocialOs(true);
        this.notify('已纳入「' + r.contact.label + '」并完成建档', 'ok');
      } catch (e) {
        this.fail(e, '建档失败');
      } finally {
        this.busyAddContact = false;
      }
    },

    async toggleTakeover(wxid, on) {
      try {
        await this.api('/api/takeover', { wxid, takeover: on });
        this.notify(on ? '已切换本人接管' : '已恢复自动回复', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '切换接管失败');
      }
    },
    async sendProactive(wxid) {
      const confirmMode = this.state.mode === 'confirm';
      this.notify(confirmMode ? '正在生成主动话题草稿（不会发送）…' : '正在生成单句推进消息…', 'info');
      try {
        const r = await this.api('/api/proactive', { wxid });
        if (confirmMode) {
          if (r.ok === false) { this.notify(r.error || '生成草稿失败', 'warn'); return; }
          this.notify('草稿已生成，请确认后再发送', 'ok');
        } else if (r.status === 'sent') this.notify('已发出：' + (r.sent_bubbles || []).join(' '), 'ok');
        else this.notify(r.error || ('状态：' + r.status), 'warn');
        await this.poll();
      } catch (e) {
        this.fail(e, '主动发送失败');
      }
    },
    async flushContact(wxid) {
      try {
        const r = await this.api('/api/flush', { wxid });
        if (this.state.mode === 'confirm') {
          if (r.ok === false) this.notify(r.error || '生成草稿失败', 'warn');
          else this.notify('草稿已生成，请确认后再发送', 'ok');
        }
        await this.poll();
      } catch (e) {
        this.fail(e, '立即回复失败');
      }
    },
    /* ---------------- 确认模式：草稿（支持微调重生成、带图确认、防过期发送） ---------------- */
    async generateDraft(wxid, kind, regenerate = false) {
      this.notify(regenerate ? '正在按微调要求换一句…' : '正在生成草稿（不会发送）…', 'info');
      try {
        const instruction = (this.draftInstructions[wxid] || '').trim();
        const r = await this.api('/api/draft/generate', { wxid, kind, instruction, regenerate });
        if (r.ok === false) { this.notify(r.error || '生成草稿失败', 'warn'); return; }
        if (r.status === 'escalated_preview') this.notify('触发底线，草稿已转交你本人处理', 'warn');
        else if (r.status === 'waiting_fact_preview') this.notify('缺一条你的真实经历，已生成待答提醒', 'warn');
        else this.notify('草稿已生成，确认后才会发送', 'ok');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '生成草稿失败');
      }
    },
    async sendDraft(wxid, allowStale = false, allowLeakOverride = false) {
      const d = (this.state.drafts || []).find(x => x.wxid === wxid) || {};
      const v = (this.draftTexts[wxid] || '').trim();
      const photoPath = this.draftAttachPhoto[wxid] ? (d.matched_real_photo || d.photo_path || '') : '';
      if (!v && !photoPath) { this.notify('草稿内容为空', 'warn'); return; }
      try {
        const r = await this.api('/api/draft/send', {
          wxid,
          text: v,
          photo_path: photoPath,
          draft_id: d.draft_id || '',
          expected_last_seq: d.last_inbound_seq ?? null,
          is_proactive: !!d.is_proactive,
          allow_stale: allowStale,
          allow_leak_override: allowLeakOverride,
        });
        if (r.ok === false) {
          this.notify(r.error || r.message || '发送失败', 'err');
          return;
        }
        delete this.draftAttachPhoto[wxid];
        delete this.draftInstructions[wxid];
        this.notify(r.deduped ? '这条已经在会话里，没有重复发送' : ('已发送' + (r.photo_sent ? '（含图片）' : '')), 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
        this.loadFeedback();
      } catch (e) {
        if (e && e.status === 409 && !allowLeakOverride && (e.code === 'cross_contact_leak' || String(e.message).includes('防漏嘴'))) {
          const ok = await this.askConfirm({
            title: '命中防漏嘴隔离红线',
            message: (e.data && e.data.error) || e.message || '内容疑似提及隔离对象或禁忌话题，确认仍要放行发送？',
            confirmText: '确认放行发送',
            danger: true,
          });
          if (ok) return this.sendDraft(wxid, allowStale, true);
          return;
        }
        if (e && e.status === 409 && !allowStale && (e.code === 'stale_thread' || String(e.message).includes('新消息'))) {
          const ok = await this.askConfirm({ title: '对方刚发了新消息', message: '会话已有更新，是否仍按当前草稿强行发送？', confirmText: '仍要发送', danger: false });
          if (ok) return this.sendDraft(wxid, true, allowLeakOverride);
          return;
        }
        this.fail(e, '发送草稿失败');
      }
    },
    async dismissDraft(wxid, clearPending = false) {
      try {
        await this.api('/api/draft/dismiss', { wxid, clear_pending: clearPending });
        this.notify(clearPending ? '已放弃草稿并清除待办批次' : '已放弃这条草稿（保留未读消息待重新生成）', 'info');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '放弃草稿失败');
      }
    },
    async backfillFacts(wxid) {
      this.notify('正在从历史聊天里抽取她说过的事实…', 'info');
      try {
        const r = await this.api('/api/contact/backfill_facts', { wxid });
        if (r.ok === false) { this.notify(r.error || '抽取失败', 'warn'); return; }
        const n = (r.facts || []).length;
        this.notify(n ? `已记下 ${n} 条她的事实，以后不会再重复问` : '历史里没找到新的具体事实', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '抽取事实失败');
      }
    },
    async solveFactAlert(id) {
      const v = (this.alertFacts[id] || '').trim();
      if (!v) { this.notify('请先填写真实经历', 'warn'); return; }
      try {
        await this.api('/api/alert/fact', { alert_id: id, answer: v });
        this.alertFacts[id] = '';
        this.notify(this.state.mode === 'confirm' ? '已补入事实库，草稿已生成，等你确认才发送' : '已补入事实库并自动回复', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '补入事实失败');
      }
    },
    async sendAlertDraft(id, allowLeakOverride = false) {
      const v = (this.alertDrafts[id] || '').trim();
      if (!v) { this.notify('请先填写要发出的内容', 'warn'); return; }
      try {
        const r = await this.api('/api/alert/send', { alert_id: id, text: v, allow_leak_override: allowLeakOverride });
        if (r && r.ok === false) { this.notify(r.error || r.message || '发送失败', 'err'); return; }
        this.notify('已发出确认回复', 'ok');
        await this.poll();
        this.loadSocialOs(true);
      } catch (e) {
        if (e && e.status === 409 && !allowLeakOverride && (e.code === 'cross_contact_leak' || String(e.message).includes('防漏嘴'))) {
          const ok = await this.askConfirm({
            title: '命中防漏嘴隔离红线',
            message: (e.data && e.data.error) || e.message || '提醒回复疑似提及隔离对象或禁忌话题，确认仍要放行发送？',
            confirmText: '确认放行发送',
            danger: true,
          });
          if (ok) return this.sendAlertDraft(id, true);
          return;
        }
        this.fail(e, '发送失败');
      }
    },
    async dismissAlert(id) {
      try {
        await this.api('/api/alert/dismiss', { alert_id: id });
        await this.poll();
      } catch (e) {
        this.fail(e, '处理提醒失败');
      }
    },
    async runDailyReview() {
      this.notify('正在多线横向复盘…', 'info');
      try {
        await this.api('/api/review', {});
        this.notify('多线复盘完成', 'ok');
        await this.poll();
      } catch (e) {
        this.fail(e, '复盘失败');
      }
    },

    async runRehearse() {
      if (!this.rehearseWxid || !this.rehearseMsg.trim()) { this.notify('请先选择好友并输入模拟消息', 'warn'); return; }
      this.busyRehearse = true;
      try {
        const r = await this.api('/api/chat/rehearse', { wxid: this.rehearseWxid, message: this.rehearseMsg.trim() });
        if (r && r.ok === false) { this.notify(r.error || '演练失败', 'err'); return; }
        this.rehearseRes = r;
      } catch (e) {
        this.fail(e, '演练失败');
      } finally {
        this.busyRehearse = false;
      }
    },

    /* ---------------- 展示辅助 ---------------- */
    catLabel(c) { return { food: '美食', scenery: '风景', hobby: '兴趣', funny: '槽点' }[c] || c; },
    stageLabel(s) {
      return { icebreak: '破冰', attraction: '建立吸引', comfort: '升温舒适', ready_to_meet: '准邀约', warm_hold: '保温', archived: '已止损' }[s] || s || '破冰';
    },
    stageChip(s) {
      return { icebreak: '', attraction: 'chip-acc', comfort: 'chip-ok', ready_to_meet: 'chip-ok', warm_hold: 'chip-warn', archived: 'chip-bad' }[s] || '';
    },
    fmtTime(ts) { return fmtTime(ts); },
    fmtNum(n) { return fmtNum(n); },
    relationLabel(r) { return relationLabel(r); },
    mcpJsonText() {
      return JSON.stringify({ mcpServers: { 'wechat-twin': { command: this.state.python_exe, args: ['-m', 'twin', 'mcp'], cwd: this.state.root_dir } } }, null, 2);
    },
    async copyMcpJson() {
      try {
        await navigator.clipboard.writeText(this.mcpJsonText());
        this.notify('已复制 MCP 配置', 'ok');
      } catch (e) {
        this.fail(e, '复制失败，请手动选中复制');
      }
    },

    /* ---------------- v7 全闭环扩展方法 ---------------- */
    async toggleBrowserNotifications() {
      if (typeof Notification === 'undefined') {
        this.notify('当前浏览器不支持系统通知', 'warn');
        return;
      }
      if (this.notifyBrowser) {
        this.notifyBrowser = false;
        this.notify('已关闭浏览器系统通知', 'info');
        return;
      }
      const perm = await Notification.requestPermission();
      this.notifyBrowser = perm === 'granted';
      this.notify(this.notifyBrowser ? '已开启浏览器系统通知' : '未授予通知权限', this.notifyBrowser ? 'ok' : 'warn');
    },
    async savePrivacyConfig() {
      try {
        const r = await this.api('/api/settings/privacy', this.privacyForm);
        if (r && r.ok === false) { this.notify(r.error || '保存失败', 'err'); return; }
        this.dirtyPrivacy = false;
        this.notify('出站隐私脱敏策略已保存', 'ok');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '保存隐私策略失败');
      }
    },
    async loadMediaCaps() {
      try {
        const r = await this.api('/api/settings/media_adapters');
        if (r && r.ok) this.mediaCaps = r.capabilities;
      } catch (_) { /* ignore optional status probe */ }
    },
    async loadFeedback() {
      this.busyFeedback = true;
      try {
        const r = await this.api('/api/analytics/feedback?days=30');
        if (r && r.ok) this.feedbackData = r;
      } catch (_) { /* ignore */ }
      finally { this.busyFeedback = false; }
    },
    async exportBackup() {
      try {
        if (!_client) _client = createApiClient(() => this.token);
        const { blob, filename } = await _client.downloadBlob('/api/backup/export');
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        this.notify('已导出脱敏热备压缩包：' + filename, 'ok');
      } catch (e) {
        this.fail(e, '导出备份失败');
      }
    },
    async addTimelineAnchor() {
      const fact = (this.timelineForm.fact || '').trim();
      if (!fact) { this.notify('请填写今日行程内容', 'warn'); return; }
      try {
        const r = await this.api('/api/timeline/save', { slot: this.timelineForm.slot, fact });
        if (r && r.ok === false) { this.notify(r.error || '添加失败', 'err'); return; }
        this.timelineForm.fact = '';
        this.notify('已录入今日真实行程（优先级高于 AI 自动口供）', 'ok');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '录入行程失败');
      }
    },
    async deleteTimelineAnchor(id) {
      try {
        await this.api('/api/timeline/delete', { id });
        this.notify('已删除该条行程', 'info');
        await this.poll(true);
      } catch (e) {
        this.fail(e, '删除行程失败');
      }
    },
    async addOpenLoop() {
      if (!this.curWxid) return;
      const ev = (this.newLoopForm.event || '').trim();
      if (!ev) { this.notify('请填写开环事件标题', 'warn'); return; }
      try {
        const r = await this.api('/api/contact/open_loop/save', {
          wxid: this.curWxid,
          event: ev,
          due_date: this.newLoopForm.due_date,
          hook: this.newLoopForm.hook,
          source: 'manual',
        });
        if (r && r.ok === false) { this.notify(r.error || '新增失败', 'err'); return; }
        this.newLoopForm = { event: '', due_date: '', hook: '' };
        this.notify('已添加开环跟进事件', 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '新增开环事件失败');
      }
    },
    async markOpenLoopDone(lp, targetStatus = 'done') {
      if (!this.curWxid) return;
      try {
        const r = await this.api('/api/contact/open_loop/done', {
          wxid: this.curWxid,
          id: lp.id || lp.event,
          status: targetStatus,
        });
        if (r && r.ok === false) { this.notify(r.error || '更新失败', 'err'); return; }
        this.notify(targetStatus === 'done' ? '已标记开环完成' : '已重新打开开环', 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '更新开环状态失败');
      }
    },
    async deleteOpenLoop(lp) {
      if (!this.curWxid) return;
      try {
        await this.api('/api/contact/open_loop/delete', { wxid: this.curWxid, id: lp.id || lp.event });
        this.notify('已删除该开环事件', 'info');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '删除开环失败');
      }
    },
    async exemptAlert(alert) {
      const ok = await this.askConfirm({
        title: '标记误伤并撤销限制',
        message: '将把本次触发加入该联系人的豁免白名单，并解除停止/接管状态。',
        confirmText: '确认撤销',
        danger: false,
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/alert/exempt', {
          alert_id: alert.id,
          add_exemption: true,
          phrase: (alert.trigger_messages || '').slice(0, 40),
          resume: true,
        });
        if (r && r.ok === false) { this.notify(r.error || '撤销失败', 'err'); return; }
        this.notify('已撤销误伤并添加白名单豁免', 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '撤销误伤失败');
      }
    },
    async purgeContact() {
      if (!this.curWxid) return;
      const c = this.activeContact;
      const ok = await this.askConfirm({
        title: '彻底清理联系人全部数据',
        message: `将永久删除「${c ? c.label : this.curWxid}」在联系人、消息、草稿、提醒、决策、效果反馈、豁免及 Social OS 全部表中的记录，不可恢复！`,
        confirmText: '彻底清理',
        danger: true,
      });
      if (!ok) return;
      try {
        const r = await this.api('/api/contact/purge', { wxid: this.curWxid, purge_timeline_refs: true });
        if (r && r.ok === false) { this.notify(r.error || '清理失败', 'err'); return; }
        this.curWxid = '';
        this.state = { ...this.state, thread: [], contact_leak_walls: [] };
        this.notify('已彻底清理该联系人的全部本地记录', 'ok');
        await this.poll(true);
        this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '清理失败');
      }
    },
  };
  Object.defineProperties(baseApp, Object.getOwnPropertyDescriptors(createSocialOsSlice()));
  return baseApp;
}

window.twinApp = twinApp;
document.addEventListener('alpine:init', () => {
  if (window.Alpine && !window._twinRegistered) {
    window._twinRegistered = true;
    window.Alpine.data('twinApp', twinApp);
  }
});
