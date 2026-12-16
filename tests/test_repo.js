#!/usr/bin/env node
/* 仓库层测试（v1.9，node 直跑）
 *
 * repo.js 依赖 IndexedDB / fetch / navigator，这里用最小替身把三者接上，
 * 只验证「离线端必须成立」的行为：写锁串行、乐观锁头、冲突只挡同一块样地、
 * 在线复核、幂等头、丢弃操作。不追求替身与真 IndexedDB 完全一致。
 */
const path = require('path');
const fs = require('node:fs');

const REPO = path.resolve(__dirname, '../static/repo.js');
const CORE = require('../static/offline_core.js');

let pass = 0, fail = 0;
function ok(name, cond, detail) {
  if (cond) { pass++; console.log('  \u2705 ' + name + (detail ? '  ' + detail : '')); }
  else { fail++; console.log('  \u274c ' + name + (detail ? '  ' + detail : '')); }
}

/* ── 替身：IndexedDB ─────────────────────────────────────── */
function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function makeStore() {
  const tables = { meta: new Map(), projects: new Map(), subs: new Map(), outbox: new Map() };
  const keyOf = { meta: 'key', projects: 'id', subs: 'id', outbox: 'seq' };
  let seq = 1;

  function request(run) {
    const req = { onsuccess: null, onerror: null, result: undefined };
    queueMicrotask(() => {
      try {
        req.result = run();
        if (req.onsuccess) req.onsuccess();
      } catch (error) {
        req.error = error;
        if (req.onerror) req.onerror();
      }
    });
    return req;
  }

  function reqPromise(req) {
    return new Promise((resolve, reject) => {
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error || new Error('本地数据库请求失败'));
    });
  }

  function objectStore(name) {
    const table = tables[name];
    const key = keyOf[name];
    return {
      get: (value) => request(() => clone(table.get(value))),
      getAll: () => request(() => [...table.values()].map(clone)),
      put: (value) => request(() => {
        const record = { ...value };
        if (name === 'outbox' && record.seq == null) record.seq = seq++;
        table.set(record[key], record);
        return record[key];
      }),
      delete: (value) => request(() => { table.delete(value); }),
      clear: () => request(() => { table.clear(); }),
      index: () => ({
        getAllKeys: (value) => request(() => [...table.values()]
          .filter((row) => row.project_id === value).map((row) => row[key])),
      }),
    };
  }

  async function tx(names, mode, fn) {
    const list = Array.isArray(names) ? names : [names];
    return fn({ objectStore: (name) => {
      if (!list.includes(name)) throw new Error(`事务外访问 ${name}`);
      return objectStore(name);
    } }, reqPromise);
  }

  return {
    tables,
    open: async () => true,
    tx,
    request: reqPromise,
    get: async (store, key) => clone(tables[store].get(key)),
    getAll: async (store) => [...tables[store].values()].map(clone),
    put: async (store, value) => reqPromise(objectStore(store).put(value)),
    del: async (store, key) => { tables[store].delete(key); },
    clear: async (store) => { tables[store].clear(); },
  };
}

/* ── 替身：fetch ─────────────────────────────────────────── */
function makeFetch(routes) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const method = (init.method || 'GET').toUpperCase();
    const headers = init.headers || {};
    calls.push({ url, method, headers, body: init.body });
    const handler = routes[`${method} ${url}`] || routes['*'];
    if (!handler) throw new Error(`未预期的请求 ${method} ${url}`);
    const result = typeof handler === 'function' ? await handler({ url, method, headers }) : handler;
    if (result.network) throw new Error('网络不可用');
    const status = result.status || 200;
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: { get: (name) => (String(name).toLowerCase() === 'content-type' ? 'application/json' : '') },
      json: async () => result.body,
      text: async () => JSON.stringify(result.body),
    };
  };
  return calls;
}

