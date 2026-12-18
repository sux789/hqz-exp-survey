const $ = (selector) => document.querySelector(selector);
const BASE = (document.querySelector('meta[name="exp-base"]')?.content || '').replace(/\/+$/, '');
const url = (path) => `${BASE}${path.startsWith('/') ? path : `/${path}`}`;
const Repo = window.Repo;
const OfflineCore = window.OfflineCore;
const state = {
  me: null,
  projects: [], project: null, detail: null, plotId: null,
  filters: { section: '', township: '', village: '', number: '' },
  saveTimer: null, saveRevision: 0, saveInFlight: false, toastTimer: null,
  map: null, polyline: null, markers: [], trackPoints: [], watchId: null, recording: false,
  lastTrackAt: 0, recoverTimer: null,
  sync: { available: true, online: true, offline: false, syncing: false, pending: 0,
    conflicts: 0, failed: 0, authBlocked: false, authError: '', lastError: '', lastErrorKind: '' },
  repoAvailable: true, lastOnline: true,
};

// 列表列：header 是 Excel 表头原文（用于匹配「不显示列」），label 是界面显示
const COLUMNS = [
  { header: '小班号', label: '小班号', field: 'number' },
  { header: '样地号', label: '样地号', field: 'plots' },
  { header: '村委会', label: '村委会', field: 'village' },
  { header: '小班面积', label: '面积（亩）', field: 'area' },
  { header: '树种组成', label: '树种组成', field: 'composition' },
  { header: '郁闭度', label: '郁闭度', field: 'canopy' },
  { header: '平均胸径', label: '平均胸径', field: 'avg_dbh' },
  { header: '平均树高', label: '平均树高', field: 'avg_height' },
  { header: '采伐方式', label: '采伐方式', field: 'cut_method' },
  { header: '调查状态', label: '调查状态', field: 'status' },
];

/** 参数「唯一ID列」（v1.8.9）。没配/就是小班号时返回空串 —— 列表与详情保持原样。 */
function idColumnLabel(params) {
  const label = String(params?.['唯一ID列'] || '').trim();
  return label && label !== '小班号' ? label : '';
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
}

function toast(message, error = false) {
  const node = $('#toast');
  node.textContent = message;
  node.classList.toggle('error', error);
  node.classList.remove('hidden');
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => node.classList.add('hidden'), 3600);
}

async function api(path, options = {}) {
  const response = await fetch(url(path), options);
  const type = response.headers.get('content-type') || '';
  const payload = type.includes('application/json') ? await response.json() : null;
  if (response.status === 401) {
    showLogin(payload?.login_url);
    throw new Error(payload?.error || '登录已过期，请重新登录');
  }
  if (!response.ok) throw new Error(payload?.error || `请求失败（${response.status}）`);
  return payload;
}

function showLogin(loginUrlFromServer) {
  // 统一账号：登录在森林门户 /forest/login 做，这里只给入口，不再收密码
  // 离线版（APK 内置页面）走 Repo.loginUrl：登录成功页带 from_app=1，自动跳回本地页面
  const target = Repo ? Repo.loginUrl(loginUrlFromServer) : (loginUrlFromServer || `${BASE}/`);
  const link = $('#loginLink');
  if (link) link.href = target;
  // App 里本来就在本机，不需要再给下载地址；浏览器里给出来，野外没信号时只能靠 App
  const download = $('#appDownload');
  if (download) download.classList.toggle('hidden', !!(Repo && Repo.isNativePlatform()));
  const missing = $('#repoMissing');
  if (missing) missing.classList.toggle('hidden', !!Repo);
  $('#loginMask').classList.remove('hidden');
  $('#currentUser').classList.add('hidden');
  $('#adminLink').classList.add('hidden');
  $('#logoutButton').classList.add('hidden');
}

function hideLogin() {
  $('#loginMask').classList.add('hidden');
}

function updateTopbar() {
  const me = state.me;
  if (!me?.user) return showLogin();
  $('#currentUser').textContent = me.user;
  $('#currentUser').classList.remove('hidden');
  $('#logoutButton').classList.remove('hidden');
  const visible = me.role === 'admin';
  $('#adminLink').classList.toggle('hidden', !visible);
  $('#adminTip').classList.toggle('hidden', !visible);
  if (visible && Repo && Repo.isBundled()) {
    // APK 内置页面：管理后台是服务端渲染页，指向远程同域地址（Cookie 仍在 WebView 里）
    $('#adminLink').href = Repo.authUrl(`${BASE}/admin/`);
  }
}

function canSee(column) {
  const hidden = state.project?.params?.['不显示列'] || [];
  return !hidden.includes(column.header);
}

function showView(name) {
  ['projects', 'subcompartments', 'detail'].forEach((key) => {
    $(`#${key}View`).classList.toggle('hidden', key !== name);
  });
  $('#backButton').classList.toggle('hidden', name === 'projects');
  $('#saveStatus').classList.toggle('hidden', name !== 'detail');
  window.scrollTo(0, 0);
}

function navigate(path) {
  if (location.hash === path) handleRoute();
  else location.hash = path;
}

function formatDate(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false });
}

