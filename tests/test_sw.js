#!/usr/bin/env node
/* 离线外壳测试（node 直跑，无依赖）
 * 覆盖 static/sw.js：预缓存清单必须与 templates/index.html 的引用一致（漏一个就断网打不开），
 * 接口与后台不得进缓存，版本号占位符必须由 app.py 注入。
 */
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const swSource = fs.readFileSync(path.join(root, 'static', 'sw.js'), 'utf8');
const indexHtml = fs.readFileSync(path.join(root, 'templates', 'index.html'), 'utf8');
const appPy = fs.readFileSync(path.join(root, 'app.py'), 'utf8');
const buildWww = fs.readFileSync(path.join(root, 'tools', 'build_www.py'), 'utf8');

let pass = 0, fail = 0;
function ok(name, cond, detail) {
  if (cond) { pass++; console.log('  \u2705 ' + name + (detail ? '  ' + detail : '')); }
  else { fail++; console.log('  \u274c ' + name + (detail ? '  ' + detail : '')); }
}

console.log('=== A. 语法与结构 ===');
let syntaxError = '';
try { new vm.Script(swSource, { filename: 'sw.js' }); } catch (error) { syntaxError = error.message; }
ok('A1 sw.js 语法可编译', !syntaxError, syntaxError);
ok('A2 版本号用占位符（由 app.py 注入）', swSource.includes("'__ASSET_VERSION__'") && !/const VERSION = 'v\d/.test(swSource));
ok('A3 app.py 的 /sw.js 路由注入版本且不缓存', /@bp\.get\("\/sw\.js"\)/.test(appPy)
  && appPy.includes('source.replace("__ASSET_VERSION__", ASSET_VERSION)')
  && /"Cache-Control"\]\s*=\s*"no-store"/.test(appPy));
ok('A4 内置页不打包 sw.js', /ignore_patterns\([^)]*"sw\.js"/.test(buildWww));

console.log('\n=== B. 预缓存清单与页面引用一致 ===');
const referenced = [...indexHtml.matchAll(
  /url_for\('static',\s*filename='([^']+)'(?:\s*,\s*v=asset_version)?\)/g,
)].map((match) => (match[0].includes('v=asset_version') ? `static/${match[1]}?v=${'${VERSION}'}` : `static/${match[1]}`));
ok('B1 页面确实引用了静态资源', referenced.length >= 8, `${referenced.length} 个`);
const assetsBlock = (swSource.match(/const ASSETS = \[([\s\S]*?)\];/) || [])[1] || '';
const listed = [...assetsBlock.matchAll(/'([^']+)'|`([^`]+)`/g)].map((m) => m[1] || m[2]);
const missing = referenced.filter((name) => !listed.includes(name));
ok('B2 页面引用的资源都在预缓存清单里', missing.length === 0, missing.join(', '));
const extra = listed.filter((name) => !referenced.includes(name));
ok('B3 清单里没有页面用不到的资源', extra.length === 0, extra.join(', '));
ok('B4 清单里的文件都存在', listed.every((name) => {
  const file = name.split('?')[0];
  return fs.existsSync(path.join(root, file)) || fs.existsSync(path.join(root, 'www', file));
}));

console.log('\n=== C. 不该缓存的绝不缓存 ===');
ok('C1 接口请求不拦截', /url\.pathname\.startsWith\(`\$\{ROOT_PATH\}api\/`\)\)\s*return;/.test(swSource));
ok('C2 只处理 GET', /request\.method !== 'GET'\) return;/.test(swSource));
ok('C3 只管本应用作用域', /url\.pathname\.startsWith\(ROOT_PATH\)\) return;/.test(swSource));
ok('C4 外域（底图瓦片/门户）不拦截', /url\.origin !== self\.location\.origin\) return;/.test(swSource));
ok('C5 后台页不做外壳回退', /if \(isShellPath\(url\)\) event\.respondWith\(shellResponse\(request\)\);/.test(swSource));
ok('C6 导航超时回退缓存', /NAV_TIMEOUT_MS/.test(swSource) && /cache\.match\(SHELL_URL\)/.test(swSource));
ok('C7 未登录的 302 不当外壳存', /response\.redirected/.test(swSource));
ok('C8 旧版本缓存会清掉', /name\.startsWith\(CACHE_PREFIX\) && name !== CACHE/.test(swSource));

console.log(`\n通过 ${pass} / 失败 ${fail}`);
process.exit(fail ? 1 : 0);
