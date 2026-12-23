// web/static/chat.js
// Chat UI: message list, input box, WebSocket communication, multi-session tabs.

// --- Multi-session tab state (issue #117) ---
let tabs = new Map();          // tabId -> tab
let activeTabId = null;
let newTabSeq = 0;             // 新建会话临时 tabId 递增，避免固定 'new' 覆盖键

// 每个会话一个 Tab，独立持有 WebSocket、消息容器与运行状态。
function createTab(tabId, sessionId, workspace, mode) {
  const tab = {
    id: tabId,
    sessionId: sessionId || null,
    workspace: workspace || null,
    mode: mode || 'build',
    ws: null,
    currentAssistantMsg: null,
    debugEvents: [],
    debugIterBlocks: {},
    approvalCards: new Map(),
    questionCards: new Map(),
    pendingImages: [],
    // 已建行但还没等到结果的工具行（按到达顺序排队）。`tool_call`/`tool_result`
    // 事件不带调用 id，配对只能靠顺序；归属到 tab 才不会跨会话串行。
    pendingToolRows: [],
    shouldReconnect: true,
    slashMatches: [],
    activeSlashIndex: 0,
    // 该 tab 输入框失焦后挂起的「延迟收起」定时器句柄。归属到 tab（而不是全局）
    // 才能保证回调只影响它自己的建议列表 —— issue #191 的根因就是这个动作没有归属。
    blurHideTimer: null,
    inFlight: false,
    uploadWaiters: new Map(),
    pane: null,
    messagesEl: null,
    inputEl: null,
    previewsEl: null,
    slashSuggestionsEl: null,
    sendBtn: null,
    uploadBtn: null,
    imageFileInput: null,
  };
  tabs.set(tabId, tab);
  return tab;
}

function getActiveTab() {
  return activeTabId ? tabs.get(activeTabId) : null;
}

// 全局状态变量作为「当前 active tab 上下文」的代理：渲染/事件函数读写的就是
// 当前 tab 的状态，切换 tab 时 bindActiveTab 重新指向。
let ws = null;
let sessionId = null;
let currentMode = 'build';
let currentAssistantMsg = null;
let debugEvents = [];
let activeView = 'hub';
let slashCommands = [];
let slashMatches = [];
let activeSlashIndex = 0;
let shouldReconnect = true;
let approvalCards = new Map();
let questionCards = new Map();
let pendingImages = [];
let pendingToolRows = [];
let sendInFlight = false;
let wsUploadWaiters = new Map();
let iterBlocks = {};  // debug 迭代块索引（per-tab，见 debug.js）
// per-tab DOM（在 tab pane 内动态创建；bindActiveTab 时指向 active tab）
let messagesEl = null;
let userInput = null;
let slashSuggestionsEl = null;
let sendBtn = null;
let imagePreviewsEl = null;
let imageFileInput = null;
let uploadBtn = null;
// 全局 chrome（header/面板，保持单例）
const statusEl = document.getElementById('status');
const sessionIdEl = document.getElementById('session-id');
const runIdEl = document.getElementById('run-id');
const modeValueEl = document.getElementById('mode-value');
const modeSelectEl = document.getElementById('mode-select');
const modeApplyBtn = document.getElementById('mode-apply');
const debugTabBtn = document.getElementById('debug-tab');
const chatTabBtn = document.getElementById('chat-tab');
const hubTabBtn = document.getElementById('hub-tab');
const planDocumentPanel = document.getElementById('plan-document-panel');
const planDocumentTitleEl = document.getElementById('plan-document-title');
const planDocumentBodyEl = document.getElementById('plan-document-body');
const planDocumentToggle = document.getElementById('plan-document-toggle');
const planningPanel = document.getElementById('planning-panel');
const planningItemsEl = document.getElementById('planning-items');
const planningToggle = document.getElementById('planning-toggle');
const planningTitle = document.getElementById('planning-title');
const planningCount = document.getElementById('planning-count');
const chatPanesEl = document.getElementById('chat-panes');
const sessionTabsEl = document.getElementById('session-tabs');
const hubViewEl = document.getElementById('hub-view');
const chatViewEl = document.getElementById('chat-view');
const hubWorkspaceSelect = document.getElementById('hub-workspace-select');
const hubWorkspaceAdd = document.getElementById('hub-workspace-add');
const hubWorkspaceForm = document.getElementById('hub-workspace-form');
const hubWorkspaceInput = document.getElementById('hub-workspace-input');
const hubWorkspaceCancel = document.getElementById('hub-workspace-cancel');
const hubWorkspaceError = document.getElementById('hub-workspace-error');
const hubNewMode = document.getElementById('hub-new-mode');
const hubNewWorkspace = document.getElementById('hub-new-workspace');
const hubNewBtn = document.getElementById('hub-new-btn');
const hubSessionList = document.getElementById('hub-session-list');
const hubListCount = document.getElementById('hub-list-count');

const MAX_IMAGE_FILE_BYTES = 20 * 1024 * 1024;
const MAX_CHAT_PAYLOAD_CHARS = 12 * 1024 * 1024;
const WS_UPLOAD_CHUNK_CHARS = 256 * 1024;
const HTTP_UPLOAD_TIMEOUT_MS = 30000;
const WS_UPLOAD_EVENT_TIMEOUT_MS = 45000;
const IMAGE_NORMALIZE_THRESHOLD_BYTES = 2 * 1024 * 1024;
const MAX_NORMALIZED_IMAGE_SIDE = 1600;
const JPEG_QUALITY = 0.82;
const SUPPORTED_IMAGE_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);
const HEIC_IMAGE_TYPES = new Set(['image/heic', 'image/heif']);

// --- Tab lifecycle ---
function buildTabPane(tab) {
  const pane = document.createElement('div');
  pane.className = 'tab-pane';
  pane.dataset.tabId = tab.id;
  pane.innerHTML = `
    <div class="tab-messages"></div>
    <div class="input-area">
      <div class="input-shell">
        <div class="slash-suggestions" role="listbox" aria-label="Slash commands" hidden></div>
        <div class="image-previews" hidden></div>
        <div class="input-row">
          <textarea class="user-input" placeholder="输入消息..." rows="2" autocomplete="off"></textarea>
          <input type="file" class="image-file-input" accept="image/*" multiple hidden>
          <button type="button" class="upload-btn" title="上传图片">+</button>
          <button type="button" class="send-btn">发送</button>
        </div>
      </div>
    </div>`;
  tab.pane = pane;
  tab.messagesEl = pane.querySelector('.tab-messages');
  tab.inputEl = pane.querySelector('.user-input');
  tab.slashSuggestionsEl = pane.querySelector('.slash-suggestions');
  tab.previewsEl = pane.querySelector('.image-previews');
  tab.imageFileInput = pane.querySelector('.image-file-input');
  tab.uploadBtn = pane.querySelector('.upload-btn');
  tab.sendBtn = pane.querySelector('.send-btn');

  // 输入区事件绑定（闭包捕获 tab）：先切到该 tab 再执行，保证全局代理指向它。
  tab.sendBtn.addEventListener('click', () => { switchTab(tab.id); sendMessage(); });
  tab.uploadBtn.addEventListener('click', () => { switchTab(tab.id); tab.imageFileInput.click(); });
  tab.imageFileInput.addEventListener('change', () => {
    switchTab(tab.id);
    const files = tab.imageFileInput.files;
    if (!files || files.length === 0) return;
    for (const file of files) addImageFromFile(file);
    tab.imageFileInput.value = '';
  });
  tab.inputEl.addEventListener('input', () => { switchTab(tab.id); updateSlashSuggestions(); });
  // 延迟收起（100ms 宽限窗，保留既有语义：失焦后极短时间内点回输入框不算数）。
  // 关键：收起动作必须**归属到本 tab**。hideSlashSuggestions 走的是「当前 active
  // tab」的全局代理，而无归属的回调会在触发时刻读到别的 tab —— 于是 A tab 的失焦
  // 会收掉 B tab 的建议（issue #191 的跨 tab 泄漏）。两道守卫：
  //   1. 失焦的不是当前 tab → 不归我管（异步回调期间 active 可能已经变了）；
  //   2. 焦点已经回到本 tab 的输入框 → 收起与用户当前状态矛盾。
  tab.inputEl.addEventListener('blur', () => {
    if (tab.blurHideTimer) clearTimeout(tab.blurHideTimer);
    tab.blurHideTimer = setTimeout(() => {
      tab.blurHideTimer = null;
      if (getActiveTab() !== tab) return;
      if (document.activeElement === tab.inputEl) return;
      hideSlashSuggestions();
    }, 100);
  });
  tab.inputEl.addEventListener('keydown', (e) => {
    switchTab(tab.id);
    const suggestions = tab.slashSuggestionsEl;
    if (suggestions && !suggestions.hidden) {
      if (e.key === 'ArrowDown') { e.preventDefault(); moveSlashSelection(1); return; }
      if (e.key === 'ArrowUp') { e.preventDefault(); moveSlashSelection(-1); return; }
      if (e.key === 'Tab' || e.key === 'Enter') {
        e.preventDefault();
        // 列表可见时 Enter 的含义，按「应用建议项会不会改变输入」分两种：
        //   - 会改变（如 /mode → '/mode '，带 argument_hint 的补全）：沿用自动补全的
        //     既有语义，接受补全。用户再按一次 Enter 即发送。
        //   - 不会改变（如 /status → '/status'，insert_text 与输入完全相同）：应用它
        //     是**空操作**，只会顺手吞掉这次发送。此时 Enter 的意图只能是发送。
        // 为什么需要后一条：列表可见本身不表示用户想选它 —— 切换标签页的收敛也会让
        // 列表重新可见（见 switchTab 的收敛分支），而用户此前可能已按 Escape 收起过它。
        const picked = slashMatches[activeSlashIndex];
        const insertText = picked ? (picked.insert_text || picked.command) : null;
        if (e.key === 'Enter' && !e.shiftKey
            && (insertText === null || userInput.value === insertText)) {
          sendMessage();
          return;
        }
        applySlashSuggestion(activeSlashIndex);
        return;
      }
      if (e.key === 'Escape') { e.preventDefault(); hideSlashSuggestions(); return; }
    }
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
  });
  chatPanesEl.appendChild(pane);
  return tab;
}

function bindActiveTab(tab) {
  if (!tab) return;
  activeTabId = tab.id;
  ws = tab.ws;
  sessionId = tab.sessionId;
  currentMode = tab.mode;
  currentAssistantMsg = tab.currentAssistantMsg;
  debugEvents = tab.debugEvents;
  approvalCards = tab.approvalCards;
  questionCards = tab.questionCards;
  pendingImages = tab.pendingImages;
  pendingToolRows = tab.pendingToolRows;
  shouldReconnect = tab.shouldReconnect;
  slashMatches = tab.slashMatches;
  activeSlashIndex = tab.activeSlashIndex;
  sendInFlight = tab.inFlight;
  wsUploadWaiters = tab.uploadWaiters;
  iterBlocks = tab.debugIterBlocks;
  messagesEl = tab.messagesEl;
  userInput = tab.inputEl;
  slashSuggestionsEl = tab.slashSuggestionsEl;
  sendBtn = tab.sendBtn;
  imagePreviewsEl = tab.previewsEl;
  imageFileInput = tab.imageFileInput;
  uploadBtn = tab.uploadBtn;
  // header chrome
  sessionIdEl.textContent = tab.sessionId || 'pending';
  modeValueEl.textContent = tab.mode;
  modeSelectEl.value = tab.mode;
  runIdEl.textContent = 'none';
  statusEl.textContent = tab.ws && tab.ws.readyState === WebSocket.OPEN ? 'connected' : (tab.shouldReconnect ? 'disconnected' : 'ended');
  syncMode(tab.mode);
  renderSessionTabs();
}

