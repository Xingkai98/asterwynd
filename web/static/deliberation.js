// Deliberation tab (issue #357 P1) — read-only reports, assertion cards,
// evidence modal, conflicts/dissent, trace and actual cost accounting.
// Untrusted report content is rendered with DOM node textContent only.
(function () {
  'use strict';

  const state = {
    visible: false,
    workspaces: [],
    workspace: '',
    statusFilter: '',
    items: [],
    selectedId: null,
    detail: null,
    workflow: null,
    subtab: 'report',
    activeData: null,
    traceEvents: [],
    ws: null,
    pollTimer: null,
    listLoading: false,
    detailLoading: false,
    modal: null,
  };

  function el(id) {
    return document.getElementById(id);
  }

  function create(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function showStatus(text, isError) {
    const node = el('status');
    if (!node) return;
    node.textContent = text || '';
    node.classList.toggle('error', !!isError);
  }

  function withWorkspace(path, extra) {
    const params = new URLSearchParams(extra || {});
    if (state.workspace) params.set('workspace', state.workspace);
    const qs = params.toString();
    return qs ? `${path}?${qs}` : path;
  }

  async function api(path, options) {
    const opts = Object.assign({ headers: { 'Content-Type': 'application/json' } }, options || {});
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (err) {
      return { ok: false, status: 0, body: { error_code: 'network_error', message: String(err) } };
    }
    let body = null;
    try { body = await resp.json(); } catch (e) { body = null; }
    return { ok: resp.ok, status: resp.status, body: body || {} };
  }

  function errorText(resp) {
    const b = (resp && resp.body) || {};
    return b.message || b.error_code || b.error || `HTTP ${(resp && resp.status) || 0}`;
  }

  function fmtUsd(value) {
    if (value == null || Number.isNaN(Number(value))) return 'n/a';
    return `$${Number(value).toFixed(6)}`;
  }

  function fmtSeconds(value) {
    if (value == null || Number.isNaN(Number(value))) return 'n/a';
    return `${Number(value).toFixed(2)}s`;
  }

  function safeSubjectLink(subject) {
    if (!subject || typeof subject !== 'string') return null;
    const match = subject.match(/^([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#(\d+)$/);
    if (!match) return null;
    return `https://github.com/${encodeURIComponent(match[1].split('/')[0])}/${encodeURIComponent(match[1].split('/')[1])}/pull/${encodeURIComponent(match[2])}`;
  }

  async function loadWorkspaces() {
    const resp = await api('/api/workspaces');
    if (!resp.ok) return;
    state.workspaces = (resp.body.workspaces || []).map(w => w.path).filter(Boolean);
    const select = el('delib-workspace-select');
    if (!select) return;
    clear(select);
    state.workspaces.forEach(path => {
      const opt = document.createElement('option');
      opt.value = path;
      opt.textContent = path;
      select.appendChild(opt);
    });
    const urlParams = new URLSearchParams(window.location.search);
    const urlWs = urlParams.get('workspace');
    if (urlWs && state.workspaces.includes(urlWs)) state.workspace = urlWs;
    if (!state.workspace) state.workspace = state.workspaces[0] || '';
    select.value = state.workspace;
  }

  async function loadList() {
    if (!state.workspace) {
      const list = el('delib-list');
      if (list) { clear(list); list.appendChild(create('div', 'delib-empty', '无可用 workspace')); }
      return;
    }
    state.listLoading = true;
    const extra = {};
    if (state.statusFilter) extra.status = state.statusFilter;
    const resp = await api(withWorkspace('/api/deliberations', extra));
    state.listLoading = false;
    if (!resp.ok) {
      const list = el('delib-list');
      if (list) {
        clear(list);
        list.appendChild(create('div', 'delib-empty', `加载失败：${errorText(resp)}`));
      }
      return;
    }
    state.items = resp.body.deliberations || [];
    renderList();
  }

  function renderList() {
    const list = el('delib-list');
    if (!list) return;
    clear(list);
    if (!state.items.length) {
      list.appendChild(create('div', 'delib-empty', '暂无审议记录'));
      return;
    }
    state.items.forEach(item => {
      const row = create('button', 'delib-list-item' + (item.deliberation_id === state.selectedId ? ' active' : ''));
      row.type = 'button';
      row.dataset.id = item.deliberation_id;
      const title = item.subject || item.deliberation_id;
      row.appendChild(create('div', 'delib-list-title', title));
      const meta = create('div', 'delib-list-meta');
      const profile = item.profile || {};
      meta.appendChild(create('span', 'delib-chip', `${profile.id || '?'}@${profile.version || '?'}`));
      meta.appendChild(create('span', `delib-chip status-${item.status || 'unknown'}`, item.status || 'unknown'));
      if (item.workflow_status && item.workflow_status !== item.status) {
        meta.appendChild(create('span', 'delib-chip subtle', `wf:${item.workflow_status}`));
      }
      meta.appendChild(create('span', 'delib-list-sub', `${item.participants_count || 0} participants`));
      if (item.cost_usd != null) meta.appendChild(create('span', 'delib-list-sub', fmtUsd(item.cost_usd)));
      row.appendChild(meta);
      row.addEventListener('click', () => selectDeliberation(item.deliberation_id));
      list.appendChild(row);
    });
  }

  function closeWs() {
    if (state.ws) {
      try { state.ws.close(); } catch (e) { /* ignore */ }
      state.ws = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function wsTerminal(detail) {
    return !!(detail && (detail.terminal || detail.published ||
      detail.status === 'orphaned' || detail.status === 'incomplete' ||
      detail.status === 'terminal' || detail.status === 'published'));
  }

  function updateSubtabAria() {
    document.querySelectorAll('.delib-subtab').forEach(btn => {
      const selected = btn.dataset.delibSubtab === state.subtab;
      btn.classList.toggle('active', selected);
      btn.setAttribute('aria-selected', selected ? 'true' : 'false');
      btn.setAttribute('tabindex', selected ? '0' : '-1');
    });
  }

  function renderRunningProgress() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', 'running：报告尚未发布，等待无模型结算完成。'));
    renderProgressBar(content);
  }

  function startPolling(id) {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      if (!state.visible || state.selectedId !== id || !state.workspace) return;
      try {
        const [detailResp, wfResp] = await Promise.all([
          api(withWorkspace(`/api/deliberations/${encodeURIComponent(id)}`)),
          api(withWorkspace(`/api/deliberations/${encodeURIComponent(id)}/workflow`)),
        ]);
        if (!detailResp.ok || state.selectedId !== id) return;
        state.detail = detailResp.body;
        if (wfResp.ok) state.workflow = wfResp.body;
        renderDetailHeader();
        if (wsTerminal(state.detail)) {
          closeWs();
          await loadSubtabData();
        } else if (state.subtab === 'report') {
          renderRunningProgress();
        }
      } catch (e) { /* polling fallback keeps retrying */ }
    }, 2000);
  }

  function openWs(id) {
    closeWs();
    if (!state.workspace || typeof WebSocket === 'undefined') {
      startPolling(id);
      return;
    }
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const params = new URLSearchParams({ workspace: state.workspace });
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/deliberations/${encodeURIComponent(id)}?${params.toString()}`);
    state.ws = ws;
    ws.onmessage = (event) => {
      let msg;
      try { msg = JSON.parse(event.data); } catch (e) { return; }
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'deliberation_snapshot') {
        if (msg.deliberation && state.selectedId === id) {
          state.detail = msg.deliberation;
          state.workflow = msg.workflow;
          if (Array.isArray(msg.events)) {
            state.traceEvents = msg.events.slice();
            if (state.subtab === 'trace') renderTrace(state.traceEvents);
          }
          renderDetailHeader();
          if (wsTerminal(msg.deliberation)) {
            closeWs();
            loadSubtabData();
          } else if (state.subtab === 'report') {
            renderRunningProgress();
          }
        }
      } else if (msg.type === 'deliberation_event') {
        state.traceEvents.push(msg.event);
        if (state.subtab === 'trace') renderTrace(state.traceEvents);
      } else if (msg.type === 'deliberation_error') {
        showStatus(msg.message || msg.error_code || 'deliberation ws error', true);
      }
    };
    ws.onerror = () => {
      if (state.ws === ws) {
        showStatus('deliberation ws 连接异常，切换轮询回退', true);
      }
    };
    ws.onclose = () => {
      if (state.ws === ws) {
        state.ws = null;
        if (state.visible && state.selectedId === id && state.detail && !wsTerminal(state.detail)) {
          startPolling(id);
        }
      }
    };
  }

  async function selectDeliberation(id) {
    state.selectedId = id;
    state.traceEvents = [];
    state.activeData = null;
    state.subtab = 'report';
    updateSubtabAria();
    const url = new URL(window.location.href);
    url.searchParams.set('tab', 'deliberation');
    url.searchParams.set('id', id);
    if (state.workspace) url.searchParams.set('workspace', state.workspace);
    window.history.replaceState(null, '', url.toString());
    renderList();
    await loadDetail();
  }

  async function loadDetail() {
    if (!state.selectedId || !state.workspace) return;
    state.detailLoading = true;
    const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}`));
    state.detailLoading = false;
    if (!resp.ok) {
      state.detail = null;
      showStatus(errorText(resp), true);
      renderEmptyDetail(`加载失败：${errorText(resp)}`);
      return;
    }
    state.detail = resp.body;
    const wfResp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/workflow`));
    state.workflow = wfResp.ok ? wfResp.body : null;
    renderDetailHeader();
    const body = el('delib-detail-body');
    if (body) body.hidden = false;
    if (state.detail.status === 'running') {
      openWs(state.selectedId);
      renderRunningProgress();
    } else {
      closeWs();
      await loadSubtabData();
    }
  }

  function renderEmptyDetail(message) {
    const header = el('delib-detail-header');
    if (header) {
      clear(header);
      header.appendChild(create('div', 'delib-placeholder', message || '请选择一次审议'));
    }
    const body = el('delib-detail-body');
    if (body) body.hidden = true;
  }

  function renderDetailHeader() {
    const header = el('delib-detail-header');
    const headerBadges = el('delib-header-badges');
    const denomNode = el('delib-denominators');
    const participantsNode = el('delib-participants');
    const cancelBtn = el('delib-cancel-btn');
    const d = state.detail;
    if (!d) { renderEmptyDetail('未找到审议'); return; }
    const title = d.subject || d.deliberation_id;
    if (header) {
      clear(header);
      const titleRow = create('div', 'delib-title-row');
      const link = safeSubjectLink(title);
      if (link) {
        const a = create('a', 'delib-subject-link', title);
        a.href = link;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        titleRow.appendChild(a);
      } else {
        titleRow.appendChild(create('h2', 'delib-title', title));
      }
      header.appendChild(titleRow);
      const sub = create('div', 'delib-subline');
      const profile = d.profile || {};
      sub.appendChild(create('span', '', `profile ${profile.id || '?'}@${profile.version || '?'}`));
      sub.appendChild(create('span', '', `id ${d.deliberation_id}`));
      sub.appendChild(create('span', '', `evidence_scope ${d.evidence_scope || 'n/a'}`));
      if (d.started_at) sub.appendChild(create('span', '', `started ${d.started_at}`));
      if (d.duration_s != null) sub.appendChild(create('span', '', `duration ${fmtSeconds(d.duration_s)}`));
      header.appendChild(sub);
    }
    if (headerBadges) {
      clear(headerBadges);
      const profile = d.profile || {};
      headerBadges.appendChild(create('span', 'delib-chip', `${profile.id || '?'}@${profile.version || '?'}`));
      headerBadges.appendChild(create('span', `delib-chip status-${d.status || 'unknown'}`, `status ${d.status || 'unknown'}`));
      headerBadges.appendChild(create('span', 'delib-chip', `completeness ${d.completeness || 'n/a'}`));
      headerBadges.appendChild(create('span', 'delib-chip', `workflow_status ${d.workflow_status || 'n/a'}`));
      if (d.publication_status) headerBadges.appendChild(create('span', 'delib-chip', `publication ${d.publication_status}`));
      if (d.orphaned) headerBadges.appendChild(create('span', 'delib-chip warn', 'orphaned/incomplete'));
      if (d.accounting_incomplete) headerBadges.appendChild(create('span', 'delib-chip warn', 'accounting_incomplete'));
      if (d.usage_unknown) headerBadges.appendChild(create('span', 'delib-chip warn', 'usage_unknown'));
      if (d.estimated) headerBadges.appendChild(create('span', 'delib-chip warn', 'estimated'));
      if (d.accounting_status && d.accounting_status.aggregation_llm_calls != null) {
        headerBadges.appendChild(create('span', 'delib-chip', `aggregation_llm_calls ${d.accounting_status.aggregation_llm_calls}`));
      }
      if (d.orphan_reason) headerBadges.appendChild(create('span', 'delib-chip warn', d.orphan_reason));
    }
    if (denomNode) {
      clear(denomNode);
      const den = d.denominators || {};
      const expected = den.expected_participants != null ? den.expected_participants : 'n/a';
      denomNode.appendChild(create('div', 'delib-denom-box', `预期参与者 ${expected}`));
      denomNode.appendChild(create('div', 'delib-denom-box', `实际有效原件 ${den.valid_originals != null ? den.valid_originals : 0}`));
      denomNode.appendChild(create('div', 'delib-denom-box', `检查覆盖 ${den.checks_covered || '0/0'}`));
      const acct = d.accounting_status || {};
      denomNode.appendChild(create('div', 'delib-denom-box', `aggregation_llm_calls ${acct.aggregation_llm_calls != null ? acct.aggregation_llm_calls : 'n/a'} · phase=${acct.phase_workflow_aggregation_count != null ? acct.phase_workflow_aggregation_count : 'n/a'} · wf_id_null=${acct.workflow_id_null_count != null ? acct.workflow_id_null_count : 'n/a'}`));
      const limits = d.effective_limits || {};
      if (limits.max_total_tokens != null || limits.max_total_cost_usd != null) {
        denomNode.appendChild(create('div', 'delib-denom-box', `预算 tokens ${acct.input_tokens != null ? acct.input_tokens + acct.output_tokens : 'n/a'}/${limits.max_total_tokens != null ? limits.max_total_tokens : 'n/a'} · cost ${fmtUsd(acct.cost_usd)}/${fmtUsd(limits.max_total_cost_usd)}`));
      }
    }
    if (participantsNode) {
      clear(participantsNode);
      const parts = d.participants || [];
      if (parts.length) {
        participantsNode.appendChild(create('div', 'delib-section-label', '参与者'));
        const wrap = create('div', 'delib-participant-list');
        const families = {};
        parts.forEach(p => {
          if (p.family) families[p.family] = (families[p.family] || 0) + 1;
        });
        parts.forEach(p => {
          const card = create('div', 'delib-participant');
          const pid = p.participant_id || p.id || '?';
          card.appendChild(create('strong', '', `${pid} · ${p.role || '?'}`));
          card.appendChild(create('span', 'delib-chip', `${p.model_key || '?'} → ${p.provider || '?'}/${p.model || '?'}`));
          card.appendChild(create('span', 'delib-chip', `family ${p.family || 'unknown'}`));
          if (p.limits) card.appendChild(create('span', 'delib-list-sub', `limits max_tokens=${p.limits.max_tokens} max_time_s=${p.limits.max_time_s} max_calls=${p.limits.max_calls}`));
          if (p.family && families[p.family] > 1) card.appendChild(create('span', 'delib-chip warn', 'same family correlation'));
          wrap.appendChild(card);
        });
        participantsNode.appendChild(wrap);
      }
    }
    if (cancelBtn) {
      cancelBtn.hidden = d.status !== 'running';
      cancelBtn.disabled = d.status !== 'running';
    }
    const actions = document.querySelector('.delib-actions');
    if (actions) actions.hidden = false;
  }

  function loadSubtabData() {
    if (!state.selectedId || !state.workspace) return;
    const subtab = state.subtab;
    if (subtab === 'trace') return loadTrace();
    if (subtab === 'evidence') return loadEvidence();
    if (subtab === 'cost') return loadCost();
    if (subtab === 'conflicts') return loadConflicts();
    if (subtab === 'opinions') return loadOpinions();
    return loadReport();
  }

  async function loadReport() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载报告…'));
    const [reportResp, conclusionsResp] = await Promise.all([
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'report' })),
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'conclusions', limit: 20000 })),
    ]);
    if (!reportResp.ok) {
      clear(content);
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(reportResp)}`));
      return;
    }
    clear(content);
    renderProgressBar(content);
    renderReportOverview(content, reportResp.body);
    renderMatters(content, reportResp.body.matters || []);
    if (!conclusionsResp.ok) {
      content.appendChild(create('div', 'delib-empty', `结论加载失败：${errorText(conclusionsResp)}`));
      return;
    }
    const items = conclusionsResp.body.items || [];
    if (!items.length) {
      content.appendChild(create('div', 'delib-empty', '未发现可报告条目；本报告不构成任何审批结论。'));
      return;
    }
    const columns = create('div', 'delib-columns');
    const grouped = {};
    items.forEach(item => {
      const key = item.disposition || item.kind || 'unclassified';
      (grouped[key] = grouped[key] || []).push(item);
    });
    Object.keys(grouped).sort().forEach(disposition => {
      const col = create('div', 'delib-column');
      col.appendChild(create('h3', 'delib-column-title', `${disposition} (${grouped[disposition].length})`));
      grouped[disposition].forEach(item => col.appendChild(renderConclusionCard(item)));
      columns.appendChild(col);
    });
    content.appendChild(columns);
    state.activeData = { report: reportResp.body, conclusions: items };
  }

  function renderProgressBar(container) {
    const wf = state.workflow;
    if (!wf || !Array.isArray(wf.nodes) || !wf.nodes.length) return;
    const box = create('div', 'delib-progress-bar');
    box.appendChild(create('div', 'delib-section-label', '进度 / 阶段状态'));
    const nodes = wf.nodes || [];
    const counts = {};
    nodes.forEach(n => { const st = n.status || 'unknown'; counts[st] = (counts[st] || 0) + 1; });
    box.appendChild(create('div', 'delib-muted',
      `nodes ${nodes.length} · edges ${(wf.edges || []).length} · ` +
      Object.keys(counts).sort().map(k => `${k}=${counts[k]}`).join(' ')));
    const strip = create('div', 'delib-stage-strip');
    nodes.forEach(n => {
      const chip = create('span', `delib-chip status-${n.status || 'unknown'}`,
        `${n.id || '?'}${n.kind ? '(' + n.kind + ')' : ''}: ${n.status || 'unknown'}`);
      strip.appendChild(chip);
    });
    box.appendChild(strip);
    container.appendChild(box);
  }

  function renderMatters(container, matters) {
    if (!matters || !matters.length) return;
    const box = create('div', 'delib-matters');
    box.appendChild(create('div', 'delib-section-label', `Matters / 议题 (${matters.length})`));
    matters.forEach(matter => {
      const card = create('div', 'delib-matter-card');
      card.appendChild(create('strong', '', `${matter.id || ''} · ${matter.kind || 'proposition'}`));
      if (matter.statement) card.appendChild(create('div', 'delib-muted', `statement: ${matter.statement}`));
      if (matter.ref) card.appendChild(create('div', 'delib-muted', `ref: ${matter.ref}`));
      const positions = matter.positions || [];
      if (positions.length) {
        positions.forEach(pos => {
          card.appendChild(create('div', 'delib-muted',
            `claims: ${(pos.claim_ids || []).join(', ') || '-'} · options: ${(pos.option_ids || []).join(', ') || '-'}`));
        });
      }
      if (matter.grouping_ids && matter.grouping_ids.length) {
        card.appendChild(create('div', 'delib-muted', `grouping_ids: ${matter.grouping_ids.join(', ')}`));
      }
      if (matter.pending_ids && matter.pending_ids.length) {
        card.appendChild(create('div', 'delib-muted', `pending: ${matter.pending_ids.join(', ')}`));
      }
      box.appendChild(card);
    });
    container.appendChild(box);
  }

  function renderReportOverview(container, data) {
    const box = create('div', 'delib-report-overview');
    box.appendChild(create('div', 'delib-section-label', '报告摘要（只读投影）'));
    if (data.missing && data.missing.length) {
      box.appendChild(create('div', 'delib-warning', `missing / gaps: ${data.missing.length}`));
    }
    const rec = data.recommendation;
    if (rec) {
      const recBox = create('div', 'delib-recommendation');
      recBox.appendChild(create('strong', '', `recommendation: ${rec.verdict || 'n/a'}`));
      if (rec.text) recBox.appendChild(create('div', '', rec.text));
      box.appendChild(recBox);
    } else {
      box.appendChild(create('div', 'delib-muted', '无 profile recommendation（以结论与证据为准，交由人决定）。'));
    }
    if (data.groups && data.groups.length) {
      box.appendChild(create('div', 'delib-muted', `展示分组 ${data.groups.length} 个（仅展示，不共享核验）`));
    }
    if (data.matters && data.matters.length) {
      box.appendChild(create('div', 'delib-muted', `Matters ${data.matters.length} 个`));
    }
    if (data.unmentioned_by_analyst && data.unmentioned_by_analyst.length) {
      box.appendChild(create('div', 'delib-muted', `unmentioned_by_analyst: ${data.unmentioned_by_analyst.length}`));
    }
    if (data.unassigned && data.unassigned.length) {
      box.appendChild(create('div', 'delib-muted', `unassigned: ${data.unassigned.length}`));
    }
    container.appendChild(box);
  }

  function renderConclusionCard(item) {
    const card = create('article', 'delib-conclusion-card');
    const head = create('div', 'delib-card-head');
    head.appendChild(create('strong', '', item.id || 'conclusion'));
    head.appendChild(create('span', 'delib-chip', item.kind || 'conclusion'));
    if (item.verification) head.appendChild(create('span', 'delib-chip', `verification ${item.verification}`));
    if (item.display_status) head.appendChild(create('span', 'delib-chip', `display ${item.display_status}`));
    if (item.disposition) head.appendChild(create('span', 'delib-chip', `disposition ${item.disposition}`));
    if (item.impact) head.appendChild(create('span', 'delib-chip', `impact ${item.impact}`));
    card.appendChild(head);
    card.appendChild(create('p', 'delib-proposition', item.proposition || ''));
    if (item.applies_when) card.appendChild(create('div', 'delib-muted', `applies_when: ${item.applies_when}`));
    if (item.action) card.appendChild(create('div', 'delib-muted', `action: ${item.action}`));
    if (item.expected) card.appendChild(create('div', 'delib-muted', `expected: ${item.expected}`));
    if (item.reason_code) card.appendChild(create('div', 'delib-muted', `reason: ${item.reason_code}`));
    if (item.gap_reasons && item.gap_reasons.length) {
      card.appendChild(create('div', 'delib-gap', `gap_reasons: ${(item.gap_reasons || []).join(', ')}`));
    }
    if (item.verification_next && item.verification_next.length) {
      card.appendChild(create('div', 'delib-muted', `verification_next: ${(item.verification_next || []).join(', ')}`));
    }
    if (item.human_required) card.appendChild(create('div', 'delib-chip warn', 'human decision required'));
    const view = item.assertion_view;
    if (view) {
      const assertion = create('div', 'delib-assertion-card');
      assertion.appendChild(create('div', 'delib-section-label', '断言视图'));
      assertion.appendChild(create('div', 'delib-assertion-meta',
        `assertion_id ${view.assertion_id || ''} · predicate ${view.predicate || ''} · expected ${view.expected || ''}`));
      assertion.appendChild(create('div', 'delib-assertion-meta',
        `validation ${view.validation || ''} · verification ${view.verification || ''}`));
      assertion.appendChild(create('div', 'delib-assertion-detail', `scope: ${JSON.stringify(view.scope)}`));
      assertion.appendChild(create('div', 'delib-assertion-detail', `params: ${JSON.stringify(view.params)}`));
      if (view.redactions && view.redactions.length) {
        assertion.appendChild(create('div', 'delib-chip warn', `redactions ${view.redactions.length}`));
      }
      const evList = create('div', 'delib-evidence-list');
      if (!view.evidence || !view.evidence.length) {
        evList.appendChild(create('div', 'delib-muted', '空证据：缺证原因见 gap_reasons / verification_next'));
      } else {
        view.evidence.forEach(ev => {
          const row = create('div', 'delib-evidence-row');
          row.appendChild(create('span', '', `${ev.evidence_id} · tier ${ev.source_tier}`));
          row.appendChild(create('span', 'delib-chip', `relation ${ev.relation}`));
          row.appendChild(create('span', 'delib-chip', `effective ${ev.effective_relation}`));
          row.appendChild(create('span', 'delib-chip', `mapping ${ev.mapping_result}`));
          const btn = create('button', 'delib-link-btn', '证据详情');
          btn.type = 'button';
          btn.addEventListener('click', () => openEvidenceModal(ev.evidence_id));
          row.appendChild(btn);
          evList.appendChild(row);
        });
      }
      assertion.appendChild(evList);
      card.appendChild(assertion);
    } else {
      card.appendChild(create('div', 'delib-muted', '非断言类结论（取舍/待决/问题）：不构造断言视图，需人决定。'));
    }
    if (item.claim_ids && item.claim_ids.length) {
      card.appendChild(create('div', 'delib-muted', `claims: ${item.claim_ids.join(', ')}`));
    }
    if (item.evidence_ids && item.evidence_ids.length) {
      card.appendChild(create('div', 'delib-muted', `evidence: ${item.evidence_ids.join(', ')}`));
    }
    if (item.conflict_ids && item.conflict_ids.length) {
      card.appendChild(create('div', 'delib-muted', `conflicts: ${item.conflict_ids.join(', ')}`));
    }
    if (item.dissent_ids && item.dissent_ids.length) {
      card.appendChild(create('div', 'delib-muted', `dissent: ${item.dissent_ids.join(', ')}`));
    }
    return card;
  }

  async function loadOpinions() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载观点对比…'));
    const [reportResp, conclusionsResp] = await Promise.all([
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'report' })),
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'conclusions', limit: 20000 })),
    ]);
    clear(content);
    if (!reportResp.ok) {
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(reportResp)}`));
      return;
    }
    const report = reportResp.body;
    const groups = report.groups || [];
    const options = report.options || [];
    const matters = report.matters || [];
    const wrap = create('div', 'delib-opinions');
    if (matters.length) {
      wrap.appendChild(create('div', 'delib-section-label', `Matters / 议题 (${matters.length})`));
      matters.forEach(matter => {
        const mcard = create('div', 'delib-matter-card');
        mcard.appendChild(create('strong', '', `${matter.id || ''} · ${matter.kind || 'proposition'}`));
        if (matter.statement) mcard.appendChild(create('div', 'delib-muted', `statement: ${matter.statement}`));
        if (matter.ref) mcard.appendChild(create('div', 'delib-muted', `ref: ${matter.ref}`));
        (matter.positions || []).forEach(pos => {
          mcard.appendChild(create('div', 'delib-muted',
            `positions: claims=${(pos.claim_ids || []).join(', ') || '-'} options=${(pos.option_ids || []).join(', ') || '-'}`));
        });
        wrap.appendChild(mcard);
      });
    }
    wrap.appendChild(create('div', 'delib-muted', 'DisplayGroup 仅影响展示与阅读顺序，可撤销，不共享核验/来源/异议；未建立关系的项保持 unknown。'));
    if (groups.length) {
      groups.forEach(group => {
        const card = create('div', 'delib-conflict-card');
        card.appendChild(create('strong', '', `group ${group.id || ''} · ${group.origin || 'analyst'} · relation ${group.relation || 'related'}`));
        card.appendChild(create('div', 'delib-muted', `origin=${group.origin || 'analyst'} validation=${group.validation || ''} revocable=${group.revocable !== false}`));
        if (group.grouping_policy) card.appendChild(create('div', 'delib-muted', `grouping_policy: ${group.grouping_policy}`));
        card.appendChild(create('div', '', `members: ${(group.members || []).join(', ')}`));
        if (group.rationale) card.appendChild(create('div', 'delib-muted', `rationale: ${Array.isArray(group.rationale) ? group.rationale.join('; ') : group.rationale}`));
        if (group.related && group.related.length) {
          group.related.forEach(rel => {
            card.appendChild(create('div', 'delib-muted', `related ${rel.left} ↔ ${rel.right} (${rel.relation}) ${rel.common_mechanism ? 'mechanism=' + rel.common_mechanism : ''}`));
          });
        }
        if (group.revocable !== false && group.id) {
          const revokeBtn = create('button', 'delib-link-btn', '撤销展示分组（仅展示层）');
          revokeBtn.type = 'button';
          revokeBtn.addEventListener('click', async () => {
            const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/groups/${encodeURIComponent(group.id)}/revoke`), {
              method: 'POST',
              body: JSON.stringify({ reason: 'user revoked' }),
            });
            if (!resp.ok) {
              showStatus(errorText(resp), true);
              return;
            }
            await loadOpinions();
          });
          card.appendChild(revokeBtn);
        }
        wrap.appendChild(card);
      });
    } else {
      wrap.appendChild(create('div', 'delib-empty', '无可撤销展示分组（未建立关系的项标 unknown）。'));
    }
    if (options.length) {
      wrap.appendChild(create('h3', 'delib-section-label', '候选方案'));
      options.forEach(opt => {
        const card = create('div', 'delib-conflict-card');
        card.appendChild(create('strong', '', `${opt.id || ''} · ${opt.title || ''}`));
        if (opt.assumptions) card.appendChild(create('div', 'delib-muted', `assumptions: ${JSON.stringify(opt.assumptions)}`));
        if (opt.risks) card.appendChild(create('div', 'delib-muted', `risks: ${JSON.stringify(opt.risks)}`));
        wrap.appendChild(card);
      });
    }
    if (conclusionsResp.ok && (conclusionsResp.body.items || []).length) {
      wrap.appendChild(create('div', 'delib-section-label', '结论对照'));
      const cols = create('div', 'delib-columns');
      (conclusionsResp.body.items || []).forEach(item => {
        const mini = create('div', 'delib-mini-card');
        mini.appendChild(create('strong', '', `${item.id} · ${item.disposition || item.kind || ''}`));
        mini.appendChild(create('div', '', item.proposition || ''));
        mini.appendChild(create('div', 'delib-muted', `verification=${item.verification || 'n/a'} display=${item.display_status || 'n/a'}`));
        cols.appendChild(mini);
      });
      wrap.appendChild(cols);
    }
    content.appendChild(wrap);
  }

  async function loadConflicts() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载冲突与少数派…'));
    const [confResp, reportResp] = await Promise.all([
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'conflicts', limit: 20000 })),
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'report' })),
    ]);
    clear(content);
    if (!confResp.ok) {
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(confResp)}`));
      return;
    }
    const items = confResp.body.items || [];
    const wrap = create('div', 'delib-conflicts');
    if (!items.length) wrap.appendChild(create('div', 'delib-empty', '无冲突/少数派记录'));
    items.forEach(item => {
      const card = create('div', 'delib-conflict-card');
      card.appendChild(create('strong', '', `${item.record_type || 'conflict'} ${item.id || ''} · ${item.kind || ''} · ${item.status || ''}`));
      if (item.origin) card.appendChild(create('div', 'delib-muted', `origin=${item.origin} validation=${item.validation || ''}`));
      if (item.matter_id) card.appendChild(create('div', 'delib-muted', `matter=${item.matter_id}`));
      if (item.sides && item.sides.length) {
        item.sides.forEach((side, idx) => {
          card.appendChild(create('div', 'delib-side', `side ${idx + 1}: claims=${(side.claim_ids || []).join(',')} assertions=${(side.assertion_ids || []).join(',')} evidence=${(side.evidence_ids || []).join(',')}`));
        });
      }
      if (item.rationale && item.rationale.length) {
        card.appendChild(create('div', 'delib-muted', `rationale: ${(Array.isArray(item.rationale) ? item.rationale : [item.rationale]).join('; ')}`));
      }
      if (item.claim_ids && item.claim_ids.length) card.appendChild(create('div', 'delib-muted', `claims=${item.claim_ids.join(',')} sources=${(item.source_ids || []).join(',')}`));
      if (item.reason) card.appendChild(create('div', 'delib-muted', `reason: ${item.reason}`));
      card.appendChild(create('div', 'delib-chip warn', 'human decision required'));
      wrap.appendChild(card);
    });
    if (reportResp.ok) {
      const report = reportResp.body;
      if (report.unmentioned_by_analyst && report.unmentioned_by_analyst.length) {
        wrap.appendChild(create('div', 'delib-muted', `unmentioned_by_analyst: ${report.unmentioned_by_analyst.join(', ')}`));
      }
      if (report.unassigned && report.unassigned.length) {
        wrap.appendChild(create('div', 'delib-muted', `unassigned: ${report.unassigned.join(', ')}`));
      }
    }
    content.appendChild(wrap);
  }

  async function loadEvidence() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载证据…'));
    const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'evidence', limit: 20000 }));
    clear(content);
    if (!resp.ok) {
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(resp)}`));
      return;
    }
    const items = resp.body.items || [];
    if (!items.length) {
      content.appendChild(create('div', 'delib-empty', '无 Observation 记录'));
      return;
    }
    const table = create('table', 'delib-evidence-table');
    const thead = document.createElement('thead');
    const hr = document.createElement('tr');
    ['evidence_id', 'check_id', 'source_tier', 'status', 'relation', 'strength', 'excerpt'].forEach(h => hr.appendChild(create('th', '', h)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement('tbody');
    items.forEach(obs => {
      const tr = document.createElement('tr');
      tr.appendChild(create('td', '', obs.evidence_id || ''));
      tr.appendChild(create('td', '', obs.check_id || ''));
      tr.appendChild(create('td', '', obs.source_tier || ''));
      tr.appendChild(create('td', '', obs.status || ''));
      tr.appendChild(create('td', '', obs.relation || ''));
      tr.appendChild(create('td', '', obs.strength || ''));
      const td = document.createElement('td');
      const btn = create('button', 'delib-link-btn', obs.excerpt ? obs.excerpt.slice(0, 80) : '详情');
      btn.type = 'button';
      btn.addEventListener('click', () => openEvidenceModal(obs.evidence_id));
      td.appendChild(btn);
      tr.appendChild(td);
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    const wrap = create('div', 'delib-evidence-wrap');
    wrap.appendChild(table);
    content.appendChild(wrap);
  }

  async function openEvidenceModal(evidenceId) {
    if (!state.selectedId || !state.workspace) return;
    const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/evidence/${encodeURIComponent(evidenceId)}`));
    const existing = el('delib-evidence-modal');
    if (existing) existing.remove();
    const previousFocus = document.activeElement;
    const modal = create('div', 'delib-modal');
    modal.id = 'delib-evidence-modal';
    modal.setAttribute('role', 'dialog');
    modal.setAttribute('aria-modal', 'true');
    modal.setAttribute('aria-label', `Evidence ${evidenceId}`);
    const panel = create('div', 'delib-modal-panel');
    panel.setAttribute('role', 'document');
    panel.appendChild(create('h3', '', `Evidence ${evidenceId}`));
    if (!resp.ok) {
      panel.appendChild(create('div', 'delib-warning', errorText(resp)));
    } else {
      const data = resp.body;
      const rows = [
        ['check_id', data.check_id],
        ['source_tier', data.source_tier],
        ['status', data.status],
        ['relation', data.relation],
        ['strength', data.strength],
        ['observed_at', data.observed_at],
        ['reason', data.reason],
        ['excerpt', data.excerpt],
      ];
      rows.forEach(([k, v]) => {
        if (v == null || v === '') return;
        const line = create('div', 'delib-modal-row');
        line.appendChild(create('strong', '', `${k}: `));
        line.appendChild(create('span', '', typeof v === 'string' ? v : JSON.stringify(v)));
        panel.appendChild(line);
      });
      const excerpt = create('pre', 'delib-excerpt', data.excerpt || '(empty excerpt)');
      panel.appendChild(excerpt);
    }
    const close = create('button', 'delib-small-btn', '关闭');
    close.type = 'button';
    const closeModal = () => {
      document.removeEventListener('keydown', onKeyDown, true);
      modal.remove();
      if (state.modal === modal) state.modal = null;
      if (previousFocus && typeof previousFocus.focus === 'function') {
        try { previousFocus.focus(); } catch (e) { /* ignore */ }
      }
    };
    const onKeyDown = (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        closeModal();
        return;
      }
      if (ev.key !== 'Tab') return;
      const focusables = panel.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (ev.shiftKey && document.activeElement === first) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    };
    close.addEventListener('click', closeModal);
    panel.appendChild(close);
    modal.appendChild(panel);
    modal.addEventListener('click', (ev) => { if (ev.target === modal) closeModal(); });
    document.addEventListener('keydown', onKeyDown, true);
    document.body.appendChild(modal);
    state.modal = modal;
    close.focus();
  }

  async function loadTrace() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载 Trace…'));
    const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'trace', limit: 20000 }));
    clear(content);
    if (!resp.ok) {
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(resp)}`));
      return;
    }
    state.traceEvents = resp.body.items || [];
    renderTrace(state.traceEvents);
  }

  function renderTrace(events) {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    if (!events || !events.length) {
      content.appendChild(create('div', 'delib-empty', '无事件记录'));
      return;
    }
    const list = create('ol', 'delib-trace-list');
    events.forEach(ev => {
      const li = create('li', 'delib-trace-item');
      const head = create('div', 'delib-trace-head');
      head.appendChild(create('span', 'delib-chip', String(ev.seq != null ? ev.seq : '')));
      head.appendChild(create('strong', '', ev.type || 'event'));
      head.appendChild(create('span', 'delib-chip', ev.stage || ''));
      if (ev.status) head.appendChild(create('span', 'delib-chip', ev.status));
      li.appendChild(head);
      const meta = [];
      if (ev.node_id) meta.push(`node=${ev.node_id}`);
      if (ev.participant_ids && ev.participant_ids.length) meta.push(`participants=${ev.participant_ids.join(',')}`);
      if (ev.conclusion_id) meta.push(`conclusion=${ev.conclusion_id}`);
      if (ev.conflict_id) meta.push(`conflict=${ev.conflict_id}`);
      if (ev.evidence_ids && ev.evidence_ids.length) meta.push(`evidence=${ev.evidence_ids.join(',')}`);
      if (ev.reason) meta.push(`reason=${ev.reason}`);
      if (ev.at) meta.push(ev.at);
      if (meta.length) li.appendChild(create('div', 'delib-muted', meta.join(' · ')));
      list.appendChild(li);
    });
    content.appendChild(list);
  }

  async function loadCost() {
    const content = el('delib-content');
    if (!content) return;
    clear(content);
    content.appendChild(create('div', 'delib-empty', '加载成本…'));
    const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'cost', limit: 20000 }));
    clear(content);
    if (!resp.ok) {
      content.appendChild(create('div', 'delib-empty', `加载失败：${errorText(resp)}`));
      return;
    }
    const body = resp.body;
    const summary = create('div', 'delib-cost-summary');
    summary.appendChild(create('div', '', `aggregation_llm_calls=${body.aggregation_llm_calls != null ? body.aggregation_llm_calls : 'n/a'} (from CostLedger.entries actual count)`));
    summary.appendChild(create('div', '', `phase == workflow_aggregation: ${body.phase_workflow_aggregation_count != null ? body.phase_workflow_aggregation_count : 'n/a'}`));
    summary.appendChild(create('div', '', `workflow_id == None: ${body.workflow_id_null_count != null ? body.workflow_id_null_count : 'n/a'}`));
    summary.appendChild(create('div', '', `accounting_incomplete=${!!body.accounting_incomplete} usage_unknown=${!!body.usage_unknown} estimated=${!!body.estimated}`));
    const acct = body.accounting_status || {};
    summary.appendChild(create('div', '', `tokens in=${acct.input_tokens != null ? acct.input_tokens : 'n/a'} out=${acct.output_tokens != null ? acct.output_tokens : 'n/a'} cache_read=${acct.cache_read_tokens != null ? acct.cache_read_tokens : 'n/a'} cache_write=${acct.cache_write_tokens != null ? acct.cache_write_tokens : 'n/a'} cost=${fmtUsd(acct.cost_usd)}`));
    if (body.accounting_incomplete) summary.appendChild(create('div', 'delib-chip warn', 'accounting_incomplete'));
    if (body.usage_unknown) summary.appendChild(create('div', 'delib-chip warn', 'usage_unknown'));
    if (body.estimated) summary.appendChild(create('div', 'delib-chip warn', 'estimated'));
    content.appendChild(summary);
    const items = body.items || [];
    if (!items.length) {
      content.appendChild(create('div', 'delib-empty', '无成本条目'));
      return;
    }
    const table = create('table', 'delib-evidence-table');
    const thead = document.createElement('thead');
    const hr = document.createElement('tr');
    ['participant', 'node', 'model', 'phase', 'input', 'output', 'cache_r/w', 'estimated', 'cost_usd'].forEach(h => hr.appendChild(create('th', '', h)));
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = document.createElement('tbody');
    items.forEach(e => {
      const tr = document.createElement('tr');
      tr.appendChild(create('td', '', e.participant_id || e.session_id || ''));
      tr.appendChild(create('td', '', e.node_id || ''));
      tr.appendChild(create('td', '', e.model || ''));
      tr.appendChild(create('td', '', e.phase || ''));
      tr.appendChild(create('td', '', e.input_tokens != null ? e.input_tokens : ''));
      tr.appendChild(create('td', '', e.output_tokens != null ? e.output_tokens : ''));
      tr.appendChild(create('td', '', `${e.cache_read_tokens || 0}/${e.cache_write_tokens || 0}`));
      tr.appendChild(create('td', '', e.estimated ? 'estimated' : 'known'));
      tr.appendChild(create('td', '', fmtUsd(e.cost_cached)));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    content.appendChild(table);
  }

  function mdSafe(value, maxLen) {
    if (value == null) return '';
    let text = String(value)
      .replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '')
      .replace(/[\r\n\t]+/g, ' ')
      .replace(/[\u0000-\u001f\u007f]/g, ' ')
      .replace(/`/g, '&#96;')
      .replace(/([\\*_{}\[\]()#<>|])/g, '\\$1');
    const limit = maxLen || 600;
    if (text.length > limit) text = text.slice(0, limit - 1) + '…';
    return text;
  }

  async function buildMarkdown() {
    if (!state.selectedId || !state.workspace) return '';
    const [reportResp, conclusionsResp] = await Promise.all([
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'report' })),
      api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'conclusions', limit: 20000 })),
    ]);
    const lines = [`# Deliberation Report · ${mdSafe(state.selectedId, 200)}`];
    if (reportResp.ok) {
      const r = reportResp.body;
      lines.push(`- completeness: ${mdSafe(r.completeness, 80)}`);
      lines.push(`- workflow_status: ${mdSafe(r.workflow_status, 80)}`);
      lines.push(`- evidence_scope: ${mdSafe(r.evidence_scope, 120)}`);
      const den = r.denominators || {};
      lines.push(`- denominators: expected=${mdSafe(den.expected_participants, 20)} valid_originals=${mdSafe(den.valid_originals, 20)} checks_covered=${mdSafe(den.checks_covered, 40)}`);
      if (r.recommendation) lines.push(`- recommendation: ${mdSafe(r.recommendation.verdict, 80)} ${mdSafe(r.recommendation.text, 600)}`);
      (r.matters || []).forEach(m => {
        lines.push(`- matter ${mdSafe(m.id, 120)} kind=${mdSafe(m.kind, 80)} statement=${mdSafe(m.statement || '', 400)} ref=${mdSafe(m.ref || '', 200)}`);
      });
      (r.groups || []).forEach(g => {
        lines.push(`- display_group ${mdSafe(g.id, 120)} origin=${mdSafe(g.origin, 60)} relation=${mdSafe(g.relation, 60)} members=${mdSafe((g.members || []).join(', '), 400)}`);
      });
    }
    if (conclusionsResp.ok) {
      (conclusionsResp.body.items || []).forEach(c => {
        lines.push('');
        lines.push(`## ${mdSafe(c.id, 120)} · ${mdSafe(c.kind, 80)} · ${mdSafe(c.disposition || '', 80)}`);
        lines.push(mdSafe(c.proposition || '', 1200));
        if (c.verification) lines.push(`- verification: ${mdSafe(c.verification, 80)}`);
        if (c.assertion_view) {
          const v = c.assertion_view;
          lines.push(`- assertion ${mdSafe(v.assertion_id, 120)}: ${mdSafe(v.predicate, 80)} expected=${mdSafe(v.expected, 60)} validation=${mdSafe(v.validation, 60)}`);
          (v.evidence || []).forEach(e => lines.push(`  - ${mdSafe(e.evidence_id, 120)} tier=${mdSafe(e.source_tier, 60)} relation=${mdSafe(e.relation, 60)} effective=${mdSafe(e.effective_relation, 60)} mapping=${mdSafe(e.mapping_result, 60)}`));
        }
      });
    }
    lines.push('');
    lines.push('本报告为只读投影，不自动改动代码或合并 PR，交由人决定。');
    return lines.join('\n');
  }

  function bindEvents() {
    const refresh = el('delib-refresh-btn');
    if (refresh) refresh.addEventListener('click', () => loadList());
    const wsSelect = el('delib-workspace-select');
    if (wsSelect) {
      wsSelect.addEventListener('change', () => {
        state.workspace = wsSelect.value;
        state.selectedId = null;
        state.detail = null;
        closeWs();
        renderEmptyDetail('请选择一次审议');
        loadList();
      });
    }
    const statusFilter = el('delib-status-filter');
    if (statusFilter) {
      statusFilter.addEventListener('change', () => {
        state.statusFilter = statusFilter.value;
        loadList();
      });
    }
    const subtabs = Array.from(document.querySelectorAll('.delib-subtab'));
    subtabs.forEach((btn, idx) => {
      btn.addEventListener('click', () => {
        state.subtab = btn.dataset.delibSubtab || 'report';
        updateSubtabAria();
        loadSubtabData();
      });
      btn.addEventListener('keydown', (ev) => {
        let next = null;
        if (ev.key === 'ArrowRight') next = subtabs[(idx + 1) % subtabs.length];
        else if (ev.key === 'ArrowLeft') next = subtabs[(idx - 1 + subtabs.length) % subtabs.length];
        else if (ev.key === 'Home') next = subtabs[0];
        else if (ev.key === 'End') next = subtabs[subtabs.length - 1];
        if (!next) return;
        ev.preventDefault();
        next.focus();
        next.click();
      });
    });
    const cancelBtn = el('delib-cancel-btn');
    if (cancelBtn) {
      cancelBtn.addEventListener('click', async () => {
        if (!state.selectedId) return;
        const resp = await api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/cancel`), {
          method: 'POST',
          body: JSON.stringify({ reason: 'web user requested' }),
        });
        if (!resp.ok) {
          showStatus(`cancel rejected: ${resp.body.status || resp.body.error_code || errorText(resp)}`, true);
        } else {
          showStatus('cancel requested; awaiting finalize', false);
          await loadDetail();
        }
      });
    }
    const copyBtn = el('delib-export-md-btn');
    if (copyBtn) {
      copyBtn.addEventListener('click', async () => {
        const md = await buildMarkdown();
        try {
          await navigator.clipboard.writeText(md);
          showStatus('Markdown copied', false);
        } catch (e) {
          showStatus('clipboard unavailable', true);
        }
      });
    }
    const downloadBtn = el('delib-download-json-btn');
    if (downloadBtn) {
      downloadBtn.addEventListener('click', async () => {
        if (!state.selectedId) return;
        const [reportResp, conclusionsResp] = await Promise.all([
          api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'report' })),
          api(withWorkspace(`/api/deliberations/${encodeURIComponent(state.selectedId)}/report`, { view: 'conclusions', limit: 20000 })),
        ]);
        const payload = { report: reportResp.body, conclusions: conclusionsResp.body };
        const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `${state.selectedId}.json`;
        a.click();
        URL.revokeObjectURL(a.href);
      });
    }
  }

  async function render() {
    state.visible = true;
    if (!state.workspaces.length) {
      await loadWorkspaces();
      bindEvents();
    }
    await loadList();
    const urlParams = new URLSearchParams(window.location.search);
    const deepId = urlParams.get('id');
    if (deepId && !state.selectedId) {
      state.selectedId = deepId;
      await loadDetail();
    } else if (state.selectedId && state.detail) {
      renderDetailHeader();
      if (!wsTerminal(state.detail)) {
        openWs(state.selectedId);
        if (state.subtab === 'report') renderRunningProgress();
      }
    } else if (!state.selectedId) {
      renderEmptyDetail('选择左侧一次审议查看只读报告（不自动改动代码或合并 PR）。');
    }
  }

  function onHide() {
    state.visible = false;
    closeWs();
  }

  window.AsterwyndDeliberation = { render, onHide };

  document.addEventListener('DOMContentLoaded', () => {
    const params = new URLSearchParams(window.location.search);
    if (params.get('tab') === 'deliberation' && typeof window.AsterwyndShowView === 'function') {
      window.AsterwyndShowView('deliberation');
    }
  });
})();
