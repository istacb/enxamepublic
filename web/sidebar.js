/**
 * SidebarController — nós, conexões, modelos, stats (EIP-0010)
 */
import { store } from './store.js';
import { pauseNode } from './api.js';
import { api } from './api.js';
import { getRole } from './bee-roles.js';

export class SidebarController {
  constructor() {
    this.nodeList = document.getElementById('node-list');
    this.connectionGrid = document.getElementById('connection-grid');
    this.modelList = document.getElementById('model-list');
    this.stats = {
      tasks: document.getElementById('c-tasks'),
      calls: document.getElementById('c-calls'),
      nacks: document.getElementById('c-nacks'),
      peers: document.getElementById('c-peers')
    };
    this.clusterLabel = document.getElementById('cluster-label');
    this.sidebar = document.getElementById('sidebar');
    this.toggleBtn = document.getElementById('sidebar-toggle');
    this.mainGrid = document.querySelector('.main-grid');
    this.overlay = this._createOverlay();
    this.onNodesChanged = null;
    this.chatController = null;

    this._bindEvents();
  }

  setChatController(controller) {
    this.chatController = controller;
  }

  _createOverlay() {
    const overlay = document.createElement('div');
    overlay.className = 'sidebar-overlay';
    overlay.addEventListener('click', () => this.setCollapsed(true));
    document.body.appendChild(overlay);
    return overlay;
  }

  _bindEvents() {
    this.toggleBtn.addEventListener('click', () => this.setCollapsed(!this.sidebar.classList.contains('collapsed')));

    this.nodeList.addEventListener('click', (e) => {
      if (window.innerWidth < 1024 && e.target.closest('.node-item')) {
        this.setCollapsed(true);
      }
    });
  }

  setCollapsed(collapsed) {
    this.sidebar.classList.toggle('collapsed', collapsed);
    this.mainGrid?.classList.toggle('sidebar-collapsed', collapsed);
    this.overlay.classList.toggle('open', collapsed);
    this.toggleBtn.setAttribute('aria-expanded', !collapsed);
    this.toggleBtn.innerHTML = collapsed ? '▶' : '◀';
  }

  /** Update all sidebar sections from store */
  update() {
    this._updateNodeList();
    this._updateConnectionGrid();
    this._updateModels();
    this._updateStats();
    this._updateClusterLabel();
    if (typeof this.onNodesChanged === 'function') this.onNodesChanged(store.nodes);
  }

  _shortName(node) {
    const alias = node.alias || node.node_id || '?';
    return String(alias).replace(/-.*/, '') || alias;
  }

