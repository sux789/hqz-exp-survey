const $ = (selector) => document.querySelector(selector);
const BASE = (document.querySelector('meta[name="exp-base"]')?.content || '').replace(/\/+$/, '');
const url = (path) => `${BASE}${path.startsWith('/') ? path : `/${path}`}`;

const state = { me: null, projects: [], target: null, file: null, toastTimer: null };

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
  state.toastTimer = setTimeout(() => node.classList.add('hidden'), 3800);
}

async function api(path, options = {}) {
  const response = await fetch(url(path), options);
  const type = response.headers.get('content-type') || '';
  const payload = type.includes('application/json') ? await response.json() : null;
  if (response.status === 401) {
    location.href = payload?.login_url || '/forest/login';
    throw new Error('请先登录');
  }
  if (!response.ok) throw new Error(payload?.error || `请求失败（${response.status}）`);
  return payload;
}

function formatTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false });
}

function paramSummary(params) {
  if (!params) return '—';
  const features = (params.功能 || []).join(' · ') || '无功能';
  const hide = params.不显示列?.length ? ` · 隐藏 ${params.不显示列.length} 列` : '';
  // 「调查树种」空着 = 调查页回退成按树种组成拆分，必须让人一眼看见（最容易漏填的一项）
  const fixed = (params.调查树种 || []).filter(Boolean);
  const auto = (params.默认代用树种 || []).filter(Boolean);
  const species = fixed.length
    ? `调查树种 ${fixed.length} 个：${escapeHtml(fixed.join('、'))}`
    : '<span class="param-warn">调查树种未填 → 按树种组成拆分</span>';
  // 没写「树种公式代用」时系统默认借「其他阔叶」，借了谁必须在这里点出来，否则算错也没人知道
  const borrow = auto.length
    ? `<small class="param-warn">默认借「其他阔叶」：${escapeHtml(auto.join('、'))}</small>`
    : '';
  return `<strong>${escapeHtml(features)}</strong><small>${params.压缩最长边}px / 质量 ${params.压缩质量}${escapeHtml(hide)}</small><small>${species}</small>${borrow}`;
}

// ── 项目列表 ──────────────────────────────────────────────
function projectRow(project) {
  // 软删除（C25）：is_active=0 仍在后台可见，只是从 App 列表与调查页消失
  const archived = project.is_active === 0;
  const disabled = archived
    ? 'disabled title="项目已隐藏，请先恢复"'
    : (project.can_overwrite ? '' : 'disabled title="只有上传人本人或管理员可以覆盖"');
  const name = `<strong>${escapeHtml(project.filename)}${archived ? '<span class="tag-hidden">已隐藏</span>' : ''}</strong><small>${escapeHtml(project.id.slice(0, 8))}</small>`;
  const actions = archived
    ? `<button class="button secondary small" type="button" data-restore="${project.id}">恢复显示</button>
       <a class="button secondary small" href="${url(`/admin/api/projects/${project.id}/source`)}">下载源文件</a>`
    : `<button class="button secondary small" type="button" data-update="${project.id}" ${disabled}>覆盖更新</button>
       <a class="button secondary small" href="${url(`/admin/api/projects/${project.id}/source`)}">下载源文件</a>
       <button class="button danger small" type="button" data-archive="${project.id}">隐藏</button>`;
  return `<tr class="${archived ? 'archived' : ''}">
      <td>${name}</td>
      <td>${project.subcompartment_count}</td>
      <td>${paramSummary(project.params)}</td>
      <td>${escapeHtml(project.uploader || '—')}</td>
      <td>${formatTime(project.uploaded_at)}</td>
      <td class="row-actions">${actions}</td>
    </tr>`;
}

