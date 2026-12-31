/* cachy-UI - Frontend Logic */

let currentTab = 'dashboard';
let term = null;
let ws = null;
let fitAddon = null;
let refreshInterval = null;
let wifiStatusData = null;
let selectedWifiNetwork = null;
let pendingTerminalCwd = null;
let terminalExitNotified = false;
// --- リモートデスクトップ (SelfRDP 内蔵) ---
let rdpModule = null;
let rdpSession = null;
let rdpInputAbort = null;
let rdpConnected = false;
let rdpResizeObserver = null;
let vncConnected = false;

// リモート操作の認証情報はブラウザの localStorage にのみ保持する。
// gitリポジトリ / サーバー上のファイルには書き込まないため push 対象外。
const RDP_USER_KEY = 'cachyui_rdp_username';
const RDP_PASSWORD_KEY = 'cachyui_rdp_password';
const RDP_SAVE_PASSWORD_KEY = 'cachyui_rdp_save_password';
const RDP_VIEWMODE_KEY = 'cachyui_rdp_viewmode';
const RDP_RESOLUTION_KEY = 'cachyui_rdp_resolution';
const VNC_SIZE_KEY = 'cachyui_vnc_size';

const TERM_SESSION_KEY = 'cachyui_terminal_session';
const TERM_SESSION_RE = /^[A-Za-z0-9_-]{8,64}$/;

// --- Tab Navigation ---
// すべての連携アプリを cachy-UI と同一オリジンで右ペインに埋め込むため、
// 別タブを開く外部ツールはなくなった (互換のため空セットを残す)。
const EXTERNAL_TABS = new Set([]);
document.querySelectorAll('.nav-links li').forEach(li => {
  li.addEventListener('click', () => {
    if (EXTERNAL_TABS.has(li.dataset.tab)) return;
    switchTab(li.dataset.tab);
  });
});

// 左上のロゴを押すとサイドバーをアイコンのみに切り替える (もう一度で戻す)
function toggleSidebar() {
  const collapsed = document.body.classList.toggle('sidebar-collapsed');
  document.querySelectorAll('.nav-links li, .btn-sidebar').forEach(el => {
    if (collapsed) {
      const label = el.querySelector('span');
      if (label) el.title = label.textContent.trim();
    } else {
      el.removeAttribute('title');
    }
  });
}

function switchTab(tab) {
  if (EXTERNAL_TABS.has(tab)) return;
  currentTab = tab;
  document.querySelectorAll('.nav-links li').forEach(l => l.classList.toggle('active', l.dataset.tab === tab));
  document.querySelectorAll('.tab-content').forEach(t => t.classList.toggle('active', t.id === `tab-${tab}`));
  // 埋め込みアプリのときだけ幅の上限を外す
  const contentEl = document.querySelector('.content');
  if (contentEl) {
    contentEl.classList.toggle(
      'embedded-app-active',
      ['selfcode', 'diskmanager', 'selfex', 'vmmanager', 'easylxd'].includes(tab)
    );
  }

  // Load data for the tab
  if (tab === 'dashboard') loadDashboard();
  else if (tab === 'services') loadServices();
  else if (tab === 'packages') {} // Don't auto-check
  else if (tab === 'ports') {} // Don't auto-scan
  else if (tab === 'terminal') {
    if (!ws || (ws.readyState !== WebSocket.OPEN && ws.readyState !== WebSocket.CONNECTING)) {
      connectTerminal();
    } else if (fitAddon && ws.readyState === WebSocket.OPEN) {
      setTimeout(() => fitAddon.fit(), 50);
    }
  } else if (tab === 'wifi') {
    loadWifiStatus();
  } else if (tab === 'disks') {
    loadDisks();
  } else if (tab === 'limine') {
    loadLimine();
  } else if (tab === 'backup') {
    loadBackupPage();
  } else if (tab === 'snapper') {
    loadSnapperPage();
  } else if (tab === 'apps') {
    loadAppsPage();
  } else if (tab === 'ai-browser') {
    loadAiBrowserPage();
  } else if (tab === 'remotedesktop') {
    loadRemoteDesktopPage();
  } else if (tab === 'selfcode') {
    loadSelfcodePage();
  } else if (tab === 'diskmanager') {
    loadDiskManagerPage();
  } else if (tab === 'selfex') {
    loadSelfexPage();
  } else if (tab === 'vmmanager') {
    loadVMManagerPage();
  } else if (tab === 'easylxd') {
    loadEasyLXDPage();
  } else if (tab === 'fleet') {
    loadFleetPage();
  }
}

// 「cachy-UIリフレッシュ」ボタンは location.reload() (ブラウザリロード) で新版の
// HTML/app.js も確実に再取得する。そのためこの関数は廃止した。

async function restartCachyUI(auto = false) {
  // auto=true の場合は確認ダイアログを出さずに再起動する (アップデート完了後の自動連携用)
  if (!auto && !confirm('cachy-UIを再起動しますか？')) return false;
  try {
    const resp = await fetch('/api/cachyui/restart', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      if (!auto) {
        showStatus('cachy-UIを再起動しました。3秒後にページを更新します。', 'success');
        setTimeout(() => location.reload(), 3000);
      }
      return true;
    } else {
      showStatus(`再起動に失敗しました: ${data.errors || data.stderr}`, 'error');
      return false;
    }
  } catch (e) {
    showStatus(`再起動エラー: ${e.message}`, 'error');
    return false;
  }
}

// 再起動後の復旧待ち (アップデート完了後の自動連携用)
async function waitForCachyUI(timeoutMs = 60000) {
  const start = Date.now();
  // 再起動開始直後は旧プロセスがまだ応答するため、少し待ってから確認する
  await new Promise(r => setTimeout(r, 4000));
  while (Date.now() - start < timeoutMs) {
    try {
      const resp = await fetch('/api/system/info', { cache: 'no-store' });
      if (resp.ok) return true;
    } catch (e) {
      // 再起動中は接続失敗するので継続する
    }
    await new Promise(r => setTimeout(r, 2000));
  }
  return false;
}

// アップデート完了後の自動連携: 再起動 → リフレッシュ → リロード
async function autoRestartAndRefreshAfterUpdate(syncSummary, syncFailed) {
  showStatus(
    syncSummary
      ? `アップデート完了！${syncSummary} 自動で「cachy-UI再起動」を実行します...`
      : 'アップデート完了！自動で「cachy-UI再起動」を実行します...',
    syncFailed ? 'error' : 'success'
  );
  const ok = await restartCachyUI(true);
  if (!ok) {
    showStatus('自動再起動に失敗しました。サイドバーの「cachy-UI再起動」を手動で実行してください', 'error');
    return;
  }
  showStatus('cachy-UIを再起動中...復旧後に自動でリフレッシュします', 'info');
  const back = await waitForCachyUI(60000);
  if (!back) {
    showStatus('再起動コマンドを送信しました。ページを手動で更新してください', 'info');
    setTimeout(() => location.reload(), 2000);
    return;
  }
  showStatus('再起動完了！ページを再読み込みします', 'success');
  // 新版の app.js/index.html を確実に取得するためリロードする
  setTimeout(() => location.reload(), 1000);
}

async function rebootSystem() {
  if (!confirm('PC（サーバー本体）を再起動しますか？\n再起動中はサーバーおよびcachy-UIへの接続が一時的に切断されます。')) return;
  try {
    const resp = await fetch('/api/system/reboot', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      showStatus('PCの再起動を開始しました。しばらく待ってから再度アクセスしてください。', 'info');
    } else {
      showStatus(`PC再起動に失敗しました: ${data.message || data.errors}`, 'error');
    }
  } catch (e) {
    showStatus('PCの再起動コマンドを送信しました。サーバーが再起動中です...', 'info');
  }
}

// ===== cachy-UI update =====
let cachyuiUpdateState = null; // { t, phase }

function formatBundledSyncSummary(data) {
  const list = data && Array.isArray(data.bundled_sync) ? data.bundled_sync : [];
  if (!list.length) return '';
  const ja = { success: '成功', skipped: 'スキップ', failed: '失敗' };
  return '同梱アプリ自動更新: ' + list.map(x => `${x.label || x.app}=${ja[x.status] || x.status}`).join(' / ') + '。';
}

async function updateCachyUI() {
  if (!confirm('cachy-UIを更新しますか？\nGitHubから最新版を取得してセットアップします。\n\n・完了前に同梱アプリ (selfcode / EasyLXD / selfEx) も自動更新します (未インストールはスキップ)\n・完了まで数分かかる場合があります\n・完了後は自動で「cachy-UI再起動」→「cachy-UIリフレッシュ」を実行します')) return;

  showStatus('アップデートを開始しています...', 'info');
  try {
    const resp = await fetch('/api/system/selfupdate', { method: 'POST' });
    const data = await resp.json();
    if (!data.success) {
      showStatus(data.message || 'アップデートを開始できませんでした', 'error');
      return;
    }
  } catch (e) {
    showStatus(`アップデート開始エラー: ${e.message}`, 'error');
    return;
  }
  cachyuiUpdateState = { t: Date.now(), phase: 'watching' };
  showStatus('アップデート実行中... このページを開いたままお待ちください', 'info');
  pollServuiUpdate();
}

function pollServuiUpdate() {
  const st = cachyuiUpdateState;
  if (!st || st.phase !== 'watching') return;
  fetch('/api/system/selfupdate/status', { cache: 'no-store' })
    .then(r => {
      if (!r.ok) throw new Error('not ok');
      return r.json();
    })
    .then(data => {
      if (!st || st.phase !== 'watching') return;
      if (data.done && !data.running) {
        st.phase = 'done';
        // アップデート完了後は自動で再起動→リフレッシュを実行する
        const syncSummary = formatBundledSyncSummary(data);
        const syncFailed = Array.isArray(data.bundled_sync)
          && data.bundled_sync.some(x => x.status === 'failed');
        autoRestartAndRefreshAfterUpdate(syncSummary, syncFailed);
        return;
      }
      const syncCount = Array.isArray(data.bundled_sync) ? data.bundled_sync.length : 0;
      if (syncCount > (st.syncCount || 0)) {
        st.syncCount = syncCount;
        showStatus(formatBundledSyncSummary(data), 'info');
      }
      if (!data.running && !data.done) {
        st.phase = 'done';
        const lastLine = (data.log || '').trim().split('\n').filter(Boolean).pop() || '';
        showStatus(`アップデートに失敗しました ${lastLine.slice(0, 120)}`, 'error');
        return;
      }
      if (Date.now() - st.t > 60 * 60 * 1000) {
        st.phase = 'done';
        showStatus('アップデートの状態を確認できませんでした（タイムアウト）', 'error');
        return;
      }
      setTimeout(pollServuiUpdate, 3000);
    })
    .catch(() => {
      if (!st || st.phase !== 'watching') return;
      setTimeout(pollServuiUpdate, 3000);
    });
}

async function shutdownSystem() {
  if (!confirm('PC（サーバー本体）をシャットダウンしますか？\nシャットダウン後はサーバーの電源が切れ、cachy-UIにアクセスできなくなります。')) return;
  try {
    const resp = await fetch('/api/system/shutdown', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      showStatus('PCのシャットダウンを開始しました。サーバーの電源が切れます。', 'info');
    } else {
      showStatus(`PCシャットダウンに失敗しました: ${data.message || data.errors}`, 'error');
    }
  } catch (e) {
    showStatus('PCのシャットダウンコマンドを送信しました。サーバーがシャットダウン中です...', 'info');
  }
}


// --- Dashboard ---
async function loadDashboard() {
  try {
    const resp = await fetch('/api/system/info');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    if (!data || !data.cpu || !data.memory || !data.disk) {
      throw new Error('ダッシュボードの応答が不正です');
    }

    // サイドバーのホスト名表示
    const hostEl = document.getElementById('sidebar-hostname');
    if (hostEl && data.hostname) hostEl.textContent = data.hostname;

    // CPU
    const cpuPct = data.cpu.percent;
    document.getElementById('cpu-usage').textContent = `${cpuPct}%`;
    const cpuBar = document.getElementById('cpu-bar');
    cpuBar.style.width = `${cpuPct}%`;
    cpuBar.className = `stat-bar-fill ${cpuPct > 80 ? 'danger' : cpuPct > 60 ? 'warn' : ''}`;
    
    // CPU Temperature
    const tempEl = document.getElementById('cpu-temp-detail');
    if (tempEl) {
      if (data.cpu.temp !== null && data.cpu.temp !== undefined) {
        const tempVal = data.cpu.temp;
        const tempClass = tempVal >= 80 ? 'text-danger' : tempVal >= 65 ? 'text-warn' : 'text-accent';
        tempEl.innerHTML = `CPU温度: <span class="${tempClass}">${tempVal}°C</span>`;
      } else {
        tempEl.textContent = 'CPU温度: --';
      }
    }

    // CPUの種類 (/proc/cpuinfo の model name)
    const cpuModelEl = document.getElementById('cpu-model');
    if (cpuModelEl) {
      cpuModelEl.textContent = `CPU: ${data.cpu.model || '--'}`;
    }

    document.getElementById('cpu-detail').textContent =
      `${data.cpu.count_physical}コア | Load: ${data.cpu.load_avg['1min']} / ${data.cpu.load_avg['5min']} / ${data.cpu.load_avg['15min']}`;

    // Memory
    const memPct = data.memory.percent;
    document.getElementById('mem-usage').textContent = `${memPct}%`;
    const memBar = document.getElementById('mem-bar');
    memBar.style.width = `${memPct}%`;
    memBar.className = `stat-bar-fill ${memPct > 80 ? 'danger' : memPct > 60 ? 'warn' : ''}`;
    const memUsedGB = (data.memory.used / 1073741824).toFixed(1);
    const memTotalGB = (data.memory.total / 1073741824).toFixed(1);
    const memVmGB = data.memory.vm_used > 0
      ? (Math.min(data.memory.vm_used, data.memory.used) / 1073741824).toFixed(1)
      : null;
    document.getElementById('mem-detail').textContent = (memVmGB && Number(memVmGB) > 0)
      ? `${memUsedGB} GB (VM ${memVmGB} GB) / ${memTotalGB} GB`
      : `${memUsedGB} GB / ${memTotalGB} GB`;
    const memTypeEl = document.getElementById('mem-type');
    if (memTypeEl) {
      memTypeEl.textContent = `メモリ: ${data.memory.type || '--'}`;
    }

    // Disk
    const diskPct = data.disk.percent;
    document.getElementById('disk-usage').textContent = `${diskPct}%`;
    const diskBar = document.getElementById('disk-bar');
    diskBar.style.width = `${diskPct}%`;
    diskBar.className = `stat-bar-fill ${diskPct > 80 ? 'danger' : diskPct > 60 ? 'warn' : ''}`;
    const diskUsedGB = (data.disk.used / 1073741824).toFixed(1);
    const diskTotalGB = (data.disk.total / 1073741824).toFixed(1);
    document.getElementById('disk-detail').textContent = `${diskUsedGB} GB / ${diskTotalGB} GB`;
    const diskTypeEl = document.getElementById('disk-type');
    if (diskTypeEl) {
      diskTypeEl.textContent = `ディスク: ${data.disk.type || '--'}`;
    }

    // System info
    const uptimeH = Math.floor(data.uptime_seconds / 3600);
    const uptimeM = Math.floor((data.uptime_seconds % 3600) / 60);
    document.getElementById('sys-info').textContent =
      `ホスト名: ${data.hostname}\n` +
      `OS: ${data.os}\n` +
      `カーネル: ${data.kernel}\n` +
      `稼働時間: ${uptimeH}h ${uptimeM}m\n` +
      `ネット送信: ${(data.network.bytes_sent / 1048576).toFixed(1)} MB\n` +
      `ネット受信: ${(data.network.bytes_recv / 1048576).toFixed(1)} MB`;

    // Processes
    const procResp = await fetch('/api/system/processes');
    const procs = await procResp.json();
    const procList = document.getElementById('proc-list');
    procList.innerHTML = procs.map(p => `
      <tr>
        <td>${p.pid}</td>
        <td>${escapeHtml(p.name)}</td>
        <td>${p.cpu.toFixed(1)}</td>
        <td>${p.memory.toFixed(1)}</td>
        <td>${escapeHtml(p.user)}</td>
      </tr>
    `).join('');

  } catch (e) {
    console.error('Dashboard load error:', e);
  }
}

// --- Ports ---
async function scanPorts() {
  const container = document.getElementById('ports-list-container');
  container.innerHTML = '<p class="muted">スキャン中...</p>';
  try {
    const resp = await fetch('/api/ports/listen');
    const text = await resp.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch (e) {
      container.innerHTML = `<p class="muted">サーバーエラー (${resp.status}): ${escapeHtml(text.slice(0, 200))}</p>`;
      return;
    }
    window._allPorts = data.ports;
    window._portIps = data.ips || [];
    renderIps(window._portIps);
    renderPorts(data.ports || []);
    if (data.error) {
      showStatus(`検出時に問題が発生しました: ${data.error}`, 'error');
    } else if (!resp.ok || !Array.isArray(data.ports)) {
      document.getElementById('ports-list-container').innerHTML =
        `<p class="muted">応答が不正です (HTTP ${resp.status})。cachy-UIの再起動が必要な可能性があります。</p>`;
    }
  } catch (e) {
    container.innerHTML = `<p class="muted">エラー: ${escapeHtml(e.message)}</p>`;
  }
}

function renderIps(ips) {
  if (!ips || !ips.length) return;
  const labels = { enp: 'LAN', tailscale: 'Tailscale' };
  const items = ips.map(ip => {
    const label = Object.keys(labels).find(k => ip.iface.startsWith(k));
    return `${label ? labels[label] : ip.iface}: ${ip.address}`;
  });
  document.getElementById('ports-status').innerHTML =
    `<span class="badge badge-active">IPアドレス</span> ${items.map(escapeHtml).join(' / ')}`;
}

function ifaceLabel(iface) {
  if (iface.startsWith('tailscale')) return 'Tailscale';
  if (iface.startsWith('enp') || iface.startsWith('eth') || iface.startsWith('ens')) return 'LAN';
  return iface;
}

function addressLabel(address) {
  const ip = window._portIps.find(i => i.address === address);
  if (ip) return ifaceLabel(ip.iface);
  if (address.startsWith('fd7a:115c:a1e0')) return 'Tailscale';
  return null;
}

function renderPorts(ports) {
  const tbody = ports.map(p => {
    const proc = p.processes.length
      ? `${p.processes.map(escapeHtml).join(', ')} <span class="muted">(PID ${p.pids.join(', ')})</span>`
      : '<span class="muted">-</span>';
    let access;
    const lan = p.lan_access || p.access;
    if (lan === 'lan') {
      access = '<span class="badge badge-active">✅ LANから可能</span>';
    } else if (lan === 'wan') {
      access = '<span class="badge badge-active" title="WireGuard は WAN からも到達可能">✅ LAN/WANから可能</span>';
    } else if (lan === 'tailnet') {
      access = '<span class="badge badge-other">🔒 Tailnet経由のみ</span>';
    } else if (lan === 'multicast') {
      access = '<span class="badge badge-other" title="224.0.0.251:5353 / 239.255.255.250:1900 宛のみ許可">⚠️ マルチキャストのみ</span>';
    } else if (lan === 'blocked') {
      access = '<span class="badge badge-inactive">🔒 LANから不可 (FW)</span>';
    } else if (lan === 'limited') {
      const label = addressLabel(p.address);
      access = label
        ? `<span class="badge badge-other" title="${escapeHtml(p.address)}">⚠️ ${escapeHtml(label)}経由のみ</span>`
        : `<span class="badge badge-other" title="${escapeHtml(p.address)}">⚠️ ${escapeHtml(p.address)} 経由のみ</span>`;
    } else {
      access = '<span class="badge badge-inactive">❌ ローカルのみ</span>';
    }
    return `
      <tr>
        <td>${p.port}<span class="muted">/${p.proto}</span></td>
        <td>${escapeHtml(p.address)}${p.scope ? `<span class="muted">%${escapeHtml(p.scope)}</span>` : ''}</td>
        <td>${proc}</td>
        <td>${access}</td>
      </tr>
    `;
  }).join('');
  document.getElementById('ports-list-container').innerHTML = `
    <table class="proc-table">
      <thead>
        <tr><th>ポート</th><th>バインドアドレス</th><th>プロセス</th><th>LANアクセス</th></tr>
      </thead>
      <tbody>${tbody || '<tr><td colspan="4" class="muted">リッスン中のサービスはありません。</td></tr>'}</tbody>
    </table>
  `;
}

// --- Services ---
async function loadServices() {
  try {
    const resp = await fetch('/api/services');
    const services = await resp.json();
    window._allServices = services;
    renderServices(services);
  } catch (e) {
    console.error('Services load error:', e);
  }
}

function renderServices(services) {
  const tbody = document.getElementById('service-list');
  tbody.innerHTML = services.map(s => {
    const badgeClass = s.active === 'active' ? 'badge-active' :
                       s.active === 'inactive' ? 'badge-inactive' : 'badge-other';
    const name = String(s.name || '');
    return `
      <tr>
        <td>${escapeHtml(name.replace('.service', ''))}</td>
        <td><span class="badge ${badgeClass}">${escapeHtml(s.active)}</span></td>
        <td>${escapeHtml(s.sub)}</td>
        <td>
          <div class="btn-group">
            <button class="btn btn-sm btn-success" onclick="serviceAction('${escapeJs(name)}','start')" title="開始"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>
            <button class="btn btn-sm btn-danger" onclick="serviceAction('${escapeJs(name)}','stop')" title="停止"><svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="1"/></svg></button>
            <button class="btn btn-sm btn-primary" onclick="serviceAction('${escapeJs(name)}','restart')" title="再起動"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 4v6h-6"/><path d="M20.49 15a9 9 0 11-2.12-9.36L23 10"/></svg></button>
            <button class="btn btn-sm btn-secondary" onclick="serviceDetail('${escapeJs(name)}')" title="詳細"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg></button>
          </div>
        </td>
      </tr>
    `;
  }).join('');
}

function filterServices() {
  if (!Array.isArray(window._allServices)) return;
  const q = document.getElementById('service-search').value.toLowerCase();
  const filtered = window._allServices.filter(s =>
    s.name.toLowerCase().includes(q)
  );
  renderServices(filtered);
}