async function loadProjects() {
  stopTracking(false);
  showView('projects');
  $('#pageSubtitle').textContent = '调查项目';
  try {
    const data = await Repo.listProjects();
    state.projects = data.projects || [];
    renderProjects();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderProjects() {
  $('#projectCount').textContent = `${state.projects.length} 个项目`;
  const list = $('#projectList');
  if (!state.projects.length) {
    list.innerHTML = '<div class="empty-state">尚未上传调查项目，请先选择调查设计总表。</div>';
    return;
  }
  list.innerHTML = state.projects.map((project) => `
    <button class="project-item" type="button" data-project-id="${project.id}">
      <span class="file-icon">XLSX</span>
      <span class="project-info"><strong>${escapeHtml(project.filename)}</strong><span>${project.subcompartment_count} 个小班 · ${formatDate(project.uploaded_at)}</span></span>
      <span class="open-label">进入项目 →</span>
    </button>`).join('');
  list.querySelectorAll('[data-project-id]').forEach((button) => {
    button.addEventListener('click', () => navigate(`#/project/${button.dataset.projectId}`));
  });
}

async function loadProject(projectId) {
  stopTracking(false);
  showView('subcompartments');
  $('#pageSubtitle').textContent = '小班列表';
  try {
    state.project = await Repo.getProject(projectId);
    state.filters = { section: '', township: '', village: '', number: '' };
    $('#projectTitle').textContent = state.project.filename;
    $('#projectMeta').textContent = `共 ${state.project.subcompartments?.length || 0} 个小班`;
    $('#exportAll').href = url(`/api/projects/${projectId}/export.xlsx`);
    $('#filterNumber').value = '';
    populateFilters();
    renderSubcompartments();
    if (state.project.serverUpdateAvailable) {
      toast('服务器上的项目已更新，但本机有未同步改动；同步后再打开即可更新离线数据', true);
    }
    applyExportGate();
  } catch (error) {
    toast(error.message, true);
    navigate('#/');
  }
}

function filteredBefore(field) {
  const rows = state.project?.subcompartments || [];
  return rows.filter((row) => {
    if (field === 'section') return true;
    if (state.filters.section && row.fields.section !== state.filters.section) return false;
    if (field === 'township') return true;
    if (state.filters.township && row.fields.township !== state.filters.township) return false;
    return true;
  });
}

function setOptions(selector, rows, field, selected, allLabel) {
  const values = [...new Set(rows.map((row) => row.fields[field]).filter((value) => value !== null && value !== ''))]
    .sort((a, b) => String(a).localeCompare(String(b), 'zh-CN', { numeric: true }));
  const select = $(selector);
  select.innerHTML = `<option value="">${allLabel}</option>${values.map((value) => `<option value="${escapeHtml(value)}">${escapeHtml(value)}</option>`).join('')}`;
  select.value = values.includes(selected) ? selected : '';
  return select.value;
}

function populateFilters() {
  setOptions('#filterSection', filteredBefore('section'), 'section', state.filters.section, '全部标段');
  state.filters.township = setOptions('#filterTownship', filteredBefore('township'), 'township', state.filters.township, '全部乡镇');
  state.filters.village = setOptions('#filterVillage', filteredBefore('village'), 'village', state.filters.village, '全部村委会');
}

function matchingRows() {
  const query = state.filters.number.trim().toLowerCase();
  return (state.project?.subcompartments || []).filter((row) => {
    if (state.filters.section && row.fields.section !== state.filters.section) return false;
    if (state.filters.township && row.fields.township !== state.filters.township) return false;
    if (state.filters.village && row.fields.village !== state.filters.village) return false;
    if (query
      && !String(row.fields.number || '').toLowerCase().includes(query)
      && !String(row.uid || '').toLowerCase().includes(query)) return false;
    return true;
  });
}

/** 列表列 = 「唯一ID列」打头（有配置时）+ 常规列，再按「不显示列」筛。 */
function listColumns() {
  const label = idColumnLabel(state.project?.params);
  const all = label
    ? [{ header: label, label, field: 'uid', primary: true }, ...COLUMNS]
    : COLUMNS;
  return all.filter(canSee);
}

function renderSubcompartments() {
  const rows = matchingRows();
  const columns = listColumns();
  const idLabel = idColumnLabel(state.project?.params);
  $('#filterNumber').placeholder = idLabel ? `输入${idLabel}或小班号模糊搜索` : '输入小班号模糊搜索';
  $('#filterCount').textContent = `匹配 ${rows.length} / ${state.project.subcompartments.length} 个小班`;
  $('#emptySubcompartments').classList.toggle('hidden', rows.length > 0);
  $('#subcompartmentHead').innerHTML = `<tr>${columns.map((column) => `<th${column.primary ? ' class="primary-col"' : ''}>${escapeHtml(column.label)}</th>`).join('')}</tr>`;
  $('#subcompartmentRows').innerHTML = rows.map((row) => {
    const fields = row.fields;
    const cells = columns.map((column) => {
      if (column.field === 'number' || column.primary) {
        const value = column.primary ? row.uid : fields.number;
        return `<td${column.primary ? ' class="primary-col"' : ''}><button class="sub-link" type="button" data-sub-id="${row.id}">${escapeHtml(value)}</button></td>`;
      }
      if (column.field === 'plots') {
        // 样地号直接可点：点哪块进哪块，＋ 就地新增，不用先进详情页
        const chips = (row.plots || []).map((plot) => `<button class="plot-chip ${plot.has_survey ? 'done' : ''}" type="button" data-sub-id="${row.id}" data-plot-id="${plot.id}">${escapeHtml(plot.plot_no)}</button>`).join('');
        return `<td class="plot-cell">${chips}<button class="plot-chip add" type="button" data-add-sub="${row.id}" title="新增样地">＋</button></td>`;
      }
      if (column.field === 'status') {
        const total = row.plots?.length || 0;
        const done = (row.plots || []).filter((plot) => plot.has_survey).length;
        return `<td><span class="status-pill ${done ? 'done' : ''}">${done ? `${done}/${total} 已调查` : `待调查（${total} 块）`}</span></td>`;
      }
      return `<td>${escapeHtml(fields[column.field] ?? '—')}</td>`;
    }).join('');
    return `<tr>${cells}</tr>`;
  }).join('');
  $('#subcompartmentRows').querySelectorAll('[data-sub-id]').forEach((button) => {
    button.addEventListener('click', () => navigate(
      button.dataset.plotId ? `#/sub/${button.dataset.subId}/${button.dataset.plotId}` : `#/sub/${button.dataset.subId}`));
  });
  $('#subcompartmentRows').querySelectorAll('[data-add-sub]').forEach((button) => {
    button.addEventListener('click', async () => {
      button.disabled = true;
  try {
    const data = await Repo.addPlot(button.dataset.addSub);
    toast(`已新增样地 ${data.plot.plot_no}`);
    navigate(`#/sub/${button.dataset.addSub}/${data.plot.id}`);
  } catch (error) {
        toast(error.message, true);
      } finally {
        button.disabled = false;
      }
    });
  });
}

function emptySurvey(detail) {
  const trees = {};
  detail.species.forEach(({ name }) => {
    trees[name] = {};
    detail.schema.diameters.forEach((dbh) => { trees[name][dbh] = { height: null, count: 0 }; });
  });
  const cut = {};
  detail.schema.diameters.forEach((dbh) => { cut[dbh] = 0; });
  return { trees, cut };
}

/** 当前正在填的那块样地（一个小班可以有多块）。 */
function currentPlot() {
  const plots = state.detail?.plots || [];
  return plots.find((plot) => plot.id === state.plotId) || plots[0] || null;
}

/** 补齐当前树种 × 固定胸径的骨架，已有数值一个都不动。
 *
 * v1.6.1：参数「调查树种」把列换成固定 4 种后，老样地的 survey.trees 仍只有原组成里的树种，
 * 原先「trees 非空就整体跳过」会让新树种没有键，recalculateSurvey 读 trees['油杉']['6'] 直接崩
 * （线上报 Cannot read properties of undefined (reading '6')）。这里改成逐树种逐径阶补齐。
 */
function plotSurveyReady(detail, plot) {
  if (!plot) return;
  const blank = emptySurvey(detail);
  if (!plot.survey) plot.survey = blank;
  if (!plot.survey.trees) plot.survey.trees = blank.trees;
  detail.species.forEach(({ name }) => {
    if (!plot.survey.trees[name]) plot.survey.trees[name] = blank.trees[name];
  });
  if (!plot.survey.cut) plot.survey.cut = blank.cut;
}

/** 把一份详情 payload 装进页面（切换树种后也走这里，保证表格/统计/照片一起刷新）。 */
function applyDetail(data, preferredPlotId) {
  state.detail = data;
  const plots = data.plots || [];
  const wanted = Number(preferredPlotId);
  state.plotId = (plots.find((plot) => plot.id === wanted)
    || plots.find((plot) => plot.id === state.plotId)
    || plots[0])?.id ?? null;
  plots.forEach((plot) => plotSurveyReady(data, plot));
  renderDetail();
}

async function loadDetail(subId, plotId) {
  stopTracking(false);
  showView('detail');
  $('#pageSubtitle').textContent = '样地调查';
  $('#surveyTable').innerHTML = '';
  try {
    const data = await Repo.getDetail(subId);
    applyDetail(data, plotId);
    if (data.params?.has_track !== false) initTrackMap();
  } catch (error) {
    toast(error.message, true);
    if (state.project) navigate(`#/project/${state.project.id}`);
    else navigate('#/');
  }
}

/** 样地条：当前样地实心绿，非当前灰色；已填过的加浅底提示。 */
function renderPlotBar() {
  const plots = state.detail?.plots || [];
  $('#plotChips').innerHTML = plots.map((plot) => `
    <button class="plot-chip ${plot.id === state.plotId ? 'active' : ''} ${plot.has_survey ? 'done' : ''}"
      type="button" role="tab" aria-selected="${plot.id === state.plotId}" data-plot="${plot.id}"
      title="样地 ${escapeHtml(plot.plot_no)}${plot.has_survey ? '（已调查）' : '（未调查）'}">${escapeHtml(plot.plot_no)}</button>`).join('');
  $('#plotChips').querySelectorAll('[data-plot]').forEach((button) => {
    button.addEventListener('click', () => switchPlot(Number(button.dataset.plot)));
  });
  $('#deletePlot').classList.toggle('hidden', plots.length <= 1);
}

/** 切样地：先把当前样地的调查/轨迹落盘，再换数据，避免串数据。 */
async function switchPlot(plotId) {
  if (!state.detail || !plotId || plotId === state.plotId) return;
  if (state.saveTimer) {
    clearTimeout(state.saveTimer);
    await saveSurvey();
  }
  stopTracking(true);
  state.plotId = plotId;
  const plot = currentPlot();
  plotSurveyReady(state.detail, plot);
  renderDetail();
  if (state.detail.params?.has_track !== false) initTrackMap();
  history.replaceState(null, '', `#/sub/${state.detail.id}/${plotId}`);
}

async function addPlot() {
  if (!state.detail) return;
  try {
    const data = await Repo.addPlot(state.detail.id);
    plotSurveyReady(state.detail, data.plot);
    state.detail.plots.push(data.plot);
    toast(`已新增样地 ${data.plot.plot_no}`);
    await switchPlot(data.plot.id);
  } catch (error) {
    toast(error.message, true);
  }
}

async function renamePlot(value) {
  const plot = currentPlot();
  if (!plot) return;
  const text = String(value || '').trim();
  if (!text || text === plot.plot_no) {
    $('#plotNumber').value = plot.plot_no;
    return;
  }
  try {
    const data = await Repo.renamePlot(state.detail.id, plot.id, text);
    plot.plot_no = data.plot.plot_no;
    $('#plotNumber').value = plot.plot_no;
    renderPlotBar();
    toast(`样地号已改为 ${plot.plot_no}`);
  } catch (error) {
    $('#plotNumber').value = plot.plot_no;   // 失败回退到旧号，避免界面和库里不一致
    toast(error.message, true);
  }
}

async function deletePlot() {
  const plot = currentPlot();
  const plots = state.detail?.plots || [];
  if (!plot || plots.length <= 1) return;
  const warn = `确认删除样地 ${plot.plot_no}？\n该样地的调查数据、照片、轨迹会一起删除，无法恢复。`;
  if (!window.confirm(warn)) return;
  try {
    await Repo.deletePlot(state.detail.id, plot.id);
    state.detail.plots = plots.filter((item) => item.id !== plot.id);
    state.plotId = state.detail.plots[0]?.id ?? null;
    renderDetail();
    if (state.detail.params?.has_track !== false) initTrackMap();
    toast(`已删除样地 ${plot.plot_no}`);
  } catch (error) {
    toast(error.message, true);
  }
}

function renderDetail() {
  const detail = state.detail;
  const plot = currentPlot();
  const fields = detail.fields;
  // 标题显示「唯一ID列」原文（v1.8.9）；小班号挪到副标题，别丢了外业认得的号
  const idLabel = idColumnLabel(detail.params);
  $('#subcompartmentTitle').textContent = (idLabel && detail.uid) || fields.number;
  $('#subcompartmentMeta').textContent = [
    idLabel ? `小班号 ${fields.number}` : null,
    fields.section, fields.township, fields.village,
    `小班面积 ${fields.area ?? '—'} 亩`,
  ].filter(Boolean).join(' · ');
  renderPlotBar();
  $('#plotNumber').value = plot?.plot_no || '';
  renderSurveyTable();
  renderSlotNotice();
  recalculateSurvey();
  renderPhotos();
  state.trackPoints = (plot?.track || []).slice();
  // 兼容旧版本用 localStorage 缓存的未保存轨迹点：发现更长就并入本机库一次，落库成功后再清旧键
  const legacyTrack = readTrackCache();
  const legacyKey = trackCacheKey();
  if (legacyTrack.length > state.trackPoints.length) {
    state.trackPoints = legacyTrack;
    if (detail && plot && legacyKey) {
      Repo.saveTrack(detail.id, plot.id, legacyTrack)
        .then(() => { try { localStorage.removeItem(legacyKey); } catch (_) {} })
        .catch(() => {});
    }
  } else if (legacyKey) {
    try { localStorage.removeItem(legacyKey); } catch (_) {}
  }
  applyParamsToDetail();
  updateTrackUI(true);
}

/** 「程序参数」sheet 决定详情页显示哪些工具、照片怎么压。 */
function applyParamsToDetail() {
  const plot = currentPlot();
  const params = state.detail?.params || {};
  const hasPhoto = params.has_photo !== false;
  const hasTrack = params.has_track !== false;
  $('#photoCard').classList.toggle('hidden', !hasPhoto);
  $('#trackCard').classList.toggle('hidden', !hasTrack);
  $('#toolsGrid').classList.toggle('single', !hasPhoto || !hasTrack);
  if (hasPhoto) {
    const ctx = PhotoTpl.context(params, {
      township: state.detail?.fields?.township,
      village: state.detail?.fields?.village,
      compartment: state.detail?.fields?.compartment,
      number: state.detail?.fields?.number,
      plotNo: plot?.plot_no,
    });
    $('#photoHint').textContent = `拍照后压缩到最长边 ${params.压缩最长边 || 1440}px、质量 `
      + `${params.压缩质量 ?? 0.8}，存手机相册 Pictures/${PhotoTpl.albumSubdir(params, ctx)}/；`
      + '时间与坐标优先取原片 EXIF。';
  } else {
    $('#photoHint').textContent = '';
  }
  const onlineNow = state.sync
    ? (state.sync.online && !state.sync.offline) : (navigator.onLine !== false);
  $('#trackStatus').textContent = hasTrack
    ? (onlineNow
      ? `卫星底图需要网络；每 ${params.轨迹采样间隔 || 5} 秒取一个定位点。`
      : `离线模式：卫星底图不可用，轨迹仍可记录并在本机保存；每 ${params.轨迹采样间隔 || 5} 秒取一个定位点。`)
    : '';
}

function countControl(type, species, dbh, value) {
  const speciesAttr = species === null ? '' : `data-species="${escapeHtml(species)}"`;
  return `<div class="number-control"><button type="button" data-step="-1" data-type="${type}" ${speciesAttr} data-dbh="${dbh}" aria-label="减少株数">−</button><input class="survey-input" type="number" min="0" step="1" inputmode="numeric" value="${value || 0}" data-type="${type}" ${speciesAttr} data-dbh="${dbh}" aria-label="${type === 'cut' ? '采伐' : escapeHtml(species)} ${dbh}厘米株数"><button type="button" data-step="1" data-type="${type}" ${speciesAttr} data-dbh="${dbh}" aria-label="增加株数">+</button></div>`;
}

/** 表头树种下拉：选项 = 参数「调查树种」全集，已被其他槽位占用的置灰。 */
function slotSelect(index, selected) {
  const candidates = state.detail.slot_candidates || [];
  const slots = state.detail.slots || [];
  const used = slots.filter((name, position) => name && position !== index);
  const options = ['<option value="">选择树种</option>'].concat(
    candidates.map((name) => {
      const disabled = used.includes(name) ? ' disabled' : '';
      const chosen = name === selected ? ' selected' : '';
      return `<option value="${escapeHtml(name)}"${chosen}${disabled}>${escapeHtml(name)}</option>`;
    }),
  ).join('');
  return `<select class="slot-select" data-slot="${index}" aria-label="第${index + 1}列树种">${options}</select>`;
}

function renderSurveyTable() {
  const { schema, slots } = state.detail;
  const survey = currentPlot().survey;
  const names = slots || [];
  let html = '<thead><tr><th class="dbh-cell" rowspan="2">胸径<br>(cm)</th>';
  names.forEach((name, index) => {
    html += `<th colspan="2" class="slot-head">${slotSelect(index, name)}</th>`;
  });
  html += '<th class="cut-head" colspan="2">采伐</th>';
  names.forEach((name) => {
    html += `<th colspan="2" class="${name ? '' : 'slot-empty'}">${name ? `${escapeHtml(name)}蓄积` : '—'}</th>`;
  });
  html += '</tr><tr>';
  names.forEach(() => { html += '<th>树高<br>(m)</th><th>株数</th>'; });
  html += '<th class="cut-head">株数</th><th class="cut-head">蓄积<br>(m³)</th>';
  names.forEach(() => { html += '<th>单株<br>(m³)</th><th>径阶<br>(m³)</th>'; });
  html += '</tr></thead><tbody>';
  schema.diameters.forEach((dbh) => {
    html += `<tr><td class="dbh-cell">${dbh}</td>`;
    names.forEach((name) => {
      if (!name) { html += '<td class="slot-empty">—</td><td class="slot-empty">—</td>'; return; }
      const values = survey.trees[name]?.[dbh] || { height: null, count: 0 };
      // 树高固定显示 1 位小数（v1.9.3）：null/未填留空，8 → 8.0
      const height = values.height === null || values.height === undefined ? '' : Number(values.height).toFixed(1);
      html += `<td><input class="survey-input" type="number" min="0" step="0.1" inputmode="decimal" value="${height}" data-type="height" data-species="${escapeHtml(name)}" data-dbh="${dbh}" aria-label="${escapeHtml(name)} ${dbh}厘米树高"></td>`;
      html += `<td>${countControl('count', name, dbh, values.count)}</td>`;
    });
    html += `<td class="cut-cell">${countControl('cut', null, dbh, survey.cut?.[dbh])}</td><td class="calc-cell cut-cell" id="cut-volume-${dbh}">0.000</td>`;
    names.forEach((name) => {
      if (!name) { html += '<td class="calc-cell slot-empty">—</td><td class="calc-cell slot-empty">—</td>'; return; }
      html += `<td class="calc-cell" id="unit-${escapeHtml(name)}-${dbh}">0.000</td><td class="calc-cell" id="volume-${escapeHtml(name)}-${dbh}">0.000</td>`;
    });
    html += '</tr>';
  });
  html += '<tr><td class="dbh-cell subtotal-cell">小计</td>';
  names.forEach((name) => {
    html += name
      ? `<td class="subtotal-cell">—</td><td class="subtotal-cell" id="count-total-${escapeHtml(name)}">0</td>`
      : '<td class="subtotal-cell slot-empty">—</td><td class="subtotal-cell slot-empty">—</td>';
  });
  html += '<td class="subtotal-cell cut-cell" id="cut-count-total">0</td><td class="subtotal-cell cut-cell" id="cut-volume-total">0.000</td>';
  names.forEach((name) => {
    html += name
      ? `<td class="subtotal-cell">—</td><td class="subtotal-cell" id="volume-total-${escapeHtml(name)}">0.000</td>`
      : '<td class="subtotal-cell slot-empty">—</td><td class="subtotal-cell slot-empty">—</td>';
  });
  html += '</tr></tbody>';
  $('#surveyTable').innerHTML = html;
  $('#formulaNote').textContent = `单株材积 V = ROUND(a × D^b × H^c, 3)，径阶蓄积 = 单株材积 × 株数；每公顷换算系数 ${state.detail.schema.area_factor}，每亩 = 每公顷 ÷ 15。样地株数 = 活立木（保留）株数 + 采伐株数，即伐前；株数强度 = 采伐 ÷ 伐前株数，蓄积强度 = 采伐蓄积 ÷ 伐前蓄积（采伐蓄积按采伐株数 × 单株材积，表中「采伐蓄积」列仍按工作簿原公式）；抚育后树种组成按径阶株数比例分摊后以蓄积凑十。`;
}

/**
 * 树种列提示：参数「调查树种」空着就说明「按树种组成拆分」；配置了但当前列没覆盖全，
 * 给一个一键对齐（不常驻，只在两种情况下出现，所以不占平时的高度）。
 */
function renderSlotNotice() {
  const node = $('#slotNotice');
  if (!node) return;
  const detail = state.detail;
  const fixed = ((detail.params || {}).调查树种 || []).filter(Boolean);
  const current = (detail.slots || []).filter(Boolean);
  if (!fixed.length) {
    node.dataset.mode = 'empty';
    node.innerHTML = '程序参数未填「调查树种」，当前按「树种组成」拆分显示列；填好后重新上传即可固定树种。';
    node.classList.remove('hidden');
    return;
  }
  const missing = fixed.filter((name) => !current.includes(name));
  if (!missing.length) {
    node.classList.add('hidden');
    node.innerHTML = '';
    return;
  }
  node.dataset.mode = 'gap';
  node.innerHTML = `程序参数有 ${fixed.length} 个调查树种（${fixed.map(escapeHtml).join('、')}），当前 ${current.length} 列`
    + '<button class="link-button" type="button" data-reset-slots="1">按参数重置树种列</button>';
  node.classList.remove('hidden');
}

/** 某个树种在所有样地里是否已经填过数据（重置列时要把它们留在可见范围，C23）。 */
function speciesHasData(name) {
  return (state.detail?.plots || []).some((plot) => {
    const rows = (plot.survey?.trees || {})[name] || {};
    return Object.values(rows).some((value) => Number(value?.count) > 0
      || (value?.height !== null && value?.height !== undefined && value?.height !== ''));
  });
}

/** 按参数「调查树种」重置列：参数顺序在前，已填数据但不在参数里的树种追加在后（不隐藏已上报数据）。 */
async function resetSlotsByParams() {
  const detail = state.detail;
  if (!detail) return;
  const fixed = ((detail.params || {}).调查树种 || []).filter(Boolean);
  if (!fixed.length) return;
  const kept = (detail.slots || []).filter((name) => name && !fixed.includes(name) && speciesHasData(name));
  const slots = [...fixed, ...kept];
  while (slots.length < 3) slots.push(null);
  const extra = kept.length ? `；已填数据的 ${kept.join('、')} 保留在后` : '';
  if (!window.confirm(`按参数重排为 ${slots.length} 列（${fixed.join('、')}）${extra}？换下的列数据仍在库里，换回来还能看到。`)) return;
  try {
    const data = await Repo.saveSlots(detail.id, slots);
    applyDetail(data);
    toast(`已按参数重置为 ${slots.filter(Boolean).length} 列`);
  } catch (error) {
    toast(`重置树种列失败：${error.message}`, true);
    renderSurveyTable();
  }
}

/** 换某一列的树种：只改显示槽位，数据按树种名各自保留（换回来还能找回）。 */
async function changeSlot(index, name) {
  const detail = state.detail;
  if (!detail) return;
  const slots = (detail.slots || []).slice();
  const next = name || null;
  if ((slots[index] || null) === next) return;
  slots[index] = next;
  try {
    const data = await Repo.saveSlots(detail.id, slots);
    applyDetail(data);
    toast(next ? `第 ${index + 1} 列：${next}` : `第 ${index + 1} 列已清空`);
  } catch (error) {
    toast(`切换树种失败：${error.message}`, true);
    renderSurveyTable();          // 失败就把下拉还原成库里的值
  }
}

function round3(value) {
  return Math.round((value + Number.EPSILON) * 1000) / 1000;
}

// 蓄积凑十法：各树种占比 ×10 → 四舍五入 → 合计修正为 10 → 按蓄积降序拼成「9云南松1其他阔叶」
function compositionTen(volumes) {
  const names = Object.keys(volumes).filter((name) => volumes[name] > 0);
  const total = names.reduce((sum, name) => sum + volumes[name], 0);
  if (!total) return '';
  const parts = {};
  names.forEach((name) => {
    parts[name] = Math.round(volumes[name] / total * 10 + 1e-9);
  });
  const ordered = names.slice().sort((a, b) => (volumes[b] - volumes[a]) || a.localeCompare(b));
  let diff = 10 - ordered.reduce((sum, name) => sum + parts[name], 0);
  if (diff > 0) {
    parts[ordered[0]] += diff;
  } else if (diff < 0) {
    let remaining = -diff;
    ordered.forEach((name) => {
      while (remaining && parts[name] > 1) {
        parts[name] -= 1;
        remaining -= 1;
      }
    });
  }
  return ordered.filter((name) => parts[name] > 0).map((name) => `${parts[name]}${name}`).join('');
}

function formatPerMu(value) {
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

function unitVolume(params, dbh, height) {
  if (!height || height <= 0) return 0;
  return round3(params.a * Math.pow(dbh, params.b) * Math.pow(height, params.c));
}

function recalculateSurvey() {
  const detail = state.detail;
  const plot = currentPlot();
  if (!detail || !plot) return;
  const { schema, species } = detail;
  const survey = plot.survey;
  let plotCount = 0;
  let weightedSquares = 0;
  let allVolume = 0;
  let cutCount = 0;
  let cutVolume = 0;
  const units = {};
  const counts = {};
  const speciesVolumes = {};
  species.forEach(({ name }) => {
    units[name] = {};
    counts[name] = {};
    let speciesCount = 0;
    let speciesVolume = 0;
    schema.diameters.forEach((dbh) => {
      // 兜底：树种被参数换成固定列后，老数据里可能没有该树种/径阶，按 0 计而不是抛异常
      const values = survey.trees[name]?.[dbh] || { height: null, count: 0 };
      const unit = unitVolume(schema.species[name], dbh, values.height);
      const volume = round3(unit * (values.count || 0));
      speciesCount += values.count || 0;
      speciesVolume += volume;
      plotCount += values.count || 0;
      weightedSquares += (values.count || 0) * dbh * dbh;
      units[name][dbh] = unit;
      counts[name][dbh] = values.count || 0;
      $(`#unit-${CSS.escape(name)}-${dbh}`).textContent = unit.toFixed(3);
      $(`#volume-${CSS.escape(name)}-${dbh}`).textContent = volume.toFixed(3);
    });
    speciesVolume = round3(speciesVolume);
    speciesVolumes[name] = speciesVolume;
    allVolume += speciesVolume;
    $(`#count-total-${CSS.escape(name)}`).textContent = speciesCount;
    $(`#volume-total-${CSS.escape(name)}`).textContent = speciesVolume.toFixed(3);
  });
  schema.diameters.forEach((dbh) => {
    const count = survey.cut[dbh] || 0;
    const volume = count ? schema.cut.a * Math.pow(count, schema.cut.exponent) : 0;
    cutCount += count;
    cutVolume += volume;
    // 采伐木也是伐前样地里的树：平均胸径按伐前总体加权
    weightedSquares += count * dbh * dbh;
    $(`#cut-volume-${dbh}`).textContent = volume.toFixed(3);
  });
  // 采伐只记到径阶：同径阶内按各树种株数比例分摊，得到各树种采伐量（与后端同一口径）
  const allocatedCounts = {};
  species.forEach(({ name }) => { allocatedCounts[name] = {}; });
  schema.diameters.forEach((dbh) => {
    const cut = survey.cut[dbh] || 0;
    const total = species.reduce((sum, { name }) => sum + (counts[name][dbh] || 0), 0);
    if (!cut || !total) return;
    species.forEach(({ name }) => {
      const count = counts[name][dbh] || 0;
      if (!count) return;
      allocatedCounts[name][dbh] = cut * count / total;
    });
  });
  let plotCutVolume = 0;
  const afterVolumes = {};
  species.forEach(({ name }) => {
    let speciesCutVolume = 0;
    Object.keys(allocatedCounts[name]).forEach((dbh) => {
      speciesCutVolume += (units[name][dbh] || 0) * allocatedCounts[name][dbh];
    });
    plotCutVolume += speciesCutVolume;
    afterVolumes[name] = round3(speciesVolumes[name] - speciesCutVolume);
  });
  $('#cut-count-total').textContent = cutCount;
  $('#cut-volume-total').textContent = cutVolume.toFixed(3);
  // v1.8.6 口径：外业每木检尺记的是保留的活立木，采伐木另记一栏 ⇒ 伐前 = 活立木 + 采伐。
  // plotCount 是活立木（= 保留）株数，样地株数/每公顷/强度一律用伐前，和设计总表对得上。
  const standingCount = plotCount;
  const standingVolume = allVolume;
  const preCutCount = standingCount + cutCount;
  const preCutVolume = allVolume + plotCutVolume;
  $('#summaryCount').textContent = preCutCount;
  $('#summaryDbh').textContent = (preCutCount ? Math.sqrt(weightedSquares / preCutCount) : 0).toFixed(1);
  $('#summaryPerHaCount').textContent = round3(preCutCount * schema.area_factor);
  $('#summaryPerHaVolume').textContent = round3(preCutVolume * schema.area_factor).toFixed(3);
  const smallClassArea = Number(state.detail.fields?.area) || 0;
  // 小班采伐株数 = 每亩采伐株数 × 小班面积；没有面积字段时显示「—」，不硬编 0
  const smallClassCut = smallClassArea
    ? Math.round(cutCount * schema.area_factor / 15 * smallClassArea)
    : null;
  $('#summaryRemaining').textContent = standingCount;
  $('#summaryPerMuAfter').textContent = formatPerMu(standingCount * schema.area_factor / 15);
  $('#summarySmallClassCut').textContent = smallClassCut == null ? '—' : smallClassCut;
  $('#summaryCountIntensity').textContent = (preCutCount ? cutCount / preCutCount * 100 : 0).toFixed(2);
  $('#summaryVolumeIntensity').textContent = (preCutVolume ? plotCutVolume / preCutVolume * 100 : 0).toFixed(2);
  $('#summaryComposition').textContent = compositionTen(afterVolumes) || '—';
}

function setSaveStatus(text, className = '') {
  const node = $('#saveStatus');
  node.textContent = text;
  node.className = `save-status ${className}`;
}

function scheduleSurveySave() {
  if (!state.detail) return;
  state.saveRevision += 1;
  setSaveStatus('待保存…', 'saving');
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(saveSurvey, 650);
}

async function saveSurvey() {
  if (!state.detail || state.saveInFlight) return;
  const plot = currentPlot();
  if (!plot) return;
  clearTimeout(state.saveTimer);
  state.saveTimer = null;
  const detailId = state.detail.id;
  const plotId = plot.id;
  const revision = state.saveRevision;
  state.saveInFlight = true;
  setSaveStatus('保存中…', 'saving');
  try {
    // 本地优先：先落 IndexedDB 并排队上传；断网也立即成功，恢复网络由同步引擎回放
    const data = await Repo.saveSurvey(detailId, plotId, plot.survey);
    if (revision === state.saveRevision) {
      if (state.detail && state.detail.id === detailId) {
        plot.survey = data.survey;
        plot.summary = data.summary;
        plot.has_survey = data.has_survey;
      }
      const pending = state.sync?.pending || 0;
      const offline = state.sync && (state.sync.offline || !state.sync.online);
      if (offline || pending > 0) setSaveStatus(`已存本机${pending ? ` · 待同步 ${pending}` : ''}`, 'saving');
      else setSaveStatus('已保存');
    }
  } catch (error) {
    setSaveStatus('保存失败', 'error');
    toast(`调查数据保存失败：${error.message}`, true);
  } finally {
    state.saveInFlight = false;
    if (state.detail && revision !== state.saveRevision) saveSurvey();
  }
}

function updateSurveyInput(input) {
  const plot = currentPlot();
  if (!plot) return;
  const survey = plot.survey;
  const { type, species, dbh } = input.dataset;
  if (type === 'cut') {
    const value = Math.max(0, Math.round(Number(input.value) || 0));
    input.value = value;
    survey.cut[dbh] = value;
  } else if (type === 'count') {
    const value = Math.max(0, Math.round(Number(input.value) || 0));
    input.value = value;
    if (!survey.trees[species]) survey.trees[species] = {};
    if (!survey.trees[species][dbh]) survey.trees[species][dbh] = { height: null, count: 0 };
    survey.trees[species][dbh].count = value;
  } else {
    // 树高保留 1 位小数（v1.9.3）：输入超出 1 位即四舍五入（3.55 → 3.6），与离线/服务端校验同口径
    const raw = input.value === '' ? null : Math.max(0, Number(input.value) || 0);
    const value = raw === null ? null : OfflineCore.roundHeight(raw);
    input.value = value ?? '';
    if (!survey.trees[species]) survey.trees[species] = {};
    if (!survey.trees[species][dbh]) survey.trees[species][dbh] = { height: null, count: 0 };
    survey.trees[species][dbh].height = value;
  }
  recalculateSurvey();
  scheduleSurveySave();
}

/* ── 本机拍摄记录（v1.5）───────────────────────────────────────────
   照片只写手机相册、不上传服务器，所以界面上能给的只有「存到哪」这条线索：
   文件名 + 相册相对路径 + 时间。记录存在本机 localStorage（按小班+样地分键），
   换设备/清缓存就没了 —— 权威副本永远是相册里的那张图。 */
function shotsKey(subId, plotId) {
  return `forest_shots_sub_${subId}_plot_${plotId}`;
}

function readShots(subId, plotId) {
  try {
    const scoped = localStorage.getItem(shotsKey(subId, plotId));
    if (scoped != null) return JSON.parse(scoped);
    // v1.9 之前只按样地分键：老记录读出来用，新记录一律写新键
    return JSON.parse(localStorage.getItem(`forest_shots_plot_${plotId}`) || '[]');
  } catch (_) { return []; }
}

function recordShot(shot) {
  const plot = currentPlot();
  if (!plot || !state.detail) return;
  try {
    const list = readShots(state.detail.id, plot.id);
    list.unshift(shot);
    localStorage.setItem(shotsKey(state.detail.id, plot.id), JSON.stringify(list.slice(0, 100)));
  } catch (_) { /* 配额满不影响照片已存相册 */ }
}

function renderPhotos() {
  const plot = currentPlot();
  const shots = plot && state.detail ? readShots(state.detail.id, plot.id) : [];
  const box = $('#photoList');
  box.className = 'shot-list';
  box.innerHTML = shots.length
    ? shots.map((shot) => `<div class="shot-item" title="${escapeHtml(shot.path || '')}">
        <strong>${escapeHtml(shot.name || 'photo.jpg')}</strong>
        <span>${escapeHtml(shot.dir || '')} · ${escapeHtml(shot.at || '')}</span></div>`).join('')
    : '<span class="inline-status">本次调查还没有拍照；照片存手机相册，不上传服务器。</span>';
}

function currentCoordinates() {
  return new Promise((resolve) => {
    if (!navigator.geolocation) return resolve(null);
    navigator.geolocation.getCurrentPosition(
      (position) => resolve(`${position.coords.latitude.toFixed(6)}, ${position.coords.longitude.toFixed(6)}`),
      () => resolve(null), { enableHighAccuracy: true, timeout: 3500, maximumAge: 60000 },
    );
  });
}

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = reject;
    reader.readAsDataURL(blob);
  });
}

