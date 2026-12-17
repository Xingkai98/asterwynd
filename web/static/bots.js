// web/static/bots.js
// Bots Tab — Supervisor v1 compact v2 frontend (issue #355).
// Reads/writes via existing /api/supervisor/* plus the small read-only
// evidence endpoints added for the right-hand drawer (cost/triggers/traces).
(function () {
  const Model = window.AsterwyndBotsModel;
  if (!Model) return;

  const state = {
    initialized: false,
    visible: false,
    workspace: '',
    workspaceOptions: [],
    bots: [],
    threads: [],
    threadsTruncated: false,
    activeBotId: null,
    activeBotDetail: null,
    threadDetails: {},
    threadDetailUpdatedAt: {},
    openedThreadId: null,
    targetThreadId: null,
    routeByThread: {},
    mainView: 'chat',
    rightTab: 'overview',
    feedRows: [],
    notices: [],
    noticeSeq: 0,
    traces: [],
    activeTraceRunId: null,
    activeTrace: null,
    traceError: '',
    traceLoading: false,
    cost: null,
    costError: '',
    triggers: null,
    triggerError: '',
    triggerResult: '',
    triggerResultError: false,
    runOnceBusy: false,
    disabled: false,
    disabledMessage: '',
    loading: false,
    sending: false,
    connection: 'connecting',
    epoch: 0,
    opSeq: 0,
    refreshToken: 0,
    traceToken: 0,
    runOnceToken: 0,
    pollTimer: null,
    pollInFlight: false,
    mobilePanel: 'left',
    pendingAutoMain: false,
    expandedRows: new Set(),
    expandedMemory: new Set(),
    dialogOpen: false,
    lastFocus: null,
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

  function isNarrow() {
    return typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 959.98px)').matches;
  }

  function withWorkspace(path, extra) {
    const params = new URLSearchParams(extra || {});
    if (state.workspace) params.set('workspace', state.workspace);
    const qs = params.toString();
    return qs ? `${path}?${qs}` : path;
  }

  async function apiRaw(path, options) {
    const opts = Object.assign({ headers: { 'Content-Type': 'application/json' } }, options || {});
    let timer = null;
    if (!opts.signal && typeof AbortController !== 'undefined') {
      const controller = new AbortController();
      opts.signal = controller.signal;
      timer = setTimeout(() => controller.abort(), 20000);
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (err) {
      return { ok: false, status: 0, body: null, networkError: (err && err.message) || String(err) };
    } finally {
      if (timer) clearTimeout(timer);
    }
    let body = null;
    try {
      body = await resp.json();
    } catch (err) {
      body = null;
    }
    return { ok: resp.ok, status: resp.status, body };
  }

  function bumpEpoch() {
    state.epoch += 1;
    state.opSeq += 1;
    state.refreshToken += 1;
    stopPolling();
    state.sending = false;
    state.pollInFlight = false;
  }

  function stopPolling() {
    if (state.pollTimer != null) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function resetBotScopedState() {
    stopPolling();
    state.threads = [];
    state.threadsTruncated = false;
    state.threadDetails = {};
    state.threadDetailUpdatedAt = {};
    state.openedThreadId = null;
    state.targetThreadId = null;
    state.routeByThread = {};
    state.notices = [];
    state.feedRows = [];
    state.traces = [];
    state.activeTraceRunId = null;
    state.activeTrace = null;
    state.traceError = '';
    state.traceLoading = false;
    state.cost = null;
    state.costError = '';
    state.expandedRows = new Set();
    state.expandedMemory = new Set();
    state.activeBotDetail = null;
    state.sending = false;
    state.pollInFlight = false;
    state.mainView = 'chat';
    state.traceToken += 1;
  }

  function resetWorkspaceScopedState() {
    state.triggers = null;
    state.triggerError = '';
    state.triggerResult = '';
    state.triggerResultError = false;
    state.runOnceToken += 1;
    state.runOnceBusy = false;
    state.cost = null;
    state.costError = '';
  }

  function setMobilePanel(panel) {
    state.mobilePanel = panel === 'right' ? 'right' : (panel === 'left' ? 'left' : 'main');
    state.pendingAutoMain = false;
    renderAll();
  }

  function setConnection(kind) {
    state.connection = kind;
  }

  function formatTriggerTime(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '—';
    return Model.formatTime(iso);
  }

  function addNotice(kind, text, opts) {
    const options = opts || {};
    const notice = {
      id: `n${++state.noticeSeq}`,
      kind,
      text,
      ts: new Date().toISOString(),
      thread_id: options.threadId || null,
      level: options.level || (kind === 'error' || kind === 'queue_full' ? 'error' : 'info'),
      dismissible: options.dismissible !== false,
    };
    state.notices.push(notice);
    if (state.notices.length > 30) state.notices = state.notices.slice(-30);
    return notice;
  }

  function dismissNotice(id) {
    state.notices = state.notices.filter((notice) => notice.id !== id);
    renderAll();
  }

  function pruneNotices() {
    if (!state.notices.length) return;
    const byId = new Map(state.threads.map((thread) => [thread.id, thread]));
    state.notices = state.notices.filter((notice) => {
      if (!notice) return false;
      if (notice.kind === 'pending-user') return true;
      if (notice.kind === 'message_queued' && notice.thread_id) {
        const thread = byId.get(notice.thread_id);
        if (thread && !thread.running && !(Number(thread.inbox_size || 0) > 0)) {
          return false;
        }
      }
      return true;
    });
  }

  function rebuildFeed() {
    state.feedRows = Model.buildFeed({
      threads: state.threads,
      detailsByThread: state.threadDetails,
      notices: state.notices,
      routeByThread: state.routeByThread,
      threadsTruncated: state.threadsTruncated,
    });
  }

  function activeBot() {
    if (state.activeBotDetail && state.activeBotDetail.bot) return state.activeBotDetail.bot;
    return state.bots.find((bot) => bot.id === state.activeBotId) || null;
  }

  function activeTraceRunIdFromThread(thread) {
    if (!thread) return null;
    if (thread.active_run_id) return thread.active_run_id;
    const worker = thread.worker || {};
    const runIds = Array.isArray(worker.run_ids) ? worker.run_ids : [];
    if (runIds.length) return runIds[runIds.length - 1];
    const traceRefs = Array.isArray(worker.trace_refs) ? worker.trace_refs : [];
    if (traceRefs.length) {
      const match = String(traceRefs[traceRefs.length - 1]).match(/\.asterwynd\/traces\/([A-Za-z0-9_-]+)\.json$/);
      if (match) return match[1];
    }
    return null;
  }

  // ------------------------------------------------------------------ data

  async function loadWorkspaces() {
    const res = await apiRaw('/api/workspaces');
    if (!res.ok || !res.body) {
      setConnection('offline');
      return false;
    }
    const options = Array.isArray(res.body.workspaces) ? res.body.workspaces : [];
    state.workspaceOptions = options;
    const paths = options.map((opt) => opt.path);
    let desired = state.workspace && paths.includes(state.workspace) ? state.workspace : '';
    if (!desired) {
      const shared = window.AsterwyndWorkspace && typeof window.AsterwyndWorkspace.get === 'function'
        ? window.AsterwyndWorkspace.get()
        : '';
      if (shared && paths.includes(shared)) desired = shared;
    }
    if (!desired) {
      let stored = '';
      try { stored = localStorage.getItem('asterwynd.bots_workspace') || ''; } catch (err) { stored = ''; }
      if (stored && paths.includes(stored)) desired = stored;
    }
    if (!desired) desired = paths[0] || '';
    state.workspace = desired;
    const select = el('bots-workspace-select');
    if (select) {
      clear(select);
      options.forEach((opt) => {
        const option = document.createElement('option');
        option.value = opt.path;
        option.textContent = opt.is_primary ? `${opt.path} (primary)` : opt.path;
        select.appendChild(option);
      });
      if (desired) select.value = desired;
    }
    if (desired && window.AsterwyndWorkspace && typeof window.AsterwyndWorkspace.set === 'function') {
      window.AsterwyndWorkspace.set(desired, 'bots');
    }
    return true;
  }

  function applyDisabled(message) {
    state.disabled = true;
    state.disabledMessage = message || 'Supervisor 未启用：请在 asterwynd.yaml 设置 supervisor.enabled: true 后重启 Web 服务。';
    state.bots = [];
    state.activeBotId = null;
    state.activeBotDetail = null;
    resetBotScopedState();
    setConnection('connected');
    renderAll();
  }

  function resetForWorkspace(nextWorkspace) {
    const ws = String(nextWorkspace || '');
    if (!ws || ws === state.workspace) return false;
    state.workspace = ws;
    state.epoch += 1;
    state.opSeq += 1;
    state.refreshToken += 1;
    stopPolling();
    state.activeBotId = null;
    state.bots = [];
    resetBotScopedState();
    resetWorkspaceScopedState();
    try { localStorage.setItem('asterwynd.bots_workspace', ws); } catch (err) { /* ignore */ }
    return true;
  }

  async function refreshSupervisor(options) {
    const opts = options || {};
    const epochAtStart = state.epoch;
    const res = await apiRaw(withWorkspace('/api/supervisor/bots'));
    if (epochAtStart !== state.epoch) return;
    if (res.status === 403 && res.body && res.body.error === 'supervisor_disabled') {
      applyDisabled(res.body.message || '');
      return;
    }
    if (!res.ok || !res.body) {
      setConnection(res.status === 0 ? 'offline' : 'connected');
      if (res.status !== 0) {
        addNotice('error', `加载 Bot 失败：${(res.body && (res.body.error || res.body.message)) || `HTTP ${res.status}`}`, { level: 'error' });
      }
      renderAll();
      return;
    }
    setConnection('connected');
    state.disabled = false;
    state.disabledMessage = '';
    state.bots = Array.isArray(res.body.bots) ? res.body.bots.slice() : [];
    state.bots.sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')));
    const wanted = opts.selectBotId || state.activeBotId;
    const exists = state.bots.some((bot) => bot.id === wanted);
    const nextId = exists ? wanted : ((state.bots[0] && state.bots[0].id) || null);
    if (nextId !== state.activeBotId) {
      state.epoch += 1;
      state.opSeq += 1;
      state.refreshToken += 1;
      state.activeBotId = nextId;
      resetBotScopedState();
    } else if (opts.selectBotId && opts.selectBotId !== state.activeBotId) {
      state.activeBotId = nextId;
      resetBotScopedState();
    }
    if (!nextId) {
      state.activeBotDetail = null;
      state.threads = [];
      state.threadsTruncated = false;
      state.feedRows = [];
      if (state.pendingAutoMain) {
        state.mobilePanel = 'left';
        state.pendingAutoMain = false;
      }
      renderAll();
      await loadWorkspaceEvidence();
      return;
    }
    if (state.pendingAutoMain) {
      state.mobilePanel = 'main';
      state.pendingAutoMain = false;
    }
    renderAll();
    await refreshActiveBot({ full: true });
  }

  async function loadWorkspaceEvidence() {
    const epoch = state.epoch;
    const token = ++state.refreshToken;
    const [costRes, triggersRes] = await Promise.all([
      apiRaw(withWorkspace('/api/supervisor/cost')),
      apiRaw(withWorkspace('/api/supervisor/triggers/status')),
    ]);
    if (epoch !== state.epoch || token !== state.refreshToken) return;
    if (costRes.ok && costRes.body) { state.cost = costRes.body; state.costError = ''; }
    else if (costRes.status !== 403) state.costError = (costRes.body && (costRes.body.error || costRes.body.message)) || `HTTP ${costRes.status}`;
    if (triggersRes.ok && triggersRes.body) { state.triggers = triggersRes.body; state.triggerError = ''; }
    else if (triggersRes.status !== 403) state.triggerError = (triggersRes.body && (triggersRes.body.error || triggersRes.body.message)) || `HTTP ${triggersRes.status}`;
    renderAll();
  }

  async function fetchThreadDetailsFor(threads, { full, epoch, token, forceActiveOnly }) {
    const list = Array.isArray(threads) ? threads : [];
    const targets = [];
    for (const thread of list) {
      if (!thread || !thread.id) continue;
      const cached = state.threadDetails[thread.id];
      const cachedUpdated = state.threadDetailUpdatedAt[thread.id];
      const active = Boolean(thread.running) || Number(thread.inbox_size || 0) > 0;
      if (!forceActiveOnly) {
        if (!full && cached && cachedUpdated === thread.updated_at && !active) continue;
      } else if (!active && cached) {
        continue;
      }
      targets.push(thread.id);
    }
    const results = {};
    let cursor = 0;
    const concurrency = Math.min(6, targets.length);
    async function worker() {
      while (cursor < targets.length) {
        const id = targets[cursor++];
        const res = await apiRaw(
          withWorkspace(`/api/supervisor/threads/${encodeURIComponent(id)}`, { limit: 100 })
        );
        if (epoch !== state.epoch || token !== state.refreshToken) return;
        if (res.ok && res.body) results[id] = res.body;
      }
    }
    await Promise.all(Array.from({ length: concurrency }, () => worker()));
    if (epoch !== state.epoch || token !== state.refreshToken) return;
    if (full) {
      const merged = {};
      for (const thread of list) {
        if (results[thread.id]) merged[thread.id] = results[thread.id];
        else if (state.threadDetails[thread.id]) merged[thread.id] = state.threadDetails[thread.id];
      }
      state.threadDetails = merged;
    } else {
      Object.assign(state.threadDetails, results);
    }
    const updatedMap = {};
    for (const thread of list) {
      if (results[thread.id]) updatedMap[thread.id] = thread.updated_at;
      else if (state.threadDetailUpdatedAt[thread.id]) updatedMap[thread.id] = state.threadDetailUpdatedAt[thread.id];
    }
    state.threadDetailUpdatedAt = updatedMap;
  }

  async function refreshActiveBot(options) {
    const opts = options || {};
    const full = opts.full !== false;
    const botId = state.activeBotId;
    const workspace = state.workspace;
    if (!botId) {
      renderAll();
      return;
    }
    const epoch = state.epoch;
    const token = ++state.refreshToken;
    const wsQuery = `?workspace=${encodeURIComponent(workspace)}`;
    const requests = [
      apiRaw(`/api/supervisor/bots/${encodeURIComponent(botId)}${wsQuery}`),
      apiRaw(withWorkspace('/api/supervisor/threads', { bot_id: botId, limit: 100 })),
      full ? apiRaw(withWorkspace('/api/supervisor/cost')) : Promise.resolve(null),
      full ? apiRaw(withWorkspace('/api/supervisor/triggers/status')) : Promise.resolve(null),
      full ? apiRaw(withWorkspace('/api/supervisor/traces', { bot_id: botId, limit: 20 })) : Promise.resolve(null),
    ];
    const [detailRes, threadsRes, costRes, triggersRes, tracesRes] = await Promise.all(requests);
    if (epoch !== state.epoch || token !== state.refreshToken || botId !== state.activeBotId) return;
    if (detailRes.status === 403 && detailRes.body && detailRes.body.error === 'supervisor_disabled') {
      applyDisabled(detailRes.body.message || '');
      return;
    }
    if (detailRes.ok && detailRes.body) {
      state.activeBotDetail = detailRes.body;
    }
    if (threadsRes.ok && threadsRes.body) {
      state.threads = Array.isArray(threadsRes.body.threads) ? threadsRes.body.threads : [];
      state.threadsTruncated = Boolean(threadsRes.body.truncated);
    }
    if (full) {
      if (costRes && costRes.ok && costRes.body) {
        state.cost = costRes.body;
        state.costError = '';
      } else if (costRes && costRes.status !== 403) {
        state.costError = (costRes.body && (costRes.body.error || costRes.body.message)) || `HTTP ${costRes.status}`;
      }
      if (triggersRes && triggersRes.ok && triggersRes.body) {
        state.triggers = triggersRes.body;
        state.triggerError = '';
      } else if (triggersRes && triggersRes.status !== 403) {
        state.triggerError = (triggersRes.body && (triggersRes.body.error || triggersRes.body.message)) || `HTTP ${triggersRes.status}`;
      }
      if (tracesRes && tracesRes.ok && tracesRes.body) {
        state.traces = Array.isArray(tracesRes.body.traces) ? tracesRes.body.traces : [];
      }
    }
    if (state.targetThreadId && !state.threads.some((t) => t.id === state.targetThreadId)) {
      state.targetThreadId = null;
    }
    if (state.openedThreadId && !state.threads.some((t) => t.id === state.openedThreadId)) {
      state.openedThreadId = null;
    }
    await fetchThreadDetailsFor(state.threads, { full: true, epoch, token });
    if (epoch !== state.epoch || token !== state.refreshToken || botId !== state.activeBotId) return;
    pruneNotices();
    renderAll();
    maybeSchedulePoll();
  }

  async function refreshAfterIdle(epoch) {
    const botId = state.activeBotId;
    const workspace = state.workspace;
    if (!botId) return;
    const token = ++state.refreshToken;
    const wsQuery = `?workspace=${encodeURIComponent(workspace)}`;
    const [botsRes, detailRes, costRes, triggersRes, tracesRes] = await Promise.all([
      apiRaw(withWorkspace('/api/supervisor/bots')),
      apiRaw(`/api/supervisor/bots/${encodeURIComponent(botId)}${wsQuery}`),
      apiRaw(withWorkspace('/api/supervisor/cost')),
      apiRaw(withWorkspace('/api/supervisor/triggers/status')),
      apiRaw(withWorkspace('/api/supervisor/traces', { bot_id: botId, limit: 20 })),
    ]);
    if (epoch !== state.epoch || token !== state.refreshToken || botId !== state.activeBotId) return;
    if (botsRes.ok && botsRes.body && Array.isArray(botsRes.body.bots)) {
      state.bots = botsRes.body.bots.slice().sort((a, b) => String(a.created_at || '').localeCompare(String(b.created_at || '')));
    }
    if (detailRes.ok && detailRes.body) state.activeBotDetail = detailRes.body;
    if (costRes.ok && costRes.body) { state.cost = costRes.body; state.costError = ''; }
    if (triggersRes.ok && triggersRes.body) { state.triggers = triggersRes.body; state.triggerError = ''; }
    if (tracesRes.ok && tracesRes.body) {
      state.traces = Array.isArray(tracesRes.body.traces) ? tracesRes.body.traces : [];
    }
    renderAll();
  }

  function maybeSchedulePoll() {
    if (!state.visible || state.disabled || !state.activeBotId) {
      stopPolling();
      return;
    }
    if (Model.isRunningAny(state.threads)) {
      if (state.pollTimer == null) {
        const epoch = state.epoch;
        state.pollTimer = setTimeout(() => {
          state.pollTimer = null;
          void pollTick(epoch);
        }, 1200);
      }
    } else {
      stopPolling();
    }
  }

  async function pollTick(epoch) {
    if (epoch !== state.epoch || !state.visible || !state.activeBotId || state.disabled) return;
    if (state.pollInFlight) {
      maybeSchedulePoll();
      return;
    }
    state.pollInFlight = true;
    const botId = state.activeBotId;
    const token = ++state.refreshToken;
    try {
      const res = await apiRaw(withWorkspace('/api/supervisor/threads', { bot_id: botId, limit: 100 }));
      if (epoch !== state.epoch || token !== state.refreshToken || botId !== state.activeBotId || !state.visible) return;
      if (res.status === 403 && res.body && res.body.error === 'supervisor_disabled') {
        applyDisabled(res.body.message || '');
        return;
      }
      if (res.ok && res.body) {
        state.threads = Array.isArray(res.body.threads) ? res.body.threads : [];
        state.threadsTruncated = Boolean(res.body.truncated);
        await fetchThreadDetailsFor(state.threads, { full: false, epoch, token });
        if (epoch !== state.epoch || token !== state.refreshToken || botId !== state.activeBotId) return;
        pruneNotices();
        renderAll();
        if (Model.isRunningAny(state.threads)) {
          maybeSchedulePoll();
        } else {
          stopPolling();
          await refreshAfterIdle(epoch);
        }
      } else {
        maybeSchedulePoll();
      }
    } finally {
      if (epoch === state.epoch) state.pollInFlight = false;
    }
  }

  // ------------------------------------------------------------------ send

  async function sendMessage() {
    if (state.sending || state.disabled || !state.activeBotId) return;
    const input = el('bots-input');
    if (!input) return;
    const text = input.value.trim();
    if (!text) return;
    const botId = state.activeBotId;
    const epoch = state.epoch;
    const targetThreadId = state.targetThreadId;
    state.sending = true;
    const pendingNotice = addNotice('pending-user', text, {
      threadId: targetThreadId,
      dismissible: true,
    });
    renderAll();
    const body = {
      workspace: state.workspace,
      message: text,
      source: 'user',
      wait: false,
    };
    if (targetThreadId) body.thread_id = targetThreadId;
    const result = await apiRaw(`/api/supervisor/bots/${encodeURIComponent(botId)}/messages`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
    if (epoch !== state.epoch || botId !== state.activeBotId) return;
    state.notices = state.notices.filter((notice) => notice.id !== pendingNotice.id);
    let cls;
    if (result.status === 0) {
      cls = {
        kind: 'error',
        accepted: false,
        keepInput: true,
        clearInput: false,
        clearTargetThread: false,
        message: `网络错误 · ${result.networkError || '连接失败'}`,
        errorCode: 'network_error',
        threadId: null,
        route: null,
        refresh: false,
      };
    } else {
      cls = Model.classifySendResult(result.body || {}, result.status);
    }
    state.sending = false;
    if (cls.route && cls.threadId && (cls.route === 'fast' || cls.route === 'router')) {
      state.routeByThread[cls.threadId] = cls.route;
    }
    if (cls.clearTargetThread) {
      state.targetThreadId = null;
    }
    if (cls.message) {
      addNotice(
        cls.kind === 'queue_full' ? 'queue_full'
          : (cls.kind === 'budget_exceeded' ? 'budget_exceeded'
            : (cls.kind === 'error' ? 'error' : (cls.kind === 'message_queued' ? 'message_queued' : cls.kind))),
        cls.message,
        { threadId: cls.threadId || targetThreadId, level: cls.kind === 'error' || cls.kind === 'queue_full' || cls.kind === 'budget_exceeded' ? 'error' : 'info' }
      );
    }
    if (cls.clearInput) {
      input.value = '';
    }
    if (cls.kind === 'error' && cls.errorCode === 'supervisor_disabled') {
      applyDisabled(cls.message);
      return;
    }
    renderAll();
    if (cls.refresh) {
      await refreshSupervisor();
    } else {
      renderAll();
    }
  }

  // ------------------------------------------------------------------ actions

  async function selectBot(botId) {
    if (!botId) return;
    if (state.disabled) return;
    if (botId === state.activeBotId) {
      if (isNarrow()) setMobilePanel('main');
      return;
    }
    bumpEpoch();
    state.activeBotId = botId;
    resetBotScopedState();
    if (state.pendingAutoMain) {
      state.mobilePanel = 'main';
      state.pendingAutoMain = false;
    }
    renderAll();
    await refreshSupervisor();
  }

  async function runOnce() {
    if (state.runOnceBusy || state.disabled) return;
    if (!state.triggers || !state.triggers.enabled) return;
    const token = ++state.runOnceToken;
    const workspace = state.workspace;
    state.runOnceBusy = true;
    state.triggerResult = '';
    state.triggerResultError = false;
    renderAll();
    let res;
    try {
      res = await apiRaw('/api/supervisor/triggers/run-once', {
        method: 'POST',
        body: JSON.stringify({ workspace, wait: false }),
      });
    } finally {
      if (token === state.runOnceToken) {
        state.runOnceBusy = false;
      }
    }
    if (token !== state.runOnceToken || workspace !== state.workspace) return;
    if (res.status === 403 && res.body && res.body.error === 'supervisor_disabled') {
      applyDisabled(res.body.message || '');
      return;
    }
    if (!res.ok || !res.body) {
      const code = (res.body && (res.body.error || res.body.message)) || `HTTP ${res.status}`;
      state.triggerResult = `Run once 失败 · ${Model.readableError(code, code)}`;
      state.triggerResultError = true;
      renderAll();
      return;
    }
    const body = res.body;
    if (body.status === 'error') {
      const code = body.error || 'error';
      state.triggerResult = `Run once 失败 · ${Model.readableError(code, code)}`;
      state.triggerResultError = true;
    } else {
      const counts = body.counts || {};
      const polled = body.polled != null ? body.polled : (counts.polled || 0);
      const dispatched = body.dispatched != null ? body.dispatched : (counts.dispatched || 0);
      const errors = counts.errors || 0;
      let detail = '';
      if (errors > 0) {
        const failed = (Array.isArray(body.results) ? body.results : []).find((item) => item && (item.error || ['error', 'router_error', 'queue_full', 'budget_exceeded'].includes(item.status)));
        if (failed) {
          detail = ` · ${failed.status || 'error'}${failed.error ? `:${failed.error}` : ''}`;
        }
      }
      state.triggerResult = `polled ${polled} · dispatched ${dispatched} · errors ${errors}${detail}`;
      state.triggerResultError = errors > 0;
    }
    renderAll();
    await refreshSupervisor();
  }

  async function openTrace(runId) {
    if (!runId) return;
    const epoch = state.epoch;
    const traceToken = ++state.traceToken;
    state.rightTab = 'trace';
    state.activeTraceRunId = runId;
    state.activeTrace = null;
    state.traceError = '';
    state.traceLoading = true;
    state.mobilePanel = 'right';
    renderAll();
    const res = await apiRaw(
      withWorkspace(`/api/supervisor/traces/${encodeURIComponent(runId)}`)
    );
    if (epoch !== state.epoch || traceToken !== state.traceToken) return;
    state.traceLoading = false;
    if (res.ok && res.body) {
      state.activeTrace = res.body;
      state.activeTraceRunId = res.body.run_id || runId;
      state.traceError = '';
    } else {
      const code = (res.body && (res.body.error || res.body.message)) || `HTTP ${res.status}`;
      state.traceError = Model.readableError(code, code);
    }
    renderAll();
  }

  function openThread(threadId) {
    if (!threadId) return;
    state.mainView = 'threads';
    state.openedThreadId = threadId;
    state.mobilePanel = 'main';
    renderAll();
  }

  function selectTargetThread(threadId) {
    state.targetThreadId = threadId;
    state.mainView = 'chat';
    state.mobilePanel = 'main';
    renderAll();
    const input = el('bots-input');
    if (input && !input.disabled) input.focus();
  }

  function toggleExpandRow(rowId) {
    if (state.expandedRows.has(rowId)) state.expandedRows.delete(rowId);
    else state.expandedRows.add(rowId);
    renderAll();
  }

  // ------------------------------------------------------------------ render

  function renderToolbar() {
    const select = el('bots-workspace-select');
    if (select && state.workspace) {
      if (!Array.from(select.options).some((opt) => opt.value === state.workspace)) {
        const option = document.createElement('option');
        option.value = state.workspace;
        option.textContent = state.workspace;
        select.appendChild(option);
      }
      select.value = state.workspace;
    }
    const supPill = el('bots-supervisor-status');
    if (supPill) {
      if (state.disabled) {
        supPill.textContent = 'supervisor disabled';
        supPill.className = 'bots-pill warn';
      } else if (state.connection === 'offline') {
        supPill.textContent = 'supervisor —';
        supPill.className = 'bots-pill';
      } else {
        supPill.textContent = 'supervisor enabled';
        supPill.className = 'bots-pill ok';
      }
    }
    const modePill = el('bots-worker-mode');
    if (modePill) {
      const mode = state.activeBotDetail && state.activeBotDetail.supervisor
        ? state.activeBotDetail.supervisor.worker_mode
        : null;
      modePill.textContent = `worker mode ${mode || '—'}`;
    }
    const connPill = el('bots-connection');
    const connText = el('bots-connection-text');
    if (connPill && connText) {
      connText.textContent = state.connection;
      connPill.className = `bots-pill ${state.connection === 'connected' ? 'ok' : (state.connection === 'offline' ? 'error' : '')}`;
      const dot = connPill.querySelector('.bots-dot');
      if (dot) dot.className = `bots-dot ${state.connection === 'connected' ? '' : 'offline'}`;
    }
    const banner = el('bots-disabled-banner');
    if (banner) {
      banner.hidden = !state.disabled;
      banner.textContent = state.disabled ? state.disabledMessage : '';
    }
    const count = el('bots-count');
    if (count) count.textContent = String(state.bots.length);
    const newBtn = el('bots-new-btn');
    if (newBtn) newBtn.disabled = state.disabled || !state.workspace;
    const runBtn = el('bots-run-once-btn');
    if (runBtn) {
      const enabled = Boolean(state.triggers && state.triggers.enabled);
      const hasSources = Boolean(state.triggers && Array.isArray(state.triggers.sources) && state.triggers.sources.length);
      runBtn.disabled = state.disabled || !enabled || !hasSources || state.runOnceBusy;
      runBtn.textContent = state.runOnceBusy ? '▶ running…' : '▶ Run once';
    }
  }

  function renderBotsList() {
    const list = el('bots-list');
    if (!list) return;
    clear(list);
    if (state.disabled) {
      list.appendChild(create('div', 'bots-empty', 'Supervisor 未启用，无法加载 Bot 列表。'));
      return;
    }
    if (state.loading && state.bots.length === 0) {
      list.appendChild(create('div', 'bots-empty', '加载中…'));
      return;
    }
    if (!state.bots.length) {
      list.appendChild(create('div', 'bots-empty', '还没有 Bot。点击下方按钮新建。'));
      return;
    }
    state.bots.forEach((bot, index) => {
      const st = Model.botStatus(bot);
      const row = create('div', `bot-row${bot.id === state.activeBotId ? ' active' : ''}`);
      row.setAttribute('role', 'button');
      row.tabIndex = 0;
      row.dataset.botId = bot.id;
      const initial = String(bot.name || '?').trim().slice(0, 1).toUpperCase() || '?';
      const avatar = create('div', `bots-avatar${index % 2 === 1 ? ' green' : ''}`, initial);
      row.appendChild(avatar);
      const meta = create('div', 'bot-meta');
      const nameLine = create('div', 'bot-name');
      nameLine.appendChild(create('span', '', bot.name || bot.id));
      nameLine.appendChild(create('span', `bots-dot ${st.dotClass}`));
      meta.appendChild(nameLine);
      meta.appendChild(create('div', 'bot-sub', st.summary));
      row.appendChild(meta);
      const activate = () => {
        state.mobilePanel = 'main';
        state.pendingAutoMain = false;
        void selectBot(bot.id);
      };
      row.addEventListener('click', activate);
      row.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          activate();
        }
      });
      list.appendChild(row);
    });
  }

  function triggerSourceDetail(source) {
    if (!source) return '';
    if (source.type === 'cron') {
      return source.schedule || (source.every_seconds ? `every ${source.every_seconds}s` : '—');
    }
    if (source.type === 'fs') {
      const paths = Array.isArray(source.paths) ? source.paths.join(', ') : '';
      return paths || '—';
    }
    return source.type || '—';
  }

  function renderTriggersPanel() {
    const panel = el('bots-triggers-panel');
    const lastEl = el('bots-last-evidence');
    const errEl = el('bots-error-count');
    const resultEl = el('bots-trigger-result');
    if (resultEl) {
      resultEl.hidden = !state.triggerResult;
      resultEl.textContent = state.triggerResult || '';
      resultEl.className = `bots-trigger-result${state.triggerResultError ? ' error' : ''}`;
    }
    if (!panel) return;
    clear(panel);
    if (state.disabled) {
      panel.appendChild(create('div', 'bots-hint', 'supervisor 未启用'));
      if (lastEl) lastEl.textContent = 'last: —';
      if (errEl) { errEl.textContent = '0 errors'; errEl.className = 'bots-ok'; }
      return;
    }
    if (state.triggerError) {
      panel.appendChild(create('div', 'bots-hint', state.triggerError));
    } else if (!state.triggers) {
      panel.appendChild(create('div', 'bots-hint', '加载中…'));
    } else if (!state.triggers.enabled) {
      panel.appendChild(create('div', 'bots-hint', 'triggers 未启用（triggers.enabled=false）'));
    } else if (!Array.isArray(state.triggers.sources) || !state.triggers.sources.length) {
      panel.appendChild(create('div', 'bots-hint', '未配置 trigger 源'));
    } else {
      state.triggers.sources.forEach((source) => {
        const row = create('div', 'bots-trigger-row');
        const dotClass = !source.enabled ? 'offline' : (source.type === 'fs' ? 'blue' : 'green');
        row.appendChild(create('span', `bots-dot ${dotClass}`));
        row.appendChild(create('span', 'name', source.type || source.id));
        row.appendChild(create('span', 'detail', `${source.id || ''}${source.id ? ' · ' : ''}${triggerSourceDetail(source)}`));
        const last = source.last_triggered_at ? formatTriggerTime(source.last_triggered_at) : '—';
        row.appendChild(create('span', 'sub', last));
        panel.appendChild(row);
      });
    }
    if (state.triggers) {
      const lastEv = state.triggers.last_evidence;
      if (lastEl) lastEl.textContent = `last: ${lastEv && lastEv.summary ? lastEv.summary : '—'}`;
      const errors = Number(state.triggers.error_count || 0);
      if (errEl) {
        errEl.textContent = `${errors} errors`;
        errEl.className = errors > 0 ? 'bots-err-count' : 'bots-ok';
      }
    }
  }

  function renderMainHeader() {
    const bot = activeBot();
    const avatar = el('bots-main-avatar');
    const nameEl = el('bots-main-name');
    const statusEl = el('bots-main-status');
    const subEl = el('bots-main-sub');
    const newThreadBtn = el('bots-new-thread-btn');
    if (!bot) {
      if (avatar) avatar.textContent = '?';
      if (nameEl) nameEl.textContent = state.disabled ? 'Supervisor 未启用' : '未选择 Bot';
      if (statusEl) { statusEl.textContent = '—'; statusEl.className = 'bots-badge muted'; }
      if (subEl) {
        subEl.textContent = state.disabled
          ? '在 asterwynd.yaml 设置 supervisor.enabled: true 后重启'
          : (state.loading ? '加载中…' : '从左侧选择或新建 Bot');
      }
      if (newThreadBtn) newThreadBtn.disabled = true;
    } else {
      const st = Model.botStatus(bot);
      if (avatar) avatar.textContent = String(bot.name || '?').trim().slice(0, 1).toUpperCase() || '?';
      if (nameEl) nameEl.textContent = bot.name || bot.id;
      if (statusEl) {
        statusEl.textContent = st.status;
        statusEl.className = `bots-badge ${st.status === 'working' ? 'warn' : (st.status === 'queued' ? 'fast' : 'ok')}`;
      }
      if (subEl) {
        const memoryCount = bot.memory_count != null ? bot.memory_count : 0;
        subEl.textContent = `persona: ${bot.persona || '—'} · bot_id ${bot.id} · memory ${memoryCount}`;
      }
      if (newThreadBtn) newThreadBtn.disabled = false;
    }
    document.querySelectorAll('.bots-mtab').forEach((tab) => {
      tab.classList.toggle('active', tab.dataset.botsView === state.mainView);
    });
  }

  function renderTargetHint() {
    const hint = el('bots-target-hint');
    if (!hint) return;
    clear(hint);
    if (!state.targetThreadId) {
      hint.hidden = true;
      return;
    }
    hint.hidden = false;
    hint.appendChild(create('span', 'bots-mono', `→ 目标 Thread ${state.targetThreadId}（下一条消息走 Fast Path）`));
    const clearBtn = create('button', '', '× 清除目标');
    clearBtn.type = 'button';
    clearBtn.addEventListener('click', () => {
      state.targetThreadId = null;
      renderAll();
    });
    hint.appendChild(clearBtn);
  }

  function feedDetailForReply(row) {
    const wrap = create('div', 'bots-expand');
    const goal = create('span', 'kv');
    goal.appendChild(create('b', '', 'goal'));
    goal.appendChild(create('span', '', row.goal || '—'));
    wrap.appendChild(goal);
    const trace = create('span', 'kv');
    trace.appendChild(create('b', '', 'trace'));
    trace.appendChild(create('span', 'link', row.traceRef || '—'));
    wrap.appendChild(trace);
    const result = create('span', 'kv');
    result.appendChild(create('b', '', 'result_ref'));
    result.appendChild(create('span', 'link', row.resultRef || '—'));
    wrap.appendChild(result);
    const run = create('span', 'kv');
    run.appendChild(create('b', '', 'run_id'));
    run.appendChild(create('span', 'link', row.runId || '—'));
    wrap.appendChild(run);
    const tid = create('span', 'kv');
    tid.appendChild(create('b', '', 'thread'));
    tid.appendChild(create('span', 'link', row.threadId || '—'));
    wrap.appendChild(tid);
    return wrap;
  }

  function renderChatView() {
    const chat = el('bots-chat-view');
    if (!chat) return;
    const wasNearBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 140;
    clear(chat);
    if (state.disabled) {
      chat.appendChild(create('div', 'bots-empty', state.disabledMessage));
      return;
    }
    if (!state.activeBotId) {
      chat.appendChild(create('div', 'bots-empty', state.loading ? '加载中…' : '从左侧选择或新建一个 Bot 开始。'));
      return;
    }
    const bot = activeBot();
    const botName = (bot && bot.name) || 'Bot';
    const rows = Array.isArray(state.feedRows) ? state.feedRows : [];
    if (!rows.length) {
      chat.appendChild(create('div', 'bots-empty', '还没有 Thread。发一条消息开始对话，或点击 Threads 查看已创建的 Thread。'));
      return;
    }
    rows.forEach((row) => {
      if (row.type === 'user') {
        const node = create('div', `bots-row user${row.pending ? ' pending' : ''}`);
        node.appendChild(create('span', 'who', '你'));
        node.appendChild(create('span', 'tm', row.time || ''));
        node.appendChild(create('span', 'content', row.text || ''));
        chat.appendChild(node);
        return;
      }
      if (row.type === 'event') {
        const node = create('div', `bots-row event${row.level === 'error' ? ' error' : ''}`);
        const content = create('span', 'content');
        const dotClass = row.level === 'error' ? 'pink' : (row.noticeKind === 'message_queued' ? 'amber' : 'blue');
        content.appendChild(create('span', `bots-dot ${dotClass}`));
        content.appendChild(create('span', '', row.text || ''));
        node.appendChild(content);
        if (row.dismissible) {
          const btn = create('button', 'dismiss', '×');
          btn.type = 'button';
          btn.title = '关闭提示';
          btn.addEventListener('click', (ev) => {
            ev.stopPropagation();
            dismissNotice(row.id);
          });
          node.appendChild(btn);
        }
        chat.appendChild(node);
        return;
      }
      if (row.type === 'reply') {
        const node = create('div', 'bots-row reply');
        node.dataset.rowId = row.id;
        if (row.threadId) node.dataset.threadId = row.threadId;
        node.appendChild(create('span', 'who', botName));
        node.appendChild(create('span', 'tm', row.time || ''));
        const content = create('span', 'content');
        if (row.threadId) content.appendChild(create('span', 'bots-tname', row.threadId));
        if (row.routeLabel) {
          const routeClass = row.route === 'router' ? 'warn' : 'fast';
          content.appendChild(create('span', `bots-badge ${routeClass}`, row.routeLabel));
        }
        if (row.status) {
          content.appendChild(create('span', `bots-badge ${row.statusTone || Model.statusTone(row.status)}`, row.status));
        }
        content.appendChild(create('span', 'bots-summary', row.summary || ''));
        const actions = create('span', 'bots-actions');
        const runId = row.runId || (row.traceRef && row.traceRef.match(/\.asterwynd\/traces\/([A-Za-z0-9_-]+)\.json$/)?.[1]) || null;
        if (runId && !row.synthetic) {
          const traceLink = create('a', '', 'Trace ↗');
          traceLink.href = '#';
          traceLink.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            void openTrace(runId);
          });
          actions.appendChild(traceLink);
        }
        if (row.threadId) {
          const threadLink = create('a', '', 'Thread');
          threadLink.href = '#';
          threadLink.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            openThread(row.threadId);
          });
          actions.appendChild(threadLink);
        }
        if (row.resultRef) {
          const resultLink = create('a', '', 'result_ref ↗');
          resultLink.href = '#';
          resultLink.addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            toggleExpandRow(row.id);
          });
          actions.appendChild(resultLink);
        }
        content.appendChild(actions);
        content.addEventListener('click', () => toggleExpandRow(row.id));
        node.appendChild(content);
        chat.appendChild(node);
        if (state.expandedRows.has(row.id)) {
          chat.appendChild(feedDetailForReply(row));
        }
        return;
      }
    });
    if (wasNearBottom) chat.scrollTop = chat.scrollHeight;
  }

  function renderThreadsView() {
    const container = el('bots-threads-view');
    if (!container) return;
    clear(container);
    const head = create('div', 'bots-trow head');
    head.appendChild(create('span', '', 'thread'));
    head.appendChild(create('span', '', 'goal / 摘要'));
    head.appendChild(create('span', '', '状态'));
    const updHead = create('span', 'upd', 'updated');
    head.appendChild(updHead);
    container.appendChild(head);
    if (state.disabled) {
      container.appendChild(create('div', 'bots-empty', state.disabledMessage));
      return;
    }
    if (!state.threads.length) {
      container.appendChild(create('div', 'bots-empty', '还没有 Thread。在 Chat 发一条消息开始。'));
      return;
    }
    const feedRows = Array.isArray(state.feedRows) ? state.feedRows : [];
    state.threads.forEach((thread) => {
      const replies = feedRows.filter(
        (row) => row.threadId === thread.id && row.type === 'reply' && !row.synthetic
      );
      const lastReply = replies.length ? replies[replies.length - 1] : null;
      const row = create('div', 'bots-trow');
      row.dataset.threadId = thread.id;
      row.appendChild(create('span', 'tid', thread.id));
      const goalCol = create('span', 'goal');
      const goalText = thread.goal || '(no goal)';
      const summaryText = lastReply && lastReply.summary ? ` — ${lastReply.summary}` : '';
      goalCol.appendChild(create('span', '', `${goalText}${summaryText}`));
      const budgetUsed = (thread.budget && thread.budget.used) || {};
      const metaParts = [
        `${thread.gate || 'open'}`,
        `budget ${budgetUsed.tokens != null ? budgetUsed.tokens : 0} tok`,
        `${budgetUsed.runs != null ? budgetUsed.runs : 0} run`,
      ];
      if (thread.dedupe_key) metaParts.push(`dedupe ${thread.dedupe_key}`);
      goalCol.appendChild(create('span', 'bots-meta', ` · ${metaParts.join(' · ')}`));
      row.appendChild(goalCol);
      const statusCol = create('span', 'st');
      const route = thread.route || state.routeByThread[thread.id] || '';
      const routeLbl = Model.routeLabel(route);
      if (routeLbl) {
        statusCol.appendChild(create('span', `bots-badge ${route === 'router' ? 'warn' : 'fast'}`, route === 'router' ? 'Slow' : 'Fast'));
      }
      let statusText = thread.status || 'open';
      if (thread.running) statusText = 'running';
      else if (lastReply && lastReply.status) statusText = lastReply.status;
      else if (Number(thread.inbox_size || 0) > 0) statusText = 'queued';
      statusCol.appendChild(create('span', `bots-badge ${Model.statusTone(statusText)}`, statusText));
      row.appendChild(statusCol);
      row.appendChild(create('span', 'upd', Model.formatTime(thread.updated_at)));
      row.addEventListener('click', () => {
        state.openedThreadId = state.openedThreadId === thread.id ? null : thread.id;
        renderAll();
      });
      container.appendChild(row);
      if (state.openedThreadId === thread.id) {
        container.appendChild(renderThreadDetail(thread));
      }
    });
  }

  function renderThreadDetail(thread) {
    const detail = state.threadDetails[thread.id];
    const meta = (detail && detail.thread) || thread;
    const wrap = create('div', 'bots-thread-detail');
    const worker = meta.worker || {};
    const budgetUsed = (meta.budget && meta.budget.used) || {};
    const rows = [
      ['thread_id', meta.id || thread.id],
      ['goal', meta.goal || '—'],
      ['gate', meta.gate || '—'],
      ['status', meta.status || '—'],
      ['route', meta.route || '—'],
      ['dedupe_key', meta.dedupe_key || '—'],
      ['dedupe_keys', Array.isArray(meta.dedupe_keys) && meta.dedupe_keys.length ? meta.dedupe_keys.join(', ') : '—'],
      ['subscriber_mode', meta.subscriber_mode || '—'],
      ['budget.used', `${budgetUsed.tokens != null ? budgetUsed.tokens : 0} tok · ${budgetUsed.runs != null ? budgetUsed.runs : 0} run`],
      ['worker.subagent_id', worker.subagent_id || '—'],
      ['worker.run_id', worker.run_id || '—'],
      ['worker.run_ids', Array.isArray(worker.run_ids) && worker.run_ids.length ? worker.run_ids.join(', ') : '—'],
      ['worker.result_refs', Array.isArray(worker.result_refs) && worker.result_refs.length ? worker.result_refs.join(', ') : '—'],
      ['worker.trace_refs', Array.isArray(worker.trace_refs) && worker.trace_refs.length ? worker.trace_refs.join(', ') : '—'],
    ];
    rows.forEach(([label, value]) => {
      const kv = create('div', 'bots-kv');
      kv.appendChild(create('span', '', label));
      kv.appendChild(create('span', 'bots-mono', value));
      wrap.appendChild(kv);
    });
    const actions = create('div', 'bots-thread-actions');
    const continueBtn = create('button', 'bots-btn small', '在此 Thread 继续发送');
    continueBtn.type = 'button';
    continueBtn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      selectTargetThread(thread.id);
    });
    actions.appendChild(continueBtn);
    const listThread = state.threads.find((item) => item.id === thread.id) || thread;
    const runId = listThread.running || listThread.status === 'running'
      ? null
      : activeTraceRunIdFromThread(listThread);
    if (runId) {
      const traceBtn = create('button', 'bots-btn ghost small', '查看 Trace');
      traceBtn.type = 'button';
      traceBtn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        void openTrace(runId);
      });
      actions.appendChild(traceBtn);
    }
    const closeBtn = create('button', 'bots-btn ghost small', '收起');
    closeBtn.type = 'button';
    closeBtn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      state.openedThreadId = null;
      renderAll();
    });
    actions.appendChild(closeBtn);
    wrap.appendChild(actions);
    if (detail && detail.truncated) {
      wrap.appendChild(create('div', 'bots-hint', '该 Thread 日志超过 100 条，仅显示最近 100 条'));
    }
    const entries = (detail && Array.isArray(detail.entries)) ? detail.entries : [];
    const timeline = create('div', 'bots-roomlog');
    if (!entries.length) {
      timeline.appendChild(create('div', 'bots-hint', '暂无 RoomLog 条目'));
    }
    entries.forEach((entry) => {
      const line = create('div', 'bots-roomlog-entry');
      line.appendChild(create('span', 'seq', `#${entry.seq != null ? entry.seq : '?'}`));
      line.appendChild(create('span', 'sp', entry.speaker || entry.kind || 'system'));
      line.appendChild(create('span', 'bots-mono', Model.formatTime(entry.ts)));
      line.appendChild(create('span', '', entry.text || ''));
      timeline.appendChild(line);
    });
    wrap.appendChild(timeline);
    return wrap;
  }

  function kvRow(label, value, mono) {
    const row = create('div', 'bots-kv2');
    row.appendChild(create('span', '', label));
    row.appendChild(create('span', mono ? 'bots-mono' : '', value == null ? '—' : value));
    return row;
  }

  function card(title, badgeText, badgeClass) {
    const node = create('div', 'bots-card');
    const head = create('h4');
    head.appendChild(create('span', '', title));
    if (badgeText) head.appendChild(create('span', `bots-badge ${badgeClass || 'muted'}`, badgeText));
    node.appendChild(head);
    return node;
  }

  function renderOverviewTab(body) {
    const detail = state.activeBotDetail;
    if (!detail) {
      body.appendChild(create('div', 'bots-hint', '选择 Bot 查看 Overview 证据。'));
      return;
    }
    const bot = detail.bot || {};
    const memory = detail.memory || {};
    const sup = detail.supervisor || {};
    const identity = card('Bot 身份', 'persisted', 'ok');
    identity.appendChild(kvRow('name / id', `${bot.name || '—'} · ${bot.id || '—'}`, true));
    identity.appendChild(kvRow('session', bot.session_id || `bot-${bot.id || ''}`, true));
    identity.appendChild(kvRow('home memory', `${memory.dir || '—'} (${memory.count != null ? memory.count : 0})`, true));
    identity.appendChild(kvRow('注入', 'ContextBuilder ✓ · Bot 会话'));
    if (memory.note) identity.appendChild(create('div', 'bots-hint', memory.note));
    body.appendChild(identity);

    const supervisor = card('Supervisor', 'read_only', 'fast');
    const tools = Array.isArray(sup.tool_whitelist) ? sup.tool_whitelist : [];
    const licenseCount = tools.length || 9;
    supervisor.appendChild(kvRow('Router 工具', `${tools.length}/${licenseCount} 白名单`));
    const fastPathText = Array.isArray(sup.fast_path) && sup.fast_path.includes('thread_id')
      ? 'thread / rules / dedupe'
      : ((sup.fast_path || []).join(' / ') || '—');
    supervisor.appendChild(kvRow('Fast Path', fastPathText));
    const license = sup.worker_license || {};
    supervisor.appendChild(kvRow('Worker 许可', `${license.max_active != null ? license.max_active : '—'} active · ${license.max_queued_runs != null ? license.max_queued_runs : '—'} queue · depth ${license.max_depth != null ? license.max_depth : '—'}`));
    supervisor.appendChild(kvRow('worker_mode', sup.worker_mode || '—'));
    let currentWorker = '—';
    const activeThread = state.threads.find((t) => t.active_run_id) || state.threads[0];
    if (activeThread) {
      const worker = activeThread.worker || {};
      currentWorker = `${worker.subagent_id || '—'} · ${activeThread.active_run_id || worker.run_id || '—'} · ${activeThread.running ? 'running' : 'idle'}`;
    }
    supervisor.appendChild(kvRow('当前 Worker', currentWorker, true));
    body.appendChild(supervisor);

    const activity = card('最近活动');
    const recent = state.feedRows.slice(-3).reverse();
    if (!recent.length) {
      activity.appendChild(create('div', 'bots-hint', '暂无活动'));
    } else {
      recent.forEach((row) => {
        const text = row.text || row.summary || '';
        activity.appendChild(kvRow(row.time || '—', Model.boundedSummary(`${row.threadId || ''} ${text}`.trim(), 80)));
      });
    }
    body.appendChild(activity);
  }

  function renderMemoryTab(body) {
    const detail = state.activeBotDetail;
    if (!detail || !detail.memory) {
      body.appendChild(create('div', 'bots-hint', '选择 Bot 查看 home memory。'));
      return;
    }
    const memory = detail.memory;
    const head = card('Home Memory', `${memory.count != null ? memory.count : 0} 条`, 'ok');
    const entries = Array.isArray(memory.entries) ? memory.entries : [];
    if (!entries.length) {
      head.appendChild(create('div', 'bots-hint', '暂无 home memory 条目'));
    }
    entries.forEach((entry) => {
      const item = create('div', 'bots-memory-entry');
      const headRow = create('div', 'bots-memory-head');
      headRow.appendChild(create('span', 'mname', entry.name || '—'));
      headRow.appendChild(create('span', 'mdesc', entry.description || ''));
      headRow.appendChild(create('span', 'bots-meta', `${entry.type || 'project'} · ${entry.importance != null ? entry.importance : '?'}`));
      headRow.addEventListener('click', () => {
        if (state.expandedMemory.has(entry.name)) state.expandedMemory.delete(entry.name);
        else state.expandedMemory.add(entry.name);
        renderAll();
      });
      item.appendChild(headRow);
      if (state.expandedMemory.has(entry.name) && entry.body_preview) {
        item.appendChild(create('div', 'bots-memory-body', entry.body_preview));
      }
      head.appendChild(item);
    });
    if (memory.entries_truncated) {
      head.appendChild(create('div', 'bots-hint', '仅显示前 100 条记忆（按名称排序）'));
    }
    body.appendChild(head);

    const inject = card('注入检查', memory.injection && memory.injection.memory_index ? 'MemoryIndex ✓' : '', 'ok');
    inject.appendChild(kvRow('ContextBuilder', memory.injection && memory.injection.context_builder ? '✓' : '—'));
    inject.appendChild(kvRow('注入范围', memory.injection && memory.injection.scope ? memory.injection.scope : 'bot_session_only', true));
    inject.appendChild(kvRow('memory dir', memory.dir || '—', true));
    inject.appendChild(kvRow('条目数', String(memory.count != null ? memory.count : entries.length)));
    if (memory.note) inject.appendChild(create('div', 'bots-hint', memory.note));
    body.appendChild(inject);
  }

  function renderCostTab(body) {
    if (state.costError) {
      body.appendChild(create('div', 'bots-hint', state.costError));
      return;
    }
    if (!state.cost) {
      body.appendChild(create('div', 'bots-hint', '加载中…'));
      return;
    }
    const cost = state.cost;
    const snap = cost.snapshot || {};
    const enforced = Boolean(snap.enforced);
    const head = card('今日 Cost', enforced ? 'enforced' : 'unbounded', enforced ? 'ok' : 'muted');
    head.appendChild(kvRow('UTC 日期', snap.date || '—', true));
    const used = Number(snap.used_usd || 0);
    const limit = Number(snap.limit_usd || 0);
    head.appendChild(kvRow('used / limit', `${Model.formatCost(used)} / ${enforced ? Model.formatCost(limit) : '不限'}`, true));
    const bar = create('div', 'bots-cost-bar');
    const fill = create('span');
    const pct = enforced && limit > 0 ? Math.min(100, Math.max(0, (used / limit) * 100)) : 0;
    fill.style.width = `${pct}%`;
    bar.appendChild(fill);
    head.appendChild(bar);
    head.appendChild(kvRow('reserved', Model.formatCost(snap.reserved_usd != null ? snap.reserved_usd : 0), true));
    const unattributed = snap.unattributed || {};
    head.appendChild(kvRow('unattributed', `${unattributed.tokens != null ? unattributed.tokens : 0} tok · ${Model.formatCost(unattributed.cost != null ? unattributed.cost : 0)}`, true));
    if (cost.budget_exceeded) {
      head.appendChild(kvRow('budget_exceeded', 'true', true));
    }
    body.appendChild(head);

    const ledgerCard = card('Ledger · 最近调用', `${(cost.recent || []).length} 条`, 'fast');
    const recent = Array.isArray(cost.recent) ? cost.recent : [];
    if (!recent.length) {
      ledgerCard.appendChild(create('div', 'bots-hint', '今日暂无 ledger 调用'));
    }
    recent.forEach((entry) => {
      const amount = entry.cost_cached != null ? entry.cost_cached : entry.cost;
      const line = `${entry.phase || 'call'} · ${entry.model || '—'} · ${entry.input_tokens != null ? entry.input_tokens : 0}+${entry.output_tokens != null ? entry.output_tokens : 0} tok · ${Model.formatCost(amount)}`;
      ledgerCard.appendChild(kvRow(Model.formatTimeSeconds(entry.ts, true), line, true));
    });
    body.appendChild(ledgerCard);
  }

  function renderTriggersTab(body) {
    if (state.triggerError) {
      body.appendChild(create('div', 'bots-hint', state.triggerError));
      return;
    }
    if (!state.triggers) {
      body.appendChild(create('div', 'bots-hint', '加载中…'));
      return;
    }
    const triggers = state.triggers;
    const head = card('只读源', triggers.enabled ? 'read-only' : 'disabled', triggers.enabled ? 'ok' : 'muted');
    const sources = Array.isArray(triggers.sources) ? triggers.sources : [];
    if (!triggers.enabled) {
      head.appendChild(create('div', 'bots-hint', 'triggers 未启用（triggers.enabled=false）'));
    } else if (!sources.length) {
      head.appendChild(create('div', 'bots-hint', '未配置 trigger 源'));
    }
    sources.forEach((source) => {
      let detail = triggerSourceDetail(source);
      const st = source.state || {};
      if (source.type === 'cron') {
        detail += ` · last ${st.last_evaluated || st.last_bucket || '—'} · pending ${st.pending != null ? st.pending : source.pending || 0}`;
      } else if (source.type === 'fs') {
        detail += ` · ${st.initialized ? 'initialized' : 'baseline pending'} · ${st.tracked_files != null ? st.tracked_files : 0} files`;
      }
      head.appendChild(kvRow(source.id || source.type, detail, true));
    });
    const writes = triggers.self_writes || {};
    head.appendChild(kvRow('self-write 抑制', `Write/Edit ✓ · ${writes.count != null ? writes.count : 0} entries`));
    head.appendChild(kvRow('dedupe', 'trigger:<source>:<source_id>:<dedupe_key>', true));
    const runBtn = create('button', 'bots-btn ghost small', state.runOnceBusy ? '▶ running…' : '▶ Run once');
    runBtn.type = 'button';
    runBtn.style.marginTop = '6px';
    runBtn.disabled = state.disabled || !triggers.enabled || !sources.length || state.runOnceBusy;
    runBtn.addEventListener('click', () => { void runOnce(); });
    head.appendChild(runBtn);
    head.appendChild(create('div', 'bots-hint', 'Run once 会派发 Worker（按默认模式执行，可能修改文件）'));
    if ((writes.entries || []).length) {
      (writes.entries || []).slice(0, 5).forEach((entry) => {
        head.appendChild(create('div', 'bots-evidence-row', `${formatTriggerTime(entry.recorded_at)} · ${entry.relative_path || '—'} · ${entry.tool || '—'} · ${entry.actor_run_id || '—'}`));
      });
    }
    body.appendChild(head);

    const evidenceCard = card('最近证据', `${triggers.evidence_total != null ? triggers.evidence_total : 0} 条`, 'fast');
    const recent = (Array.isArray(triggers.recent_evidence) ? triggers.recent_evidence : []).slice(-10).reverse();
    if (!recent.length) {
      evidenceCard.appendChild(create('div', 'bots-hint', '暂无 trigger 证据'));
    }
    recent.forEach((record) => {
      const row = create('div', `bots-evidence-row${record.summary === 'error' || record.status === 'error' || record.status === 'router_error' ? ' error' : ''}`);
      row.appendChild(create('span', 'ev-summary', record.summary || record.status || '—'));
      const detailParts = [];
      if (record.source || record.source_id) detailParts.push(`${record.source || ''}/${record.source_id || ''}`);
      if (record.route) detailParts.push(`route=${record.route}`);
      if (record.thread_id) detailParts.push(`thread=${record.thread_id}`);
      if (record.run_id) detailParts.push(`run=${record.run_id}`);
      if (record.reason) detailParts.push(typeof record.reason === 'string' ? record.reason : Model.boundedSummary(JSON.stringify(record.reason), 60));
      row.appendChild(create('span', '', `${Model.formatTime(record.ts)} · ${detailParts.join(' · ') || record.status || ''}`));
      evidenceCard.appendChild(row);
    });
    body.appendChild(evidenceCard);
  }

  function renderTraceTab(body) {
    const listCard = card('最近 Trace', `${state.traces.length} 条`, 'ok');
    const traces = Array.isArray(state.traces) ? state.traces : [];
    if (!traces.length) {
      listCard.appendChild(create('div', 'bots-hint', '暂无 Trace'));
    }
    traces.forEach((trace) => {
      const row = create('div', `bots-trace-row${trace.run_id === state.activeTraceRunId ? ' active' : ''}`);
      row.appendChild(create('span', 'rid', String(trace.run_id || '').slice(0, 12)));
      row.appendChild(create('span', 'trace-meta', `worker · ${trace.status || '?'} · ${Model.formatDuration(trace.duration_seconds)}${trace.thread_id ? ` · ${trace.thread_id}` : ''}`));
      row.addEventListener('click', () => { void openTrace(trace.run_id); });
      listCard.appendChild(row);
    });
    body.appendChild(listCard);

    if (state.traceError) {
      const errCard = card('Trace 详情');
      errCard.appendChild(create('div', 'bots-hint', state.traceError));
      body.appendChild(errCard);
      return;
    }
    if (state.traceLoading) {
      const loading = card('Trace 详情');
      loading.appendChild(create('div', 'bots-hint', '加载中…'));
      body.appendChild(loading);
      return;
    }
    if (state.activeTrace && state.activeTrace.trace) {
      const trace = state.activeTrace.trace;
      const steps = Array.isArray(trace.steps) ? trace.steps : [];
      const detailCard = card(`Trace ${state.activeTrace.run_id || ''}`, `${steps.length} steps`, 'fast');
      if (!steps.length) {
        detailCard.appendChild(create('div', 'bots-hint', '该 trace 无 steps'));
      }
      steps.forEach((step) => {
        const row = create('div', 'bots-trace-step');
        row.appendChild(create('span', 't', step.type || 'step'));
        let ts = step.timestamp;
        if (typeof ts === 'number') ts = new Date(ts * 1000);
        row.appendChild(create('span', 'step-ts', ts ? Model.formatTimeSeconds(ts) : ''));
        row.appendChild(create('span', '', Model.summarizeTraceStep(step)));
        detailCard.appendChild(row);
      });
      body.appendChild(detailCard);
    } else {
      const hintCard = card('Trace 详情');
      hintCard.appendChild(create('div', 'bots-hint', '点击最近 Trace 或回复行的 Trace 链接查看 step 时间线。'));
      body.appendChild(hintCard);
    }
  }

  function renderRightPanel() {
    document.querySelectorAll('.bots-rtab').forEach((tab) => {
      tab.classList.toggle('active', tab.dataset.botsRight === state.rightTab);
    });
    const body = el('bots-rbody');
    if (!body) return;
    clear(body);
    if (state.rightTab === 'overview') renderOverviewTab(body);
    else if (state.rightTab === 'memory') renderMemoryTab(body);
    else if (state.rightTab === 'cost') renderCostTab(body);
    else if (state.rightTab === 'triggers') renderTriggersTab(body);
    else if (state.rightTab === 'trace') renderTraceTab(body);
  }

  function renderComposer() {
    const input = el('bots-input');
    const sendBtn = el('bots-send-btn');
    const hint = el('bots-composer-hint');
    if (!input || !sendBtn) return;
    const bot = activeBot();
    const unavailable = state.disabled || !state.activeBotId || state.sending;
    input.disabled = unavailable;
    if (bot) {
      input.placeholder = `给 ${bot.name || 'Bot'} 发消息…（运行中自动排队，不会丢）`;
    } else {
      input.placeholder = '给 Bot 发消息…（运行中自动排队，不会丢）';
    }
    sendBtn.disabled = unavailable || !input.value.trim();
    if (hint) {
      const target = state.targetThreadId ? ` · 目标 Thread ${state.targetThreadId}` : '';
      hint.textContent = `Enter 发送 · Shift+Enter 换行 · source: user · Fast/Slow 自动路由${target}`;
    }
  }

  function renderMobileNav() {
    const layout = el('bots-layout');
    if (layout) layout.dataset.mobilePanel = state.mobilePanel;
    document.querySelectorAll('.bots-mobile-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.botsPanel === state.mobilePanel);
    });
  }

  function renderAll() {
    rebuildFeed();
    renderToolbar();
    renderBotsList();
    renderTriggersPanel();
    renderMainHeader();
    renderTargetHint();
    const chat = el('bots-chat-view');
    const threads = el('bots-threads-view');
    if (chat && threads) {
      chat.hidden = state.mainView !== 'chat';
      threads.hidden = state.mainView !== 'threads';
    }
    if (state.mainView === 'threads') renderThreadsView();
    else renderChatView();
    renderRightPanel();
    renderComposer();
    renderMobileNav();
  }

  // ------------------------------------------------------------------ dialog

  function openNewBotDialog() {
    if (state.disabled) return;
    const dialog = el('bots-dialog');
    const scrim = el('bots-dialog-scrim');
    if (!dialog || !scrim) return;
    state.lastFocus = document.activeElement;
    const nameInput = el('bots-new-name');
    const personaInput = el('bots-new-persona');
    const promptInput = el('bots-new-system-prompt');
    const errEl = el('bots-dialog-error');
    if (nameInput) nameInput.value = '';
    if (personaInput) personaInput.value = '';
    if (promptInput) promptInput.value = '';
    if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
    dialog.hidden = false;
    scrim.hidden = false;
    state.dialogOpen = true;
    if (nameInput) nameInput.focus();
  }

  function closeNewBotDialog() {
    const dialog = el('bots-dialog');
    const scrim = el('bots-dialog-scrim');
    if (dialog) dialog.hidden = true;
    if (scrim) scrim.hidden = true;
    state.dialogOpen = false;
    if (state.lastFocus && typeof state.lastFocus.focus === 'function') {
      try { state.lastFocus.focus(); } catch (err) { /* ignore */ }
    }
    state.lastFocus = null;
  }

  async function submitNewBot(ev) {
    if (ev) ev.preventDefault();
    const nameInput = el('bots-new-name');
    const personaInput = el('bots-new-persona');
    const promptInput = el('bots-new-system-prompt');
    const errEl = el('bots-dialog-error');
    const submitBtn = document.querySelector('#bots-new-bot-form button[type="submit"]');
    const name = nameInput ? nameInput.value.trim() : '';
    const persona = personaInput ? personaInput.value.trim() : '';
    const systemPrompt = promptInput ? promptInput.value : '';
    if (!name) {
      if (errEl) { errEl.textContent = '名称不能为空'; errEl.hidden = false; }
      return;
    }
    if (submitBtn) submitBtn.disabled = true;
    const res = await apiRaw('/api/supervisor/bots', {
      method: 'POST',
      body: JSON.stringify({ workspace: state.workspace, name, persona, system_prompt: systemPrompt }),
    });
    if (submitBtn) submitBtn.disabled = false;
    if (res.status === 403 && res.body && res.body.error === 'supervisor_disabled') {
      applyDisabled(res.body.message || '');
      closeNewBotDialog();
      return;
    }
    if (!res.ok || !res.body) {
      const code = (res.body && (res.body.error || res.body.message)) || `HTTP ${res.status}`;
      if (errEl) { errEl.textContent = Model.readableError(code, code); errEl.hidden = false; }
      return;
    }
    const newId = res.body.bot && res.body.bot.id;
    closeNewBotDialog();
    await refreshSupervisor({ selectBotId: newId });
  }

  // ------------------------------------------------------------------ bind

  function onWorkspaceSelectChange() {
    const select = el('bots-workspace-select');
    if (!select) return;
    const ws = select.value;
    if (!ws) return;
    if (!resetForWorkspace(ws)) return;
    state.activeBotId = null;
    renderAll();
    if (window.AsterwyndWorkspace && typeof window.AsterwyndWorkspace.set === 'function') {
      window.AsterwyndWorkspace.set(ws, 'bots');
    }
    void refreshSupervisor();
  }

  function onSharedWorkspaceEvent(ev) {
    const detail = (ev && ev.detail) || {};
    if (detail.source === 'bots') return;
    const ws = String(detail.workspace || '');
    if (!ws || ws === state.workspace) return;
    if (!state.initialized || !state.visible) {
      state.workspace = ws;
      state.activeBotId = null;
      state.bots = [];
      resetBotScopedState();
      resetWorkspaceScopedState();
      state.epoch += 1;
      state.opSeq += 1;
      state.refreshToken += 1;
      try { localStorage.setItem('asterwynd.bots_workspace', ws); } catch (err) { /* ignore */ }
      return;
    }
    if (!resetForWorkspace(ws)) return;
    state.activeBotId = null;
    const select = el('bots-workspace-select');
    if (select && Array.from(select.options).some((opt) => opt.value === ws)) select.value = ws;
    renderAll();
    void refreshSupervisor();
  }

  function bind() {
    const workspaceSelect = el('bots-workspace-select');
    if (workspaceSelect) workspaceSelect.addEventListener('change', onWorkspaceSelectChange);
    window.addEventListener('asterwynd:workspace-changed', onSharedWorkspaceEvent);

    document.querySelectorAll('.bots-rtab').forEach((tab) => {
      tab.addEventListener('click', () => {
        state.rightTab = tab.dataset.botsRight || 'overview';
        renderAll();
      });
    });
    document.querySelectorAll('.bots-mtab').forEach((tab) => {
      tab.addEventListener('click', () => {
        state.mainView = tab.dataset.botsView === 'threads' ? 'threads' : 'chat';
        renderAll();
      });
    });
    document.querySelectorAll('.bots-mobile-btn').forEach((btn) => {
      btn.addEventListener('click', () => setMobilePanel(btn.dataset.botsPanel || 'main'));
    });
    const newThreadBtn = el('bots-new-thread-btn');
    if (newThreadBtn) {
      newThreadBtn.addEventListener('click', () => {
        state.targetThreadId = null;
        state.mainView = 'chat';
        state.pendingAutoMain = false;
        renderAll();
        const input = el('bots-input');
        if (input && !input.disabled) input.focus();
      });
    }
    const sendBtn = el('bots-send-btn');
    if (sendBtn) sendBtn.addEventListener('click', () => { void sendMessage(); });
    const input = el('bots-input');
    if (input) {
      input.addEventListener('input', () => {
        const btn = el('bots-send-btn');
        if (btn) btn.disabled = state.disabled || !state.activeBotId || state.sending || !input.value.trim();
        input.style.height = 'auto';
        input.style.height = `${Math.min(120, input.scrollHeight)}px`;
      });
      input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' && !ev.shiftKey) {
          ev.preventDefault();
          void sendMessage();
        }
      });
    }
    const newBotBtn = el('bots-new-btn');
    if (newBotBtn) newBotBtn.addEventListener('click', openNewBotDialog);
    const runBtn = el('bots-run-once-btn');
    if (runBtn) runBtn.addEventListener('click', () => { void runOnce(); });
    const cancelBtn = el('bots-dialog-cancel');
    if (cancelBtn) cancelBtn.addEventListener('click', closeNewBotDialog);
    const scrim = el('bots-dialog-scrim');
    if (scrim) scrim.addEventListener('click', closeNewBotDialog);
    const form = el('bots-new-bot-form');
    if (form) form.addEventListener('submit', (ev) => { void submitNewBot(ev); });
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && state.dialogOpen) {
        ev.preventDefault();
        closeNewBotDialog();
      }
    });
  }

  // ------------------------------------------------------------------ public

  async function refreshAll() {
    if (!state.visible) return;
    state.loading = true;
    const epoch = state.epoch;
    const ok = await loadWorkspaces();
    if (epoch !== state.epoch) {
      state.loading = false;
      return;
    }
    state.loading = false;
    if (!ok) {
      renderAll();
      return;
    }
    renderAll();
    await refreshSupervisor();
  }

  const api = {
    render: function () {
      state.visible = true;
      const hadBot = Boolean(state.activeBotId);
      if (!hadBot) {
        state.mobilePanel = 'left';
        state.pendingAutoMain = true;
      } else if (isNarrow()) {
        state.mobilePanel = 'main';
        state.pendingAutoMain = false;
      } else if (!state.mobilePanel) {
        state.mobilePanel = 'main';
      }
      if (!state.initialized) {
        state.initialized = true;
        void refreshAll();
        return;
      }
      renderAll();
      void refreshAll();
    },
    onHide: function () {
      state.visible = false;
      stopPolling();
    },
    _state: state,
    _openTrace: openTrace,
    _selectBot: selectBot,
    _sendMessage: sendMessage,
  };

  window.AsterwyndBots = api;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bind);
  } else {
    bind();
  }
})();