async function serviceAction(name, action) {
  try {
    const resp = await fetch(`/api/services/${encodeURIComponent(name)}/${action}`, { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      showStatus(`サービスを${action === 'start' ? '開始' : action === 'stop' ? '停止' : '再起動'}しました: ${name}`, 'success');
    } else {
      showStatus(`操作に失敗しました: ${data.stderr || data.stdout}`, 'error');
    }
    loadServices();
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
}

async function serviceDetail(name) {
  try {
    const resp = await fetch(`/api/services/${encodeURIComponent(name)}/status`);
    const data = await resp.json();
    document.getElementById('service-detail-name').textContent = data.name;
    document.getElementById('service-detail-output').textContent = data.status_output;
    document.getElementById('service-detail').style.display = 'block';
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
}

// --- Packages ---
function sanitizeAptError(err) {
  if (!err) return '';
  return err
    .replace(/^WARNING: pacman does not have a stable CLI interface\..*\n?/gm, '')
    .trim();
}

async function checkUpdates() {
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> アップデート確認中...';

  try {
    const resp = await fetch('/api/packages/updates');
    const data = await resp.json();

    if (data.count === 0) {
      status.className = 'status-msg show success';
      status.textContent = '全パッケージが最新です。';
      document.getElementById('btn-upgrade-all').style.display = 'none';
      document.getElementById('btn-cachy-upgrade-all').style.display = 'none';
      document.getElementById('package-list-container').innerHTML =
        '<p class="muted">利用可能なアップデートはありません。</p>';
    } else {
      status.className = 'status-msg show info';
      status.textContent = `${data.count}個のパッケージがアップデート可能です。`;
      document.getElementById('btn-upgrade-all').style.display = 'inline-block';
      document.getElementById('btn-cachy-upgrade-all').style.display = 'none';

      const container = document.getElementById('package-list-container');
      container.innerHTML = data.packages.map(p => `
        <div class="package-item">
          <span>${escapeHtml(p.name)}</span>
          <button class="btn btn-sm btn-primary" onclick="upgradePackage('${escapeJs(p.name)}')">更新</button>
        </div>
      `).join('');
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

async function upgradePackage(name) {
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = `<span class="spinner"></span> ${name} を更新中...`;

  try {
    const resp = await fetch(`/api/packages/upgrade/${encodeURIComponent(name)}`, { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = `${name} を更新しました。`;
      checkUpdates();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

// --- Cachy-Update (公式 + AUR + Flatpak) ---
function cachyPackageRow(p, fn) {
  const detail = (p.info && p.info !== p.name) ? ` <span class="muted" style="font-size:0.75rem;">${escapeHtml(p.info)}</span>` : '';
  return `
    <div class="package-item">
      <span>${escapeHtml(p.name)}${detail}</span>
      <button class="btn btn-sm btn-primary" onclick="${fn}('${escapeJs(p.name)}')">更新</button>
    </div>`;
}

async function checkCachyUpdate() {
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> Cachy-Update確認中... (公式・AUR・Flatpakを確認するため時間がかかる場合があります)';

  try {
    const resp = await fetch('/api/packages/cachy-update');
    const data = await resp.json();

    document.getElementById('btn-upgrade-all').style.display = 'none';
    if (data.count === 0) {
      status.className = 'status-msg show success';
      status.textContent = '全パッケージが最新です (公式・AUR・Flatpak)。';
      document.getElementById('btn-cachy-upgrade-all').style.display = 'none';
      document.getElementById('package-list-container').innerHTML =
        '<p class="muted">利用可能なアップデートはありません。</p>';
      return;
    }

    status.className = 'status-msg show info';
    const parts = [];
    if (data.packages_count) parts.push(`公式 ${data.packages_count}件`);
    if (data.aur_count) parts.push(`AUR ${data.aur_count}件 (${escapeHtml(data.aur_helper || '')})`);
    if (data.flatpak_count) parts.push(`Flatpak ${data.flatpak_count}件`);
    status.innerHTML = `計${data.count}件のアップデートが可能です (${parts.join(' / ')})。`;
    document.getElementById('btn-cachy-upgrade-all').style.display = 'inline-block';

    const container = document.getElementById('package-list-container');
    let html = '';
    if ((data.packages || []).length) {
      html += `<h3 style="margin:0.5rem 0;">公式リポジトリ (${data.packages_count}件)</h3>`;
      html += data.packages.map(p => cachyPackageRow(p, 'upgradePackage')).join('');
    }
    if ((data.aur || []).length) {
      html += `<h3 style="margin:0.5rem 0;">AUR (${data.aur_count}件${data.aur_helper ? ` / ${escapeHtml(data.aur_helper)}` : ''})</h3>`;
      html += data.aur.map(p => cachyPackageRow(p, 'upgradeAurPackage')).join('');
    } else if (!data.aur_helper) {
      html += `<p class="muted">AUR: AURヘルパー (paru/yay/pikaur) がないためスキップしました。</p>`;
    }
    if ((data.flatpak || []).length) {
      html += `<h3 style="margin:0.5rem 0;">Flatpak (${data.flatpak_count}件)</h3>`;
      html += data.flatpak.map(p => cachyPackageRow(p, 'upgradeFlatpakPackage')).join('');
    } else if (!data.flatpak_available) {
      html += `<p class="muted">Flatpak: 対象外 (未導入またはアプリなし) のためスキップしました。</p>`;
    }
    container.innerHTML = html || '<p class="muted">利用可能なアップデートはありません。</p>';
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

async function upgradeCachyAll() {
  if (!confirm('Cachy-Updateと同じ一括更新を行いますか？\n\n公式リポジトリ → AUR → Flatpak の順に更新します。\n更新で simdjson の SONAME が変わり nodejs が壊れた場合は、必要版へ自動で合わせ直して復旧します。\n数分かかる場合があります。')) return;

  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> Cachy-Updateで一括更新中... (数分かかる場合があります)';

  try {
    const resp = await fetch('/api/packages/cachy-update/upgrade', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = data.output ? `一括更新が完了しました。\n${data.output}` : '一括更新が完了しました。';
      checkCachyUpdate();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

// Cachy-Update ターミナル実行版: デスクトップ版 cachy-update と同等フロー
// (公式 → AUR → Flatpak → 孤立PKG除去 → キャッシュ削除) をターミナルで実行する。
// 確認・Y・レビューは --noconfirm/-y でスキップする。
function cachyUpdateTerminal() {
  if (!confirm('Cachy-Updateをターミナルで実行しますか？\n\nターミナル画面に移動し、公式 → AUR → Flatpak → 孤立PKG除去 → キャッシュ削除の順に更新します。\n確認・レビューは --noconfirm/-y でスキップされます。')) return;
  // 同期後に互換ガードで判定し、LXD が壊れる既知の sqlite だけその回は除外する
  // (恒常的な IgnorePkg ではない。AURヘルパー側でも上げ直さないよう同じ引数を渡す)。
  const cmd = "bash -c 'sudo pacman -Sy --noconfirm && I=$(if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ] && grep -q -e --ignore-args /usr/local/lib/cachyui/simdjson-node-guard.sh; then /usr/local/lib/cachyui/simdjson-node-guard.sh --ignore-args; fi || true) && sudo pacman -Su --noconfirm $I; H=$(command -v paru || command -v yay || command -v pikaur); if [ -n \"$H\" ]; then $H -Syu --noconfirm $I; fi; if command -v flatpak >/dev/null 2>&1; then sudo flatpak update -y; fi; O=$(pacman -Qdtq 2>/dev/null); if [ -n \"$O\" ]; then sudo pacman -Rns --noconfirm $(pacman -Qdtq); fi; if command -v paccache >/dev/null 2>&1; then sudo paccache -rk3 && sudo paccache -ruk0; fi; if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ]; then sudo /usr/local/lib/cachyui/simdjson-node-guard.sh --lxd-check; fi'";
  sendToTerminal(cmd, 'Cachy-Updateをターミナルで実行します');
}

async function upgradeAurPackage(name) {
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = `<span class="spinner"></span> ${name} (AUR) を更新中...`;

  try {
    const resp = await fetch(`/api/packages/upgrade-aur/${encodeURIComponent(name)}`, { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = `${name} を更新しました。`;
      checkCachyUpdate();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

async function upgradeFlatpakPackage(appId) {
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = `<span class="spinner"></span> ${appId} (Flatpak) を更新中...`;

  try {
    const resp = await fetch('/api/packages/upgrade-flatpak', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ app_id: appId }),
    });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = `${appId} を更新しました。`;
      checkCachyUpdate();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

async function upgradeAll() {
  if (!confirm('全パッケージを更新しますか？')) return;

  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> 全パッケージを更新中... (数分かかる場合があります)';

  try {
    const resp = await fetch('/api/packages/upgrade', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = data.output ? `全パッケージの更新が完了しました。\n${data.output}` : '全パッケージの更新が完了しました。';
      checkUpdates();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

let _fixingPackages = false;
async function fixPackages() {
  if (_fixingPackages) return;
  _fixingPackages = true;
  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> パッケージの依存関係を修復中...';

  try {
    const resp = await fetch('/api/packages/fix', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = 'パッケージの依存関係を修復しました。';
      checkUpdates();
      return;
    }
    // db.lck残留時は確認ダイアログ→除去付き再実行
    if (data.need_lck_confirm) {
      if (!confirm('db.lckを削除して再試行しますか？')) {
        status.className = 'status-msg show error';
        const cleanErr = sanitizeAptError(data.errors);
        status.textContent = cleanErr ? `修復に失敗しました: ${cleanErr}` : '修復に失敗しました。';
        return;
      }
      status.innerHTML = '<span class="spinner"></span> db.lckを削除して再修復中...';
      const resp2 = await fetch('/api/packages/fix', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ remove_lock: true }),
      });
      const data2 = await resp2.json();
      if (data2.success) {
        status.className = 'status-msg show success';
        status.textContent = 'db.lckを削除して修復しました。';
        checkUpdates();
      } else {
        status.className = 'status-msg show error';
        const cleanErr2 = sanitizeAptError(data2.errors);
        status.textContent = cleanErr2 ? `修復に失敗しました: ${cleanErr2}` : '修復に失敗しました。';
      }
      return;
    }
    status.className = 'status-msg show error';
    const cleanErr = sanitizeAptError(data.errors);
    status.textContent = cleanErr ? `修復に失敗しました: ${cleanErr}` : '修復に失敗しました。';
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  } finally {
    _fixingPackages = false;
  }
}

async function forceUpgradeAll() {
  if (!confirm('Phased Updates も含めて全パッケージを強制更新しますか？')) return;

  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> 全パッケージを強制更新中... (数分かかる場合があります)';

  try {
    const resp = await fetch('/api/packages/force-upgrade', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = '全パッケージの強制更新が完了しました。';
      checkUpdates();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `更新に失敗しました: ${cleanErr}` : '更新に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

async function autoremovePackages() {
  if (!confirm('不要なパッケージを削除しますか？')) return;

  const status = document.getElementById('package-status');
  status.className = 'status-msg show info';
  status.innerHTML = '<span class="spinner"></span> 不要なパッケージを削除中...';

  try {
    const resp = await fetch('/api/packages/autoremove', { method: 'POST' });
    const data = await resp.json();
    if (data.success) {
      status.className = 'status-msg show success';
      status.textContent = '不要なパッケージを削除しました。';
      checkUpdates();
    } else {
      status.className = 'status-msg show error';
      const cleanErr = sanitizeAptError(data.errors);
      status.textContent = cleanErr ? `削除に失敗しました: ${cleanErr}` : '削除に失敗しました。';
    }
  } catch (e) {
    status.className = 'status-msg show error';
    status.textContent = `エラー: ${e.message}`;
  }
}

// --- Terminal ---
// シェルはサーバー側で保持され、localStorage のランダムIDで紐付く。
// ブラウザを閉じても切断されるだけで、処理は継続し、再接続時に出力を復元する。
function makeTerminalSessionId() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
}

function getTerminalSessionId() {
  let id = null;
  try { id = localStorage.getItem(TERM_SESSION_KEY); } catch (e) {}
  if (!id || !TERM_SESSION_RE.test(id)) {
    id = makeTerminalSessionId();
    try { localStorage.setItem(TERM_SESSION_KEY, id); } catch (e) {}
  }
  return id;
}

function resetTerminalSessionId() {
  try { localStorage.removeItem(TERM_SESSION_KEY); } catch (e) {}
}

async function killTerminalSession(id) {
  if (!id || !TERM_SESSION_RE.test(id)) return;
  try {
    await fetch('/api/terminal/kill', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session: id }),
    });
  } catch (e) {}
}

function setTerminalButtonState(connected) {
  const label = document.getElementById('terminal-connect-text');
  if (label) label.textContent = connected ? '切断' : '接続';
}

async function openTerminalAt(path) {
  if (!path) return;
  pendingTerminalCwd = path;
  const cwdLabel = document.getElementById('terminal-cwd-label');
  if (cwdLabel) cwdLabel.textContent = '';
  if (ws) {
    ws.onclose = null;
    ws.onerror = null;
    try { ws.close(); } catch (e) {}
    ws = null;
  }
  // ディレクトリ移動は新しいシェルを開始するため、前のセッションを終了する。
  let oldId = null;
  try { oldId = localStorage.getItem(TERM_SESSION_KEY); } catch (e) {}
  if (oldId) await killTerminalSession(oldId);
  resetTerminalSessionId();
  switchTab('terminal');
}

async function restartTerminalSession() {
  if (!confirm('現在のターミナルセッションを終了して、新しいシェルを開始しますか？\n実行中の処理も停止します。')) {
    return;
  }
  const oldId = getTerminalSessionId();
  if (ws) {
    ws.onclose = null;
    ws.onerror = null;
    try { ws.close(); } catch (e) {}
    ws = null;
  }
  await killTerminalSession(oldId);
  resetTerminalSessionId();
  pendingTerminalCwd = null;
  connectTerminal();
}

async function endTerminalSession() {
  if (!confirm('現在のターミナルセッションを終了しますか？\n実行中の処理も停止します。')) {
    return;
  }
  const oldId = getTerminalSessionId();
  if (ws) {
    // 終了通知を表示しないようハンドラを外してから切断する
    ws.onclose = null;
    ws.onerror = null;
    ws.onmessage = null;
    try { ws.close(); } catch (e) {}
    ws = null;
  }
  await killTerminalSession(oldId);
  resetTerminalSessionId();
  pendingTerminalCwd = null;
  terminalExitNotified = true;
  setTerminalButtonState(false);
  const cwdLabel = document.getElementById('terminal-cwd-label');
  if (cwdLabel) cwdLabel.textContent = '';
  if (term) {
    term.clear();
    term.writeln('\r\n\x1b[33mセッションを終了しました。「接続」で新しいセッションを開始できます。\x1b[0m');
  }
}

function clearTerminal() {
  if (!term) return;
  term.clear();
  term.focus();
}

function connectTerminal() {
  // 接続中にここで閉じると、そのまま再接続されずに取り残されるため待つ。
  if (ws && ws.readyState === WebSocket.CONNECTING) return;
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.close();
    return;
  }

  const container = document.getElementById('terminal-container');
  container.innerHTML = '';

  if (term) {
    term.dispose();
  }

  terminalExitNotified = false;

  term = new Terminal({
    cursorBlink: true,
    fontSize: 14,
    fontFamily: '"Fira Code", "SF Mono", Menlo, monospace',
    theme: {
      background: '#1a1b26',
      foreground: '#c0caf5',
      cursor: '#c0caf5',
      selectionBackground: '#33467c',
      black: '#15161e',
      red: '#f7768e',
      green: '#9ece6a',
      yellow: '#e0af68',
      blue: '#7aa2f7',
      magenta: '#bb9af7',
      cyan: '#7dcfff',
      white: '#a9b1d6',
    },
  });

  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(container);
  setTimeout(() => fitAddon.fit(), 50);

  const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
  const params = new URLSearchParams({ session: getTerminalSessionId() });
  if (pendingTerminalCwd) params.set('cwd', pendingTerminalCwd);
  const cwdLabel = document.getElementById('terminal-cwd-label');
  if (cwdLabel) {
    cwdLabel.textContent = pendingTerminalCwd ? `— ${pendingTerminalCwd} で開いています` : '';
  }
  pendingTerminalCwd = null;
  ws = new WebSocket(`${protocol}://${location.host}/ws/terminal?${params.toString()}`);

  ws.onopen = () => {
    setTerminalButtonState(true);
    term.writeln('\x1b[36m接続中...\x1b[0m\r\n');
    ws.send(JSON.stringify({
      type: 'resize',
      cols: term.cols,
      rows: term.rows,
    }));
  };

  ws.onmessage = (event) => {
    let msg = null;
    try { msg = JSON.parse(event.data); } catch (e) {}
    if (!msg || typeof msg !== 'object') {
      // 旧形式（生のターミナル出力）との互換フォールバック。
      term.write(event.data);
      return;
    }
    if (msg.type === 'session') {
      if (msg.resumed) {
        term.writeln('\x1b[36m前回のセッションに再接続しました（バックグラウンドで継続中）\x1b[0m\r\n');
      } else {
        term.writeln('\x1b[36m新しいセッションを開始しました。ブラウザを閉じても処理は継続します。\x1b[0m\r\n');
      }
    } else if (msg.type === 'output') {
      term.write(msg.data || '');
    } else if (msg.type === 'exit') {
      terminalExitNotified = true;
      term.writeln('\r\n\x1b[33mシェルが終了しました。次回接続時に新しいセッションを開始します。\x1b[0m');
    }
  };

  ws.onclose = () => {
    setTerminalButtonState(false);
    if (!terminalExitNotified) {
      term.writeln('\r\n\x1b[33m切断しました。シェルはサーバー上で継続しています。「接続」で再開できます。\x1b[0m');
    }
  };

  ws.onerror = (e) => {
    term.writeln('\r\n\x1b[31m接続エラー\x1b[0m');
  };

  term.onData(data => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'input', data }));
    }
  });

  term.onResize(({ cols, rows }) => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resize', cols, rows }));
    }
  });

  // connectTerminal() の呼び出し毎に window リスナが蓄積しないよう1回のみ登録する。
  if (!window._cachyTermResizeBound) {
    window._cachyTermResizeBound = true;
    window.addEventListener('resize', () => {
      if (fitAddon) fitAddon.fit();
    });
  }
}

// --- Wi-Fi ---
async function loadWifiStatus() {
  const statusMsg = document.getElementById('wifi-status-msg');
  const currentCard = document.getElementById('wifi-current-card');

  try {
    const resp = await fetch('/api/wifi/status');
    const data = await resp.json();
    wifiStatusData = data;

    const toggleText = document.getElementById('wifi-toggle-text');
    if (toggleText) {
      toggleText.textContent = data.enabled ? 'Wi-FiをOFFにする' : 'Wi-FiをONにする';
    }

    if (!data.available) {
      statusMsg.className = 'status-msg show info';
      statusMsg.textContent = data.message || '利用可能なWi-Fiインターフェースが見つかりません。Wi-Fiアダプターが接続されているか確認してください。';
      currentCard.style.display = 'none';
      document.getElementById('wifi-networks-container').innerHTML =
        '<p class="muted">Wi-Fiインターフェースが無効または接続されていません。</p>';
      return;
    }

    if (!data.enabled) {
      statusMsg.className = 'status-msg show info';
      statusMsg.textContent = 'Wi-Fi機能が無効化されています。「Wi-FiをONにする」ボタンをクリックして有効化してください。';
      currentCard.style.display = 'none';
      return;
    }

    statusMsg.className = 'status-msg';

    if (data.connected && data.current) {
      currentCard.style.display = 'block';
      document.getElementById('wifi-current-ssid').textContent = data.current.ssid;
      const sig = data.current.signal ? `信号強度: ${data.current.signal}% | ` : '';
      const ip = data.current.ip ? `IP: ${data.current.ip} | ` : '';
      const dev = data.current.device ? `デバイス: ${data.current.device}` : '';
      document.getElementById('wifi-current-detail').textContent = `${sig}${ip}${dev}`;
    } else {
      currentCard.style.display = 'none';
    }

    // Auto-scan on load
    scanWifi();

  } catch (e) {
    statusMsg.className = 'status-msg show error';
    statusMsg.textContent = `Wi-Fiステータス取得エラー: ${e.message}`;
  }
}

async function scanWifi() {
  const container = document.getElementById('wifi-networks-container');
  const statusMsg = document.getElementById('wifi-status-msg');
  container.innerHTML = '<p class="muted"><span class="spinner"></span> 周囲のWi-Fiネットワークをスキャン中...</p>';

  try {
    const resp = await fetch('/api/wifi/scan');
    const data = await resp.json();

    if (!data.success) {
      container.innerHTML = `<p class="muted text-danger">${escapeHtml(data.error || 'スキャンに失敗しました。')}</p>`;
      return;
    }

    if (!data.networks || data.networks.length === 0) {
      container.innerHTML = '<p class="muted">検出されたWi-Fiネットワークはありません。「Wi-Fiスキャン」をクリックして再試行してください。</p>';
      return;
    }

    container.innerHTML = `
      <table class="proc-table">
        <thead>
          <tr>
            <th>SSID</th>
            <th>電波強度</th>
            <th>セキュリティ</th>
            <th>周波数 / Ch</th>
            <th>状態</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          ${data.networks.map(net => {
            const isConnected = net.in_use;
            const isOpen = !net.security || net.security.toLowerCase() === 'open' || net.security.includes('--');
            const safeSSID = escapeHtml(net.ssid);
            const safeBSSID = escapeHtml(net.bssid || '');
            const safeSec = escapeHtml(net.security);
            const jsSSID = escapeJs(net.ssid);
            const jsBSSID = escapeJs(net.bssid || '');
            const jsSec = escapeJs(net.security);
            const freqStr = net.freq ? `${net.freq} (${net.chan || '-'})` : (net.chan || '-');

            let sigClass = 'signal-good';
            if (net.signal < 40) sigClass = 'signal-weak';
            else if (net.signal < 70) sigClass = 'signal-medium';

            return `
              <tr>
                <td>
                  <div class="wifi-ssid-cell">
                    ${isOpen ? '' : '<svg class="icon-lock" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>'}
                    <span style="font-weight:600;">${safeSSID}</span>
                  </div>
                </td>
                <td>
                  <div class="wifi-signal-wrap">
                    <span class="wifi-signal-bar ${sigClass}" style="width:${Math.max(10, net.signal)}%;"></span>
                    <span>${net.signal}%</span>
                  </div>
                </td>
                <td><span class="badge badge-other">${safeSec}</span></td>
                <td>${escapeHtml(freqStr)}</td>
                <td>
                  ${isConnected ? '<span class="badge badge-active">接続中</span>' : '<span class="badge badge-other">未接続</span>'}
                </td>
                <td>
                  ${isConnected ? `
                    <button class="btn btn-sm btn-danger" onclick="disconnectWifi('${jsSSID}')">切断</button>
                  ` : `
                    <button class="btn btn-sm btn-primary" onclick="openWifiConnect('${jsSSID}', '${jsSec}', '${jsBSSID}')">接続</button>
                  `}
                </td>
              </tr>
            `;
          }).join('')}
        </tbody>
      </table>
    `;

  } catch (e) {
    container.innerHTML = `<p class="muted text-danger">スキャンエラー: ${escapeHtml(e.message)}</p>`;
  }
}

function openWifiConnect(ssid, security, bssid) {
  selectedWifiNetwork = { ssid, security, bssid };
  document.getElementById('wifi-modal-title').textContent = `「${ssid}」に接続`;
  document.getElementById('wifi-modal-subtitle').textContent = `セキュリティ: ${security || 'Open'}`;
  
  const pwdInput = document.getElementById('wifi-password');
  pwdInput.value = '';
  document.getElementById('wifi-modal-status').className = 'status-msg';

  const isOpen = !security || security.toLowerCase() === 'open' || security.includes('--');
  const pwdGroup = document.getElementById('wifi-pwd-group');
  if (isOpen) {
    pwdGroup.style.display = 'none';
  } else {
    pwdGroup.style.display = 'block';
    setTimeout(() => pwdInput.focus(), 100);
  }

  document.getElementById('wifi-modal').style.display = 'flex';
}

function closeWifiModal() {
  document.getElementById('wifi-modal').style.display = 'none';
  selectedWifiNetwork = null;
}

function togglePwdVisibility() {
  const pwdInput = document.getElementById('wifi-password');
  pwdInput.type = pwdInput.type === 'password' ? 'text' : 'password';
}

async function submitWifiConnect() {
  if (!selectedWifiNetwork) return;

  const password = document.getElementById('wifi-password').value;
  const statusEl = document.getElementById('wifi-modal-status');
  const submitBtn = document.getElementById('btn-wifi-connect-submit');

  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> 接続中... (十数秒かかる場合があります)';
  submitBtn.disabled = true;

  try {
    const resp = await fetch('/api/wifi/connect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ssid: selectedWifiNetwork.ssid,
        password: password,
        bssid: selectedWifiNetwork.bssid,
      }),
    });

    const data = await resp.json();
    submitBtn.disabled = false;

    if (data.success) {
      statusEl.className = 'status-msg show success';
      statusEl.textContent = '接続に成功しました！';
      showStatus(`Wi-Fi「${selectedWifiNetwork.ssid}」に接続しました`, 'success');
      setTimeout(() => {
        closeWifiModal();
        loadWifiStatus();
      }, 1200);
    } else {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `接続エラー: ${data.message || '接続できませんでした'}`;
    }
  } catch (e) {
    submitBtn.disabled = false;
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `エラー: ${e.message}`;
  }
}

async function disconnectWifi(ssid) {
  if (!confirm(`Wi-Fi接続を切断しますか？`)) return;

  try {
    const resp = await fetch('/api/wifi/disconnect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ssid: ssid || (wifiStatusData?.current?.ssid || '') }),
    });
    const data = await resp.json();
    if (data.success) {
      showStatus('Wi-Fiを切断しました', 'success');
      loadWifiStatus();
    } else {
      showStatus(`切断に失敗しました: ${data.message}`, 'error');
    }
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
}

async function forgetWifi() {
  const ssid = wifiStatusData?.current?.ssid;
  if (!ssid) return;
  if (!confirm(`「${ssid}」の接続設定を削除しますか？`)) return;

  try {
    const resp = await fetch('/api/wifi/forget', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ssid }),
    });
    const data = await resp.json();
    if (data.success) {
      showStatus(`「${ssid}」の設定を削除しました`, 'success');
      loadWifiStatus();
    } else {
      showStatus(`削除に失敗しました: ${data.message}`, 'error');
    }
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
}

async function toggleWifi() {
  if (!wifiStatusData) return;
  const targetState = !wifiStatusData.enabled;
  try {
    const resp = await fetch('/api/wifi/toggle', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: targetState }),
    });
    const data = await resp.json();
    if (data.success) {
      showStatus(`Wi-Fiを${targetState ? '有効化' : '無効化'}しました`, 'success');
      setTimeout(loadWifiStatus, 1000);
    } else {
      showStatus(`操作に失敗しました: ${data.message}`, 'error');
    }
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
}

// --- Disks (表示専用: Disk Manager「パーティション操作」と同構成。操作は Disk Manager で行う) ---
const DISK_FS_COLORS = {
  ext4: '#16a34a', btrfs: '#0e7490', xfs: '#65a30d', ntfs: '#2563eb',
  vfat: '#eab308', exfat: '#f97316', fat32: '#eab308', fat16: '#eab308',
  swap: '#a855f7', '': '#64748b'
};

function diskFsColor(fstype) {
  fstype = (fstype || '').toLowerCase();
  return DISK_FS_COLORS[fstype] || '#0891b2';
}

function diskSegTitle(p) {
  return p.path + ' ' + p.size + (p.fstype ? ' [' + p.fstype + ']' : '') +
    (p.used ? ' 使用中' + p.used : '') + (p.mountpoint ? ' mounted:' + p.mountpoint : '');
}

async function loadDisks() {
  const container = document.getElementById('disks-container');
  const statusMsg = document.getElementById('disk-status-msg');
  container.innerHTML = '<p class="muted"><span class="spinner"></span> ディスク情報を取得中...</p>';
  statusMsg.className = 'status-msg';

  try {
    const resp = await fetch('/api/disks/info');
    const data = await resp.json();
    const devices = data.devices || [];

    if (devices.length === 0) {
      statusMsg.className = 'status-msg show info';
      statusMsg.textContent = 'ディスクデバイスが検出されませんでした。';
      container.innerHTML = '';
      document.getElementById('disk-legend').innerHTML = '';
      return;
    }

    buildDiskLegend(devices);
    container.innerHTML = devices.map(renderDiskInfo).join('');

  } catch (e) {
    statusMsg.className = 'status-msg show error';
    statusMsg.textContent = `ディスク情報取得エラー: ${e.message}`;
    container.innerHTML = '';
  }
}

function buildDiskLegend(devices) {
  const seen = {};
  devices.forEach(d => (d.partitions || []).forEach(p => { seen[(p.fstype || '').toLowerCase()] = true; }));
  const items = Object.keys(seen).map(f =>
    '<span><span class="disk-sw" style="background:' + diskFsColor(f) + '"></span>' + escapeHtml(f || '不明') + '</span>').join('') +
    '<span><span class="disk-sw disk-sw-free"></span>空き領域</span>' +
    '<span class="muted">■ 内側の暗い部分は使用中容量（参考値）</span>';
  document.getElementById('disk-legend').innerHTML = items;
}

function renderDiskInfo(d) {
  const sysBadge = d.is_system ? '<span class="disk-sys-badge">システム</span>' : '';
  const tableLabel = d.needs_init ? 'なし（未初期化）' : (d.table || '不明');
  const head = '<div class="disk-dev-path">' + escapeHtml(d.path) + ' — ' + escapeHtml(d.size) + ' [' + escapeHtml(tableLabel) + ']' + sysBadge + '</div>' +
    '<div class="disk-dev-meta">モデル: ' + escapeHtml(d.model || '-') + ' / シリアル: <span class="disk-serial">' + escapeHtml(d.serial || '-') + '</span> / 接続: ' + escapeHtml(d.tran || '不明') + '</div>';

  if (d.needs_init && !d.is_system) {
    const bar = '<div class="disk-pbar"><div class="disk-seg disk-free" style="width:100%" title="未初期化領域 ' + escapeHtml(d.size) + '">' +
      '<div class="disk-seg-label">未初期化 ' + escapeHtml(d.size) + '</div></div></div>';
    const rows = '<tr><td>未初期化領域</td><td>' + escapeHtml(d.size) + '</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>';
    return '<div class="disk-dev">' + head +
      '<div class="muted" style="margin-top:8px">パーティションテーブルがありません。初期化・作成は Disk Manager で行ってください。</div>' +
      bar +
      '<table class="disk-part-table"><tr><th>パーティション</th><th>容量</th><th>FS</th><th>使用率</th><th>ラベル</th><th>マウント</th></tr>' + rows + '</table></div>';
  }

  const total = d.size_bytes || 1;
  const items = [];
  (d.partitions || []).forEach(p => items.push({ kind: 'part', start: p.start_bytes || 0, bytes: p.size_bytes || 0, p: p }));
  (d.free_spaces || []).forEach(f => items.push({ kind: 'free', start: f.start_bytes || 0, bytes: f.size_bytes || 0, f: f }));
  items.sort((a, b) => a.start - b.start);

  let bar = '<div class="disk-pbar">';
  items.forEach(it => {
    const pct = Math.max(0.6, it.bytes / total * 100);
    if (it.kind === 'part') {
      const p = it.p;
      let usePct = 0;
      if (p.used_bytes && p.size_bytes) usePct = Math.min(100, p.used_bytes / p.size_bytes * 100);
      const short = p.path.replace(d.path, '').replace('/dev/', '') || p.path;
      bar += '<div class="disk-seg" style="width:' + pct + '%;background:' + diskFsColor(p.fstype) + '" title="' + escapeHtml(diskSegTitle(p)) + '">' +
        (usePct ? '<div class="disk-used" style="width:' + usePct + '%"></div>' : '') +
        '<div class="disk-seg-label">' + escapeHtml(short) + '</div></div>';
    } else {
      const f = it.f;
      bar += '<div class="disk-seg disk-free" style="width:' + pct + '%" title="空き領域 ' + escapeHtml(f.size) + '">' +
        '<div class="disk-seg-label">空き ' + escapeHtml(f.size) + '</div></div>';
    }
  });
  bar += '</div>';

  const rows = (d.partitions || []).map(p => {
    let usePct = 0, useTxt = '-';
    if (p.used_bytes && p.size_bytes) {
      usePct = Math.min(100, p.used_bytes / p.size_bytes * 100);
      useTxt = p.use_percent || (usePct.toFixed(0) + '%');
    } else if (p.size_bytes) {
      useTxt = p.use_percent || '-';
    }
    const ubar = '<div class="disk-ubar"><div style="width:' + usePct + '%"></div></div>';
    return '<tr>' +
      '<td>' + escapeHtml(p.path) + '</td><td>' + escapeHtml(p.size) + '</td><td>' + escapeHtml(p.fstype || '-') + '</td>' +
      '<td>' + escapeHtml(useTxt) + '<br>' + ubar + '</td>' +
      '<td>' + escapeHtml(p.label || p.partlabel || '-') + '</td><td>' + escapeHtml(p.mountpoint || '-') + '</td></tr>';
  }).join('') + (d.free_spaces || []).map(f =>
    '<tr><td>空き領域</td><td>' + escapeHtml(f.size) + '</td><td>-</td><td>-</td><td>-</td><td>-</td></tr>'
  ).join('');

  return '<div class="disk-dev">' + head + bar +
    '<table class="disk-part-table"><tr><th>パーティション</th><th>容量</th><th>FS</th><th>使用率</th><th>ラベル</th><th>マウント</th></tr>' +
    (rows || '<tr><td colspan="6">パーティション情報がありません</td></tr>') + '</table></div>';
}

// ISOダウンロード進捗表示でも使う汎用ヘルパー (旧ディスク操作部にあった定義を残す)。
function formatBytesJS(b) {
  if (b >= 1024**3) return (b / 1024**3).toFixed(1) + ' GB';
  if (b >= 1024**2) return (b / 1024**2).toFixed(0) + ' MB';
  if (b >= 1024) return (b / 1024).toFixed(0) + ' KB';
  return b + ' B';
}

// --- Limine (cachy-isoboot 方式) ---
let limineIsoResult = null;
let limineDlPollTimer = null;

async function loadLimine() {
  const statusMsg = document.getElementById('limine-status-msg');
  try {
    const resp = await fetch('/api/limine/info');
    const data = await resp.json();
    if (!data.exists) {
      if (statusMsg) {
        statusMsg.className = 'status-msg show error';
        statusMsg.textContent = `${data.conf || '/boot/limine.conf'} が見つかりません。Limine 環境で実行してください。`;
      }
      return;
    }
    if (statusMsg) { statusMsg.className = 'status-msg'; statusMsg.textContent = ''; }
    renderLimineSettings(data);
    renderLimineEntries(data);
    renderLimineEfi(data.efi || []);
    renderLimineDelList(data.iso_boot_entries || []);
    const defInput = document.getElementById('limine-default-input');
    if (defInput && !defInput.value && data.default_entry) defInput.value = data.default_entry;
    const timeoutSel = document.getElementById('limine-timeout-select');
    if (timeoutSel && data.timeout && /^[1-9]$|^10$/.test(String(data.timeout).trim())) {
      timeoutSel.value = String(data.timeout).trim();
    }
  } catch (e) {
    if (statusMsg) {
      statusMsg.className = 'status-msg show error';
      statusMsg.textContent = `Limine情報取得エラー: ${e.message}`;
    }
  }
  loadLimineIsopart();
}

function renderLimineSettings(d) {
  const el = document.getElementById('limine-settings-container');
  if (!el) return;
  el.innerHTML = `
    <table class="info-table">
      <tbody>
        <tr><td style="color:var(--text-muted);">設定ファイル</td><td><b>${escapeHtml(d.conf || '/boot/limine.conf')}</b></td></tr>
        <tr><td style="color:var(--text-muted);">default_entry</td><td><b>${escapeHtml(d.default_entry ?? '未設定')}</b></td></tr>
        <tr><td style="color:var(--text-muted);">timeout (表示時間)</td><td><b>${d.timeout ? escapeHtml(String(d.timeout)) + '秒' : '未設定'}</b></td></tr>
        <tr><td style="color:var(--text-muted);">remember_last_entry</td><td><b>${escapeHtml(d.remember_last_entry ?? '未設定')}</b></td></tr>
        <tr><td style="color:var(--text-muted);">/iso マウント</td><td><b>${d.iso_mounted ? `あり (${escapeHtml(d.iso_source || '')} / ${escapeHtml(d.iso_fstype || '')} / ${escapeHtml(d.iso_size || '')})` : 'なし'}</b></td></tr>
      </tbody>
    </table>`;
}

function renderLimineEntries(d) {
  const el = document.getElementById('limine-entries-container');
  if (!el) return;
  const entries = d.entries || [];
  if (entries.length === 0) {
    el.innerHTML = '<p class="muted">エントリーが見つかりません</p>';
    return;
  }
  el.innerHTML = `
    <table class="info-table">
      <thead><tr><th>No.</th><th>種別</th><th>エントリー名</th></tr></thead>
      <tbody>
        ${entries.map((e) => `<tr><td>${e.index}</td><td>${escapeHtml(e.kind)}</td><td>${escapeHtml(e.name)}</td></tr>`).join('')}
      </tbody>
    </table>`;
}

function renderLimineEfi(efi) {
  const el = document.getElementById('limine-efi-container');
  if (!el) return;
  if (!efi || efi.length === 0) { el.innerHTML = '<p class="muted">EFI情報なし (efibootmgr 未導入または非UEFI)</p>'; return; }
  el.innerHTML = `<pre class="terminal-output">${escapeHtml(efi.map((e) => e.text).join('\n'))}</pre>`;
}

function renderLimineDelList(stubs) {
  const el = document.getElementById('limine-del-list');
  if (!el) return;
  if (!stubs || stubs.length === 0) { el.innerHTML = '<p class="muted">ISO Boot エントリーは登録されていません。</p>'; return; }
  el.innerHTML = stubs.map((s) => `
    <div style="display:flex;justify-content:space-between;align-items:center;padding:0.4rem 0;border-bottom:1px solid var(--border);">
      <span style="font-family:monospace;">${escapeHtml(s)}</span>
      <button class="btn btn-danger btn-sm" onclick="deleteLimineEntry('${escapeJs(s)}')">削除</button>
    </div>`).join('');
}

async function loadLimineIsopart() {
  const el = document.getElementById('limine-isopart-status');
  if (!el) return;
  try {
    const resp = await fetch('/api/limine/isopart/status');
    const d = await resp.json();
    el.innerHTML = d.iso_mounted
      ? `<span class="text-success">/iso マウント済み:</span> <code>${escapeHtml(d.iso_info)}</code>`
      : `<span class="text-warn">/iso 未マウント。</span> <span class="muted">btrfs: ${(d.btrfs_parts || []).join(', ') || 'なし'}</span>`;
  } catch (e) {
    el.innerHTML = `<span class="text-warn">状態取得エラー: ${escapeHtml(e.message)}</span>`;
  }
}

function sendIsopartCommand() {
  switchTab('terminal');
  showStatus('同梱の create-isopart スクリプトをターミナルに送信しました', 'info');
  setTimeout(() => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'input', data: 'sudo bash "$HOME/workspace/cachyui/cachyui-main/scripts/create-isopart.sh"\n' }));
    } else {
      showStatus('ターミナルに接続できません', 'error');
    }
  }, 500);
}