async function loadProjects() {
  const data = await api('/admin/api/projects');
  state.projects = data.projects;
  $('#projectRows').innerHTML = state.projects.map(projectRow).join('');
  const hidden = state.projects.filter((project) => project.is_active === 0).length;
  const active = state.projects.length - hidden;
  $('#projectCount').textContent = hidden ? `在用 ${active} 个 · 已隐藏 ${hidden} 个` : `${active} 个`;
  $('#emptyProjects').classList.toggle('hidden', state.projects.length > 0);
  document.querySelectorAll('[data-update]').forEach((button) => {
    button.addEventListener('click', () => openUpdate(button.dataset.update));
  });
  document.querySelectorAll('[data-archive]').forEach((button) => {
    button.addEventListener('click', () => archiveProject(button.dataset.archive));
  });
  document.querySelectorAll('[data-restore]').forEach((button) => {
    button.addEventListener('click', () => restoreProject(button.dataset.restore));
  });
}

async function archiveProject(projectId) {
  const project = state.projects.find((item) => item.id === projectId);
  if (!project) return;
  // 与覆盖同一条确认口径：手打文件名，避免把「隐藏」点成误操作
  const typed = window.prompt(
    `隐藏后不会删除任何数据：源文件、小班、样地、调查、照片、轨迹全部保留，\n`
    + `只是 App 列表和调查页不再显示，随时可在本页「恢复显示」。\n\n`
    + `请照原样输入项目文件名确认：`,
  );
  if (typed === null) return;
  if (typed.trim() !== project.filename) {
    toast('确认名称不一致：请照原样输入项目文件名', true);
    return;
  }
  const form = new FormData();
  form.append('confirm', typed.trim());
  try {
    await api(`/admin/api/projects/${projectId}/archive`, { method: 'POST', body: form });
    toast('已隐藏：数据保留，可在「已隐藏」行恢复');
    await loadProjects();
  } catch (error) {
    toast(error.message, true);
  }
}

async function restoreProject(projectId) {
  try {
    await api(`/admin/api/projects/${projectId}/restore`, { method: 'POST' });
    toast('已恢复显示');
    await loadProjects();
  } catch (error) {
    toast(error.message, true);
  }
}

// ── 上传新项目 ────────────────────────────────────────────
function bindNewFile() {
  $('#newFile').addEventListener('change', (event) => {
    state.file = event.target.files[0] || null;
    $('#newFileName').textContent = state.file ? state.file.name : '点击选择或拖入 .xlsx 文件';
    $('#uploadBtn').disabled = !state.file;
  });
  ['dragenter', 'dragover'].forEach((name) => $('#dropBox').addEventListener(name, (event) => {
    event.preventDefault();
    $('#dropBox').classList.add('dragging');
  }));
  ['dragleave', 'drop'].forEach((name) => $('#dropBox').addEventListener(name, (event) => {
    event.preventDefault();
    $('#dropBox').classList.remove('dragging');
  }));
  $('#dropBox').addEventListener('drop', (event) => {
    const file = event.dataTransfer.files[0];
    if (!file) return;
    state.file = file;
    $('#newFileName').textContent = file.name;
    $('#uploadBtn').disabled = false;
  });
  $('#uploadBtn').addEventListener('click', async () => {
    if (!state.file) return;
    const message = $('#uploadMsg');
    message.textContent = `正在上传并解析 ${state.file.name}…`;
    $('#uploadBtn').disabled = true;
    const form = new FormData();
    form.append('file', state.file);
    try {
      const data = await api('/admin/api/projects', { method: 'POST', body: form });
      message.textContent = `已导入 ${data.project.subcompartment_count} 个小班`;
      toast('上传成功');
      state.file = null;
      $('#newFile').value = '';
      $('#newFileName').textContent = '点击选择或拖入 .xlsx 文件';
      await loadProjects();
    } catch (error) {
      message.textContent = error.message;
      toast(error.message, true);
    } finally {
      $('#uploadBtn').disabled = !state.file;
    }
  });
}