function syncActiveTab() {
  const tab = getActiveTab();
  if (!tab) return;
  tab.ws = ws;
  tab.sessionId = sessionId;
  tab.mode = currentMode;
  tab.currentAssistantMsg = currentAssistantMsg;
  tab.debugEvents = debugEvents;
  tab.approvalCards = approvalCards;
  tab.questionCards = questionCards;
  tab.pendingImages = pendingImages;
  tab.pendingToolRows = pendingToolRows;
  tab.shouldReconnect = shouldReconnect;
  tab.slashMatches = slashMatches;
  tab.activeSlashIndex = activeSlashIndex;
  tab.inFlight = sendInFlight;
  tab.uploadWaiters = wsUploadWaiters;
  tab.debugIterBlocks = iterBlocks;
}

function renderSessionTabs() {
  if (!sessionTabsEl) return;
  sessionTabsEl.textContent = '';
  for (const tab of tabs.values()) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'session-tab' + (tab.id === activeTabId ? ' active' : '');
    btn.dataset.tabId = tab.id;
    btn.textContent = tab.sessionId ? tab.sessionId.slice(0, 8) : 'new';
    btn.title = tab.sessionId || 'new session';
    btn.addEventListener('click', () => switchTab(tab.id));
    const close = document.createElement('span');
    close.className = 'session-tab-close';
    close.textContent = '×';
    close.addEventListener('click', (e) => {
      e.stopPropagation();
      closeTab(tab.id);
    });
    btn.appendChild(close);
    sessionTabsEl.appendChild(btn);
  }
  sessionTabsEl.hidden = tabs.size === 0;
}

// 顶层视图切换的唯一入口（Sessions / Chat / Workflow / Debug）。
function showView(viewName) {
  activeView = viewName;
  document.querySelectorAll('.tab[data-tab]').forEach(
    t => t.classList.toggle('active', t.dataset.tab === viewName));
  hubViewEl.classList.toggle('active', viewName === 'hub');
  chatViewEl.classList.toggle('active', viewName === 'chat');
  const groupViewEl = document.getElementById('group-view');
  if (groupViewEl) groupViewEl.classList.toggle('active', viewName === 'group');
  if (viewName === 'group' && window.AsterwyndGroup) {
    window.AsterwyndGroup.render();
  }
  const appEl = document.getElementById('app');
  if (appEl) appEl.classList.toggle('bots-active', viewName === 'bots');
  const botsViewEl = document.getElementById('bots-view');
  if (botsViewEl) botsViewEl.classList.toggle('active', viewName === 'bots');
  if (modeSelectEl && modeApplyBtn) {
    const botsMode = viewName === 'bots';
    modeSelectEl.disabled = botsMode;
    modeApplyBtn.disabled = botsMode;
    const modeTitle = botsMode
      ? 'mode 仅作用于 Chat 会话；Bots 使用 Supervisor 配置模式'
      : '';
    modeSelectEl.title = modeTitle;
    modeApplyBtn.title = modeTitle;
  }
  if (viewName === 'bots' && window.AsterwyndBots) {
    window.AsterwyndBots.render();
  } else if (viewName !== 'bots' && window.AsterwyndBots && window.AsterwyndBots.onHide) {
    window.AsterwyndBots.onHide();
  }
  const workflowViewEl = document.getElementById('workflow-view');
  if (workflowViewEl) workflowViewEl.classList.toggle('active', viewName === 'workflow');
  const delibViewEl = document.getElementById('deliberation-view');
  if (delibViewEl) delibViewEl.classList.toggle('active', viewName === 'deliberation');
  if (viewName === 'deliberation' && window.AsterwyndDeliberation) {
    window.AsterwyndDeliberation.render();
  } else if (viewName !== 'deliberation' && window.AsterwyndDeliberation && window.AsterwyndDeliberation.onHide) {
    window.AsterwyndDeliberation.onHide();
  }
  document.getElementById('debug-view').classList.toggle('active', viewName === 'debug');
  if (window.AsterwyndWorkflow) {
    // G4/G8：本地计时器只在 Workflow 视图可见时跑——图不可见时每秒重绘纯属浪费，
    // 回来时 ``renderPanel`` 会立刻刷一次，不会看到过期数字。
    if (viewName === 'workflow') {
      window.AsterwyndWorkflow.renderPanel(getActiveTab());
      window.AsterwyndWorkflow.startTicker();
    } else {
      window.AsterwyndWorkflow.stopTicker();
    }
  }
  if (viewName === 'debug' && typeof renderTimeline === 'function') renderTimeline();
}

/** workflow_started 到达时的自动跳转（spec Scenario「启动自动显示图」）。 */
function switchToWorkflowView() {
  const workflowViewEl = document.getElementById('workflow-view');
  if (!workflowViewEl) return;
  showView('workflow');
}

function switchTab(tabId) {
  const tab = tabs.get(tabId);
  if (!tab) return;
  // 「是不是真的从别的 tab 切过来」。收敛只对真正的切换生效：inputEl 的
  // keydown/input 处理器也会调 switchTab(tab.id)（已是当前 tab），那种调用
  // 不是切换，不能借机把建议列表重新展开 —— 否则 Escape 收起后按 Enter 会被
  // 重新展开的列表劫持成「应用建议项」，消息永远发不出去（issue #191）。
  const wasActive = activeTabId === tabId;
  syncActiveTab();
  for (const t of tabs.values()) {
    if (t.pane) t.pane.classList.toggle('active', t.id === tabId);
  }
  bindActiveTab(tab);
  if (!wasActive) {
    // 切回本 tab：取消切走时挂起的收起动作（否则「切走又立刻切回」会被自己的
    // 定时器收掉），并让可见性收敛到「由本 tab 输入内容决定」的状态。
    if (tab.blurHideTimer) { clearTimeout(tab.blurHideTimer); tab.blurHideTimer = null; }
    if (slashSuggestionsEl.hidden) updateSlashSuggestions();
  }
  if (window.AsterwyndWorkflow) window.AsterwyndWorkflow.bindTab(tab);
  showView('chat');
}

function closeTab(tabId) {
  const tab = tabs.get(tabId);
  if (!tab) return;
  // 已关闭 tab 的挂起收起动作不应再触发（其 DOM 已移除）。blur 回调自身也有
  // active 归属守卫，这里显式清理是为了不留下无主的定时器。
  if (tab.blurHideTimer) { clearTimeout(tab.blurHideTimer); tab.blurHideTimer = null; }
  if (tab.ws) {
    tab.shouldReconnect = false;
    try { tab.ws.close(); } catch (e) { /* ignore */ }
  }
  if (tab.pane) tab.pane.remove();
  tabs.delete(tabId);
  if (activeTabId === tabId) {
    const next = Array.from(tabs.keys())[0];
    if (next) switchTab(next);
    else {
      activeTabId = null;
      // 显式重绘会话 chip。旧实现靠 `ws.close()` → `onclose` → `bindActiveTab` 的
      // **副作用**刷新标签栏；那条路径本身就是缺陷（把全局状态指向已关闭 tab），
      // 加上 `tabs.has` 守卫后必须在这里显式补上，否则关掉最后一个 tab 后
      // 会话 chip 会残留在标签栏里。
      renderSessionTabs();
      showHub();
    }
  } else {
    renderSessionTabs();
  }
}

function showHub() {
  showView('hub');
  loadHub();
}

function openSessionTab(sessionId, workspace) {
  // 已打开的 tab 直接激活
  if (tabs.has(sessionId)) {
    switchTab(sessionId);
    return;
  }
  const tab = createTab(sessionId, sessionId, workspace, 'build');
  buildTabPane(tab);
  switchTab(sessionId);
  connectTab(tab, sessionId, workspace);
}

// --- Planning panel toggle ---
function setPlanningPanelCollapsed(collapsed) {
  planningPanel.classList.toggle('collapsed', collapsed);
  planningToggle.classList.toggle('collapsed', collapsed);
  planningToggle.setAttribute('aria-expanded', String(!collapsed));
  planningToggle.setAttribute('aria-label', collapsed ? 'Expand panel' : 'Collapse panel');
  planningToggle.title = collapsed ? 'Expand' : 'Collapse';
}

planningToggle.addEventListener('click', () => {
  setPlanningPanelCollapsed(planningPanel.classList.toggle('collapsed'));
});

// Tap/click a truncated progress item to expand it (touch devices have no hover tooltip).
planningItemsEl.addEventListener('click', (e) => {
  const content = e.target.closest('.planning-content');
  if (!content) return;
  content.classList.toggle('expanded');
});

// --- Plan document panel toggle ---
function setPlanDocumentCollapsed(collapsed) {
  planDocumentPanel.classList.toggle('collapsed', collapsed);
  planDocumentToggle.classList.toggle('collapsed', collapsed);
  planDocumentToggle.setAttribute('aria-expanded', String(!collapsed));
  planDocumentToggle.setAttribute('aria-label', collapsed ? 'Expand panel' : 'Collapse panel');
  planDocumentToggle.title = collapsed ? 'Expand' : 'Collapse';
}

planDocumentToggle.addEventListener('click', () => {
  setPlanDocumentCollapsed(planDocumentPanel.classList.toggle('collapsed'));
});

// --- Tab switching ---
// 顶层视图切换统一走 ``showView``（在 ``init()`` 里绑定，见文件末尾）——这里不再
// 另挂一份监听，避免两套逻辑各自维护 active 状态。



// --- WebSocket ---
async function connectTab(tab, targetSessionId, workspace) {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const params = new URLSearchParams();
  if (workspace) params.set('workspace', workspace);
  // 新建会话时把用户选择的 mode 传给服务端；恢复已有会话不传（用快照 mode）。
  if (targetSessionId === 'new' && tab.mode) params.set('mode', tab.mode);
  const qs = params.toString();
  const wsUrl = `${protocol}//${location.host}/ws/${targetSessionId || 'new'}${qs ? '?' + qs : ''}`;

  return new Promise((resolve, reject) => {
    const socket = new WebSocket(wsUrl);
    tab.ws = socket;
    socket.onopen = () => {
      bindActiveTab(tab);
      statusEl.textContent = 'connected';
      resolve();
    };
    socket.onmessage = (e) => {
      const event = JSON.parse(e.data);
      handleTabEvent(tab, event);
    };
    socket.onclose = (event) => {
      // 已关闭的 tab 不能再被绑成 active，也**不能再往全局 chrome 写**：那会把状态灯
      // 改成这条死连接的状态、把错误消息写进活跃 tab 的消息区、动活跃 tab 的上传
      // waiter（既有缺陷，本 change 起把整段连接结果处理都纳入守卫）。
      if (!tabs.has(tab.id)) {
        rejectWsUploadWaiters(new Error('connection closed during image upload'));
        return;
      }
      bindActiveTab(tab);
      if (event.code === 1009) {
        addMessage('error', 'Image message too large. Try a smaller image.');
        tab.sendBtn.disabled = false;
        tab.inFlight = false;
      } else if (tab.inFlight) {
        addMessage('error', 'Connection closed before the message was sent. Reconnect and try again.');
        tab.sendBtn.disabled = false;
        tab.inFlight = false;
      }
      rejectWsUploadWaiters(new Error('connection closed during image upload'));
      statusEl.textContent = tab.shouldReconnect ? 'disconnected' : 'ended';
      if (tab.shouldReconnect) {
        setTimeout(() => connectTab(tab, tab.sessionId, tab.workspace), 2000);
      }
    };
    socket.onerror = () => {
      if (!tabs.has(tab.id)) return;
      bindActiveTab(tab);
      statusEl.textContent = 'error';
      reject(new Error('WebSocket error'));
    };
  });
}