/* ── 夹具 ────────────────────────────────────────────────── */
const PROJECT_ID = 'p1';
const SUB_ID = 11;
const SCHEMA = {
  diameters: [6, 8],
  species: { 云南松: { a: 1, b: 1, c: 1 }, 其他阔叶: { a: 1, b: 1, c: 1 } },
  area_factor: 15,
};
const PARAMS = { has_track: true, has_photo: true };

function survey(count) {
  return { trees: { 云南松: { 6: { height: 8, count } } }, cut: { 6: 0 } };
}

function makePlot(id, no, revision = 1) {
  return {
    id, subcompartment_id: SUB_ID, plot_no: no, survey: survey(1),
    summary: { plot_count: 1 }, has_survey: true, track: [], track_distance: 0,
    photos: [], photo_count: 0, revision, client_uuid: '',
  };
}

function seed(store, options = {}) {
  store.tables.projects.set(PROJECT_ID, {
    id: PROJECT_ID, filename: 'x.xlsx', uploaded_at: '2026-01-01', revision: 1,
    offlineReady: true, schema: SCHEMA, params: PARAMS,
    subcompartments: [{
      id: SUB_ID, fields: { number: 'XP-01' }, uid: 'XP-01', has_survey: true,
      plots: [{ id: 1, plot_no: '1', has_survey: true }, { id: 2, plot_no: '2', has_survey: true }],
    }],
  });
  store.tables.subs.set(SUB_ID, {
    id: SUB_ID, project_id: PROJECT_ID, revision: 3, fields: { number: 'XP-01' }, uid: 'XP-01',
    species: [{ name: '云南松', coefficient: 9 }, { name: '其他阔叶', coefficient: 1 }],
    slots: ['云南松', '其他阔叶', null],
    slot_candidates: ['云南松', '其他阔叶'],
    slot_species: [{ name: '云南松', coefficient: 9 }, { name: '其他阔叶', coefficient: 1 }],
    plots: [makePlot(1, '1'), makePlot(2, '2')],
  });
  store.tables.meta.set('auth', {
    key: 'auth',
    value: {
      username: 'worker', display_name: '调查员', role: options.role || 'user',
      is_admin: !!options.is_admin, verified_at: new Date().toISOString(),
      login_url: '', logout_url: '/forest/logout',
    },
  });
}

function makeOp(overrides) {
  return {
    type: 'survey.save', key: `survey|${SUB_ID}|1`, projectId: PROJECT_ID, subId: SUB_ID,
    plotId: 1, payload: survey(3), baseRevision: 1, mutationId: 'mut-seed',
    createdAt: new Date().toISOString(), status: 'pending', attempts: 0, offline: true,
    ...overrides,
  };
}

async function fresh(options = {}) {
  const store = makeStore();
  seed(store, options);
  globalThis.OfflineCore = CORE;
  globalThis.OfflineStore = store;
  globalThis.indexedDB = {};
  // 关掉自动同步（定时器会跨用例串台），用例里一律用 syncNow() 强制跑
  Object.defineProperty(globalThis, 'navigator', {
    value: { onLine: false }, configurable: true, writable: true,
  });
  delete require.cache[require.resolve(REPO)];
  const repo = require(REPO);
  await repo.init();
  return { repo, store };
}

function outbox(store) {
  return [...store.tables.outbox.values()];
}