async function scanLimineIsos() {
  const listEl = document.getElementById('limine-iso-list');
  const statusEl = document.getElementById('limine-add-status');
  if (listEl) listEl.innerHTML = '<p class="muted"><span class="spinner"></span> /iso を検索中...</p>';
  if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
  const addBtn = document.getElementById('btn-limine-add');
  if (addBtn) addBtn.style.display = 'none';
  try {
    const resp = await fetch('/api/limine/isos');
    const data = await resp.json();
    if (!data.success) {
      if (listEl) listEl.innerHTML = '';
      if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = data.error || 'ISO検索に失敗しました'; }
      return;
    }
    limineIsoResult = data;
    if (!data.isos || data.isos.length === 0) {
      if (listEl) listEl.innerHTML = '<p class="muted">/iso に ISO が見つかりません。先にダウンロードしてください。</p>';
      return;
    }
    if (listEl) {
      listEl.innerHTML = data.isos.map((iso, i) => `
        <div style="display:flex;gap:0.5rem;align-items:center;padding:0.4rem 0;border-bottom:1px solid var(--border);font-size:0.82rem;">
          <input type="checkbox" class="limine-iso-check" data-idx="${i}" checked>
          <span style="flex:1;font-family:monospace;">${escapeHtml(iso.name)} (${escapeHtml(iso.size || '')} / ${escapeHtml(iso.boot_type || '')})</span>
        </div>`).join('');
    }
    if (addBtn) addBtn.style.display = 'inline-block';
  } catch (e) {
    if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = `エラー: ${e.message}`; }
  }
}

async function submitLimineAdd() {
  if (!limineIsoResult) return;
  const checks = Array.from(document.querySelectorAll('.limine-iso-check:checked'));
  if (checks.length === 0) { showStatus('ISOを選択してください', 'error'); return; }
  const isos = checks.map((c) => {
    const idx = parseInt(c.getAttribute('data-idx'), 10);
    return { path: limineIsoResult.isos[idx].path };
  });
  const names = isos.map((x) => x.path.split('/').pop()).join(', ');
  if (!confirm(`以下のISOブートエントリーを追加しますか？\n\n${names}\n\nカーネルを /boot/isos/ に取り出して limine.conf に追加します。`)) return;
  const statusEl = document.getElementById('limine-add-status');
  const btn = document.getElementById('btn-limine-add');
  if (btn) btn.disabled = true;
  if (statusEl) statusEl.innerHTML = '<span class="spinner"></span> エントリーを追加中... (ISO解析・コピーのため時間がかかる場合があります)';
  try {
    const resp = await fetch('/api/limine/entries/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ isos }),
    });
    const data = await resp.json();
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || '';
    }
    if (data.success) {
      showStatus('Limineエントリーを追加しました', 'success');
      limineIsoResult = null;
      const listEl = document.getElementById('limine-iso-list');
      if (listEl) listEl.innerHTML = '';
      if (btn) btn.style.display = 'none';
      loadLimine();
    }
  } catch (e) {
    if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = `エラー: ${e.message}`; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function deleteLimineEntry(stub) {
  if (!confirm(`エントリー「${stub}」を削除しますか？\nlimine.conf から削除されます（バックアップは /root/limine-boot-backups/ に保存）。`)) return;
  try {
    const resp = await fetch('/api/limine/entries/delete', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ stubs: [stub] }),
    });
    const data = await resp.json();
    const el = document.getElementById('limine-del-status');
    if (el) { el.className = `status-msg show ${data.success ? 'success' : 'error'}`; el.textContent = data.message || ''; }
    if (data.success) loadLimine();
  } catch (e) {
    showStatus(`削除エラー: ${e.message}`, 'error');
  }
}

async function setLimineDefault() {
  const input = document.getElementById('limine-default-input');
  const el = document.getElementById('limine-default-status');
  const value = (input && input.value || '').trim();
  if (!value) { if (el) { el.className = 'status-msg show error'; el.textContent = '値を入力してください'; } return; }
  if (!confirm(`default_entry を「${value}」に設定しますか？`)) return;
  try {
    const resp = await fetch('/api/limine/default', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    });
    const data = await resp.json();
    if (el) { el.className = `status-msg show ${data.success ? 'success' : 'error'}`; el.textContent = data.message || ''; }
    if (data.success) loadLimine();
  } catch (e) {
    if (el) { el.className = 'status-msg show error'; el.textContent = `エラー: ${e.message}`; }
  }
}

async function setLimineTimeout() {
  const sel = document.getElementById('limine-timeout-select');
  const el = document.getElementById('limine-timeout-status');
  const value = (sel && sel.value || '').trim();
  if (!/^(10|[1-9])$/.test(value)) { if (el) { el.className = 'status-msg show error'; el.textContent = '1〜10秒の範囲で選択してください'; } return; }
  if (!confirm(`表示時間 (timeout) を「${value}秒」に設定しますか？`)) return;
  try {
    const resp = await fetch('/api/limine/timeout', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    });
    const data = await resp.json();
    if (el) { el.className = `status-msg show ${data.success ? 'success' : 'error'}`; el.textContent = data.message || data.detail || ''; }
    if (data.success) loadLimine();
  } catch (e) {
    if (el) { el.className = 'status-msg show error'; el.textContent = `エラー: ${e.message}`; }
  }
}

// --- Limine ISO ダウンロード (CachyOS + 汎用) ---
function pollLimineIsoDownloadStatus() {
  fetch('/api/limine/iso-download/status')
    .then((r) => r.json())
    .then((st) => {
      const progress = document.getElementById('limine-iso-dl-progress');
      const bar = document.getElementById('limine-iso-dl-progress-bar');
      const text = document.getElementById('limine-iso-dl-progress-text');
      const statusEl = document.getElementById('limine-iso-dl-status');
      const btn = document.getElementById('btn-limine-iso-dl');
      const cancelBtn = document.getElementById('btn-limine-iso-dl-cancel');
      if (!st.running && st.success === null && !st.filename) {
        if (progress) progress.style.display = 'none';
        return;
      }
      if (progress) progress.style.display = 'block';
      if (st.running) {
        if (cancelBtn) cancelBtn.disabled = false;
        if (btn) btn.disabled = true;
        const total = st.total || 0;
        const size = st.size || 0;
        if (total > 0 && bar) bar.style.width = `${Math.min(100, Math.round((size / total) * 100))}%`;
        if (text) text.textContent = `${st.filename}: ${formatBytesJS(size)}${total ? ` / ${formatBytesJS(total)}` : ''} ダウンロード中...`;
      } else {
        if (cancelBtn) cancelBtn.disabled = true;
        if (btn) btn.disabled = false;
        if (progress) progress.style.display = 'none';
        if (statusEl) {
          if (st.success) {
            statusEl.className = 'status-msg show success';
            statusEl.textContent = `${st.filename} のダウンロードが完了しました`;
            scanLimineIsos();
          } else if (st.success === false) {
            statusEl.className = 'status-msg show error';
            statusEl.textContent = `ダウンロード失敗: ${st.log || ''}`;
          }
        }
        stopLimineDlPolling();
      }
    })
    .catch(() => {});
}

function stopLimineDlPolling() {
  if (limineDlPollTimer) { clearInterval(limineDlPollTimer); limineDlPollTimer = null; }
}

async function loadCachyosFiles() {
  const edSel = document.getElementById('cachyos-edition-select');
  const fileSel = document.getElementById('cachyos-file-select');
  const statusEl = document.getElementById('limine-iso-dl-status');
  const edition = edSel ? edSel.value : 'desktop';
  try {
    if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
    const resp = await fetch(`/api/limine/cachyos-files?edition=${encodeURIComponent(edition)}`);
    const data = await resp.json();
    if (!fileSel) return;
    fileSel.innerHTML = '';
    if (!data.files || data.files.length === 0) {
      fileSel.innerHTML = '<option value="">ISOが見つかりません</option>';
      fileSel.disabled = true;
      return;
    }
    data.files.forEach((f, i) => {
      const opt = document.createElement('option');
      opt.value = String(i);
      opt.textContent = `${f.name} (${f.date || ''})`;
      fileSel.appendChild(opt);
    });
    fileSel.disabled = false;
    fileSel._files = data.files;
  } catch (e) {
    if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = `CachyOSファイル取得エラー: ${e.message}`; }
  }
}

async function downloadLimineIso() {
  const fileSel = document.getElementById('cachyos-file-select');
  const input = document.getElementById('limine-iso-dl-url');
  const statusEl = document.getElementById('limine-iso-dl-status');
  const btn = document.getElementById('btn-limine-iso-dl');
  const urlInput = (input && input.value || '').trim();
  try {
    if (btn) btn.disabled = true;
    let url = urlInput;
    let filename = '';
    if (!url && fileSel && !fileSel.disabled && fileSel._files) {
      const f = fileSel._files[parseInt(fileSel.value, 10) || 0];
      if (f) { url = f.download_url; filename = f.name; }
    }
    if (!url) {
      if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = 'CachyOS ISOを選択するか、直接URLを入力してください'; }
      if (btn) btn.disabled = false;
      return;
    }
    if (!filename) filename = url.split('/').pop().split('?')[0];
    const isCachy = url.includes('build.cachyos.org/ISO');
    const endpoint = isCachy ? '/api/limine/cachyos-download' : '/api/limine/iso-download';
    const resp = await fetch(endpoint, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url, filename }),
    });
    const data = await resp.json();
    if (!data.success) {
      if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = data.message || 'ダウンロード開始に失敗しました'; }
      if (btn) btn.disabled = false;
      return;
    }
    if (input) input.value = '';
    stopLimineDlPolling();
    pollLimineIsoDownloadStatus();
    limineDlPollTimer = setInterval(pollLimineIsoDownloadStatus, 1000);
  } catch (e) {
    if (statusEl) { statusEl.className = 'status-msg show error'; statusEl.textContent = `エラー: ${e.message}`; }
    if (btn) btn.disabled = false;
  }
}

async function cancelLimineIsoDownload() {
  const cancelBtn = document.getElementById('btn-limine-iso-dl-cancel');
  if (cancelBtn) cancelBtn.disabled = true;
  try {
    await fetch('/api/limine/iso-download/cancel', { method: 'POST' });
  } catch (e) {}
}


// --- Helpers ---
function escapeHtml(str) {
  if (!str) return '';
  const div = document.createElement('div');
  div.textContent = str;
  return div.innerHTML;
}

function escapeJs(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/"/g, '\\"')
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/</g, '\\x3c')
    .replace(/>/g, '\\x3e');
}

// HTML属性値 (value="..." 等) 用。escapeHtml は " を &quot; にするので属性値に適するが
// JS文字列と混同しないよう専用ヘルパーとして分離する。
function escapeAttr(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function showStatus(msg, type) {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    container.style.position = 'fixed';
    document.body.appendChild(container);
  }
  const el = document.createElement('div');
  el.className = `status-msg show ${type}`;
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4000);
}