// 事件路由到指定 tab：bind 该 tab 后执行原 handleEvent，再写回并恢复原 active。
function handleTabEvent(tab, event) {
  const prevTab = getActiveTab();
  bindActiveTab(tab);
  handleEvent(event);
  syncActiveTab();
  const sid = event && (event.session_id || (event.data && event.data.session_id));
  if (sid && tab.id !== sid) {
    const oldId = tab.id;
    tabs.delete(oldId);
    tab.id = sid;
    tab.sessionId = sid;
    tabs.set(sid, tab);
    // 新建会话 rekey（'new' → 真实 sid）后同步 activeTabId，避免指向已删除键
    if (activeTabId === oldId) activeTabId = sid;
    // 同步 pane 的 data-tab-id，paste/drag-drop 事件委托按它反查 tab（design review I7）
    if (tab.pane) tab.pane.dataset.tabId = sid;
    renderSessionTabs();
  }
  if (prevTab && prevTab !== tab && tabs.has(prevTab.id)) bindActiveTab(prevTab);
}

function handleEvent(event) {
  switch (event.type) {
    case 'session_created':
      sessionId = event.session_id;
      sessionIdEl.textContent = sessionId;
      runIdEl.textContent = 'none';
      syncMode(event.mode || currentMode);
      rememberSessionId(sessionId);
      break;

    case 'session_resumed':
      sessionId = event.session_id;
      sessionIdEl.textContent = sessionId;
      runIdEl.textContent = 'none';
      syncMode(event.mode || currentMode);
      rememberSessionId(sessionId);
      break;

    case 'session_history':
      if (event.data && Array.isArray(event.data.messages)) {
        renderHistory(event.data.messages);
        // 重连整体重绘后必须重置流式游标（change web-reconnect-pending-interaction
        // D5/M12）：renderHistory 清空了消息区但 currentAssistantMsg 仍指向已脱离
        // 文档的僵尸节点，随后的 assistant_delta 会写进去、用户完全看不到增量。
        currentAssistantMsg = null;
      }
      break;

    case 'run_started':
      if (event.data && event.data.session_id) {
        sessionId = event.data.session_id;
        sessionIdEl.textContent = sessionId;
      }
      if (event.data && event.data.run_id) {
        runIdEl.textContent = event.data.run_id;
      }
      if (event.data && event.data.mode) {
        syncMode(event.data.mode);
      }
      break;

    case 'mode_changed':
      if (event.data && event.data.new_mode) {
        syncMode(event.data.new_mode);
      }
      break;

    case 'command_result': {
      const data = event.data || {};
      const metadata = data.metadata || {};
      if (metadata.command === 'clear') {
        messagesEl.textContent = '';
        // 与 renderHistory 同源：清空 DOM 就必须清卡片注册表，否则留下指向已移除
        // DOM 的僵尸条目，后续同 id 事件会以为自己「已有卡片」而跳过渲染（D5/M6）。
        approvalCards.clear();
        questionCards.clear();
        // 待配对的工具行同理：DOM 已清空，留着只会把后续 tool_result 写进僵尸行。
        pendingToolRows = [];
        currentAssistantMsg = null;
      }
      if (metadata.transition && metadata.transition.new_mode) {
        syncMode(metadata.transition.new_mode);
      }
      if (data.message) {
        addMessage('system', data.message);
      }
      if (data.continue_session === false) {
        shouldReconnect = false;
        userInput.disabled = true;
        sendBtn.disabled = true;
      }
      break;
    }

    case 'llm_response': {
      const data = event.data;
      if (data.streamed) {
        break;
      }
      if (data.content) {
        if (!currentAssistantMsg) {
          currentAssistantMsg = addMessage('assistant', '');
        }
        appendAssistantContent(currentAssistantMsg, data.content);
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
      break;
    }

    case 'assistant_delta': {
      const data = event.data || {};
      if (data.delta) {
        if (!currentAssistantMsg) {
          currentAssistantMsg = addMessage('assistant', '');
        }
        appendAssistantContent(currentAssistantMsg, data.delta);
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
      break;
    }

    case 'reasoning_delta': {
      // 思维链增量：写进折叠区，绝不进 markdown 正文（issue #256 D5）。
      const data = event.data || {};
      if (data.delta) {
        if (!currentAssistantMsg) {
          currentAssistantMsg = addMessage('assistant', '');
        }
        const messageEl = currentAssistantMsg.closest('.message');
        if (messageEl) {
          renderReasoning(messageEl, data.delta);
        }
        messagesEl.scrollTop = messagesEl.scrollHeight;
      }
      break;
    }

    case 'reasoning_disabled': {
      // 上游拒绝了 thinking 回传、本会话已降级（issue #256 D7/Q8：状态须 UI 可见）。
      const data = event.data || {};
      addMessage('system', '本会话已停止回传思维链（上游拒绝了 reasoning 内容）。');
      messagesEl.scrollTop = messagesEl.scrollHeight;
      break;
    }

    case 'tool_call':
      currentAssistantMsg = null;
      addToolCallBlock(event.data.name, event.data.arguments);
      break;

    case 'tool_result':
      addToolResultMessage(event.data);
      break;

    case 'approval_request':
      currentAssistantMsg = null;
      renderApprovalRequest(event.data || {});
      break;

    case 'approval_response':
      renderApprovalResponse(event.data || {});
      break;

    case 'user_question':
      currentAssistantMsg = null;
      renderQuestionCard(event.data || {});
      break;

    case 'user_answer':
      renderQuestionResponse(event.data || {});
      break;

    case 'done':
      currentAssistantMsg = null;
      // run 结束 → 未配对的工具行不可能再等到结果了。留着会让它们永远停在
      // 「运行中」，并可能被下一轮的 tool_result 错误认领（grill Q4/R-E）。
      settleOrphanToolRows();
      if (event.data && event.data.stop_reason === 'max_iterations' && !event.data.content) {
        addMessage('error', 'Run stopped before producing a final response.');
      }
      break;

    case 'error': {
      const data = event.data || {};
      if (isNonTerminalChatError(data)) {
        addMessage('error', readableErrorMessage(data));
        break;
      }
      currentAssistantMsg = null;
      settleOrphanToolRows();
      addMessage('error', readableErrorMessage(event.data));
      break;
    }

    case 'debug':
      debugEvents.push(event);
      renderDebug();
      break;

    case 'planning_state_updated':
      renderPlanningState(event.data);
      if (typeof renderPlanningDebug === 'function') {
        renderPlanningDebug(event.data);
      }
      break;

    case 'plan_document_updated':
    case 'plan_document_submitted':
      renderPlanDocument(event.data);
      break;

    case 'todo_updated':
      renderTodoState(event.data);
      break;

    case 'workflow_started':
    case 'workflow_snapshot': {
      // 多图 tab（Q2）：状态挂在**事件所属 tab** 上，按 workflow_id 路由进
      // ``workflow_id → 图状态`` 的 map（AsterwyndWorkflow 内部维护）。
      // ``handleTabEvent`` 已经 bind 过事件所属 tab，所以这里取的就是 owner。
      const wfGraph = window.AsterwyndWorkflow;
      const owner = getActiveTab();
      if (wfGraph && owner) {
        if (!owner.onWorkflowStarted) {
          owner.onWorkflowStarted = () => switchToWorkflowView();
        }
        wfGraph.handleWorkflowEvent(owner, event);
      }
      break;
    }

    case 'pong':
      break;

    case 'image_upload_started':
    case 'image_upload_chunk_ack':
    case 'image_upload_complete':
    case 'image_upload_error':
      handleWsUploadEvent(event);
      break;
  }
}

// 服务端错误 → 用户可读文案（Q4）。断连后 run 仍在后台执行，重连再发消息会被
// run_lock 拒绝；原始英文 "another run is already in progress" 对用户没有意义。
// 服务端带 ``code`` 字段时按 code 映射，未知 code 回退到原始 message。
const ERROR_MESSAGES = {
  run_in_progress: '上一条消息仍在执行中，请稍候再发送。',
  queue_full: '待处理消息队列已满，请等当前任务结束后再试。',
};

// Non-terminal errors (follow-up queue full / busy-run rejection) must not be
// treated as the end of the active run: they only show a readable error and
// keep streaming / tool-row / send-button state untouched (change
// supervisor-s0-seams).
function isQueueFullError(data) {
  return Boolean(data && data.code === 'queue_full');
}

function isNonTerminalChatError(data) {
  return isQueueFullError(data) || Boolean(data && data.code === 'run_in_progress');
}

function readableErrorMessage(data) {
  const payload = data || {};
  if (payload.code && ERROR_MESSAGES[payload.code]) {
    return ERROR_MESSAGES[payload.code];
  }
  const message = payload.message ? payload.message : 'Run failed.';
  // Provider HTTP body（issue #304）：有界纯文本，追加在基础文案后。
  return payload.detail ? `${message}\n${payload.detail}` : message;
}

function syncMode(mode) {
  currentMode = mode || currentMode;
  modeValueEl.textContent = currentMode;
  modeSelectEl.value = currentMode;
  planningItemsEl.textContent = '';
  planningPanel.hidden = true;
  planningCount.hidden = true;
  planningTitle.textContent = currentMode === 'plan' ? 'Plan' : 'Progress';
}

// 记忆最近使用的 session id 与 workspace，刷新/重开页面后优先回到原 session。
function rememberSessionId(sessionId) {
  if (!sessionId) return;
  localStorage.setItem('asterwynd.session_id', sessionId);
  const tab = getActiveTab();
  if (tab && tab.workspace) {
    localStorage.setItem('asterwynd.session_workspace', tab.workspace);
  }
}

function renderHistory(messages) {
  messagesEl.textContent = '';
  // 卡片 DOM 被清空 → 注册表必须同步清（D5/M6）。否则重连后补发的卡片事件会命中
  // 僵尸条目、静默跳过渲染，用户再也看不到那张卡。
  approvalCards.clear();
  questionCards.clear();
  // 消息区整体重绘 → 未配对的工具行也随之失效。不清会让随后的 tool_result 写进
  // 已脱离文档的僵尸行（与 currentAssistantMsg 僵尸游标同源的问题）。
  pendingToolRows = [];
  // assistant 消息带的 tool_calls 是历史里**唯一**的工具名来源：`role:"tool"` 的消息
  // 只有 `tool_call_id`（`Message` 没有工具名字段）。按 id 建索引，让重连后的工具行
  // 显示真名与真参数，而不是一长串无法分辨的「工具结果」。
  const toolCallsById = new Map();
  for (const message of messages) {
    if (!message || !Array.isArray(message.tool_calls)) continue;
    message.tool_calls.forEach((call) => {
      if (call && call.id) toolCallsById.set(call.id, call);
    });
  }
  for (const message of messages) {
    if (!message) continue;
    if (message.role === 'tool') {
      // 旧实现把非 assistant 一律折成 user 泡泡，重连后整段工具输出会铺满对话流
      // ——本 change 的 G3。
      if (!message.content) continue;
      appendHistoryToolResult(message.content, toolCallsById.get(message.tool_call_id));
      continue;
    }
    // 只含 reasoning、无 content 的 assistant 消息也要渲染（否则重连后折叠区消失）。
    if (!message.content && !message.reasoning) continue;
    const role = message.role === 'assistant' ? 'assistant' : 'user';
    addMessage(role, message.content, message.reasoning);
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

// --- Transcript tool rows (change harness-style-web-transcript) ---
// 工具执行在对话流里**只占一行**：`▸ Bash · uv run pytest -q · 1.2k 字符`。参数与
// 结果全文只在展开时才可见。渲染口径集中在 ``AsterwyndToolRows``，工作流抽屉的
// 「对话」tab 复用同一套，避免两处口径漂移。
function transcriptApi() {
  return window.AsterwyndToolRows;
}

/** 历史回放里的工具结果行。
 *
 * @param {string} content 结果文本。**可能是预览**——已被 spill 的历史结果在这里是
 *   `…[truncated; full result in result_ref: …]` 形态（判定与回取见 `updateToolRow`）。
 * @param {?object} call 由 `tool_call_id` 反查到的调用，形状为 `{id, name}`——历史投影
 *   刻意**不外发 `arguments`**（量级不可控，而历史补发在重连首屏关键路径上），所以参数
 *   摘要通常拿不到；拿不到时摘要降级为结果首行，标题降级为「工具结果」。
 */
function appendHistoryToolResult(content, call) {
  const api = transcriptApi();
  const text = content === null || content === undefined ? '' : String(content);
  const lineCount = text === '' ? 0 : text.split('\n').length;
  const name = call && call.name ? call.name : '';
  const argsSummary = call ? api.summarizeToolCall(name, call.arguments) : '';
  const row = api.createToolRow(document, {
    name: name,
    args: call ? call.arguments : null,
    title: name ? api.toolTitle(name) : '工具结果',
    // 标题已经给出工具名；有参数摘要就用它，没有就用结果首行（比留空有用）。
    summary: argsSummary || api.truncate(api.firstLine(text), api.SUMMARY_LIMIT),
  });
  api.updateToolRow(document, row, {
    name: name,
    result: text,
    display: { char_count: text.length, line_count: lineCount },
    // 历史投影里的工具结果**同样可能只是预览**：`extract_text(content)` 拿到的是
    // `…[truncated; full result in result_ref: …]` 形态的 spill 预览（`tool-result-lifecycle`
    // 落盘 + `tool_result_policy.make_preview`），此时这一行的 `result` 非空但**不是全文**，
    // 展开仍须按 id 回取——`tool_rows.js::updateToolRow` 用尾部标记判出 spill 并置
    // `previewOnly`，所以这里必须把 id 与 loader 一起传下去（否则 loader 是死接线）。
    toolCallId: call && call.id ? call.id : null,
    loadFullText: toolResultLoader(call && call.id ? call.id : null),
  });
  messagesEl.appendChild(row);
  return row;
}

/**
 * 取一条待配对的工具行。**按到达顺序 FIFO**：同一轮里多个调用的 `tool_call` 与
 * `tool_result` 成对相邻、按原顺序发射（``agent/loop.py`` 的 phase 3「original
 * order」），所以「最早未配对」才是正确的一侧——取最近会把第 1 个调用的结果贴到
 * 最后一个同名行上（同名多次调用的正常场景）。同名优先只是让「参数解析失败的调用
 * 提前发射」这一例外下的张冠李戴概率下降，取不到就返回 ``null``，由调用方新建一行
 * 兜底（保证事件永不丢失）。
 */
function takePendingToolRow(name) {
  if (pendingToolRows.length === 0) return null;
  let index = -1;
  if (name) {
    index = pendingToolRows.findIndex((entry) => entry.name === name);
  }
  if (index === -1) index = 0;
  return pendingToolRows.splice(index, 1)[0].row;
}

/**
 * run 结束时收尾：未等到结果的工具行标成失败并把队列清空。保持「运行中」是谎报
 * （run 已经结束了），而清空是对下一轮的保护——否则下一轮同名调用的结果会被这条
 * 僵尸行认领。
 *
 * 清空用 ``length = 0`` 而不是重新赋值：``pendingToolRows`` 是 per-tab 数组，
 * ``bindActiveTab``/``syncActiveTab`` 靠**同一个数组引用**在 tab 与全局代理之间同步；
 * 换一个新数组会让两者在下次同步前指向不同对象。
 */
function settleOrphanToolRows() {
  if (!pendingToolRows || pendingToolRows.length === 0) return;
  pendingToolRows.forEach((entry) => {
    entry.row.dataset.state = 'error';
    const meta = entry.row.__metaEl;
    if (meta) meta.textContent = '未返回结果';
  });
  pendingToolRows.length = 0;
}

/** 只有结果、没有配对调用时的兜底行（重连补发、参数解析失败路径）。 */
function newToolRowFromResult(payload) {
  const api = transcriptApi();
  const name = payload.name || '';
  const display = payload.display || {};
  // 结果先到（没有前置 `tool_call`）时的兜底行：正文可能没随事件下发（D12），
  // 此时摘要取 preview —— 它是最接近「结果首行」的可用文本。
  const result = payload.result || display.preview || '';
  return api.createToolRow(document, {
    name: name,
    title: api.toolTitle(name),
    summary: api.truncate(api.firstLine(result), api.SUMMARY_LIMIT),
    meta: api.formatCharMeta(display.char_count, display.line_count),
  });
}

// --- Reasoning (thinking) folding area, issue #256 ---
// 通用折叠区：默认关闭、单击展开、跨 provider 统一样式。思维链与正文分离，
// 绝不混进 markdown 正文。
function ensureReasoningArea(messageEl) {
  let area = messageEl.querySelector('.message-reasoning');
  if (area) return area;

  area = document.createElement('div');
  area.className = 'message-reasoning';
  area.dataset.reasoningSource = '';

  const reasonToggle = document.createElement('button');
  reasonToggle.type = 'button';
  reasonToggle.className = 'message-reasoning-toggle';
  reasonToggle.setAttribute('aria-expanded', 'false');
  reasonToggle.textContent = '思考过程';

  const content = document.createElement('div');
  content.className = 'message-reasoning-content';
  content.hidden = true;

  reasonToggle.addEventListener('click', () => {
    const expanded = reasonToggle.getAttribute('aria-expanded') === 'true';
    reasonToggle.setAttribute('aria-expanded', expanded ? 'false' : 'true');
    content.hidden = expanded;
  });

  area.appendChild(reasonToggle);
  area.appendChild(content);
  // 折叠区放在正文之前（思考发生在回答之前）。
  messageEl.insertBefore(area, messageEl.firstChild);
  return area;
}

function appendReasoningContent(area, delta) {
  const source = (area.dataset.reasoningSource || '') + (delta || '');
  area.dataset.reasoningSource = source;
  const content = area.querySelector('.message-reasoning-content');
  if (content) content.textContent = source;
}

function renderReasoning(messageEl, text) {
  if (!text) return;
  const area = ensureReasoningArea(messageEl);
  appendReasoningContent(area, text);
}

// --- Message rendering ---
// 保留 ``.message.{role}`` 语义类名与 DOM 骨架（正文 + 可选 reasoning 折叠区），只改
// 视觉：对话区不再是气泡流，而是**单列文档流**——assistant 正文是主角（无底色无边框），
// user 轮是整列宽的输入块（左强调条 + 角色微标签），system 是居中的细线提示。
// 不改骨架的理由：``currentAssistantMsg.closest('.message')``（reasoning 增量）与
// ``ensureReasoningArea`` 的 insertBefore 位置都挂在这个结构上，四个浏览器测试文件
// 也按这些类名选择器断言。
function addMessage(role, content, reasoning) {
  const el = document.createElement('div');
  el.className = `message ${role}`;
  el.dataset.role = role;
  if (role === 'user') {
    const label = document.createElement('div');
    label.className = 'message-role-label';
    label.textContent = '你';
    el.appendChild(label);
  }
  // 工具结果不走这里：它们由 addToolCallBlock / addToolResultMessage /
  // appendHistoryToolResult 渲染成折叠的 `.tool-row`。旧实现在这里给 `role === 'tool'`
  // 加一个 `tool result` 表头，已随本 change 删除（该分支在改造后不可达）。
  // 有 reasoning 时才渲染折叠区（无则不渲染，对无 reasoning 的 provider 零副作用）。
  if (role === 'assistant' && reasoning) {
    renderReasoning(el, reasoning);
  }
  const body = document.createElement('div');
  body.className = 'message-body';
  if (role === 'assistant') {
    body.classList.add('markdown-body');
    body.dataset.markdownSource = '';
    appendAssistantContent(body, content || '');
  } else {
    body.textContent = content;
  }
  el.appendChild(body);
  messagesEl.appendChild(el);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return body;
}

function addUserMessage(content, images) {
  const body = addMessage('user', content || '');
  if (images && images.length > 0) {
    appendMessageImages(body, images);
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function appendMessageImages(body, images) {
  const grid = document.createElement('div');
  grid.className = 'message-images';
  images.forEach((image) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'message-image-button';
    button.title = image.name || 'image';
    button.setAttribute('aria-label', `Open ${image.name || 'image'}`);

    const img = document.createElement('img');
    img.src = image.data_url;
    img.alt = image.name || 'uploaded image';
    button.appendChild(img);
    button.addEventListener('click', () => openImageLightbox(image.data_url, image.name || 'uploaded image'));
    grid.appendChild(button);
  });
  body.appendChild(grid);
}

function openImageLightbox(dataUrl, name) {
  let lightbox = document.getElementById('image-lightbox');
  if (!lightbox) {
    lightbox = document.createElement('div');
    lightbox.id = 'image-lightbox';
    lightbox.className = 'image-lightbox';
    lightbox.hidden = true;
    lightbox.setAttribute('role', 'dialog');
    lightbox.setAttribute('aria-modal', 'true');

    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'image-lightbox-close';
    close.textContent = '×';
    close.setAttribute('aria-label', 'Close image preview');

    const img = document.createElement('img');
    img.className = 'image-lightbox-img';

    lightbox.appendChild(close);
    lightbox.appendChild(img);
    document.body.appendChild(lightbox);

    close.addEventListener('click', closeImageLightbox);
    lightbox.addEventListener('click', (event) => {
      if (event.target === lightbox) {
        closeImageLightbox();
      }
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !lightbox.hidden) {
        closeImageLightbox();
      }
    });
  }

  const img = lightbox.querySelector('.image-lightbox-img');
  img.src = dataUrl;
  img.alt = name;
  lightbox.hidden = false;
}

function closeImageLightbox() {
  const lightbox = document.getElementById('image-lightbox');
  if (!lightbox) return;
  lightbox.hidden = true;
}

function appendAssistantContent(body, content) {
  const source = (body.dataset.markdownSource || '') + (content || '');
  body.dataset.markdownSource = source;
  if (window.AsterwyndMarkdown && typeof window.AsterwyndMarkdown.render === 'function') {
    body.innerHTML = window.AsterwyndMarkdown.render(source);
  } else {
    body.textContent = source;
  }
}

/**
 * 一次工具调用 = 对话流里的**一行**：`▸ Bash · uv run pytest -q · 运行中`。
 *
 * 参数全文写进 body（``hidden``），所以折叠态可见文本恒为一行高度；旧实现无条件把
 * ``JSON.stringify(args, null, 2)`` 作为 ``<pre>`` append 进对话流，长参数直接刷屏。
 */
function addToolCallBlock(name, args) {
  const api = transcriptApi();
  const row = api.createToolRow(document, {
    name: name,
    args: args,
    title: api.toolTitle(name),
    summary: api.summarizeToolCall(name, args),
    state: 'running',
    meta: '运行中',
  });
  messagesEl.appendChild(row);
  pendingToolRows.push({ name: name || '', row: row });
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return row;
}

/**
 * 把 ``tool_result`` 补进 ``tool_call`` 建出的那一行：原地补全而不是新增第二块。
 * 失败时折叠行显示结果首行 + 错误色，且**不自动展开**（失败是最吵的场景）。
 */
function addToolResultMessage(data) {
  const api = transcriptApi();
  const payload = data || {};
  const name = payload.name || '';
  const row = takePendingToolRow(name) || newToolRowFromResult(payload);
  api.updateToolRow(document, row, {
    name: name,
    // D12（`tool-result-lifecycle`）：事件默认**不带**完整正文，只有 display metadata
    // （`collapsed` 为真时 `preview` 是前 1200 字符）与 `tool_call_id`。这里的语义是
    // 「有正文就用正文，没有就给空串让 updateToolRow 落到 preview 上」。
    result: payload.result === null || payload.result === undefined ? '' : payload.result,
    display: payload.display,
    toolCallId: payload.tool_call_id || null,
    loadFullText: toolResultLoader(payload.tool_call_id),
  });
  if (row.parentNode !== messagesEl) {
    messagesEl.appendChild(row);
  }
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return row.querySelector('.tool-row-body');
}

/**
 * 展开某行时按 id 回取工具结果全文（`tool-result-lifecycle` D12 的服务端接口）。
 *
 * 返回 `null` 表示**取不到**（消息已被压缩驱逐 / ref 不可解析 / 网络失败）——调用方
 * 会在展开体里如实写「全文不可用」，绝不拿预览或空串冒充全文。
 *
 * sessionId 取当前 tab 的：历史补发的行也走同一入口，所以不缓存 sessionId。
 */
function toolResultLoader(toolCallId) {
  if (!toolCallId) return null;
  return async () => {
    const tab = activeTabId ? tabs.get(activeTabId) : null;
    const sessionId = tab ? tab.sessionId : null;
    if (!sessionId) return null;
    try {
      const resp = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`
        + `/tool-result/${encodeURIComponent(toolCallId)}`);
      if (!resp.ok) return null;
      const payload = await resp.json();
      return payload && payload.missing === false ? (payload.content || '') : null;
    } catch (err) {
      return null;
    }
  };
}

function renderApprovalRequest(data) {
  const approvalId = data.approval_id;
  if (!approvalId) return;
  // 幂等（D5）：同一 approval_id 重复到达（重连补发）复用已存在的卡片，不产生第二张。
  if (approvalCards.has(approvalId)) return;

  const el = document.createElement('div');
  el.className = 'approval-card';

  const header = document.createElement('div');
  header.className = 'approval-card-header';

  const title = document.createElement('span');
  title.textContent = `Approval required: ${data.tool_name || 'tool'}`;
  header.appendChild(title);

  const risk = document.createElement('span');
  risk.className = 'approval-risk';
  risk.textContent = data.risk || '';
  header.appendChild(risk);
  el.appendChild(header);

  const meta = document.createElement('div');
  meta.className = 'approval-meta';
  const capability = Array.isArray(data.capability) ? data.capability.join(', ') : '';
  meta.textContent = `mode=${data.mode || ''} capability=${capability} origin=${data.origin || ''}`;
  el.appendChild(meta);

  if (data.reason) {
    const reason = document.createElement('div');
    reason.className = 'approval-reason';
    reason.textContent = data.reason;
    el.appendChild(reason);
  }

  const pre = document.createElement('pre');
  pre.className = 'approval-args';
  pre.textContent = data.args_summary || JSON.stringify(data.redacted_args || {}, null, 2);
  el.appendChild(pre);

  const controls = document.createElement('div');
  controls.className = 'approval-controls';

  const approve = document.createElement('button');
  approve.type = 'button';
  approve.className = 'approval-approve';
  approve.textContent = 'Approve';
  approve.addEventListener('click', () => sendApprovalDecision(approvalId, 'approved'));

  const deny = document.createElement('button');
  deny.type = 'button';
  deny.className = 'approval-deny';
  deny.textContent = 'Deny';
  deny.addEventListener('click', () => sendApprovalDecision(approvalId, 'denied'));

  const status = document.createElement('span');
  status.className = 'approval-status';
  status.textContent = 'pending';

  controls.appendChild(approve);
  controls.appendChild(deny);
  controls.appendChild(status);
  el.appendChild(controls);

  messagesEl.appendChild(el);
  approvalCards.set(approvalId, { el, approve, deny, status, accepted: false, settled: false });
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function sendApprovalDecision(approvalId, decision) {
  const card = approvalCards.get(approvalId);
  // 先判连接、再改 UI（D5/M5）：原实现先把卡片置成 'sent' 再检查 ws，连接未就绪时
  // 静默 return，用户看到假的「已提交」且卡片再也点不动。现在未就绪 → 可见反馈 +
  // 卡片保持可提交，重连后可再点。
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    if (card) {
      card.status.textContent = '未连接，请等待重连后重试';
    }
    return false;
  }
  if (card) {
    card.approve.disabled = true;
    card.deny.disabled = true;
    card.status.textContent = 'sent';
  }
  ws.send(JSON.stringify({
    type: 'approval_response',
    approval_id: approvalId,
    decision,
  }));
  return true;
}

// 审批状态推进规则（终态单调，调研 finding 8）：
// - `received` 只是「你的提交被受理了」的中间回执（run 存活时真正的终态
//   `approved`/`denied` 稍后由 AgentLoop 发出），它把按钮锁住但**不**落定卡片；
// - `approved`/`denied`/`unavailable` 是终态，一旦到达就不再被后续事件改写。
// 拒绝从「已受理」倒回 `unavailable`：多连接下先答者胜，落败者的重复提交只会影响
// 他自己，若把那条 unavailable 写进胜出方的卡片，用户会看到「自己批准过的卡片被判
// 为不可用」，而工具其实已经执行了。
const APPROVAL_TERMINAL_STATUSES = new Set(['approved', 'denied', 'unavailable']);

function renderApprovalResponse(data) {
  const approvalId = data.approval_id;
  const card = approvalCards.get(approvalId);
  if (!card) return;
  const status = data.status || 'completed';
  const terminal = APPROVAL_TERMINAL_STATUSES.has(status);
  if (card.settled) return;
  if (card.accepted && !terminal) return;
  card.approve.disabled = true;
  card.deny.disabled = true;
  card.status.textContent = status;
  if (status === 'received') {
    card.accepted = true;
  } else if (terminal) {
    card.settled = true;
  }
}

function renderQuestionCard(data) {
  const questionId = data.question_id;
  if (!questionId) return;
  // 幂等（D5）：重连补发的同一 question_id 复用已存在的卡片。
  if (questionCards.has(questionId)) return;

  const el = document.createElement('div');
  el.className = 'question-card';

  const header = document.createElement('div');
  header.className = 'question-card-header';

  const icon = document.createElement('span');
  icon.className = 'question-icon';
  icon.textContent = '?';
  header.appendChild(icon);

  const title = document.createElement('span');
  title.textContent = data.title || 'Question';
  header.appendChild(title);
  el.appendChild(header);

  if (data.body) {
    const body = document.createElement('div');
    body.className = 'question-card-body';
    if (window.AsterwyndMarkdown && typeof window.AsterwyndMarkdown.render === 'function') {
      body.innerHTML = window.AsterwyndMarkdown.render(data.body);
    } else {
      body.textContent = data.body;
    }
    el.appendChild(body);
  }

  const controls = document.createElement('div');
  controls.className = 'question-controls';

  let inputEl;
  const options = Array.isArray(data.options) ? data.options : [];

  if (options.length > 0) {
    const optionsGroup = document.createElement('div');
    optionsGroup.className = 'question-options-group';
    options.forEach((opt, i) => {
      const label = document.createElement('label');
      label.className = 'question-option';
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = `question-${questionId}`;
      radio.value = opt;
      if (i === 0) radio.checked = true;
      label.appendChild(radio);
      label.appendChild(document.createTextNode(' ' + opt));
      optionsGroup.appendChild(label);
    });
    controls.appendChild(optionsGroup);
  } else {
    inputEl = document.createElement('input');
    inputEl.type = 'text';
    inputEl.className = 'question-text-input';
    inputEl.placeholder = 'Type your answer...';
    controls.appendChild(inputEl);
  }

  const submitBtn = document.createElement('button');
  submitBtn.type = 'button';
  submitBtn.className = 'question-submit';
  submitBtn.textContent = 'Submit';
  submitBtn.addEventListener('click', () => {
    let answer = '';
    if (options.length > 0) {
      const checked = controls.querySelector(`input[name="question-${questionId}"]:checked`);
      answer = checked ? checked.value : '';
    } else if (inputEl) {
      answer = inputEl.value.trim();
    }
    if (!answer) return;
    // 先判连接、再改 UI（D5/M5）：原实现先置 'Submitted' 再让 sendQuestionAnswer 在
    // ws 非 OPEN 时静默 return，用户看到假的「已提交」。
    if (sendQuestionAnswer(questionId, answer)) {
      submitBtn.disabled = true;
      submitBtn.textContent = 'Submitted';
    }
  });

  controls.appendChild(submitBtn);

  // 提交失败/连接未就绪时的可见反馈（D5）：默认隐藏，避免占位。
  const hint = document.createElement('span');
  hint.className = 'question-hint';
  hint.hidden = true;
  controls.appendChild(hint);

  el.appendChild(controls);

  messagesEl.appendChild(el);
  questionCards.set(questionId, { el, submitBtn, hint, settled: false });
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

function sendQuestionAnswer(questionId, answer) {
  const card = questionCards.get(questionId);
  // 先判连接、再改 UI（D5/M5）：未就绪 → 可见反馈 + 卡片保持可提交。
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    if (card && card.hint) {
      card.hint.textContent = '未连接，请等待重连后重试';
      card.hint.hidden = false;
    }
    return false;
  }
  if (card && card.hint) {
    // 连接已恢复：清掉上一次的「未连接」提示，否则成功提交的卡片旁边会同时挂着
    // 「Submitted」和一条过期的红色提示。
    card.hint.hidden = true;
    card.hint.textContent = '';
  }
  ws.send(JSON.stringify({
    type: 'user_answer',
    question_id: questionId,
    answer,
  }));
  return true;
}

function renderQuestionResponse(data) {
  const questionId = data.question_id;
  const card = questionCards.get(questionId);
  if (!card) return;
  // 同审批：终态单调，落败者的 unavailable 不改写已收到 received 的卡片。
  if (card.settled) return;
  card.submitBtn.disabled = true;
  card.submitBtn.textContent = data.status === 'received' ? 'Received' : 'Unavailable';
  card.settled = true;
}

function renderPlanningState(state) {
  const items = state && Array.isArray(state.items) ? state.items : [];
  planningItemsEl.textContent = '';

  if (items.length === 0) {
    planningPanel.hidden = true;
    return;
  }

  planningTitle.textContent = 'Plan';
  planningCount.textContent = items.length;
  planningPanel.hidden = false;

  const wasCollapsed = planningPanel.classList.contains('collapsed');
  const statusLabels = { pending: '○', in_progress: '▶', completed: '✓', failed: '✗', skipped: '⏭' };

  for (const item of items) {
    const row = document.createElement('li');
    row.className = `planning-item status-${item.status}`;

    const status = document.createElement('span');
    status.className = 'planning-status';
    status.textContent = statusLabels[item.status] || item.status;

    const content = document.createElement('span');
    content.className = 'planning-content';
    content.textContent = item.content || '';
    content.title = item.content || '';

    row.appendChild(status);
    row.appendChild(content);

    if (item.note) {
      const note = document.createElement('span');
      note.className = 'planning-note';
      note.textContent = item.note;
      row.appendChild(note);
    }

    planningItemsEl.appendChild(row);
  }

  // Restore collapsed state
  if (wasCollapsed) {
    setPlanningPanelCollapsed(true);
  }
}

function renderTodoState(state) {
  const items = state && Array.isArray(state.items) ? state.items : [];
  planningItemsEl.textContent = '';

  if (items.length === 0) {
    planningPanel.hidden = true;
    return;
  }

  planningTitle.textContent = 'Progress';
  planningCount.textContent = items.length;
  planningPanel.hidden = false;

  const wasCollapsed = planningPanel.classList.contains('collapsed');
  const statusLabels = { pending: '○', in_progress: '▶', completed: '✓' };
  for (const item of items) {
    const row = document.createElement('li');
    row.className = `planning-item status-${item.status}`;

    const status = document.createElement('span');
    status.className = 'planning-status';
    status.textContent = statusLabels[item.status] || item.status;

    const content = document.createElement('span');
    content.className = 'planning-content';
    content.textContent = item.content || '';
    content.title = item.content || '';

    row.appendChild(status);
    row.appendChild(content);

    if (item.note) {
      const note = document.createElement('span');
      note.className = 'planning-note';
      note.textContent = item.note;
      row.appendChild(note);
    }

    planningItemsEl.appendChild(row);
  }

  // Restore collapsed state
  if (wasCollapsed) {
    setPlanningPanelCollapsed(true);
  }
}

function renderPlanDocument(document) {
  const markdown = document && typeof document.markdown === 'string'
    ? document.markdown
    : '';
  const title = document && typeof document.title === 'string'
    ? document.title
    : '';

  if (!markdown) {
    planDocumentPanel.hidden = true;
    planDocumentTitleEl.textContent = '';
    planDocumentBodyEl.textContent = '';
    return;
  }

  const wasCollapsed = planDocumentPanel.classList.contains('collapsed');
  planDocumentPanel.hidden = false;
  const status = document && document.status === 'submitted' ? 'Submitted' : 'Draft';
  planDocumentTitleEl.textContent = title ? `${status}: ${title}` : status;
  planDocumentBodyEl.dataset.markdownSource = markdown;
  if (window.AsterwyndMarkdown && typeof window.AsterwyndMarkdown.render === 'function') {
    planDocumentBodyEl.innerHTML = window.AsterwyndMarkdown.render(markdown);
  } else {
    planDocumentBodyEl.textContent = markdown;
  }
  // Restore collapsed state
  if (wasCollapsed) {
    setPlanDocumentCollapsed(true);
  }
}

// --- Image upload ---
// 上传按钮 / file input 的绑定在 buildTabPane 内（per-tab）；这里用委托处理
// 全局的 paste 与拖拽，路由到焦点所在的 tab pane。
document.addEventListener('paste', (e) => {
  const active = document.activeElement;
  const pane = active && active.closest ? active.closest('.tab-pane') : null;
  if (!pane) return;
  const tab = tabs.get(pane.dataset.tabId);
  if (!tab) return;
  switchTab(tab.id);
  const items = e.clipboardData && e.clipboardData.items;
  if (!items) return;
  for (const item of items) {
    if (item.type.startsWith('image/')) {
      e.preventDefault();
      addImageFromFile(item.getAsFile());
    }
  }
});

// Drag and drop：委托到 chat-panes（tab pane 的 input-area 都在里面）
const dragPaneState = { pane: null, counter: 0 };

chatPanesEl.addEventListener('dragover', (e) => {
  e.preventDefault();
  e.stopPropagation();
});

chatPanesEl.addEventListener('dragenter', (e) => {
  e.preventDefault();
  e.stopPropagation();
  const pane = e.target.closest ? e.target.closest('.tab-pane') : null;
  if (pane) {
    if (dragPaneState.pane !== pane) {
      dragPaneState.pane = pane;
      dragPaneState.counter = 0;
    }
    dragPaneState.counter++;
    pane.classList.add('drag-over');
  }
});

chatPanesEl.addEventListener('dragleave', (e) => {
  e.preventDefault();
  e.stopPropagation();
  const pane = e.target.closest ? e.target.closest('.tab-pane') : null;
  if (pane && dragPaneState.pane === pane) {
    dragPaneState.counter--;
    if (dragPaneState.counter <= 0) {
      dragPaneState.counter = 0;
      dragPaneState.pane = null;
      pane.classList.remove('drag-over');
    }
  }
});

chatPanesEl.addEventListener('drop', (e) => {
  e.preventDefault();
  e.stopPropagation();
  const pane = e.target.closest ? e.target.closest('.tab-pane') : null;
  if (pane) {
    dragPaneState.pane = null;
    dragPaneState.counter = 0;
    pane.classList.remove('drag-over');
    const tab = tabs.get(pane.dataset.tabId);
    if (tab) {
      switchTab(tab.id);
      const files = e.dataTransfer && e.dataTransfer.files;
      if (!files || files.length === 0) return;
      for (const file of files) {
        if (isImageFile(file)) {
          addImageFromFile(file);
        }
      }
    }
  }
});

async function addImageFromFile(file) {
  if (!isImageFile(file)) return;
  if (file.size > MAX_IMAGE_FILE_BYTES) {
    addMessage('error', 'Image too large (max 20MB)');
    return;
  }
  try {
    const dataUrl = await prepareImageForSend(file);
    const pendingImage = {
      data_url: dataUrl,
      name: file.name,
      upload_id: null,
      upload_error: null,
      upload_promise: null,
    };
    pendingImages.push(pendingImage);
    renderImagePreviews();
    pendingImage.upload_promise = uploadImageDataUrl(dataUrl, file.name)
      .then(result => {
        pendingImage.upload_id = result.upload_id;
        return result;
      })
      .catch(error => {
        pendingImage.upload_error = error;
        throw error;
      })
      .finally(renderImagePreviews);
  } catch (e) {
    addMessage('error', `Failed to read image: ${e.message}`);
  }
}

async function prepareImageForSend(file) {
  const type = normalizedImageType(file);
  if (type === 'image/gif') {
    return readFileAsDataUrl(file);
  }
  if (SUPPORTED_IMAGE_TYPES.has(type) && file.size <= IMAGE_NORMALIZE_THRESHOLD_BYTES) {
    return readFileAsDataUrl(file);
  }
  return convertImageToJpegDataUrl(file);
}

function isImageFile(file) {
  if (!file) return false;
  if (file.type && file.type.startsWith('image/')) return true;
  return /\.(png|jpe?g|gif|webp|heic|heif)$/i.test(file.name || '');
}

function normalizedImageType(file) {
  const type = (file.type || '').toLowerCase();
  if (type) return type;
  const name = (file.name || '').toLowerCase();
  if (name.endsWith('.heic')) return 'image/heic';
  if (name.endsWith('.heif')) return 'image/heif';
  if (name.endsWith('.jpg') || name.endsWith('.jpeg')) return 'image/jpeg';
  if (name.endsWith('.png')) return 'image/png';
  if (name.endsWith('.gif')) return 'image/gif';
  if (name.endsWith('.webp')) return 'image/webp';
  return '';
}

async function convertImageToJpegDataUrl(file) {
  const source = await decodeImageForCanvas(file);
  const maxSide = Math.max(source.width || 0, source.height || 0);
  if (!maxSide) {
    closeImageSource(source);
    throw new Error('Unable to read image dimensions');
  }
  const scale = Math.min(1, MAX_NORMALIZED_IMAGE_SIDE / maxSide);
  const width = Math.max(1, Math.round(source.width * scale));
  const height = Math.max(1, Math.round(source.height * scale));
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  if (!ctx) {
    closeImageSource(source);
    throw new Error('Canvas is not available');
  }
  ctx.fillStyle = '#fff';
  ctx.fillRect(0, 0, width, height);
  ctx.drawImage(source, 0, 0, width, height);
  closeImageSource(source);
  const dataUrl = canvas.toDataURL('image/jpeg', JPEG_QUALITY);
  if (!dataUrl || dataUrl === 'data:,') {
    throw new Error('Failed to convert image');
  }
  return dataUrl;
}

async function decodeImageForCanvas(file) {
  if (typeof createImageBitmap === 'function') {
    try {
      return await createImageBitmap(file);
    } catch (e) {
      // Fall back to HTMLImageElement decoding below.
    }
  }
  const dataUrl = await readFileAsDataUrl(file);
  return loadImageElement(dataUrl, file);
}

function loadImageElement(dataUrl, file) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => {
      if (HEIC_IMAGE_TYPES.has(normalizedImageType(file))) {
        reject(new Error('HEIC image could not be decoded by this browser. Choose a JPEG/PNG image or set iPhone Camera Formats to Most Compatible.'));
      } else {
        reject(new Error('Failed to decode image'));
      }
    };
    img.src = dataUrl;
  });
}

function closeImageSource(source) {
  if (source && typeof source.close === 'function') {
    source.close();
  }
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
      } else {
        reject(new Error('Failed to read file'));
      }
    };
    reader.onerror = () => reject(new Error('Failed to read file'));
    reader.readAsDataURL(file);
  });
}

async function uploadImageDataUrl(dataUrl, name) {
  const blob = dataUrlToBlob(dataUrl);
  const formData = new FormData();
  formData.append('file', blob, name || `upload.${blob.type.split('/')[1] || 'jpg'}`);
  let response;
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  let timeoutId = null;
  try {
    if (controller) {
      timeoutId = setTimeout(() => controller.abort(), HTTP_UPLOAD_TIMEOUT_MS);
    }
    response = await fetch('/api/uploads', {
      method: 'POST',
      body: formData,
      signal: controller ? controller.signal : undefined,
    });
  } catch (error) {
    return uploadImageDataUrlOverWebSocket(dataUrl, name, error);
  } finally {
    if (timeoutId !== null) {
      clearTimeout(timeoutId);
    }
  }
  let result = {};
  try {
    result = await response.json();
  } catch (e) {
    result = {};
  }
  if (!response.ok) {
    throw new Error(result.error || `upload failed (${response.status})`);
  }
  if (!result.upload_id) {
    throw new Error('upload response missing upload_id');
  }
  return result;
}

async function uploadImageDataUrlOverWebSocket(dataUrl, name, originalError) {
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    throw originalError || new Error('connection is not ready');
  }
  const parsed = parseDataUrl(dataUrl);
  const clientUploadId = (
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(16).slice(2)}`
  );

  ws.send(JSON.stringify({
    type: 'image_upload_start',
    client_upload_id: clientUploadId,
    name: name || 'upload',
    mime: parsed.mime,
    total_chars: parsed.base64.length,
  }));
  await waitForWsUploadEvent(clientUploadId, new Set(['image_upload_started']));

  for (let offset = 0, index = 0; offset < parsed.base64.length; offset += WS_UPLOAD_CHUNK_CHARS, index++) {
    ws.send(JSON.stringify({
      type: 'image_upload_chunk',
      client_upload_id: clientUploadId,
      index,
      chunk: parsed.base64.slice(offset, offset + WS_UPLOAD_CHUNK_CHARS),
    }));
    await waitForWsUploadEvent(clientUploadId, new Set(['image_upload_chunk_ack']));
  }

  ws.send(JSON.stringify({
    type: 'image_upload_finish',
    client_upload_id: clientUploadId,
  }));
  return waitForWsUploadEvent(clientUploadId, new Set(['image_upload_complete']));
}

function dataUrlToBlob(dataUrl) {
  const parsed = parseDataUrl(dataUrl);
  const binary = atob(parsed.base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new Blob([bytes], { type: parsed.mime });
}

function parseDataUrl(dataUrl) {
  const parts = dataUrl.split(',');
  if (parts.length !== 2 || !parts[0].startsWith('data:')) {
    throw new Error('invalid image data');
  }
  const mime = parts[0].slice(5).split(';')[0] || 'image/jpeg';
  return { mime, base64: parts[1] };
}

function waitForWsUploadEvent(clientUploadId, expectedTypes, timeoutMs = WS_UPLOAD_EVENT_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      wsUploadWaiters.delete(clientUploadId);
      reject(new Error('image upload timed out'));
    }, timeoutMs);
    wsUploadWaiters.set(clientUploadId, {
      expectedTypes,
      resolve: (data) => {
        clearTimeout(timer);
        resolve(data);
      },
      reject: (error) => {
        clearTimeout(timer);
        reject(error);
      },
    });
  });
}

function handleWsUploadEvent(event) {
  const data = event.data || {};
  const clientUploadId = data.client_upload_id || '';
  const waiter = wsUploadWaiters.get(clientUploadId);
  if (!waiter) return;
  if (event.type === 'image_upload_error') {
    wsUploadWaiters.delete(clientUploadId);
    waiter.reject(new Error(data.message || 'image upload failed'));
    return;
  }
  if (!waiter.expectedTypes.has(event.type)) return;
  wsUploadWaiters.delete(clientUploadId);
  waiter.resolve(data);
}

function rejectWsUploadWaiters(error) {
  for (const [clientUploadId, waiter] of wsUploadWaiters.entries()) {
    wsUploadWaiters.delete(clientUploadId);
    waiter.reject(error);
  }
}

function removeImage(index) {
  pendingImages.splice(index, 1);
  renderImagePreviews();
}

function renderImagePreviews() {
  if (!imagePreviewsEl) return;
  imagePreviewsEl.textContent = '';
  if (pendingImages.length === 0) {
    imagePreviewsEl.hidden = true;
    return;
  }
  imagePreviewsEl.hidden = false;
  pendingImages.forEach((img, index) => {
    const thumb = document.createElement('div');
    thumb.className = 'image-preview-item';
    const pic = document.createElement('img');
    pic.src = img.data_url;
    pic.alt = img.name || 'pasted image';
    if (img.upload_error) {
      thumb.classList.add('upload-error');
      thumb.title = img.upload_error.message || 'Upload failed';
    } else if (!img.upload_id) {
      thumb.classList.add('uploading');
      thumb.title = 'Uploading image';
    }
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'image-preview-remove';
    remove.textContent = '×';
    remove.setAttribute('aria-label', 'Remove image');
    remove.addEventListener('click', () => removeImage(index));
    thumb.appendChild(pic);
    thumb.appendChild(remove);
    imagePreviewsEl.appendChild(thumb);
  });
}

// --- Send message ---
async function sendMessage() {
  const text = userInput.value.trim();
  const hasImages = pendingImages.length > 0;
  if (!text && !hasImages) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    addMessage('error', 'Connection is not ready. Reconnect and try again.');
    sendBtn.disabled = false;
    statusEl.textContent = 'disconnected';
    return;
  }

  hideSlashSuggestions();
  let sentImages = [];

  if (hasImages) {
    statusEl.textContent = 'uploading image...';
    sendBtn.disabled = true;
    try {
      await waitForPendingImageUploads();
    } catch (e) {
      addMessage('error', `Image upload failed: ${e.message}`);
      sendBtn.disabled = false;
      statusEl.textContent = 'connected';
      return;
    }
    sentImages = pendingImages.map(img => ({
      data_url: img.data_url,
      name: img.name || 'pasted',
      upload_id: img.upload_id,
    }));
  }

  const payload = { type: 'chat', content: text || '' };
  if (hasImages) {
    payload.images = sentImages.map(img => ({ upload_id: img.upload_id }));
  }
  const payloadJson = JSON.stringify(payload);
  if (payloadJson.length > MAX_CHAT_PAYLOAD_CHARS) {
    addMessage('error', 'Image message too large. Try a smaller image.');
    sendBtn.disabled = false;
    statusEl.textContent = 'connected';
    return;
  }

  if (hasImages) {
    addUserMessage(text, sentImages);
  } else {
    addMessage('user', text);
  }

  userInput.value = '';
  sendBtn.disabled = true;
  sendInFlight = true;
  statusEl.textContent = text.startsWith('/') ? 'running command...' : 'thinking...';

  if (hasImages) {
    pendingImages = [];
    renderImagePreviews();
  }
  ws.send(payloadJson);
}

async function waitForPendingImageUploads() {
  for (const img of pendingImages) {
    if (img.upload_error) {
      throw img.upload_error;
    }
    if (img.upload_promise) {
      await img.upload_promise;
    }
    if (img.upload_error) {
      throw img.upload_error;
    }
    if (!img.upload_id) {
      throw new Error('image upload did not finish');
    }
  }
}

function sendModeChange() {
  const nextMode = modeSelectEl.value;
  if (!ws || ws.readyState !== WebSocket.OPEN || !nextMode || nextMode === currentMode) {
    return;
  }
  ws.send(JSON.stringify({ type: 'set_mode', mode: nextMode }));
}

/** G18：停止一张正在跑的 workflow（WS ``cancel_workflow``，不是 HTTP 路由）。
 *
 * 与 ``{"type": "cancel"}`` 的边界：那个只让待审批失败、run 照跑；``cancel_workflow``
 * 才真的停图（后端 ``scheduler.cancel()``）。
 */
// 群聊 pane（web-agent-group-chat）需要按会话 id 打开一个普通 Chat tab
// （人设单聊就是普通会话），以及切换顶层视图。这两个内部函数因此显式导出。
window.AsterwyndOpenSession = function (sessionId, workspace) {
  openSessionTab(sessionId, workspace);
};
window.AsterwyndShowView = function (viewName) {
  showView(viewName);
};

window.AsterwyndWorkflowStop = function stopWorkflow(workflowId) {
  if (!ws || ws.readyState !== WebSocket.OPEN || !workflowId) {
    return false;
  }
  ws.send(JSON.stringify({ type: 'cancel_workflow', workflow_id: workflowId }));
  return true;
};

modeApplyBtn.addEventListener('click', sendModeChange);

// --- Slash command suggestions ---
function slashQueryFromInput() {
  const value = userInput.value;
  const cursor = userInput.selectionStart ?? value.length;
  const beforeCursor = value.slice(0, cursor);
  if (!beforeCursor.startsWith('/')) return null;
  if (beforeCursor.includes('\n')) return null;
  if (/\s/.test(beforeCursor)) return null;
  return beforeCursor.slice(1).toLowerCase();
}

function updateSlashSuggestions() {
  if (!slashSuggestionsEl) return;
  const query = slashQueryFromInput();
  if (query === null) {
    hideSlashSuggestions();
    return;
  }
  slashMatches = slashCommands.filter(command => {
    const aliases = Array.isArray(command.aliases) ? command.aliases : [];
    return command.name.startsWith(query) || aliases.some(alias => alias.startsWith(query));
  });
  activeSlashIndex = 0;
  renderSlashSuggestions();
}

function renderSlashSuggestions() {
  slashSuggestionsEl.textContent = '';
  if (slashMatches.length === 0) {
    hideSlashSuggestions();
    return;
  }
  slashSuggestionsEl.hidden = false;
  slashMatches.forEach((command, index) => {
    const option = document.createElement('button');
    option.type = 'button';
    option.className = `slash-suggestion${index === activeSlashIndex ? ' active' : ''}`;
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', index === activeSlashIndex ? 'true' : 'false');
    option.addEventListener('mousedown', event => {
      event.preventDefault();
      applySlashSuggestion(index);
    });

    const main = document.createElement('span');
    main.className = 'slash-suggestion-main';
    const name = document.createElement('code');
    name.textContent = command.command;
    main.appendChild(name);
    if (command.argument_hint) {
      const hint = document.createElement('span');
      hint.className = 'slash-suggestion-hint';
      hint.textContent = ` ${command.argument_hint}`;
      main.appendChild(hint);
    }

    const desc = document.createElement('span');
    desc.className = 'slash-suggestion-desc';
    desc.textContent = command.description || '';

    option.appendChild(main);
    option.appendChild(desc);
    slashSuggestionsEl.appendChild(option);
  });
}

function hideSlashSuggestions() {
  if (!slashSuggestionsEl) return;
  slashSuggestionsEl.hidden = true;
  slashSuggestionsEl.textContent = '';
  slashMatches = [];
  activeSlashIndex = 0;
}

function moveSlashSelection(delta) {
  if (slashMatches.length === 0) return;
  activeSlashIndex = (activeSlashIndex + delta + slashMatches.length) % slashMatches.length;
  renderSlashSuggestions();
}

function applySlashSuggestion(index) {
  const command = slashMatches[index];
  if (!command) return;
  userInput.value = command.insert_text || command.command;
  userInput.focus();
  userInput.setSelectionRange(userInput.value.length, userInput.value.length);
  hideSlashSuggestions();
}

// Watch for done event to re-enable send button
const origHandleEvent = handleEvent;
handleEvent = function(event) {
  origHandleEvent(event);
  const nonTerminalError = event.type === 'error' && isNonTerminalChatError(event.data);
  if (event.type === 'done' || (event.type === 'error' && !nonTerminalError)) {
    sendInFlight = false;
    sendBtn.disabled = !shouldReconnect;
    statusEl.textContent = shouldReconnect ? 'connected' : 'ended';
  }
};

// --- Hub view (issue #117) ---
function storedSharedWorkspace() {
  try {
    return localStorage.getItem('asterwynd.bots_workspace') || '';
  } catch (e) {
    return '';
  }
}

function setSharedWorkspace(workspace, source) {
  const value = String(workspace || '');
  if (!value) return;
  for (const select of [hubWorkspaceSelect, hubNewWorkspace]) {
    if (!select) continue;
    if (Array.from(select.options).some(o => o.value === value)) {
      select.value = value;
    }
  }
  try {
    localStorage.setItem('asterwynd.bots_workspace', value);
  } catch (e) { /* ignore */ }
  window.dispatchEvent(new CustomEvent('asterwynd:workspace-changed', {
    detail: { workspace: value, source: source || '' },
  }));
}

window.AsterwyndWorkspace = {
  get: () => (hubWorkspaceSelect ? hubWorkspaceSelect.value : ''),
  set: setSharedWorkspace,
};

function applyWorkspaceOptions(workspaces, preferredWorkspace) {
  const list = Array.isArray(workspaces) ? workspaces : [];
  const previous = (preferredWorkspace != null && preferredWorkspace !== '')
    ? String(preferredWorkspace)
    : (hubWorkspaceSelect.value || storedSharedWorkspace());
  const options = list.map(w => {
    const opt = document.createElement('option');
    opt.value = w.path;
    opt.textContent = w.is_primary ? `${w.path} (primary)` : w.path;
    return opt;
  });
  hubWorkspaceSelect.textContent = '';
  hubNewWorkspace.textContent = '';
  for (const opt of options) {
    hubWorkspaceSelect.appendChild(opt.cloneNode(true));
    hubNewWorkspace.appendChild(opt.cloneNode(true));
  }
  if (previous && options.some(opt => opt.value === previous)) {
    hubWorkspaceSelect.value = previous;
    hubNewWorkspace.value = previous;
  } else if (options.length > 0) {
    hubWorkspaceSelect.value = options[0].value;
    hubNewWorkspace.value = options[0].value;
  }
}

async function loadHub() {
  try {
    const wsResp = await fetch('/api/workspaces');
    const wsData = await wsResp.json();
    applyWorkspaceOptions(wsData.workspaces);
    await renderSessionList();
  } catch (e) {
    hubSessionList.innerHTML = '<div class="hub-empty">加载失败</div>';
  }
}

async function renderSessionList() {
  const workspace = hubWorkspaceSelect.value;
  try {
    const resp = await fetch(`/api/sessions?workspace=${encodeURIComponent(workspace)}`);
    if (!resp.ok) {
      hubSessionList.innerHTML = '<div class="hub-empty">workspace 不可用</div>';
      return;
    }
    const data = await resp.json();
    const sessions = Array.isArray(data.sessions) ? data.sessions : [];
    hubListCount.textContent = `${sessions.length} 个`;
    hubSessionList.textContent = '';
    if (sessions.length === 0) {
      hubSessionList.innerHTML = '<div class="hub-empty">暂无会话，新建一个开始</div>';
      return;
    }
    for (const s of sessions) {
      const row = document.createElement('div');
      row.className = 'hub-session-row';
      row.title = `session ${s.session_id}`;
      const info = document.createElement('div');
      info.className = 'hub-session-info';
      const idLine = document.createElement('div');
      idLine.className = 'hub-session-id';
      idLine.textContent = s.session_id;
      const meta = document.createElement('div');
      meta.className = 'hub-session-meta';
      meta.textContent = `mode=${s.mode} · ${s.messages} msgs · ${new Date(s.updated_at).toLocaleString()}`;
      info.appendChild(idLine);
      info.appendChild(meta);
      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'hub-session-open';
      openBtn.textContent = '打开';
      openBtn.addEventListener('click', () => openSessionTab(s.session_id, workspace));
      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'hub-session-delete';
      delBtn.textContent = '删除';
      delBtn.addEventListener('click', async () => {
        if (!confirm(`删除会话 ${s.session_id}？`)) return;
        try {
          await fetch(`/api/sessions/${encodeURIComponent(s.session_id)}?workspace=${encodeURIComponent(workspace)}`, { method: 'DELETE' });
          closeTab(s.session_id);
          renderSessionList();
        } catch (e) {
          alert('删除失败');
        }
      });
      const actions = document.createElement('div');
      actions.className = 'hub-session-actions';
      actions.appendChild(openBtn);
      actions.appendChild(delBtn);
      row.appendChild(info);
      row.appendChild(actions);
      hubSessionList.appendChild(row);
    }
  } catch (e) {
    hubSessionList.innerHTML = '<div class="hub-empty">加载失败</div>';
  }
}

// --- 新增 workspace 路径（hub「+ 添加」→ POST /api/workspaces） ---

const WORKSPACE_ERROR_MESSAGES = {
  missing_path: '请输入绝对路径',
  workspace_path_invalid: '路径无效',
  workspace_must_be_absolute: '必须是绝对路径（以 / 开头）',
  workspace_sensitive_path: '系统敏感目录不能作为 workspace',
  workspace_not_a_directory: '该路径是一个文件，不是目录',
  workspace_create_failed: '创建目录失败，请检查父目录权限',
  workspace_persist_failed: '目录已创建，但写入配置失败，重启后不生效',
};

function workspaceErrorMessage(code) {
  return WORKSPACE_ERROR_MESSAGES[code] || `添加失败：${code || '未知错误'}`;
}

function showWorkspaceError(message) {
  hubWorkspaceError.textContent = message;
  hubWorkspaceError.hidden = false;
}

function setWorkspaceFormVisible(visible) {
  hubWorkspaceForm.hidden = !visible;
  hubWorkspaceError.hidden = true;
  hubWorkspaceError.textContent = '';
  if (visible) {
    hubWorkspaceInput.focus();
  } else {
    hubWorkspaceInput.value = '';
  }
}

async function submitWorkspace() {
  const path = hubWorkspaceInput.value.trim();
  if (!path) {
    showWorkspaceError(WORKSPACE_ERROR_MESSAGES.missing_path);
    return;
  }
  let data = {};
  try {
    const resp = await fetch('/api/workspaces', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: path }),
    });
    data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      showWorkspaceError(workspaceErrorMessage(data.error));
      return;
    }
  } catch (e) {
    showWorkspaceError('请求失败，请检查连接');
    return;
  }
  // 新增成功：响应里的 workspaces 就是最新列表，直接重建选项并选中新路径，
  // 避免再发一次 GET 造成两次并发 renderSessionList 抢写会话列表。
  applyWorkspaceOptions(data.workspaces);
  hubWorkspaceSelect.value = data.workspace;
  hubNewWorkspace.value = data.workspace;
  try {
    localStorage.setItem('asterwynd.bots_workspace', data.workspace);
  } catch (e) { /* ignore */ }
  window.dispatchEvent(new CustomEvent('asterwynd:workspace-changed', {
    detail: { workspace: data.workspace, source: 'hub' },
  }));
  await renderSessionList();
  setWorkspaceFormVisible(false);
}

