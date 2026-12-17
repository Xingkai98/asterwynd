// web/static/bots_model.js
// Pure helpers for the Bots Tab (Supervisor v1 frontend, compact v2).
// DOM-free so it can be unit-tested with node + vm (tests/web_tests/test_bots_model_js.py).
(function () {
  const SUMMARY_MAX = 100;
  const TRACE_REF_RE = /^\.asterwynd\/traces\/([A-Za-z0-9_-]+)\.json$/;
  const SIDE_EFFECT_ACTIONS = new Set([
    'SteerWorker',
    'CancelRun',
    'UpdateThread',
    'DispatchWorker',
    'AskUser',
  ]);
  const ERROR_STATUSES = new Set([
    'error',
    'unknown_thread',
    'thread_not_owned',
    'unknown_action',
    'missing_thread_id',
    'router_error',
  ]);
  const ERROR_MESSAGES = {
    supervisor_disabled: 'Supervisor 未启用（supervisor.enabled=false）',
    workspace_not_allowed: 'workspace 不可用',
    unknown_bot: '未知 Bot',
    empty_message: '消息不能为空',
    queue_full: '队列已满',
    daily_usd_budget_exceeded: '今日 USD 预算已用尽',
    unknown_thread: '未知 Thread',
    thread_not_owned: 'Thread 不属于当前 Bot',
    unknown_action: '未知动作',
    missing_thread_id: '缺少 Thread ID',
    triggers_disabled: 'Triggers 未启用',
    unknown_source: '未知 Trigger 源',
    invalid_run_id: '非法 run_id',
    trace_not_found: 'Trace 不存在',
    trace_corrupt: 'Trace 文件损坏',
  };

  function boundedSummary(text, max) {
    const limit = Number.isFinite(Number(max)) ? Math.max(1, Number(max)) : SUMMARY_MAX;
    const compact = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    if (compact.length <= limit) return compact;
    if (limit === 1) return '…';
    return compact.slice(0, limit - 1) + '…';
  }

  function previewValue(value, max) {
    const limit = Number.isFinite(Number(max)) ? Math.max(20, Number(max)) : 160;
    if (value == null) return '';
    let text;
    if (typeof value === 'string') {
      text = value;
    } else {
      try {
        text = JSON.stringify(value);
      } catch (err) {
        text = String(value);
      }
    }
    return boundedSummary(text, limit);
  }

  function parseWorkerEntry(text, opts) {
    const options = opts || {};
    const raw = String(text == null ? '' : text);
    const statusMatch = raw.match(/^\[([^\]]+)\]\s*([\s\S]*)$/);
    const status = statusMatch ? statusMatch[1].trim() : '';
    let body = statusMatch ? statusMatch[2] : raw;
    let candidate = '';
    const traceMatch = body.match(/\s*\|\s*trace:\s*([^\s|]+)\s*$/);
    if (traceMatch) {
      candidate = traceMatch[1];
      body = body.slice(0, traceMatch.index);
    }
    const worker = (options.worker && typeof options.worker === 'object') ? options.worker : {};
    const traceRefs = Array.isArray(worker.trace_refs) ? worker.trace_refs.map(String) : [];
    const match = candidate ? candidate.match(TRACE_REF_RE) : null;
    const traceRef = match && traceRefs.includes(candidate) ? candidate : null;
    let runId = null;
    if (traceRef) {
      runId = traceRef.match(TRACE_REF_RE)[1];
    } else {
      const runIds = Array.isArray(worker.run_ids) ? worker.run_ids.map(String) : [];
      const count = Number.isFinite(Number(options.workerEntryCount))
        ? Number(options.workerEntryCount)
        : runIds.length;
      const index = Number.isFinite(Number(options.index)) ? Number(options.index) : -1;
      if (runIds.length === count && index >= 0 && index < runIds.length) {
        runId = runIds[index];
      }
    }
    let resultRef = null;
    const resultRefs = Array.isArray(worker.result_refs) ? worker.result_refs.map(String) : [];
    const workerCount = Number.isFinite(Number(options.workerEntryCount))
      ? Number(options.workerEntryCount)
      : resultRefs.length;
    const idx = Number.isFinite(Number(options.index)) ? Number(options.index) : -1;
    if (resultRefs.length === workerCount && idx >= 0 && idx < resultRefs.length) {
      resultRef = resultRefs[idx];
    }
    return {
      status,
      summary: boundedSummary(body, SUMMARY_MAX),
      traceRef,
      runId,
      resultRef,
    };
  }

  function routeLabel(route) {
    const value = String(route || '').toLowerCase();
    if (value === 'router' || value === 'slow') return 'Slow Path Router';
    if (value === 'fast' || value === 'rule') return 'Fast Path';
    return '';
  }

  function statusTone(status) {
    const value = String(status || '').toLowerCase();
    if (value === 'completed' || value === 'ok' || value === 'idle' || value === 'passed') return 'ok';
    if (value === 'running' || value === 'active') return 'fast';
    if (value === 'queued' || value === 'inbox_queued' || value === 'running_wait' || value === 'budget_exceeded' || value === 'stalled') return 'warn';
    if (value === 'failed' || value === 'cancelled' || value === 'timeout' || value === 'error' || value === 'queue_full') return 'pink';
    return 'fast';
  }

  function formatTime(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return '—';
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function formatTimeSeconds(value, utc) {
    if (value == null || value === '') return '—';
    const date = value instanceof Date ? value : new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    const pad = (n) => String(n).padStart(2, '0');
    if (utc) {
      return `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())}:${pad(date.getUTCSeconds())}`;
    }
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function formatCost(value) {
    if (value == null || value === '') return '—';
    const num = Number(value);
    if (!Number.isFinite(num)) return '—';
    if (num < 0.01) return `$${num.toFixed(6)}`;
    return `$${num.toFixed(4)}`;
  }

  function formatDuration(seconds) {
    const num = Number(seconds);
    if (!Number.isFinite(num) || num < 0) return '—';
    if (num >= 60) {
      const total = Math.round(num);
      const mins = Math.floor(total / 60);
      const rest = total % 60;
      return `${mins}m${rest}s`;
    }
    return `${num.toFixed(1)}s`;
  }

  function systemEventLevel(text) {
    const value = String(text || '');
    if (/^\[(queue_full|budget_exceeded|dispatch_error|error)\]/i.test(value)) return 'error';
    if (/^\[(steer|dedupe|duplicate|suppressed)\]/i.test(value)) return 'info';
    return 'info';
  }

  function normalizeThreadItem(thread, detail) {
    const meta = (detail && detail.thread) ? detail.thread : (thread || {});
    const merged = Object.assign({}, thread || {}, meta);
    const activity = (detail && detail.activity) || {};
    if (thread) {
      if (activity.active_run_id !== undefined && thread.active_run_id === undefined) {
        merged.active_run_id = activity.active_run_id;
      }
      if (activity.running !== undefined && thread.running === undefined) {
        merged.running = activity.running;
      }
      if (activity.inbox_size !== undefined && thread.inbox_size === undefined) {
        merged.inbox_size = activity.inbox_size;
      }
    }
    return merged;
  }

  function buildFeed(input) {
    const options = input || {};
    const threads = Array.isArray(options.threads) ? options.threads : [];
    const detailsByThread = options.detailsByThread || {};
    const notices = Array.isArray(options.notices) ? options.notices : [];
    const routeByThread = options.routeByThread || {};
    const rows = [];
    const systemTexts = [];
    let order = 0;

    function pushRow(row, ts) {
      const tsValue = ts || '';
      rows.push(Object.assign({ _ts: tsValue, _order: order++ }, row));
    }

    if (options.threadsTruncated) {
      pushRow({
        type: 'event',
        id: 'threads:truncated',
        level: 'info',
        text: '仅显示最近 100 个 Thread',
        dismissible: false,
      }, '');
    }

    threads.forEach((thread) => {
      if (!thread || !thread.id) return;
      const threadId = thread.id;
      const detail = detailsByThread[threadId];
      const entries = (detail && Array.isArray(detail.entries)) ? detail.entries : [];
      const meta = normalizeThreadItem(thread, detail);
      const worker = (meta.worker && typeof meta.worker === 'object') ? meta.worker : {};
      const route = meta.route || thread.route || routeByThread[threadId] || '';
      const goal = meta.goal || '';
      const updatedAt = meta.updated_at || thread.updated_at || '';
      const workerEntries = entries.filter(
        (entry) => entry && entry.kind === 'post' && typeof entry.speaker === 'string' && entry.speaker.startsWith('worker:')
      );
      const workerEntryCount = workerEntries.length;
      const completedRunIds = new Set();
      let workerIndex = 0;

      entries.forEach((entry, index) => {
        if (!entry) return;
        const seq = entry.seq != null ? entry.seq : index + 1;
        const ts = entry.ts || updatedAt || '';
        const baseId = `${threadId}:${seq}:${index}`;
        if (entry.kind === 'user' && entry.speaker === 'user') {
          pushRow({
            type: 'user',
            id: baseId,
            threadId,
            time: formatTime(ts),
            text: String(entry.text || ''),
          }, ts);
          return;
        }
        if (entry.kind === 'post' && typeof entry.speaker === 'string' && entry.speaker.startsWith('worker:')) {
          const parsed = parseWorkerEntry(entry.text, {
            worker,
            workerEntryCount,
            index: workerIndex,
          });
          workerIndex += 1;
          if (parsed.runId) completedRunIds.add(parsed.runId);
          pushRow({
            type: 'reply',
            id: baseId,
            threadId,
            seq,
            time: formatTime(ts),
            route,
            routeLabel: routeLabel(route),
            goal,
            speaker: entry.speaker,
            keys: { status: parsed.status, summary: parsed.summary, traceRef: parsed.traceRef, runId: parsed.runId, resultRef: parsed.resultRef },
            status: parsed.status,
            summary: parsed.summary,
            traceRef: parsed.traceRef,
            runId: parsed.runId,
            resultRef: parsed.resultRef,
            statusTone: statusTone(parsed.status),
          }, ts);
          return;
        }
        if (entry.kind === 'post') {
          pushRow({
            type: 'event',
            id: baseId,
            threadId,
            time: formatTime(ts),
            level: 'info',
            text: `${entry.speaker || 'event'} · ${String(entry.text || '')}`,
          }, ts);
          return;
        }
        if (entry.kind === 'system') {
          const systemText = String(entry.text || '');
          systemTexts.push({ threadId, text: systemText });
          pushRow({
            type: 'event',
            id: baseId,
            threadId,
            time: formatTime(ts),
            level: systemEventLevel(systemText),
            text: systemText,
          }, ts);
        }
      });

      if (detail && detail.truncated) {
        pushRow({
          type: 'event',
          id: `${threadId}:truncated`,
          threadId,
          level: 'info',
          text: `Thread ${threadId} 日志超过 100 条，仅显示最近 100 条`,
        }, updatedAt);
      }

      const running = Boolean(meta.running);
      const activeRunId = meta.active_run_id || null;
      const inboxSize = Math.max(0, Number(meta.inbox_size) || 0);
      const lastEntry = entries.length ? entries[entries.length - 1] : null;
      const lastIsWorker = Boolean(
        lastEntry &&
        lastEntry.kind === 'post' &&
        typeof lastEntry.speaker === 'string' &&
        lastEntry.speaker.startsWith('worker:')
      );
      if (running) {
        let needsRow;
        if (activeRunId) {
          needsRow = !completedRunIds.has(activeRunId);
        } else {
          needsRow = workerEntryCount === 0 || !lastIsWorker;
        }
        if (needsRow) {
          const summary = inboxSize > 0
            ? `Worker 运行中… · 已排队 ${inboxSize} 条，等待下一轮`
            : 'Worker 运行中…';
          pushRow({
            type: 'reply',
            synthetic: true,
            id: `${threadId}:running:${activeRunId || 'active'}`,
            threadId,
            time: formatTime(updatedAt),
            route,
            routeLabel: routeLabel(route),
            goal,
            status: 'running',
            statusTone: statusTone('running'),
            summary,
            traceRef: null,
            runId: activeRunId,
            resultRef: null,
          }, updatedAt);
        }
      } else if (inboxSize > 0) {
        pushRow({
          type: 'reply',
          synthetic: true,
          id: `${threadId}:queued:${inboxSize}`,
          threadId,
          time: formatTime(updatedAt),
          route,
          routeLabel: routeLabel(route),
          goal,
          status: 'queued',
          statusTone: statusTone('queued'),
          summary: `已排队 ${inboxSize} 条，等待下一轮`,
          traceRef: null,
          runId: null,
          resultRef: null,
        }, updatedAt);
      }
    });

    notices.forEach((notice) => {
      if (!notice) return;
      const kind = String(notice.kind || 'notice');
      const ts = notice.ts || '';
      if (kind === 'queue_full') {
        const duplicate = systemTexts.some((item) => item.text.startsWith('[queue_full]') && (!notice.thread_id || item.threadId === notice.thread_id));
        if (duplicate) return;
      }
      if (kind === 'pending-user') {
        pushRow({
          type: 'user',
          pending: true,
          id: notice.id,
          threadId: notice.thread_id || null,
          time: formatTime(ts),
          text: String(notice.text || ''),
          dismissible: true,
        }, ts);
        return;
      }
      pushRow({
        type: 'event',
        id: notice.id,
        threadId: notice.thread_id || null,
        time: formatTime(ts),
        level: notice.level || (kind === 'error' || kind === 'queue_full' ? 'error' : 'info'),
        noticeKind: kind,
        text: String(notice.text || ''),
        dismissible: notice.dismissible !== false,
      }, ts);
    });

    rows.sort((a, b) => {
      const ta = Date.parse(a._ts);
      const tb = Date.parse(b._ts);
      if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) return ta - tb;
      if (Number.isNaN(ta) && !Number.isNaN(tb)) return -1;
      if (!Number.isNaN(ta) && Number.isNaN(tb)) return 1;
      if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta === tb) return a._order - b._order;
      if (a._ts < b._ts) return -1;
      if (a._ts > b._ts) return 1;
      return a._order - b._order;
    });
    return rows.map((row) => {
      const copy = Object.assign({}, row);
      delete copy._ts;
      delete copy._order;
      return copy;
    });
  }

  function readableError(code, fallback) {
    const key = String(code || '');
    if (ERROR_MESSAGES[key]) return ERROR_MESSAGES[key];
    const text = String(fallback || '').trim();
    return text || key || '未知错误';
  }

  function extractTextValue(value) {
    if (value == null) return '';
    if (typeof value === 'string') return value.trim();
    if (typeof value === 'object') {
      const keys = ['message', 'detail', 'error', 'code', 'reason'];
      for (const key of keys) {
        const candidate = value[key];
        if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
      }
      try {
        return boundedSummary(JSON.stringify(value), 160);
      } catch (err) {
        return '';
      }
    }
    return String(value).trim();
  }

  function errorParts(value) {
    if (value == null) return { code: '', text: '' };
    if (typeof value === 'string') return { code: value.trim(), text: value.trim() };
    if (typeof value === 'object') {
      const code = value.code || value.error || value.reason || '';
      return {
        code: typeof code === 'string' ? code.trim() : '',
        text: extractTextValue(value),
      };
    }
    return { code: String(value).trim(), text: String(value).trim() };
  }

  function extractReasonText(reason) {
    if (reason == null) return '';
    if (typeof reason === 'string') return reason.trim();
    if (typeof reason === 'object') {
      const msg = reason.message || reason.detail || reason.error || '';
      if (typeof msg === 'string' && msg.trim()) return msg.trim();
      const code = reason.reason || reason.code || '';
      if (typeof code === 'string' && code.trim()) return code.trim();
      try {
        return boundedSummary(JSON.stringify(reason), 160);
      } catch (err) {
        return '';
      }
    }
    return String(reason).trim();
  }

  function classifySendResult(response, httpStatus) {
    const statusCode = Number(httpStatus) || 0;
    const resp = (response && typeof response === 'object') ? response : {};
    const dispatched = (resp.dispatched && typeof resp.dispatched === 'object') ? resp.dispatched : null;
    const effective = dispatched || resp;
    const status = String(resp.status || '');
    const effectiveStatus = String(effective.status || status || '');
    const resErr = errorParts(resp.error);
    const effErr = errorParts(effective.error);
    const error = resErr.code || effErr.code || resErr.text || effErr.text || '';
    const reasonText = extractReasonText(resp.reason) || extractReasonText(effective.reason);
    const reasonCode = (resp.reason && typeof resp.reason === 'object' && (resp.reason.reason || resp.reason.code))
      || (effective.reason && typeof effective.reason === 'object' && (effective.reason.reason || effective.reason.code))
      || '';
    const messageRaw = extractTextValue(resp.message) || extractTextValue(effective.message)
      || reasonText || resErr.text || effErr.text || '';
    const humanText = String(messageRaw || error || reasonCode || status || (statusCode ? `HTTP ${statusCode}` : '未知错误'));
    const threadId = resp.thread_id || effective.thread_id || null;
    const route = resp.route || effective.route || null;
    const hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
    const inboxPosition = hasOwn(resp, 'inbox_position') && resp.inbox_position != null
      ? resp.inbox_position
      : (hasOwn(effective, 'inbox_position') && effective.inbox_position != null ? effective.inbox_position : null);
    const queued = Boolean(resp.queued || effective.queued || effectiveStatus === 'queued' || effectiveStatus === 'inbox_queued');
    const routerResponse = String(resp.router_response || '');
    const actions = Array.isArray(resp.actions) ? resp.actions : [];
    const actionNames = actions
      .map((item) => {
        if (!item) return '';
        if (typeof item === 'string') return item;
        return item.action || item.name || '';
      })
      .filter(Boolean);

    const base = {
      threadId,
      route,
      queued,
      inboxPosition,
      errorCode: error || (ERROR_STATUSES.has(effectiveStatus) ? effectiveStatus : ''),
      status,
      effectiveStatus,
      humanText,
      actions: actionNames,
      routerResponse,
      refresh: true,
    };

    if (statusCode >= 400) {
      const code = error || status || 'http_error';
      const readable = readableError(code, messageRaw || error || `HTTP ${statusCode}`);
      return Object.assign({}, base, {
        kind: code === 'queue_full' ? 'queue_full' : (code === 'daily_usd_budget_exceeded' || reasonCode === 'daily_usd_budget_exceeded' ? 'budget_exceeded' : 'error'),
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: code === 'unknown_thread' || code === 'thread_not_owned',
        message: code === 'queue_full' ? `queue_full · 队列已满：${humanText}` : `错误 · ${readable}`,
        errorCode: code,
      });
    }

    const isQueueFull = status === 'queue_full' || effectiveStatus === 'queue_full' || error === 'queue_full';
    if (isQueueFull) {
      return Object.assign({}, base, {
        kind: 'queue_full',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: false,
        message: `queue_full · 队列已满：${humanText}`,
        errorCode: 'queue_full',
      });
    }

    const isBudget = status === 'budget_exceeded' || effectiveStatus === 'budget_exceeded'
      || reasonCode === 'daily_usd_budget_exceeded' || error === 'daily_usd_budget_exceeded';
    if (isBudget) {
      const readable = readableError('daily_usd_budget_exceeded', humanText);
      return Object.assign({}, base, {
        kind: 'budget_exceeded',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: false,
        message: `budget_exceeded · ${humanText && humanText !== 'daily_usd_budget_exceeded' ? humanText : readable}`,
        errorCode: 'daily_usd_budget_exceeded',
      });
    }

    if (status === 'router_error' || error || ERROR_STATUSES.has(effectiveStatus)) {
      const code = error || (ERROR_STATUSES.has(effectiveStatus) ? effectiveStatus : '') || 'router_error';
      const readable = readableError(code, humanText);
      return Object.assign({}, base, {
        kind: 'error',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: code === 'unknown_thread' || code === 'thread_not_owned',
        message: `错误 · ${readable}`,
        errorCode: code,
      });
    }

    const dispatchStatusOk = ['running', 'queued', 'inbox_queued'].includes(effectiveStatus);
    const accepted = Boolean(threadId && dispatchStatusOk && (status === 'routed' || dispatchStatusOk));
    if (accepted) {
      if (queued || inboxPosition != null || ['queued', 'inbox_queued'].includes(effectiveStatus)) {
        const suffix = inboxPosition != null
          ? `已排队 · 位置 ${inboxPosition}`
          : '已排队';
        return Object.assign({}, base, {
          kind: 'message_queued',
          accepted: true,
          clearInput: true,
          keepInput: false,
          clearTargetThread: false,
          message: `message_queued · ${suffix}`,
        });
      }
      return Object.assign({}, base, {
        kind: 'accepted',
        accepted: true,
        clearInput: true,
        keepInput: false,
        clearTargetThread: false,
        message: '',
      });
    }

    if (status === 'router_completed') {
      const sideActions = actionNames.filter((name) => SIDE_EFFECT_ACTIONS.has(name));
      if (sideActions.length > 0) {
        const suffix = routerResponse ? ` · ${routerResponse}` : '';
        return Object.assign({}, base, {
          kind: 'router_completed',
          accepted: true,
          clearInput: true,
          keepInput: false,
          clearTargetThread: false,
          sideEffects: sideActions,
          message: `router_completed · actions=${sideActions.join('/')}${suffix}`,
        });
      }
      return Object.assign({}, base, {
        kind: 'router_completed',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: false,
        sideEffects: [],
        message: `router_completed · ${routerResponse || 'Router 未返回可用结果'}`,
      });
    }

    if (status === 'duplicate') {
      return Object.assign({}, base, {
        kind: 'duplicate',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: false,
        message: 'duplicate · 已去重',
      });
    }
    if (status === 'suppressed') {
      return Object.assign({}, base, {
        kind: 'suppressed',
        accepted: false,
        clearInput: false,
        keepInput: true,
        clearTargetThread: false,
        message: 'suppressed · actor 自激抑制',
      });
    }

    return Object.assign({}, base, {
      kind: 'error',
      accepted: false,
      clearInput: false,
      keepInput: true,
      clearTargetThread: false,
      message: `未知响应 · ${humanText}`,
    });
  }

  function botStatus(bot) {
    const item = bot || {};
    const active = Math.max(0, Number(item.active_threads) || 0);
    const queued = Math.max(0, Number(item.queued_threads) || 0);
    const threads = Math.max(0, Number(item.thread_count) || 0);
    const memory = Math.max(0, Number(item.memory_count) || 0);
    let status = 'idle';
    if (item.status === 'working' || item.status === 'queued') {
      status = item.status;
    } else if (active > 0) {
      status = 'working';
    } else if (queued > 0) {
      status = 'queued';
    }
    const dotClass = status === 'working' ? 'amber' : (status === 'queued' ? 'blue' : 'green');
    const persona = String(item.persona || '').trim() || 'assistant';
    const stateLabel = status === 'working'
      ? `${active || 1} active`
      : (status === 'queued' ? `${queued || 1} queued` : 'idle');
    return {
      status,
      dotClass,
      active,
      queued,
      threads,
      memory,
      stateLabel,
      summary: `${persona} · ${stateLabel}${threads ? ` · ${threads} threads` : ''}`,
    };
  }

  function isRunningAny(threads) {
    return (Array.isArray(threads) ? threads : []).some((thread) => {
      if (!thread) return false;
      if (thread.running) return true;
      return Number(thread.inbox_size || 0) > 0;
    });
  }

  function summarizeTraceStep(step) {
    const item = step || {};
    const type = String(item.type || 'step');
    const data = (item.data && typeof item.data === 'object') ? item.data : {};
    const hasData = Object.keys(data).length > 0;
    const parts = [];
    switch (type) {
      case 'run_started': {
        if (data.mode) parts.push(`mode=${data.mode}`);
        if (data.session_id) parts.push(`session=${data.session_id}`);
        if (data.run_id) parts.push(`run=${data.run_id}`);
        return parts.join(' · ') || 'run started';
      }
      case 'user_message': {
        const content = previewValue(data.content, 140);
        const images = Number(data.image_count || 0);
        return `${content || '—'}${images ? ` · ${images} images` : ''}`;
      }
      case 'llm_iteration': {
        if (data.iteration != null) parts.push(`iteration ${data.iteration}`);
        if (data.input_tokens != null || data.output_tokens != null) {
          parts.push(`tokens in=${data.input_tokens != null ? data.input_tokens : '?'} out=${data.output_tokens != null ? data.output_tokens : '?'}`);
        }
        if (data.model) parts.push(String(data.model));
        if (data.finish_reason) parts.push(String(data.finish_reason));
        if (data.assistant_preview) parts.push(previewValue(data.assistant_preview, 100));
        return parts.join(' · ');
      }
      case 'tool_call': {
        const name = data.tool_name || data.name || 'tool';
        const args = previewValue(data.arguments != null ? data.arguments : data, 120);
        return `${name}${args ? ` · ${args}` : ''}`;
      }
      case 'tool_result': {
        const name = data.tool_name || 'tool';
        parts.push(name);
        if (data.status) parts.push(String(data.status));
        if (data.duration_ms != null) parts.push(`${data.duration_ms}ms`);
        if (data.observation) parts.push(previewValue(data.observation, 100));
        return parts.join(' · ');
      }
      case 'inbox_injection': {
        const items = Array.isArray(data.items) ? data.items : null;
        if (items) {
          const details = items.map((entry) => {
            const source = (entry && (entry.source || entry.role)) || 'inbox';
            const content = previewValue(entry && (entry.content != null ? entry.content : entry), 80);
            return `${source}: ${content}`;
          }).join(' | ');
          return `injected ${items.length}${details ? ` · ${details}` : ''}`;
        }
        return previewValue(data, 160) || 'inbox injection';
      }
      case 'completion': {
        if (data.status) parts.push(`status=${data.status}`);
        if (data.duration_seconds != null) parts.push(`${data.duration_seconds}s`);
        if (data.content) parts.push(previewValue(data.content, 100));
        return parts.join(' · ') || 'completion';
      }
      case 'mode_changed': {
        const from = data.old_mode || data.previous_mode || data.from_mode || '?';
        const to = data.new_mode || data.to_mode || '?';
        return `mode ${from} → ${to}`;
      }
      case 'memory_compaction': {
        return `messages ${data.before_messages != null ? data.before_messages : '?'}→${data.after_messages != null ? data.after_messages : '?'} · tokens ${data.before_tokens != null ? data.before_tokens : '?'}→${data.after_tokens != null ? data.after_tokens : '?'}`;
      }
      case 'tool_result_spill': {
        return `spilled ${data.spilled_messages != null ? data.spilled_messages : 0} · bounded ${data.bounded_ledger != null ? data.bounded_ledger : 0} · released ${data.released_bytes != null ? data.released_bytes : 0}B`;
      }
      case 'llm_error': {
        const head = data.error_type || 'error';
        const detail = data.message || data.detail || '';
        return `${head}${detail ? ` · ${previewValue(detail, 120)}` : ''}`;
      }
      case 'edit': {
        parts.push(String(data.path || ''));
        if (data.status) parts.push(String(data.status));
        if (data.summary) parts.push(previewValue(data.summary, 100));
        return parts.join(' · ');
      }
      case 'sandbox': {
        const head = data.event || 'sandbox';
        const rest = previewValue(data, 120);
        return rest ? `${head} · ${rest}` : head;
      }
      case 'diff': {
        return `${data.diff_path || 'diff'}${data.summary ? ` · ${previewValue(data.summary, 120)}` : ''}`;
      }
      case 'test': {
        parts.push(String(data.command || 'test'));
        if (data.exit_code != null) parts.push(`exit ${data.exit_code}`);
        if (data.duration_ms != null) parts.push(`${data.duration_ms}ms`);
        if (data.output) parts.push(previewValue(data.output, 100));
        return parts.join(' · ');
      }
      case 'approval_request':
      case 'approval_response':
      case 'planning_state_updated':
      case 'plan_document_updated':
      case 'parallel_execution_start': {
        const text = hasData ? previewValue(data, 160) : '';
        return text || type;
      }
      default: {
        const text = hasData ? previewValue(data, 160) : '';
        return text || type;
      }
    }
  }

  window.AsterwyndBotsModel = {
    SUMMARY_MAX,
    TRACE_REF_RE,
    SIDE_EFFECT_ACTIONS,
    ERROR_MESSAGES,
    boundedSummary,
    parseWorkerEntry,
    buildFeed,
    classifySendResult,
    routeLabel,
    statusTone,
    formatTime,
    formatTimeSeconds,
    formatCost,
    formatDuration,
    botStatus,
    isRunningAny,
    summarizeTraceStep,
    readableError,
  };
})();
