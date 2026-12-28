/**
 * Twin v2 Personal Social OS 前端模块（零依赖 ES Module，兼容 Alpine.js）。
 * 负责：参谋室（晨报/万能投喂箱/弹药库/AI参谋）与 星盘与棱镜（同心圆轨道/防漏嘴墙/风格棱镜/能量账本）。
 */
export function createSocialOsSlice() {
  return {
    socialOsLoaded: false,
    busySocialOs: false,
    busyDrop: false,
    busyAdvisor: false,
    busyAmmo: false,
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
    dropTargetMap: {},

    advisorInput: '',
    advisorWxid: '',
    advisorMessages: [
      {
        id: 'welcome',
        role: 'assistant',
        text: '这里是参谋室。你可以直接丢进一段跨平台链接/聊天随手记，或者点下方快捷指令让我结合晨报、星盘、语气指纹和防漏嘴墙给你直给建议。',
        suggestions: ['今天先推进谁', '帮我复盘能量账本', '推荐一条弹药', '谁最容易漏嘴'],
        warnings: [],
        meta: 'Personal Social OS v2',
      },
    ],

    ammoForm: { title: '', url: '', source_platform: 'auto', tags: '', vibe: 'casual', summary: '' },
    ammoWxid: '',
    ammoRecs: [],

    orbitSubTab: 'orbit',
    orbitFilterSector: 'all',
    orbitSelectedWxid: '',
    relForm: { dst_wxid: '', relation_kind: 'mutual_friend', note: '', do_not_leak: false },

    toneMirror: null,
    toneTopic: '',
    toneVariants: null,
    toneEditTier: 'playful',
    toneEditOrig: '',
    toneEditDraft: '',

    async loadSocialOs(silent = false) {
      if (!silent) this.busySocialOs = true;
      try {
        const res = await this.api('/api/social_os/overview');
        if (res && res.ok) {
          this.socialOs = res;
          this.socialOsLoaded = true;
          for (const d of (res.drops || [])) {
            if (this.dropTargetMap[d.id] === undefined) {
              this.dropTargetMap[d.id] = d.wxid || '';
            }
          }
          const nodes = (res.orbit && res.orbit.nodes) || [];
          if (nodes.length && (!this.orbitSelectedWxid || !nodes.some(n => n.wxid === this.orbitSelectedWxid))) {
            this.orbitSelectedWxid = nodes[0].wxid;
          }
          if (!this.ammoWxid && nodes.length) this.ammoWxid = nodes[0].wxid;
          if (!this.advisorWxid && nodes.length) this.advisorWxid = '';
          if (this.orbitSelectedWxid && !this.toneMirror) {
            await this.loadToneMirror(this.orbitSelectedWxid);
          }
          if (this.ammoWxid) {
            await this.loadAmmoRecs(this.ammoWxid);
          }
          this.$nextTick(() => this.renderSocialOsCharts());
        }
      } catch (e) {
        if (!silent) this.fail(e, '加载 Social OS 总览失败');
      } finally {
        if (!silent) this.busySocialOs = false;
      }
    },

    async submitDrop() {
      const raw = (this.dropForm.raw_text || '').trim();
      if (!raw) { this.notify('请先粘贴链接、聊天片段或随手备忘', 'warn'); return; }
      this.busyDrop = true;
      try {
        const r = await this.api('/api/social_os/drop', {
          raw_text: raw,
          wxid: this.dropForm.wxid || '',
          source_scene: this.dropForm.source_scene || '',
          use_llm: true,
        });
        if (!r || !r.ok) { this.notify((r && r.error) || '投喂解析失败', 'err'); return; }
        this.dropForm.raw_text = '';
        if (r.drop && r.drop.id) this.dropTargetMap[r.drop.id] = r.drop.wxid || this.dropForm.wxid || '';
        this.notify(
          r.used_llm ? 'AI 已拆解线索并放入待处理箱' : '已按本地规则拆解入箱（无 LLM 亦可全用）',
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
      const targetWxid = this.dropTargetMap[drop.id] || drop.wxid || '';
      if (!saveAsAmmo && !targetWxid && !(drop.parsed_relations || []).length) {
        this.notify('请先为该线索选择关联联系人，或直接点「存为弹药」', 'warn');
        return;
      }
      try {
        const r = await this.api('/api/social_os/drop/apply', {
          id: drop.id,
          target_wxid: targetWxid,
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
      }
    },

    async dismissDropCard(dropId) {
      try {
        await this.api('/api/social_os/drop/dismiss', { id: dropId });
        this.notify('已忽略该投喂线索', 'info');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '忽略失败');
      }
    },

    async askAdvisor(presetText = '') {
      const msg = (presetText || this.advisorInput || '').trim();
      if (!msg) return;
      if (!presetText) this.advisorInput = '';
      this.advisorMessages.push({
        id: 'u_' + Date.now(),
        role: 'user',
        text: msg,
        suggestions: [],
        warnings: [],
        meta: this.advisorWxid ? ('焦点：' + this.contactLabel(this.advisorWxid)) : '全局盘面',
      });
      this.busyAdvisor = true;
      try {
        const r = await this.api('/api/social_os/advisor/chat', {
          message: msg,
          wxid: this.advisorWxid || '',
        });
        this.advisorMessages.push({
          id: 'a_' + Date.now(),
          role: 'assistant',
          text: (r && r.reply) || '暂无建议',
          suggestions: (r && r.suggestions) || [],
          warnings: (r && r.do_not_leak_warnings) || [],
          meta: (r && r.used_llm) ? (r.model_used || 'LLM') : '离线确定性参谋',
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
      try {
        await this.api('/api/social_os/ammo/delete', { id: ammoId });
        this.notify('已删除该条弹药', 'info');
        await this.loadSocialOs(true);
      } catch (e) {
        this.fail(e, '删除弹药失败');
      }
    },

    async loadAmmoRecs(wxid) {
      if (!wxid) { this.ammoRecs = []; return; }
      try {
        const r = await this.api('/api/social_os/ammo/recommend?wxid=' + encodeURIComponent(wxid) + '&limit=3');
        this.ammoRecs = (r && r.items) || [];
      } catch (_) {
        this.ammoRecs = [];
      }
    },

    async copyAmmoAndUse(item, markUsed = false) {
      const text = item.suggested_caption
        ? (item.suggested_caption + (this.safeUrl(item.url) ? '\n' + item.url : ''))
        : (item.title + (this.safeUrl(item.url) ? '\n' + item.url : ''));
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        }
        this.notify('已复制推荐附言' + (this.safeUrl(item.url) ? '与链接' : ''), 'ok');
      } catch (_) {
        this.notify('请手动复制：' + text.slice(0, 32), 'info');
      }
      if (markUsed && this.ammoWxid) {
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
        }
      }
    },

    async selectOrbitNode(wxid) {
      this.orbitSelectedWxid = wxid;
      this.toneVariants = null;
      this.toneEditDraft = '';
      this.toneEditOrig = '';
      const others = (this.state.contacts || []).filter(c => c.wxid !== wxid);
      if (others.length && (!this.relForm.dst_wxid || this.relForm.dst_wxid === wxid)) {
        this.relForm.dst_wxid = others[0].wxid;
      }
      this.$nextTick(() => this.renderSocialOsCharts());
      await this.loadToneMirror(wxid);
    },

    async loadToneMirror(wxid) {
      if (!wxid) { this.toneMirror = null; return; }
      try {
        const r = await this.api('/api/social_os/tone?wxid=' + encodeURIComponent(wxid));
        if (r && r.ok) this.toneMirror = r;
      } catch (_) {
        this.toneMirror = null;
      }
    },

    async saveRelation() {
      if (!this.orbitSelectedWxid || !this.relForm.dst_wxid) {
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
        this.notify('已更新 1-hop 关系与防漏嘴标记', 'ok');
        await this.loadSocialOs(true);
        await this.loadToneMirror(this.orbitSelectedWxid);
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
        if (this.orbitSelectedWxid) await this.loadToneMirror(this.orbitSelectedWxid);
      } catch (e) {
        this.fail(e, '删除关系失败');
      }
    },

    async genToneVariants() {
      if (!this.orbitSelectedWxid) return;
      const msg = (this.toneTopic || '').trim();
      if (!msg) { this.notify('请输入对方消息或你想聊的话题', 'warn'); return; }
      this.busyTone = true;
      try {
        const r = await this.api('/api/social_os/tone/variants', {
          wxid: this.orbitSelectedWxid,
          message: msg,
        });
        if (r && r.ok) {
          this.toneVariants = r;
          const pref = r.preferred_tier || 'playful';
          if (r.variants && r.variants[pref]) {
            this.pickToneVariant(pref, r.variants[pref]);
          }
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
        if (r && r.ok) {
          const delta = (r.edit && r.edit.len_delta) || 0;
          this.notify(`已学习本次改写偏好（字数变化 ${delta >= 0 ? '+' : ''}${delta}）`, 'ok');
          await this.loadToneMirror(this.orbitSelectedWxid);
          await this.loadSocialOs(true);
        }
      } catch (e) {
        this.fail(e, '记录改写失败');
      }
    },

    jumpToChat(wxid) {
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

    get filteredOrbitNodes() {
      const nodes = (this.socialOs.orbit && this.socialOs.orbit.nodes) || [];
      if (this.orbitFilterSector === 'all') return nodes;
      return nodes.filter(n => n.relation_type === this.orbitFilterSector);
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

      // 扇区分界线与外围角标
      const dividers = [-55, 55, 155, 235];
      for (const deg of dividers) {
        const rad = (deg * Math.PI) / 180;
        layer.appendChild(mk('line', {
          x1: cx,
          y1: cy,
          x2: (cx + maxR * Math.cos(rad)).toFixed(1),
          y2: (cy + maxR * Math.sin(rad)).toFixed(1),
          stroke: '#262626',
          'stroke-dasharray': '2 4',
        }));
      }
      const sectorLabels = [
        { deg: 0, text: '恋爱推进', color: '#f6465d' },
        { deg: 105, text: '普通朋友', color: '#00a8ff' },
        { deg: 195, text: '工作/客户', color: '#f0b90b' },
        { deg: 270, text: '家人长辈', color: '#0ecb81' },
      ];
      for (const sl of sectorLabels) {
        const rad = (sl.deg * Math.PI) / 180;
        const t = mk('text', {
          x: (cx + (maxR + 18) * Math.cos(rad)).toFixed(1),
          y: (cy + (maxR + 18) * Math.sin(rad) + 3).toFixed(1),
          'text-anchor': 'middle',
          fill: sl.color,
          'fill-opacity': '0.72',
          'font-size': '10',
        });
        t.textContent = sl.text;
        layer.appendChild(t);
      }

      const nodes = this.filteredOrbitNodes;
      const visibleIds = new Set(nodes.map(n => n.wxid));
      const edges = (orbit.edges || []).filter(
        e => this.orbitFilterSector === 'all' || visibleIds.has(e.src_wxid) || visibleIds.has(e.dst_wxid),
      );
      const sel = this.orbitSelectedWxid;

      // 1-hop 关系连线与防漏嘴中点警示标记
      for (const e of edges) {
        const touchesSel = !sel || e.src_wxid === sel || e.dst_wxid === sel;
        const isLeak = !!e.do_not_leak;
        layer.appendChild(mk('line', {
          x1: e.x1,
          y1: e.y1,
          x2: e.x2,
          y2: e.y2,
          stroke: isLeak ? '#f6465d' : '#00a8ff',
          'stroke-opacity': isLeak ? (touchesSel ? '0.92' : '0.45') : (touchesSel ? '0.58' : '0.22'),
          'stroke-width': isLeak ? '2' : '1.3',
          'stroke-dasharray': isLeak ? '6 3' : '',
        }));
        if (isLeak) {
          const mx = ((Number(e.x1) + Number(e.x2)) / 2).toFixed(1);
          const my = ((Number(e.y1) + Number(e.y2)) / 2).toFixed(1);
          layer.appendChild(mk('circle', {
            cx: mx, cy: my, r: '6',
            fill: '#121212', stroke: '#f6465d', 'stroke-width': '1.4',
          }));
          const mark = mk('text', {
            x: mx, y: (Number(my) + 3).toFixed(1),
            'text-anchor': 'middle', fill: '#f6465d', 'font-size': '8', 'font-weight': '700',
          });
          mark.textContent = '!';
          layer.appendChild(mark);
        }
      }

      // 星体节点（textContent 防 XSS）
      for (const n of nodes) {
        const isSel = sel === n.wxid;
        const g = mk('g', { style: 'cursor:pointer', 'data-wxid': n.wxid });
        g.addEventListener('click', () => this.selectOrbitNode(n.wxid));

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

      const pts = (this.socialOs.ledger && this.socialOs.ledger.points) || [];
      const placed = [];
      for (const pt of pts) {
        const x = this.ledgerX(pt.invest_score);
        const y = this.ledgerY(pt.return_score);
        const fill = pt.quadrant === 'mutual'
          ? '#0ecb81'
          : (pt.quadrant === 'drain' ? '#f6465d' : (pt.quadrant === 'inbound_warm' ? '#00a8ff' : '#8a8a8a'));
        const isSel = this.orbitSelectedWxid === pt.wxid;
        // 简单防重叠标签偏移
        let ly = y - 12;
        for (const prev of placed) {
          if (Math.abs(prev.x - x) < 34 && Math.abs(prev.y - ly) < 12) ly = y + 18;
        }
        placed.push({ x, y: ly });

        const g = mk('g', { style: 'cursor:pointer', 'data-wxid': pt.wxid });
        g.addEventListener('click', () => {
          this.selectOrbitNode(pt.wxid);
          this.orbitSubTab = 'orbit';
          this.$nextTick(() => this.renderOrbitSvg());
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
          'text-anchor': 'middle',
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