// --- selfEx ---
// --- selfEx (右ペイン内蔵 / 同一オリジン・同一ポート) ---
// HTTP / WebSocket (ターミナル) は cachy-UI が /selfex/ 配下で中継するため、
// 別のポートや Tailscale serve の追加設定なしでそのまま利用できる。
function showSelfexStatus(msg, type) {
  const el = document.getElementById('selfex-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

async function loadSelfexPage() {
  const container = document.getElementById('selfex-container');
  if (!container) return;
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showSelfexStatus('', '');
  try {
    const resp = await fetch('/api/selfex/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderSelfex(data);
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

function renderSelfex(data) {
  const container = document.getElementById('selfex-container');
  if (!container) return;

  if (!data.installed) {
    container.innerHTML = `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">selfEx は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          selfEx (ブラウザ上のファイルマネージャ + ターミナル) をこの PC に導入します。
          同梱ソースからインストールし、Tailscale の公開ポートは増やしません。
          インストールはターミナルで実行されるため、進捗やエラーを確認できます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installSelfex()">インストール</button>
        </div>
      </div>`;
    return;
  }

  if (!data.active) {
    showSelfexStatus('selfEx サービスが停止しています。起動後に再度お試しください。', 'error');
  }
  container.innerHTML = '<iframe src="/selfex/" class="selfcode-frame" title="selfEx"></iframe>';
}

function installSelfex() {
  if (!confirm('selfEx をインストールしますか？\n\n'
      + '・この cachy-UI に同梱されたソースから導入します\n'
      + '・公開ポートは追加せず、cachy-UI と同じポートで利用します\n'
      + '・処理はターミナルで実行されるため、進捗やエラーをその場で確認できます\n'
      + '・完了後に selfEx タブの「更新」を押してください')) return;
  const cmd = 'sudo env '
      + 'SELFEX_LOCAL_SRC="$HOME/workspace/cachyui/cachyui-main/selfex" '
      + 'SELFEX_SKIP_SERVE=1 '
      + 'bash "$HOME/workspace/cachyui/cachyui-main/selfex/install-selfex1.sh"';
  sendToTerminal(cmd, 'selfEx のインストールをターミナルで実行します。エラーが出た場合はその場で対応してください。');
}

function updateSelfex() {
  if (!confirm('このリポジトリに同梱された selfEx ソースをインストール先へ反映しますか？\n\n'
      + '・server.js (起動時に生成) / node_modules は保持されます\n'
      + '・反映後に selfex サービスを再起動します')) return;
  const cmd = 'sudo bash "$HOME/workspace/cachyui/cachyui-main/sync-selfex.sh"';
  sendToTerminal(cmd, 'selfEx のソースを反映します。完了後に selfEx タブの「更新」を押してください。');
}

// --- selfcode (右ペイン内蔵 / 同一オリジン・同一ポート) ---
// selfcode の HTTP/WS は cachy-UI が /selfcode/ 配下で中継するため、
// 別のポートや Tailscale serve の追加設定なしでそのまま利用できる。
// インストールはターミナルで実行する (進捗・エラーをその場で確認できるようにするため)。

function showSelfcodeStatus(msg, type) {
  const el = document.getElementById('selfcode-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

async function loadSelfcodePage() {
  const container = document.getElementById('selfcode-container');
  if (!container) return;
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showSelfcodeStatus('', '');
  try {
    const resp = await fetch('/api/selfcode/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderSelfcode(data);
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

function renderSelfcode(data) {
  const container = document.getElementById('selfcode-container');
  if (!container) return;

  if (!data.installed) {
    container.innerHTML = `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">selfcode は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          selfcode (セルフホスト型コードエディタ + opencode 連携) をこの PC に導入します。
          Tailscale の公開ポートは増やさず、cachy-UI と同じポート経由で利用します。
          インストールはターミナルで実行されるため、進捗やエラーを確認できます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installSelfcode()">インストール</button>
        </div>
      </div>`;
    return;
  }

  if (!data.active) {
    showSelfcodeStatus('selfcode サービスが停止しています。起動後に再度お試しください。', 'error');
  }
  container.innerHTML = '<iframe src="/selfcode/" class="selfcode-frame" title="selfcode"></iframe>';
}

function installSelfcode() {
  if (!confirm('selfcode をインストールしますか？\n\n'
      + '・この cachy-UI に同梱されたソースから node サービスとして登録します\n'
      + '・公開ポートは追加せず、cachy-UI と同じポートで利用します\n'
      + '・処理はターミナルで実行されるため、進捗やエラーをその場で確認できます\n'
      + '・完了後に selfcode タブの「更新」を押してください')) return;
  const cmd = 'SELFCODE_LOCAL_SRC="$HOME/workspace/cachyui/cachyui-main/selfcode" '
      + 'SELFCODE_SKIP_SERVE=1 '
      + 'bash "$HOME/workspace/cachyui/cachyui-main/selfcode/install-selfcode.sh"';
  sendToTerminal(cmd, 'selfcode のインストールをターミナルで実行します。エラーが出た場合はその場で対応してください。');
}

function updateSelfcode() {
  if (!confirm('このリポジトリに同梱された selfcode ソースをインストール先へ反映しますか？\n\n'
      + '・node_modules / 設定データは保持されます\n'
      + '・反映後に selfcode サービスを再起動します')) return;
  const cmd = 'sudo bash "$HOME/workspace/cachyui/cachyui-main/sync-selfcode.sh"';
  sendToTerminal(cmd, 'selfcode のソースを反映します。完了後に selfcode タブの「更新」を押してください。');
}

// --- Easy LXD ---
// --- Easy LXD (右ペイン内蔵 / 同一オリジン・同一ポート) ---
// HTTP (SSE 含む) / ターミナル WebSocket は /easylxd/ 配下で中継するため、
// 別のポートや Tailscale serve の追加設定なしでそのまま利用できる。
function showEasyLXDStatus(msg, type) {
  const el = document.getElementById('easylxd-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

async function loadEasyLXDPage() {
  const container = document.getElementById('easylxd-container');
  if (!container) return;
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showEasyLXDStatus('', '');
  try {
    const resp = await fetch('/api/easylxd/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderEasyLXD(data);
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

function renderEasyLXD(data) {
  const container = document.getElementById('easylxd-container');
  if (!container) return;

  if (!data.installed) {
    container.innerHTML = `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">Easy LXD は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          Easy LXD (LXD コンテナ管理 UI) をこの PC に導入します。
          同梱ソースからインストールし、Tailscale の公開ポートは増やしません。
          インストールはターミナルで実行されるため、進捗やエラーを確認できます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installEasyLXD()">インストール</button>
        </div>
      </div>`;
    return;
  }

  if (!data.active) {
    showEasyLXDStatus('Easy LXD サービスが停止しています。起動後に再度お試しください。', 'error');
  }
  container.innerHTML = '<iframe src="/easylxd/" class="selfcode-frame" title="Easy LXD"></iframe>';
}

function installEasyLXD() {
  if (!confirm('Easy LXD をインストールしますか？\n\n'
      + '・この cachy-UI に同梱されたソースから導入します\n'
      + '・公開ポートは追加せず、cachy-UI と同じポートで利用します\n'
      + '・処理はターミナルで実行されるため、進捗やエラーをその場で確認できます\n'
      + '・完了後に Easy LXD タブの「更新」を押してください')) return;
  const cmd = 'sudo env '
      + 'EASYLXD_LOCAL_SRC="$HOME/workspace/cachyui/cachyui-main/easylxd" '
      + 'EASYLXD_SKIP_SERVE=1 '
      + 'bash "$HOME/workspace/cachyui/cachyui-main/easylxd/install-easylxd1.sh"';
  sendToTerminal(cmd, 'Easy LXD のインストールをターミナルで実行します。エラーが出た場合はその場で対応してください。');
}

function updateEasyLXD() {
  if (!confirm('このリポジトリに同梱された Easy LXD ソースをインストール先へ反映しますか？\n\n'
      + '・node_modules は保持されます\n'
      + '・反映後に easy-lxd サービスを再起動します')) return;
  const cmd = 'sudo bash "$HOME/workspace/cachyui/cachyui-main/sync-easylxd.sh"';
  sendToTerminal(cmd, 'Easy LXD のソースを反映します。完了後に Easy LXD タブの「更新」を押してください。');
}

// --- VM Manager ---
// --- VM Manager (右ペイン内蔵 / 同一オリジン・同一ポート) ---
// HTTP / SSH WebSocket / noVNC (websockify) は /vmmanager/ 配下で中継するため、
// 別のポートや Tailscale serve の追加設定なしでそのまま利用できる。
function showVMManagerStatus(msg, type) {
  const el = document.getElementById('vmmanager-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

async function loadVMManagerPage() {
  const container = document.getElementById('vmmanager-container');
  if (!container) return;
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showVMManagerStatus('', '');
  try {
    const resp = await fetch('/api/vmmanager/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderVMManager(data);
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

function renderVMManager(data) {
  const container = document.getElementById('vmmanager-container');
  if (!container) return;

  if (!data.installed) {
    container.innerHTML = `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">VM Manager は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          VM Manager (libvirt の VM 管理 + noVNC コンソール + SSH ターミナル) をこの PC に導入します。
          同梱ソース (noVNC 含む) からインストールし、Tailscale の公開ポートは増やしません。
          インストールはターミナルで実行されるため、進捗やエラーを確認できます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installVMManager()">インストール</button>
        </div>
      </div>`;
    return;
  }

  if (!data.active) {
    showVMManagerStatus('VM Manager サービスが停止しています。起動後に再度お試しください。', 'error');
  }
  container.innerHTML = '<iframe src="/vmmanager/" class="selfcode-frame" title="VM Manager"></iframe>';
}

function installVMManager() {
  if (!confirm('VM Manager をインストールしますか？\n\n'
      + '・この cachy-UI に同梱されたソース (noVNC 含む) から導入します\n'
      + '・公開ポートは追加せず、cachy-UI と同じポートで利用します\n'
      + '・処理はターミナルで実行されるため、進捗やエラーをその場で確認できます\n'
      + '・完了後に VM Manager タブの「更新」を押してください')) return;
  const cmd = 'sudo env '
      + 'VMMANAGER_LOCAL_SRC="$HOME/workspace/cachyui/cachyui-main/vmmanager" '
      + 'VMMANAGER_SKIP_SERVE=1 '
      + 'bash "$HOME/workspace/cachyui/cachyui-main/vmmanager/install-vmmanager.sh"';
  sendToTerminal(cmd, 'VM Manager のインストールをターミナルで実行します。エラーが出た場合はその場で対応してください。');
}

function updateVMManager() {
  if (!confirm('このリポジトリに同梱された VM Manager ソースをインストール先へ反映しますか？\n\n'
      + '・venv / 生成された設定ファイルは保持されます\n'
      + '・反映後に vm-manage サービスを再起動します')) return;
  const cmd = 'sudo bash "$HOME/workspace/cachyui/cachyui-main/sync-vmmanager.sh"';
  sendToTerminal(cmd, 'VM Manager のソースを反映します。完了後に VM Manager タブの「更新」を押してください。');
}

// --- リモートデスクトップ (SelfRDP 内蔵 / この PC 専用) ---
// SelfRDP の IronRDP WASM クライアントを cachy-UI の右ペインで動かす。
// 接続先は 127.0.0.1:3389 固定、方式は自動判定、描画は軽量化固定。
// アセット配信と Gateway 中継は cachy-UI (3355) が担うため公開ポートは増やさない。
function showRemoteDesktopStatus(msg, type) {
  const el = document.getElementById('remotedesktop-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

// 解像度もブラウザ内に保持する (git / サーバーには保存しない)。
function getRdpResolution() {
  let value = '1280x800';
  try { value = localStorage.getItem(RDP_RESOLUTION_KEY) || value; } catch (e) {}
  const allowed = ['1024x768', '1280x800', '1600x900', '1920x1080', '2560x1440', '3440x1440', '3840x2160'];
  return allowed.includes(value) ? value : '1280x800';
}

function saveRdpResolution() {
  const el = document.getElementById('rdp-resolution');
  if (!el) return;
  try { localStorage.setItem(RDP_RESOLUTION_KEY, el.value); } catch (e) {}
}

// 表示サイズは SelfRDP と同じ3種類。既定は「縮小して全体表示」(比率維持・拡大なし)。
function getRdpViewMode() {
  let mode = 'fit';
  try { mode = localStorage.getItem(RDP_VIEWMODE_KEY) || 'fit'; } catch (e) {}
  return ['fit', 'fill', 'native'].includes(mode) ? mode : 'fit';
}

function applyRdpViewMode() {
  const canvas = document.getElementById('rdp-canvas');
  const wrap = document.getElementById('rdp-session');
  const select = document.getElementById('rdp-viewmode');
  if (!canvas || !wrap || !select) return;
  const mode = select.value;
  const cw = canvas.width || 1280;
  const ch = canvas.height || 800;

  if (mode === 'native') {
    canvas.style.width = cw + 'px';
    canvas.style.height = ch + 'px';
    canvas.style.objectFit = 'contain';
    wrap.style.overflow = 'auto';
    // はみ出す場合に中央揃えだと左端までスクロールできないため先頭揃えにする。
    wrap.style.justifyContent = 'flex-start';
    wrap.style.alignItems = 'flex-start';
  } else if (mode === 'fill') {
    canvas.style.width = '100%';
    canvas.style.height = '100%';
    canvas.style.objectFit = 'fill';
    wrap.style.overflow = 'hidden';
    wrap.style.justifyContent = 'center';
    wrap.style.alignItems = 'center';
  } else {
    // 縮小して全体表示: 枠に収まる範囲まで縮小するが、拡大はしない。
    const scale = Math.min(
      (wrap.clientWidth || cw) / cw,
      (wrap.clientHeight || ch) / ch,
      1
    );
    canvas.style.width = Math.floor(cw * scale) + 'px';
    canvas.style.height = Math.floor(ch * scale) + 'px';
    canvas.style.objectFit = 'contain';
    wrap.style.overflow = 'hidden';
    wrap.style.justifyContent = 'center';
    wrap.style.alignItems = 'center';
  }
  try { localStorage.setItem(RDP_VIEWMODE_KEY, mode); } catch (e) {}
}

async function loadRemoteDesktopPage() {
  const container = document.getElementById('remotedesktop-container');
  if (!container) return;
  // 接続中に再描画すると canvas / iframe が作り直されてセッションが壊れるため、そのままにする。
  if (rdpSession || vncConnected) {
    showRemoteDesktopStatus('接続中です', 'success');
    return;
  }
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showRemoteDesktopStatus('', '');
  try {
    const [resp, vncResp] = await Promise.all([
      fetch('/api/remotedesktop/status'),
      // VNC の状態取得に失敗しても RDP 側の表示は妨げない。
      fetch('/api/remotedesktop/novnc/status').catch(() => null),
    ]);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    const vncData = vncResp ? await vncResp.json().catch(() => ({})) : {};
    renderRemoteDesktop({
      ...data,
      novnc_installed: !!vncData.installed,
      novnc_active: !!vncData.active,
    });
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

// 「VNCで接続」カード + noVNC 表示領域 (「接続先: このPC」の RDP カードより上に置く)。
// OpenCode Desktop の「noVNC同時表示」と同じ TigerVNC サーバー (127.0.0.1:5910) を
// 共用するため、KRDP/RDP サーバーの設定や SelfRDP の導入なしにこのPCを操作できる。
// SelfRDP同時表示の埋め込みモード (?view=remotedesktop) では従来どおり表示しない。
function renderVncCard(data) {
  if (document.body.classList.contains('rdp-embed')) return '';
  const badge = data.novnc_active
    ? '<span class="badge badge-active">VNCサーバー稼働中</span>'
    : (data.novnc_installed
      ? '<span class="badge badge-other">VNCサーバー未起動</span>'
      : '<span class="badge badge-warn">tigervnc 未導入（初回接続時に導入します）</span>');
  const vncSize = getVncSize();
  return `
    <div class="stat-card" style="margin-bottom:1rem;">
      <div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap;">
        <span style="font-weight:600;">VNCで接続</span>
        ${badge}
        <span class="muted" style="font-size:0.78rem;">おすすめ・RDPサーバー設定 不要</span>
      </div>
      <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
        TigerVNC (Wayland: w0vncserver / X11: x0vncserver) がこのPCの実画面を配信し、noVNC で操作します。
        CachyOS のリモートデスクトップ設定 (krdp) や SelfRDP の導入は不要で、VNC パスワードは自動生成されて
        サーバー側 (0600) に保存されるため毎回の入力も不要です。新しい公開ポートは作らず、cachy-UI と同じ
        3355 番経由で接続します (「AIブラウザ」の「noVNC同時表示」と同じ VNC サーバーを共用します)。
        Wayland では初回のみ、このPCの画面に画面共有の許可ダイアログが表示されることがあるため実機で
        「許可」してください (記憶され次回以降は自動接続。許可するまで自動で再接続を試み続けます)。
        表示サイズは「小 (既定) / 中 / 大」ボタンで切り替えられます。
      </div>
      <div style="display:flex;justify-content:flex-end;align-items:center;gap:0.5rem;margin-top:0.5rem;flex-wrap:wrap;">
        <span class="muted" style="font-size:0.78rem;margin-right:auto;">表示サイズ:
          <button type="button" class="btn btn-sm ${vncSize === 's' ? 'btn-primary' : 'btn-secondary'}" data-vnc-size="s" onclick="setVncSize('s')">小</button>
          <button type="button" class="btn btn-sm ${vncSize === 'm' ? 'btn-primary' : 'btn-secondary'}" data-vnc-size="m" onclick="setVncSize('m')">中</button>
          <button type="button" class="btn btn-sm ${vncSize === 'l' ? 'btn-primary' : 'btn-secondary'}" data-vnc-size="l" onclick="setVncSize('l')">大</button>
        </span>
        <button class="btn btn-secondary" id="btn-vnc-hankaku" onclick="sendVncHankaku()" disabled title="半角/全角キーをVNC先に送信します">半角/全角</button>
        <button class="btn btn-secondary" id="btn-vnc-screenshot" onclick="saveVncScreenshot()" disabled title="VNC画面をPNG画像として保存します">スクリーンショット</button>
        <button class="btn btn-secondary" id="btn-vnc-fullscreen" onclick="toggleVncFullscreen()" disabled>全画面</button>
        <button class="btn btn-secondary" id="btn-vnc-disconnect" onclick="disconnectRemoteDesktopVnc()" disabled>切断</button>
        <button class="btn btn-primary" id="btn-vnc-connect" onclick="connectRemoteDesktopVnc()">VNCで接続</button>
      </div>
    </div>
    <div id="vnc-session" class="vnc-session vnc-size-${vncSize}" style="display:none;"><iframe id="vnc-frame" title="このPCの画面 (noVNC)" allowfullscreen></iframe></div>`;
}

function renderRemoteDesktop(data) {
  const container = document.getElementById('remotedesktop-container');
  if (!container) return;
  const vncCard = renderVncCard(data);

  if (!data.installed) {
    container.innerHTML = vncCard + `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">SelfRDP は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          SelfRDP (IronRDP WASM クライアント + Devolutions Gateway) をこの PC に導入します。
          接続先はこの PC (127.0.0.1:3389) に固定され、Tailscale の公開ポートは作りません。
          cachy-UI の 3355 番経由だけで利用します。処理はターミナルで実行されます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installRemoteDesktop()">インストール</button>
        </div>
      </div>
      <p class="muted">SelfRDP (RDP) で接続するには RDP サーバー (krdp など) がこの PC で待受している必要があります。
      「アプリ/設定」のリモートデスクトップ (krdp) を先に導入してください。
      手軽にこのPCを操作するだけなら、上の「VNCで接続」で RDP サーバーなしに利用できます。</p>`;
    return;
  }

  let savedUser = '';
  let savedPassword = '';
  let savePassword = true;
  try {
    savedUser = localStorage.getItem(RDP_USER_KEY) || '';
    savePassword = localStorage.getItem(RDP_SAVE_PASSWORD_KEY) !== '0';
    if (savePassword) savedPassword = localStorage.getItem(RDP_PASSWORD_KEY) || '';
  } catch (e) {}
  const user = savedUser || data.user || '';
  const resolutions = ['1024x768', '1280x800', '1600x900', '1920x1080', '2560x1440', '3440x1440', '3840x2160'];
  const resolution = getRdpResolution();
  const options = resolutions.map(r => `<option value="${r}"${r === resolution ? ' selected' : ''}>${r.replace('x', ' × ')}</option>`).join('');
  const viewMode = getRdpViewMode();

  container.innerHTML = vncCard + `
    <div class="stat-card" style="margin-bottom:1rem;">
      <div style="display:flex;align-items:center;gap:0.5rem;">
        <span style="font-weight:600;">接続先: この PC</span>
        <span class="badge ${data.active ? 'badge-active' : 'badge-inactive'}">${data.active ? 'サービス稼働中' : 'サービス未稼働'}</span>
      </div>
      <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
        127.0.0.1:3389 に固定しています。接続方式は自動判定、描画は軽量化固定です。
        新しい公開ポートは作らず、cachy-UI と同じ 3355 番経由で接続します。
        ユーザー名とパスワードはこの PC のログイン情報 (KRDP の認証) です。
      </div>
    </div>
    <div class="stat-card" style="margin-bottom:1rem;">
      <div class="rdp-form-grid">
        <div class="form-group" style="margin-bottom:0;">
          <label for="rdp-username">ユーザー名</label>
          <input type="text" id="rdp-username" autocomplete="username" value="${escapeAttr(user)}">
        </div>
        <div class="form-group" style="margin-bottom:0;">
          <label for="rdp-password">パスワード (任意)</label>
          <input type="password" id="rdp-password" autocomplete="current-password" placeholder="不要なら空欄" value="${escapeAttr(savedPassword)}">
        </div>
        <div class="form-group" style="margin-bottom:0;">
          <label for="rdp-resolution">解像度</label>
          <select id="rdp-resolution" onchange="saveRdpResolution()">${options}</select>
        </div>
        <div class="form-group" style="margin-bottom:0;display:flex;align-items:center;">
          <label for="rdp-save-password" style="display:flex;align-items:center;gap:0.4rem;margin:0;cursor:pointer;">
            <input type="checkbox" id="rdp-save-password" ${savePassword ? 'checked' : ''}> パスワードを保存
          </label>
        </div>
      </div>
      <div class="rdp-toolbar" style="margin-top:0.9rem;">
        <select id="rdp-viewmode" onchange="applyRdpViewMode()" title="表示サイズ" style="padding:0.35rem 0.5rem;background:var(--bg-base);border:1px solid var(--border);border-radius:var(--radius-sm);color:var(--text-primary);font-size:0.8rem;">
          <option value="fit"${viewMode === 'fit' ? ' selected' : ''}>縮小して全体表示</option>
          <option value="fill"${viewMode === 'fill' ? ' selected' : ''}>ウィンドウに合わせる</option>
          <option value="native"${viewMode === 'native' ? ' selected' : ''}>原寸大</option>
        </select>
        <button class="btn btn-primary" id="btn-rdp-connect" onclick="connectRemoteDesktop()">接続</button>
        <button class="btn btn-secondary" id="btn-rdp-disconnect" onclick="disconnectRemoteDesktop()" disabled>切断</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([0x29])" title="半角/全角">半角/全角</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([125])" title="変換">変換</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([123])" title="無変換">無変換</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([29,56,83])" title="Ctrl+Alt+Del">Ctrl+Alt+Del</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([91])" title="Windowsキー">Win</button>
        <button class="btn btn-secondary" onclick="sendRdpKeys([56,15])" title="Alt+Tab">Alt+Tab</button>
        <button class="btn btn-secondary" onclick="toggleRdpFullscreen()">全画面</button>
      </div>
      <div class="muted" style="font-size:0.75rem;margin-top:0.6rem;">
        保存したパスワードはこのブラウザ内 (localStorage) にだけ保持され、gitリポジトリやサーバーのファイルには保存されません。
      </div>
    </div>
    <div id="rdp-session" class="rdp-session" style="display:none;"><canvas id="rdp-canvas" tabindex="0"></canvas></div>`;
}

function installRemoteDesktop() {
  if (!confirm('SelfRDP をこの PC にインストールしますか？\n\n'
      + '・Devolutions Gateway と IronRDP WASM クライアントを ~/workspace/selfrdp/selfrdp-main に導入します\n'
      + '・接続先はこの PC (127.0.0.1:3389) 固定です\n'
      + '・Tailscale Serve の公開ポートは作らず、cachy-UI (3355) 経由だけで利用します\n'
      + '・処理はターミナルで実行されます。完了後に「更新」を押してください。')) return;
  sendToTerminal(
    'sudo bash ~/workspace/cachyui/cachyui-main/install-selfrdp-cachy.sh',
    'SelfRDP のインストールをターミナルで実行します。完了後に「更新」を押してください。'
  );
}

// VNC表示サイズ (小=既定の列幅いっぱい / 中 / 大=ウィンドウ幅に近い大きさ)。
// 選択はブラウザ内に保持する (RDPの表示サイズと同じ方式)。
function getVncSize() {
  let size = 's';
  try { size = localStorage.getItem(VNC_SIZE_KEY) || 's'; } catch (e) {}
  return ['s', 'm', 'l'].includes(size) ? size : 's';
}

// 同一オリジンの iframe (noVNC) へリサイズを通知し、自動スケーリングを再計算させる。
// 表示領域のサイズ変更や全画面切替時は、子ウィンドウの resize を待つだけでは
// 拡大されない場合があるため、2フレーム後に明示的に通知する。
function notifyVncResize() {
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const frame = document.getElementById('vnc-frame');
    if (!frame || !frame.contentWindow) return;
    try { frame.contentWindow.dispatchEvent(new frame.contentWindow.Event('resize')); } catch (e) {}
  }));
}

function setVncSize(size) {
  if (!['s', 'm', 'l'].includes(size)) return;
  try { localStorage.setItem(VNC_SIZE_KEY, size); } catch (e) {}
  const sessionEl = document.getElementById('vnc-session');
  if (sessionEl) sessionEl.className = `vnc-session vnc-size-${size}`;
  document.querySelectorAll('[data-vnc-size]').forEach(btn => {
    const active = btn.dataset.vncSize === size;
    btn.classList.toggle('btn-primary', active);
    btn.classList.toggle('btn-secondary', !active);
  });
  notifyVncResize();
}

// 全画面の開始/終了後にも noVNC 側のスケーリングを再計算させる。
document.addEventListener('fullscreenchange', notifyVncResize);

// --- リモートデスクトップ: VNCで接続 (noVNC / TigerVNC 共用) ---
// OpenCode Desktop の「noVNC同時表示」と同じ VNC サーバーを共用する。
// バックエンドが tigervnc の導入 (初回のみ)・VNC パスワードの自動生成・
// 127.0.0.1:5910 の VNC サーバー起動を冪等に行うため、KRDP/RDP サーバーの
// 設定や SelfRDP の導入は不要で、パスワードも毎回入力しなくてよい。
// 表示は同一オリジンの noVNC (vnc.html) を iframe に埋め込む。
async function connectRemoteDesktopVnc() {
  const connectBtn = document.getElementById('btn-vnc-connect');
  if (vncConnected) return;
  if (connectBtn) connectBtn.disabled = true;
  showRemoteDesktopStatus('VNCの準備をしています（初回は tigervnc の導入を行います）...', 'info');
  try {
    const resp = await fetch('/api/remotedesktop/novnc-setup', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'VNCの準備に失敗しました');

    // パスワードは URL のクエリ (サーバーログに残る) ではなくフラグメントで渡す
    // (分割ページ static/novnc-screen.html と同じ方式)。取得できない場合は
    // noVNC 側がパスワード入力を求める。スケーリングは実画面の解像度を変えない
    // 「ローカルでスケーリング」を既定にし、承認ダイアログ待ちの間は自動で
    // 再接続を試み続ける (reconnect_max_attempts=0 は無制限)。
    let hash = 'autoconnect=true&resize=scale&reconnect=true&reconnect_delay=1000&reconnect_max_attempts=0';
    try {
      const pr = await fetch('/api/remotedesktop/novnc-password');
      const pd = await pr.json().catch(() => ({}));
      if (pr.ok && pd.success && pd.password) {
        hash += '&password=' + encodeURIComponent(pd.password);
      }
    } catch (e) { /* noVNC 側で入力を求める */ }

    const frame = document.getElementById('vnc-frame');
    const sessionEl = document.getElementById('vnc-session');
    if (!frame || !sessionEl) throw new Error('VNC表示領域が見つかりません');
    frame.src = `${location.origin}/novnc-desktop/vnc.html?r=${Date.now()}#${hash}`;
    sessionEl.style.display = 'block';
    vncConnected = true;
    const disconnectBtn = document.getElementById('btn-vnc-disconnect');
    if (disconnectBtn) disconnectBtn.disabled = false;
    const fullscreenBtn = document.getElementById('btn-vnc-fullscreen');
    if (fullscreenBtn) fullscreenBtn.disabled = false;
    const hankakuBtn = document.getElementById('btn-vnc-hankaku');
    if (hankakuBtn) hankakuBtn.disabled = false;
    const screenshotBtn = document.getElementById('btn-vnc-screenshot');
    if (screenshotBtn) screenshotBtn.disabled = false;
    showRemoteDesktopStatus(data.message || 'VNCで接続しました', 'success');
    sessionEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (e) {
    showRemoteDesktopStatus(`VNCの準備に失敗しました: ${e.message}`, 'error');
  } finally {
    if (connectBtn) connectBtn.disabled = false;
  }
}

function disconnectRemoteDesktopVnc() {
  const frame = document.getElementById('vnc-frame');
  const sessionEl = document.getElementById('vnc-session');
  if (frame) frame.src = 'about:blank';
  if (sessionEl) sessionEl.style.display = 'none';
  vncConnected = false;
  const disconnectBtn = document.getElementById('btn-vnc-disconnect');
  if (disconnectBtn) disconnectBtn.disabled = true;
  const fullscreenBtn = document.getElementById('btn-vnc-fullscreen');
  if (fullscreenBtn) fullscreenBtn.disabled = true;
  const hankakuBtn = document.getElementById('btn-vnc-hankaku');
  if (hankakuBtn) hankakuBtn.disabled = true;
  const screenshotBtn = document.getElementById('btn-vnc-screenshot');
  if (screenshotBtn) screenshotBtn.disabled = true;
  showRemoteDesktopStatus('VNCを切断しました（VNCサーバー自体は次回の接続を速くするため起動したままです）', 'info');
}

function toggleVncFullscreen() {
  const el = document.getElementById('vnc-session');
  if (!el || el.style.display === 'none') return;
  if (document.fullscreenElement) document.exitFullscreen();
  else if (el.requestFullscreen) el.requestFullscreen();
}

// 半角/全角キー (XK_Zenkaku_Hankaku) を iframe 内の noVNC 経由で送信する。
// keysym のみだとゲスト側のキーマップ変換で反映されないため、物理スキャンコード
// 0x29 に対応する物理キー名 "Backquote" を併せて渡す (VM Manager 詳細画面と同じ方式)。
// iframe は同一オリジンで、noVNC 側 (vnc.html) が window.UI を公開している。
function sendVncHankaku() {
  const frame = document.getElementById('vnc-frame');
  const rfb = frame && frame.contentWindow && frame.contentWindow.UI
    ? frame.contentWindow.UI.rfb : null;
  if (!rfb || typeof rfb.sendKey !== 'function') {
    showRemoteDesktopStatus('VNC接続がまだ完了していないため、半角/全角キーを送信できません', 'error');
    return;
  }
  rfb.sendKey(0xff2a, 'Backquote');
  // 送信後もそのまま入力を続けられるよう、フォーカスを VNC 画面へ戻す
  if (typeof rfb.focus === 'function') rfb.focus();
  else if (frame.contentWindow) frame.contentWindow.focus();
}

// iframe 内の noVNC 描画 canvas を PNG としてダウンロード保存する。
// canvas の内部解像度はこのPCの実画面の解像度なので、表示倍率に依らない。
function saveVncScreenshot() {
  const frame = document.getElementById('vnc-frame');
  const doc = frame ? frame.contentDocument : null;
  const canvas = doc ? doc.querySelector('canvas') : null;
  if (!canvas || !canvas.width || !canvas.height) {
    showRemoteDesktopStatus('VNC画面がまだ表示されていないため、スクリーンショットを保存できません', 'error');
    return;
  }
  const now = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const filename = `screenshot-${stamp}.png`;
  const save = (href) => {
    const a = document.createElement('a');
    a.href = href;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
  };
  if (canvas.toBlob) {
    canvas.toBlob((blob) => {
      if (!blob) {
        showRemoteDesktopStatus('スクリーンショットの作成に失敗しました', 'error');
        return;
      }
      const url = URL.createObjectURL(blob);
      save(url);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }, 'image/png');
  } else {
    save(canvas.toDataURL('image/png'));
  }
  // 保存後もそのまま入力を続けられるよう、フォーカスを VNC 画面へ戻す
  const rfb = frame.contentWindow && frame.contentWindow.UI
    ? frame.contentWindow.UI.rfb : null;
  if (rfb && typeof rfb.focus === 'function') rfb.focus();
  else if (frame.contentWindow) frame.contentWindow.focus();
}

// IronRDP の WASM は cachy-UI と同一オリジンで配信する (公開ポート追加なし)。
async function loadRdpModule() {
  if (!rdpModule) {
    rdpModule = await import('/api/remotedesktop/assets/pkg/ironrdp_web.js');
  }
  // wasm-bindgen の初期化関数は default export (SelfRDP の `import init, {...}` と同じ)。
  // 動的 import では名前空間の .default から取得する必要がある。
  const init = rdpModule.default;
  if (typeof init !== 'function') {
    throw new Error('IronRDP の初期化関数を読み込めませんでした');
  }
  await init();
  rdpModule.setup('info');
  return rdpModule;
}

async function connectRemoteDesktop() {
  const connectBtn = document.getElementById('btn-rdp-connect');
  const username = (document.getElementById('rdp-username')?.value || '').trim();
  const password = document.getElementById('rdp-password')?.value || '';
  const res = (document.getElementById('rdp-resolution')?.value || '1280x800').split('x');
  const width = Number(res[0]) || 1280;
  const height = Number(res[1]) || 800;
  if (!username) {
    showRemoteDesktopStatus('ユーザー名を入力してください', 'error');
    return;
  }
  if (connectBtn) connectBtn.disabled = true;

  try {
    showRemoteDesktopStatus('IronRDP を初期化中...', 'info');
    const mod = await loadRdpModule();

    // 方式は自動判定に固定 (UI では選択させない)。
    let credssp = true;
    try {
      const pr = await fetch('/api/remotedesktop/probe');
      const pj = await pr.json();
      if (pj.ok) credssp = !!pj.credssp;
    } catch (e) { /* 判定できない場合は既定値を使う */ }

    showRemoteDesktopStatus('接続トークンを取得中...', 'info');
    const tr = await fetch('/api/remotedesktop/token');
    const tj = await tr.json().catch(() => ({}));
    if (!tr.ok || !tj.ok) {
      throw new Error(tj.detail || tj.message || 'トークン取得に失敗しました');
    }

    showRemoteDesktopStatus('接続中...', 'info');
    const canvas = document.getElementById('rdp-canvas');
    const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
    const builder = new mod.SessionBuilder()
      .destination('127.0.0.1')
      .proxyAddress(`${protocol}://${location.host}/ws/remotedesktop/jet`)
      .authToken(tj.token)
      .username(username)
      .password(password)
      .desktopSize(new mod.DesktopSize(width, height))
      .renderCanvas(canvas)
      .setCursorStyleCallbackContext(canvas)
      .setCursorStyleCallback(() => {})
      .extension(new mod.Extension('enable_credssp', credssp))
      // 描画軽量化 (壁紙・フォントスムージング・メニューアニメ等を無効化)
      .extension(new mod.Extension('performance_flags', 0x87));

    rdpSession = await builder.connect();
    rdpConnected = true;

    // 認証成功後にだけ保存する (誤ったパスワードを残さないため)。
    // 保存先はブラウザの localStorage のみで、git / サーバーには書き込まない。
    try {
      const saveEl = document.getElementById('rdp-save-password');
      const shouldSave = !saveEl || saveEl.checked;
      localStorage.setItem(RDP_USER_KEY, username);
      if (shouldSave) {
        localStorage.setItem(RDP_SAVE_PASSWORD_KEY, '1');
        localStorage.setItem(RDP_PASSWORD_KEY, password);
      } else {
        localStorage.setItem(RDP_SAVE_PASSWORD_KEY, '0');
        localStorage.removeItem(RDP_PASSWORD_KEY);
      }
    } catch (e) {}

    const sessionEl = document.getElementById('rdp-session');
    if (sessionEl) sessionEl.style.display = 'block';
    bindRemoteDesktopInput(canvas, rdpSession);
    const disconnectBtn = document.getElementById('btn-rdp-disconnect');
    if (disconnectBtn) disconnectBtn.disabled = false;
    showRemoteDesktopStatus('接続しました', 'success');

    const info = await rdpSession.run();
    showRemoteDesktopStatus('セッション終了: ' + (info && info.reason ? info.reason() : '切断'), 'info');
    disconnectRemoteDesktop(false);
  } catch (err) {
    const detail = err && err.backtrace ? err.backtrace() : String(err);
    // サーバー側の認証拒否は "disconnect provider ultimatum" として通知される。
    // この PC のログイン情報が必要であることを明示する。
    if (/ultimatum|authentication|credential|password/i.test(detail)) {
      showRemoteDesktopStatus(
        '認証に失敗しました。このPCのログインユーザー名とパスワードを入力してください。'
        + ' (初期値のユーザー名: ' + escapeHtml((document.getElementById('rdp-username')?.value || '').trim()) + ')',
        'error'
      );
    } else if (rdpConnected) {
      showRemoteDesktopStatus('セッションが切断されました: ' + detail, 'error');
    } else {
      showRemoteDesktopStatus('接続に失敗しました: ' + detail, 'error');
    }
    disconnectRemoteDesktop(false);
  } finally {
    if (connectBtn) connectBtn.disabled = false;
  }
}

function disconnectRemoteDesktop(ask = true) {
  if (ask && rdpSession && !confirm('接続を切断しますか？')) return;
  if (rdpInputAbort) {
    rdpInputAbort.abort();
    rdpInputAbort = null;
  }
  if (rdpResizeObserver) {
    rdpResizeObserver.disconnect();
    rdpResizeObserver = null;
  }
  if (rdpSession) {
    try { rdpSession.shutdown(); } catch (e) {}
    rdpSession = null;
  }
  rdpConnected = false;
  const sessionEl = document.getElementById('rdp-session');
  if (sessionEl) sessionEl.style.display = 'none';
  const disconnectBtn = document.getElementById('btn-rdp-disconnect');
  if (disconnectBtn) disconnectBtn.disabled = true;
  if (ask) showRemoteDesktopStatus('切断しました', 'info');
}

function toggleRdpFullscreen() {
  const el = document.getElementById('rdp-session');
  if (!el || el.style.display === 'none') return;
  if (document.fullscreenElement) document.exitFullscreen();
  else if (el.requestFullscreen) el.requestFullscreen();
}

// SelfRDP と同じ PS/2 スキャンコード表。日本語キーボードの特殊キーも送れるようにする。
const RDP_SCANCODES = {
  KeyA:30,KeyB:48,KeyC:46,KeyD:32,KeyE:18,KeyF:33,KeyG:34,KeyH:35,KeyI:23,KeyJ:36,KeyK:37,KeyL:38,
  KeyM:50,KeyN:49,KeyO:24,KeyP:25,KeyQ:16,KeyR:19,KeyS:31,KeyT:20,KeyU:22,KeyV:47,KeyW:17,KeyX:45,KeyY:21,KeyZ:44,
  Digit0:11,Digit1:2,Digit2:3,Digit3:4,Digit4:5,Digit5:6,Digit6:7,Digit7:8,Digit8:9,Digit9:10,
  Enter:28,Escape:1,Backspace:14,Tab:15,Space:57,ShiftLeft:42,ShiftRight:54,ControlLeft:29,ControlRight:97,
  AltLeft:56,AltRight:100,MetaLeft:91,ArrowUp:72,ArrowDown:80,ArrowLeft:75,ArrowRight:77,
  F1:59,F2:60,F3:61,F4:62,F5:63,F6:64,F7:65,F8:66,F9:67,F10:68,F11:87,F12:88,
  Minus:12,Equal:13,BracketLeft:26,BracketRight:27,Backslash:43,Semicolon:39,Quote:40,
  Comma:51,Period:52,Slash:53,Backquote:41,CapsLock:58,Delete:83,Home:71,End:79,PageUp:73,PageDown:81,
  IntlYen:124,KanaMode:112,Hiragana:113,NonConvert:123,Convert:125,
};

function rdpSendTransaction(events) {
  if (!rdpSession || !rdpModule || !events.length) return;
  const transaction = new rdpModule.InputTransaction();
  events.forEach(e => transaction.addEvent(e));
  try { rdpSession.applyInputs(transaction); } catch (e) {}
}

function sendRdpKeys(codes) {
  if (!rdpSession || !rdpModule) {
    showRemoteDesktopStatus('接続中ではありません', 'error');
    return;
  }
  rdpSendTransaction(codes.map(c => rdpModule.DeviceEvent.keyPressed(c)));
  setTimeout(() => {
    rdpSendTransaction(codes.slice().reverse().map(c => rdpModule.DeviceEvent.keyReleased(c)));
  }, 90);
  const canvas = document.getElementById('rdp-canvas');
  if (canvas) canvas.focus();
}

function bindRemoteDesktopInput(canvas, session) {
  if (rdpInputAbort) rdpInputAbort.abort();
  const ac = new AbortController();
  rdpInputAbort = ac;
  const opt = { signal: ac.signal };

  canvas.addEventListener('mousemove', e => {
    const r = canvas.getBoundingClientRect();
    const cw = canvas.width || 1280, ch = canvas.height || 800;
    const mode = (document.getElementById('rdp-viewmode')?.value) || getRdpViewMode();
    let x, y;
    if (mode === 'fill') {
      // 比率を無視して枠いっぱいに伸ばしているため、縦横別に換算する。
      x = (e.clientX - r.left) * cw / r.width;
      y = (e.clientY - r.top) * ch / r.height;
    } else {
      // fit / native は要素自体が比率維持でリサイズされるためレターボックスは無い。
      const s = Math.min(r.width / cw, r.height / ch) || 1;
      x = (e.clientX - r.left) / s;
      y = (e.clientY - r.top) / s;
    }
    rdpSendTransaction([rdpModule.DeviceEvent.mouseMove(x, y)]);
  }, opt);
  canvas.addEventListener('mousedown', e => rdpSendTransaction([rdpModule.DeviceEvent.mouseButtonPressed(e.button)]), opt);
  canvas.addEventListener('mouseup', e => rdpSendTransaction([rdpModule.DeviceEvent.mouseButtonReleased(e.button)]), opt);
  canvas.addEventListener('wheel', e => {
    e.preventDefault();
    rdpSendTransaction([rdpModule.DeviceEvent.wheelRotations(true, e.deltaY > 0 ? -1 : 1, 0)]);
  }, { passive: false, signal: ac.signal });
  canvas.addEventListener('keydown', e => {
    const sc = RDP_SCANCODES[e.code];
    if (sc !== undefined) {
      e.preventDefault();
      rdpSendTransaction([rdpModule.DeviceEvent.keyPressed(sc)]);
    }
  }, opt);
  canvas.addEventListener('keyup', e => {
    const sc = RDP_SCANCODES[e.code];
    if (sc !== undefined) {
      e.preventDefault();
      rdpSendTransaction([rdpModule.DeviceEvent.keyReleased(sc)]);
    }
  }, opt);

  // 表示モードを適用する。IronRDP が canvas の実サイズを決めるのはrun()開始後なので、
  // すぐ + 少し遅れてにも適用し直す (SelfRDP と同じ)。
  applyRdpViewMode();
  setTimeout(applyRdpViewMode, 200);
  setTimeout(applyRdpViewMode, 1000);
  if (rdpResizeObserver) rdpResizeObserver.disconnect();
  if (typeof ResizeObserver !== 'undefined') {
    rdpResizeObserver = new ResizeObserver(() => applyRdpViewMode());
    rdpResizeObserver.observe(document.getElementById('rdp-session'));
  }
  window.addEventListener('resize', applyRdpViewMode, { signal: ac.signal });
  canvas.focus();
}

// --- Disk Manager ---
// --- Disk Manager (右ペイン内蔵 / 同一オリジン・同一ポート) ---
// HTTP (SSE 含む) は cachy-UI が /diskmanager/ 配下で中継するため、
// 別のポートや Tailscale serve の追加設定なしでそのまま利用できる。
function showDiskManagerStatus(msg, type) {
  const el = document.getElementById('diskmanager-status');
  if (!el) return;
  el.className = type ? `status-msg show ${type}` : 'status-msg';
  el.textContent = msg || '';
}

async function loadDiskManagerPage() {
  const container = document.getElementById('diskmanager-container');
  if (!container) return;
  container.innerHTML = '<p class="muted">読み込み中<span class="spinner"></span></p>';
  showDiskManagerStatus('', '');
  try {
    const resp = await fetch('/api/diskmanager/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderDiskManager(data);
  } catch (e) {
    container.innerHTML = `<p class="muted">状態取得に失敗しました: ${escapeHtml(e.message)}</p>`;
  }
}

function renderDiskManager(data) {
  const container = document.getElementById('diskmanager-container');
  if (!container) return;

  if (!data.installed) {
    container.innerHTML = `
      <div class="stat-card" style="margin-bottom:1rem;">
        <div style="display:flex;align-items:center;gap:0.5rem;">
          <span style="font-weight:600;">Disk Manager は未インストールです</span>
          <span class="badge badge-warn">未導入</span>
        </div>
        <div class="muted" style="font-size:0.78rem;margin-top:0.4rem;">
          Disk Manager (パーティション操作・S.M.A.R.T.・クローン/レスキューなど) をこの PC に導入します。
          同梱ソースからインストールし、Tailscale の公開ポートは増やしません。
          インストールはターミナルで実行されるため、進捗やエラーを確認できます。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:0.5rem;margin-top:0.5rem;">
          <button class="btn btn-primary" onclick="installDiskManager()">インストール</button>
        </div>
      </div>`;
    return;
  }

  if (!data.active) {
    showDiskManagerStatus('Disk Manager サービスが停止しています。起動後に再度お試しください。', 'error');
  }
  container.innerHTML = '<iframe src="/diskmanager/" class="selfcode-frame" title="Disk Manager"></iframe>';
}

function installDiskManager() {
  if (!confirm('Disk Manager をインストールしますか？\n\n'
      + '・この cachy-UI に同梱されたソースから導入します\n'
      + '・公開ポートは追加せず、cachy-UI と同じポートで利用します\n'
      + '・処理はターミナルで実行されるため、進捗やエラーをその場で確認できます\n'
      + '・完了後に Disk Manager タブの「更新」を押してください')) return;
  // ターミナルはプライマリユーザーで動くため、root 必須のインストーラは sudo env で実行する。
  const cmd = 'sudo env '
      + 'DISKMANAGER_LOCAL_SRC="$HOME/workspace/cachyui/cachyui-main/diskmanager" '
      + 'DISKMANAGER_SKIP_SERVE=1 '
      + 'bash "$HOME/workspace/cachyui/cachyui-main/diskmanager/install.sh"';
  sendToTerminal(cmd, 'Disk Manager のインストールをターミナルで実行します。エラーが出た場合はその場で対応してください。');
}

function updateDiskManager() {
  if (!confirm('このリポジトリに同梱された Disk Manager ソースをインストール先へ反映しますか？\n\n'
      + '・logs などの生成物は保持されます\n'
      + '・反映後に diskmanager サービスを再起動します')) return;
  const cmd = 'sudo bash "$HOME/workspace/cachyui/cachyui-main/sync-diskmanager.sh"';
  sendToTerminal(cmd, 'Disk Manager のソースを反映します。完了後に Disk Manager タブの「更新」を押してください。');
}

// --- Backup / Restore ---
let backupStatusData = null;

// --- Clonezilla ISO Download ---
let czDlPollTimer = null;

function stopCzDlPolling() {
  if (czDlPollTimer) {
    clearInterval(czDlPollTimer);
    czDlPollTimer = null;
  }
}

async function loadClonezillaVersions() {
  const sel = document.getElementById('cz-version-select');
  const fileBtn = document.getElementById('btn-cz-files');
  try {
    const resp = await fetch('/api/backup/clonezilla-versions');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    sel.innerHTML = data.versions.map(v =>
      `<option value="${escapeAttr(v.name)}">${escapeHtml(v.name)}</option>`
    ).join('') || '<option value="">バージョンがありません</option>';
    sel.disabled = false;
    fileBtn.disabled = false;
  } catch (e) {
    sel.innerHTML = '<option value="">バージョン一覧の取得に失敗しました</option>';
    showBackupStatus(`Clonezillaバージョン取得エラー: ${e.message}`, 'error');
  }
}

async function loadClonezillaFiles() {
  const version = document.getElementById('cz-version-select').value;
  const fileSel = document.getElementById('cz-file-select');
  const dlBtn = document.getElementById('btn-cz-dl');
  if (!version) return;
  fileSel.innerHTML = '<option value="">読み込み中...</option>';
  fileSel.disabled = true;
  dlBtn.disabled = true;
  try {
    const resp = await fetch(`/api/backup/clonezilla-files?version=${encodeURIComponent(version)}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    fileSel.innerHTML = data.files.map(f =>
      `<option value="${escapeAttr(f.download_url)}" data-filename="${escapeAttr(f.name)}">${escapeHtml(f.name)}</option>`
    ).join('') || '<option value="">ISOファイルがありません</option>';
    fileSel.disabled = false;
    dlBtn.disabled = false;
  } catch (e) {
    fileSel.innerHTML = '<option value="">ファイル一覧の取得に失敗しました</option>';
    showBackupStatus(`Clonezillaファイル取得エラー: ${e.message}`, 'error');
  }
}

async function pollCzDownloadStatus() {
  const statusEl = document.getElementById('cz-dl-status');
  const progress = document.getElementById('cz-dl-progress');
  const bar = document.getElementById('cz-dl-progress-bar');
  const text = document.getElementById('cz-dl-progress-text');
  const dlBtn = document.getElementById('btn-cz-dl');
  const cancelBtn = document.getElementById('btn-cz-dl-cancel');
  let s;
  try {
    const resp = await fetch('/api/limine/iso-download/status');
    s = await resp.json();
  } catch (e) {
    return;
  }
  if (s.running) {
    dlBtn.disabled = true;
    cancelBtn.disabled = false;
    progress.style.display = 'block';
    if (s.total > 0) {
      const pct = Math.min(100, Math.round((s.size / s.total) * 100));
      bar.style.width = pct + '%';
      text.textContent = `${s.filename} — ${formatBytesJS(s.size)} / ${formatBytesJS(s.total)} (${pct}%)`;
    } else {
      bar.style.width = '0%';
      text.textContent = `${s.filename} — ${formatBytesJS(s.size)}`;
    }
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> /iso にダウンロード中...';
    return;
  }
  stopCzDlPolling();
  progress.style.display = 'none';
  cancelBtn.disabled = true;
  if (s.success === true || s.success === false) {
    dlBtn.disabled = false;
    document.getElementById('cz-file-select').disabled = false;
    document.getElementById('btn-cz-files').disabled = false;
    if (s.success) {
      statusEl.className = 'status-msg show success';
      statusEl.textContent = `${s.filename} を /iso に保存しました（${formatBytesJS(s.size)}）`;
      loadBackupStatus();
    } else if (s.cancelled) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = 'ダウンロードをキャンセルしました';
    } else {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `ダウンロード失敗: ${s.log || '不明なエラー'}`;
    }
  }
}

async function downloadClonezillaIso() {
  const fileSel = document.getElementById('cz-file-select');
  const statusEl = document.getElementById('cz-dl-status');
  const dlBtn = document.getElementById('btn-cz-dl');
  const opt = fileSel.options[fileSel.selectedIndex];
  const url = fileSel.value;
  const filename = opt ? opt.dataset.filename : '';
  if (!url || !filename) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = 'ISOファイルを選択してください';
    return;
  }
  dlBtn.disabled = true;
  fileSel.disabled = true;
  document.getElementById('btn-cz-files').disabled = true;
  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> ダウンロードを開始しています...';
  try {
    const resp = await fetch('/api/backup/clonezilla-download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url, filename }),
    });
    const data = await resp.json();
    if (!data.success) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = data.message;
      dlBtn.disabled = false;
      fileSel.disabled = false;
      document.getElementById('btn-cz-files').disabled = false;
      return;
    }
    stopCzDlPolling();
    pollCzDownloadStatus();
    czDlPollTimer = setInterval(pollCzDownloadStatus, 1000);
  } catch (e) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `エラー: ${e.message}`;
    dlBtn.disabled = false;
    fileSel.disabled = false;
    document.getElementById('btn-cz-files').disabled = false;
  }
}

async function cancelClonezillaDownload() {
  if (!confirm('ダウンロードをキャンセルしますか？\n保存中の部分ファイルは削除されます。')) return;
  document.getElementById('btn-cz-dl-cancel').disabled = true;
  try {
    await fetch('/api/limine/iso-download/cancel', { method: 'POST' });
  } catch (e) {}
  pollCzDownloadStatus();
}

function syncCzDownloadStatus() {
  fetch('/api/limine/iso-download/status')
    .then(r => r.json())
    .then(s => {
      if (s.running && !czDlPollTimer) {
        stopCzDlPolling();
        pollCzDownloadStatus();
        czDlPollTimer = setInterval(pollCzDownloadStatus, 1000);
      }
    })
    .catch(() => {});
}

async function loadBackupPage() {
  loadBackupStatus();
  loadBackupPartitions();
  loadClonezillaVersions();
  syncCzDownloadStatus();
}

function setBackupControlsEnabled(enabled) {
  ['backup-dest-select', 'btn-backup-run', 'restore-src-select', 'btn-restore-scan', 'restore-img-select', 'btn-restore-run'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
}

async function loadBackupStatus() {
  const envEl = document.getElementById('backup-env-status');
  try {
    const resp = await fetch('/api/backup/status');
    backupStatusData = await resp.json();
    const d = backupStatusData;

    let html =
      `<div>Clonezilla ISO: ${d.iso_found
        ? `<span class="text-success">検出</span> (${escapeHtml(d.iso_path || '?')})`
        : `<span class="text-danger">見つかりません</span> (/iso/${'clonezilla-live-*.iso'})`}</div>` +
      `<div>保存用パーティション (/iso): ${d.iso_mounted
        ? `<span class="text-success">マウント済み</span> (${escapeHtml(d.iso_source || '?')}${d.iso_fstype ? ', ' + escapeHtml(d.iso_fstype) : ''}${d.iso_size ? ', ' + escapeHtml(d.iso_size) : ''})`
        : '<span class="text-warn">未マウント</span>'}</div>`;
    if (d.secure_boot) {
      html += `<div class="text-warn" style="margin-top:0.3rem;">⚠ Secure Boot が有効です。ISOループバックブートは起動できないため、無効化してください。</div>`;
    }
    if (!d.limine_present) {
      html += `<div class="text-warn" style="margin-top:0.3rem;">⚠ /boot/limine.conf が見つかりません。Limine 環境で実行してください。</div>`;
    } else {
      html += `<div class="muted" style="margin-top:0.3rem;">注: バックアップ/復元時は次回1回のみ AutoBackup/AutoRestore を既定起動にし、処理前後 (ocs_prerun/ocs_postrun) で default_entry を通常 (バックアップ後は linux-cachyos の番号) へ戻し、remember_last_entry は no 固定です。メイン区画開始前の superblock 読み込みには時間がかかることがありますが仕様です。</div>`;
    }
    if (!d.iso_found || !d.iso_mounted) {
      html += `<div class="text-warn" style="margin-top:0.3rem;">${!d.iso_mounted
        ? '/iso に保存用パーティションをマウントしてください。'
        : `${escapeHtml('/iso')} に clonezilla-live-*.iso を配置してください。`}</div>`;
    }
    envEl.innerHTML = html;
    setBackupControlsEnabled(d.iso_found && d.iso_mounted);
  } catch (e) {
    envEl.innerHTML = `<span class="text-danger">状態の取得に失敗しました: ${escapeHtml(e.message)}</span>`;
  }
}

async function loadBackupPartitions() {
  const destSel = document.getElementById('backup-dest-select');
  const srcSel = document.getElementById('restore-src-select');
  try {
    const resp = await fetch('/api/backup/partitions');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const options = data.partitions.map(p => {
      const label = [p.device, p.size, p.fstype || '(fs不明)', p.mountpoint ? `mount=${p.mountpoint}` : null]
        .filter(Boolean).join(' / ');
      return `<option value="${escapeAttr(p.device)}">${escapeHtml(label)}</option>`;
    }).join('');
    destSel.innerHTML = options || '<option value="">パーティションがありません</option>';
    srcSel.innerHTML = options || '<option value="">パーティションがありません</option>';
  } catch (e) {
    destSel.innerHTML = '<option value="">パーティション一覧の取得に失敗しました</option>';
    srcSel.innerHTML = '<option value="">パーティション一覧の取得に失敗しました</option>';
    showBackupStatus(`パーティション一覧の取得エラー: ${e.message}`, 'error');
  }
}

function showBackupStatus(msg, type) {
  const el = document.getElementById('backup-status-msg');
  el.textContent = msg;
  el.className = `status-msg show ${type}`;
  clearTimeout(el._timer);
  el._timer = setTimeout(() => { el.className = 'status-msg'; }, 6000);
}

async function sendToTerminal(cmd, infoMsg) {
  switchTab('terminal');
  if (infoMsg) showStatus(infoMsg, 'info');
  const startTime = Date.now();
  const trySend = () => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      setTimeout(() => {
        ws.send(JSON.stringify({ type: 'input', data: cmd + '\n' }));
      }, 300);
    } else if (Date.now() - startTime < 8000) {
      setTimeout(trySend, 150);
    } else {
      showStatus('ターミナルに接続できませんでした', 'error');
    }
  };
  trySend();
}

async function prepareClonezillaRun(mode, device, image, confirmMsg) {
  if (!confirm(confirmMsg)) return false;
  setBackupControlsEnabled(false);
  showBackupStatus('Limineエントリを準備中... (ISO解析・書き込みのため時間がかかる場合があります)', 'info');
  try {
    const resp = await fetch('/api/backup/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode, device, image }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || `HTTP ${resp.status}`);
    }
    showBackupStatus(`${data.message}\nまもなく再起動します...`, 'info');
    setTimeout(async () => {
      await fetch('/api/system/reboot', { method: 'POST' });
    }, 2000);
    return true;
  } catch (e) {
    showBackupStatus(`準備エラー: ${e.message}`, 'error');
    setBackupControlsEnabled(true);
    return false;
  }
}

async function runBackup() {
  const device = document.getElementById('backup-dest-select').value;
  if (!device) {
    showBackupStatus('保存先パーティションを選択してください', 'error');
    return;
  }
  await prepareClonezillaRun('backup', device, '',
    `バックアップを開始しますか？\n\n保存先パーティション: ${device}\n\n・Limineエントリを作成し、次回起動のみ AutoBackup を自動選択します\n・バックアップ完了後は通常の linux-cachyos から自動で起動します\n・処理完了後に自動で再起動します`);
}

async function loadRestoreImages() {
  const srcSel = document.getElementById('restore-src-select');
  const imgSel = document.getElementById('restore-img-select');
  const device = srcSel.value;
  if (!device) {
    showBackupStatus('パーティションを選択してください', 'error');
    return;
  }
  const scanBtn = document.getElementById('btn-restore-scan');
  scanBtn.disabled = true;
  imgSel.innerHTML = '<option value="">検索中...</option>';
  try {
    const resp = await fetch('/api/backup/images', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    if (data.images.length === 0) {
      imgSel.innerHTML = `<option value="">バックアップイメージが見つかりません (${escapeHtml(data.prefix)}-*)</option>`;
      showBackupStatus(`${device} にバックアップイメージが見つかりませんでした`, 'error');
      return;
    }
    imgSel.innerHTML = data.images.map(img =>
      `<option value="${escapeAttr(img)}">${escapeHtml(img)}</option>`).join('');
    showBackupStatus(`${data.images.length} 件のバックアップイメージが見つかりました`, 'success');
  } catch (e) {
    imgSel.innerHTML = '<option value="">イメージ一覧の取得に失敗しました</option>';
    showBackupStatus(`イメージ一覧の取得エラー: ${e.message}`, 'error');
  } finally {
    scanBtn.disabled = false;
  }
}

async function runRestore() {
  const device = document.getElementById('restore-src-select').value;
  const image = document.getElementById('restore-img-select').value;
  if (!device || !image) {
    showBackupStatus('パーティションとイメージを選択してください', 'error');
    return;
  }
  await prepareClonezillaRun('restore', device, image,
    `復元を開始しますか？\n\n復元元パーティション: ${device}\nバックアップイメージ: ${image}\n\n⚠️ 現在のシステムは選択したバックアップの内容で上書きされます\n⚠️ Limineエントリを作成し、Clonezilla Live が復元を行います\n⚠️ 処理中に電源を切らないでください`);
}

// --- Snapper ---
let snapperConfigs = [];
let recoveryStatusTimer = null;

// cachyos-recovery の導入バッジを更新する (導入ボタンの右に表示する)
function setRecoveryBadge(installed) {
  const badgeEl = document.getElementById('snapper-recovery-badge');
  if (!badgeEl) return;
  badgeEl.innerHTML = installed
    ? '<span class="badge badge-active">導入済み</span>'
    : '';
}

// 導入はターミナルで非同期に実行されるため、完了をポーリングしてバッジに反映する。
async function pollRecoveryInstallStatus() {
  if (recoveryStatusTimer) clearTimeout(recoveryStatusTimer);
  const check = async (remaining) => {
    try {
      const resp = await fetch('/api/snapper/status');
      const data = await resp.json().catch(() => ({}));
      if (data.recovery_installed) {
        setRecoveryBadge(true);
        return;
      }
    } catch (e) {
      // 取得失敗は次のポーリングに期待する
    }
    if (remaining > 0) {
      recoveryStatusTimer = setTimeout(() => check(remaining - 1), 5000);
    }
  };
  await check(24); // 最大2分
}

// cachyos-recovery を導入する。limine-snapper-sync が残っている場合は
// 先に削除してからインストールする (両方のブート連携が競合しないようにするため)。
// pacman の確認プロンプトは --noconfirm でスキップし、削除が失敗/キャンセルされても
// インストールは必ず実行する (&& でつなぐと削除が止まったまま後続が消えるため)。
async function installCachyosRecovery() {
  if (!confirm('cachyos-recovery をインストールしますか？\n\n'
      + 'limine-snapper-sync がインストール済みの場合は、先に sudo pacman -Rns limine-snapper-sync で削除し、\n'
      + 'その後 sudo pacman -S cachyos-recovery でインストールします。\n'
      + 'pacman の確認は自動でスキップします (sudo のパスワード入力は必要な場合があります)。\n'
      + '確実に実行するため、ターミナルは新しいシェルで開き直します。\n'
      + '実行中の処理がある場合は停止します。')) return;

  // ユーザーのシェルは fish の場合があるため、bash 経由で実行する。
  // (fish では if ...; then ...; fi は構文エラーになる)
  const cmd = "bash -c 'if pacman -Qi limine-snapper-sync >/dev/null 2>&1; then "
    + 'sudo pacman -Rns --noconfirm limine-snapper-sync; fi; '
    + "sudo pacman -S --noconfirm cachyos-recovery'";

  // 既存セッションに入力待ちのプロセスが残っているとコマンドが吸われるため、
  // 新しいセッション (シェル) を起動してから送る。
  const oldId = getTerminalSessionId();
  if (ws) {
    ws.onclose = null;
    ws.onerror = null;
    try { ws.close(); } catch (e) {}
    ws = null;
  }
  await killTerminalSession(oldId);
  resetTerminalSessionId();
  pendingTerminalCwd = null;
  switchTab('terminal'); // connectTerminal() が新しいセッションを開始する
  showStatus('limine-snapper-sync の確認と cachyos-recovery のインストールをターミナルで実行します。', 'info');

  const targetWs = ws;
  let sent = false;
  const sendCommand = () => {
    const socket = targetWs;
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      showStatus('ターミナルに接続できませんでした', 'error');
      return;
    }
    // コマンドと Enter は別送信にする (まとめて送ると受け付けないシェルがあるため)。
    socket.send(JSON.stringify({ type: 'input', data: cmd }));
    setTimeout(() => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'input', data: '\r' }));
      }
    }, 200);
  };

  // fish は起動時の端末クエリ待ちでプロンプトが出るまで十数秒かかることがあり、
  // その前に送った入力は捨てられる。出力にプロンプト印が出てから送信する。
  const originalOnMessage = targetWs.onmessage;
  targetWs.onmessage = (event) => {
    if (originalOnMessage) originalOnMessage(event);
    if (sent) return;
    let msg = null;
    try { msg = JSON.parse(event.data); } catch (e) {}
    const data = msg && msg.type === 'output' ? (msg.data || '') : '';
    if (data.includes('\x1b]133;B') || data.includes('❯') || /\$ $/.test(data) || /# $/.test(data)) {
      sent = true;
      targetWs.onmessage = originalOnMessage;
      setTimeout(sendCommand, 200);
    }
  };
  // プロンプトを検出できないシェルでも、一定時間後に実行を試みる。
  setTimeout(() => {
    if (!sent) {
      sent = true;
      targetWs.onmessage = originalOnMessage;
      sendCommand();
    }
  }, 20000);
  // ターミナルでの導入完了を検知してバッジを更新する
  pollRecoveryInstallStatus();
}

async function loadSnapperPage() {
  const sel = document.getElementById('snapper-config-select');
  const statusEl = document.getElementById('snapper-status-msg');
  try {
    const resp = await fetch('/api/snapper/status');
    const data = await resp.json();
    setRecoveryBadge(!!data.recovery_installed);
    if (!data.installed) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = 'snapper がインストールされていません (sudo pacman -S snapper)';
      sel.disabled = true;
      document.getElementById('btn-snapper-create').disabled = true;
      document.getElementById('snapper-list-container').innerHTML = '';
      return;
    }
    document.getElementById('btn-snapper-create').disabled = false;
    statusEl.className = 'status-msg';
    statusEl.textContent = '';
    snapperConfigs = data.configs || [];
    if (!snapperConfigs.length) {
      sel.innerHTML = '<option value="">設定がありません</option>';
      sel.disabled = true;
      document.getElementById('snapper-list-container').innerHTML =
        '<p class="muted">snapper の設定がありません。ターミナルで snapper create-config を実行してください。</p>';
      return;
    }
    const prev = sel.value;
    sel.innerHTML = snapperConfigs.map(c =>
      `<option value="${escapeAttr(c.config)}">${escapeHtml(c.config)}${c.subvolume ? ` (${escapeHtml(c.subvolume)})` : ''}</option>`
    ).join('');
    sel.disabled = false;
    if (prev && snapperConfigs.some(c => c.config === prev)) {
      sel.value = prev;
    }
    loadSnapperSnapshots();
  } catch (e) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `Snapper状態取得エラー: ${e.message}`;
  }
}

async function loadSnapperSnapshots() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  const container = document.getElementById('snapper-list-container');
  const statusEl = document.getElementById('snapper-status-msg');
  container.innerHTML = '<p class="muted"><span class="spinner"></span> スナップショット一覧を取得中...</p>';
  statusEl.className = 'status-msg';
  statusEl.textContent = '';
  try {
    const resp = await fetch(`/api/snapper/snapshots?config=${encodeURIComponent(config)}`);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    // Limineスナップショット起動中のフォールバック表示は警告として残しつつ一覧は表示する
    if (data.warning) {
      statusEl.className = 'status-msg show info';
      statusEl.textContent = data.warning;
    }
    if (!data.snapshots || data.snapshots.length === 0) {
      container.innerHTML = '<p class="muted">スナップショットはありません。ページ上部の「作成」ボタンで作成できます。</p>';
      return;
    }
    // スナップショット起動中は起動中の番号を保持し、復元確認で使う
    window._snapperBoot = !!data.snapshot_boot;
    window._snapperBootId = (data.boot_snapshot ?? null);
    const bootId = window._snapperBootId;
    container.innerHTML = `
      <table class="proc-table">
        <thead>
          <tr><th>#</th><th>日時</th><th>説明</th><th>クリーンアップ</th><th>操作</th><th style="white-space:nowrap;"><button class="btn btn-sm btn-danger" onclick="deleteSnapperBulk()">一括削除</button></th></tr>
        </thead>
        <tbody>
          ${data.snapshots.map(s => {
            const num = Number(s.number) || 0;
            const isBoot = window._snapperBoot && bootId !== null && num === bootId;
            return `
            <tr${isBoot ? ' style="background:rgba(14,116,144,0.12);"' : ''}>
              <td>${s.number}${isBoot ? ' <span class="badge badge-active">起動中</span>' : ''}</td>
              <td>${escapeHtml(s.date || '-')}</td>
              <td>${escapeHtml(s.description || '-')}<span class="muted"> (${escapeHtml(s.type || '')})</span></td>
              <td>${escapeHtml(s.cleanup || '-')}</td>
              <td>
                <div class="btn-group">
                  <button class="btn btn-sm btn-primary" onclick="restoreSnapper(${num})">復元</button>
                  <button class="btn btn-sm btn-danger" onclick="deleteSnapper(${num})">削除</button>
                </div>
              </td>
              <td style="text-align:center;">
                <input type="checkbox" class="snapper-del-check" value="${num}" ${num === 0 ? 'disabled title="現在のシステム (#0) は削除できません"' : ''}>
              </td>
            </tr>`;}).join('')}
        </tbody>
      </table>
      <p class="muted" style="margin-top:0.5rem;font-size:0.78rem;">削除したいスナップショットにチェックを入れて「一括削除」を押してください（#0 は削除できません）。<a href="#" onclick="toggleSnapperChecks(true);return false;">全選択</a> / <a href="#" onclick="toggleSnapperChecks(false);return false;">全解除</a></p>`;
  } catch (e) {
    container.innerHTML = '';
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `一覧取得エラー: ${e.message}`;
  }
}

function toggleSnapperChecks(on) {
  document.querySelectorAll('.snapper-del-check:not(:disabled)').forEach(c => { c.checked = !!on; });
}

async function deleteSnapperBulk() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  const checks = Array.from(document.querySelectorAll('.snapper-del-check:checked')).map(c => Number(c.value) || 0).filter(n => n !== 0);
  if (!checks.length) {
    showStatus('一括削除するスナップショットにチェックを入れてください', 'error');
    return;
  }
  if (!confirm(`チェックした ${checks.length} 件のスナップショットを一括削除しますか？\n\n#${checks.join(', #')}\n\n削除後は元に戻せません。`)) return;
  const statusEl = document.getElementById('snapper-status-msg');
  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> 一括削除中...';
  try {
    const resp = await fetch('/api/snapper/delete-many', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config, numbers: checks }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    statusEl.className = 'status-msg show success';
    statusEl.textContent = data.message;
    showStatus(data.message, 'success');
    loadSnapperSnapshots();
  } catch (e) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `一括削除エラー: ${e.message}`;
  }
}

// --- Snapper サブボリューム一覧モーダル ---
async function openSnapperSubvolModal() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  document.getElementById('snapper-subvol-config-label').textContent = `設定: ${config}`;
  document.getElementById('snapper-subvol-status').className = 'status-msg';
  document.getElementById('snapper-subvol-status').textContent = '';
  document.getElementById('snapper-subvol-body').innerHTML = '<p class="muted"><span class="spinner"></span> 取得中...</p>';
  document.getElementById('snapper-subvol-modal').style.display = 'flex';
  try {
    const resp = await fetch(`/api/snapper/subvolumes?config=${encodeURIComponent(config)}`);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    const body = document.getElementById('snapper-subvol-body');
    const cfgRows = (data.configs || []).map(c =>
      `<tr><td>${escapeHtml(c.config)}</td><td style="font-family:monospace;">${escapeHtml(c.subvolume || '-')}</td></tr>`
    ).join('');
    let btrfsHtml = '';
    if ((data.btrfs_subvolumes || []).length) {
      btrfsHtml = `<pre class="terminal-output" style="max-height:220px;overflow:auto;">${escapeHtml(data.btrfs_subvolumes.join('\n'))}</pre>
        <p class="muted" style="font-size:0.75rem;margin-top:0.3rem;">${data.btrfs_count} 件 (対象: ${escapeHtml(data.list_target || '')})</p>`;
    } else {
      btrfsHtml = `<p class="muted">${escapeHtml(data.btrfs_error || 'btrfs サブボリューム情報を取得できませんでした。')}</p>`;
    }
    body.innerHTML = `
      <h4 style="margin:0 0 0.4rem;">設定されているサブボリューム</h4>
      <table class="proc-table"><thead><tr><th>設定</th><th>サブボリューム</th></tr></thead><tbody>${cfgRows || '<tr><td colspan="2" class="muted">設定がありません</td></tr>'}</tbody></table>
      <h4 style="margin:1rem 0 0.4rem;">btrfs サブボリューム一覧 <span class="muted" style="font-weight:400;">(${escapeHtml(data.subvolume || '')})</span></h4>
      ${btrfsHtml}`;
  } catch (e) {
    document.getElementById('snapper-subvol-body').innerHTML = '';
    const st = document.getElementById('snapper-subvol-status');
    st.className = 'status-msg show error';
    st.textContent = `取得エラー: ${e.message}`;
  }
}

function closeSnapperSubvolModal() {
  document.getElementById('snapper-subvol-modal').style.display = 'none';
}

// --- Snapper 保持数 (number/timeline) モーダル ---
const SNAPPER_LIMIT_DEFS = [
  { key: 'NUMBER_CLEANUP', label: 'number クリーンアップ', type: 'yesno', desc: '古い number スナップショットを自動削除する' },
  { key: 'NUMBER_MIN_AGE', label: 'NUMBER_MIN_AGE (秒)', type: 'number', desc: 'この秒数より新しいスナップショットは削除対象外' },
  { key: 'NUMBER_LIMIT', label: 'NUMBER_LIMIT', type: 'number', desc: 'number スナップショットの保持数' },
  { key: 'NUMBER_LIMIT_IMPORTANT', label: 'NUMBER_LIMIT_IMPORTANT', type: 'number', desc: 'important な number スナップショットの保持数' },
  { key: 'TIMELINE_CREATE', label: 'timeline 作成', type: 'yesno', desc: 'timeline スナップショットを自動作成する' },
  { key: 'TIMELINE_CLEANUP', label: 'timeline クリーンアップ', type: 'yesno', desc: '古い timeline スナップショットを自動削除する' },
  { key: 'TIMELINE_MIN_AGE', label: 'TIMELINE_MIN_AGE (秒)', type: 'number', desc: 'この秒数より新しいスナップショットは削除対象外' },
  { key: 'TIMELINE_LIMIT_HOURLY', label: 'TIMELINE_LIMIT_HOURLY', type: 'number', desc: '時間単位の保持数' },
  { key: 'TIMELINE_LIMIT_DAILY', label: 'TIMELINE_LIMIT_DAILY', type: 'number', desc: '日単位の保持数' },
  { key: 'TIMELINE_LIMIT_WEEKLY', label: 'TIMELINE_LIMIT_WEEKLY', type: 'number', desc: '週単位の保持数' },
  { key: 'TIMELINE_LIMIT_MONTHLY', label: 'TIMELINE_LIMIT_MONTHLY', type: 'number', desc: '月単位の保持数' },
  { key: 'TIMELINE_LIMIT_YEARLY', label: 'TIMELINE_LIMIT_YEARLY', type: 'number', desc: '年単位の保持数' },
  { key: 'EMPTY_PRE_POST_CLEANUP', label: 'empty pre-post クリーンアップ', type: 'yesno', desc: '空の pre/post ペアを自動削除する' },
  { key: 'EMPTY_PRE_POST_MIN_AGE', label: 'EMPTY_PRE_POST_MIN_AGE (秒)', type: 'number', desc: '空ペア削除の最低経過秒数' },
];

async function openSnapperLimitsModal() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  document.getElementById('snapper-limits-config-label').textContent = `設定: ${config}`;
  document.getElementById('snapper-limits-status').className = 'status-msg';
  document.getElementById('snapper-limits-status').textContent = '';
  document.getElementById('snapper-limits-body').innerHTML = '<p class="muted"><span class="spinner"></span> 読み込み中...</p>';
  document.getElementById('snapper-limits-modal').style.display = 'flex';
  try {
    const resp = await fetch(`/api/snapper/config/detail?config=${encodeURIComponent(config)}`);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    const vals = data.values || {};
    document.getElementById('snapper-limits-body').innerHTML = SNAPPER_LIMIT_DEFS.map(d => {
      const cur = vals[d.key] ?? '';
      let input;
      if (d.type === 'yesno') {
        input = `<select data-key="${d.key}" style="width:120px;padding:0.4rem;background:var(--bg-base);border:1px solid var(--border);border-radius:var(--radius-sm);color:var(--text-primary);">
          <option value="yes" ${cur === 'yes' ? 'selected' : ''}>yes</option>
          <option value="no" ${cur === 'no' ? 'selected' : ''}>no</option>
        </select>`;
      } else {
        input = `<input type="number" min="0" data-key="${d.key}" value="${escapeAttr(String(cur))}" style="width:120px;padding:0.4rem;background:var(--bg-base);border:1px solid var(--border);border-radius:var(--radius-sm);color:var(--text-primary);">`;
      }
      return `<div style="display:flex;gap:0.6rem;align-items:center;justify-content:space-between;padding:0.35rem 0;border-bottom:1px solid var(--border);">
        <div><div style="font-weight:600;font-size:0.82rem;">${d.label} <span class="muted" style="font-weight:400;font-family:monospace;">${d.key}</span></div>
        <div class="muted" style="font-size:0.72rem;">${d.desc}${cur !== '' ? ` (現在: ${escapeHtml(String(cur))})` : ''}</div></div>
        ${input}</div>`;
    }).join('');
  } catch (e) {
    document.getElementById('snapper-limits-body').innerHTML = '';
    const st = document.getElementById('snapper-limits-status');
    st.className = 'status-msg show error';
    st.textContent = `取得エラー: ${e.message}`;
  }
}

function closeSnapperLimitsModal() {
  document.getElementById('snapper-limits-modal').style.display = 'none';
}

async function submitSnapperLimits() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  const inputs = Array.from(document.querySelectorAll('#snapper-limits-body [data-key]'));
  if (!inputs.length) return;
  const values = {};
  inputs.forEach(el => { values[el.getAttribute('data-key')] = el.value.trim(); });
  const statusEl = document.getElementById('snapper-limits-status');
  const btn = document.getElementById('btn-snapper-limits-submit');
  btn.disabled = true;
  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> 保存中...';
  try {
    const resp = await fetch('/api/snapper/config/set', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config, values }),
    });
    const data = await resp.json().catch(() => ({}));
    btn.disabled = false;
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    statusEl.className = 'status-msg show success';
    statusEl.textContent = data.message;
    showStatus(data.message, 'success');
    setTimeout(closeSnapperLimitsModal, 1200);
  } catch (e) {
    btn.disabled = false;
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `保存エラー: ${e.message}`;
  }
}

function openSnapperCreateModal() {
  const sel = document.getElementById('snapper-config-select');
  document.getElementById('snapper-create-config-label').textContent =
    `設定: ${(sel && sel.value) || 'root'}`;
  document.getElementById('snapper-create-desc').value = '';
  document.getElementById('snapper-create-cleanup').value = '';
  document.getElementById('snapper-create-status').className = 'status-msg';
  document.getElementById('snapper-create-modal').style.display = 'flex';
  setTimeout(() => document.getElementById('snapper-create-desc').focus(), 100);
}

function closeSnapperCreateModal() {
  document.getElementById('snapper-create-modal').style.display = 'none';
}

async function submitSnapperCreate() {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  const description = document.getElementById('snapper-create-desc').value.trim();
  const cleanup = document.getElementById('snapper-create-cleanup').value;
  const statusEl = document.getElementById('snapper-create-status');
  const submitBtn = document.getElementById('btn-snapper-create-submit');

  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> 作成中...';
  submitBtn.disabled = true;
  try {
    const resp = await fetch('/api/snapper/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config, description, cleanup }),
    });
    const data = await resp.json().catch(() => ({}));
    submitBtn.disabled = false;
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    statusEl.className = 'status-msg show success';
    statusEl.textContent = data.message;
    showStatus(data.message, 'success');
    setTimeout(() => {
      closeSnapperCreateModal();
      loadSnapperSnapshots();
    }, 1000);
  } catch (e) {
    submitBtn.disabled = false;
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `エラー: ${e.message}`;
  }
}

async function deleteSnapper(number) {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  if (!confirm(`スナップショット #${number} を削除しますか？\n\n削除後は元に戻せません。`)) return;
  const statusEl = document.getElementById('snapper-status-msg');
  try {
    const resp = await fetch('/api/snapper/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config, number }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    showStatus(data.message, 'success');
    loadSnapperSnapshots();
  } catch (e) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `削除エラー: ${e.message}`;
  }
}

async function restoreSnapper(number) {
  const sel = document.getElementById('snapper-config-select');
  const config = (sel && sel.value) || 'root';
  let msg = `スナップショット #${number} に復元しますか？\n\n現在のシステム状態は上書きされます。\n復元後は再起動が必要です。`;
  if (window._snapperBoot) {
    const bootNote = (window._snapperBootId !== null && window._snapperBootId !== undefined)
      ? `現在は #${window._snapperBootId} で起動中です。\n` : '';
    msg = `スナップショット起動中です。\n${bootNote}#${number} の内容でシステムを復元しますか？\n\n現行システムはバックアップとして残し、対応カーネルも復元します。\n復元後は必ず再起動してください（自動では再起動しません）。`;
  }
  if (!confirm(msg)) return;
  const statusEl = document.getElementById('snapper-status-msg');
  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> 復元中...';
  try {
    const resp = await fetch('/api/snapper/restore', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config, number }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.success) {
      throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
    }
    statusEl.className = 'status-msg show success';
    statusEl.textContent = data.message;
    showStatus(data.message, 'success');
  } catch (e) {
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `復元エラー: ${e.message}`;
  }
}

// --- Apps ---
const APPS_INSTALL_DEFS = [
  { key: 'japanese', label: '日本語入力', desc: 'fcitx5 + Mozc を導入し日本語入力を設定 (cachyos-mozcjp.sh と同じ内容)' },
  { key: 'chrome', label: 'Google Chrome', desc: 'paru を導入し google-chrome をインストール' },
  { key: 'edge', label: 'Microsoft Edge', desc: 'paru を導入し microsoft-edge-stable-bin をインストール' },
  { key: 'thunderbird', label: 'Thunderbird', desc: 'thunderbird + 日本語 language pack' },
  { key: 'libreoffice', label: 'LibreOffice', desc: 'libreoffice-fresh-ja (日本語版)' },
  { key: 'vlc', label: 'VLC', desc: 'vlc メディアプレイヤー' },
  { key: 'ssh', label: 'SSH', desc: 'sshd を有効化・起動し ufw で ssh を許可' },
  { key: 'spice_vdagent', label: 'spice-vdagent', desc: 'VMゲスト用エージェント (VNC/SPICEのクリップボード同期・解像度追従)' },
  { key: 'rdp', label: 'リモートデスクトップ', desc: 'krdp (KDE リモートデスクトップ)' },
];

async function loadAppsPage() {
  await loadAppsStatus();
  await loadAppsShortcuts();
  await loadKdeBingWallpaper();
  await loadKdeDesktopAnimation();
  await loadKdeAutologin();
  await loadKdeScreenLock();
  await loadKdePowerSaving();
  await loadKdeDesktopSession();
  await loadKdePsdBpftune();
  await loadVentoyUI();
  await loadSpeedtestStatus();
  await loadLidSwitch();
  await loadDblock();
  await loadSimdjsonDowngrade();
  await loadSecuritySettings();
}

// --- AIブラウザページ (OpenCode Desktop / DeepAI Code / デスクトップ環境) ---
async function loadAiBrowserPage() {
  await loadOpenCodeDesktopMinimize();
  await loadDeepAICode();
  await loadAiBrowserStatus();
}

// --- Webアプリ: Ookla Speedtest CLI ---
async function loadSpeedtestStatus() {
  const badgeEl = document.getElementById('speedtest-badge');
  const detailEl = document.getElementById('speedtest-detail');
  const runBtn = document.getElementById('btn-speedtest-run');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/speedtest/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    badgeEl.innerHTML = data.installed
      ? '<span class="badge badge-active">導入済み</span>'
      : '<span class="badge badge-other">未導入</span>';
    if (detailEl) {
      detailEl.textContent = data.installed
        ? `Ookla Speedtest CLI ${data.version || ''} (${data.path || ''})`
        : '「インストール」を押すと Ookla 公式 CLI を導入します。';
    }
    if (runBtn) runBtn.disabled = !data.installed;
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (detailEl) detailEl.textContent = `状態取得エラー: ${e.message}`;
    if (runBtn) runBtn.disabled = true;
  }
}

async function installSpeedtest() {
  const statusEl = document.getElementById('speedtest-status');
  const btn = document.getElementById('btn-speedtest-install');
  if (!confirm('Ookla Speedtest CLI をインストールしますか？\n\n'
      + '公式サイトから Linux バイナリをダウンロードし、/usr/local/bin/speedtest に配置します。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> インストール中...';
  }
  try {
    const resp = await fetch('/api/speedtest/install', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || '';
    }
    showStatus(data.message || 'インストールが完了しました', data.success ? 'success' : 'error');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
    await loadSpeedtestStatus();
  }
}

async function runSpeedtest() {
  const statusEl = document.getElementById('speedtest-status');
  const resultEl = document.getElementById('speedtest-result');
  const btn = document.getElementById('btn-speedtest-run');
  if (btn) btn.disabled = true;
  if (resultEl) resultEl.style.display = 'none';
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 日本のサーバーを検索し、計測中... (最大 1 分程度)';
  }
  try {
    const resp = await fetch('/api/speedtest/run', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    const setText = (id, text) => {
      const el = document.getElementById(id);
      if (el) el.textContent = text;
    };
    setText('speedtest-download', `${data.download_mbps} Mbps`);
    setText('speedtest-upload', `${data.upload_mbps} Mbps`);
    setText('speedtest-ping', `${data.ping_ms} ms`);
    setText('speedtest-jitter', `${data.jitter_ms} ms`);
    setText('speedtest-loss', `${data.packet_loss ?? 0} %`);
    setText('speedtest-server',
      [data.server?.name, data.server?.location].filter(Boolean).join(' / ') || '--');
    const urlEl = document.getElementById('speedtest-url');
    if (urlEl) {
      if (data.result_url) {
        const a = document.createElement('a');
        a.href = data.result_url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = 'Speedtest 結果を見る';
        urlEl.replaceChildren(a);
      } else {
        urlEl.textContent = '--';
      }
    }
    if (resultEl) resultEl.style.display = 'grid';
    if (statusEl) {
      statusEl.className = 'status-msg show success';
      statusEl.textContent = '計測が完了しました。';
    }
    showStatus('スピードテストが完了しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `計測エラー: ${e.message}`;
    }
    showStatus(`スピードテストに失敗しました: ${e.message}`, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- Webアプリ: Ventoy-UI ---
async function loadVentoyUI() {
  const badgeEl = document.getElementById('ventoy-ui-badge');
  const detailEl = document.getElementById('ventoy-ui-detail');
  const statusEl = document.getElementById('ventoy-ui-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
  try {
    const resp = await fetch('/api/ventoyui/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderVentoyUI(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderVentoyUI(data) {
  const badgeEl = document.getElementById('ventoy-ui-badge');
  const detailEl = document.getElementById('ventoy-ui-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.installed
    ? '<span class="badge badge-active">導入済み</span>'
    : '<span class="badge badge-other">未導入</span>';
  if (detailEl) {
    const parts = [];
    if (data.active) parts.push(`サービス: ${data.active}`);
    if (data.url) parts.push(data.url);
    else if (data.installed) parts.push('URLを取得できませんでした');
    detailEl.textContent = parts.join(' / ');
  }
}

async function installVentoyUI() {
  const statusEl = document.getElementById('ventoy-ui-status');
  const btn = document.getElementById('btn-ventoy-ui-install');
  if (!confirm('Ventoy-UIをインストールしますか？\n\n同梱ソースを ~/workspace/ventoyui/ventoyui-main に配置し、systemd サービス (ventoy-ui) として登録・起動します。\nアプリ自体は別タブで開きます。\n数分かかる場合があります。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> インストール中...';
  }
  try {
    const resp = await fetch('/api/ventoyui/install', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (btn) btn.disabled = false;
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || '';
    }
    showStatus(data.message || 'インストールが完了しました', data.success ? 'success' : 'error');
    loadVentoyUI();
  } catch (e) {
    if (btn) btn.disabled = false;
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  }
}

async function openVentoyUI() {
  const statusEl = document.getElementById('ventoy-ui-status');
  try {
    const resp = await fetch('/api/ventoyui/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderVentoyUI(data);
    if (data.installed && data.url) {
      window.open(data.url, '_blank');
      return;
    }
    if (data.installed) {
      if (statusEl) {
        statusEl.className = 'status-msg show info';
        statusEl.textContent = 'Ventoy-UIはインストール済みですが、URLを取得できませんでした。';
      }
      showStatus('Ventoy-UIはインストール済みです。URLを取得できませんでした。', 'info');
      return;
    }
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = 'Ventoy-UIはまだインストールされていません。「インストール」を押してください。';
    }
    showStatus('Ventoy-UIはまだインストールされていません', 'error');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  }
}

// --- Webアプリ: OpenCode Desktop ---
// pacman で導入し、Tailscale Serve の HTTPS:3379 でテールネット内のみ公開する。
// 既存の Serve 設定を壊さないよう reset は使わず、Funnel / HTTP 公開 / バインド先変更も行わない。
// serve 設定の変更は root または tailscale operator しかできないため sudo で実行する
// (非 operator ユーザーだと "Access denied: serve config denied" になる)。
async function installOpenCodeDesktop() {
  // どのユーザーでサービスを起動するかはバックエンドの get_primary_user() に合わせる。
  // 以前はシェル側で UID 1000 を探し、見つからないと id -un (root の場合あり) に
  // フォールバックしていたため、root が 49374 を占有して「開く」が失敗していた。
  let principal;
  try {
    const resp = await fetch('/api/opencode-desktop/user');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'プライマリユーザーを取得できませんでした');
    principal = data;
  } catch (e) {
    showOpenCodeError(`プライマリユーザーの取得に失敗しました: ${e.message}`);
    return;
  }
  // sh -c '...' の引用を壊さないよう、ユーザー名とホームは安全な文字だけ許可する。
  if (!/^[A-Za-z0-9._-]+$/.test(principal.username)
      || !/^\/[A-Za-z0-9._\/-]+$/.test(principal.home)
      || (principal.runtime_dir && !/^\/run\/user\/[0-9]+$/.test(principal.runtime_dir))
      || !Number.isInteger(principal.uid) || principal.uid < 1000) {
    showOpenCodeError(`プライマリユーザーの情報が想定外です: ${principal.username} ${principal.home}`);
    return;
  }

  if (!confirm('OpenCode Desktopをインストールしますか？\n\n'
      + 'pacman で opencode / opencode-desktop を導入し、ログイン時の自動起動を設定します。\n'
      + `既存のサービスを停止し、必ずログインユーザー (${principal.username}) で起動し直します。\n`
      + 'その後、Tailscale Serve で HTTPS の 3379 番をローカルの 49374 へプロキシします。\n'
      + '公開先はテールネットのみで、LAN や HTTP には公開しません。既存の Serve 設定は変更しません。\n'
      + '処理はターミナルで実行されます。')) return;

  // ログイン時の自動起動 (KDE が読み込む XDG autostart)。
  const autostartCmd = "printf '%s\\n' '[Desktop Entry]' 'Type=Application' 'Name=OpenCode' "
    + "'Comment=Open source AI coding agent' 'Exec=opencode-desktop %U' 'Terminal=false' "
    + "'Icon=ai.opencode.desktop' 'StartupWMClass=ai.opencode.desktop' 'Categories=Development;' "
    + "'X-KDE-Autostart=true' 'X-GNOME-Autostart-enabled=true' "
    + '> "$HOME/.config/autostart/opencode-desktop.desktop"';
  // PATH の先頭に古い CLI (service 無し) が残っていても動くように pacman 版を優先する。
  // bash 固有の代入・コマンド置換を sh -c 内に閉じ込み、fish 等にも貼り付けられるようにする。
  // 49374 が同じユーザーのサービスに使われていたらそのまま使う。ここで service stop すると
  // cachy-UI 自身の opencode サービスまで止まり、後続の Serve 設定まで到達しない。
  // 別ユーザーのプロセス (例: root の opencode) が握っている場合は、ユーザーの
  // サービスを別ポート 49376 で起動し、Serve の転送先もそちらにする
  // (占有を無視して既存扱いするとペアリング発行などが別人サービスに繋がり失敗するため)。
  // Serve 設定は PORT 変数を使うため sh -c 内でまとめて行う。成否に縛られないよう `;` で接続する。
  const asUser = (cmd) => `sudo -u "${principal.username}" `
    + `env HOME="${principal.home}" `
    + (principal.runtime_dir ? `XDG_RUNTIME_DIR="${principal.runtime_dir}" ` : '')
    + cmd;
  const serviceCmd = "sh -c '"
    + 'B=/usr/bin/opencode; [ -x "$B" ] || B=opencode; PORT=49374; '
    + 'OWN=$(sudo ss -ltnp "sport = :49374" 2>/dev/null | grep -o "pid=[0-9]*" | head -1 | cut -d= -f2 | xargs -r ps -o user= -p 2>/dev/null | tr -d " "); '
    + `if [ "$OWN" = "${principal.username}" ]; then `
    + '  echo "ポート 49374 は既に待ち受け中です。既存のサービスを利用します。"; '
    + 'elif [ -n "$OWN" ]; then '
    // 既に別ポート設定がある (再インストール時) ならそれを優先し、ポートをぶらさない。
    + '  CUR=$(' + asUser('"$B" service get port < /dev/null 2>/dev/null') + ' | grep -o "[0-9][0-9]*" | head -1); '
    + '  if [ -n "$CUR" ]; then PORT=$CUR; else PORT=49376; ' + asUser('"$B" service set port $PORT < /dev/null; ') + 'fi; '
    + '  echo "ポート 49374 は別ユーザー ($OWN) のプロセスが使用中のため、ポート $PORT で起動します。"; '
    // </dev/null を付けないと service status が端末の標準入力を読み、後続コマンドを消費する。
    + asUser('"$B" service start < /dev/null; ')
    + 'else '
    + asUser('"$B" service start < /dev/null; ')
    + 'fi; '
    + asUser('"$B" service status < /dev/null || true')
    + '; sudo tailscale serve --bg --https=3379 http://127.0.0.1:$PORT; '
    + 'sudo tailscale serve status'
    + "'";
  // 1行で送る。複数行にすると fish では実行中コマンドが端末入力を読み込み、後続行が
  // シェルに届かず未設定になる (実機で再現)。
  const installCmd = [
    "bash -c 'sudo pacman -Sy --noconfirm && I=$(if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ] && grep -q -e --ignore-args /usr/local/lib/cachyui/simdjson-node-guard.sh; then /usr/local/lib/cachyui/simdjson-node-guard.sh --ignore-args; fi || true) && sudo pacman -Su --noconfirm $I'",
    'sudo pacman -S --noconfirm --needed opencode opencode-desktop',
    'mkdir -p "$HOME/.config/autostart"',
    autostartCmd,
    serviceCmd,
  ].join(' && ')
    + '\n';

  await sendToTerminal(
    installCmd,
    'OpenCode Desktop のインストールをターミナルで実行します。完了まで待ってください。'
  );
}

// --- Webアプリ: ヘッドレスブラウザ (Playwright + Chromium) のインストール ---
async function installOpenCodeHeadlessBrowser() {
  if (!confirm('ヘッドレスブラウザをインストールしますか？\n\n'
      + '/tmp/opencode/venv に Playwright と Chromium を導入し、user_agent / locale=ja-JP の設定スクリプトを配置します。\n'
      + '処理はターミナルで実行されます。')) return;

  // 設定スクリプトはバックエンドに配置させ、実行ユーザーの所有物として置く。
  try {
    const resp = await fetch('/api/opencode-desktop/headless-script', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || '設定スクリプトの配置に失敗しました');
  } catch (e) {
    showOpenCodeError(`設定スクリプトの配置に失敗しました: ${e.message}`);
    return;
  }

  const installCmd = [
    'mkdir -p /tmp/opencode',
    'python3 -m venv /tmp/opencode/venv',
    '/tmp/opencode/venv/bin/pip install --quiet playwright',
    '/tmp/opencode/venv/bin/playwright install chromium',
  ].join(' && ') + '\n';

  await sendToTerminal(
    installCmd,
    'ヘッドレスブラウザのインストールをターミナルで実行します。完了まで待ってください。'
  );
}

// --- Webアプリ: OpenCode Desktop を最小化で起動する ---
async function loadOpenCodeDesktopMinimize() {
  const checkbox = document.getElementById('opencode-desktop-minimize-start');
  const detailEl = document.getElementById('opencode-desktop-minimize-detail');
  if (!checkbox) return;
  try {
    const resp = await fetch('/api/opencode-desktop/minimize-start');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    checkbox.checked = !!data.enabled;
    if (detailEl) detailEl.textContent = data.detail || '';
  } catch (e) {
    checkbox.disabled = true;
    if (detailEl) detailEl.textContent = `状態取得エラー: ${e.message}`;
  }
}

async function toggleOpenCodeDesktopMinimize(checkbox) {
  const detailEl = document.getElementById('opencode-desktop-minimize-detail');
  const requested = checkbox.checked;
  checkbox.disabled = true;
  try {
    const resp = await fetch('/api/opencode-desktop/minimize-start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: requested }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || '設定に失敗しました');
    checkbox.checked = !!data.enabled;
    if (detailEl) detailEl.textContent = data.detail || '';
    const el = document.getElementById('opencode-desktop-info');
    if (el) {
      el.className = 'status-msg show success';
      el.textContent = data.message || '';
    }
  } catch (e) {
    checkbox.checked = !requested;
    showOpenCodeError(`最小化で起動の設定に失敗しました: ${e.message}`);
  } finally {
    checkbox.disabled = false;
  }
}

// --- Webアプリ: OpenCode Desktop を開く / サービスを再起動 ---
async function openOpenCodeDesktop() {
  try {
    const resp = await fetch('/api/opencode-desktop/url');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'URLを取得できませんでした');
    window.open(data.url, '_blank');
  } catch (e) {
    showOpenCodeError(`URLの取得に失敗しました: ${e.message}`);
  }
}

async function restartOpenCodeDesktop() {
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg show info';
    el.textContent = 'OpenCodeサービスを再起動しています...';
  }
  try {
    const resp = await fetch('/api/opencode-desktop/restart', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || '再起動に失敗しました');
    if (el) {
      el.className = 'status-msg show success';
      el.textContent = data.message || 'OpenCodeサービスを再起動しました。';
    }
  } catch (e) {
    showOpenCodeError(`OpenCodeサービスの再起動に失敗しました: ${e.message}`);
  }
}

// --- Webアプリ: SelfRDP同時表示 (OpenCode とこのPCの画面の分割表示) ---
// 右ペインの画面は既存の SelfRDP (KRDP/RDP) を使うため Wayland セッションでも利用できる。
// SelfRDP が未導入の場合は導入を促さず、「リモート操作」タブへの案内を出す。
async function setupOpenCodeSelfRdpScreen() {
  const el = document.getElementById('opencode-desktop-info');
  const gotoRemoteTabButton = '<button type="button" class="btn btn-sm btn-secondary" '
    + 'onclick="switchTab(\'remotedesktop\')">リモート操作タブへ移動</button>';
  if (el) {
    el.className = 'status-msg show info';
    el.textContent = 'SelfRDPの状態を確認しています...';
  }
  try {
    const resp = await fetch('/api/remotedesktop/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.installed) {
      if (el) {
        el.className = 'status-msg show error';
        el.innerHTML = escapeHtml('SelfRDP同時表示には、先に「リモート操作」タブでSelfRDPを導入してください。')
          + '<br>' + gotoRemoteTabButton;
      }
      return;
    }
    if (!data.active) {
      if (el) {
        el.className = 'status-msg show error';
        el.innerHTML = escapeHtml('SelfRDPのサービスが稼働していません。「リモート操作」タブで状態を確認してください。')
          + '<br>' + gotoRemoteTabButton;
      }
      return;
    }
    const url = location.origin + '/static/selfrdp-screen.html';
    if (el) {
      el.className = 'status-msg show success';
      el.innerHTML = escapeHtml('SelfRDP同時表示の準備ができました。')
        + '<br><a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">SelfRDP同時表示ページを開く</a>'
        + ' <code style="user-select:all;">' + escapeHtml(url) + '</code>';
    }
    window.open(url, '_blank');
  } catch (e) {
    showOpenCodeError(`SelfRDPの状態確認に失敗しました: ${e.message}`);
  }
}

// --- Webアプリ: noVNC同時表示 (OpenCode とこのPCの画面の分割表示) ---
// 画面は TigerVNC の w0vncserver (Wayland では Portal+PipeWire 経由、
// wlroots 系では直接) が配信し、noVNC は cachy-UI と同一オリジンで中継する。
// 初回は tigervnc の導入とユーザーサービス起動をバックエンドが行う。
// 初回接続時はこのPCの画面に Portal の共有許可ダイアログが表示されるため、
// 実機または SelfRDP で許可してもらう (許可は記憶され次回以降は不要)。
async function setupOpenCodeNovncScreen() {
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg show info';
    el.textContent = 'noVNCの準備をしています（初回は tigervnc の導入を行います）...';
  }
  try {
    const resp = await fetch('/api/opencode-desktop/novnc-setup', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'noVNCの準備に失敗しました');
    const url = location.origin + '/static/novnc-screen.html';
    if (el) {
      el.className = 'status-msg show success';
      el.innerHTML = escapeHtml(data.message || 'noVNC同時表示の準備ができました。')
        + '<br><a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">noVNC同時表示ページを開く</a>'
        + ' <code style="user-select:all;">' + escapeHtml(url) + '</code>';
    }
    window.open(url, '_blank');
  } catch (e) {
    showOpenCodeError(`noVNCの準備に失敗しました: ${e.message}`);
  }
}

// --- Webアプリ: OpenCode Desktop のペアリングリンク / パスワード表示 ---
// 表示中の値のうち、「コピー」ボタンを出したものだけを保持する (秘密情報は残さない)。
let opencodeInfoCopyValue = null;

function showOpenCodeInfo(label, value, note, copyable = false) {
  const el = document.getElementById('opencode-desktop-info');
  if (!el) return;
  opencodeInfoCopyValue = copyable ? value : null;
  el.className = 'status-msg show info';
  // ワンタイムリンクはクリックで消費されないよう <a> にせず文字として表示する。
  const valueHtml = copyable
    ? '<div style="display:flex;align-items:center;gap:0.5rem;flex-wrap:wrap;">'
      + `<code style="user-select:all;">${escapeHtml(value)}</code>`
      + '<button type="button" class="btn btn-sm btn-secondary" id="btn-opencode-info-copy" '
      + 'onclick="copyOpenCodeInfo()">コピー</button>'
      + '</div>'
    : `<code style="user-select:all;">${escapeHtml(value)}</code>`;
  el.innerHTML = `<strong>${escapeHtml(label)}</strong><br>`
    + valueHtml
    + (note ? `<br><span class="muted">${escapeHtml(note)}</span>` : '');
}

async function copyOpenCodeInfo() {
  const value = opencodeInfoCopyValue;
  if (!value) return;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
    } else {
      // HTTP ページや古いブラウザ向けのフォールバック。
      const ta = document.createElement('textarea');
      ta.value = value;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      if (!ok) throw new Error('クリップボードへのコピーが拒否されました');
    }
    const btn = document.getElementById('btn-opencode-info-copy');
    if (btn) {
      btn.textContent = 'コピーしました';
      setTimeout(() => { btn.textContent = 'コピー'; }, 1500);
    }
  } catch (e) {
    const btn = document.getElementById('btn-opencode-info-copy');
    if (btn) btn.textContent = `コピー失敗: ${e.message}`;
  }
}

function hideOpenCodeInfo() {
  opencodeInfoCopyValue = null;
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg';
    el.textContent = '';
  }
}

function showOpenCodeError(msg) {
  opencodeInfoCopyValue = null;
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg show error';
    el.textContent = msg;
  }
}

async function showOpenCodePairLink() {
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg show info';
    el.textContent = 'ペアリングリンクを発行しています...';
  }
  try {
    const resp = await fetch('/api/opencode-desktop/pair', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'ペアリングリンクを取得できませんでした');
    // ワンタイムリンクなのでクリックで消費されないよう文字として表示する。
    showOpenCodeInfo('Pairing link (1回限り・5分で失効)', data.link,
                     'このリンクをブラウザで開くとサインインできます。', true);
  } catch (e) {
    showOpenCodeError(`ペアリングリンクの取得に失敗しました: ${e.message}`);
  }
}

async function showOpenCodePassword() {
  const el = document.getElementById('opencode-desktop-info');
  if (el) {
    el.className = 'status-msg show info';
    el.textContent = 'パスワードを確認しています...';
  }
  try {
    const resp = await fetch('/api/opencode-desktop/password');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || 'パスワードを取得できませんでした');
    showOpenCodeInfo('Basic認証パスワード (ユーザー名: opencode)', data.password,
                     '秘密情報です。画面から離れる際は「非表示」を押してください。');
  } catch (e) {
    showOpenCodeError(`パスワードの取得に失敗しました: ${e.message}`);
  }
}

// --- デスクトップアプリ: DeepAI Code ---
// OpenCode Desktop とは異なり Web UI / serve を持たない Electron デスクトップアプリ
// (AUR deepai-code-bin: 公式 AppImage を展開するプロプライエタリパッケージ) のため、
// 導入はターミナルで paru 経由で行い、起動はバックエンドがプライマリユーザーの
// デスクトップセッション環境を引き継いでこのPCの画面で開く。Tailscale Serve 公開はなし。
async function loadDeepAICode() {
  const badgeEl = document.getElementById('deepai-code-badge');
  const detailEl = document.getElementById('deepai-code-detail');
  const openBtn = document.getElementById('btn-deepai-code-open');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/deepai-code/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderDeepAICode(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (detailEl) detailEl.textContent = `状態取得エラー: ${e.message}`;
    if (openBtn) openBtn.disabled = true;
  }
}

function renderDeepAICode(data) {
  const badgeEl = document.getElementById('deepai-code-badge');
  const detailEl = document.getElementById('deepai-code-detail');
  const openBtn = document.getElementById('btn-deepai-code-open');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.installed
    ? '<span class="badge badge-active">導入済み</span>'
    : '<span class="badge badge-other">未導入</span>';
  if (detailEl) {
    if (!data.installed) {
      detailEl.textContent = '「DeepAI Codeをインストール」を押すと、paru で AUR の deepai-code-bin を導入します。';
    } else {
      const parts = [];
      if (data.version) parts.push(`deepai-code-bin ${data.version}`);
      if (data.path) parts.push(data.path);
      if (data.running) parts.push('起動中');
      if (data.desktop_available === false) parts.push('デスクトップセッションがありません (「開く」を押しても起動できません)');
      detailEl.textContent = parts.join(' / ');
    }
  }
  if (openBtn) openBtn.disabled = !data.installed;
}

function showDeepAICodeStatus(msg, type) {
  const statusEl = document.getElementById('deepai-code-status');
  if (!statusEl) return;
  statusEl.className = `status-msg show ${type}`;
  statusEl.textContent = msg;
}

async function installDeepAICode() {
  if (!confirm('DeepAI Codeをインストールしますか？\n\n'
      + 'paru を導入し、AUR の deepai-code-bin をインストールします。\n'
      + '公式サイトから大容量の AppImage をダウンロードするため、時間がかかる場合があります。\n'
      + '処理はターミナルで実行されます。完了したら「AIブラウザ」タブに戻って「開く」を押してください。')) return;
  showDeepAICodeStatus(
    'ターミナルでインストールを開始します。進捗はターミナルで確認できます。完了後「AIブラウザ」タブに戻って「開く」を押してください。',
    'info');
  // fish 等でも動くよう bash -c に閉じ込める (Chrome / Edge 導入と同じ paru 方式)。
  const installCmd = "bash -c 'sudo pacman -S --noconfirm --needed paru "
    + "&& paru -S --noconfirm --needed deepai-code-bin "
    + "&& echo \"DeepAI Code のインストールが完了しました\"'\n";
  await sendToTerminal(
    installCmd,
    'DeepAI Code のインストールをターミナルで実行します。完了まで待ってください。'
  );
}

async function openDeepAICode() {
  const btn = document.getElementById('btn-deepai-code-open');
  if (btn) btn.disabled = true;
  showDeepAICodeStatus('DeepAI Code を起動しています...', 'info');
  try {
    const resp = await fetch('/api/deepai-code/open', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (!data.success) throw new Error(data.message || '起動に失敗しました');
    showDeepAICodeStatus(data.message || 'DeepAI Code を起動しました。', 'success');
    showStatus(data.message || 'DeepAI Code を起動しました', 'success');
  } catch (e) {
    showDeepAICodeStatus(`起動に失敗しました: ${e.message}`, 'error');
    showStatus(`DeepAI Code の起動に失敗しました: ${e.message}`, 'error');
  } finally {
    await loadDeepAICode();
  }
}

// --- 設定: ノートPCで画面を閉じてもスリープしない (systemd-logind) ---
async function loadLidSwitch() {
  const badgeEl = document.getElementById('lid-switch-badge');
  const detailEl = document.getElementById('lid-switch-detail');
  const statusEl = document.getElementById('lid-switch-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
  try {
    const resp = await fetch('/api/system/lid-switch');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderLidSwitch(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderLidSwitch(data) {
  const badgeEl = document.getElementById('lid-switch-badge');
  const detailEl = document.getElementById('lid-switch-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function setLidSwitch(enable) {
  const statusEl = document.getElementById('lid-switch-status');
  const btnEnable = document.getElementById('btn-lid-switch-enable');
  const btnDisable = document.getElementById('btn-lid-switch-disable');
  if (!confirm(enable
    ? '「ノートPCで画面を閉じてもスリープしない」を有効にしますか？\n蓋閉じ時の動作を ignore に設定し systemd-logind を再起動します。'
    : '「ノートPCで画面を閉じてもスリープしない」を無効にしますか？\n蓋を閉じると通常通りスリープするよう戻します。')) return;
  if (btnEnable) btnEnable.disabled = true;
  if (btnDisable) btnDisable.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定を適用中...';
  }
  try {
    const resp = await fetch('/api/system/lid-switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (data.success) {
      if (statusEl) {
        statusEl.className = 'status-msg show success';
        statusEl.textContent = data.message || '設定を適用しました。';
      }
      renderLidSwitch(data);
      showStatus(data.message || '設定を適用しました', 'success');
    } else {
      if (statusEl) {
        statusEl.className = 'status-msg show error';
        statusEl.textContent = data.message || '設定に失敗しました。';
      }
    }
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btnEnable) btnEnable.disabled = false;
    if (btnDisable) btnDisable.disabled = false;
  }
}

// --- 設定: ロックファイルを削除する (CachyOS Hello の Remove db lock と同じ動作) ---
async function loadDblock() {
  const badgeEl = document.getElementById('dblock-badge');
  const detailEl = document.getElementById('dblock-detail');
  const statusEl = document.getElementById('dblock-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
  try {
    const resp = await fetch('/api/system/pacman-dblock');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderDblock(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderDblock(data) {
  const badgeEl = document.getElementById('dblock-badge');
  const detailEl = document.getElementById('dblock-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.exists
    ? '<span class="badge badge-warn">ロックあり</span>'
    : '<span class="badge badge-active">ロックなし</span>';
  if (detailEl) detailEl.textContent = data.exists ? `${data.path || '/var/lib/pacman/db.lck'} が存在します` : 'ロックファイルはありません';
}

async function removeDbLock() {
  const statusEl = document.getElementById('dblock-status');
  const btn = document.getElementById('btn-dblock-run');
  if (!confirm('pacman のロックファイルを削除しますか？\n\nCachyOS Hello の「Remove db lock」と同じく /var/lib/pacman/db.lck を削除します。\nパッケージ操作 (pacman・paru・yay・アップデート) が動いていないことを確認してください。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 削除中...';
  }
  try {
    const resp = await fetch('/api/system/pacman-dblock', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || '';
    }
    showStatus(data.message || '', data.success ? 'success' : 'error');
    renderDblock(data);
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 設定: nodejs が再ビルドされるまで旧 simdjson に戻す ---
async function loadSimdjsonDowngrade() {
  const badgeEl = document.getElementById('simdjson-badge');
  const detailEl = document.getElementById('simdjson-detail');
  const statusEl = document.getElementById('simdjson-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  if (statusEl) { statusEl.className = 'status-msg'; statusEl.textContent = ''; }
  try {
    const resp = await fetch('/api/system/simdjson-downgrade');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderSimdjsonDowngrade(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderSimdjsonDowngrade(data) {
  const badgeEl = document.getElementById('simdjson-badge');
  const detailEl = document.getElementById('simdjson-detail');
  if (!badgeEl) return;
  if (data.node_broken) {
    badgeEl.innerHTML = '<span class="badge badge-warn">要復旧</span>';
  } else if (data.exists) {
    badgeEl.innerHTML = '<span class="badge badge-active">正常</span>';
  } else {
    badgeEl.innerHTML = '<span class="badge badge-warn">キャッシュなし</span>';
  }
  if (detailEl) {
    const parts = [];
    if (data.installed) parts.push(`現在: ${data.installed}`);
    if (data.node_broken && data.needed_soname) parts.push(`不足: ${data.needed_soname}`);
    if (data.node_broken && data.repair_candidate) parts.push(`復旧先: ${data.repair_candidate}`);
    if (!data.node_broken && data.candidate) parts.push(`旧版候補: ${data.candidate}`);
    detailEl.textContent = parts.join(' / ') || '情報なし';
  }
}

async function revertSimdjson() {
  const statusEl = document.getElementById('simdjson-status');
  const btn = document.getElementById('btn-simdjson-run');
  if (!confirm('simdjson を復旧しますか？\n\nnodejs が libsimdjson 不足で起動しなくなった場合に、node が必要とする SONAME を含むキャッシュ版へ合わせ直し、selfcode / easy-lxd サービスを再起動します。\nnode が正常な場合は何も行いません (旧版へ戻すと逆に壊れるため)。\n通常は更新直後に自動ガードが復旧します。IgnorePkg は設定しません。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 復旧確認中...';
  }
  try {
    const resp = await fetch('/api/system/simdjson-downgrade', { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || '';
    }
    showStatus(data.message || '', data.success ? 'success' : 'error');
    renderSimdjsonDowngrade(data);
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 設定: セキュリティ (SSH / KDE Connect) ---
const SECURITY_BUTTON_IDS = [
  'btn-security-ssh-tailnet', 'btn-security-ssh-disable',
  'btn-security-kde-enable', 'btn-security-kde-disable',
];

function securitySetButtonsDisabled(disabled) {
  SECURITY_BUTTON_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  });
}

async function loadSecuritySettings() {
  const tailnetBadge = document.getElementById('security-ssh-tailnet-badge');
  if (!tailnetBadge) return;
  const badges = [
    'security-ssh-tailnet-badge', 'security-ssh-disable-badge', 'security-kdeconnect-badge',
  ];
  const details = [
    'security-ssh-tailnet-detail', 'security-ssh-disable-detail', 'security-kdeconnect-detail',
  ];
  badges.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.innerHTML = '<span class="badge badge-other">確認中...</span>';
  });
  details.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = '';
  });
  try {
    const resp = await fetch('/api/system/security');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderSecuritySettings(data);
  } catch (e) {
    badges.forEach(id => {
      const el = document.getElementById(id);
      if (el) el.innerHTML = '<span class="badge badge-other">不明</span>';
    });
    const statusEl = document.getElementById('security-ssh-tailnet-status');
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderSecuritySettings(data) {
  const ssh = data.ssh || {};
  const kd = data.kdeconnect || {};
  const sshActive = ssh.active === true;
  const fw = ssh.firewall;
  const fwLabels = { anywhere: 'Anywhere', tailnet: 'Tailnet内限定', none: '許可なし' };
  const fwLabel = data.ufw_ok === false ? '確認不可' : (fwLabels[fw] || '不明');
  const sshDetail = `sshd: ${ssh.active ? 'active' : 'inactive'} / 自動起動: ${ssh.enabled ? 'enabled' : 'disabled'} / UFW: ${fwLabel}`;

  const tailnetBadge = document.getElementById('security-ssh-tailnet-badge');
  if (tailnetBadge) {
    if (!sshActive) {
      tailnetBadge.innerHTML = '<span class="badge badge-inactive">SSH無効</span>';
    } else if (fw === 'tailnet') {
      tailnetBadge.innerHTML = '<span class="badge badge-active">Tailnet内限定</span>';
    } else if (fw === 'anywhere') {
      tailnetBadge.innerHTML = '<span class="badge badge-warn">Anywhere許可</span>';
    } else {
      tailnetBadge.innerHTML = '<span class="badge badge-other">許可なし</span>';
    }
  }
  const tailnetDetail = document.getElementById('security-ssh-tailnet-detail');
  if (tailnetDetail) tailnetDetail.textContent = sshDetail;

  const sshDisableBadge = document.getElementById('security-ssh-disable-badge');
  if (sshDisableBadge) {
    sshDisableBadge.innerHTML = sshActive
      ? '<span class="badge badge-active">有効</span>'
      : '<span class="badge badge-other">無効</span>';
  }
  const sshDisableDetail = document.getElementById('security-ssh-disable-detail');
  if (sshDisableDetail) sshDisableDetail.textContent = sshDetail;

  const kdActive = kd.active === true && kd.firewall === true;
  const kdBadge = document.getElementById('security-kdeconnect-badge');
  if (kdBadge) {
    kdBadge.innerHTML = kdActive
      ? '<span class="badge badge-active">有効</span>'
      : '<span class="badge badge-other">無効</span>';
  }
  const kdDetail = document.getElementById('security-kdeconnect-detail');
  if (kdDetail) {
    const unitLabels = { masked: 'マスク済み', generated: '自動起動', enabled: '有効', disabled: '無効' };
    const unitLabel = unitLabels[kd.unit_state] || kd.unit_state || '不明';
    kdDetail.textContent = `サービス: ${kd.active ? 'active' : 'inactive'} / 起動設定: ${unitLabel} / UFW: ${kd.firewall ? '許可' : 'なし'}`;
  }
}

async function runSecurityAction(url, options, statusId, fallback, confirmMessage, busyMessage) {
  if (confirmMessage && !confirm(confirmMessage)) return false;
  const statusEl = document.getElementById(statusId);
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> ' + (busyMessage || '設定を適用中...');
  }
  securitySetButtonsDisabled(true);
  try {
    const resp = await fetch(url, options);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || fallback;
    }
    showStatus(data.message || fallback, data.success ? 'success' : 'error');
    if (data.success) await loadSecuritySettings();
    return !!data.success;
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
    return false;
  } finally {
    securitySetButtonsDisabled(false);
  }
}

async function setSshTailnetOnly() {
  return runSecurityAction(
    '/api/system/security/ssh-tailnet', { method: 'POST' },
    'security-ssh-tailnet-status', 'SSH を Tailnet 内限定に変更しました。',
    'SSH (22) を Tailnet 内限定に変更しますか？\n\nLAN 側からの SSH 新規接続はできなくなります。Tailscale 経由の SSH は引き続き利用できます。',
    'UFW ルールを変更中...'
  );
}

async function disableSsh() {
  return runSecurityAction(
    '/api/system/security/ssh-disable', { method: 'POST' },
    'security-ssh-disable-status', 'SSH を無効化しました。',
    'SSH を完全に無効化しますか？\n\nsshd を停止して自動起動を無効化し、UFW の SSH 許可ルールも削除します。元に戻すには sshd の再有効化と UFW 許可が必要です。',
    'SSH を無効化中...'
  );
}

async function setKdeConnect(enable) {
  return runSecurityAction(
    '/api/system/security/kdeconnect', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable }),
    },
    'security-kdeconnect-status', `KDE Connect を${enable ? '有効' : '無効'}にしました。`,
    enable
      ? 'KDE Connect を有効にしますか？\n\nユーザーセッションのサービスを開始し、UFW で 1714:1764 を許可します。'
      : 'KDE Connect を無効にしますか？\n\nサービスを停止して自動起動をマスクし、UFW の 1714:1764 許可を削除します。',
    `KDE Connect を${enable ? '有効' : '無効'}化中...`
  );
}

// --- 設定: デスクトップ環境 (AIブラウザ操作用の仮想画面) ---
const AI_BROWSER_BUTTON_IDS = [
  'btn-ai-browser-install', 'btn-ai-browser-start', 'btn-ai-browser-stop',
  'btn-ai-browser-disable', 'btn-ai-browser-restart', 'btn-ai-browser-open',
  'btn-ai-browser-password',
];
let aiBrowserLastStatus = null;

function aiBrowserSetButtonsDisabled(disabled) {
  AI_BROWSER_BUTTON_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  });
}

async function loadAiBrowserStatus() {
  const badgeEl = document.getElementById('ai-browser-badge');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  try {
    const resp = await fetch('/api/ai-browser/status');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderAiBrowserStatus(data);
  } catch (e) {
    aiBrowserLastStatus = null;
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    const detailEl = document.getElementById('ai-browser-detail');
    if (detailEl) detailEl.textContent = `状態取得エラー: ${e.message}`;
  }
}

function renderAiBrowserStatus(data) {
  aiBrowserLastStatus = data;
  const badgeEl = document.getElementById('ai-browser-badge');
  const detailEl = document.getElementById('ai-browser-detail');
  const installed = data.installed === true;
  const unitInstalled = data.unit_installed === true;
  const running = data.running === true;
  const unitActive = data.unit_state === 'active';

  if (badgeEl) {
    if (running) {
      badgeEl.innerHTML = '<span class="badge badge-active">稼働中</span>';
    } else if (installed && unitActive) {
      badgeEl.innerHTML = '<span class="badge badge-warn">応答なし</span>';
    } else if (installed) {
      badgeEl.innerHTML = '<span class="badge badge-other">導入済み・停止中</span>';
    } else if (unitInstalled || data.packages_installed) {
      badgeEl.innerHTML = '<span class="badge badge-warn">未完了</span>';
    } else {
      badgeEl.innerHTML = '<span class="badge badge-other">未導入</span>';
    }
  }

  if (detailEl) {
    const parts = [];
    const missing = Object.entries(data.packages || {})
      .filter(([, ok]) => !ok).map(([name]) => name);
    if (missing.length) parts.push(`未導入パッケージ: ${missing.join(', ')}`);
    if (unitInstalled) {
      parts.push(`サービス: ${data.unit_state || '不明'} / 自動起動: ${data.unit_enabled ? '有効' : '無効'} / linger: ${data.linger ? '有効' : '無効'}`);
    } else if (!missing.length) {
      parts.push('サービスはまだ登録されていません。「インストール」で登録して起動します。');
    }
    if (running || unitActive) {
      parts.push(`CDP: ${data.cdp_url || ''} / DISPLAY=${data.display || ':99'} / VNC: 127.0.0.1:${data.vnc_port || 5999}`);
      parts.push(`プロファイル: ${data.profile_dir || ''}`);
    }
    detailEl.textContent = parts.join(' / ');
  }

  const setBtn = (id, disabled) => {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  };
  setBtn('btn-ai-browser-install', running);
  setBtn('btn-ai-browser-start', !unitInstalled || running || unitActive);
  setBtn('btn-ai-browser-stop', !unitActive && !running);
  setBtn('btn-ai-browser-disable', !unitInstalled || (!data.unit_enabled && !running));
  setBtn('btn-ai-browser-restart', !unitInstalled);
  setBtn('btn-ai-browser-open', !running);
  setBtn('btn-ai-browser-password', !unitInstalled);
}

async function runAiBrowserAction(url, statusId, fallback, confirmMessage, busyMessage) {
  if (confirmMessage && !confirm(confirmMessage)) return false;
  const statusEl = document.getElementById(statusId);
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> ' + (busyMessage || '処理中...');
  }
  aiBrowserSetButtonsDisabled(true);
  try {
    const resp = await fetch(url, { method: 'POST' });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || fallback;
    }
    showStatus(data.message || fallback, data.success ? 'success' : 'error');
    if (data.installed !== undefined || data.packages) {
      renderAiBrowserStatus(data);
    } else if (data.success) {
      await loadAiBrowserStatus();
    }
    return !!data.success;
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
    return false;
  } finally {
    aiBrowserSetButtonsDisabled(false);
    if (aiBrowserLastStatus) renderAiBrowserStatus(aiBrowserLastStatus);
  }
}

async function installAiBrowser() {
  return runAiBrowserAction(
    '/api/ai-browser/install',
    'ai-browser-status', 'AIブラウザ用デスクトップ環境をインストールしました。',
    'AIブラウザ操作用の仮想デスクトップ環境をインストールしますか？\n\n'
      + 'pacman で次を導入します (数分かかります):\n'
      + 'xorg-server-xvfb / openbox / chromium / x11vnc / noto-fonts-cjk / fcitx5 / fcitx5-mozc\n\n'
      + 'あわせてランチャーとユーザーサービスを登録し、linger を有効化して起動します。'
      + 'Chromium のプロファイルは ~/.config/chromium-ai に保存されます。',
    'インストール中... (パッケージ導入に数分かかります)'
  );
}

async function startAiBrowser() {
  return runAiBrowserAction(
    '/api/ai-browser/start',
    'ai-browser-status', 'AIブラウザ用デスクトップ環境を起動しました。',
    null,
    '起動中...'
  );
}

async function stopAiBrowser() {
  return runAiBrowserAction(
    '/api/ai-browser/stop',
    'ai-browser-status', 'AIブラウザ用デスクトップ環境を停止しました。',
    'AIブラウザ用デスクトップ環境を停止しますか？\n\n'
      + 'Chromium を終了します (ログイン状態はプロファイルに保持されます)。',
    '停止中...'
  );
}

async function disableAiBrowser() {
  return runAiBrowserAction(
    '/api/ai-browser/disable',
    'ai-browser-status', 'AIブラウザ用デスクトップ環境の自動起動を無効化しました。',
    'AIブラウザ用デスクトップ環境の自動起動を無効化して停止しますか？\n\n'
      + '次回のPC起動時にも自動で上がらなくなります（「停止」と違い、自動起動の設定自体を外します）。'
      + '再び自動起動させるには「開始」を押してください。',
    '無効化中...'
  );
}

async function restartAiBrowser() {
  return runAiBrowserAction(
    '/api/ai-browser/restart',
    'ai-browser-status', 'AIブラウザ用デスクトップ環境を再起動しました。',
    null,
    '再起動中...'
  );
}

async function resetAiBrowserPassword() {
  return runAiBrowserAction(
    '/api/ai-browser/password-reset',
    'ai-browser-status', 'VNC パスワードを再生成しました。',
    'VNC パスワードを再生成しますか？\n\n'
      + '旧パスワードは無効になります。稼働中の場合はサービスも再起動します。',
    'パスワードを再生成中...'
  );
}

function openAiBrowserScreen() {
  const statusEl = document.getElementById('ai-browser-status');
  if (!aiBrowserLastStatus || !aiBrowserLastStatus.running) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = '仮想画面が起動していません。「開始」を押してから開いてください。';
    }
    return;
  }
  window.open(location.origin + '/static/ai-browser-screen.html', '_blank');
}

async function loadAppsStatus() {
  const listEl = document.getElementById('apps-install-list');
  const statusEl = document.getElementById('apps-status-msg');
  listEl.innerHTML = '<p class="muted"><span class="spinner"></span> 導入状態を確認中...</p>';
  try {
    const resp = await fetch('/api/apps/status');
    const data = await resp.json();
    const apps = data.apps || {};
    listEl.innerHTML = APPS_INSTALL_DEFS.map(def => {
      const st = apps[def.key] || {};
      const badge = st.installed
        ? '<span class="badge badge-active">導入済み</span>'
        : '<span class="badge badge-other">未導入</span>';
      return `
        <div style="display:flex;gap:0.6rem;align-items:flex-start;padding:0.45rem 0;border-bottom:1px solid var(--border);">
          <input type="checkbox" class="apps-install-check" value="${def.key}" style="margin-top:0.25rem;">
          <div style="flex:1;">
            <div style="display:flex;align-items:center;gap:0.5rem;">
              <span style="font-weight:600;">${escapeHtml(def.label)}</span>${badge}
            </div>
            <div class="muted" style="font-size:0.78rem;">${escapeHtml(def.desc)}${st.detail ? ` — <span style="font-family:monospace;">${escapeHtml(st.detail)}</span>` : ''}</div>
          </div>
        </div>`;
    }).join('');
    statusEl.className = 'status-msg';
    statusEl.textContent = '';
  } catch (e) {
    listEl.innerHTML = '';
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `状態取得エラー: ${e.message}`;
  }
}

const MOZC_SETUP_SCRIPT = '$HOME/workspace/cachyui/cachyui-main/scripts/cachyos-mozcjp.sh';

function buildAppInstallScript(keys) {
  const cmds = {
    japanese: [
      "echo '==> 日本語入力 (fcitx5 + Mozc) をセットアップします'",
      `sudo env SUDO_USER="$(id -un)" HOME="$HOME" bash "${MOZC_SETUP_SCRIPT}"`
    ],
    chrome: [
      "echo '==> Google Chrome をインストールします'",
      "sudo pacman -S --noconfirm --needed paru && paru -S --noconfirm --needed google-chrome"
    ],
    edge: [
      "echo '==> Microsoft Edge をインストールします'",
      "sudo pacman -S --noconfirm --needed paru && paru -S --noconfirm --needed microsoft-edge-stable-bin"
    ],
    thunderbird: [
      "echo '==> Thunderbird をインストールします'",
      "sudo pacman -S --noconfirm --needed thunderbird thunderbird-i18n-ja"
    ],
    libreoffice: [
      "echo '==> LibreOffice をインストールします'",
      "sudo pacman -S --noconfirm --needed libreoffice-fresh-ja"
    ],
    vlc: [
      "echo '==> VLC をインストールします'",
      "sudo pacman -S --noconfirm --needed vlc"
    ],
    ssh: [
      "echo '==> SSH を設定します'",
      "sudo systemctl enable --now sshd",
      "if command -v ufw >/dev/null 2>&1; then sudo ufw allow ssh; else echo 'ufw がインストールされていないためファイアウォール設定をスキップしました (sshd 自体は有効化済み)'; fi"
    ],
    spice_vdagent: [
      "echo '==> spice-vdagent をインストールします'",
      "sudo pacman -S --noconfirm --needed spice-vdagent && (sudo systemctl enable --now spice-vdagentd || true)"
    ],
    rdp: [
      "echo '==> リモートデスクトップ (krdp) をインストールします'",
      "sudo pacman -S --noconfirm --needed krdp"
    ],
  };

  const lines = [
    '#!/bin/bash',
    'set -u',
    'overall=0',
    `echo "=== cachy-UI アプリインストール開始: $(date) ==="`,
    '',
  ];
  for (const key of keys) {
    const label = (APPS_INSTALL_DEFS.find(d => d.key === key) || {}).label || key;
    const steps = cmds[key];
    if (!steps) continue;
    lines.push(`echo ""`);
    lines.push(`echo "----- ${label} -----"`);
    lines.push('(');
    for (const s of steps) lines.push(`  ${s}`);
    lines.push(')');
    lines.push('rc=$?');
    lines.push(`if [ $rc -eq 0 ]; then echo "[OK] ${label}"; else echo "[NG] ${label} (exit=$rc)"; overall=1; fi`);
  }
  lines.push('');
  lines.push(`echo ""`);
  lines.push(`echo "=== 完了: $(date) ==="`);
  lines.push('if [ $overall -eq 0 ]; then echo "結果: すべて成功しました"; else echo "結果: 一部失敗しました（上のログを確認してください）"; fi');
  lines.push('echo "このウィンドウのアプリ一覧を更新するには「アプリ/設定」タブを再読み込みしてください。"');
  lines.push('exit $overall');
  return lines.join('\n');
}

function installSelectedApps() {
  const checks = Array.from(document.querySelectorAll('.apps-install-check:checked'));
  if (checks.length === 0) {
    showStatus('インストールするアプリを選択してください', 'error');
    return;
  }
  const keys = checks.map(c => c.value);
  const labels = keys.map(k => (APPS_INSTALL_DEFS.find(d => d.key === k) || {}).label || k).join(', ');
  if (!confirm(`以下のアプリをターミナルでインストールしますか？\n\n${labels}\n\n時間がかかる場合があります (Chrome / Edge のビルド等)。ターミナルに移行して進捗を表示します。`)) return;
  const statusEl = document.getElementById('apps-install-status');
  statusEl.className = 'status-msg show info';
  statusEl.textContent = 'ターミナルに移行してインストールを開始します。進捗はターミナルで確認できます。完了後「アプリ/設定」タブを再読み込みしてください。';

  const script = buildAppInstallScript(keys);
  // 改行を含む heredoc をそのまま送ると環境によって1行に潰れて壊れるため、base64 で安全に転送する
  const b64 = btoa(unescape(encodeURIComponent(script)));
  const cmd = `printf '%s' '${b64}' | base64 -d > /tmp/cachyui-app-install.sh && bash /tmp/cachyui-app-install.sh; rm -f /tmp/cachyui-app-install.sh`;
  sendToTerminal(cmd, 'ターミナルでアプリのインストールを開始します');
}

async function loadAppsShortcuts() {
  const listEl = document.getElementById('apps-shortcut-list');
  const statusEl = document.getElementById('apps-shortcut-status');
  listEl.innerHTML = '<p class="muted"><span class="spinner"></span> ショートカット情報を取得中...</p>';
  try {
    const resp = await fetch('/api/apps/shortcuts');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    const items = data.shortcuts || [];
    if (data.desktop_dir) {
      listEl.innerHTML = `<p class="muted" style="margin-bottom:0.5rem;">保存先: <code>${escapeHtml(data.desktop_dir)}</code></p>` +
        items.map(it => {
          const badge = it.created
            ? '<span class="badge badge-active">作成済み</span>'
            : it.source_found
              ? '<span class="badge badge-other">未作成</span>'
              : '<span class="badge badge-warn">アプリ未導入</span>';
          const disabled = it.source_found ? '' : 'disabled';
          return `
            <div style="display:flex;gap:0.6rem;align-items:center;padding:0.35rem 0;border-bottom:1px solid var(--border);">
              <input type="checkbox" class="apps-shortcut-check" value="${escapeHtml(it.key)}" ${disabled}>
              <span style="flex:1;">${escapeHtml(it.label)}</span>${badge}
            </div>`;
        }).join('');
    }
    statusEl.className = 'status-msg';
    statusEl.textContent = '';
  } catch (e) {
    listEl.innerHTML = '';
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `ショートカット情報取得エラー: ${e.message}`;
  }
}

async function createSelectedShortcuts() {
  const checks = Array.from(document.querySelectorAll('.apps-shortcut-check:checked'));
  if (checks.length === 0) {
    showStatus('作成するショートカットを選択してください', 'error');
    return;
  }
  const keys = checks.map(c => c.value);
  const statusEl = document.getElementById('apps-shortcut-status');
  const btn = document.getElementById('btn-apps-shortcut');
  btn.disabled = true;
  statusEl.className = 'status-msg show info';
  statusEl.innerHTML = '<span class="spinner"></span> ショートカットを作成中...';
  try {
    const resp = await fetch('/api/apps/shortcuts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ shortcuts: keys }),
    });
    const data = await resp.json().catch(() => ({}));
    btn.disabled = false;
    if (!resp.ok) {
      throw new Error(data.detail || `HTTP ${resp.status}`);
    }
    statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
    statusEl.textContent = data.message || '';
    showStatus(data.message || 'ショートカットを作成しました', data.success ? 'success' : 'error');
    loadAppsShortcuts();
  } catch (e) {
    btn.disabled = false;
    statusEl.className = 'status-msg show error';
    statusEl.textContent = `エラー: ${e.message}`;
  }
}

// --- 初期設定: 壁紙をBingにする (KDEシステム設定 > 壁紙) ---
async function loadKdeBingWallpaper() {
  const badgeEl = document.getElementById('kde-bing-wallpaper-badge');
  const detailEl = document.getElementById('kde-bing-wallpaper-detail');
  const statusEl = document.getElementById('kde-bing-wallpaper-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-bing-wallpaper');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdeBingWallpaper(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdeBingWallpaper(data) {
  const badgeEl = document.getElementById('kde-bing-wallpaper-badge');
  const detailEl = document.getElementById('kde-bing-wallpaper-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdeBingWallpaper() {
  const statusEl = document.getElementById('kde-bing-wallpaper-status');
  const btn = document.getElementById('btn-kde-bing-wallpaper-enable');
  if (!confirm('壁紙をBingにしますか？\n\n'
      + '壁紙のタイプを「今日の写真」、プロバイダを「Bing」に設定します。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-bing-wallpaper', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? '壁紙をBingにしました。' : '設定に失敗しました。');
    }
    renderKdeBingWallpaper(data);
    if (data.success) showStatus(data.message || '壁紙をBingにしました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 初期設定: スクリーンロックを無効化する (KDEシステム設定 > スクリーンロック) ---
async function loadKdeScreenLock() {
  const badgeEl = document.getElementById('kde-screen-lock-badge');
  const detailEl = document.getElementById('kde-screen-lock-detail');
  const statusEl = document.getElementById('kde-screen-lock-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-screen-lock');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdeScreenLock(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdeScreenLock(data) {
  const badgeEl = document.getElementById('kde-screen-lock-badge');
  const detailEl = document.getElementById('kde-screen-lock-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdeScreenLockDisable() {
  const statusEl = document.getElementById('kde-screen-lock-status');
  const btn = document.getElementById('btn-kde-screen-lock-enable');
  if (!confirm('スクリーンロックを無効化しますか？\n\n'
      + '「画面を自動的にロックする」を「しない」に設定します。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-screen-lock', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? 'スクリーンロックを無効化しました。' : '設定に失敗しました。');
    }
    renderKdeScreenLock(data);
    if (data.success) showStatus(data.message || 'スクリーンロックを無効化しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 初期設定: 省電力機能を無効化する (KDEシステム設定 > 電源管理) ---
async function loadKdePowerSaving() {
  const badgeEl = document.getElementById('kde-power-saving-badge');
  const detailEl = document.getElementById('kde-power-saving-detail');
  const statusEl = document.getElementById('kde-power-saving-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-power-saving');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdePowerSaving(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdePowerSaving(data) {
  const badgeEl = document.getElementById('kde-power-saving-badge');
  const detailEl = document.getElementById('kde-power-saving-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdePowerSavingDisable() {
  const statusEl = document.getElementById('kde-power-saving-status');
  const btn = document.getElementById('btn-kde-power-saving-enable');
  if (!confirm('省電力機能を無効化しますか？\n\n'
      + '「非アクティブ時」を「何もしない」、「自動的に暗くする」と「スクリーンの電源を切る」を「しない」に設定します (すべてのプロファイル)。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-power-saving', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? '省電力機能を無効化しました。' : '設定に失敗しました。');
    }
    renderKdePowerSaving(data);
    if (data.success) showStatus(data.message || '省電力機能を無効化しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 初期設定: デスクトップセッションを空のセッションで開始 (KDEシステム設定 > デスクトップセッション) ---
async function loadKdeDesktopSession() {
  const badgeEl = document.getElementById('kde-desktop-session-badge');
  const detailEl = document.getElementById('kde-desktop-session-detail');
  const statusEl = document.getElementById('kde-desktop-session-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-desktop-session');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdeDesktopSession(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdeDesktopSession(data) {
  const badgeEl = document.getElementById('kde-desktop-session-badge');
  const detailEl = document.getElementById('kde-desktop-session-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdeDesktopSession() {
  const statusEl = document.getElementById('kde-desktop-session-status');
  const btn = document.getElementById('btn-kde-desktop-session-enable');
  if (!confirm('デスクトップセッションを空のセッションで開始にしますか？\n\n'
      + '「確認を求める」のチェックを外し、「ログイン時」を「空のセッションで開始」に設定します。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-desktop-session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? '設定しました。' : '設定に失敗しました。');
    }
    renderKdeDesktopSession(data);
    if (data.success) showStatus(data.message || '設定しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 初期設定: Profile-sync-daemonとBpftuneを有効化 (CachyOS Hello の「チューニング」) ---
async function loadKdePsdBpftune() {
  const badgeEl = document.getElementById('kde-psd-bpftune-badge');
  const detailEl = document.getElementById('kde-psd-bpftune-detail');
  const statusEl = document.getElementById('kde-psd-bpftune-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-psd-bpftune');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdePsdBpftune(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdePsdBpftune(data) {
  const badgeEl = document.getElementById('kde-psd-bpftune-badge');
  const detailEl = document.getElementById('kde-psd-bpftune-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdePsdBpftune() {
  const statusEl = document.getElementById('kde-psd-bpftune-status');
  const btn = document.getElementById('btn-kde-psd-bpftune-enable');
  if (!confirm('Profile-sync-daemonとBpftuneを有効化しますか？\n\n'
      + 'パッケージが未導入の場合はインストールし、両サービスを有効化して開始します。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-psd-bpftune', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? '有効化しました。' : '設定に失敗しました。');
    }
    renderKdePsdBpftune(data);
    if (data.success) showStatus(data.message || '有効化しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- 初期設定: デスクトップアニメーション (KDEシステム設定 > アニメーション) ---
async function loadKdeDesktopAnimation() {
  const badgeEl = document.getElementById('kde-animation-badge');
  const detailEl = document.getElementById('kde-animation-detail');
  const statusEl = document.getElementById('kde-animation-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-desktop-animation');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdeDesktopAnimation(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdeDesktopAnimation(data) {
  const badgeEl = document.getElementById('kde-animation-badge');
  const detailEl = document.getElementById('kde-animation-detail');
  if (!badgeEl) return;
  // 他の初期設定項目と揃え、「一括無効化」が適用済みなら「有効」と表示する
  // (enabled 未対応のサーバーが返した場合は all_disabled から判定する)
  const enabled = data.enabled ?? data.all_disabled;
  badgeEl.innerHTML = enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function postKdeDesktopAnimation(body, idleMessage) {
  const statusEl = document.getElementById('kde-animation-status');
  const btnApply = document.getElementById('btn-kde-animation-apply');
  if (btnApply) btnApply.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定を適用中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-desktop-animation', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (data.success) {
      if (statusEl) {
        statusEl.className = 'status-msg show success';
        statusEl.textContent = data.message || idleMessage;
      }
      renderKdeDesktopAnimation(data);
      showStatus(data.message || idleMessage, 'success');
    } else {
      if (statusEl) {
        statusEl.className = 'status-msg show error';
        statusEl.textContent = data.message || '設定に失敗しました。';
      }
      renderKdeDesktopAnimation(data);
    }
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btnApply) btnApply.disabled = false;
  }
}

async function applyKdeDesktopAnimation() {
  if (!confirm('デスクトップアニメーションを一括無効化しますか？\n\n'
      + 'すべてのプルダウンを「なし」にし、すべてのチェックボックスをOffにします (KDEシステム設定 > アニメーション と同じ設定を ~/.config/kwinrc に書き込みます)。')) return;
  await postKdeDesktopAnimation({ disable_all: true }, 'デスクトップアニメーションを一括無効化しました。');
}

// --- 初期設定: 自動ログイン (KDEシステム設定 > ログイン画面) ---
async function loadKdeAutologin() {
  const badgeEl = document.getElementById('kde-autologin-badge');
  const detailEl = document.getElementById('kde-autologin-detail');
  const statusEl = document.getElementById('kde-autologin-status');
  if (!badgeEl) return;
  badgeEl.innerHTML = '<span class="badge badge-other">確認中...</span>';
  if (detailEl) detailEl.textContent = '';
  try {
    const resp = await fetch('/api/apps/kde-autologin');
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    renderKdeAutologin(data);
  } catch (e) {
    badgeEl.innerHTML = '<span class="badge badge-other">不明</span>';
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `状態取得エラー: ${e.message}`;
    }
  }
}

function renderKdeAutologin(data) {
  const badgeEl = document.getElementById('kde-autologin-badge');
  const detailEl = document.getElementById('kde-autologin-detail');
  if (!badgeEl) return;
  badgeEl.innerHTML = data.enabled
    ? '<span class="badge badge-active">有効</span>'
    : '<span class="badge badge-other">無効</span>';
  if (detailEl) detailEl.textContent = data.detail || '';
}

async function enableKdeAutologin() {
  const statusEl = document.getElementById('kde-autologin-status');
  const btn = document.getElementById('btn-kde-autologin-enable');
  if (!confirm('自動ログインを有効にしますか？\n\n'
      + '次回の起動時から、パスワードなしで現在のユーザーで自動ログインします。\n'
      + 'なお、KDEウォレットは自動でアンロックされないため、ログイン時にアンロックを求められる場合があります。')) return;
  if (btn) btn.disabled = true;
  if (statusEl) {
    statusEl.className = 'status-msg show info';
    statusEl.innerHTML = '<span class="spinner"></span> 設定中...';
  }
  try {
    const resp = await fetch('/api/apps/kde-autologin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enable: true }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    if (statusEl) {
      statusEl.className = `status-msg show ${data.success ? 'success' : 'error'}`;
      statusEl.textContent = data.message || (data.success ? '自動ログインを設定しました。' : '設定に失敗しました。');
    }
    renderKdeAutologin(data);
    if (data.success) showStatus(data.message || '自動ログインを設定しました', 'success');
  } catch (e) {
    if (statusEl) {
      statusEl.className = 'status-msg show error';
      statusEl.textContent = `エラー: ${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

// --- cachy-UI Fleet (一括管理) ---
let fleetNodes = [];
let fleetDetectLoading = false;
let fleetSettings = { intervalMs: 5000, pauseHidden: false };
let fleetTimer = null;

const FLEET_SETTINGS_KEY = 'cachyui_fleet_settings';

function loadFleetSettings() {
  try {
    const raw = JSON.parse(localStorage.getItem(FLEET_SETTINGS_KEY) || '{}');
    if ([5000, 10000, 15000, 30000, 60000].includes(raw.intervalMs)) {
      fleetSettings.intervalMs = raw.intervalMs;
    }
    if (typeof raw.pauseHidden === 'boolean') {
      fleetSettings.pauseHidden = raw.pauseHidden;
    }
  } catch (e) {}
  const selI = document.getElementById('fleet-interval-select');
  const selH = document.getElementById('fleet-hidden-select');
  if (selI) selI.value = String(fleetSettings.intervalMs);
  if (selH) selH.value = fleetSettings.pauseHidden ? 'on' : 'off';
}

function saveFleetSettings() {
  const selI = document.getElementById('fleet-interval-select');
  const selH = document.getElementById('fleet-hidden-select');
  if (selI) fleetSettings.intervalMs = parseInt(selI.value, 10) || 5000;
  if (selH) fleetSettings.pauseHidden = selH.value === 'on';
  try {
    localStorage.setItem(FLEET_SETTINGS_KEY, JSON.stringify(fleetSettings));
  } catch (e) {}
  restartFleetTimer();
  // 間隔を短くした場合は即時更新
  if (currentTab === 'fleet' && !(fleetSettings.pauseHidden && document.hidden)) {
    loadFleetPins();
  }
}

function restartFleetTimer() {
  if (fleetTimer) clearInterval(fleetTimer);
  fleetTimer = setInterval(() => {
    if (currentTab !== 'fleet') return;
    if (fleetSettings.pauseHidden && document.hidden) return;
    loadFleetPins();
  }, fleetSettings.intervalMs);
}

async function loadFleetPage() {
  loadFleetPins();
  if (fleetNodes.length) renderFleetDetect();
}

async function loadFleetPins() {
  const container = document.getElementById('fleet-pinned-container');
  try {
    const resp = await fetch('/api/fleet/pins', { cache: 'no-store' });
    const data = await resp.json();
    renderFleetPinned(data.pins || []);
  } catch (e) {
    container.innerHTML = `<p class="muted text-danger">ピン留め情報の取得エラー: ${escapeHtml(e.message)}</p>`;
  }
}

function renderFleetPinned(pins) {
  const container = document.getElementById('fleet-pinned-container');
  if (!pins.length) {
    container.innerHTML = '<p class="muted">ピン留めされたcachy-UIはありません。「cachy-UI自動検出」で検出したサーバーをピン留めすると、ここに固定表示されます。</p>';
    return;
  }
  container.innerHTML = `<div class="stats-grid">${pins.map(n => renderFleetCard(n)).join('')}</div>`;
}

function renderFleetCard(n) {
  const name = n.hostname || n.key;
  const selfBadge = n.is_self ? '<span class="badge badge-active" style="font-size:0.62rem;">このPC</span>' : '';
  const offBadge = n.reachable ? '' : '<span class="badge badge-warn" style="font-size:0.62rem;">応答なし</span>';

  let body;
  if (n.reachable && n.info) {
    const inf = n.info;
    const tempTxt = (inf.cpu_temp !== null && inf.cpu_temp !== undefined) ? `${inf.cpu_temp}°C` : '--';
    body =
      fleetMetricRow('CPU使用率・温度', inf.cpu_percent, tempTxt) +
      fleetMetricRow('メモリ使用率', inf.mem_percent, `${fmtGiB(inf.mem_used)} / ${fmtGiB(inf.mem_total)}`) +
      fleetMetricRow('ディスク使用量', inf.disk_percent, `${fmtGiB(inf.disk_used)} / ${fmtGiB(inf.disk_total)}`);
  } else {
    body = '<div class="muted" style="font-size:0.78rem;padding:0.4rem 0;">cachy-UIに接続できませんでした。</div>';
  }

  return `
    <div class="stat-card fleet-card${n.reachable ? '' : ' fleet-offline'}">
      <div class="fleet-card-head">
        <div class="wifi-ssid-cell">
          <svg class="icon-pin" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8a2 2 0 0 0 0 4h1z"/></svg>
          <a class="fleet-host-link" href="${escapeAttr(n.url || '#')}" target="_blank" rel="noopener" title="新しいタブで開く">${escapeHtml(name)}</a>
          ${selfBadge}${offBadge}
        </div>
        <button class="btn btn-sm btn-secondary" onclick="unpinFleetNode('${escapeJs(n.key)}')" title="ピン留めを解除">解除</button>
      </div>
      ${body}
    </div>`;
}

function fleetMetricRow(label, pct, detail) {
  const p = (typeof pct === 'number') ? Math.round(pct) : null;
  const barClass = p === null ? '' : p > 80 ? 'danger' : p > 60 ? 'warn' : '';
  return `
    <div class="fleet-metric">
      <div class="fleet-metric-label">
        <span>${label}</span>
        <span><span class="fleet-metric-val">${p === null ? '--' : p + '%'}</span> <span class="fleet-metric-detail">${escapeHtml(detail || '')}</span></span>
      </div>
      <div class="stat-bar"><div class="stat-bar-fill ${barClass}" style="width:${p === null ? 0 : p}%;"></div></div>
    </div>`;
}

function fmtGiB(bytes) {
  if (bytes === null || bytes === undefined) return '--';
  const g = bytes / 1073741824;
  return g >= 1024 ? (g / 1024).toFixed(1) + ' TB' : g.toFixed(1) + ' GB';
}

async function detectFleet() {
  if (fleetDetectLoading) return;
  const btn = document.getElementById('btn-fleet-detect');
  const container = document.getElementById('fleet-detect-container');
  fleetDetectLoading = true;
  btn.disabled = true;
  container.innerHTML = '<p class="muted"><span class="spinner"></span> Tailnet内のcachy-UIを検出中... (ノード数によっては時間がかかります)</p>';
  try {
    const resp = await fetch('/api/fleet/detect', { cache: 'no-store' });
    const data = await resp.json();
    if (!resp.ok || data.success === false) throw new Error(data.error || `HTTP ${resp.status}`);
    fleetNodes = data.nodes || [];
    renderFleetDetect();
    showStatus(`稼働中のcachy-UIを${data.count}件検出しました`, data.count ? 'success' : 'info');
  } catch (e) {
    container.innerHTML = `<p class="muted text-danger">検出エラー: ${escapeHtml(e.message)}</p>`;
  } finally {
    fleetDetectLoading = false;
    btn.disabled = false;
  }
}

function renderFleetDetect() {
  const container = document.getElementById('fleet-detect-container');
  if (!fleetNodes.length) {
    container.innerHTML = '<p class="muted">Tailnet内に稼働中のcachy-UIは見つかりませんでした。</p>';
    return;
  }
  const rows = fleetNodes.map((n, i) => {
    const inf = n.info || {};
    const pinBtn = n.pinned
      ? `<button class="btn btn-sm btn-secondary" onclick="unpinFleetNode('${escapeJs(n.key)}')">解除</button>`
      : `<button class="btn btn-sm btn-primary" onclick="pinFleetNode(${i})">ピン留め</button>`;
    const st = n.reachable
      ? '<span class="badge badge-active">稼働中</span>'
      : '<span class="badge badge-other">応答なし</span>';
    let cpu = '--', mem = '--', disk = '--';
    if (n.reachable) {
      cpu = (inf.cpu_percent === null || inf.cpu_percent === undefined) ? '--'
        : `${Math.round(inf.cpu_percent)}%${(inf.cpu_temp !== null && inf.cpu_temp !== undefined) ? ` / ${inf.cpu_temp}°C` : ''}`;
      mem = (inf.mem_percent === null || inf.mem_percent === undefined) ? '--'
        : `${Math.round(inf.mem_percent)}% (${fmtGiB(inf.mem_used)} / ${fmtGiB(inf.mem_total)})`;
      disk = (inf.disk_percent === null || inf.disk_percent === undefined) ? '--'
        : `${Math.round(inf.disk_percent)}% (${fmtGiB(inf.disk_used)} / ${fmtGiB(inf.disk_total)})`;
    }
    return `
      <tr>
        <td>
          <a class="fleet-host-link" href="${escapeAttr(n.url || '#')}" target="_blank" rel="noopener" title="新しいタブで開く">${escapeHtml(n.hostname)}</a>
          ${n.is_self ? '<span class="badge badge-other" style="font-size:0.62rem;margin-left:0.3rem;">このPC</span>' : ''}
        </td>
        <td>${st}</td>
        <td>${cpu}</td>
        <td>${mem}</td>
        <td>${disk}</td>
        <td>${pinBtn}</td>
      </tr>`;
  }).join('');
  container.innerHTML = `
    <table class="proc-table">
      <thead>
        <tr><th>ホスト名</th><th>状態</th><th>CPU使用率・温度</th><th>メモリ使用率</th><th>ディスク使用量</th><th>操作</th></tr>
      </thead>
      <tbody>${rows}</tbody>
    </table>`;
}

async function pinFleetNode(idx) {
  const n = fleetNodes[idx];
  if (!n) return;
  try {
    const resp = await fetch('/api/fleet/pin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key: n.key, fqdn: n.fqdn, hostname: n.hostname, ips: n.ips }),
    });
    const data = await resp.json();
    showStatus(data.message || 'ピン留めしました', data.success !== false ? 'success' : 'error');
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
  refreshFleetView();
}

async function unpinFleetNode(key) {
  try {
    const resp = await fetch('/api/fleet/unpin', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key }),
    });
    const data = await resp.json();
    showStatus(data.message || 'ピン留めを解除しました', data.success !== false ? 'success' : 'error');
  } catch (e) {
    showStatus(`エラー: ${e.message}`, 'error');
  }
  refreshFleetView();
}

function refreshFleetView() {
  const dn = key => fleetNodes.find(n => n.key === key);
  fetch('/api/fleet/pins', { cache: 'no-store' })
    .then(r => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.json();
    })
    .then(data => {
      const pinnedKeys = new Set((data.pins || []).map(p => p.key));
      fleetNodes.forEach(n => { n.pinned = pinnedKeys.has(n.key); });
      renderFleetDetect();
    })
    .catch((e) => { console.error('Fleet view refresh error:', e); });
  loadFleetPins();
}

// --- Init ---
document.addEventListener('DOMContentLoaded', () => {
  // SelfRDP同時表示の右ペイン用: ?view=remotedesktop のときはサイドバーを隠し、
  // 「リモート操作」タブだけを表示する (接続UI・入力処理は通常の画面表示と同一)。
  if (new URLSearchParams(location.search).get('view') === 'remotedesktop') {
    document.body.classList.add('rdp-embed');
    switchTab('remotedesktop');
    return;
  }
  loadDashboard();
  loadFleetSettings();
  restartFleetTimer();

  // 非表示中の更新を停止している場合、再表示したタイミングで即時更新
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && currentTab === 'fleet' && fleetSettings.pauseHidden) {
      loadFleetPins();
    }
  });

  refreshInterval = setInterval(() => {
    if (currentTab === 'dashboard') loadDashboard();
  }, 5000);
});