// ── 覆盖更新 ──────────────────────────────────────────────
function resetUpdate() {
  state.target = null;
  state.file = null;
  $('#updateFile').value = '';
  $('#updateFileName').textContent = '选择新的 Excel 文件';
  $('#previewBtn').disabled = true;
  $('#previewBox').classList.add('hidden');
  $('#previewBox').innerHTML = '';
  $('#confirmBox').classList.add('hidden');
  $('#confirmName').value = '';
  $('#updateMsg').textContent = '';
  $('#updateError').textContent = '';
}

function openUpdate(projectId) {
  const project = state.projects.find((item) => item.id === projectId);
  if (!project) return;
  resetUpdate();
  state.target = project;
  $('#updateTarget').innerHTML = `目标项目：<strong>${escapeHtml(project.filename)}</strong> · ${project.subcompartment_count} 个小班`;
  $('#updateModal').classList.remove('hidden');
}

function previewHtml(preview) {
  // 对齐口径由服务端算：参数「唯一ID列」可能不是小班号，文案必须跟着变（v1.8.8）
  const idColumn = preview.id_column || '小班号';
  const items = [
    [`按${idColumn}匹配`, preview.matched, '保留调查数据、照片与轨迹'],
    ['新增小班', preview.added, '追加到列表末尾'],
    ['仅旧表有', preview.kept_old, '不会被删除，仍可在 App 中查看'],
  ];
  return `<div class="preview-grid">${items.map(([label, count, note]) => `
    <div><span>${label}</span><strong>${count}</strong><small>${note}</small></div>`).join('')}</div>
    <p class="preview-total">旧 ${preview.old_total} → 新 ${preview.new_total} 条</p>
    ${preview.added_numbers?.length ? `<p class="preview-note">新增示例：${preview.added_numbers.map(escapeHtml).join('、')}</p>` : ''}
    ${preview.kept_numbers?.length ? `<p class="preview-note">仅旧表示例：${preview.kept_numbers.map(escapeHtml).join('、')}</p>` : ''}`;
}

function bindUpdate() {
  $('#updateClose').addEventListener('click', () => $('#updateModal').classList.add('hidden'));
  $('#updateFile').addEventListener('change', (event) => {
    state.file = event.target.files[0] || null;
    $('#updateFileName').textContent = state.file ? state.file.name : '选择新的 Excel 文件';
    $('#previewBtn').disabled = !state.file;
    $('#confirmBox').classList.add('hidden');
    $('#previewBox').classList.add('hidden');
  });

  $('#previewBtn').addEventListener('click', async () => {
    if (!state.file || !state.target) return;
    const form = new FormData();
    form.append('file', state.file);
    $('#updateMsg').textContent = '正在预检…';
    $('#previewBtn').disabled = true;
    $('#updateError').textContent = '';
    try {
      const data = await api(`/admin/api/projects/${state.target.id}/update?dry=1`, { method: 'POST', body: form });
      $('#previewBox').innerHTML = previewHtml(data.preview);
      $('#previewBox').classList.remove('hidden');
      $('#confirmBox').classList.remove('hidden');
      $('#updateMsg').textContent = '预检完成，请确认覆盖';
    } catch (error) {
      $('#updateError').textContent = error.message;
      toast(error.message, true);
    } finally {
      $('#previewBtn').disabled = !state.file;
    }
  });

  $('#submitBtn').addEventListener('click', async () => {
    if (!state.file || !state.target) return;
    const confirmName = $('#confirmName').value.trim();
    if (confirmName !== state.target.filename) {
      $('#updateError').textContent = '确认名称不一致：请照原样输入当前项目文件名';
      return;
    }
    const form = new FormData();
    form.append('file', state.file);
    form.append('confirm', confirmName);
    $('#updateError').textContent = '';
    $('#submitBtn').disabled = true;
    $('#updateMsg').textContent = '正在写入…';
    try {
      const data = await api(`/admin/api/projects/${state.target.id}/update`, { method: 'POST', body: form });
      toast(`已更新：匹配 ${data.preview.matched}、新增 ${data.preview.added}`);
      $('#updateModal').classList.add('hidden');
      await loadProjects();
    } catch (error) {
      $('#updateError').textContent = error.message;
      toast(error.message, true);
    } finally {
      $('#submitBtn').disabled = false;
    }
  });
}

