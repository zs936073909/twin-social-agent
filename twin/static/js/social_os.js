/**
 * Twin v2 Personal Social OS 前端模块（零依赖 ES Module，兼容 Alpine.js）。
 * 负责：参谋室（晨报/万能投喂箱/弹药库/AI参谋）与 星盘与棱镜（同心圆轨道/防漏嘴墙/风格棱镜/能量账本）。
 */
let _advMsgSeq = 0;
function nextAdvId(prefix) {
  _advMsgSeq += 1;
  return `${prefix}_${_advMsgSeq}`;
}

const WELCOME_ADVISOR_MSG = () => ({
  id: nextAdvId('welcome'),
  role: 'assistant',
  text: '这里是参谋室。你可以直接丢进跨平台链接或随手记，也可以直接问我某位联系人的语气、防漏嘴红线、弹药推荐或能量复盘。',
  suggestions: ['今天先推进谁', '帮我复盘能量账本', '推荐一条弹药', '谁最容易漏嘴'],
  warnings: [],
  meta: 'Personal Social OS v2',
});

export function createSocialOsSlice() {
  return {
    socialOsLoaded: false,
    busySocialOs: false,
    busyDrop: false,
    busyDropIds: {},
    busyAdvisor: false,
    busyAmmo: false,
    busyAmmoIds: {},
    busyTone: false,
    busyRelation: false,

    socialOs: {
      brief: {
        date: '',
        headline: '加载今日社交盘面中…',
        counts: { alerts: 0, drafts: 0, drops: 0, due_loops: 0, quiet: 0, contacts: 0 },
        due_loops: [],
        quiet_contacts: [],
        ammo_picks: [],
        action_items: [],
      },
      orbit: {
        center: { x: 280, y: 220, max_r: 182 },
        nodes: [],
        edges: [],
        sectors: [],
        summary: { total_nodes: 0, inner_count: 0, edge_count: 0, leak_wall_count: 0 },
      },
      ledger: {
        points: [],
        quadrant_counts: { mutual: 0, inbound_warm: 0, drain: 0, observe: 0 },
        blind_spots: [],
        chronicles: {},
      },
      drops: [],
      ammo: [],
      relations: [],
      global_voice: { count: 0, avg_len: 0, exclaim_rate: 0, laughter_rate: 0, warmth_rate: 0, style_tags: [] },
    },

    dropForm: { raw_text: '', wxid: '', source_scene: '' },
    dropStatusFilter: 'pending',
    dropTargetMap: {},

    advisorInput: '',
    advisorWxid: '',
    advisorMessages: [WELCOME_ADVISOR_MSG()],

    ammoForm: { title: '', url: '', source_platform: 'auto', tags: '', vibe: 'casual', summary: '' },
    ammoSearch: '',
    ammoPlatformFilter: 'all',
    ammoWxid: '',
    ammoRecs: [],

    orbitSubTab: 'orbit',
    orbitFilterSector: 'all',
    orbitSearch: '',
    orbitSelectedWxid: '',
    orbitHover: null,
    ledgerHover: null,
    relForm: { dst_wxid: '', relation_kind: 'mutual_friend', note: '', do_not_leak: false },

    toneMirror: null,
    toneTopic: '',
    toneVariants: null,
    toneEditTier: 'playful',
    toneEditOrig: '',
    toneEditDraft: '',

    _syncRelTarget(nodes) {
      const list = nodes || (this.socialOs.orbit && this.socialOs.orbit.nodes) || (this.state.contacts || []);
      const others = list.filter(n => n.wxid !== this.orbitSelectedWxid);
      if (!others.length) {
        this.relForm.dst_wxid = '';
      } else if (
        !this.relForm.dst_wxid
        || this.relForm.dst_wxid === this.orbitSelectedWxid
        || !others.some(n => n.wxid === this.relForm.dst_wxid)
      ) {
        this.relForm.dst_wxid = others[0].wxid;
      }
    },

    async loadSocialOs(silent = false) {
      if (!silent) this.busySocialOs = true;
      try {
        const res = await this.api('/api/social_os/overview');
        if (res && res.ok) {
          this.socialOs = res;
          this.socialOsLoaded = true;
          const nodes = (res.orbit && res.orbit.nodes) || [];
          const validIds = new Set(nodes.map(n => n.wxid));

          for (const d of (res.drops || [])) {
            if (this.dropTargetMap[d.id] === undefined) {
              this.dropTargetMap[d.id] = d.wxid && validIds.has(d.wxid) ? d.wxid : '';
            } else if (this.dropTargetMap[d.id] && !validIds.has(this.dropTargetMap[d.id])) {
              this.dropTargetMap[d.id] = '';
            }
          }

          if (!nodes.length) {
            this.orbitSelectedWxid = '';
            this.ammoWxid = '';
            this.advisorWxid = '';
            this.dropForm.wxid = '';
            this.relForm.dst_wxid = '';
            this.toneMirror = null;
            this.toneVariants = null;
            this.toneEditDraft = '';
            this.toneEditOrig = '';
            this.ammoRecs = [];
            this.orbitHover = null;
            this.ledgerHover = null;
          } else {
            if (!this.orbitSelectedWxid || !validIds.has(this.orbitSelectedWxid)) {
              this.orbitSelectedWxid = nodes[0].wxid;
              this.toneVariants = null;
              this.toneEditDraft = '';
              this.toneEditOrig = '';
            }
            if (!this.ammoWxid || !validIds.has(this.ammoWxid)) {
              this.ammoWxid = nodes[0].wxid;
            }
            if (this.advisorWxid && !validIds.has(this.advisorWxid)) {
              this.advisorWxid = '';
            }
            if (this.dropForm.wxid && !validIds.has(this.dropForm.wxid)) {
              this.dropForm.wxid = '';
            }
            if (this.orbitHover && !validIds.has(this.orbitHover.wxid)) {
              this.orbitHover = null;
            }
            if (this.ledgerHover && !validIds.has(this.ledgerHover.wxid)) {
              this.ledgerHover = null;
            }
            this._syncRelTarget(nodes);
            if (this.orbitSelectedWxid) {
              await this.loadToneMirror(this.orbitSelectedWxid);
            }
            if (this.ammoWxid) {
              await this.loadAmmoRecs(this.ammoWxid);
            }
          }
          this.$nextTick(() => this.renderSocialOsCharts());
        }
      } catch (e) {
        if (!silent) this.fail(e, '加载 Social OS 总览失败');
      } finally {
        if (!silent) this.busySocialOs = false;
      }
    },

    fillDropExample(kind) {
      const first = (this.state.contacts || [])[0];
      const second = (this.state.contacts || [])[1];
      const n1 = first ? first.label : '林夏';
      const n2 = second ? second.label : '老周';
      this.dropForm.wxid = '';
      if (kind === 'xhs') {
        this.dropForm.raw_text = `小红书刷到${n1}喜欢的手冲冷萃店 https://xhslink.com/demo；她下周四考科二记得轻问一句`;
        this.dropForm.source_scene = 'xiaohongshu';
      } else if (kind === 'douyin') {
        this.dropForm.raw_text = `抖音刷到一个超离谱的冷幽默吐槽视频 https://v.douyin.com/demo #搞笑 #冷幽默`;
        this.dropForm.source_scene = 'douyin';
      } else {
        this.dropForm.raw_text = `线下聊天知道${n1}打算下个月换工作，千万别告诉${n2}她准备跳槽`;
        this.dropForm.source_scene = 'offline';
      }
    },

    async submitDrop() {
      if (this.busyDrop) return;
      const raw = (this.dropForm.raw_text || '').trim();
      if (!raw) { this.notify('请先粘贴链接、聊天片段或随手备忘', 'warn'); return; }
      const submittedWxid = this.dropForm.wxid || '';
      const submittedScene = this.dropForm.source_scene || '';
      this.busyDrop = true;
      try {
        const r = await this.api('/api/social_os/drop', {
          raw_text: raw,
          wxid: submittedWxid,
          source_scene: submittedScene,
          use_llm: true,
        });
        if (!r || !r.ok) { this.notify((r && r.error) || '投喂解析失败', 'err'); return; }
        this.dropForm = { raw_text: '', wxid: '', source_scene: '' };
        this.dropStatusFilter = 'pending';
        if (r.drop && r.drop.id) {
          this.dropTargetMap[r.drop.id] = r.drop.wxid || submittedWxid || '';
        }
        this.notify(
          r.used_llm ? 'AI 已拆解线索并放入待处理箱' : '已按本地规则拆解入箱（含日期与防漏嘴识别）',
          'ok',
        );
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '投喂解析失败');
      } finally {
        this.busyDrop = false;
      }
    },

    async applyDropCard(drop, saveAsAmmo = false) {
      if (!drop || this.busyDropIds[drop.id]) return;
      const targetWxid = this.dropTargetMap[drop.id] !== undefined ? this.dropTargetMap[drop.id] : (drop.wxid || '');
      const unbindContact = targetWxid === '';
      if (!saveAsAmmo && !targetWxid && !(drop.parsed_relations || []).length) {
        this.notify('请先为该线索选择关联联系人，或直接点「落库+存弹药」', 'warn');
        return;
      }
      this.busyDropIds = { ...this.busyDropIds, [drop.id]: true };
      try {
        const r = await this.api('/api/social_os/drop/apply', {
          id: drop.id,
          target_wxid: targetWxid,
          unbind_contact: unbindContact,
          apply_facts: true,
          apply_loops: true,
          apply_relations: true,
          save_as_ammo: saveAsAmmo,
          ammo_vibe: 'casual',
        });
        if (!r || !r.ok) { this.notify((r && r.error) || '落库失败', 'err'); return; }
        const ap = r.applied || {};
        this.notify(`已落库：偏好+${ap.facts || 0} 开环+${ap.loops || 0} 关系+${ap.relations || 0} 弹药+${ap.ammo || 0}`, 'ok');
        await this.loadSocialOs(true);
        await this.poll(true);
      } catch (e) {
        this.fail(e, '线索落库失败');
      } finally {
        const next = { ...this.busyDropIds };
        delete next[drop.id];
        this.busyDropIds = next;
      }
    },

    async dismissDropCard(dropId) {
      if (this.busyDropIds[dropId]) return;
      this.busyDropIds = { ...this.busyDropIds, [dropId]: true };
      try {
        await this.api('/api/social_os/drop/dismiss', { id: dropId });
        this.notify('已忽略该投喂线索', 'info');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '忽略失败');
      } finally {
        const next = { ...this.busyDropIds };
        delete next[dropId];
        this.busyDropIds = next;
      }
    },

    handleBriefAction(act) {
      if (!act) return;
      if (act.target_view === 'chat') {
        this.jumpToChat(act.wxid);
        return;
      }
      if (act.kind === 'drop') {
        this.dropStatusFilter = 'pending';
        this.$nextTick(() => {
          const el = document.getElementById('drop-box-panel');
          if (el) el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        });
        return;
      }
      if (act.wxid) {
        this.advisorWxid = act.wxid;
        this.ammoWxid = act.wxid;
        this.loadAmmoRecs(act.wxid);
        this.notify('已将参谋与弹药推荐聚焦到「' + this.contactLabel(act.wxid) + '」', 'info');
      }
    },

    clearAdvisorChat() {
      if (this.busyAdvisor) return;
      this.advisorMessages = [WELCOME_ADVISOR_MSG()];
      this.notify('已清空参谋对话记录', 'info');
    },

    async askAdvisor(presetText = '') {
      if (this.busyAdvisor) return;
      const msg = (presetText || this.advisorInput || '').trim();
      if (!msg) return;
      if (!presetText) this.advisorInput = '';
      const historyPayload = this.advisorMessages
        .filter(m => !String(m.id || '').startsWith('welcome'))
        .slice(-6)
        .map(m => ({ role: m.role, text: m.text }));
      this.advisorMessages.push({
        id: nextAdvId('u'),
        role: 'user',
        text: msg,
        suggestions: [],
        warnings: [],
        meta: this.advisorWxid ? ('焦点：' + this.contactLabel(this.advisorWxid)) : '全局盘面',
      });
      this.$nextTick(() => {
        if (this.$refs.advisorScroll) this.$refs.advisorScroll.scrollTop = this.$refs.advisorScroll.scrollHeight;
      });
      this.busyAdvisor = true;
      try {
        const r = await this.api('/api/social_os/advisor/chat', {
          message: msg,
          wxid: this.advisorWxid || '',
          history: historyPayload,
        });
        const resolvedTag = r && r.resolved_wxid && !this.advisorWxid
          ? ('自动聚焦：' + this.contactLabel(r.resolved_wxid) + ' · ')
          : '';
        this.advisorMessages.push({
          id: nextAdvId('a'),
          role: 'assistant',
          text: (r && r.reply) || '暂无建议',
          suggestions: (r && r.suggestions) || [],
          warnings: (r && r.do_not_leak_warnings) || [],
          meta: resolvedTag + ((r && r.used_llm) ? (r.model_used || 'LLM') : '离线确定性参谋'),
        });
        this.$nextTick(() => {
          if (this.$refs.advisorScroll) {
            this.$refs.advisorScroll.scrollTop = this.$refs.advisorScroll.scrollHeight;
          }
        });
      } catch (e) {
        this.fail(e, '参谋回复失败');
      } finally {
        this.busyAdvisor = false;
      }
    },

    async saveAmmo() {
      if (this.busyAmmo) return;
      const title = (this.ammoForm.title || '').trim();
      if (!title) { this.notify('弹药标题不能为空', 'warn'); return; }
      this.busyAmmo = true;
      try {
        const r = await this.api('/api/social_os/ammo/save', {
          title,
          url: (this.ammoForm.url || '').trim(),
          source_platform: this.ammoForm.source_platform || 'auto',
          tags: (this.ammoForm.tags || '').trim(),
          vibe: this.ammoForm.vibe || 'casual',
          summary: (this.ammoForm.summary || '').trim(),
        });
        if (!r || !r.ok) { this.notify((r && r.error) || '保存失败', 'err'); return; }
        this.ammoForm = { title: '', url: '', source_platform: 'auto', tags: '', vibe: 'casual', summary: '' };
        this.notify('已存入私人社交弹药库', 'ok');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '保存弹药失败');
      } finally {
        this.busyAmmo = false;
      }
    },

    async deleteAmmo(ammoId) {
      if (this.busyAmmoIds[ammoId]) return;
      this.busyAmmoIds = { ...this.busyAmmoIds, [ammoId]: true };
      try {
        await this.api('/api/social_os/ammo/delete', { id: ammoId });
        this.notify('已删除该条弹药', 'info');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '删除弹药失败');
      } finally {
        const next = { ...this.busyAmmoIds };
        delete next[ammoId];
        this.busyAmmoIds = next;
      }
    },

    async loadAmmoRecs(wxid) {
      if (!wxid) { this.ammoRecs = []; return; }
      try {
        const r = await this.api('/api/social_os/ammo/recommend?wxid=' + encodeURIComponent(wxid) + '&limit=3');
        if (this.ammoWxid !== wxid) return;
        this.ammoRecs = (r && r.items) || [];
      } catch (_) {
        if (this.ammoWxid === wxid) this.ammoRecs = [];
      }
    },

    async copyText(text, label = '文本') {
      const clean = String(text || '').trim();
      if (!clean) return false;
      let copied = false;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(clean);
          copied = true;
        } catch (_) {
          copied = false;
        }
      }
      if (!copied && typeof document !== 'undefined') {
        try {
          const ta = document.createElement('textarea');
          ta.value = clean;
          ta.setAttribute('readonly', '');
          ta.style.position = 'fixed';
          ta.style.top = '-9999px';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.focus();
          ta.select();
          copied = !!document.execCommand && document.execCommand('copy');
          ta.remove();
        } catch (_) {
          copied = false;
        }
      }
      if (copied) {
        this.notify('已复制' + label, 'ok');
      } else {
        this.notify('浏览器剪贴板受限，请手动复制：' + clean.slice(0, 32), 'warn');
      }
      return copied;
    },

    async copyAmmoAndUse(item, markUsed = false) {
      if (!item) return;
      if (markUsed && this.busyAmmoIds[item.id]) return;
      const validUrl = this.safeUrl(item.url);
      const text = item.suggested_caption
        ? (item.suggested_caption + (validUrl ? '\n' + validUrl : ''))
        : (item.title + (validUrl ? '\n' + validUrl : ''));
      const copyLabel = (item.suggested_caption ? '推荐附言' : '弹药标题') + (validUrl ? '与链接' : '');
      await this.copyText(text, copyLabel);
      if (markUsed && this.ammoWxid) {
        this.busyAmmoIds = { ...this.busyAmmoIds, [item.id]: true };
        try {
          await this.api('/api/social_os/ammo/use', {
            id: item.id,
            wxid: this.ammoWxid,
            caption: item.suggested_caption || '',
          });
          this.notify('已标记发送给「' + this.contactLabel(this.ammoWxid) + '」', 'ok');
          await this.loadSocialOs(true);
        } catch (e) {
          this.fail(e, '标记已用失败');
        } finally {
          const next = { ...this.busyAmmoIds };
          delete next[item.id];
          this.busyAmmoIds = next;
        }
      }
    },

    async selectOrbitNode(wxid) {
      this.orbitSelectedWxid = wxid;
      this.toneVariants = null;
      this.toneEditDraft = '';
      this.toneEditOrig = '';
      this._syncRelTarget();
      this.$nextTick(() => this.renderSocialOsCharts());
      await this.loadToneMirror(wxid);
    },

    openContactInOrbit(wxid) {
      this.view = 'orbit';
      this.orbitSubTab = 'orbit';
      this.orbitFilterSector = 'all';
      this.orbitSearch = '';
      this.orbitHover = null;
      this.ledgerHover = null;
      this.loadSocialOs(true).then(() => {
        if (wxid) this.selectOrbitNode(wxid);
      });
    },

    async loadToneMirror(wxid) {
      if (!wxid) { this.toneMirror = null; return; }
      try {
        const r = await this.api('/api/social_os/tone?wxid=' + encodeURIComponent(wxid));
        if (this.orbitSelectedWxid !== wxid) return;
        if (r && r.ok) this.toneMirror = r;
      } catch (_) {
        if (this.orbitSelectedWxid === wxid) this.toneMirror = null;
      }
    },

    async saveRelation() {
      if (this.busyRelation) return;
      if (!this.orbitSelectedWxid || !this.relForm.dst_wxid || this.orbitSelectedWxid === this.relForm.dst_wxid) {
        this.notify('请选择两位不同的联系人', 'warn');
        return;
      }
      this.busyRelation = true;
      try {
        const r = await this.api('/api/social_os/relation/save', {
          src_wxid: this.orbitSelectedWxid,
          dst_wxid: this.relForm.dst_wxid,
          relation_kind: this.relForm.relation_kind,
          note: (this.relForm.note || '').trim(),
          do_not_leak: !!this.relForm.do_not_leak || this.relForm.relation_kind === 'do_not_leak',
        });
        if (!r || !r.ok) { this.notify((r && r.error) || '保存关系失败', 'err'); return; }
        this.relForm.note = '';
        this.relForm.do_not_leak = false;
        this.notify('已更新 1-hop 关系与防漏嘴红线', 'ok');
        await this.loadSocialOs(true);
        await this.poll(true);
      } catch (e) {
        this.fail(e, '保存关系失败');
      } finally {
        this.busyRelation = false;
      }
    },

    async deleteRelation(relId) {
      try {
        await this.api('/api/social_os/relation/delete', { id: relId });
        this.notify('已移除该关系连线', 'info');
        await this.loadSocialOs(true);
        await this.poll(true);
      } catch (e) {
        this.fail(e, '删除关系失败');
      }
    },

    async genToneVariants() {
      if (this.busyTone || !this.orbitSelectedWxid) return;
      const msg = (this.toneTopic || '').trim();
      if (!msg) { this.notify('请输入对方消息或你想聊的话题', 'warn'); return; }
      const targetWxid = this.orbitSelectedWxid;
      this.busyTone = true;
      try {
        const r = await this.api('/api/social_os/tone/variants', {
          wxid: targetWxid,
          message: msg,
        });
        if (this.orbitSelectedWxid !== targetWxid) return;
        if (!r || !r.ok) {
          this.notify((r && r.error) || '生成三档变体失败', 'err');
          return;
        }
        this.toneVariants = r;
        const pref = r.preferred_tier || 'playful';
        if (r.variants && r.variants[pref]) {
          this.pickToneVariant(pref, r.variants[pref]);
        }
      } catch (e) {
        this.fail(e, '生成三档变体失败');
      } finally {
        this.busyTone = false;
      }
    },

    pickToneVariant(tier, text) {
      this.toneEditTier = tier;
      this.toneEditOrig = text || '';
      this.toneEditDraft = text || '';
    },

    async recordToneEdit() {
      if (!this.orbitSelectedWxid || !(this.toneEditDraft || '').trim()) return;
      try {
        const r = await this.api('/api/social_os/tone/record_edit', {
          wxid: this.orbitSelectedWxid,
          style_tier: this.toneEditTier,
          original_draft: this.toneEditOrig || '',
          final_text: this.toneEditDraft.trim(),
        });
        if (!r || !r.ok) {
          this.notify((r && r.error) || '记录改写失败', 'err');
          return;
        }
        const delta = (r.edit && r.edit.len_delta) || 0;
        this.notify(`已学习本次改写偏好（字数变化 ${delta >= 0 ? '+' : ''}${delta}）`, 'ok');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '记录改写失败');
      }
    },

    jumpToChat(wxid) {
      this.orbitHover = null;
      this.ledgerHover = null;
      if (wxid) this.selectContact(wxid);
      this.view = 'chat';
    },

    safeUrl(u) {
      const s = String(u || '').trim();
      return /^https?:\/\//i.test(s) ? s : '';
    },

    contactLabel(wxid) {
      const found = (this.state.contacts || []).find(c => c.wxid === wxid);
      return found ? found.label : wxid;
    },

    sceneLabel(sc) {
      return {
        wechat: '微信',
        douyin: '抖音',
        xiaohongshu: '小红书',
        qq: 'QQ',
        bilibili: 'B站',
        offline: '线下',
        photo: '随手拍',
        note: '随手记',
      }[sc] || '随手记';
    },

    vibeLabel(v) {
      return { humorous: '幽默', warm: '温暖', insight: '干货', aesthetic: '审美', casual: '轻松' }[v] || '轻松';
    },

    tierLabel(t) {
      return { restrained: '克制', playful: '调侃', warm: '温暖' }[t] || '调侃';
    },

    ringLabel(r) {
      return { inner: '核心内环', mid: '稳态中环', outer: '静默外环', paused: '已停机归档' }[r] || r;
    },

    relationKindLabel(k) {
      return {
        introduced_by: '由 TA 介绍',
        colleague: '同事同圈',
        mutual_friend: '共同好友',
        family: '家人亲友',
        same_circle: '同圈层',
        do_not_leak: '防漏嘴隔离',
      }[k] || k;
    },

    get pendingDrops() {
      return (this.socialOs.drops || []).filter(d => d.status === 'pending');
    },

    get filteredDrops() {
      const all = this.socialOs.drops || [];
      if (this.dropStatusFilter === 'pending') return all.filter(d => d.status === 'pending');
      if (this.dropStatusFilter === 'applied') return all.filter(d => d.status === 'applied');
      return all;
    },

    get filteredAmmo() {
      const all = this.socialOs.ammo || [];
      const kw = (this.ammoSearch || '').trim().toLowerCase();
      return all.filter(it => {
        if (this.ammoPlatformFilter !== 'all' && it.source_platform !== this.ammoPlatformFilter) return false;
        if (!kw) return true;
        const hay = (it.title + ' ' + (it.summary || '') + ' ' + (it.tags || []).join(' ')).toLowerCase();
        return hay.includes(kw);
      });
    },

    get filteredOrbitNodes() {
      const nodes = (this.socialOs.orbit && this.socialOs.orbit.nodes) || [];
      const kw = (this.orbitSearch || '').trim().toLowerCase();
      return nodes.filter(n => {
        if (this.orbitFilterSector !== 'all' && n.relation_type !== this.orbitFilterSector) return false;
        if (!kw) return true;
        return String(n.label || '').toLowerCase().includes(kw) || String(n.wxid || '').toLowerCase().includes(kw);
      });
    },

    get selectedOrbitNode() {
      const nodes = (this.socialOs.orbit && this.socialOs.orbit.nodes) || [];
      return nodes.find(n => n.wxid === this.orbitSelectedWxid) || null;
    },

    get selectedChronicle() {
      const map = (this.socialOs.ledger && this.socialOs.ledger.chronicles) || {};
      return map[this.orbitSelectedWxid] || [];
    },

    ledgerX(invest) {
      const v = Math.max(0, Math.min(100, Number(invest || 0)));
      return +(48 + (v / 100) * 444).toFixed(1);
    },

    ledgerY(ret) {
      const v = Math.max(0, Math.min(100, Number(ret || 0)));
      return +(298 - (v / 100) * 268).toFixed(1);
    },

    quadrantChip(q) {
      return {
        mutual: 'chip-ok',
        inbound_warm: 'chip-acc',
        drain: 'chip-bad',
        observe: '',
      }[q] || '';
    },

    renderSocialOsCharts() {
      this.renderOrbitSvg();
      this.renderLedgerSvg();
    },

    renderOrbitSvg() {
      const layer = document.getElementById('twin-orbit-layer') || (this.$refs && this.$refs.orbitLayer);
      if (!layer) return;
      const NS = 'http://www.w3.org/2000/svg';
      const mk = (tag, attrs = {}) => {
        const el = document.createElementNS(NS, tag);
        for (const [k, v] of Object.entries(attrs)) {
          if (v !== undefined && v !== null && v !== '') el.setAttribute(k, String(v));
        }
        return el;
      };
      while (layer.firstChild) layer.removeChild(layer.firstChild);

      const orbit = this.socialOs.orbit || {};
      const cx = (orbit.center && orbit.center.x) || 280;
      const cy = (orbit.center && orbit.center.y) || 220;
      const maxR = (orbit.center && orbit.center.max_r) || 182;

      // 1. 象限扇区底片 + 分界虚线 + 外围角标（最底层）
      const sectorsMeta = [
        { key: 'dating', start: -55, end: 55, mid: 0, text: '恋爱推进', color: '#f6465d' },
        { key: 'friend', start: 55, end: 155, mid: 105, text: '普通朋友', color: '#00a8ff' },
        { key: 'work', start: 155, end: 235, mid: 195, text: '工作/客户', color: '#f0b90b' },
        { key: 'family', start: 235, end: 305, mid: 270, text: '家人长辈', color: '#0ecb81' },
      ];
      for (const sm of sectorsMeta) {
        const a1 = (sm.start * Math.PI) / 180;
        const a2 = (sm.end * Math.PI) / 180;
        const x1 = (cx + maxR * Math.cos(a1)).toFixed(1);
        const y1 = (cy + maxR * Math.sin(a1)).toFixed(1);
        const x2 = (cx + maxR * Math.cos(a2)).toFixed(1);
        const y2 = (cy + maxR * Math.sin(a2)).toFixed(1);
        const largeArc = sm.end - sm.start > 180 ? 1 : 0;
        const isFocus = this.orbitFilterSector === sm.key;
        layer.appendChild(mk('path', {
          d: `M ${cx} ${cy} L ${x1} ${y1} A ${maxR} ${maxR} 0 ${largeArc} 1 ${x2} ${y2} Z`,
          fill: sm.color,
          'fill-opacity': isFocus ? '0.09' : (this.orbitFilterSector === 'all' ? '0.035' : '0.01'),
        }));
        layer.appendChild(mk('line', {
          x1: cx,
          y1: cy,
          x2: x1,
          y2: y1,
          stroke: '#262626',
          'stroke-dasharray': '2 4',
        }));
        const rm = (sm.mid * Math.PI) / 180;
        const lbl = mk('text', {
          x: (cx + (maxR + 18) * Math.cos(rm)).toFixed(1),
          y: (cy + (maxR + 18) * Math.sin(rm) + 3).toFixed(1),
          'text-anchor': 'middle',
          fill: sm.color,
          'fill-opacity': isFocus ? '1' : '0.78',
          'font-size': '10',
          'font-weight': isFocus ? '600' : '400',
        });
        lbl.textContent = sm.text;
        layer.appendChild(lbl);
      }

      // 2. 同心环刻度 + 沿 -55° 扇区分界线放置环标签（位于节点与红线之下）
      const rings = [
        { r: 182, stroke: '#2a2a2a', dash: '3 4' },
        { r: 134, stroke: '#2a2a2a', dash: '3 4' },
        { r: 88, stroke: '#2f2f2f', dash: '' },
        { r: 46, stroke: '#363636', dash: '' },
      ];
      for (const rg of rings) {
        layer.appendChild(mk('circle', {
          cx, cy, r: rg.r,
          fill: 'none', stroke: rg.stroke, 'stroke-dasharray': rg.dash,
          'pointer-events': 'none',
        }));
      }
      const ringLabels = [
        { r: 67, text: '内环' },
        { r: 111, text: '中环' },
        { r: 158, text: '外环' },
      ];
      const divRad = (-55 * Math.PI) / 180;
      for (const rl of ringLabels) {
        const t = mk('text', {
          x: (cx + rl.r * Math.cos(divRad)).toFixed(1),
          y: (cy + rl.r * Math.sin(divRad)).toFixed(1),
          'text-anchor': 'middle',
          fill: '#666666',
          'font-size': '9',
          'pointer-events': 'none',
        });
        t.textContent = rl.text;
        layer.appendChild(t);
      }

      // 3. 中心「我」原点（置于连线与星体之下，不遮挡防漏嘴红线与 ! 徽章）
      layer.appendChild(mk('circle', {
        cx, cy, r: 16, fill: '#121212', stroke: '#00a8ff', 'stroke-width': '1.5', 'pointer-events': 'none',
      }));
      layer.appendChild(mk('circle', {
        cx, cy, r: 16, fill: '#00a8ff', 'fill-opacity': '0.16', 'pointer-events': 'none',
      }));
      const meText = mk('text', {
        x: cx, y: cy + 4, 'text-anchor': 'middle', fill: '#e6e6e6', 'font-size': '11', 'font-weight': '600',
        'pointer-events': 'none',
      });
      meText.textContent = '我';
      layer.appendChild(meText);

      const nodes = this.filteredOrbitNodes;
      const visibleIds = new Set(nodes.map(n => n.wxid));
      if (this.orbitHover && !visibleIds.has(this.orbitHover.wxid)) {
        this.orbitHover = null;
      }
      // 仅渲染两端均在当前筛选视图内的连线，避免悬空断线
      const edges = (orbit.edges || []).filter(e => visibleIds.has(e.src_wxid) && visibleIds.has(e.dst_wxid));
      const normalEdges = edges.filter(e => !e.do_not_leak);
      const leakEdges = edges.filter(e => !!e.do_not_leak);
      const sel = this.orbitSelectedWxid;

      // 4. 普通 1-hop 关系连线
      for (const e of normalEdges) {
        const touchesSel = !sel || e.src_wxid === sel || e.dst_wxid === sel;
        layer.appendChild(mk('line', {
          x1: e.x1,
          y1: e.y1,
          x2: e.x2,
          y2: e.y2,
          stroke: '#00a8ff',
          'stroke-opacity': touchesSel ? '0.58' : '0.22',
          'stroke-width': '1.3',
        }));
      }

      // 5. 防漏嘴隔离红线与中点「!」警示徽章（浮于普通连线与中心圆之上）
      for (const e of leakEdges) {
        const touchesSel = !sel || e.src_wxid === sel || e.dst_wxid === sel;
        layer.appendChild(mk('line', {
          x1: e.x1,
          y1: e.y1,
          x2: e.x2,
          y2: e.y2,
          stroke: '#f6465d',
          'stroke-opacity': touchesSel ? '0.94' : '0.48',
          'stroke-width': '2',
          'stroke-dasharray': '6 3',
        }));
        const mx = ((Number(e.x1) + Number(e.x2)) / 2).toFixed(1);
        const my = ((Number(e.y1) + Number(e.y2)) / 2).toFixed(1);
        layer.appendChild(mk('circle', {
          cx: mx, cy: my, r: '6.5',
          fill: '#121212', stroke: '#f6465d', 'stroke-width': '1.4',
        }));
        const mark = mk('text', {
          x: mx, y: (Number(my) + 3).toFixed(1),
          'text-anchor': 'middle', fill: '#f6465d', 'font-size': '8.5', 'font-weight': '700',
        });
        mark.textContent = '!';
        layer.appendChild(mark);
      }

      // 6. 星体节点（最顶层；支持鼠标与键盘 Enter/Space 聚焦检视）
      for (const n of nodes) {
        const isSel = sel === n.wxid;
        const ariaLabel = `${n.label || n.wxid}，${n.sector_label || ''}，${this.ringLabel(n.ring)}，热度 ${n.heat_score}`;
        const g = mk('g', {
          style: 'cursor:pointer; outline:none;',
          'data-wxid': n.wxid,
          tabindex: '0',
          role: 'button',
          'aria-label': ariaLabel,
        });
        g.addEventListener('click', () => this.selectOrbitNode(n.wxid));
        g.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault();
            this.selectOrbitNode(n.wxid);
          }
        });
        g.addEventListener('mouseenter', () => { this.orbitHover = n; });
        g.addEventListener('focus', () => { this.orbitHover = n; });
        g.addEventListener('mouseleave', () => {
          if (this.orbitHover && this.orbitHover.wxid === n.wxid) this.orbitHover = null;
        });
        g.addEventListener('blur', () => {
          if (this.orbitHover && this.orbitHover.wxid === n.wxid) this.orbitHover = null;
        });

        g.appendChild(mk('circle', {
          cx: n.x,
          cy: n.y,
          r: isSel ? (n.radius_px + 5) : (n.radius_px + 2),
          fill: 'none',
          stroke: isSel ? '#e6e6e6' : n.color,
          'stroke-opacity': isSel ? '0.95' : '0.32',
          'stroke-width': isSel ? '1.8' : '1',
        }));
        g.appendChild(mk('circle', {
          cx: n.x,
          cy: n.y,
          r: n.radius_px,
          fill: n.color,
          'fill-opacity': n.stopped ? '0.42' : '0.9',
        }));
        if (n.do_not_leak_count > 0) {
          g.appendChild(mk('circle', {
            cx: (Number(n.x) + Number(n.radius_px) * 0.72).toFixed(1),
            cy: (Number(n.y) - Number(n.radius_px) * 0.72).toFixed(1),
            r: '3.2',
            fill: '#f6465d',
            stroke: '#121212',
            'stroke-width': '1',
          }));
        }
        const label = mk('text', {
          x: n.x,
          y: (Number(n.y) + Number(n.radius_px) + 13).toFixed(1),
          'text-anchor': 'middle',
          fill: isSel ? '#ffffff' : '#d2d2d2',
          'font-size': '11',
          'font-weight': isSel ? '600' : '400',
        });
        label.textContent = String(n.label || n.wxid) + (n.momentum > 0 ? ' ↑' : (n.momentum < 0 ? ' ↓' : ''));
        g.appendChild(label);
        layer.appendChild(g);
      }
    },

    renderLedgerSvg() {
      const layer = document.getElementById('twin-ledger-layer') || (this.$refs && this.$refs.ledgerLayer);
      if (!layer) return;
      const NS = 'http://www.w3.org/2000/svg';
      const mk = (tag, attrs = {}) => {
        const el = document.createElementNS(NS, tag);
        for (const [k, v] of Object.entries(attrs)) {
          if (v !== undefined && v !== null && v !== '') el.setAttribute(k, String(v));
        }
        return el;
      };
      while (layer.firstChild) layer.removeChild(layer.firstChild);

      // 细网格线（25% / 75%）与刻度标签
      for (const pct of [25, 75]) {
        const gx = this.ledgerX(pct);
        const gy = this.ledgerY(pct);
        layer.appendChild(mk('line', { x1: gx, y1: 30, x2: gx, y2: 298, stroke: '#222222', 'stroke-dasharray': '2 4' }));
        layer.appendChild(mk('line', { x1: 48, y1: gy, x2: 492, y2: gy, stroke: '#222222', 'stroke-dasharray': '2 4' }));
      }
      for (const tick of [0, 50, 100]) {
        const tx = mk('text', { x: this.ledgerX(tick), y: 311, 'text-anchor': 'middle', fill: '#5c5c5c', 'font-size': '9' });
        tx.textContent = String(tick);
        layer.appendChild(tx);
        const ty = mk('text', { x: 40, y: (this.ledgerY(tick) + 3).toFixed(1), 'text-anchor': 'end', fill: '#5c5c5c', 'font-size': '9' });
        ty.textContent = String(tick);
        layer.appendChild(ty);
      }

      const pts = (this.socialOs.ledger && this.socialOs.ledger.points) || [];
      const ptIds = new Set(pts.map(p => p.wxid));
      if (this.ledgerHover && !ptIds.has(this.ledgerHover.wxid)) {
        this.ledgerHover = null;
      }

      // 相同坐标散点确定性微螺旋错开，防完全重合遮挡
      const bucketCount = new Map();
      const placed = [];
      for (const pt of pts) {
        const baseX = this.ledgerX(pt.invest_score);
        const baseY = this.ledgerY(pt.return_score);
        const bucketKey = `${Math.round(baseX / 4)}:${Math.round(baseY / 4)}`;
        const dupIdx = bucketCount.get(bucketKey) || 0;
        bucketCount.set(bucketKey, dupIdx + 1);
        let x = baseX;
        let y = baseY;
        if (dupIdx > 0) {
          const jitterR = Math.min(10, 5 + (dupIdx - 1) * 1.8);
          const jitterAng = dupIdx * 2.1;
          x = +Math.max(54, Math.min(486, baseX + jitterR * Math.cos(jitterAng))).toFixed(1);
          y = +Math.max(36, Math.min(292, baseY + jitterR * Math.sin(jitterAng))).toFixed(1);
        }

        const fill = pt.quadrant === 'mutual'
          ? '#0ecb81'
          : (pt.quadrant === 'drain' ? '#f6465d' : (pt.quadrant === 'inbound_warm' ? '#00a8ff' : '#8a8a8a'));
        const isSel = this.orbitSelectedWxid === pt.wxid;
        const anchor = x < 85 ? 'start' : (x > 455 ? 'end' : 'middle');
        const candidates = [y - 12, y + 18, y - 24, y + 28].map(v => Math.max(20, Math.min(290, v)));
        let ly = candidates[0];
        for (const cand of candidates) {
          const overlaps = placed.some(prev => Math.abs(prev.x - x) < 42 && Math.abs(prev.y - cand) < 13);
          if (!overlaps) {
            ly = cand;
            break;
          }
        }
        placed.push({ x, y: ly });

        const ariaLabel = `${pt.label || pt.wxid}，${pt.quadrant_label || ''}，投入 ${pt.invest_score}，回应 ${pt.return_score}`;
        const g = mk('g', {
          style: 'cursor:pointer; outline:none;',
          'data-wxid': pt.wxid,
          tabindex: '0',
          role: 'button',
          'aria-label': ariaLabel,
        });
        const activate = () => {
          this.ledgerHover = null;
          this.selectOrbitNode(pt.wxid);
          this.orbitSubTab = 'orbit';
          this.$nextTick(() => this.renderOrbitSvg());
        };
        g.addEventListener('click', activate);
        g.addEventListener('keydown', (ev) => {
          if (ev.key === 'Enter' || ev.key === ' ') {
            ev.preventDefault();
            activate();
          }
        });
        g.addEventListener('mouseenter', () => { this.ledgerHover = pt; });
        g.addEventListener('focus', () => { this.ledgerHover = pt; });
        g.addEventListener('mouseleave', () => {
          if (this.ledgerHover && this.ledgerHover.wxid === pt.wxid) this.ledgerHover = null;
        });
        g.addEventListener('blur', () => {
          if (this.ledgerHover && this.ledgerHover.wxid === pt.wxid) this.ledgerHover = null;
        });
        if (isSel) {
          g.appendChild(mk('circle', {
            cx: x, cy: y, r: '11',
            fill: 'none', stroke: '#e6e6e6', 'stroke-width': '1.4', 'stroke-opacity': '0.85',
          }));
        }
        g.appendChild(mk('circle', {
          cx: x, cy: y, r: '7',
          fill, 'fill-opacity': '0.9', stroke: '#121212', 'stroke-width': '1.2',
        }));
        const label = mk('text', {
          x, y: ly,
          'text-anchor': anchor,
          fill: isSel ? '#ffffff' : '#e6e6e6',
          'font-size': '10.5',
          'font-weight': isSel ? '600' : '400',
        });
        label.textContent = String(pt.label || pt.wxid);
        g.appendChild(label);
        layer.appendChild(g);
      }
    },
  };
}
