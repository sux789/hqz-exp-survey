/* 本地优先仓库 + Outbox 同步引擎（v1.9 离线调查）
 *
 * 页面只跟 Repo 打交道：
 *   Repo.init(hooks) / checkAuth() / listProjects() / getProject() / getDetail()
 *   Repo.saveSurvey / saveSlots / addPlot / renamePlot / deletePlot / saveTrack
 *   Repo.prefetchAll() / syncNow() / resolveConflict() / logout()
 *
 * 写路径：先本地校验 → 写 IndexedDB（项目/小班）→ 入 Outbox → 通知界面重算；
 * 同步：单飞串行回放 Outbox，带 X-Client-Mutation-Id（服务端幂等）、
 *       X-Base-Revision（服务端 409 冲突检测）、X-Client-At/X-Client-Offline（操作日志）。
 * 断网/服务端 5xx：保留 Outbox 退避重试；400：标失败等用户修正；
 * 409：标冲突不静默覆盖，由人选择「以本机为准 / 采用服务器版本」。
 * 没有 IndexedDB 时降级为纯在线（返回 available=false），不把原界面弄崩。
 */
(function (global) {
  'use strict';

  const CORE = global.OfflineCore;
  const STORE = global.OfflineStore;
  const OFFLINE_TTL_MS = CORE.OFFLINE_TTL_MS;

  function readMeta(name) {
    if (typeof document === 'undefined') return '';
    const node = document.querySelector(`meta[name="${name}"]`);
    return node ? String(node.content || '').trim() : '';
  }

  /* 小班号 / 样地号进仓库层先统一成数字：路由与 dataset 给的是字符串
   * （#/sub/4397、data-sub-id），服务器和 IndexedDB 键是数字。混用会让 get 落空
   * （离线点不开小班）、让 op.subId 比不相等（有未同步改动却被服务器版本覆盖）。 */
  function numId(value) {
    if (typeof value === 'number') return value;
    if (typeof value === 'string' && /^-?\d+$/.test(value)) return Number(value);
    return value;
  }

  const BASE = readMeta('exp-base').replace(/\/+$/, '');
  const CLIENT_VERSION = readMeta('exp-version') || '';

  function apiUrl(path) {
    return `${BASE}${path.startsWith('/') ? path : `/${path}`}`;
  }

  function isBundled() {
    return /^https?:\/\//i.test(BASE);
  }

  function authUrl(url) {
    if (!url) return '';
    if (/^https?:\/\//i.test(url)) return url;
    if (isBundled()) {
      try { return new URL(BASE).origin + (url.startsWith('/') ? url : `/${url}`); } catch (_) {}
    }
    return url;
  }

  function loginUrl(loginUrlFromServer) {
    if (isBundled()) {
      try {
        const base = new URL(BASE);
        const nextPath = `${base.pathname.replace(/\/+$/, '')}/?from_app=1`;
        return `${base.origin}/forest/login?next=${encodeURIComponent(nextPath)}`;
      } catch (_) {}
    }
    if (loginUrlFromServer) return loginUrlFromServer;
    return `/forest/login?next=${encodeURIComponent(`${BASE}/`)}`;
  }

  function isNativePlatform() {
    return !!(global.Capacitor && typeof global.Capacitor.isNativePlatform === 'function'
      && global.Capacitor.isNativePlatform());
  }

  const S = {
    ready: false,
    available: true,
    online: typeof navigator === 'undefined' ? true : navigator.onLine !== false,
    auth: null,
    authOffline: false,
    authBlocked: false,
    authError: '',
    deviceId: '',
    syncing: false,
    syncTimer: null,
    retryTimer: null,
    retryDelay: 2000,
    lastSyncAt: '',
    lastError: '',
    lastErrorKind: '',
    pending: 0,
    conflicts: 0,
    failed: 0,
    hooks: {},
    listenersAttached: false,
    heartbeat: null,
    syncPromise: null,
    revalidating: false,
  };

  function httpError(status, payload, method, path) {
    const message = (payload && payload.error) || `请求失败（${status}）`;
    const error = new Error(message);
    error.status = status;
    error.payload = payload || null;
    error.method = method;
    error.path = path;
    return error;
  }

  function networkError(cause) {
    const error = new Error('网络不可用');
    error.network = true;
    error.cause = cause || null;
    return error;
  }

  function setOnline(value) {
    const next = !!value;
    if (S.online === next) return;
    S.online = next;
    emit();
  }

  async function httpJson(method, path, options = {}) {
    const headers = { ...(options.headers || {}) };
    const init = {
      method,
      headers,
      credentials: isBundled() ? 'include' : 'same-origin',
    };
    if (options.form) {
      init.body = options.form;
    } else if (options.body !== undefined && options.body !== null) {
      if (typeof options.body === 'string') {
        init.body = options.body;
      } else {
        if (!headers['Content-Type']) headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(options.body);
      }
    }
    let response;
    try {
      response = await global.fetch(apiUrl(path), init);
    } catch (cause) {
      setOnline(false);
      throw networkError(cause);
    }
    setOnline(true);
    const type = (response.headers && response.headers.get('content-type')) || '';
    let payload = null;
    if (type.includes('application/json')) {
      try { payload = await response.json(); } catch (_) { payload = null; }
    } else {
      try {
        const text = await response.text();
        payload = text ? { error: text.slice(0, 200) } : null;
      } catch (_) { payload = null; }
    }
    if (!response.ok) throw httpError(response.status, payload, method, path);
    return payload;
  }

  function emit() {
    const snapshot = {
      available: S.available,
      online: S.online,
      offline: !!S.authOffline,
      syncing: S.syncing,
      pending: S.pending,
      conflicts: S.conflicts,
      failed: S.failed,
      authBlocked: S.authBlocked,
      authError: S.authError,
      username: S.auth ? S.auth.username : '',
      lastSyncAt: S.lastSyncAt,
      lastError: S.lastError,
      lastErrorKind: S.lastErrorKind,
    };
    if (S.hooks && typeof S.hooks.onStateChange === 'function') {
      try { S.hooks.onStateChange(snapshot); } catch (_) {}
    }
  }

  /* 写操作串行：所有写入都是「读本地 → 改 → 写回」，两个动作交错会互相覆盖
   * （同一个样地先存调查再改槽位，或者同步引擎刚把某条置为 inflight）。
   * 页面内用 Promise 链，跨标签页优先用 navigator.locks 原生独占锁。 */
  let lockChain = Promise.resolve();

  function withLock(fn) {
    let started = false;
    const run = () => {
      started = true;
      const result = lockChain.then(fn, fn);
      lockChain = result.then(() => {}, () => {});
      return result;
    };
    const locks = global.navigator && global.navigator.locks;
    if (!locks || typeof locks.request !== 'function') return run();
    let pending;
    try {
      pending = locks.request('expsurvey-write', { mode: 'exclusive' }, run);
    } catch (_) {
      return run();
    }
    return Promise.resolve(pending).catch((error) => {
      // 锁本身拿不到（不支持/被禁用）才降级；fn 已经跑过就照原样抛出
      if (!started) return run();
      throw error;
    });
  }

  async function refreshCounts() {
    if (!S.available) return [];
    const ops = await STORE.getAll('outbox');
    S.pending = ops.length;
    S.conflicts = ops.filter((op) => op.status === 'conflict').length;
    S.failed = ops.filter((op) => op.status === 'failed').length;
    return ops;
  }

  async function hasPendingProject(projectId) {
    if (!S.available) return false;
    const ops = await STORE.getAll('outbox');
    return ops.some((op) => op.projectId === projectId);
  }

  async function pendingOpsOfSub(subId) {
    if (!S.available) return [];
    const ops = await STORE.getAll('outbox');
    return ops.filter((op) => op.subId === subId);
  }

  function hydrateDetail(sub, project) {
    if (!sub) return null;
    return {
      ...sub,
      schema: sub.schema || (project && project.schema),
      params: sub.params || (project && project.params),
    };
  }

  function stripDetail(detail) {
    const copy = { ...detail };
    delete copy.schema;
    delete copy.params;
    return copy;
  }

  function updateProjectSummary(project, sub) {
    if (!project || !Array.isArray(project.subcompartments) || !sub) return false;
    const row = project.subcompartments.find((item) => item.id === sub.id);
    if (!row) return false;
    const plots = (sub.plots || []).map((plot) => ({
      id: plot.id, plot_no: plot.plot_no, has_survey: !!plot.has_survey,
    }));
    let changed = false;
    const set = (key, value) => {
      if (JSON.stringify(row[key]) !== JSON.stringify(value)) { row[key] = value; changed = true; }
    };
    set('fields', sub.fields);
    set('uid', sub.uid);
    set('plots', plots);
    set('has_survey', plots.some((plot) => plot.has_survey));
    return changed;
  }

  function blankSurvey(detail) {
    const trees = {};
    const cut = {};
    const diameters = (detail.schema && detail.schema.diameters) || [];
    (detail.species || []).forEach(({ name }) => {
      trees[name] = {};
      diameters.forEach((dbh) => { trees[name][dbh] = { height: null, count: 0 }; });
    });
    diameters.forEach((dbh) => { cut[dbh] = 0; });
    return { trees, cut };
  }

  function cacheAuth(me) {
    return {
      username: me.user,
      display_name: me.display_name || me.user,
      role: me.role || 'user',
      is_admin: !!me.is_admin,
      verified_at: new Date().toISOString(),
      login_url: me.login_url || '',
      logout_url: me.logout_url || '/forest/logout',
    };
  }

  function authAsMe(auth, offline) {
    return {
      user: auth.username,
      display_name: auth.display_name || auth.username,
      // 离线身份只用来显示：缓存里的管理员标记不能离线继承，
      // 否则离线打开就能看到后台入口（真正的权限仍在服务端）
      role: offline ? 'user' : (auth.role || 'user'),
      is_admin: offline ? false : !!auth.is_admin,
      login_url: auth.login_url || '',
      logout_url: auth.logout_url || '/forest/logout',
      offline: !!offline,
    };
  }

  function clearLegacyStorage() {
    try {
      if (typeof localStorage === 'undefined') return;
      const keys = [];
      for (let i = 0; i < localStorage.length; i += 1) {
        const key = localStorage.key(i);
        if (key && (key.startsWith('forest_shots_plot_') || key === 'forest_pending_capture'
            || key.startsWith('forest_track_plot_'))) keys.push(key);
      }
      keys.forEach((key) => localStorage.removeItem(key));
    } catch (_) {}
  }

  async function clearSnapshots() {
    if (!S.available) return;
    await STORE.clear('projects');
    await STORE.clear('subs');
    await STORE.clear('outbox');
    clearLegacyStorage();
    await refreshCounts();
    emit();
  }

  function attachListeners() {
    if (S.listenersAttached || typeof global.addEventListener !== 'function') return;
    S.listenersAttached = true;
    global.addEventListener('online', () => {
      S.online = true;
      S.retryDelay = 2000;
      clearTimeout(S.retryTimer);
      S.retryTimer = null;
      emit();
      revalidateAuth().finally(() => scheduleSync(300));
    });
    global.addEventListener('offline', () => {
      S.online = false;
      emit();
    });
    // 每 30 秒兜底：有待同步且不在退避等待时尝试一次
    S.heartbeat = setInterval(() => {
      refreshCounts().then(() => {
        emit();
        if (S.available && S.auth && !S.syncing && S.pending && !S.retryTimer
            && (typeof navigator === 'undefined' || navigator.onLine !== false)) {
          runSync().catch(() => {});
        }
      }).catch(() => {});
    }, 30000);
    if (S.heartbeat && typeof S.heartbeat.unref === 'function') S.heartbeat.unref();
  }

  async function init(hooks) {
    S.hooks = hooks || {};
    if (S.ready) { emit(); return { available: S.available }; }
    if (!STORE || !global.indexedDB) {
      S.available = false;
      S.ready = true;
      emit();
      return { available: false, error: 'IndexedDB 不可用' };
    }
    try {
      await STORE.open();
      S.available = true;
    } catch (error) {
      S.available = false;
      S.ready = true;
      emit();
      return { available: false, error: error.message || String(error) };
    }
    const device = await STORE.get('meta', 'device_id');
    S.deviceId = (device && device.value) || CORE.newId('dev');
    if (!device) await STORE.put('meta', { key: 'device_id', value: S.deviceId });
    const storedAuth = await STORE.get('meta', 'auth');
    S.auth = (storedAuth && storedAuth.value) || null;
    try {
      if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(() => {});
    } catch (_) {}
    attachListeners();
    await refreshCounts();
    S.ready = true;
    emit();
    return { available: true };
  }

  async function checkAuth() {
    let me = null;
    let networkFailed = false;
    try {
      me = await httpJson('GET', '/api/me');
    } catch (error) {
      if (error.network) networkFailed = true;
      else if (error.status === 401) me = error.payload || { user: null };
      else networkFailed = true;
    }
    if (!networkFailed && me && me.user) {
      const incoming = cacheAuth(me);
      if (S.auth && S.auth.username !== incoming.username) {
        const pending = S.available ? (await STORE.getAll('outbox')).length : 0;
        if (pending > 0) {
          // 不把 A 的未同步改动同步到 B 的账号下
          S.authOffline = false;
          S.authBlocked = true;
          S.authError = `本机有 ${pending} 项未同步改动属于「${S.auth.username}」，`
            + `当前登录账号是「${incoming.username}」。请切回原账号同步或清理本机数据后再换号。`;
          emit();
          return {
            me: authAsMe(S.auth, false), offline: false, blocked: true,
            login_url: me.login_url || '', logout_url: me.logout_url || '/forest/logout',
          };
        }
        if (S.available) await clearSnapshots();
      }
      S.auth = incoming;
      S.authOffline = false;
      S.authBlocked = false;
      S.authError = '';
      if (S.available) await STORE.put('meta', { key: 'auth', value: incoming });
      emit();
      if (S.pending > 0) scheduleSync(500);
      return { me: { ...me, offline: false }, offline: false };
    }
    if (networkFailed) {
      if (S.auth) {
        const verified = Date.parse(S.auth.verified_at) || 0;
        if (Date.now() - verified <= OFFLINE_TTL_MS) {
          S.authOffline = true;
          S.authBlocked = false;
          S.authError = '';
          emit();
          return { me: authAsMe(S.auth, true), offline: true };
        }
        S.authError = '离线登录已超过有效期，请联网重新登录验证（本机未同步改动仍保留）';
        emit();
        return { me: null, offline: true, expired: true, login_url: S.auth.login_url || '' };
      }
      return { me: null, offline: true, login_url: '', logout_url: '/forest/logout' };
    }
    // 在线但未登录/会话失效
    S.authOffline = false;
    S.authBlocked = false;
    emit();
    return {
      me: null, offline: false,
      login_url: (me && me.login_url) || '/forest/login',
      logout_url: (me && me.logout_url) || '/forest/logout',
    };
  }

  /** 联网恢复后静默复核登录态：清掉「离线模式」标记并刷新 verified_at；
   *  若期间换了账号且本机还有未同步改动，则拦住同步（不把 A 的改动写进 B 的账号）。 */
  async function revalidateAuth() {
    if (S.revalidating || !S.auth) return;
    S.revalidating = true;
    const expired = () => {
      // 在线但会话已失效：退出离线模式并挡住同步（未同步改动一律保留），等用户重新登录
      S.authOffline = false;
      S.authBlocked = true;
      S.authError = '登录已失效，请重新登录后继续同步（本机改动已保留）';
      S.lastError = S.authError;
      S.lastErrorKind = 'auth';
      emit();
    };
    try {
      const me = await httpJson('GET', '/api/me');
      if (!me || !me.user) { expired(); return; }
      if (S.auth && me.user !== S.auth.username) {
        const pending = S.available ? (await STORE.getAll('outbox')).length : 0;
        if (pending > 0) {
          S.authBlocked = true;
          S.authError = `本机有 ${pending} 项未同步改动属于「${S.auth.username}」，`
            + `当前登录账号是「${me.user}」。请切回原账号同步或清理本机数据后再换号。`;
          emit();
          return;
        }
        if (S.available) await clearSnapshots();
        S.authBlocked = false;
        S.authError = '';
      }
      S.auth = cacheAuth(me);
      S.authOffline = false;
      if (S.available) await STORE.put('meta', { key: 'auth', value: S.auth });
      emit();
      if (S.pending > 0) scheduleSync(300);
    } catch (error) {
      if (error && error.status === 401) expired();
      // 仍不可达：保持离线态
    } finally {
      S.revalidating = false;
    }
  }

  async function logout() {
    if (S.available) await clearSnapshots();
    S.auth = null;
    S.authOffline = false;
    S.authBlocked = false;
    S.authError = '';
    S.lastError = '';
    S.lastErrorKind = '';
    if (S.available) {
      try { await STORE.del('meta', 'auth'); } catch (_) {}
    }
    emit();
  }

  async function prefetchAll(onProgress) {
    if (!S.online) throw new Error('当前无网络，无法下载离线数据');
    if (!S.available) throw new Error('当前设备不支持本地存储');
    const data = await httpJson('GET', '/api/projects');
    const list = (data && data.projects) || [];
    const summary = { total: list.length, updated: 0, skipped: 0, cached: 0, failed: [] };
    for (let index = 0; index < list.length; index += 1) {
      const item = list[index];
      const local = await STORE.get('projects', item.id);
      let status = 'downloaded';
      try {
        if (local && local.offlineReady && Number(local.revision) === Number(item.revision)) {
          summary.cached += 1;
          status = 'cached';
        } else if (await hasPendingProject(item.id)) {
          summary.skipped += 1;
          status = 'skipped';
        } else {
          await downloadPackage(item.id);
          summary.updated += 1;
        }
      } catch (error) {
        summary.failed.push({ id: item.id, name: item.filename, error: error.message });
        status = 'failed';
      }
      if (typeof onProgress === 'function') {
        try { onProgress({ ...summary, index: index + 1, total: list.length, name: item.filename, status }); } catch (_) {}
      }
    }
    return summary;
  }

  /* ── Outbox 合并/写入 ─────────────────────────────────────── */

  function mergeOutbox(ops, spec) {
    const existing = ops.find((item) => item.key === spec.key
      && ['pending', 'failed', 'conflict'].includes(item.status));
    if (existing) {
      if (existing.status === 'conflict') {
        // 冲突未拍板前不改状态；最新本机内容挂在这条冲突上，拍板「以本机为准」时提交最新内容
        return {
          ...existing,
          ...spec,
          seq: existing.seq,
          status: 'conflict',
          mutationId: existing.mutationId,
          createdAt: existing.createdAt,
          conflictServer: existing.conflictServer,
          conflictRevision: existing.conflictRevision,
          conflictSubRevision: existing.conflictSubRevision,
          conflictProjectRevision: existing.conflictProjectRevision,
          forceBaseRevision: existing.forceBaseRevision,
          error: existing.error,
        };
      }
      return {
        ...existing,
        ...spec,
        seq: existing.seq,
        status: 'pending',
        mutationId: CORE.newId('mut'),
        createdAt: new Date().toISOString(),
        attempts: 0,
        error: '',
        offline: Boolean(existing.offline || !S.online),
        conflictServer: undefined,
        conflictRevision: undefined,
        forceBaseRevision: undefined,
      };
    }
    const record = {
      ...spec,
      mutationId: CORE.newId('mut'),
      createdAt: new Date().toISOString(),
      status: 'pending',
      attempts: 0,
      offline: !S.online,
    };
    delete record.seq;
    return record;
  }

  async function commitLocal(sub, project, projectChanged, opSpec, options = {}) {
    const removeSeq = new Set((options.removeOps || []).map((op) => op.seq));
    const updateOps = (options.updateOps || []).slice();
    let record = null;
    await STORE.tx(['subs', 'projects', 'outbox'], 'readwrite', async (t, rp) => {
      const os = t.objectStore('outbox');
      if (opSpec) {
        // Outbox 必须在同一个事务里读：同步引擎可能正把某条置为 inflight，
        // 事务外读到旧状态再写回去会把它打回 pending，甚至覆盖掉更新后的负载
        const ops = await rp(os.getAll());
        const alive = ops.filter((op) => !removeSeq.has(op.seq));
        record = mergeOutbox(alive, opSpec);
      }
      if (sub) t.objectStore('subs').put(sub);
      if (project && projectChanged) t.objectStore('projects').put(project);
      for (const seq of removeSeq) os.delete(seq);
      for (const op of updateOps) {
        // 重新读当前记录再合并：同步引擎可能已经把这条处理掉（删了），
        // 照着事务外读到的旧副本写回去会把它复活
        const current = await rp(os.get(op.seq));
        if (!current) continue;
        const merged = { ...current, ...op, seq: current.seq };
        delete merged.__remove;
        os.put(merged);
      }
      if (record) {
        if (record.seq != null) {
          os.put(record);
        } else {
          delete record.seq;
          record.seq = await rp(os.put(record));
        }
      }
    });
    await refreshCounts();
    emit();
    if (S.pending > 0) scheduleSync(300);
    return record;
  }

  async function loadContext(subId) {
    if (!S.available) throw new Error('本地存储不可用');
    const sub = await STORE.get('subs', subId);
    if (!sub) throw new Error('该小班还没有离线数据，请联网后重试');
    const project = (await STORE.get('projects', sub.project_id)) || null;
    return { sub, project, detail: hydrateDetail(sub, project) };
  }

  /* ── 读取 ────────────────────────────────────────────────── */

  async function listProjects() {
    if (!S.available) {
      const data = await httpJson('GET', '/api/projects');
      return { projects: (data && data.projects) || [], offline: false };
    }
    let records = await STORE.getAll('projects');
    let staleError = '';
    if (S.online && !S.authBlocked) {
      try {
        const data = await httpJson('GET', '/api/projects');
        const serverList = (data && data.projects) || [];
        const byId = new Map(records.map((item) => [item.id, item]));
        const seen = new Set();
        for (const item of serverList) {
          seen.add(item.id);
          const prev = byId.get(item.id);
          let merged;
          if (prev && prev.offlineReady && Number(prev.revision) !== Number(item.revision)) {
            // 离线包是旧版本：保留与本机包一致的元数据，只记下服务器版本等打开项目时更新
            merged = {
              ...prev,
              is_active: item.is_active == null ? 1 : item.is_active,
              server_revision: item.revision,
            };
          } else {
            merged = {
              ...(prev || {}),
              ...item,
              offlineReady: !!(prev && prev.offlineReady),
              schema: prev && prev.schema,
              subcompartments: prev && prev.subcompartments,
              cached_at: prev && prev.cached_at,
              server_revision: item.revision,
            };
          }
          await STORE.put('projects', merged);
        }
        for (const prev of records) {
          if (!seen.has(prev.id) && prev.is_active !== 0) {
            // 服务器列表没有它 = 被管理员隐藏（C25）：从 App 列表移除但保留本地数据
            await STORE.put('projects', { ...prev, is_active: 0 });
          }
        }
        records = await STORE.getAll('projects');
      } catch (error) {
        if (!error.network) staleError = error.message;
      }
    }
    const projects = records
      .filter((item) => item.is_active !== 0)
      .sort((a, b) => String(b.uploaded_at || '').localeCompare(String(a.uploaded_at || '')));
    return { projects, offline: !S.online, staleError };
  }

  async function downloadPackage(projectId, options = {}) {
    if (!S.online) throw new Error('当前无网络，无法下载离线数据');
    if (!S.available) throw new Error('当前设备不支持离线存储');
    if (!options.force && await hasPendingProject(projectId)) {
      const error = new Error('该项目有未同步的本机改动，暂不覆盖离线数据');
      error.code = 'E_PENDING';
      throw error;
    }
    let snapshot;
    try {
      snapshot = await httpJson('GET', `/api/projects/${projectId}/snapshot`);
    } catch (error) {
      if (error.status === 404 || error.status === 405 || error.status === 501) {
        // 服务器没有整包快照接口（旧版本）：调用方降级为纯在线，不要把整个界面弄崩
        const unsupported = new Error('服务器不支持离线包，请联网使用');
        unsupported.code = 'E_NO_SNAPSHOT';
        throw unsupported;
      }
      throw error;
    }
    const project = {
      ...snapshot.project,
      schema: snapshot.schema,
      params: snapshot.params,
      revision: snapshot.revision,
      offlineReady: true,
      cached_at: new Date().toISOString(),
      server_revision: snapshot.revision,
    };
    await withLock(async () => {
      // 下载期间用户可能刚存了东西：进锁后重新确认一次，否则整包替换会抹掉本机改动
      if (!options.force && await hasPendingProject(projectId)) {
        const error = new Error('该项目有未同步的本机改动，暂不覆盖离线数据');
        error.code = 'E_PENDING';
        throw error;
      }
      await STORE.tx(['projects', 'subs'], 'readwrite', async (t, rp) => {
        const ss = t.objectStore('subs');
        const keys = await rp(ss.index('projectId').getAllKeys(projectId));
        for (const key of keys) ss.delete(key);
        for (const detail of (snapshot.details || [])) {
          ss.put(stripDetail({ ...detail, project_id: detail.project_id || projectId }));
        }
        t.objectStore('projects').put(project);
      });
    });
    emit();
    return project;
  }

  async function getProject(projectId) {
    if (!S.available) return httpJson('GET', `/api/projects/${projectId}`);
    let local = await STORE.get('projects', projectId);
    if (local && local.is_active === 0) throw new Error('项目不存在');
    if (!local || !local.offlineReady) {
      if (S.online && !S.authBlocked) {
        try {
          local = await downloadPackage(projectId);
          return local;
        } catch (error) {
          if (error.code === 'E_NO_SNAPSHOT') return httpJson('GET', `/api/projects/${projectId}`);
          if (error.code !== 'E_PENDING' || !local) throw error;
        }
      } else {
        throw new Error('该项目还没有离线数据：请在有网络时打开一次，或先在项目列表点「下载离线数据」');
      }
    }
    if (S.online && !S.authBlocked) {
      try {
        const meta = await httpJson('GET', `/api/projects/${projectId}`);
        if (Number(meta.revision || 1) !== Number(local.revision || 1)) {
          if (await hasPendingProject(projectId)) {
            local = { ...local, serverUpdateAvailable: true };
          } else {
            try {
              local = await downloadPackage(projectId);
            } catch (error) {
              if (error.code !== 'E_NO_SNAPSHOT') throw error;
            }
          }
        }
      } catch (error) {
        if (error.network) {
          // 断网：继续用本地包
        } else if (error.status === 400 || error.status === 404) {
          // 服务器说项目不存在 = 已隐藏/删除（C25）：本地标记隐藏并挡住
          await STORE.put('projects', { ...local, is_active: 0 });
          throw error;
        }
      }
    }
    return local;
  }

  async function cacheDetail(detail, project, strip) {
    const record = { ...detail, project_id: detail.project_id || (project && project.id) };
    await STORE.put('subs', strip ? stripDetail(record) : record);
    if (project && updateProjectSummary(project, record)) await STORE.put('projects', project);
  }

  async function getDetail(subId) {
    subId = numId(subId);
    if (!S.available) return httpJson('GET', `/api/subcompartments/${subId}`);
    const sub = await STORE.get('subs', subId);
    const project = sub ? await STORE.get('projects', sub.project_id) : null;
    if (project && project.is_active === 0) throw new Error('小班不存在');
    // 项目包里带着 schema/params；只有列表元数据时详情要自己带一份
    const schemaFromProject = !!(project && (project.offlineReady || project.schema));
    if (sub && S.online && !S.authBlocked && !(await pendingOpsOfSub(subId)).length) {
      // 本小班没有未同步改动：在线时以服务器为准刷新缓存。
      // 离线包只在项目结构版本变化时整包重下，别人填的调查数据/照片/槽位属于内容级
      // 改动，不在这里补齐的话设备会一直显示旧数据。
      try {
        const fresh = await httpJson('GET', `/api/subcompartments/${subId}`);
        await cacheDetail(fresh, project, schemaFromProject);
        return fresh;
      } catch (error) {
        if (error.status === 400 || error.status === 404) throw error;
        // 断网或服务端异常：继续用本地缓存
      }
    }
    if (sub && (sub.schema || schemaFromProject)) return hydrateDetail(sub, project);
    if (S.online && !S.authBlocked) {
      const detail = await httpJson('GET', `/api/subcompartments/${subId}`);
      // 直接深链进入且未下载项目包：先把这一份详情缓存下来（保留 schema/params 作为独立副本）
      try { await STORE.put('subs', detail); } catch (_) {}
      return detail;
    }
    throw new Error('该小班还没有离线数据，请联网后重试');
  }

  /* ── 写入 ────────────────────────────────────────────────── */

  async function saveSurvey(subId, plotId, survey) {
    subId = numId(subId);
    plotId = numId(plotId);
    if (!S.available) {
      const data = await httpJson('PUT', `/api/subcompartments/${subId}/plots/${plotId}/survey`, { body: survey });
      return { ...data, queued: false };
    }
    return withLock(() => saveSurveyLocal(subId, plotId, survey));
  }

  async function saveSurveyLocal(subId, plotId, survey) {
    const { sub, project, detail } = await loadContext(subId);
    const plot = (detail.plots || []).find((item) => item.id === plotId);
    if (!plot) throw new Error('样地不存在');
    const message = CORE.validateSurvey(survey, detail.schema);
    if (message) throw new Error(message);
    const saved = {
      trees: JSON.parse(JSON.stringify((survey && survey.trees) || {})),
      cut: JSON.parse(JSON.stringify((survey && survey.cut) || {})),
    };
    plot.survey = saved;
    plot.has_survey = CORE.surveyFilled(saved);
    const projectChanged = updateProjectSummary(project, detail);
    await commitLocal(sub, project, projectChanged && !!project, {
      type: 'survey.save',
      key: `survey|${subId}|${plotId}`,
      projectId: sub.project_id,
      subId,
      plotId,
      payload: saved,
      baseRevision: plot.revision,
    });
    return {
      plot_id: plotId,
      survey: saved,
      summary: plot.summary || null,
      has_survey: plot.has_survey,
      revision: plot.revision,
      queued: true,
    };
  }

  async function saveTrack(subId, plotId, points) {
    subId = numId(subId);
    plotId = numId(plotId);
    if (!S.available) {
      const data = await httpJson('PUT', `/api/subcompartments/${subId}/plots/${plotId}/track`, { body: { points } });
      return { ...data, queued: false };
    }
    return withLock(() => saveTrackLocal(subId, plotId, points));
  }

  async function saveTrackLocal(subId, plotId, points) {
    const { sub, project, detail } = await loadContext(subId);
    if (detail.params && detail.params.has_track === false) {
      throw new Error('该项目已在「程序参数」中关闭轨迹功能');
    }
    const plot = (detail.plots || []).find((item) => item.id === plotId);
    if (!plot) throw new Error('样地不存在');
    const cleaned = CORE.cleanTrackPoints(points);
    plot.track = cleaned;
    plot.track_distance = CORE.haversineDistance(cleaned);
    const projectChanged = updateProjectSummary(project, detail);
    await commitLocal(sub, project, projectChanged && !!project, {
      type: 'track.save',
      key: `track|${subId}|${plotId}`,
      projectId: sub.project_id,
      subId,
      plotId,
      payload: { points: cleaned },
      baseRevision: plot.revision,
    });
    return {
      plot_id: plotId,
      points: cleaned,
      distance: plot.track_distance,
      revision: plot.revision,
      queued: true,
    };
  }

  async function saveSlots(subId, slots) {
    subId = numId(subId);
    if (!S.available) {
      return httpJson('PUT', `/api/subcompartments/${subId}/slots`, { body: { slots } });
    }
    return withLock(() => saveSlotsLocal(subId, slots));
  }

  async function saveSlotsLocal(subId, slots) {
    const { sub, project, detail } = await loadContext(subId);
    const applied = CORE.applySlots(slots, detail);
    sub.slots = applied.slots;
    sub.species = applied.species;
    detail.slots = applied.slots;
    detail.species = applied.species;
    const projectChanged = updateProjectSummary(project, detail);
    await commitLocal(sub, project, projectChanged && !!project, {
      type: 'slots.save',
      key: `slots|${subId}`,
      projectId: sub.project_id,
      subId,
      payload: { slots: applied.slots },
      baseRevision: sub.revision,
    });
    return hydrateDetail(sub, project);
  }

  /** 离线新样地的临时 id：全设备唯一且单调递减。
   *  只按本小班取 min-1 的话，两个小班会各自出现 -1，而照片草稿等按 plotId 存的键
   *  不带小班号，跨小班就会串。 */
  async function nextTempPlotId(plots) {
    const meta = await STORE.get('meta', 'temp_plot_seq');
    let seq = meta && Number(meta.value) < 0 ? Number(meta.value) : 0;
    const taken = new Set((plots || []).map((plot) => plot.id));
    let candidate = seq - 1;
    while (taken.has(candidate)) candidate -= 1;
    await STORE.put('meta', { key: 'temp_plot_seq', value: candidate });
    return candidate;
  }

  async function addPlot(subId, plotNo) {
    subId = numId(subId);
    if (!S.available) {
      const body = plotNo != null && plotNo !== '' ? { plot_no: plotNo } : {};
      return httpJson('POST', `/api/subcompartments/${subId}/plots`, { body });
    }
    return withLock(() => addPlotLocal(subId, plotNo));
  }

  async function addPlotLocal(subId, plotNo) {
    const { sub, project, detail } = await loadContext(subId);
    const plots = detail.plots || [];
    const cleanNo = plotNo != null && plotNo !== ''
      ? CORE.cleanPlotNo(plotNo) : CORE.nextPlotNo(plots);
    if (plots.some((plot) => plot.plot_no === cleanNo)) {
      throw new Error(`该小班已有样地号「${cleanNo}」，请换一个号`);
    }
    const tempId = await nextTempPlotId(plots);
    const clientUuid = CORE.newId('plot');
    const plot = {
      id: tempId,
      subcompartment_id: subId,
      plot_no: cleanNo,
      survey: blankSurvey(detail),
      has_survey: false,
      track: [],
      track_distance: 0,
      photos: [],
      photo_count: 0,
      revision: 0,
      client_uuid: clientUuid,
      _temp: true,
    };
    if (!Array.isArray(sub.plots)) sub.plots = plots;
    plots.push(plot);
    if (detail.plots !== plots) detail.plots = plots;
    const projectChanged = updateProjectSummary(project, detail) && !!project;
    await commitLocal(sub, project, projectChanged, {
      type: 'plot.add',
      key: `plot.add|${subId}|${tempId}`,
      projectId: sub.project_id,
      subId,
      plotId: tempId,
      localPlotId: tempId,
      payload: { plot_no: cleanNo, client_uuid: clientUuid },
      baseRevision: null,
    });
    return { plot: JSON.parse(JSON.stringify(plot)) };
  }

  async function renamePlot(subId, plotId, plotNo) {
    subId = numId(subId);
    plotId = numId(plotId);
    if (!S.available) {
      return httpJson('PATCH', `/api/subcompartments/${subId}/plots/${plotId}`, { body: { plot_no: plotNo } });
    }
    return withLock(() => renamePlotLocal(subId, plotId, plotNo));
  }

  async function renamePlotLocal(subId, plotId, plotNo) {
    const { sub, project, detail } = await loadContext(subId);
    const plot = (detail.plots || []).find((item) => item.id === plotId);
    if (!plot) throw new Error('样地不存在');
    const cleanNo = CORE.cleanPlotNo(plotNo);
    const duplicate = (detail.plots || []).some((item) => item.id !== plotId && item.plot_no === cleanNo);
    if (duplicate) throw new Error(`该小班已有样地号「${cleanNo}」，请换一个号`);
    if (plot.plot_no === cleanNo) return { plot: JSON.parse(JSON.stringify(plot)) };
    const oldNo = plot.plot_no;
    plot.plot_no = cleanNo;
    const projectChanged = updateProjectSummary(project, detail) && !!project;
    if (plotId < 0) {
      // 还没同步的新增样地：直接改那条 plot.add 的样地号，不额外产生 rename
      const ops = await STORE.getAll('outbox');
      const addOp = ops.find((op) => op.type === 'plot.add'
        && (op.localPlotId === plotId || op.plotId === plotId));
      if (addOp) {
        const updated = {
          ...addOp,
          payload: { ...(addOp.payload || {}), plot_no: cleanNo },
        };
        if (addOp.status === 'failed') {
          updated.status = 'pending';
          updated.mutationId = CORE.newId('mut');
          updated.createdAt = new Date().toISOString();
          updated.attempts = 0;
          updated.error = '';
          updated.offline = true;
        }
        await commitLocal(sub, project, projectChanged, null, { updateOps: [updated] });
        return { plot: JSON.parse(JSON.stringify(plot)) };
      }
    }
    await commitLocal(sub, project, projectChanged, {
      type: 'plot.rename',
      key: `plot.rename|${subId}|${plotId}`,
      projectId: sub.project_id,
      subId,
      plotId,
      payload: { plot_no: cleanNo, from: oldNo },
      baseRevision: plot.revision,
    });
    return { plot: JSON.parse(JSON.stringify(plot)) };
  }

  async function deletePlot(subId, plotId) {
    subId = numId(subId);
    plotId = numId(plotId);
    if (!S.available) {
      return httpJson('DELETE', `/api/subcompartments/${subId}/plots/${plotId}`);
    }
    return withLock(() => deletePlotLocal(subId, plotId));
  }

  async function deletePlotLocal(subId, plotId) {
    const { sub, project, detail } = await loadContext(subId);
    const plots = detail.plots || [];
    if (plots.length <= 1) throw new Error('每个小班至少要保留一个样地');
    const index = plots.findIndex((item) => item.id === plotId);
    if (index < 0) throw new Error('样地不存在');
    const plot = plots[index];
    const removed = plot.plot_no;
    plots.splice(index, 1);
    const projectChanged = updateProjectSummary(project, detail) && !!project;
    const ops = await STORE.getAll('outbox');
    const related = ops.filter((op) => op.plotId === plotId || op.localPlotId === plotId);
    if (plotId < 0) {
      // 离线新加、还没上服务器的样地：本地删掉即可，相关待发操作一并撤销
      await commitLocal(sub, project, projectChanged, null, { removeOps: related });
    } else {
      await commitLocal(sub, project, projectChanged, {
        type: 'plot.delete',
        key: `plot.delete|${subId}|${plotId}`,
        projectId: sub.project_id,
        subId,
        plotId,
        payload: {},
        baseRevision: plot.revision,
      }, { removeOps: related });
    }
    return {
      ok: true, removed,
      plots: plots.map((item) => ({ id: item.id, plot_no: item.plot_no })),
    };
  }

  /* ── 同步引擎 ────────────────────────────────────────────── */

  function scheduleSync(delay) {
    if (!S.available) return;
    if (S.syncTimer) return;
    S.syncTimer = setTimeout(() => {
      S.syncTimer = null;
      runSync().catch(() => {});
    }, delay == null ? 500 : delay);
  }

  function scheduleRetry() {
    if (!S.available) return;
    clearTimeout(S.retryTimer);
    const delay = S.retryDelay || 2000;
    S.retryDelay = Math.min(60000, Math.round(delay * 1.8));
    S.retryTimer = setTimeout(() => {
      S.retryTimer = null;
      runSync({ force: true }).catch(() => {});
    }, delay);
  }

  function headersFor(op) {
    return {
      'X-Device-Id': S.deviceId,
      'X-Client-Version': CLIENT_VERSION,
      'X-Client-Mutation-Id': op.mutationId,
      'X-Client-At': op.createdAt || '',
      'X-Client-Offline': op.offline ? '1' : '0',
    };
  }

  function requestFor(op) {
    switch (op.type) {
      case 'survey.save':
        return { method: 'PUT', path: `/api/subcompartments/${op.subId}/plots/${op.plotId}/survey`, body: op.payload };
      case 'track.save':
        return { method: 'PUT', path: `/api/subcompartments/${op.subId}/plots/${op.plotId}/track`, body: { points: (op.payload && op.payload.points) || [] } };
      case 'slots.save':
        return { method: 'PUT', path: `/api/subcompartments/${op.subId}/slots`, body: { slots: (op.payload && op.payload.slots) || [] } };
      case 'plot.add':
        return { method: 'POST', path: `/api/subcompartments/${op.subId}/plots`, body: { plot_no: op.payload.plot_no, client_uuid: op.payload.client_uuid } };
      case 'plot.rename':
        return { method: 'PATCH', path: `/api/subcompartments/${op.subId}/plots/${op.plotId}`, body: { plot_no: op.payload.plot_no } };
      case 'plot.delete':
        return { method: 'DELETE', path: `/api/subcompartments/${op.subId}/plots/${op.plotId}`, body: undefined };
      default:
        throw new Error(`未知的待同步操作：${op.type}`);
    }
  }

  async function resolveBaseRevision(op) {
    if (op.forceBaseRevision != null) return op.forceBaseRevision;
    if (op.type === 'plot.add') return null;
    if (op.type === 'slots.save') {
      const sub = await STORE.get('subs', op.subId);
      return sub && sub.revision != null ? sub.revision : null;
    }
    const sub = await STORE.get('subs', op.subId);
    const plot = sub && (sub.plots || []).find((item) => item.id === op.plotId);
    if (plot && plot.revision != null && Number(plot.revision) >= 1) return plot.revision;
    return op.baseRevision != null ? op.baseRevision : null;
  }

  async function applySuccess(op, data) {
    let remap = null;
    await STORE.tx(['subs', 'projects', 'outbox'], 'readwrite', async (t, rp) => {
      const ss = t.objectStore('subs');
      const ps = t.objectStore('projects');
      const os = t.objectStore('outbox');
      const others = (await rp(os.getAll())).filter((item) => item.seq !== op.seq);
      const sub = await rp(ss.get(op.subId));
      const project = sub ? await rp(ps.get(sub.project_id)) : null;
      if (sub) {
        if (op.type === 'survey.save' || op.type === 'track.save') {
          const plot = (sub.plots || []).find((item) => item.id === op.plotId);
          if (data.sub_revision != null) sub.revision = data.sub_revision;
          if (project && data.project_revision != null) project.revision = data.project_revision;
          if (plot) {
            const newer = others.some((item) => item.key === op.key
              && ['pending', 'failed', 'conflict'].includes(item.status));
            plot.revision = data.revision;
            // 幂等重放回来的响应可能被服务端裁过大字段（轨迹点可达 20000 个），
            // 缺字段时保留本机刚发出去的内容，不要用 undefined 覆盖
            if (op.type === 'survey.save') {
              plot.has_survey = !!data.has_survey;
              if (!newer && data.survey) { plot.survey = data.survey; plot.summary = data.summary; }
            } else if (!newer && Array.isArray(data.points)) {
              plot.track = data.points;
              plot.track_distance = data.distance;
            }
            if (project) updateProjectSummary(project, sub);
            ss.put(sub);
            if (project) ps.put(project);
          } else if (project && data.project_revision != null) {
            ps.put(project);
          }
        } else if (op.type === 'slots.save') {
          const newer = others.some((item) => item.key === op.key
            && ['pending', 'failed', 'conflict'].includes(item.status));
          sub.revision = data.revision;
          if (data.project_revision != null && project) project.revision = data.project_revision;
          if (!newer) {
            sub.slots = data.slots;
            sub.species = data.species;
            if (data.slot_candidates) sub.slot_candidates = data.slot_candidates;
            if (data.slot_species) sub.slot_species = data.slot_species;
          }
          ss.put(sub);
          if (project && data.project_revision != null) ps.put(project);
        } else if (op.type === 'plot.add') {
          const oldId = op.localPlotId != null ? op.localPlotId : op.plotId;
          const newId = data.plot.id;
          if (data.sub_revision != null) sub.revision = data.sub_revision;
          if (project && data.project_revision != null) project.revision = data.project_revision;
          const plot = (sub.plots || []).find((item) => item.id === oldId);
          if (plot) {
            plot.id = newId;
            plot.revision = data.plot.revision;
            plot.client_uuid = data.plot.client_uuid || plot.client_uuid || '';
            plot.has_survey = plot.has_survey != null ? plot.has_survey : !!data.plot.has_survey;
            // 服务器可能把样地号改了（重号被拒后落成别的号）；本机排着改名操作时不覆盖
            const newerRename = others.some((item) => item.type === 'plot.rename'
              && (item.plotId === newId || item.localPlotId === oldId)
              && ['pending', 'failed', 'conflict'].includes(item.status));
            if (!newerRename && data.plot.plot_no) plot.plot_no = data.plot.plot_no;
            delete plot._temp;
            for (const other of others) {
              let changed = false;
              if (other.localPlotId === oldId) { other.localPlotId = newId; changed = true; }
              if (other.plotId === oldId) { other.plotId = newId; changed = true; }
              if (typeof other.key === 'string' && other.key.endsWith(`|${oldId}`)) {
                other.key = `${other.key.slice(0, other.key.length - String(oldId).length - 1)}|${newId}`;
                changed = true;
              }
              if (changed) os.put(other);
            }
            if (project) updateProjectSummary(project, sub);
            ss.put(sub);
            if (project) ps.put(project);
            remap = [op.subId, oldId, newId];
          } else {
            // 新增在途时该样地已被本地删除：补一条删除操作，避免服务器留下孤儿样地
            os.put({
              type: 'plot.delete',
              key: `plot.delete|${op.subId}|${newId}`,
              projectId: op.projectId,
              subId: op.subId,
              plotId: newId,
              payload: {},
              baseRevision: data.plot.revision,
              mutationId: CORE.newId('mut'),
              createdAt: new Date().toISOString(),
              status: 'pending',
              attempts: 0,
              offline: op.offline,
            });
            ss.put(sub);
            if (project) ps.put(project);
          }
        } else if (op.type === 'plot.rename') {
          const plot = (sub.plots || []).find((item) => item.id === op.plotId);
          if (data.sub_revision != null) sub.revision = data.sub_revision;
          if (project && data.project_revision != null) project.revision = data.project_revision;
          if (plot) {
            const newer = others.some((item) => item.key === op.key
              && ['pending', 'conflict'].includes(item.status));
            plot.revision = data.plot.revision;
            if (!newer) plot.plot_no = data.plot.plot_no;
            if (project) updateProjectSummary(project, sub);
            ss.put(sub);
            if (project) ps.put(project);
          } else if (project && data.project_revision != null) {
            ps.put(project);
          }
        } else if (op.type === 'plot.delete') {
          if (data.sub_revision != null) sub.revision = data.sub_revision;
          if (project && data.project_revision != null) project.revision = data.project_revision;
          ss.put(sub);
          if (project && data.project_revision != null) ps.put(project);
        }
      }
      os.delete(op.seq);
    });
    if (remap && S.hooks && typeof S.hooks.onRemapped === 'function') {
      try { S.hooks.onRemapped(remap[0], remap[1], remap[2]); } catch (_) {}
    }
  }

  async function applyServerConflict(op) {
    if (!op.conflictServer) return;
    await STORE.tx(['subs', 'projects'], 'readwrite', async (t, rp) => {
      const ss = t.objectStore('subs');
      const ps = t.objectStore('projects');
      const sub = await rp(ss.get(op.subId));
      if (!sub) return;
      const project = await rp(ps.get(sub.project_id));
      const server = op.conflictServer;
      if (op.conflictSubRevision != null) sub.revision = op.conflictSubRevision;
      if (project && op.conflictProjectRevision != null) project.revision = op.conflictProjectRevision;
      if (op.type === 'slots.save') {
        sub.revision = server.revision;
        sub.slots = server.slots;
        sub.species = server.species;
        if (server.slot_candidates) sub.slot_candidates = server.slot_candidates;
        if (server.slot_species) sub.slot_species = server.slot_species;
      } else if (server && typeof server === 'object') {
        let plot = (sub.plots || []).find((item) => item.id === op.plotId);
        if (!plot) {
          plot = {};
          if (!Array.isArray(sub.plots)) sub.plots = [];
          sub.plots.push(plot);
        }
        Object.assign(plot, {
          id: server.id,
          subcompartment_id: server.subcompartment_id,
          plot_no: server.plot_no,
          survey: server.survey,
          // 汇总也要跟着换：只换调查数据不换 summary，界面会显示旧口径的株数/蓄积
          summary: server.summary || null,
          has_survey: !!server.has_survey,
          track: server.track || [],
          track_distance: server.track_distance || 0,
          photos: server.photos || [],
          photo_count: server.photo_count || 0,
          revision: server.revision,
          client_uuid: server.client_uuid || '',
        });
        delete plot._temp;
        sub.plots.sort((a, b) => a.id - b.id);
      }
      if (project) updateProjectSummary(project, sub);
      ss.put(sub);
      if (project) ps.put(project);
    });
  }

  async function sendOp(incoming) {
    const req = requestFor(incoming);
    const headers = headersFor(incoming);
    const base = await resolveBaseRevision(incoming);
    // 服务端只接受 ≥1 的版本号；临时样地（还没上服务器）的 revision 是 0，
    // 带上会被判 400 变成「保存被拒」，这里直接不带（等于不做乐观锁）
    if (base != null && Number(base) >= 1) headers['X-Base-Revision'] = String(base);
    // 先落成 inflight：在途期间用户继续录入会新开一条 pending（不覆盖本条的 mutationId/负载），
    // 成功后下一条用更新后的 revision 继续；进程被杀则由 runSync 开头的恢复逻辑打回 pending。
    const op = { ...incoming, status: 'inflight' };
    await STORE.put('outbox', op);
    let data;
    try {
      data = await httpJson(req.method, req.path, { body: req.body, headers });
    } catch (error) {
      if (error.status === 409 && error.payload && error.payload.conflict) {
        const conflicted = {
          ...op,
          status: 'conflict',
          error: error.payload.error || '服务器数据已变化',
          conflictServer: error.payload.server,
          conflictRevision: error.payload.revision,
          conflictSubRevision: error.payload.sub_revision,
          conflictProjectRevision: error.payload.project_revision,
          attempts: (op.attempts || 0) + 1,
        };
        await STORE.put('outbox', conflicted);
        S.lastError = conflicted.error;
        S.lastErrorKind = 'conflict';
        throw { stop: true, conflict: true, op: conflicted };
      }
      if (error.status === 401) {
        try { await STORE.put('outbox', { ...op, status: 'pending' }); } catch (_) {}
        S.lastError = '登录已失效，请重新登录后继续同步（本机改动已保留）';
        S.lastErrorKind = 'auth';
        throw { stop: true, auth: true };
      }
      if (error.network) {
        S.lastError = '网络不可用，本机改动已保留，稍后自动重试';
        S.lastErrorKind = 'network';
        try {
          await STORE.put('outbox', { ...op, status: 'pending', attempts: (op.attempts || 0) + 1 });
        } catch (_) {}
        throw { stop: true, retry: true };
      }
      if ((error.status === 400 || error.status === 403 || error.status === 404) && op.type === 'plot.delete'
          && /样地不存在/.test(error.message)) {
        // 目标样地已经不在了：删除目的已达成，按成功处理
        await STORE.del('outbox', op.seq);
        return;
      }
      if (error.status === 400 || error.status === 403 || error.status === 404 || error.status === 422) {
        const failed = {
          ...op,
          status: 'failed',
          error: error.message || '服务器拒绝',
          attempts: (op.attempts || 0) + 1,
        };
        await STORE.put('outbox', failed);
        S.lastError = `保存被服务器拒绝：${failed.error}`;
        S.lastErrorKind = 'failed';
        throw { stop: true, failed: true, op: failed };
      }
      S.lastError = `服务器异常（${error.status || '未知'}），稍后自动重试`;
      S.lastErrorKind = 'server';
      try {
        await STORE.put('outbox', { ...op, status: 'pending', attempts: (op.attempts || 0) + 1 });
      } catch (_) {}
      throw { stop: true, retry: true };
    }
    await withLock(() => applySuccess(op, data));
    S.lastSyncAt = new Date().toISOString();
    S.lastError = '';
    S.lastErrorKind = '';
    S.retryDelay = 2000;
  }

  /** 冲突/被拒只挡住同一个样地（或同一个槽位）上排队的操作：
   *  一处填错不该让整台设备停止上传。 */
  function opScope(op) {
    return op.type === 'slots.save' ? `slots|${op.subId}` : `plot|${op.subId}|${op.plotId}`;
  }

  function runSync(options = {}) {
    if (!S.available) return Promise.resolve();
    if (S.syncing) return S.syncPromise || Promise.resolve();
    if (!options.force && typeof navigator !== 'undefined' && navigator.onLine === false) {
      S.online = false;
      emit();
      return Promise.resolve();
    }
    if (S.authBlocked) {
      S.lastError = S.authError;
      S.lastErrorKind = 'auth';
      emit();
      return Promise.resolve();
    }
    if (!S.auth) return Promise.resolve();
    if (S.syncTimer) { clearTimeout(S.syncTimer); S.syncTimer = null; }
    S.syncing = true;
    emit();
    S.syncPromise = (async () => {
      let retry = false;
      try {
        // 先复核登录态再回放：离线期间账号可能已失效或换人，
        // 拿过期的离线身份回放会把 A 的改动写进 B 的账号
        if (S.authOffline) await revalidateAuth();
        if (S.authBlocked) {
          S.lastError = S.authError;
          S.lastErrorKind = 'auth';
          return;
        }
        // 上次进程在请求途中被杀：inflight 打回 pending，用同一 mutationId 重试（服务端幂等回放）
        const stale = await STORE.getAll('outbox');
        for (const item of stale) {
          if (item.status === 'inflight') {
            await STORE.put('outbox', { ...item, status: 'pending' });
          }
        }
        let blocked = new Set();
        const attempted = new Set();
        for (let guard = 0; guard < 2000; guard += 1) {
          const ops = (await STORE.getAll('outbox')).sort((a, b) => a.seq - b.seq);
          blocked = new Set(ops
            .filter((item) => item.status === 'conflict' || item.status === 'failed')
            .map(opScope));
          const op = ops.find((item) => item.status === 'pending' && !blocked.has(opScope(item)));
          if (!op) break;
          // 每条操作一轮里只发一次：状态没落下去（比如本地库写失败）时不再原地打转
          if (attempted.has(op.seq)) break;
          attempted.add(op.seq);
          try {
            await sendOp(op);
          } catch (signal) {
            if (signal && signal.stop) {
              // 被拒绝/冲突只挡这个样地，接着发别的；网络、401、5xx 则整轮停下等重试
              if (signal.retry || signal.auth) {
                if (signal.retry) retry = true;
                break;
              }
              continue;
            }
            // sendOp 抛出的真实异常（本地库出错、未知操作类型）：标成失败并说明原因，
            // 既不静默吞掉，也不无限重试
            const message = (signal && signal.message) || String(signal);
            try {
              await STORE.put('outbox', {
                ...op, status: 'failed', error: `本机错误：${message}`,
                attempts: (op.attempts || 0) + 1,
              });
            } catch (_) {}
            S.lastError = `同步本机出错：${message}`;
            S.lastErrorKind = 'failed';
            continue;
          }
        }
        if (blocked.size && !S.lastError) {
          S.lastError = '有冲突或被服务器拒绝的改动待处理';
          S.lastErrorKind = S.conflicts ? 'conflict' : 'failed';
        }
      } catch (error) {
        S.lastError = `同步中断：${(error && error.message) || String(error)}`;
        S.lastErrorKind = 'server';
        retry = true;
      } finally {
        S.syncing = false;
        S.syncPromise = null;
        try { await refreshCounts(); } catch (_) {}
        emit();
        if (retry) scheduleRetry();
      }
    })();
    return S.syncPromise;
  }

  async function syncNow() {
    if (!S.available) return { available: false };
    clearTimeout(S.retryTimer);
    S.retryTimer = null;
    S.retryDelay = 2000;
    if (S.authOffline) await revalidateAuth();
    await runSync({ force: true });
    return getState();
  }

  async function resolveConflict(seq, choice) {
    if (!S.available) return;
    const op = await STORE.get('outbox', seq);
    if (!op || op.status !== 'conflict') return;
    if (choice === 'local') {
      const updated = {
        ...op,
        status: 'pending',
        mutationId: CORE.newId('mut'),
        createdAt: new Date().toISOString(),
        attempts: 0,
        error: '',
        forceBaseRevision: op.conflictRevision,
        offline: !S.online,
      };
      await STORE.put('outbox', updated);
      await refreshCounts();
      emit();
      scheduleSync(60);
      return;
    }
    await withLock(async () => {
      await applyServerConflict(op);
      // 采用服务器版本后，同一个键上排队的本机改动（冲突期间继续录入的）一并丢弃：
      // 留着的话下一轮回放会把旧的本机内容再写回服务器，等于白选
      const ops = await STORE.getAll('outbox');
      for (const item of ops) {
        if (item.seq !== op.seq && item.key === op.key) await STORE.del('outbox', item.seq);
      }
      await STORE.del('outbox', op.seq);
    });
    await refreshCounts();
    emit();
    if (S.hooks && typeof S.hooks.onServerReplaced === 'function') {
      try { S.hooks.onServerReplaced(op.subId); } catch (_) {}
    }
    scheduleSync(60);
  }

  /** 放弃一条待同步操作：被服务器拒绝的直接丢；冲突的连服务器版本一起接收，
   *  否则本机留着旧内容、服务器是新的，两边一直对不上。 */
  async function discardOp(seq) {
    if (!S.available) return;
    const op = await STORE.get('outbox', seq);
    if (!op) return;
    const wasConflict = op.status === 'conflict';
    await withLock(async () => {
      if (wasConflict) await applyServerConflict(op);
      await STORE.del('outbox', seq);
    });
    await refreshCounts();
    emit();
    if (wasConflict && S.hooks && typeof S.hooks.onServerReplaced === 'function') {
      try { S.hooks.onServerReplaced(op.subId); } catch (_) {}
    }
    scheduleSync(60);
  }

  async function firstConflict() {
    if (!S.available) return null;
    const ops = await STORE.getAll('outbox');
    return ops.filter((op) => op.status === 'conflict').sort((a, b) => a.seq - b.seq)[0] || null;
  }

  async function firstFailed() {
    if (!S.available) return null;
    const ops = await STORE.getAll('outbox');
    return ops.filter((op) => op.status === 'failed').sort((a, b) => a.seq - b.seq)[0] || null;
  }

  function getState() {
    return {
      available: S.available, online: S.online, offline: !!S.authOffline,
      syncing: S.syncing, pending: S.pending, conflicts: S.conflicts, failed: S.failed,
      authBlocked: S.authBlocked, authError: S.authError,
      username: S.auth ? S.auth.username : '', lastSyncAt: S.lastSyncAt,
      lastError: S.lastError, lastErrorKind: S.lastErrorKind,
    };
  }

  const api = {
    init, checkAuth, logout, clearSnapshots,
    listProjects, getProject, getDetail, downloadPackage, prefetchAll,
    saveSurvey, saveTrack, saveSlots, addPlot, renamePlot, deletePlot,
    syncNow, resolveConflict, discardOp, firstConflict, firstFailed,
    getState, hasPendingProject, refreshCounts,
    isBundled, authUrl, loginUrl, isNativePlatform,
    apiUrl,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else global.Repo = api;
})(typeof window !== 'undefined' ? window : globalThis);
