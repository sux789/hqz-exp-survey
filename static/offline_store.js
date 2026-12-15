/* IndexedDB 封装（v1.9 离线调查）
 *
 * 库名 expsurvey-offline：
 *   meta     key          → {key, value}   登录缓存 / 设备号
 *   projects id           → 项目（元数据+参数+schema+小班摘要；offlineReady=已下载离线包）
 *   subs     id           → 小班详情（project_id 建索引，按项目批量替换）
 *   outbox   seq (自增)   → 待同步操作（先写本地再回放，见 repo.js）
 *
 * 所有方法都是 Promise；打不开 IndexedDB 时由 repo 降级为纯在线（不把界面弄崩）。
 */
(function (global) {
  'use strict';

  const DB_NAME = 'expsurvey-offline';
  const DB_VERSION = 1;
  const STORES = {
    meta: { keyPath: 'key' },
    projects: { keyPath: 'id' },
    subs: { keyPath: 'id' },
    outbox: { keyPath: 'seq', autoIncrement: true },
  };

  let dbPromise = null;

  function reqPromise(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error || new Error('IndexedDB 请求失败'));
    });
  }

  function open() {
    if (dbPromise) return dbPromise;
    dbPromise = new Promise((resolve, reject) => {
      if (!global.indexedDB) {
        reject(new Error('IndexedDB 不可用'));
        return;
      }
      let request;
      try {
        request = global.indexedDB.open(DB_NAME, DB_VERSION);
      } catch (error) {
        reject(error);
        return;
      }
      request.onupgradeneeded = () => {
        const db = request.result;
        for (const [name, options] of Object.entries(STORES)) {
          if (!db.objectStoreNames.contains(name)) db.createObjectStore(name, options);
        }
        const subs = request.transaction.objectStore('subs');
        if (!subs.indexNames.contains('projectId')) subs.createIndex('projectId', 'project_id');
      };
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => { try { db.close(); } catch (_) {} };
        resolve(db);
      };
      request.onerror = () => reject(request.error || new Error('无法打开本地数据库'));
      request.onblocked = () => reject(new Error('本地数据库被其他页面占用'));
    });
    dbPromise.catch(() => { dbPromise = null; });
    return dbPromise;
  }

  async function tx(stores, mode, fn) {
    const db = await open();
    const names = Array.isArray(stores) ? stores : [stores];
    return new Promise((resolve, reject) => {
      let transaction;
      try {
        transaction = db.transaction(names, mode);
      } catch (error) {
        reject(error);
        return;
      }
      let output;
      transaction.oncomplete = () => resolve(output);
      transaction.onerror = () => reject(transaction.error || new Error('本地数据库事务失败'));
      transaction.onabort = () => reject(transaction.error || new Error('本地数据库事务中止'));
      Promise.resolve()
        .then(() => fn(transaction, reqPromise))
        .then((result) => { output = result; })
        .catch((error) => {
          try { transaction.abort(); } catch (_) {}
          reject(error);
        });
    });
  }

  async function get(store, key) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const request = db.transaction(store, 'readonly').objectStore(store).get(key);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  async function getAll(store) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const request = db.transaction(store, 'readonly').objectStore(store).getAll();
      request.onsuccess = () => resolve(request.result || []);
      request.onerror = () => reject(request.error);
    });
  }

  async function put(store, value) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const request = db.transaction(store, 'readwrite').objectStore(store).put(value);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  async function del(store, key) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const request = db.transaction(store, 'readwrite').objectStore(store).delete(key);
      request.onsuccess = () => resolve(true);
      request.onerror = () => reject(request.error);
    });
  }

  async function clear(store) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const request = db.transaction(store, 'readwrite').objectStore(store).clear();
      request.onsuccess = () => resolve(true);
      request.onerror = () => reject(request.error);
    });
  }

  const api = { DB_NAME, STORES, open, tx, request: reqPromise, get, getAll, put, del, clear };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else global.OfflineStore = api;
})(typeof window !== 'undefined' ? window : globalThis);