/* ── EXIF（对齐 hqz-supervision doc/017）─────────────────────────
   Canvas 重绘必然丢 EXIF，这是管线行为不是 bug。这里做两件事：
   ① 水印的时间/经纬度优先取原片 EXIF（相机定位比浏览器 geolocation 权威，且不依赖权限）
   ② 压缩后把原片 EXIF 回写进上传的那份，服务器拿到的是机器可读的时间与坐标
   纯逻辑在 static/photo_exif.js（依赖 vendor/piexif.js），任何失败都静默退回原行为。 */
async function photoExif(file) {
  try {
    if (!(window.piexif && window.PhotoExif && file)) return null;
    if (!/jpe?g/i.test(file.type || file.name || '')) return null;
    return PhotoExif.exifOfDataUrl(await blobToDataUrl(file), window.piexif);
  } catch (_) { return null; }
}

function dataUrlToBlob(dataUrl) {
  const [head, body] = String(dataUrl).split(',');
  const mime = (head.match(/data:([^;]+)/) || [])[1] || 'image/jpeg';
  const binary = atob(body || '');
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new Blob([bytes], { type: mime });
}

async function keepExif(original, blob) {
  try {
    if (!(window.piexif && window.PhotoExif && original)) return blob;
    if (!/jpe?g/i.test(original.type || original.name || '')) return blob;
    const url = PhotoExif.preserveExifDataUrl(
      await blobToDataUrl(original), await blobToDataUrl(blob), window.piexif);
    // 不走 fetch(data:) —— 原生 CapacitorHttp 会拦截 fetch，base64 直接转 Blob 更稳
    return dataUrlToBlob(url);
  } catch (_) { return blob; }
}

