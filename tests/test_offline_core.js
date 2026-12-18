#!/usr/bin/env node
/* 离线调查纯逻辑测试（v1.9，node 直跑）
 * 覆盖 static/offline_core.js：样地号规则、本地校验、槽位重排、轨迹清洗、GPX 生成。
 */
const C = require('../static/offline_core.js');

let pass = 0, fail = 0;
function ok(name, cond, detail) {
  if (cond) { pass++; console.log('  \u2705 ' + name + (detail ? '  ' + detail : '')); }
  else { fail++; console.log('  \u274c ' + name + (detail ? '  ' + detail : '')); }
}
function throws(name, fn, pattern) {
  try { fn(); fail++; console.log('  \u274c ' + name + '  未抛错'); }
  catch (error) {
    const good = !pattern || pattern.test(error.message);
    if (good) { pass++; console.log('  \u2705 ' + name); }
    else { fail++; console.log('  \u274c ' + name + '  ' + error.message); }
  }
}

console.log('=== A. 样地号 ===');
ok('A1 默认下一号：max(数字)+1', C.nextPlotNo([{ plot_no: '1' }, { plot_no: '3' }]) === '4');
ok('A2 没有数字号按数量+1并避让', C.nextPlotNo([{ plot_no: 'A' }]) === '2');
ok('A3 非纯数字不参与 max', C.nextPlotNo([{ plot_no: '2' }, { plot_no: '2-1' }]) === '3');
ok('A4 去空白', C.cleanPlotNo('  7 ') === '7');
throws('A5 空抛错', () => C.cleanPlotNo('  '), /不能为空/);
throws('A6 超 20 字抛错', () => C.cleanPlotNo('x'.repeat(21)), /20/);

console.log('\n=== B. 调查数据校验 ===');
const schema = {
  diameters: [6, 8],
  species: { 云南松: { a: 1, b: 1, c: 1 }, 其他阔叶: { a: 1, b: 1, c: 1 } },
};
ok('B1 合法数据通过', C.validateSurvey({ trees: { 云南松: { 6: { height: 8, count: 2 } } }, cut: { 6: 1 } }, schema) === null);
ok('B2 未知树种报错', /没有材积公式/.test(C.validateSurvey({ trees: { 未知: {} }, cut: {} }, schema)));
ok('B3 非法径阶报错', /固定范围/.test(C.validateSurvey({ trees: { 云南松: { 10: { height: 8, count: 1 } } }, cut: {} }, schema)));
ok('B4 株数必须整数', /整数/.test(C.validateSurvey({ trees: { 云南松: { 6: { height: 8, count: 1.5 } } }, cut: {} }, schema)));
ok('B5 株数不能为负', /整数/.test(C.validateSurvey({ trees: {}, cut: { 6: -1 } }, schema)));
ok('B6 树高可为空', C.validateSurvey({ trees: { 云南松: { 6: { height: null, count: 0 } } }, cut: {} }, schema) === null);
ok('B7 树高非数字报错', /树高/.test(C.validateSurvey({ trees: { 云南松: { 6: { height: 'abc', count: 0 } } }, cut: {} }, schema)));
ok('B8 缺 trees/cut 报错', /格式不正确/.test(C.validateSurvey({ trees: null, cut: {} }, schema)));
ok('B9 树高 1 位小数通过', C.validateSurvey({ trees: { 云南松: { 6: { height: 3.5, count: 1 } } }, cut: {} }, schema) === null);
ok('B10 树高超过 1 位小数报错', /1 位小数/.test(C.validateSurvey({ trees: { 云南松: { 6: { height: 3.55, count: 1 } } }, cut: {} }, schema)));
ok('B11 树高四舍五入（3.55→3.6 / 3.44→3.4 / 8→8）',
  C.roundHeight(3.55) === 3.6 && C.roundHeight(3.44) === 3.4 && C.roundHeight(8) === 8);

console.log('\n=== C. 槽位 ===');
ok('C1 合法槽位（含空槽）', JSON.stringify(C.validateSlots([null, '其他阔叶', '云南松'], ['云南松', '其他阔叶'])) === JSON.stringify([null, '其他阔叶', '云南松']));
throws('C2 少于 3 项', () => C.validateSlots(['云南松'], ['云南松', '其他阔叶']), /至少 3 项/);
throws('C3 候选之外', () => C.validateSlots(['云南松', '油杉', null], ['云南松', '其他阔叶']), /不在本小班/);
throws('C4 重复占槽', () => C.validateSlots(['云南松', '云南松', null], ['云南松', '其他阔叶']), /两个槽位/);
throws('C5 槽位超过候选上限', () => C.validateSlots([null, null, null, null], ['云南松', '其他阔叶']), /上限/);
const applied = C.applySlots([null, '其他阔叶', '油杉'], {
  slot_candidates: ['云南松', '其他阔叶', '油杉'],
  slot_species: [{ name: '云南松', coefficient: 9 }, { name: '其他阔叶', coefficient: 1 }, { name: '油杉', coefficient: null }],
});
ok('C6 换槽保留系数并重排', applied.species.map((item) => item.name).join(',') === '其他阔叶,油杉'
  && applied.species[0].coefficient === 1 && applied.species[1].coefficient === null);

console.log('\n=== D. 填充判断与轨迹 ===');
ok('D1 空调查未填', C.surveyFilled({ trees: { 云南松: { 6: { height: null, count: 0 } } }, cut: {} }) === false);
ok('D2 有树高即已填', C.surveyFilled({ trees: { 云南松: { 6: { height: 3, count: 0 } } }, cut: {} }) === true);
const pts = C.cleanTrackPoints([{ lat: 24.1, lng: 102.1, timestamp: 1700000000000, accuracy: 5 },
  { lat: 24.1001, lng: 102.1001, timestamp: 1700000001000 }]);
ok('D3 轨迹点清洗', pts.length === 2 && pts[0].accuracy === 5 && pts[1].accuracy === null);
throws('D4 坐标越界', () => C.cleanTrackPoints([{ lat: 91, lng: 0, timestamp: 1 }]), /超出范围/);
throws('D5 缺时间', () => C.cleanTrackPoints([{ lat: 24, lng: 102 }]), /缺少有效坐标/);
ok('D6 球面距离 > 0', C.haversineDistance(pts) > 10 && C.haversineDistance(pts) < 30);

console.log('\n=== E. GPX 离线生成 ===');
const gpx = C.buildGpx({ number: 'XP&01' }, { plot_no: '2' }, pts);
ok('E1 含 gpx 1.1 与命名空间', gpx.includes('version="1.1"') && gpx.includes('http://www.topografix.com/GPX/1/1'));
ok('E2 轨迹名与 XML 转义', gpx.includes('<name>轨迹_XP&amp;01-2</name>'));
ok('E3 两个 trkpt 与 time', (gpx.match(/<trkpt /g) || []).length === 2 && gpx.includes('2023-11-14T22:13:20.000Z'));
ok('E4 坐标取数值', gpx.includes('lat="24.1" lon="102.1"'));

console.log(`\n通过 ${pass} / 失败 ${fail}`);
process.exit(fail ? 1 : 0);
