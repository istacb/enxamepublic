/**
 * HiveCanvas - Ambiente interno de colméia com hexágonos como estações de trabalho
 * Cada hexágono é uma estação onde uma bee (máquina) entra para trabalhar
 * Background: honeycomb interno (desenhado uma vez, cached)
 * Foreground: bees animadas se movendo entre hexágonos (60fps)
 */
import { HexGrid } from './pathfinding.js';
import { BeeRenderer } from './bee-renderer.js';
import { BeeAnimator, BEE_STATES } from './bee-animator.js';
import { store } from './store.js';
import { audio } from './audio.js';

export class HiveCanvas {
  constructor() {
    this.bgCanvas = document.getElementById('hive-bg');
    this.fgCanvas = document.getElementById('hive-fg');
    this.bgCtx = this.bgCanvas.getContext('2d');
    this.fgCtx = this.fgCanvas.getContext('2d');

    this.grid = null;
    this.renderer = null;
    this.animator = null;

    this._bgDirty = true;
    this._animationId = null;
    this._lastFrame = 0;
    this._resizeHandler = this._handleResize.bind(this);

    // Paleta de cores da colméia (tons quentes, mel, âmbar)
    this.hiveColors = {
      wall: '#1a1208',
      wallDark: '#0d0804',
      honeyLight: '#ffc84c',
      honeyMid: '#ffb300',
      honeyDark: '#e68a00',
      waxLight: '#fff8d8',
      waxMid: '#fff3b0',
      waxDark: '#f0d860',
      cellBorder: 'rgba(255,179,0,0.15)',
      cellBorderActive: 'rgba(255,179,0,0.4)',
      cellFillEmpty: 'rgba(20,15,8,0.6)',
      cellFillOccupied: 'rgba(255,179,0,0.12)',
      cellFillWorking: 'rgba(255,179,0,0.25)',
      glow: 'rgba(255,179,0,0.08)',
      text: '#ffd54f',
      textDim: 'rgba(255,213,79,0.5)'
    };

    // Mapeamento de role -> tipo de estação
    this.workstationTypes = {
      juiz: { name: 'Tribunal', icon: '⚖', color: '#4caf50', glow: 'rgba(76,175,80,0.3)', q: -2, r: -1 },
      guarda: { name: 'Portaria', icon: '🛡', color: '#2196f3', glow: 'rgba(33,150,243,0.3)', q: 2, r: -1 },
      bibliotecaria: { name: 'Arquivo', icon: '📚', color: '#9c27b0', glow: 'rgba(156,39,176,0.3)', q: -2, r: 1 },
      artista: { name: 'Ateliê', icon: '🎨', color: '#e91e63', glow: 'rgba(233,30,99,0.3)', q: 2, r: 1 },
      trabalhadora: { name: 'Oficina', icon: '⚙', color: '#ffb300', glow: 'rgba(255,179,0,0.3)', q: 0, r: 2 },
      idle: { name: 'Célula', icon: '⬡', color: '#888', glow: 'rgba(136,136,136,0.2)', q: 0, r: 0 }
    };

    // Subscribe to store changes
    this._unsubStore = store.subscribe(() => this._onStoreChange());
  }

  /** Initialize canvases, grid, renderer, animator */
  init() {
    this._resize();
    window.addEventListener('resize', this._resizeHandler);

    // Create grid with CSS dimensions
    const cssWidth = this.bgCanvas.clientWidth || window.innerWidth;
    const cssHeight = this.bgCanvas.clientHeight || window.innerHeight;
    this.grid = new HexGrid(cssWidth, cssHeight, 32);

    // Create renderer & animator
    this.renderer = new BeeRenderer(this.fgCtx, 32);
    this.animator = new BeeAnimator(this.grid, this.renderer);

    // Initial background draw
    this._drawBackground();

    // Start animation loop
    this._startLoop();

    // Click handler on foreground canvas
    this.fgCanvas.addEventListener('click', this._handleClick.bind(this));
    this.fgCanvas.addEventListener('mousemove', this._handleMouseMove.bind(this));

    console.log('[HiveCanvas] Colméia inicializada', cssWidth, 'x', cssHeight, 'DPR:', window.devicePixelRatio || 1);
  }