async function imageSource(file) {
  if ('createImageBitmap' in window) {
    try { return await createImageBitmap(file, { imageOrientation: 'from-image' }); } catch (_) {}
  }
  const url = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    return image;
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
}

/* 水印版式对齐 supervision：半透明白底块 + 实心黑字（省比特，同质量下体积更小、字更清楚）。
   水印内容由参数「水印内容」逐行开关、由 photo_tpl.js 统一生成（项目名 → 林班 → 小班/样地 → 说明 → 时间 → 坐标）。
   时间优先用原片 EXIF 的拍摄时刻，坐标同理；都没有才退回浏览器定位与当前时间。 */
async function compressPhoto(file, ctx, coordinates) {
  const params = state.detail?.params || {};
  const maxEdge = Number(params.压缩最长边) || 1440;
  const quality = Math.min(1, Math.max(0.3, Number(params.压缩质量) || 0.8));
  const source = await imageSource(file);
  const width = source.width || source.naturalWidth;
  const height = source.height || source.naturalHeight;
  const scale = Math.min(1, maxEdge / Math.max(width, height));
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(width * scale));
  canvas.height = Math.max(1, Math.round(height * scale));
  const context = canvas.getContext('2d');
  context.drawImage(source, 0, 0, canvas.width, canvas.height);
  if (source.close) source.close();

  const lines = PhotoTpl.watermarkLines(params, ctx, coordinates);
  if (lines.length) {
    let fontSize = Math.max(18, Math.round(canvas.width / 34));
    let lineHeight = Math.round(fontSize * 1.45);
    let padX = Math.round(fontSize * 0.7);
    let padY = Math.round(fontSize * 0.5);
    let margin = Math.round(fontSize * 0.55);
    const maxHeight = canvas.height * 0.55;
    let boxHeight = lines.length * lineHeight + padY * 2;
    if (boxHeight > maxHeight) {
      const ratio = maxHeight / boxHeight;
      fontSize = Math.max(14, Math.round(fontSize * ratio));
      lineHeight = Math.round(fontSize * 1.45);
      padX = Math.round(fontSize * 0.7);
      padY = Math.round(fontSize * 0.5);
      margin = Math.round(fontSize * 0.55);
      boxHeight = lines.length * lineHeight + padY * 2;
    }
    context.font = `${fontSize}px system-ui,'PingFang SC','Microsoft YaHei',sans-serif`;
    context.textAlign = 'left';
    context.textBaseline = 'bottom';
    let textWidth = 0;
    for (const line of lines) textWidth = Math.max(textWidth, context.measureText(line).width);
    const boxWidth = Math.max(Math.round(canvas.width * 0.3),
      Math.min(canvas.width - margin * 2, Math.ceil(textWidth) + padX * 2));
    const boxX = margin;
    const boxY = Math.max(margin, canvas.height - boxHeight - margin);
    const radius = Math.round(fontSize * 0.35);
    context.fillStyle = 'rgba(255,255,255,.62)';
    context.beginPath();
    context.moveTo(boxX + radius, boxY);
    context.lineTo(boxX + boxWidth - radius, boxY);
    context.quadraticCurveTo(boxX + boxWidth, boxY, boxX + boxWidth, boxY + radius);
    context.lineTo(boxX + boxWidth, boxY + boxHeight - radius);
    context.quadraticCurveTo(boxX + boxWidth, boxY + boxHeight, boxX + boxWidth - radius, boxY + boxHeight);
    context.lineTo(boxX + radius, boxY + boxHeight);
    context.quadraticCurveTo(boxX, boxY + boxHeight, boxX, boxY + boxHeight - radius);
    context.lineTo(boxX, boxY + radius);
    context.quadraticCurveTo(boxX, boxY, boxX + radius, boxY);
    context.closePath();
    context.fill();
    context.fillStyle = '#111';
    for (let index = lines.length - 1; index >= 0; index -= 1) {
      const y = boxY + boxHeight - padY - (lines.length - 1 - index) * lineHeight;
      context.fillText(lines[index], boxX + padX, y);
    }
  }
  return new Promise((resolve, reject) => canvas.toBlob(
    (blob) => (blob ? resolve(blob) : reject(new Error('图片编码失败'))), 'image/jpeg', quality));
}