function setupHub() {
  hubWorkspaceSelect.addEventListener('change', () => {
    const workspace = hubWorkspaceSelect.value;
    try {
      localStorage.setItem('asterwynd.bots_workspace', workspace);
    } catch (e) { /* ignore */ }
    window.dispatchEvent(new CustomEvent('asterwynd:workspace-changed', {
      detail: { workspace, source: 'hub' },
    }));
    renderSessionList();
  });
  hubWorkspaceAdd.addEventListener('click', () => setWorkspaceFormVisible(hubWorkspaceForm.hidden));
  hubWorkspaceCancel.addEventListener('click', () => setWorkspaceFormVisible(false));
  hubWorkspaceForm.addEventListener('submit', (event) => {
    event.preventDefault();
    submitWorkspace();
  });
  hubNewBtn.addEventListener('click', () => {
    const mode = hubNewMode.value;
    const workspace = hubNewWorkspace.value;
    // 每次新建用递增临时 id，避免固定 'new' 覆盖 Map 键（design review I5）
    newTabSeq += 1;
    const tempId = `new-${newTabSeq}`;
    const tab = createTab(tempId, null, workspace, mode);
    buildTabPane(tab);
    switchTab(tempId);
    connectTab(tab, 'new', workspace).catch(() => {
      statusEl.textContent = 'connection failed';
    });
  });
}