// ── 操作日志（v1.9）───────────────────────────────────────
const ACTION_LABELS = {
  'survey.save': '调查录入', 'slots.save': '树种槽位', 'track.save': '轨迹保存',
  'plot.add': '新增样地', 'plot.rename': '改样地号', 'plot.delete': '删除样地',
  'photo.upload': '上传照片', 'project.upload': '上传项目', 'project.update': '覆盖更新',
  'project.archive': '隐藏项目', 'project.restore': '恢复项目', 'project.export': '导出 Excel',
  'project.source': '下载源文件', 'project.snapshot': '下载离线数据',
};

function auditRow(log) {
  const offline = log.source === 'offline-replay';
  const when = formatTime(log.at);
  const clientAt = offline && log.client_at ? formatTime(log.client_at) : '';
  const action = ACTION_LABELS[log.action] || log.action;
  const target = [log.target, log.project_id ? `项目 ${String(log.project_id).slice(0, 8)}` : '']
    .filter(Boolean).join(' · ');
  const detail = Object.keys(log.detail || {}).length
    ? JSON.stringify(log.detail).slice(0, 300) : '—';
  const meta = [log.sub_id ? `小班 ${log.sub_id}` : '', log.plot_id ? `样地 ${log.plot_id}` : '',
    log.device_id ? `设备 ${String(log.device_id).slice(0, 12)}` : '',
    log.client_version || ''].filter(Boolean).join(' · ');
  return `<tr>
    <td>${escapeHtml(when)}${clientAt ? `<small>离线发生 ${escapeHtml(clientAt)}</small>` : ''}</td>
    <td>${escapeHtml(log.actor || '—')}${log.role ? `<small>${escapeHtml(log.role)}</small>` : ''}</td>
    <td>${escapeHtml(action)}${log.action !== action ? `<small>${escapeHtml(log.action)}</small>` : ''}
      ${offline ? '<small>离线回放</small>' : ''}</td>
    <td>${escapeHtml(target || '—')}${meta ? `<small>${escapeHtml(meta)}</small>` : ''}
      ${log.error ? `<small class="param-warn">${escapeHtml(log.error)}</small>` : ''}</td>
    <td><div class="audit-detail">${escapeHtml(detail)}</div>
      ${log.client_mutation_id ? `<small>${escapeHtml(String(log.client_mutation_id).slice(0, 22))}</small>` : ''}</td>
  </tr>`;
}

async function loadAuditLogs() {
  try {
    const data = await api('/admin/api/audit-logs?limit=100');
    const logs = data.logs || [];
    $('#auditRows').innerHTML = logs.map(auditRow).join('');
    $('#emptyLogs').classList.toggle('hidden', logs.length > 0);
  } catch (error) {
    toast(`读取操作日志失败：${error.message}`, true);
  }
}

// ── 启动 ──────────────────────────────────────────────────
$('#refreshLogs').addEventListener('click', loadAuditLogs);
$('#logoutButton').addEventListener('click', async () => {
  let target = '/forest/logout';
  try {
    const payload = await api('/api/logout', { method: 'POST' });
    target = payload?.logout_url || target;
  } catch (_) {}
  location.href = target;
});

async function init() {
  try {
    const me = await api('/api/me');
    if (!me.user || me.role !== 'admin') {
      location.href = `${BASE}/`;
      return;
    }
    state.me = me;
    const nameNode = $('#currentUser');
    if (nameNode) nameNode.textContent = me.display_name || me.user;
    bindNewFile();
    bindUpdate();
    await loadProjects();
    await loadAuditLogs();
  } catch (error) {
    toast(error.message, true);
  }
}

init();