/* ── 拍照（v1.5）：只存手机相册，不上传服务器 ──────────────────────
   链路：原生相机 takePhoto → 取回原片 → 读 EXIF（时间/坐标）→ Canvas 压缩+水印
        → 回写 EXIF → 原生 savePhoto 写入 Pictures/{参数「目录」}/{参数「文件名」}.jpg
   任何跨端失败都不静默：宁可报错让调查员重拍，也不要照片存丢。
   旧 APK（没有 AppPermissions 插件）明确提示升级，不再退回"上传服务器"这条已下线路径。 */
function isNativeApp() {
  return !!(window.Capacitor && typeof window.Capacitor.isNativePlatform === 'function'
    && window.Capacitor.isNativePlatform());
}

function nativePlugin() {
  const plugins = window.Capacitor && window.Capacitor.Plugins;
  return (plugins && plugins.AppPermissions) || null;
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
    reader.onerror = reject;
    reader.readAsDataURL(blob);
  });
}

/* ── 相机返回补存（v1.5.1，doc/011）────────────────────────────────
   鸿蒙/EMUI 的相机是独立 Activity，内存紧张时会把承载页面的 WebView 一起回收：
   拍完回来页面是全新加载的，takePhoto 的 Promise 连同状态栏一起消失，
   照片只留在 App 缓存里，相册里当然找不到（现场反馈：相机开了、拍完闪回、什么都没有）。

   对策：点「拍照」前把「在哪个小班/哪块样地拍的」写进 localStorage；原生侧在启动相机前
   把原片路径写进 SharedPreferences。页面回来（或下次进 App）先问 getLastPhoto：
   拿到原片 → 恢复路由 → 继续走压缩/水印/存相册。补存窗口 15 分钟，过期不再打扰。 */
const PENDING_CAPTURE_KEY = 'forest_pending_capture';
const PENDING_CAPTURE_MS = 15 * 60 * 1000;
let captureBusy = false;
let captureSeq = 0;          // 每次拍照 +1；补存接管后旧 Promise 回来就作废，避免同一张存两次
let captureStartedAt = 0;    // 本次拍照开始时刻；8 秒内不做「卡住」判定

function savePendingCapture(info) {
  try { localStorage.setItem(PENDING_CAPTURE_KEY, JSON.stringify(info)); } catch (_) { /* 隐私模式写不进去就退化为不补存 */ }
}

function readPendingCapture() {
  try { return JSON.parse(localStorage.getItem(PENDING_CAPTURE_KEY) || 'null'); } catch (_) { return null; }
}

function clearPendingCapture() {
  try { localStorage.removeItem(PENDING_CAPTURE_KEY); } catch (_) { /* 同上 */ }
}

function withTimeout(promise, ms, message) {
  return Promise.race([
    promise,
    new Promise((_, reject) => setTimeout(() => reject(new Error(message)), ms)),
  ]);
}

/** 把原生侧的原片读成 File：优先走 Capacitor 本地文件服务，失败再让原生读 base64。 */
async function photoFromPath(path, plugin) {
  if (!path) throw new Error('相机没有返回照片');
  let blob = null;
  // 原生桥优先：CapacitorHttp 开启后可能拦截本地 fetch，原生读 base64 最稳
  if (plugin && typeof plugin.readPhoto === 'function') {
    try {
      const raw = await plugin.readPhoto({ path });
      const base64 = String((raw && raw.base64) || '');
      if (base64) blob = dataUrlToBlob(`data:image/jpeg;base64,${base64}`);
    } catch (_) { blob = null; }
  }
  if (!blob) {
    try {
      const src = window.Capacitor.convertFileSrc ? window.Capacitor.convertFileSrc(path) : path;
      const candidate = await (await fetch(src)).blob();
      // 跨源拿到的可能是一页 HTML（不是图片），按内容类型判断，别把 HTML 当照片送进 Canvas
      if (candidate.size > 0 && (!candidate.type || candidate.type.startsWith('image/'))) blob = candidate;
    } catch (_) { /* 落到下面的错误提示 */ }
  }
  if (!blob || !blob.size) throw new Error('读取相机照片失败');
  const name = String(path).split('/').pop() || 'capture.jpg';
  return new File([blob], name, { type: 'image/jpeg' });
}

/** 问原生要「拍了但还没存相册」的原片（页面被重载时唯一的线索）。 */
async function lastNativePhoto(plugin) {
  if (!plugin || typeof plugin.getLastPhoto !== 'function') return null;
  try {
    const shot = await plugin.getLastPhoto({ consume: false });
    return shot && shot.path ? shot : null;
  } catch (_) { return null; }
}

async function clearNativeMarker(plugin) {
  if (plugin && typeof plugin.clearLastPhoto === 'function') {
    try { await plugin.clearLastPhoto(); } catch (_) { /* 标记清理失败不影响成品 */ }
  }
}

/** 原生相机拍一张，返回 File；没有插件时返回 null，由调用方回退到 capture 输入框。 */
async function nativeCapture() {
  const plugin = nativePlugin();
  if (!isNativeApp() || !plugin || typeof plugin.takePhoto !== 'function') return null;
  let shot = null;
  try {
    // 不设超时的话，鸿蒙上回调丢失会让按钮一直灰着、状态停在「正在打开相机…」
    shot = await withTimeout(plugin.takePhoto({}), 150000, '相机没有返回结果');
  } catch (error) {
    shot = await lastNativePhoto(plugin);      // 华为常见：回 CANCELED / 回调丢失，但原片已写盘
    if (!shot) throw error;
  }
  if (!shot || !shot.path) throw new Error('相机没有返回照片');
  // 先把标记清掉再读文件：标记还在 = 这次拍照的 Promise 没回来（页面重载/回调丢失），
  // 补存流程才该接管；清早了也不会丢，路径已经在 shot.path 里。
  await clearNativeMarker(plugin);
  const file = await photoFromPath(shot.path, plugin);
  if (typeof plugin.removeCacheFile === 'function') {
    try { await plugin.removeCacheFile({ path: shot.path }); } catch (_) { /* 缓存清理失败不影响出图 */ }
  }
  return file;
}