// --- Init ---
async function init() {
  // 初始 session 优先级：URL ?session=<id>（显式恢复，可带 ?workspace=）→
  // localStorage 记忆的最近会话（刷新恢复）→ hub（无默认会话则展示列表）。
  const urlParams = new URLSearchParams(location.search);
  const urlSession = urlParams.get('session');
  const urlWorkspace = urlParams.get('workspace') || null;
  const rememberedSession = localStorage.getItem('asterwynd.session_id');
  const rememberedWorkspace = localStorage.getItem('asterwynd.session_workspace') || null;

  try {
    const commandResp = await fetch('/api/slash-commands');
    const commandCatalog = await commandResp.json();
    slashCommands = Array.isArray(commandCatalog.commands) ? commandCatalog.commands : [];
    const resp = await fetch('/api/debug-status');
    const dbg = await resp.json();
    if (dbg.enabled) {
      debugTabBtn.style.display = '';
    }
  } catch (e) {
    // 忽略：hub 仍可渲染
  }

  // 视图 tab 切换（Sessions / Chat / Workflow / Debug）
  document.querySelectorAll('.tab[data-tab]').forEach(tabBtn => {
    tabBtn.addEventListener('click', () => {
      const target = tabBtn.dataset.tab;
      if (target === 'hub') { showHub(); return; }
      showView(target);
    });
  });
  setupHub();

  const targetSession = urlSession || rememberedSession;
  if (targetSession) {
    const workspace = urlWorkspace || rememberedWorkspace;
    const tab = createTab(targetSession, targetSession, workspace, 'build');
    buildTabPane(tab);
    switchTab(targetSession);
    try {
      await connectTab(tab, targetSession, workspace);
    } catch (e) {
      statusEl.textContent = 'connection failed';
    }
  } else {
    showHub();
  }
  if (urlParams.get('tab') === 'deliberation') {
    showView('deliberation');
  }
}