  _updateNodeList() {
    const { nodes, pausedAll, pausedNodes } = store;
    if (!nodes.length) {
      this.nodeList.innerHTML = '<div class="empty-state">Nenhum nó conectado</div>';
      return;
    }

    this.nodeList.innerHTML = nodes.map(node => {
      const paused = pausedAll || pausedNodes.has(node.node_id);
      const roleDef = getRole(node.cluster_role);
      const cpuPct = Math.min(100, node.cpu_pct || 0);
      const ramUsed = node.max_concurrency ? Math.min(100, (node.active_tasks / node.max_concurrency) * 100) : 0;
      const tier = node.hardware_tier_label || node.hardware_tier || '';
      const localBadge = node.is_local ? '<span class="node-local" title="Esta máquina">LOCAL</span>' : '';

      return `
        <div class="node-item ${paused ? 'paused' : ''} ${node.is_local ? 'is-local' : ''}" data-node-id="${node.node_id}" role="listitem">
          <div class="node-dot" style="background: ${roleDef.color}; box-shadow: 0 0 8px ${roleDef.color};"></div>
          <div class="node-info">
            <span class="node-name" title="${node.node_id}">${this._shortName(node)}${localBadge}</span>
            <span class="node-role">${roleDef.emoji} ${roleDef.label}</span>
            ${tier ? `<span class="node-tier" title="${node.cpu_model || ''}">${tier}</span>` : ''}
          </div>
          <div class="node-bars">
            <div class="bar cpu" title="CPU ${cpuPct.toFixed(0)}%"><span style="width:${cpuPct}%"></span></div>
            <div class="bar ram" title="RAM ${ramUsed.toFixed(0)}%"><span style="width:${ramUsed}%"></span></div>
          </div>
          <button class="pause-btn" data-id="${node.node_id}" aria-label="${paused ? 'Retomar' : 'Pausar'} ${node.node_id}" aria-pressed="${paused}">
            ${paused ? '▶' : '❚❚'}
          </button>
        </div>
      `;
    }).join('');

    this.nodeList.querySelectorAll('.pause-btn').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const id = btn.dataset.id;
        const willPause = !store.isPaused(id);
        try {
          await pauseNode(id, willPause);
          store.setPaused(id, willPause);
          this._updateNodeList();
        } catch (err) {
          console.error('Pause error:', err);
        }
      });
    });
  }

  _updateConnectionGrid() {
    const { nodes } = store;
    if (!nodes.length) {
      this.connectionGrid.innerHTML = '<div class="empty-state">Sem dados de conexão</div>';
      return;
    }

    this.connectionGrid.innerHTML = nodes.map(node => {
      const cpu = node.cpu_pct || 0;
      const maxRam = node.ram_total_gb || 8;
      const ramFree = node.free_ram_gb ?? maxRam;
      const ramPct = Math.min(100, Math.max(0, (1 - ramFree / maxRam) * 100));
      const load = Math.max(cpu, ramPct);

      let statusClass = 'good', statusText = 'OK';
      if (load > 80) { statusClass = 'bad'; statusText = 'ALTO'; }
      else if (load > 60) { statusClass = 'warn'; statusText = 'MÉDIO'; }

      const roleDef = getRole(node.cluster_role);
      return `
        <div class="conn-item" title="${node.node_id} · CPU ${cpu.toFixed(0)}% · RAM livre ${Number(ramFree).toFixed(1)} GB">
          <span class="conn-label">${roleDef.emoji} ${this._shortName(node)}</span>
          <span class="conn-value ${statusClass}">${statusText}</span>
        </div>
      `;
    }).join('');
  }

  _updateModels() {
    const { models, activeModel } = store;
    if (!models.length) {
      this.modelList.innerHTML = '<div class="empty-state">Nenhum modelo Ollama</div>';
      return;
    }

    const parseSize = (s) => {
      if (typeof s === 'number') return s;
      const str = String(s).toUpperCase().trim();
      if (str.endsWith('GB')) return parseFloat(str) * 1024;
      if (str.endsWith('MB')) return parseFloat(str);
      if (str.endsWith('B')) return parseFloat(str) * 1024;
      return parseFloat(str) || 0;
    };

    const nonEmbed = models.filter(m => !m.is_embedding);

    this.modelList.innerHTML = models.map(m => {
      const sizeMb = parseSize(m.size_mb);
      const sizeDisplay = sizeMb >= 1024 ? `${(sizeMb / 1024).toFixed(1)} GB` : `${Math.round(sizeMb)} MB`;
      const isActive = activeModel === m.name;
      const isEmbedding = m.is_embedding;
      const activeBadge = isActive ? '<span class="model-active-badge">ativo</span>' : '';
      const title = isEmbedding ? 'Modelo de embedding (não selecionável)' : 'Clique para definir como modelo ativo';
      return `
        <div class="model-item ${isActive ? 'active' : ''} ${isEmbedding ? 'embedding' : ''}" role="listitem" data-model="${m.name}" aria-pressed="${isActive}" title="${title}">
          <span class="model-dot"></span>
          <span class="model-name">${m.name}</span>
          ${activeBadge}
          <span class="model-size">${sizeDisplay}</span>
        </div>
      `;
    }).join('');

    // Clique no modelo -> define como ativo (apenas modelos não-embedding)
    this.modelList.querySelectorAll('.model-item:not(.embedding)').forEach(el => {
      el.addEventListener('click', async () => {
        const name = el.dataset.model;
        if (store.activeModel === name) return;
        if (!this.chatController) {
          console.warn('chatController not ready yet');
          return;
        }
        const adminToken = localStorage.getItem('enxame_admin_token') || '';
        const baseHeaders = { 'Content-Type': 'application/json' };
        if (adminToken) baseHeaders['X-Admin-Token'] = adminToken;

        async function trySet(endpoint) {
          const res = await fetch(api.urlFor(endpoint), {
            method: 'POST', headers: baseHeaders, body: JSON.stringify({ model: name })
          });
          if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.error || `HTTP ${res.status}`);
          }
          return res;
        }

        try {
          // Tenta a rota de configuração do runtime primeiro
          await trySet('/api/v1/config');
        } catch (err1) {
          // Fallback: rota usada pelo modal de configurações
          try {
            await trySet('/api/v1/settings');
          } catch (err2) {
            console.error('Erro ao mudar modelo:', err2);
            this.chatController._addMessage('Erro ao mudar modelo (verifique se o servidor está atualizado)', 'system err');
            return;
          }
        }

        store.activeModel = name;
        this._updateModels();
        this.chatController._addMessage(`Modelo alterado para: ${name}`, 'system');
      });
    });
  }

  _updateStats() {
    const { tasks, calls, nacks, peers } = store.stats;
    this.stats.tasks.textContent = tasks;
    this.stats.calls.textContent = calls;
    this.stats.nacks.textContent = nacks;
    this.stats.peers.textContent = peers;
  }

  _updateClusterLabel() {
    this.clusterLabel.textContent = store.clusterLabel;
  }
}