async function handlePhoto(file) {
  if (!file || !state.detail) return;
  if (!file.type.startsWith('image/')) {
    toast('请用相机拍照（不再支持从相册选择）', true);
    return;
  }
  const plot = currentPlot();
  if (!plot) {
    toast('当前小班还没有样地', true);
    return;
  }
  const params = state.detail.params || {};
  $('#photoStatus').textContent = '正在读取定位与水印…';
  $('#takePhoto').disabled = true;
  try {
    const meta = await photoExif(file);
    const coordinates = (meta && meta.lat != null)
      ? `${meta.lat.toFixed(5)}, ${meta.lng.toFixed(5)}`
      : await currentCoordinates();
    const ctx = PhotoTpl.context(params, {
      township: state.detail.fields.township,
      village: state.detail.fields.village,
      compartment: state.detail.fields.compartment,
      number: state.detail.fields.number,
      plotNo: plot.plot_no,
    }, meta && meta.takenAt ? meta.takenAt : new Date());
    const blob = await keepExif(file, await compressPhoto(file, ctx, coordinates));
    const name = `${PhotoTpl.photoName(params, ctx)}.jpg`;
    const subdir = PhotoTpl.albumSubdir(params, ctx);

    let savedWhere = '';
    let savedPath = '';
    const plugin = nativePlugin();
    if (isNativeApp()) {
      // App 内只认相册这一条路：失败必须让调查员看见，不能悄悄"看起来存了"
      if (!plugin || typeof plugin.savePhoto !== 'function') {
        throw new Error('当前 App 版本不支持存相册，请更新到 v1.1 后再拍照');
      }
      try {
        const saved = await plugin.savePhoto({ base64: await blobToBase64(blob), name, subdir });
        savedPath = (saved && saved.path) || '';
      } catch (err) {
        throw new Error(`存入相册失败：${err.message || err}`);
      }
      savedWhere = savedPath ? `已存入相册：${savedPath}` : `已存入相册 Pictures/${subdir}/${name}`;
    } else {
      // 浏览器调试：直接下载到本机（页面没有相册写入权限）
      const link = document.createElement('a');
      link.href = URL.createObjectURL(blob);
      link.download = name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 5000);
      savedPath = name;
      savedWhere = `已下载到本机：${name}`;
    }

    const dir = savedPath.includes('/')
      ? savedPath.slice(0, savedPath.lastIndexOf('/'))
      : `Pictures/${subdir}`;
    recordShot({
      name,
      dir,
      path: savedPath || `Pictures/${subdir}/${name}`,
      at: ctx.时间显示,
      size: Math.round(blob.size / 1024),
    });
    renderPhotos();
    $('#photoStatus').textContent = `${savedWhere}（${Math.round(blob.size / 1024)} KB，压缩 `
      + `${Math.max(0, Math.round((1 - blob.size / file.size) * 100))}%${meta ? '，EXIF 已回写' : ''}）`;
    toast('照片已存入手机相册');
  } catch (error) {
    $('#photoStatus').textContent = error.message;
    toast(`拍照失败：${error.message}`, true);
  } finally {
    $('#takePhoto').disabled = false;
    $('#photoInput').value = '';
  }
}

/** 拍照入口：原生相机优先，浏览器/旧包回退到 capture 输入框（只调相机，无相册入口）。 */
async function startPhoto() {
  if (!state.detail || !currentPlot()) return;
  if (isNativeApp() && !nativePlugin()) {
    toast('当前 App 版本过旧，请更新后再拍照（旧版没有相册保存能力）', true);
    return;
  }
  const plugin = nativePlugin();
  if (isNativeApp() && plugin && typeof plugin.takePhoto === 'function') {
    captureBusy = true;
    // 先记下「在哪个小班/哪块样地拍的」：页面被相机顶掉后，回来只能靠这条记录对齐水印
    savePendingCapture({
      subId: state.detail.id,
      plotId: state.plotId,
      at: Date.now(),
    });
    const seq = ++captureSeq;
    captureStartedAt = Date.now();
    $('#takePhoto').disabled = true;
    $('#photoStatus').textContent = '正在打开相机…';
    try {
      const file = await nativeCapture();
      if (seq !== captureSeq) return;      // 结果已被「补存」路径接管，别再存一遍
      if (file) await handlePhoto(file);
    } catch (error) {
      if (seq !== captureSeq) return;
      $('#photoStatus').textContent = error.message;
      toast(`相机启动失败：${error.message}`, true);
    } finally {
      if (seq === captureSeq) {
        captureBusy = false;
        $('#takePhoto').disabled = false;
        clearPendingCapture();
      }
    }
    return;
  }
  $('#photoInput').click();
}

/** 页面被系统重载后回到 App：把上一次拍的原片补存进相册（15 分钟窗口内）。 */
async function resumePendingCapture() {
  const pending = readPendingCapture();
  if (!pending || !isNativeApp()) return;
  const plugin = nativePlugin();
  if (!plugin || typeof plugin.getLastPhoto !== 'function') { clearPendingCapture(); return; }
  if (Date.now() - (pending.at || 0) > PENDING_CAPTURE_MS) { clearPendingCapture(); return; }
  const shot = await lastNativePhoto(plugin);
  if (!shot) { clearPendingCapture(); return; }      // 相机里直接取消了，没留下原片
  await finishPendingShot(shot, pending);
}

/** takePhoto 的 Promise 卡住没回来（回调丢失）时，靠「系统说文件已经落盘」把这次拍照接过来。 */
async function adoptStuckCapture() {
  if (!captureBusy || Date.now() - captureStartedAt < 8000) return;   // 正常流程还没结束，不抢
  const pending = readPendingCapture();
  if (!pending) return;
  const plugin = nativePlugin();
  const shot = await lastNativePhoto(plugin);
  if (!shot) return;                                  // 人还在相机里，不用管
  captureSeq += 1;                                    // 作废卡住的那次调用
  await finishPendingShot(shot, pending);
}

/** 补存主流程：恢复路由 → 读原片 → 压缩/水印 → 存相册。两条入口（重载/卡死）共用。 */
async function finishPendingShot(shot, pending) {
  const plugin = nativePlugin();
  clearPendingCapture();
  await clearNativeMarker(plugin);       // 先删标记：后续任何一次补存探测都不会再捡到这张
  captureBusy = true;
  $('#takePhoto').disabled = true;
  $('#photoStatus').textContent = '正在补存刚才拍的相片…';
  try {
    if (!state.detail || state.detail.id !== pending.subId || state.plotId !== pending.plotId) {
      location.hash = `#/sub/${pending.subId}/${pending.plotId}`;   // 重载后 hash 丢失，先回原样地
      const ready = await waitForDetail(pending.subId, 5000);
      if (!ready) throw new Error('没能回到原样地，请手动进入该样地后重拍');
    }
    const file = await photoFromPath(shot.path, plugin);
    await handlePhoto(file);
    await clearNativeMarker(plugin);
    if (plugin && typeof plugin.removeCacheFile === 'function') {
      try { await plugin.removeCacheFile({ path: shot.path }); } catch (_) { /* 同上 */ }
    }
  } catch (error) {
    $('#photoStatus').textContent = error.message;
    toast(`补存相册失败：${error.message}`, true);
  } finally {
    captureBusy = false;
    $('#takePhoto').disabled = false;
  }
}

/** 等详情页加载到指定小班（重载后要等 API 回来才能命水印、目录）。 */
function waitForDetail(subId, timeout) {
  return new Promise((resolve) => {
    const started = Date.now();
    const timer = setInterval(() => {
      if (state.detail && state.detail.id === subId) { clearInterval(timer); resolve(true); return; }
      if (Date.now() - started > timeout) { clearInterval(timer); resolve(false); }
    }, 120);
  });
}

function trackCacheKey() {
  return state.detail && state.plotId ? `forest_track_plot_${state.plotId}` : '';
}

function readTrackCache() {
  try { return JSON.parse(localStorage.getItem(trackCacheKey()) || '[]'); } catch (_) { return []; }
}

function trackOnline() {
  return state.sync ? (state.sync.online && !state.sync.offline) : (navigator.onLine !== false);
}

function initTrackMap() {
  if (state.map) {
    state.map.remove();
    state.map = null;
  }
  state.map = L.map('trackMap', { zoomControl: true, attributionControl: true }).setView([24.4, 102.5], 10);
  if (trackOnline()) {
    // 卫星底图是 Esri 在线瓦片：离线时降级为无底图（轨迹线、起终点标记照常画）
    L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
      maxZoom: 19, attribution: 'Esri World Imagery',
    }).addTo(state.map);
  }
  state.polyline = L.polyline([], { color: '#36e27d', weight: 4, opacity: .95 }).addTo(state.map);
  setTimeout(() => state.map?.invalidateSize(), 100);
}

function trackDistance() {
  let total = 0;
  for (let index = 1; index < state.trackPoints.length; index += 1) {
    const a = state.trackPoints[index - 1];
    const b = state.trackPoints[index];
    const rad = Math.PI / 180;
    const dLat = (b.lat - a.lat) * rad;
    const dLng = (b.lng - a.lng) * rad;
    const value = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dLng / 2) ** 2;
    total += 6371000 * 2 * Math.atan2(Math.sqrt(value), Math.sqrt(1 - value));
  }
  return total;
}

function updateTrackUI(fit = false) {
  if (!state.detail) return;
  const points = state.trackPoints;
  $('#trackPoints').textContent = points.length;
  $('#trackDistance').textContent = (trackDistance() / 1000).toFixed(2);
  $('#trackBadge').textContent = state.recording ? '记录中' : points.length ? '已保存' : '未记录';
  $('#trackBadge').classList.toggle('active', state.recording);
  $('#toggleTrack').textContent = state.recording ? '停止并保存' : points.length ? '继续记录' : '开始记录';
  $('#toggleTrack').classList.toggle('recording', state.recording);
  const exportLink = $('#exportTrack');
  exportLink.classList.toggle('disabled', !points.length);
  exportLink.setAttribute('aria-disabled', points.length ? 'false' : 'true');
  exportLink.href = points.length && currentPlot()
    ? url(`/api/subcompartments/${state.detail.id}/plots/${currentPlot().id}/track.gpx`) : '#';
  if (state.polyline) {
    const latLngs = points.map((point) => [point.lat, point.lng]);
    state.polyline.setLatLngs(latLngs);
    state.markers.forEach((marker) => marker.remove());
    state.markers = [];
    if (points.length) {
      const first = L.marker(latLngs[0], { icon: L.divIcon({ className: '', html: '<span class="track-marker">起</span>', iconSize: [22, 22] }) }).addTo(state.map);
      state.markers.push(first);
      if (points.length > 1) {
        const last = L.marker(latLngs.at(-1), { icon: L.divIcon({ className: '', html: '<span class="track-marker end">终</span>', iconSize: [22, 22] }) }).addTo(state.map);
        state.markers.push(last);
      }
      if (fit) state.map.fitBounds(state.polyline.getBounds(), { padding: [28, 28], maxZoom: 18 });
    }
  }
}

function addTrackPoint(position) {
  // 采样间隔由「程序参数」控制：watchPosition 本身按系统频率回调，这里按时间窗节流
  const gap = (Number(state.detail?.params?.轨迹采样间隔) || 5) * 1000;
  const now = Date.now();
  if (state.lastTrackAt && now - state.lastTrackAt < gap) return;
  state.lastTrackAt = now;
  const point = {
    lat: position.coords.latitude, lng: position.coords.longitude, timestamp: position.timestamp || Date.now(),
    accuracy: position.coords.accuracy ?? null,
  };
  const previous = state.trackPoints.at(-1);
  if (previous?.timestamp === point.timestamp) return;
  state.trackPoints.push(point);
  $('#trackAccuracy').textContent = point.accuracy ? `定位精度 ±${Math.round(point.accuracy)} m` : '定位已更新';
  updateTrackUI(state.trackPoints.length === 1);
  if (state.map && state.trackPoints.length > 1) state.map.panTo([point.lat, point.lng], { animate: true });
  // 每 5 个点落一次本机库（IndexedDB），不再依赖 localStorage 的 5MB 配额
  if (state.trackPoints.length % 5 === 0) saveTrack(false);
}

function startTracking() {
  if (!navigator.geolocation) {
    toast('当前浏览器不支持定位', true);
    return;
  }
  state.recording = true;
  $('#trackStatus').textContent = '正在获取卫星定位，请保持页面开启并允许定位权限。';
  state.watchId = navigator.geolocation.watchPosition(addTrackPoint, (error) => {
    $('#trackStatus').textContent = `定位失败：${error.message}`;
    toast(`定位失败：${error.message}`, true);
  }, { enableHighAccuracy: true, maximumAge: 1000, timeout: 15000 });
  updateTrackUI();
}

