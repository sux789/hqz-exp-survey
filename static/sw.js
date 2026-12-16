/* 离线外壳（浏览器端）：断网也能把页面打开，数据仍走 IndexedDB（Repo），联网后同步。
 *
 * 只缓存「页面外壳」：应用根 HTML + index.html 引用的静态资源。
 * /api/、/photos/、管理后台、门户登录一律不拦也不缓存——缓存接口会把旧数据当成新数据。
 * 版本号由 app.py 的 /sw.js 路由注入（与 ASSET_VERSION 同步）：发版后浏览器装新 SW、
 * 建新缓存、删旧缓存，不会拿旧 app.js 配新页面。
 */
const VERSION = '__ASSET_VERSION__';
const CACHE_PREFIX = 'exp-survey-shell-';
const CACHE = `${CACHE_PREFIX}${VERSION}`;
// 脚本路径决定作用域：/exp-survey/sw.js → /exp-survey/
const SCOPE = new URL(self.registration.scope);
const ROOT_PATH = SCOPE.pathname;
const SHELL_URL = SCOPE.href;
const NAV_TIMEOUT_MS = 3000;

// 与 templates/index.html 的引用保持一致（tests/test_sw.js 会核对，漏一个就断网打不开）
const ASSETS = [
  'static/vendor/leaflet.css',
  `static/style.css?v=${VERSION}`,
  'static/vendor/leaflet.js',
  `static/vendor/piexif.js?v=${VERSION}`,
  `static/photo_exif.js?v=${VERSION}`,
  `static/photo_tpl.js?v=${VERSION}`,
  `static/offline_core.js?v=${VERSION}`,
  `static/offline_store.js?v=${VERSION}`,
  `static/repo.js?v=${VERSION}`,
  `static/app.js?v=${VERSION}`,
];

function isShellPath(url) {
  return url.pathname === ROOT_PATH;
}

function isShellAsset(url) {
  return ASSETS.some((name) => new URL(name, SCOPE).href === url.href);
}

async function cacheShell(cache) {
  try {
    const response = await fetch(SHELL_URL, { credentials: 'include', cache: 'no-store' });
    // 未登录时是 302 到门户：redirected 的响应不能当外壳存
    if (response.ok && !response.redirected) await cache.put(SHELL_URL, response);
  } catch (_) { /* 离线或未登录：等页面下次在线时再补 */ }
}

async function shellResponse(request) {
  const cache = await caches.open(CACHE);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), NAV_TIMEOUT_MS);
  try {
    // 导航请求不能带 init（Request 构造会抛），所以按 URL 重新发一次同源请求
    const response = await fetch(request.url, {
      credentials: 'include', cache: 'no-store', signal: controller.signal,
    });
    if (response.redirected) return Response.redirect(response.url, 302);
    if (response.ok) await cache.put(SHELL_URL, response.clone());
    return response;
  } catch (error) {
    const cached = await cache.match(SHELL_URL);
    if (cached) return cached;
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function assetResponse(request) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) await cache.put(request, response.clone());
  return response;
}

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    // 资源必须全部拿到才接管：半套缓存断网时更难排查
    await cache.addAll(ASSETS.map((name) => new Request(new URL(name, SCOPE).href, { cache: 'reload' })));
    await cacheShell(cache);
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names
      .filter((name) => name.startsWith(CACHE_PREFIX) && name !== CACHE)
      .map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener('message', (event) => {
  if (!event.data || event.data.type !== 'ENSURE_SHELL') return;
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    if (!(await cache.match(SHELL_URL))) await cacheShell(cache);
  })());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (!url.pathname.startsWith(ROOT_PATH)) return;
  if (url.pathname.startsWith(`${ROOT_PATH}api/`)) return;
  if (request.mode === 'navigate') {
    if (isShellPath(url)) event.respondWith(shellResponse(request));
    return;
  }
  if (isShellAsset(url)) event.respondWith(assetResponse(request));
});