(async () => {
  console.log('=== A. 本地写入与回放 ===');
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({
      'GET /api/me': { body: { user: 'worker', display_name: '调查员', role: 'user', is_admin: false } },
      [`PUT /api/subcompartments/${SUB_ID}/plots/1/survey`]: {
        body: { plot_id: 1, survey: survey(5), summary: { plot_count: 5 }, has_survey: true, revision: 2, sub_revision: 4, project_revision: 1 },
      },
    });
    await repo.checkAuth();
    const saved = await repo.saveSurvey(SUB_ID, 1, survey(5));
    ok('A1 本地保存先入 Outbox', saved.queued === true && outbox(store).length === 1
      && outbox(store)[0].status === 'pending');
    const state = await repo.syncNow();
    const put = calls.find((call) => call.method === 'PUT');
    ok('A2 回放带乐观锁与幂等头',
      put.headers['X-Base-Revision'] === '1' && !!put.headers['X-Client-Mutation-Id']);
    ok('A3 成功后清空 Outbox 并更新本地版本',
      outbox(store).length === 0 && state.pending === 0
      && store.tables.subs.get(SUB_ID).plots[0].revision === 2);
  }

  console.log('\n=== B. 临时样地与版本号保护 ===');
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({
      'GET /api/me': { body: { user: 'worker' } },
      [`POST /api/subcompartments/${SUB_ID}/plots`]: {
        status: 201,
        body: { plot: { ...makePlot(9, '3', 1), client_uuid: 'plot-x' }, sub_revision: 4, project_revision: 1 },
      },
      [`PUT /api/subcompartments/${SUB_ID}/plots/9/survey`]: {
        body: { plot_id: 9, survey: survey(2), summary: null, has_survey: true, revision: 2, sub_revision: 5, project_revision: 1 },
      },
    });
    await repo.checkAuth();
    const added = await repo.addPlot(SUB_ID, '3');
    ok('B1 离线新样地是负数临时 id', added.plot.id < 0 && added.plot.client_uuid);
    await repo.saveSurvey(SUB_ID, added.plot.id, survey(2));
    await repo.syncNow();
    const ids = store.tables.subs.get(SUB_ID).plots.map((plot) => plot.id);
    ok('B2 回放后临时 id 换成服务器 id', ids.includes(9) && !ids.some((id) => id < 0));
    const put = calls.find((call) => call.method === 'PUT');
    ok('B3 新增同步后，样地保存带上服务器版本号',
      put && put.headers['X-Base-Revision'] === '1');
  }
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({
      'GET /api/me': { body: { user: 'worker' } },
      [`PUT /api/subcompartments/${SUB_ID}/plots/77/survey`]: {
        body: { plot_id: 77, survey: survey(3), summary: null, has_survey: true, revision: 1, sub_revision: 4, project_revision: 1 },
      },
    });
    await repo.checkAuth();
    // 版本号 0（还没上服务器的样地）不能当乐观锁发出去，否则服务端直接判 400
    await store.put('outbox', makeOp({ plotId: 77, key: `survey|${SUB_ID}|77`, baseRevision: 0 }));
    await repo.syncNow();
    const put = calls.find((call) => call.method === 'PUT');
    ok('B4 版本号 <1 时不发 X-Base-Revision', put && put.headers['X-Base-Revision'] === undefined);
  }

  console.log('\n=== C. 冲突/被拒只挡同一块样地 ===');
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({
      'GET /api/me': { body: { user: 'worker' } },
      [`PUT /api/subcompartments/${SUB_ID}/plots/2/survey`]: {
        body: { plot_id: 2, survey: survey(4), summary: null, has_survey: true, revision: 2, sub_revision: 4, project_revision: 1 },
      },
    });
    await repo.checkAuth();
    await store.put('outbox', makeOp({ status: 'failed', error: '服务器拒绝', key: `survey|${SUB_ID}|1` }));
    await store.put('outbox', makeOp({ plotId: 2, key: `survey|${SUB_ID}|2`, mutationId: 'mut-2' }));
    const state = await repo.syncNow();
    const puts = calls.filter((call) => call.method === 'PUT');
    ok('C1 被拒的样地不挡别的样地', puts.length === 1 && puts[0].url.endsWith('/plots/2/survey'));
    ok('C2 被拒的那条原样保留', outbox(store).some((op) => op.status === 'failed') && state.failed === 1);
  }

  console.log('\n=== D. 详情在线复核 ===');
  {
    const { repo, store } = await fresh();
    makeFetch({
      'GET /api/me': { body: { user: 'worker' } },
      [`GET /api/subcompartments/${SUB_ID}`]: {
        body: {
          id: SUB_ID, project_id: PROJECT_ID, revision: 6, fields: { number: 'XP-01' }, uid: 'XP-01',
          species: [{ name: '云南松', coefficient: 9 }], slots: ['云南松', null, null],
          slot_candidates: ['云南松', '其他阔叶'], slot_species: [],
          schema: SCHEMA, params: PARAMS, plots: [makePlot(1, '1', 4), makePlot(2, '2', 4)],
        },
      },
    });
    await repo.checkAuth();
    const fresh1 = await repo.getDetail(SUB_ID);
    ok('D1 没有未同步改动时以服务器为准',
      fresh1.plots[0].revision === 4 && store.tables.subs.get(SUB_ID).plots[0].revision === 4);
    await store.put('outbox', makeOp({ status: 'pending' }));
    const local = await repo.getDetail(SUB_ID);
    ok('D2 有未同步改动时用本机数据', local.plots[0].revision === 4
      && store.tables.subs.get(SUB_ID).plots[0].revision === 4);
  }

  console.log('\n=== E. 写锁串行 ===');
  {
    const { repo, store } = await fresh();
    makeFetch({ 'GET /api/me': { body: { user: 'worker' } } });
    await repo.checkAuth();
    await Promise.all([
      repo.saveSurvey(SUB_ID, 1, survey(11)),
      repo.saveSurvey(SUB_ID, 1, survey(22)),
    ]);
    const sub = store.tables.subs.get(SUB_ID);
    const ops = outbox(store);
    ok('E1 并发保存不丢写、Outbox 只留一条',
      ops.length === 1 && sub.plots[0].survey.trees['云南松']['6'].count === 22
      && ops[0].payload.trees['云南松']['6'].count === 22);
  }

  console.log('\n=== F. 冲突拍板与丢弃 ===');
  {
    const { repo, store } = await fresh();
    makeFetch({ 'GET /api/me': { body: { user: 'worker' } } });
    await repo.checkAuth();
    const server = { ...makePlot(1, '1', 7), survey: survey(9), summary: { plot_count: 9 } };
    const conflict = await store.put('outbox', makeOp({
      status: 'conflict', error: '服务器已更新', conflictServer: server,
      conflictRevision: 7, conflictSubRevision: 5, conflictProjectRevision: 1,
    }));
    await store.put('outbox', makeOp({ key: `survey|${SUB_ID}|1`, mutationId: 'mut-newer' }));
    await store.put('outbox', makeOp({ plotId: 2, key: `survey|${SUB_ID}|2`, mutationId: 'mut-other' }));
    await repo.resolveConflict(conflict, 'server');
    const keys = outbox(store).map((op) => op.key);
    ok('F1 采用服务器版本后同键排队项一并丢弃',
      !keys.includes(`survey|${SUB_ID}|1`) && keys.includes(`survey|${SUB_ID}|2`));
    const plot = store.tables.subs.get(SUB_ID).plots.find((item) => item.id === 1);
    ok('F2 本机换成服务器数据（含汇总）',
      plot.survey.trees['云南松']['6'].count === 9 && plot.summary.plot_count === 9);
    const failed = await store.put('outbox', makeOp({ status: 'failed', key: `survey|${SUB_ID}|2`, plotId: 2 }));
    await repo.discardOp(failed);
    ok('F3 放弃被拒项后不再占用 Outbox',
      !outbox(store).some((op) => op.seq === failed));
  }

  console.log('\n=== G. 离线身份与回放前复核 ===');
  {
    const { repo } = await fresh({ is_admin: true, role: 'admin' });
    makeFetch({ 'GET /api/me': { network: true } });
    const result = await repo.checkAuth();
    ok('G1 离线身份不带管理员标记',
      result.offline === true && result.me.is_admin === false && result.me.role === 'user');
  }
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({ 'GET /api/me': { network: true } });
    await repo.checkAuth();
    await store.put('outbox', makeOp());
    makeFetch({
      'GET /api/me': { body: { user: 'other' } },
      [`PUT /api/subcompartments/${SUB_ID}/plots/1/survey`]: { body: { revision: 2, sub_revision: 4, project_revision: 1, survey: survey(3), summary: null, has_survey: true } },
    });
    const state = await repo.syncNow();
    ok('G2 换号且有未同步改动时先拦下、不回放',
      state.authBlocked === true && !calls.some((call) => call.method === 'PUT')
      && outbox(store).length === 1);
  }
  {
    const { repo, store } = await fresh();
    makeFetch({ 'GET /api/me': { network: true } });
    await repo.checkAuth();
    await store.put('outbox', makeOp());
    const calls = makeFetch({
      'GET /api/me': { body: { user: null } },
      [`PUT /api/subcompartments/${SUB_ID}/plots/1/survey`]: { body: { revision: 2, sub_revision: 4, project_revision: 1, survey: survey(3), summary: null, has_survey: true } },
    });
    const state = await repo.syncNow();
    ok('G3 会话失效时退出离线态且保留改动',
      state.offline === false && state.lastErrorKind === 'auth'
      && !calls.some((call) => call.method === 'PUT') && outbox(store).length === 1);
  }

  console.log('\n=== H. 路由给的字符串 id（#/sub/11、data-sub-id） ===');
  {
    const { repo, store } = await fresh();
    makeFetch({ 'GET /api/me': { network: true } });
    await repo.checkAuth();
    let detail = null;
    let error = '';
    try { detail = await repo.getDetail(String(SUB_ID)); } catch (e) { error = e.message; }
    ok('H1 离线用字符串小班 id 也能打开本机包',
      !!detail && detail.id === SUB_ID && !!detail.schema, error);
    let added = null;
    error = '';
    try { added = await repo.addPlot(String(SUB_ID), '3'); } catch (e) { error = e.message; }
    ok('H2 离线用字符串小班 id 也能新增样地', !!added && added.plot.id < 0, error);
    await repo.saveSurvey(String(SUB_ID), '1', survey(5));
    const op = outbox(store)[outbox(store).length - 1];
    ok('H3 待同步键统一用数字 id（不会和数字入口撞成两条）',
      op.subId === SUB_ID && op.plotId === 1 && op.key === `survey|${SUB_ID}|1`);
  }
  {
    const { repo, store } = await fresh();
    const calls = makeFetch({
      'GET /api/me': { body: { user: 'worker' } },
      [`GET /api/subcompartments/${SUB_ID}`]: {
        body: {
          id: SUB_ID, project_id: PROJECT_ID, revision: 9, fields: { number: 'XP-01' }, uid: 'XP-01',
          species: [{ name: '云南松', coefficient: 9 }], slots: ['云南松', null, null],
          slot_candidates: ['云南松', '其他阔叶'], slot_species: [],
          schema: SCHEMA, params: PARAMS, plots: [makePlot(1, '1', 9)],
        },
      },
    });
    await repo.checkAuth();
    await store.put('outbox', makeOp({ status: 'pending' }));
    const detail = await repo.getDetail(String(SUB_ID));
    ok('H4 有未同步改动时字符串 id 也不会被服务器版本覆盖',
      detail.plots[0].revision === 1
      && !calls.some((call) => call.method === 'GET' && call.url.includes('/api/subcompartments/')));
  }

  console.log('\n=== I. 路由与仓库层的 id 约定 ===');
  {
    const appSource = fs.readFileSync(path.resolve(__dirname, '../static/app.js'), 'utf8');
    const literal = (appSource.match(/const subMatch = hash\.match\((\/.*\/)\);/) || [])[1];
    const regex = literal ? new Function(`return ${literal}`)() : null;
    ok('I1 路由接受负数临时样地号（离线新增的样地）',
      !!regex && regex.test('#/sub/4397') && regex.test('#/sub/4397/3714') && regex.test('#/sub/4397/-2'));
    ok('I2 路由不接受非法小班号',
      !!regex && !regex.test('#/sub/abc') && !regex.test('#/sub/4397/1/2'));
  }

  console.log(`\n通过 ${pass} / 失败 ${fail}`);
  process.exit(fail ? 1 : 0);
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