function stopTracking(save = true) {
  if (state.watchId !== null && navigator.geolocation) navigator.geolocation.clearWatch(state.watchId);
  state.watchId = null;
  state.lastTrackAt = 0;
  const wasRecording = state.recording;
  state.recording = false;
  if (state.detail) {
    updateTrackUI();
    if (save && (wasRecording || state.trackPoints.length)) saveTrack(true);
  }
}

async function saveTrack(notify = true) {
  const plot = currentPlot();
  if (!state.detail || !plot) return;
  const subId = state.detail.id;
  const plotId = plot.id;
  $('#trackStatus').textContent = '正在保存轨迹…';
  try {
    // 本地优先：写本机库并排队同步，断网也能保存
    const data = await Repo.saveTrack(subId, plotId, state.trackPoints);
    if (plot.id === plotId || plot.id < 0) {
      plot.track = data.points;
      plot.track_distance = data.distance;
    }
    if (state.detail?.id === subId && currentPlot() === plot) {
      const offline = state.sync && (state.sync.offline || !state.sync.online);
      $('#trackStatus').textContent = `轨迹已保存，共 ${data.points.length} 个定位点`
        + (offline || (state.sync?.pending || 0) > 0 ? '（本机，待同步）。' : '。');
    }
    if (notify) toast('卫星轨迹已保存');
  } catch (error) {
    $('#trackStatus').textContent = '轨迹保存失败，轨迹点仍保留在当前页面内存，请检查存储空间后重试。';
    if (notify) toast(`轨迹保存失败：${error.message}`, true);
  }
}

async function handleRoute() {
  clearTimeout(state.saveTimer);
  const hash = location.hash || '#/';
  const projectMatch = hash.match(/^#\/project\/([a-f0-9]+)$/);
  // 样地号可以是负数：离线新增的样地在同步前用负数临时 id（见 repo.js nextTempPlotId），
  // 正则不接受负数的话，＋新增样地或点临时样地会掉回项目列表，进不了调查表
  const subMatch = hash.match(/^#\/sub\/(\d+)(?:\/(-?\d+))?$/);
  if (subMatch) await loadDetail(subMatch[1], subMatch[2]);
  else if (projectMatch) await loadProject(projectMatch[1]);
  else await loadProjects();
}

$('#backButton').addEventListener('click', () => {
  if (state.detail && !$('#detailView').classList.contains('hidden')) {
    if (state.saveRevision) saveSurvey();
    navigate(`#/project/${state.detail.project_id}`);
  } else navigate('#/');
});
[['#filterSection', 'section'], ['#filterTownship', 'township'], ['#filterVillage', 'village']].forEach(([selector, field]) => {
  $(selector).addEventListener('change', (event) => {
    state.filters[field] = event.target.value;
    if (field === 'section') { state.filters.township = ''; state.filters.village = ''; }
    if (field === 'township') state.filters.village = '';
    populateFilters();
    renderSubcompartments();
  });
});
let filterTimer;
$('#filterNumber').addEventListener('input', (event) => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => {
    state.filters.number = event.target.value;
    renderSubcompartments();
  }, 200);
});
$('#resetFilters').addEventListener('click', () => {
  state.filters = { section: '', township: '', village: '', number: '' };
  $('#filterNumber').value = '';
  populateFilters();
  renderSubcompartments();
});
$('#surveyTable').addEventListener('input', (event) => {
  if (event.target.classList.contains('survey-input')) updateSurveyInput(event.target);
});
$('#surveyTable').addEventListener('change', (event) => {
  const input = event.target;
  // 失焦/回车后把树高补齐成 1 位小数（8 → 8.0）；输入过程中不补，避免打断「8.5」的连续输入
  if (input.classList.contains('survey-input') && input.dataset.type === 'height') {
    const raw = input.value === '' ? null : Math.max(0, Number(input.value) || 0);
    input.value = raw === null ? '' : OfflineCore.roundHeight(raw).toFixed(1);
  }
  const select = event.target.closest('.slot-select');
  if (select) changeSlot(Number(select.dataset.slot), select.value);
});
$('#surveyTable').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-step]');
  if (!button) return;
  const selector = `input[data-type="${button.dataset.type}"][data-dbh="${button.dataset.dbh}"]${button.dataset.species ? `[data-species="${CSS.escape(button.dataset.species)}"]` : ''}`;
  const input = $('#surveyTable').querySelector(selector);
  input.value = Math.max(0, (Number(input.value) || 0) + Number(button.dataset.step));
  updateSurveyInput(input);
});
$('#plotNumber').addEventListener('change', (event) => renamePlot(event.target.value));
$('#plotNumber').addEventListener('keydown', (event) => {
  if (event.key === 'Enter') { event.preventDefault(); event.target.blur(); }
});
$('#addPlot').addEventListener('click', addPlot);
$('#deletePlot').addEventListener('click', deletePlot);
// 树种列提示里的「按参数重置树种列」（提示区 innerHTML 会重写，所以用委托）
$('#slotNotice').addEventListener('click', (event) => {
  if (event.target.closest('[data-reset-slots]')) resetSlotsByParams();
});
$('#takePhoto').addEventListener('click', startPhoto);
$('#photoInput').addEventListener('change', (event) => handlePhoto(event.target.files[0]));
$('#toggleTrack').addEventListener('click', () => state.recording ? stopTracking(true) : startTracking());
$('#saveTrack').addEventListener('click', () => saveTrack(true));
function downloadBlob(content, filename, mime) {
  const blob = content instanceof Blob ? content : new Blob([content], { type: mime || 'application/octet-stream' });
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 5000);
}

$('#exportTrack').addEventListener('click', (event) => {
  event.preventDefault();
  const plot = currentPlot();
  if (!state.trackPoints.length || !state.detail || !plot) return;
  try {
    // 离线也能导出：前端按与后端 plot_gpx 相同的结构生成 GPX
    const xml = OfflineCore.buildGpx(state.detail.fields || {}, plot, state.trackPoints);
    downloadBlob(xml, `track_${state.detail.id}_${plot.id}.gpx`, 'application/gpx+xml');
    toast('已导出 GPX（本机生成）');
  } catch (error) {
    toast(`导出 GPX 失败：${error.message}`, true);
  }
});

function applyExportGate() {
  const link = $('#exportAll');
  if (!link) return;
  const sync = state.sync || {};
  const blocked = !sync.available ? false
    : (!sync.online || sync.offline || (sync.pending || 0) > 0 || !!sync.authBlocked);
  link.classList.toggle('export-locked', blocked);
  link.setAttribute('aria-disabled', blocked ? 'true' : 'false');
  link.title = blocked
    ? '导出 Excel 需联网且本机无未同步改动（先同步再导出，避免导出旧数据）' : '';
}

$('#exportAll').addEventListener('click', (event) => {
  const sync = state.sync || {};
  if (sync.available === false) return;
  if (!sync.online || sync.offline) {
    event.preventDefault();
    toast('离线模式不能导出 Excel，请联网后再导出', true);
    return;
  }
  if ((sync.pending || 0) > 0) {
    event.preventDefault();
    toast(`还有 ${sync.pending} 项改动未同步，请先同步再导出，避免导出旧数据`, true);
  }
});

function describeOp(op) {
  const labels = {
    'survey.save': '调查数据', 'track.save': '轨迹', 'slots.save': '树种槽位',
    'plot.rename': '样地号', 'plot.delete': '删除样地', 'plot.add': '新增样地',
  };
  return labels[op && op.type] || (op && op.type) || '改动';
}

async function promptConflict() {
  state.conflictPromptTimer = null;
  if (state.promptingConflict) return;
  state.promptingConflict = true;
  try {
    const op = await Repo.firstConflict();
    if (!op) return;
    const answer = window.confirm(
      `同步冲突（${describeOp(op)}）\n${op.error || '服务器上的数据已被其他设备修改。'}\n\n`
      + '点「确定」= 以本机为准，覆盖服务器版本；\n点「取消」= 采用服务器版本，放弃本机这项改动。',
    );
    await Repo.resolveConflict(op.seq, answer ? 'local' : 'server');
  } catch (error) {
    toast(`处理冲突失败：${error.message}`, true);
  } finally {
    state.promptingConflict = false;
    if ((state.sync?.conflicts || 0) > 0 && !state.conflictPromptTimer) {
      state.conflictPromptTimer = setTimeout(promptConflict, 400);
    }
  }
}

async function promptFailed() {
  try {
    const op = await Repo.firstFailed();
    if (!op) return;
    const answer = window.confirm(
      `有一项改动被服务器拒绝（${describeOp(op)}）\n${op.error || '服务器没有接受这项改动。'}\n\n`
      + '点「确定」= 放弃这项本机改动（服务器上已有的数据不受影响）；\n点「取消」= 先留着，稍后再处理。',
    );
    if (answer) await Repo.discardOp(op.seq);
  } catch (error) {
    toast(`放弃改动失败：${error.message}`, true);
  }
}

function renderSyncUI(snapshot) {
  const badge = $('#syncBadge');
  const bar = $('#offlineBar');
  if (!badge || !bar) return;
  if (snapshot.available === false) {
    badge.classList.add('hidden');
    bar.classList.add('hidden');
    applyExportGate();
    return;
  }
  const offline = snapshot.offline || !snapshot.online;
  let badgeText = '';
  let badgeClass = '';
  if (snapshot.authBlocked) { badgeText = '账号不一致'; badgeClass = 'error'; }
  else if (snapshot.syncing) { badgeText = `同步中…${snapshot.pending ? ` ${snapshot.pending}` : ''}`; badgeClass = 'saving'; }
  else if (snapshot.conflicts > 0) { badgeText = `待处理冲突 ${snapshot.conflicts}`; badgeClass = 'error'; }
  else if (snapshot.failed > 0) { badgeText = `有 ${snapshot.failed} 项被拒绝`; badgeClass = 'error'; }
  else if (snapshot.pending > 0) { badgeText = offline ? `离线 · 待同步 ${snapshot.pending} 项` : `待同步 ${snapshot.pending} 项`; badgeClass = 'saving'; }
  else if (offline) { badgeText = '离线'; badgeClass = 'offline'; }
  else if (snapshot.lastSyncAt) { badgeText = '已同步'; badgeClass = 'ok'; }
  if (badgeText) {
    badge.textContent = badgeText;
    badge.className = `sync-badge ${badgeClass}`;
    badge.classList.remove('hidden');
    badge.title = [snapshot.lastError,
      snapshot.lastSyncAt ? `最近同步 ${formatDate(snapshot.lastSyncAt)}` : ''].filter(Boolean).join(' · ');
  } else {
    badge.classList.add('hidden');
  }

  const parts = [];
  if (snapshot.authBlocked) {
    parts.push(snapshot.authError || '本机存在其他账号未同步改动');
  } else {
    if (offline) parts.push('离线模式（可查看与录入，联网后自动同步）');
    if (snapshot.pending > 0) parts.push(`待同步 ${snapshot.pending} 项${snapshot.syncing ? '（同步中…）' : ''}`);
    if (snapshot.failed > 0) parts.push(`有 ${snapshot.failed} 项被服务器拒绝`);
    if (snapshot.lastError && !snapshot.syncing) parts.push(snapshot.lastError);
  }
  const showBar = snapshot.authBlocked || offline || snapshot.pending > 0 || snapshot.failed > 0 || !!snapshot.lastError;
  bar.classList.toggle('hidden', !showBar);
  $('#offlineText').textContent = parts.join(' · ');
  const syncButton = $('#syncNow');
  syncButton.classList.toggle('hidden', !(snapshot.online && !snapshot.authBlocked && snapshot.pending > 0));
  syncButton.disabled = !!snapshot.syncing;
  const discardButton = $('#discardFailed');
  if (discardButton) discardButton.classList.toggle('hidden', !(snapshot.failed > 0 && !snapshot.authBlocked));

  applyExportGate();

  if (state.detail && !state.saveTimer && !state.saveInFlight) {
    const node = $('#saveStatus');
    if (node && !node.classList.contains('error')) {
      if (snapshot.pending > 0 && (node.textContent === '已保存' || node.textContent.startsWith('已存本机'))) {
        setSaveStatus(`已存本机 · 待同步 ${snapshot.pending}`, 'saving');
      } else if (snapshot.pending === 0 && !offline && node.textContent.startsWith('已存本机')) {
        setSaveStatus('已保存');
      }
    }
  }

  if (snapshot.conflicts > 0 && snapshot.online && !snapshot.syncing && !state.conflictPromptTimer) {
    state.conflictPromptTimer = setTimeout(promptConflict, 250);
  }
}