// 测试接缝：暴露给浏览器契约测试（与 ``AsterwyndWorkflow`` 等命名空间同风格）。
// 只暴露入口本身，不改变任何生产行为。
window.AsterwyndChatTest = {
  // 构造「同一 id 的卡片事件重复到达」这类真实链路难以单独复现的场景（重连补发
  // 天然伴随 renderHistory 清空）。
  dispatch: handleEvent,
  // 模拟移动端切后台/锁屏导致的连接丢失。``BrowserContext.set_offline`` 只影响
  // 新建连接，不会拆掉已建立的 WebSocket，所以断开走这条显式入口——断开之后客户端
  // 仍走生产路径（onclose → 2s 退避 → 重连同一 session），服务端也照常 detach +
  // 补发，不引入任何测试专用分支。
  dropConnection: () => {
    const tab = getActiveTab();
    if (tab && tab.ws) tab.ws.close();
  },
  // 应用异步初始化是否已完成（issue #226 根因 B）。init() 的完成时刻决定**初始
  // 激活视图**：后到的 showHub() 会把被测视图的 active 摘掉。浏览器回归必须等它
  // 置位再派发 UI 事件，否则可能在一个尚未被初始化决定的视图上做断言。
  //
  // 该标志为**测试专用**（生产路径不读它），但 SHALL NOT 当死代码移除 —— 它是
  // 唯一能区分「静态初始态」与「初始化完成态」的信号，已写进 web-ui spec。
  // 置位只发生在 init() resolve 之后；init 失败/挂住时保持 false（屏障失守要
  // fail-loud：测试超时失败，而不是误判就绪）。
  initDone: false,
  // 当前 active tab 的未配对工具行数量（只读探针，测试专用）。
  //
  // 为什么需要它：只断言「僵尸行被标成 error」抓不到「run 结束时队列没清空」——那会让
  // 下一轮同名调用的结果落到上一轮的僵尸行上（老行显示新结果、新行永远运行中，且没有
  // 任何错误信号）。队列深度是这条不变量唯一的直接观测量。
  pendingToolRowCount: () => pendingToolRows.length,
};

init().then(() => { window.AsterwyndChatTest.initDone = true; });
