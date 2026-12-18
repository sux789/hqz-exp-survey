/* 离线调查纯逻辑（v1.9）
 *
 * 不碰 DOM / IndexedDB：浏览器里挂在 window.OfflineCore，node 里 module.exports，
 * tests/test_offline_core.js 可直接跑断言（同 photo_tpl.js 的做法）。
 *
 * 这里只放「离线时必须在端侧复刻/独立完成」的规则：
 *   · 样地号清洗与默认下一号（与 app.py clean_plot_no / next_plot_no 同口径）
 *   · 调查数据本地校验（数字范围、整数、径阶/树种白名单；服务端仍是最终裁判）
 *   · 槽位校验与 species 重排（C23；服务端 get 详情已固化槽位，端侧只在改槽位时复刻）
 *   · GPX 生成（离线导出，与 app.py plot_gpx 同结构）
 *   · 轨迹点清洗（与 app.py clean_track_points 同口径）、球面距离
 */
(function (global) {
  'use strict';

  const OFFLINE_TTL_MS = 14 * 24 * 3600 * 1000;   // 离线登录有效期：14 天
  const SLOT_COUNT = 3;
  const MAX_NUM = 1000000;

  function newId(prefix) {
    const rand = () => Math.random().toString(16).slice(2, 10).padEnd(8, '0');
    return `${prefix || 'id'}-${Date.now().toString(36)}-${rand()}${rand()}`;
  }

  function cleanPlotNo(value) {
    const text = String(value == null ? '' : value).trim();
    if (!text) throw new Error('样地号不能为空');
    if (text.length > 20) throw new Error('样地号最多 20 个字符');
    for (let i = 0; i < text.length; i += 1) {
      if (text.charCodeAt(i) < 32) throw new Error('样地号不能包含换行等控制字符');
    }
    return text;
  }

  function nextPlotNo(plots) {
    const numbers = (plots || []).map((plot) => String(plot.plot_no));
    const numeric = numbers.filter((text) => /^\d+$/.test(text)).map((text) => parseInt(text, 10));
    let candidate = numeric.length ? Math.max(...numeric) + 1 : numbers.length + 1;
    while (numbers.includes(String(candidate))) candidate += 1;
    return String(candidate);
  }

  function badNumber(value) {
    return typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > MAX_NUM;
  }

  /** 树高精度（v1.9.3）：调查页树高只保留 1 位小数，输入即四舍五入（3.55 → 3.6）。
   *  用 `${value}e1` 避免 3.55*10=35.499999… 的浮点误差把 3.55 舍成 3.5。 */
  function roundHeight(value) {
    return Math.round(Number(`${value}e1`)) / 10;
  }

  /** 本地入口校验；返回 null 表示通过，否则返回给用户看的中文错误（服务端仍会再审一次）。 */
  function validateSurvey(survey, schema) {
    if (!survey || typeof survey !== 'object' || Array.isArray(survey)) return '调查数据格式不正确';
    const trees = survey.trees;
    const cut = survey.cut;
    if (!trees || typeof trees !== 'object' || Array.isArray(trees)
        || !cut || typeof cut !== 'object' || Array.isArray(cut)) return '调查数据格式不正确';
    if (!schema || !Array.isArray(schema.diameters) || !schema.species) return '项目结构不完整';
    const speciesNames = Object.keys(schema.species);
    const known = new Set(speciesNames);
    const diameters = schema.diameters.map(String);
    const diameterSet = new Set(diameters);
    for (const name of Object.keys(trees)) {
      if (!known.has(name)) return `调查数据包含样地表里没有材积公式的树种：${name}`;
      const rows = trees[name];
      if (!rows || typeof rows !== 'object' || Array.isArray(rows)) return `${name} 的数据格式不正确`;
      for (const dbh of Object.keys(rows)) {
        if (!diameterSet.has(String(dbh))) return `${name} 的胸径项 ${dbh} 不在固定范围内`;
        const values = rows[dbh];
        if (!values || typeof values !== 'object' || Array.isArray(values)) {
          return `${name} ${dbh}cm 数据格式不正确`;
        }
        if (values.height !== null && values.height !== undefined && values.height !== '') {
          const height = Number(values.height);
          if (badNumber(height)) return `${name} ${dbh}cm 树高必须在 0 到 ${MAX_NUM} 之间`;
          if (Math.abs(height * 10 - Math.round(height * 10)) > 1e-9) {
            return `${name} ${dbh}cm 树高最多保留 1 位小数`;
          }
        }
        const count = values.count == null || values.count === '' ? 0 : values.count;
        if (typeof count !== 'number' || !Number.isFinite(count) || count < 0 || count > MAX_NUM
            || !Number.isInteger(count)) {
          return `${name} ${dbh}cm 株数必须是 0 到 ${MAX_NUM} 之间的整数`;
        }
      }
    }
    for (const dbh of Object.keys(cut)) {
      if (!diameterSet.has(String(dbh))) return `采伐株数包含固定范围外的胸径项：${dbh}`;
      const count = cut[dbh] == null || cut[dbh] === '' ? 0 : cut[dbh];
      if (typeof count !== 'number' || !Number.isFinite(count) || count < 0 || count > MAX_NUM
          || !Number.isInteger(count)) {
        return `采伐 ${dbh}cm 株数必须是 0 到 ${MAX_NUM} 之间的整数`;
      }
    }
    return null;
  }

  /** 与服务器 save_slots 同口径：≥3 项、≤max(3,候选数)、null 合法、候选内、不重复。 */
  function validateSlots(slots, candidates) {
    const list = Array.isArray(candidates) ? candidates : [];
    if (!Array.isArray(slots) || slots.length < SLOT_COUNT) throw new Error(`槽位至少 ${SLOT_COUNT} 项`);
    if (slots.length > Math.max(SLOT_COUNT, list.length)) {
      throw new Error('槽位数量超过了本小班的调查树种上限');
    }
    const allowed = new Set(list);
    const result = [];
    const seen = new Set();
    for (const raw of slots) {
      if (raw === null || raw === undefined || raw === '') { result.push(null); continue; }
      if (typeof raw !== 'string' || !allowed.has(raw)) {
        throw new Error(`树种「${raw}」不在本小班的调查树种里`);
      }
      if (seen.has(raw)) throw new Error(`树种「${raw}」不能占两个槽位`);
      seen.add(raw);
      result.push(raw);
    }
    return result;
  }

  /** 由槽位重排显示树种（species 每项保留 coefficient；未知候选按 null）。 */
  function applySlots(slots, detail) {
    const normalized = validateSlots(slots, detail.slot_candidates || []);
    const meta = new Map();
    for (const item of (detail.slot_species || [])) {
      if (item && item.name) meta.set(item.name, item);
    }
    for (const item of (detail.species || [])) {
      if (item && item.name && !meta.has(item.name)) meta.set(item.name, item);
    }
    const species = [];
    for (const name of normalized) {
      if (!name) continue;
      const found = meta.get(name);
      species.push(found ? { ...found } : { name, coefficient: null });
    }
    return { slots: normalized, species };
  }

  function surveyFilled(survey) {
    const trees = (survey && survey.trees) || {};
    return Object.keys(trees).some((name) => {
      const rows = trees[name] || {};
      return Object.keys(rows).some((dbh) => {
        const values = rows[dbh] || {};
        return Boolean(values.count || values.height);
      });
    });
  }

  function cleanTrackPoints(points) {
    if (!Array.isArray(points) || points.length > 20000) {
      throw new Error('轨迹点格式不正确或超过 20000 点');
    }
    return points.map((point, index) => {
      const at = index + 1;
      if (!point || typeof point !== 'object') throw new Error(`第 ${at} 个轨迹点格式不正确`);
      const lat = Number(point.lat);
      const lng = Number(point.lng);
      const timestamp = Number(point.timestamp);
      if (!point.lat && point.lat !== 0) throw new Error(`第 ${at} 个轨迹点缺少有效坐标或时间`);
      if (!point.lng && point.lng !== 0) throw new Error(`第 ${at} 个轨迹点缺少有效坐标或时间`);
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || !Number.isFinite(timestamp)) {
        throw new Error(`第 ${at} 个轨迹点缺少有效坐标或时间`);
      }
      if (lat < -90 || lat > 90 || lng < -180 || lng > 180) {
        throw new Error(`第 ${at} 个轨迹点坐标或时间超出范围`);
      }
      let accuracy = null;
      if (point.accuracy !== null && point.accuracy !== undefined && point.accuracy !== '') {
        accuracy = Number(point.accuracy);
        if (!Number.isFinite(accuracy) || accuracy < 0 || accuracy > MAX_NUM) {
          throw new Error(`第 ${at} 个轨迹点精度必须在 0 到 ${MAX_NUM} 之间`);
        }
      }
      return { lat, lng, timestamp, accuracy };
    });
  }

  function haversineDistance(points) {
    let distance = 0;
    const rad = Math.PI / 180;
    for (let i = 1; i < points.length; i += 1) {
      const a = points[i - 1];
      const b = points[i];
      const dLat = (b.lat - a.lat) * rad;
      const dLng = (b.lng - a.lng) * rad;
      let value = Math.sin(dLat / 2) ** 2
        + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dLng / 2) ** 2;
      value = Math.min(1, Math.max(0, value));
      distance += 6371000 * 2 * Math.atan2(Math.sqrt(value), Math.sqrt(1 - value));
    }
    return distance;
  }

  function escapeXml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
  }

  /** 与后端 plot_gpx 同结构：gpx 1.1 / trk / trkseg / trkpt lat lon / time。 */
  function buildGpx(fields, plot, points) {
    const number = (fields && fields.number) || '';
    const name = `轨迹_${number}-${plot && plot.plot_no ? plot.plot_no : ''}`;
    const items = (points || []).map((point) => {
      const lat = Number(point.lat);
      const lng = Number(point.lng);
      const when = new Date(Number(point.timestamp)).toISOString();
      return `<trkpt lat="${lat}" lon="${lng}"><time>${when}</time></trkpt>`;
    }).join('');
    return "<?xml version='1.0' encoding='utf-8'?>\n"
      + '<gpx version="1.1" creator="中幼林抚育调查" xmlns="http://www.topografix.com/GPX/1/1">'
      + `<trk><name>${escapeXml(name)}</name><trkseg>${items}</trkseg></trk></gpx>`;
  }

  const api = {
    OFFLINE_TTL_MS,
    SLOT_COUNT,
    newId,
    cleanPlotNo,
    nextPlotNo,
    validateSurvey,
    roundHeight,
    validateSlots,
    applySlots,
    surveyFilled,
    cleanTrackPoints,
    haversineDistance,
    buildGpx,
  };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else global.OfflineCore = api;
})(typeof window !== 'undefined' ? window : globalThis);