function handleRepoState(snapshot) {
  const wasOnline = state.lastOnline;
  const onlineNow = snapshot.online && !snapshot.offline;
  state.sync = snapshot;
  state.repoAvailable = snapshot.available !== false;
  renderSyncUI(snapshot);
  if (wasOnline !== onlineNow) {
    state.lastOnline = onlineNow;
    if (state.detail && state.detail.params?.has_track !== false
        && !$('#detailView').classList.contains('hidden')) {
      initTrackMap();
      updateTrackUI(true);
      applyParamsToDetail();
    }
    if (onlineNow) {
      // 网络恢复：重新拉取项目列表/当前项目（同步引擎会自动回放 Outbox）
      if (!$('#projectsView').classList.contains('hidden')) loadProjects();
    }
  }
}

function handlePlotRemapped(subId, oldId, newId) {
  try {
    const newKey = shotsKey(subId, newId);
    [shotsKey(subId, oldId), `forest_shots_plot_${oldId}`].forEach((oldKey) => {
      const value = localStorage.getItem(oldKey);
      if (value == null) return;
      if (localStorage.getItem(newKey) == null) localStorage.setItem(newKey, value);
      localStorage.removeItem(oldKey);
    });
    const pending = readPendingCapture();
    if (pending && pending.subId === subId && pending.plotId === oldId) {
      savePendingCapture({ ...pending, plotId: newId });
    }
  } catch (_) {}
  if (state.detail && state.detail.id === subId) {
    (state.detail.plots || []).forEach((plot) => { if (plot.id === oldId) plot.id = newId; });
    if (state.plotId === oldId) {
      state.plotId = newId;
      try { history.replaceState(null, '', `#/sub/${subId}/${newId}`); } catch (_) {}
    }
    if (!$('#detailView').classList.contains('hidden')) {
      renderPlotBar();
      renderPhotos();
      updateTrackUI();
    }
  }
  if (state.project) {
    const row = (state.project.subcompartments || []).find((item) => item.id === subId);
    if (row && Array.isArray(row.plots)) {
      row.plots.forEach((plot) => { if (plot.id === oldId) plot.id = newId; });
    }
    if (!$('#subcompartmentsView').classList.contains('hidden')) renderSubcompartments();
  }
}

function handleServerReplaced(subId) {
  if (state.detail && state.detail.id === subId) {
    Repo.getDetail(subId).then((detail) => {
      if (!state.detail || state.detail.id !== subId) return;
      applyDetail(detail, state.plotId);
      if (detail.params?.has_track !== false) initTrackMap();
      toast('已采用服务器版本');
    }).catch((error) => toast(`刷新服务器版本失败：${error.message}`, true));
  }
  if (state.project && state.project.id) {
    Repo.getProject(state.project.id).then((project) => {
      if (!state.project || state.project.id !== project.id) return;
      state.project = project;
      if (!$('#subcompartmentsView').classList.contains('hidden')) renderSubcompartments();
    }).catch(() => {});
  }
}

$('#syncBadge').addEventListener('click', () => { Repo.syncNow().catch(() => {}); });
$('#syncNow').addEventListener('click', async () => {
  try {
    await Repo.syncNow();
    const sync = state.sync || {};
    if ((sync.pending || 0) === 0 && !sync.lastError) toast('已全部同步');
    else if (sync.lastError) toast(sync.lastError, true);
  } catch (error) {
    toast(`同步失败：${error.message}`, true);
  }
});
$('#discardFailed').addEventListener('click', promptFailed);
$('#prefetchAll').addEventListener('click', async () => {
  const button = $('#prefetchAll');
  if (!button) return;
  button.disabled = true;
  try {
    const summary = await Repo.prefetchAll((progress) => {
      $('#offlineBar').classList.remove('hidden');
      $('#offlineText').textContent = `正在下载离线数据 ${progress.index}/${progress.total}：${progress.name}`
        + (progress.status === 'failed' ? '（失败）' : '');
    });
    const parts = [`共 ${summary.total} 个项目`, `更新 ${summary.updated} 个`, `已缓存 ${summary.cached} 个`];
    if (summary.skipped) parts.push(`跳过 ${summary.skipped} 个（待同步改动未清）`);
    if (summary.failed.length) parts.push(`失败 ${summary.failed.length} 个：${summary.failed[0].name}（${summary.failed[0].error}）`);
    toast(`离线数据下载完成：${parts.join('，')}`, summary.failed.length > 0);
    await loadProjects();
  } catch (error) {
    toast(`下载离线数据失败：${error.message}`, true);
  } finally {
    button.disabled = false;
    handleRepoState(Repo.getState());
  }
});
window.addEventListener('hashchange', handleRoute);
// 页面被系统回收前（切后台被杀、关标签页）把还没落库的调查表与轨迹冲一次
window.addEventListener('pagehide', () => {
  if (!state.detail || $('#detailView').classList.contains('hidden')) return;
  if (state.saveTimer) saveSurvey();
  if (state.trackPoints.length) saveTrack(false);
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden && state.detail && !$('#detailView').classList.contains('hidden')) {
    if (state.saveTimer) saveSurvey();
    if (state.trackPoints.length) saveTrack(false);
    return;
  }
  if (!document.hidden) {
    setTimeout(resumePendingCapture, 400);   // 从相机回来：页面被重载过
    setTimeout(adoptStuckCapture, 2600);     // 从相机回来：页面没重载但回调丢了
    clearInterval(state.recoverTimer);
    state.recoverTimer = setInterval(() => {
      if (document.hidden || !captureBusy) { clearInterval(state.recoverTimer); state.recoverTimer = null; return; }
      adoptStuckCapture();
    }, 5000);
  }
});

$('#logoutButton').addEventListener('click', async () => {
  let target = '/forest/logout';
  const pending = state.sync?.pending || 0;
  if (pending > 0) {
    const ok = window.confirm(
      `本机还有 ${pending} 项改动尚未同步到服务器。\n退出登录会清除这些本机改动（服务器上已有的数据不受影响），确定退出？`,
    );
    if (!ok) return;
  }
  const online = state.sync ? (state.sync.online && !state.sync.offline) : (navigator.onLine !== false);
  if (!online) {
    const ok = window.confirm('当前无网络：退出后本机离线数据与登录缓存将被清除。确定退出？');
    if (!ok) return;
  }
  try {
    if (online) {
      const payload = await fetch(url('/api/logout'), { method: 'POST' }).then((r) => r.json()).catch(() => null);
      target = payload?.logout_url || target;
    }
  } catch (_) {}
  try { await Repo.logout(); } catch (_) {}
  state.me = null;
  state.detail = null;
  state.project = null;
  if (online) location.href = Repo.authUrl(target);
  else showLogin();
});

function registerOfflineShell() {
  // 浏览器端断网能打开页面靠 Service Worker 缓存外壳；数据仍在 IndexedDB 里。
  // APK 内置页（BASE 是绝对地址）自带全部资源，不需要也不应该注册。
  if (!('serviceWorker' in navigator) || /^https?:\/\//i.test(BASE)) return;
  navigator.serviceWorker.register(`${BASE}/sw.js`, { updateViaCache: 'none' })
    .then((registration) => {
      // 首次访问时 SW 还没接管页面，导航响应进不了缓存：让它自己补存一次外壳
      const ensure = () => registration.active?.postMessage({ type: 'ENSURE_SHELL' });
      if (registration.active) ensure();
      else navigator.serviceWorker.ready.then(ensure);
      // 装不上就当场说：等到野外断网才发现打不开就晚了
      const installing = registration.installing;
      if (installing) {
        installing.addEventListener('statechange', () => {
          if (installing.state === 'redundant' && !registration.active) {
            toast('离线外壳安装失败：断网时可能打不开页面，请刷新重试', true);
          }
        });
      }
    })
    .catch(() => toast('离线外壳注册失败：断网时可能打不开页面', true));
}

async function bootstrap() {
  registerOfflineShell();
  if (!Repo) {
    // repo.js 没加载成功（脚本 404/被拦）：后面所有读写都依赖它，只能停在登录页说明
    showLogin();
    return;
  }
  try {
    const init = await Repo.init({
      onStateChange: handleRepoState,
      onRemapped: handlePlotRemapped,
      onServerReplaced: handleServerReplaced,
    });
    state.repoAvailable = !!init.available;
    const auth = await Repo.checkAuth();
    if (!auth.me) {
      showLogin(auth.login_url);
      if (auth.expired) toast(Repo.getState().authError || '离线登录已过期，请联网重新登录', true);
      else if (auth.offline) toast('本机还没有验证过的登录身份：请联网登录一次，之后断网也能打开', true);
      return;
    }
    state.me = auth.me;
    hideLogin();
    updateTopbar();
    if (auth.blocked) toast(state.sync.authError || '本机存在其他账号的未同步改动', true);
    if (!state.repoAvailable) toast('本机存储不可用：已退回在线模式', true);
    else if (auth.offline) toast('离线模式：使用上次验证的登录身份，可正常查看与录入');
    handleRepoState(Repo.getState());
    await handleRoute();
    setTimeout(resumePendingCapture, 600);   // 上次被相机顶掉、今天重新进 App 时补存
  } catch (error) {
    toast(error.message, true);
    showLogin();
  }
}

bootstrap();