  /** Cleanup */
  destroy() {
    window.removeEventListener('resize', this._resizeHandler);
    this._unsubStore();
    this._stopLoop();
  }

  /** Store changed - mark background dirty if nodes changed */
  _onStoreChange() {
    this._bgDirty = true;
    if (this.animator && store.nodes) {
      for (const node of store.nodes) {
        this.animator.updateBee(node);
      }
    }
  }

  /** Resize handler */
  _handleResize() {
    this._resize();
    this._bgDirty = true;
    if (this.grid) {
      const cssWidth = this.bgCanvas.clientWidth || window.innerWidth;
      const cssHeight = this.bgCanvas.clientHeight || window.innerHeight;
      this.grid = new HexGrid(cssWidth, cssHeight, 32);
      if (this.animator) this.animator.grid = this.grid;
    }
  }

  _resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(300, this.bgCanvas.clientWidth);
    const h = Math.max(250, this.bgCanvas.clientHeight);

    for (const canvas of [this.bgCanvas, this.fgCanvas]) {
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      canvas.style.width = w + 'px';
      canvas.style.height = h + 'px';
      canvas.getContext('2d').setTransform(dpr, 0, 0, dpr, 0, 0);
    }
  }

  /** Animation loop */
  _startLoop() {
    this._lastFrame = performance.now();
    this._animationId = requestAnimationFrame(this._loop.bind(this));
  }

  _stopLoop() {
    if (this._animationId) cancelAnimationFrame(this._animationId);
    this._animationId = null;
  }

  _loop(now) {
    const dt = now - this._lastFrame;
    this._lastFrame = now;

    if (this.animator) this.animator.update(dt);

    if (this._bgDirty) {
      this._drawBackground();
      this._bgDirty = false;
    }

    this._drawForeground();

    this._animationId = requestAnimationFrame(this._loop.bind(this));
  }

  /** Desenha background estático: interior da colméia com honeycomb */
  _drawBackground() {
    const ctx = this.bgCtx;
    const w = this.bgCanvas.width / (window.devicePixelRatio || 1);
    const h = this.bgCanvas.height / (window.devicePixelRatio || 1);

    ctx.clearRect(0, 0, w, h);

    // 1. Parede da colméia (fundo escuro texturizado)
    this._drawHiveWalls(ctx, w, h);

    // 2. Grid de honeycomb (células hexagonais)
    this._drawHoneycombGrid(ctx, w, h);

    // 3. Estações de trabalho (células especiais)
    this._drawWorkstations(ctx, w, h);

    // 4. Brilho ambiente sutil
    this._drawAmbientGlow(ctx, w, h);
  }

  /** Desenha foreground animado: bees se movendo entre hexágonos */
  _drawForeground() {
    const ctx = this.fgCtx;
    const w = this.fgCanvas.width / (window.devicePixelRatio || 1);
    const h = this.fgCanvas.height / (window.devicePixelRatio || 1);

    ctx.clearRect(0, 0, w, h);

    if (!this.animator || !store.nodes.length) return;

    // Atualiza bees do store
    for (const node of store.nodes) {
      this.animator.updateBee(node);
    }

    // Remove bees desconectadas
    const activeIds = new Set(store.nodes.map(n => n.node_id));
    for (const beeId of this.animator.bees.keys()) {
      if (!activeIds.has(beeId)) this.animator.removeBee(beeId);
    }

    // Renderiza todas as bees
    this.animator.render();

    // Desenha indicadores para cada bee
    for (const bee of this.animator.bees.values()) {
      const node = store.getNode(bee.nodeId);
      if (node) {
        this.renderer.drawBars(bee.x, bee.y, node.cpu_pct || 0, node.free_ram_gb || 0);
        this.renderer.drawPauseIndicator(bee.x, bee.y, store.isPaused(bee.nodeId));
        this.renderer.drawTaskIndicator(bee.x, bee.y, node.active_tasks > 0);
        // Nome da bee acima
        this._drawBeeLabel(ctx, bee.x, bee.y, node.alias || node.node_id);
      }
    }
  }

  /** Desenha paredes da colméia com textura de cera/mel */
  _drawHiveWalls(ctx, w, h) {
    // Base escura
    const gradient = ctx.createRadialGradient(w/2, h/2, 0, w/2, h/2, Math.max(w,h)*0.8);
    gradient.addColorStop(0, this.hiveColors.wall);
    gradient.addColorStop(0.5, this.hiveColors.wallDark);
    gradient.addColorStop(1, '#050301');
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, w, h);

    // Textura sutil de cera (linhas orgânicas)
    ctx.strokeStyle = 'rgba(255,248,216,0.02)';
    ctx.lineWidth = 1;
    for (let i = 0; i < 30; i++) {
      const y = (h / 30) * i + Math.sin(i * 0.5) * 10;
      ctx.globalAlpha = 0.3;
      ctx.beginPath();
      ctx.moveTo(0, y);
      for (let x = 0; x <= w; x += 20) {
        ctx.lineTo(x, y + Math.sin(x * 0.01 + i) * 3);
      }
      ctx.stroke();
    }
    ctx.globalAlpha = 1;

    // Brilho central sutil
    const glow = ctx.createRadialGradient(w/2, h/2, 50, w/2, h/2, 300);
    glow.addColorStop(0, 'rgba(255,179,0,0.04)');
    glow.addColorStop(1, 'rgba(255,179,0,0)');
    ctx.fillStyle = glow;
    ctx.fillRect(0, 0, w, h);
  }

  /** Desenha grid de honeycomb cobrindo toda a tela */
  _drawHoneycombGrid(ctx, w, h) {
    const { hexSize } = this.grid;
    const hexH = Math.sqrt(3) * hexSize;
    const colW = hexSize * 1.5;
    const rowH = hexH;

    const cols = Math.ceil(w / colW) + 3;
    const rows = Math.ceil(h / rowH) + 3;

    // Desenha cada célula hexagonal
    for (let col = -1; col <= cols; col++) {
      for (let row = -1; row <= rows; row++) {
        const cx = w / 2 + col * colW;
        const cy = h / 2 + row * rowH + (col % 2) * rowH / 2;

        if (cx < -hexSize || cx > w + hexSize || cy < -hexSize || cy > h + hexSize) continue;

        // Verifica se é estação de trabalho
        const isWorkstation = this._isWorkstationHex(col, row);
        const workstation = this._getWorkstationAt(col, row);

        if (isWorkstation && workstation) {
          this._drawWorkstationCell(ctx, cx, cy, hexSize, workstation);
        } else {
          this._drawEmptyCell(ctx, cx, cy, hexSize);
        }
      }
    }
  }

  /** Desenha célula vazia do honeycomb */
  _drawEmptyCell(ctx, cx, cy, hexSize) {
    ctx.save();
    ctx.translate(cx, cy);

    // Sombra interna
    const innerGrad = ctx.createRadialGradient(0, 0, 2, 0, 0, hexSize);
    innerGrad.addColorStop(0, 'rgba(255,200,76,0.03)');
    innerGrad.addColorStop(1, 'rgba(0,0,0,0.1)');
    ctx.fillStyle = innerGrad;
    this._hexPath(ctx, hexSize);
    ctx.fill();

    // Borda da célula (cera)
    ctx.strokeStyle = this.hiveColors.cellBorder;
    ctx.lineWidth = 1;
    this._hexPath(ctx, hexSize);
    ctx.stroke();

    // Brilho de mel no fundo (muito sutil)
    ctx.fillStyle = 'rgba(255,179,0,0.015)';
    this._hexPath(ctx, hexSize * 0.85);
    ctx.fill();

    ctx.restore();
  }

  /** Desenha célula de estação de trabalho */
  _drawWorkstationCell(ctx, cx, cy, hexSize, workstation) {
    ctx.save();
    ctx.translate(cx, cy);

    // Fundo da estação (mais quente)
    const stationGrad = ctx.createRadialGradient(0, 0, 5, 0, 0, hexSize * 1.2);
    stationGrad.addColorStop(0, workstation.glow.replace('0.3', '0.15'));
    stationGrad.addColorStop(0.5, this.hiveColors.cellFillOccupied);
    stationGrad.addColorStop(1, this.hiveColors.wall);
    ctx.fillStyle = stationGrad;
    this._hexPath(ctx, hexSize);
    ctx.fill();

    // Borda destacada
    ctx.strokeStyle = workstation.glow.replace('0.3', '0.6');
    ctx.lineWidth = 2;
    this._hexPath(ctx, hexSize);
    ctx.stroke();

    // Borda interna de cera
    ctx.strokeStyle = this.hiveColors.waxMid;
    ctx.lineWidth = 0.5;
    this._hexPath(ctx, hexSize * 0.92);
    ctx.stroke();

    // Ícone/símbolo da estação no centro
    ctx.fillStyle = workstation.color;
    ctx.font = `${hexSize * 0.6}px Arial`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(workstation.icon, 0, 1);

    // Label do tipo
    ctx.fillStyle = this.hiveColors.textDim;
    ctx.font = `${hexSize * 0.22}px monospace`;
    ctx.fillText(workstation.name.toUpperCase(), 0, hexSize * 0.5);

    ctx.restore();
  }

  /** Desenha as estações de trabalho (móveis/objetos dentro dos hexágonos) */
  _drawWorkstations(ctx, w, h) {
    const { hexSize } = this.grid;
    const hexH = Math.sqrt(3) * hexSize;
    const colW = hexSize * 1.5;
    const rowH = hexH;

    for (const [role, ws] of Object.entries(this.workstationTypes)) {
      const cx = w / 2 + ws.q * colW;
      const cy = h / 2 + ws.r * rowH + (ws.q % 2) * rowH / 2;

      // Desenha detalhes internos da estação
      this._drawStationDetails(ctx, cx, cy, role, hexSize);
    }
  }

  /** Detalhes internos de cada tipo de estação */
  _drawStationDetails(ctx, cx, cy, role, hexSize) {
    ctx.save();
    ctx.translate(cx, cy);
    const ws = this.workstationTypes[role];
    const color = ws.color;

    switch (role) {
      case 'juiz': // Tribunal - balança, martelo
        this._drawScales(ctx, color, hexSize);
        break;
      case 'guarda': // Portaria - escudo, monitor
        this._drawShield(ctx, color, hexSize);
        break;
      case 'bibliotecaria': // Arquivo - livros, scroll
        this._drawBooks(ctx, color, hexSize);
        break;
      case 'artista': // Ateliê - pincel, paleta
        this._drawPalette(ctx, color, hexSize);
        break;
      case 'trabalhadora': // Oficina - engrenagem, ferramentas
        this._drawGears(ctx, color, hexSize);
        break;
      case 'idle': // Célula vazia - favo
        this._drawHoneycomb(ctx, color, hexSize);
        break;
    }

    ctx.restore();
  }

  _drawScales(ctx, color, hexSize) {
    // Balança de justiça
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.lineCap = 'round';
    // Pilar central
    ctx.beginPath();
    ctx.moveTo(0, -hexSize*0.4);
    ctx.lineTo(0, hexSize*0.2);
    ctx.stroke();
    // Braço
    ctx.beginPath();
    ctx.moveTo(-hexSize*0.35, -hexSize*0.35);
    ctx.lineTo(hexSize*0.35, -hexSize*0.35);
    ctx.stroke();
    // Pratos
    ctx.beginPath();
    ctx.arc(-hexSize*0.35, -hexSize*0.5, hexSize*0.12, 0, Math.PI*2);
    ctx.arc(hexSize*0.35, -hexSize*0.5, hexSize*0.12, 0, Math.PI*2);
    ctx.stroke();
  }

  _drawShield(ctx, color, hexSize) {
    // Escudo de guarda
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(0, -hexSize*0.35);
    ctx.lineTo(hexSize*0.25, -hexSize*0.1);
    ctx.lineTo(hexSize*0.25, hexSize*0.25);
    ctx.lineTo(0, hexSize*0.35);
    ctx.lineTo(-hexSize*0.25, hexSize*0.25);
    ctx.lineTo(-hexSize*0.25, -hexSize*0.1);
    ctx.closePath();
    ctx.stroke();
    // Cruz no centro
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, -hexSize*0.15);
    ctx.lineTo(0, hexSize*0.15);
    ctx.moveTo(-hexSize*0.1, 0);
    ctx.lineTo(hexSize*0.1, 0);
    ctx.stroke();
  }

  _drawBooks(ctx, color, hexSize) {
    // Pilha de livros
    ctx.fillStyle = color + '80';
    ctx.fillRect(-hexSize*0.25, -hexSize*0.1, hexSize*0.5, hexSize*0.35);
    ctx.fillStyle = color + '60';
    ctx.fillRect(-hexSize*0.2, -hexSize*0.3, hexSize*0.4, hexSize*0.25);
    ctx.fillStyle = color + '40';
    ctx.fillRect(-hexSize*0.15, -hexSize*0.45, hexSize*0.3, hexSize*0.2);
    // Detalhes lombadas
    ctx.strokeStyle = color;
    ctx.lineWidth = 0.5;
    for (let y = -0.4; y < 0.2; y += 0.1) {
      ctx.beginPath();
      ctx.moveTo(-hexSize*0.2, y*hexSize);
      ctx.lineTo(hexSize*0.2, y*hexSize);
      ctx.stroke();
    }
  }

  _drawPalette(ctx, color, hexSize) {
    // Paleta de artista
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.ellipse(0, 0, hexSize*0.3, hexSize*0.2, 0, 0, Math.PI*2);
    ctx.stroke();
    // Furo do polegar
    ctx.beginPath();
    ctx.arc(-hexSize*0.25, 0, hexSize*0.06, 0, Math.PI*2);
    ctx.stroke();
    // Manchas de tinta
    ctx.fillStyle = '#e91e63';
    ctx.beginPath(); ctx.arc(-hexSize*0.15, -hexSize*0.08, 3, 0, Math.PI*2); ctx.fill();
    ctx.fillStyle = '#4caf50';
    ctx.beginPath(); ctx.arc(0, hexSize*0.05, 2.5, 0, Math.PI*2); ctx.fill();
    ctx.fillStyle = '#ffeb3b';
    ctx.beginPath(); ctx.arc(hexSize*0.15, -hexSize*0.05, 2, 0, Math.PI*2); ctx.fill();
  }

  _drawGears(ctx, color, hexSize) {
    // Engrenagens
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    // Engrenagem principal
    this._drawGear(ctx, 0, 0, hexSize*0.25, 8, color);
    // Engrenagem menor
    this._drawGear(ctx, hexSize*0.3, -hexSize*0.1, hexSize*0.15, 6, color);
  }

  _drawGear(ctx, x, y, radius, teeth, color) {
    ctx.save();
    ctx.translate(x, y);
    ctx.beginPath();
    for (let i = 0; i < teeth * 2; i++) {
      const angle = (Math.PI / teeth) * i;
      const r = i % 2 === 0 ? radius : radius * 0.7;
      const px = r * Math.cos(angle);
      const py = r * Math.sin(angle);
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.closePath();
    ctx.stroke();
    // Furo central
    ctx.strokeStyle = color + '80';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.arc(0, 0, radius * 0.3, 0, Math.PI*2);
    ctx.stroke();
    ctx.restore();
  }

  _drawHoneycomb(ctx, color, hexSize) {
    // Favo de mel genérico
    ctx.strokeStyle = this.hiveColors.honeyMid + '60';
    ctx.lineWidth = 1;
    this._hexPath(ctx, hexSize * 0.5);
    ctx.stroke();
    // Gotas de mel
    ctx.fillStyle = this.hiveColors.honeyLight;
    for (let i = 0; i < 3; i++) {
      const angle = (Math.PI * 2 / 3) * i;
      const x = Math.cos(angle) * hexSize * 0.25;
      const y = Math.sin(angle) * hexSize * 0.25;
      ctx.beginPath();
      ctx.arc(x, y, 2, 0, Math.PI*2);
      ctx.fill();
    }
  }

  /** Brilho ambiente sutil */
  _drawAmbientGlow(ctx, w, h) {
    const gradient = ctx.createRadialGradient(w/2, h/2, 100, w/2, h/2, 400);
    gradient.addColorStop(0, 'rgba(255,179,0,0.02)');
    gradient.addColorStop(1, 'rgba(255,179,0,0)');
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, w, h);
  }

  /** Helper: path de hexágono */
  _hexPath(ctx, size) {
    ctx.beginPath();
    for (let i = 0; i < 6; i++) {
      const angle = (Math.PI / 3) * i - Math.PI / 6;
      const x = size * Math.cos(angle);
      const y = size * Math.sin(angle);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
  }

  /** Verifica se coordenada hex é estação de trabalho */
  _isWorkstationHex(col, row) {
    for (const [, ws] of Object.entries(this.workstationTypes)) {
      if (ws.q === col && ws.r === row) return true;
    }
    return false;
  }

  /** Obtém tipo de estação na coordenada */
  _getWorkstationAt(col, row) {
    for (const [role, ws] of Object.entries(this.workstationTypes)) {
      if (ws.q === col && ws.r === row) return ws;
    }
    return null;
  }

  /** Desenha label da bee */
  _drawBeeLabel(ctx, x, y, label) {
    ctx.save();
    ctx.font = '11px monospace';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'bottom';
    const metrics = ctx.measureText(label);
    const padding = 4;
    const bgWidth = metrics.width + padding * 2;
    const bgHeight = 16;

    // Background
    ctx.fillStyle = 'rgba(10,8,4,0.85)';
    ctx.fillRect(x - bgWidth/2, y - 32 - bgHeight, bgWidth, bgHeight);
    ctx.strokeStyle = 'rgba(255,179,0,0.3)';
    ctx.strokeRect(x - bgWidth/2, y - 32 - bgHeight, bgWidth, bgHeight);

    // Texto
    ctx.fillStyle = '#ffd54f';
    ctx.fillText(label, x, y - 36);
    ctx.restore();
  }

  /** Click on bee -> toggle pause */
  _handleClick(e) {
    const rect = this.fgCanvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;

    for (const [nodeId, bee] of this.animator.bees) {
      const dx = mx - bee.x;
      const dy = my - bee.y;
      if (dx * dx + dy * dy <= 32 * 32) {
        const willPause = !store.isPaused(nodeId);
        audio.play('click');
        import('./api.js').then(({ pauseNode }) => pauseNode(nodeId, willPause));
        return;
      }
    }
  }

  /** Mouse move - highlight hovered bee */
  _handleMouseMove(e) {
    const rect = this.fgCanvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;

    this.fgCanvas.style.cursor = 'default';
    for (const [nodeId, bee] of this.animator.bees) {
      const dx = mx - bee.x;
      const dy = my - bee.y;
      if (dx * dx + dy * dy <= 32 * 32) {
        this.fgCanvas.style.cursor = 'pointer';
        break;
      }
    }
  }
}