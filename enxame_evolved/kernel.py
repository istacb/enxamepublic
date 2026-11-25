#!/usr/bin/env python3
"""
EnxameKernel — Kernel Evoluído do Enxame
========================================
Integra Abelhas standalone com orquestração multi-agente,
auto-descoberta, perfis dinâmicos e execução por EIPs/Sprints.
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from bees import BeeService, BeeConfig, load_config
from bees.protocol.messages import BeeState

from .discovery import AutoDiscoveryService
from .profiles import AgentProfileManager
from .multimodal import MultimodalProcessor, ProcessedFile
from .orchestrator import TaskOrchestrator
from .sprint import SprintPlanner

logger = logging.getLogger("enxame.kernel")


@dataclass(slots=True)
class EnxameNode:
    """Nó do Enxame (evolução da Abelha com capacidades expandidas)."""
    node_id: str
    role: str = "enxame-node"
    state: BeeState = BeeState.STARTING
    capabilities: list[str] = field(default_factory=list)
    profiles: list[str] = field(default_factory=list)
    load: float = 0.0
    last_seen: datetime = field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] = field(default_factory=dict)


class EnxameKernel:
    """
    Kernel principal do Enxame Evoluído.
    
    Responsabilidades:
    - Gerenciar Abelha local (offline-first RAG)
    - Auto-descoberta de peers e capacidades
    - Criar e gerenciar perfis de agentes dinamicamente
    - Processar multimodal (OCR, imagens, arquivos)
    - Orquestrar tarefas conforme EIPs/Sprints
    - Expor API unificada para Web UI (servidor HTTP único)
    """

    def __init__(self, config: BeeConfig | None = None) -> None:
        self.config = config or load_config(None)
        self.node_id = self.config.node_id
        
        # Componentes core (herdados da Abelha)
        self._bee: BeeService | None = None
        
        # Novos componentes evoluídos
        self._discovery: AutoDiscoveryService | None = None
        self._profiles: AgentProfileManager | None = None
        self._multimodal: MultimodalProcessor | None = None
        self._orchestrator: TaskOrchestrator | None = None
        self._sprint_planner: SprintPlanner | None = None
        
        # Servidor HTTP unificado
        self._http_app: web.Application | None = None
        self._http_runner: web.AppRunner | None = None
        
        # Estado
        self.state = BeeState.STARTING
        self.load = 0.0
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._ws_connections: set[web.WebSocketResponse] = set()

    async def start(self) -> None:
        """Inicializa todo o Enxame Evoluído com servidor HTTP unificado."""
        logger.info(f"Iniciando Enxame Kernel {self.node_id}...")
        
        # 1. Criar aplicação HTTP unificada
        self._http_app = web.Application()
        self._setup_http_routes()
        
        # 2. Iniciar Abelha local (base offline-first) - passa a app HTTP
        self._bee = BeeService(self.config)
        await self._bee.start(start_http=True, http_app=self._http_app)
        logger.info("Abelha local iniciada (rotas registradas no servidor unificado)")

        # 3. Auto-descoberta avançada
        self._discovery = AutoDiscoveryService(
            node_id=self.node_id,
            host=self.config.host,
            port=self.config.port,
            capabilities=self._get_full_capabilities(),
            models=self._bee._get_models_list() if self._bee else [],
            profiles=self._get_all_profiles(),
            on_peer_found=self._on_peer_discovered,
            on_peer_lost=self._on_peer_lost,
        )
        await self._discovery.start()
        logger.info("Auto-descoberta iniciada")

        # 4. Gerenciador de Perfis de Agentes
        self._profiles = AgentProfileManager(
            node_id=self.node_id,
            discovery=self._discovery,
            bee_service=self._bee,
        )
        await self._profiles.initialize()
        logger.info("Perfis de agentes inicializados")

        # 5. Processador Multimodal
        self._multimodal = MultimodalProcessor(
            data_dir=self.config.data_dir,
            ollama_url=self.config.ollama_base_url,
            models=self._bee._get_models_list() if self._bee else [],
        )
        await self._multimodal.initialize()
        logger.info("Processador multimodal inicializado")

        # 6. Orquestrador de Tarefas
        self._orchestrator = TaskOrchestrator(
            kernel=self,
            profiles=self._profiles,
            multimodal=self._multimodal,
            discovery=self._discovery,
            bee=self._bee,
        )
        await self._orchestrator.initialize()
        logger.info("Orquestrador de tarefas inicializado")

        # 7. Planejador de Sprints/EIPs
        self._sprint_planner = SprintPlanner(
            orchestrator=self._orchestrator,
            profiles=self._profiles,
        )
        await self._sprint_planner.initialize()
        logger.info("Planejador de sprints inicializado")

        # 8. Iniciar servidor HTTP unificado
        await self._start_unified_http_server()
        logger.info(f"Servidor HTTP unificado iniciado em {self.config.host}:{self.config.port}")

        # 9. Loops de background
        self._running = True
        self._tasks = [
            asyncio.create_task(self._health_loop()),
            asyncio.create_task(self._capability_sync_loop()),
            asyncio.create_task(self._profile_evolution_loop()),
        ]

        self.state = BeeState.RUNNING
        logger.info(f"Enxame Kernel {self.node_id} ONLINE - Estado: RUNNING")

    async def stop(self) -> None:
        """Finaliza graceful do Kernel."""
        logger.info(f"Parando Enxame Kernel {self.node_id}...")
        self.state = BeeState.STOPPING
        self._running = False

        for task in self._tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        if self._sprint_planner:
            await self._sprint_planner.close()
        if self._orchestrator:
            await self._orchestrator.close()
        if self._multimodal:
            await self._multimodal.close()
        if self._profiles:
            await self._profiles.close()
        if self._discovery:
            await self._discovery.stop()
        if self._bee:
            await self._bee.stop()
        
        # Fechar servidor HTTP unificado
        if self._http_runner:
            await self._http_runner.cleanup()
            self._http_runner = None

        self.state = BeeState.STOPPED
        logger.info(f"Enxame Kernel {self.node_id} OFFLINE")

    def _get_full_capabilities(self) -> list[str]:
        """Retorna capabilities completas incluindo evoluídas."""
        base = ["rag", "vector_search", "embeddings", "query", "index", "memory"]
        evolved = [
            "auto_discovery", "agent_profiles", "dynamic_profiling",
            "ocr", "image_analysis", "document_processing",
            "task_orchestration", "sprint_planning", "eip_compliance",
            "multimodal_rag", "peer_delegation", "swarm_intelligence"
        ]
        if self.config.allow_web:
            base.append("web_fallback")
        return base + evolved

    def _get_all_profiles(self) -> list[str]:
        """Retorna lista de perfis base para anúncio mDNS."""
        return ["generalist", "coder", "researcher", "analyst", "creative", "legal", "medical", "architect"]

    def _setup_http_routes(self) -> None:
        """Configura rotas HTTP unificadas (Bee + Enxame)."""
        from aiohttp.web import Request, Response
        
        # Middleware CORS
        async def cors_middleware(app, handler):
            async def middleware_handler(request):
                resp = await handler(request)
                resp.headers['Access-Control-Allow-Origin'] = '*'
                resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
                resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
                return resp
            return middleware_handler
        self._http_app.middlewares.append(cors_middleware)

        # Status completo
        async def status(request: Request) -> Response:
            return web.json_response(await self.get_system_status())

        # Chat endpoint
        async def chat(request: Request) -> Response:
            try:
                data = await request.json()
                message = data.get("message", "")
                context = data.get("context", {})
                if not message:
                    return web.json_response({"error": "message required"}, status=400)
                result = await self.process_chat(message, context)
                return web.json_response(result)
            except Exception as e:
                logger.error(f"Erro no chat: {e}")
                return web.json_response({"error": str(e)}, status=500)

        # Multimodal upload
        async def upload(request: Request) -> Response:
            try:
                reader = await request.multipart()
                files = []
                async for part in reader:
                    if part.filename:
                        content = await part.read()
                        files.append({
                            "filename": part.filename,
                            "content": content,
                            "content_type": part.content_type,
                        })
                if not files:
                    return web.json_response({"error": "no files"}, status=400)
                result = await self._multimodal.process_files(files)
                return web.json_response(result)
            except Exception as e:
                return web.json_response({"error": str(e)}, status=500)

        # Perfis
        async def list_profiles(request: Request) -> Response:
            profiles = await self._profiles.list_profiles() if self._profiles else []
            return web.json_response({"profiles": profiles})

        async def create_profile(request: Request) -> Response:
            data = await request.json()
            result = await self.create_agent_profile(data)
            return web.json_response(result)

        # Sprint/EIP
        async def sprint_status(request: Request) -> Response:
            return web.json_response(self._sprint_planner.get_stats() if self._sprint_planner else {})

        async def sprint_execute(request: Request) -> Response:
            data = await request.json()
            result = await self.execute_sprint_task(data.get("sprint_id", ""), data.get("task", {}))
            return web.json_response(result)

        # Registrar rotas Enxame
        self._http_app.router.add_get("/api/v1/status", status)
        self._http_app.router.add_post("/api/v1/chat", chat)
        self._http_app.router.add_post("/api/v1/upload", upload)
        self._http_app.router.add_get("/api/v1/profiles", list_profiles)
        self._http_app.router.add_post("/api/v1/profiles", create_profile)
        self._http_app.router.add_get("/api/v1/sprint", sprint_status)
        self._http_app.router.add_post("/api/v1/sprint/execute", sprint_execute)

        # WebSocket para tempo real
        self._http_app.router.add_get("/ws", self._handle_websocket)

        # Dashboard HTML (opcional - servir arquivo estático)
        self._setup_static_files()

    def _setup_static_files(self) -> None:
        """Configura arquivos estáticos para dashboard."""
        web_dir = Path(__file__).parent / "web"
        static_dir = web_dir / "static"
        templates_dir = web_dir / "templates"
        
        if static_dir.exists():
            self._http_app.router.add_static("/static/", path=str(static_dir), name="static")
        
        # Dashboard route
        async def dashboard(request: Request) -> Response:
            if templates_dir.exists():
                from jinja2 import Environment, FileSystemLoader
                jinja_env = Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=True)
                template = jinja_env.get_template("index.html")
                html = template.render(node_id=self.node_id, version="2.0.0")
                return web.Response(text=html, content_type="text/html")
            return web.Response(text="Dashboard não disponível", content_type="text/plain")
        
        self._http_app.router.add_get("/", dashboard)
        self._http_app.router.add_get("/dashboard", dashboard)

        # Painel remoto estilo JARVIS (arquivo único, sem recurso externo)
        async def painel(request: Request) -> Response:
            painel_path = templates_dir / "painel.html"
            if painel_path.exists():
                html = painel_path.read_text(encoding="utf-8")
                return web.Response(text=html, content_type="text/html; charset=utf-8")
            return web.Response(text="Painel não disponível", content_type="text/plain")

        self._http_app.router.add_get("/painel", painel)

    async def _start_unified_http_server(self) -> None:
        """Inicia servidor HTTP unificado."""
        self._http_runner = web.AppRunner(self._http_app)
        await self._http_runner.setup()
        site = web.TCPSite(self._http_runner, self.config.host, self.config.port)
        await site.start()
        logger.info(f"HTTP Server unificado iniciado em {self.config.host}:{self.config.port}")

    async def _handle_websocket(self, request: Request) -> web.WebSocketResponse:
        """WebSocket para updates em tempo real com heartbeat e autenticação."""
        # Verificar autenticação via query param ou header
        token = request.query.get("token") or request.headers.get("X-Painel-Token")
        if self.config.shared_secret and token != self.config.shared_secret:
            return web.Response(status=401, text="Unauthorized")
        
        ws = web.WebSocketResponse(heartbeat=30.0)  # aiohttp built-in heartbeat
        await ws.prepare(request)
        
        # Registrar conexão
        self._ws_connections.add(ws)
        logger.debug(f"WebSocket conectado. Total: {len(self._ws_connections)}")
        
        try:
            # Enviar status inicial
            status = await self.get_system_status()
            await ws.send_json({"type": "status", "data": status})
            
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        if data.get("type") == "ping":
                            await ws.send_json({"type": "pong"})
                        elif data.get("type") == "subscribe":
                            # Futuro: subscrição a tópicos específicos
                            pass
                    except Exception:
                        pass
                elif msg.type == web.WSMsgType.ERROR:
                    logger.error(f"WebSocket error: {ws.exception()}")
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"WebSocket exception: {e}")
        finally:
            self._ws_connections.discard(ws)
            logger.debug(f"WebSocket desconectado. Total: {len(self._ws_connections)}")
        
        return ws

    async def broadcast_ws(self, message: dict) -> None:
        """Envia mensagem para todas as conexões WebSocket ativas."""
        if not self._ws_connections:
            return
        dead = set()
        for ws in self._ws_connections:
            try:
                await ws.send_json(message)
            except Exception:
                dead.add(ws)
        for ws in dead:
            self._ws_connections.discard(ws)

    # =========================================================================
    # Callbacks de Descoberta
    # =========================================================================

    def _on_peer_discovered(self, peer) -> None:
        """Callback quando peer descoberto - cria perfil se necessário."""
        logger.info(f"Peer descoberto: {peer.node_id} - capacidades: {peer.capabilities}")
        if self._profiles:
            asyncio.create_task(self._profiles.evaluate_peer_for_profiles(peer))

    def _on_peer_lost(self, node_id: str) -> None:
        """Callback quando peer perdido."""
        logger.warning(f"Peer perdido: {node_id}")
        if self._orchestrator:
            asyncio.create_task(self._orchestrator.handle_peer_loss(node_id))

    # =========================================================================
    # Loops de Background
    # =========================================================================

    async def _health_loop(self) -> None:
        """Monitora saúde do sistema e peers."""
        while self._running:
            try:
                # Atualizar load
                self._update_load()
                # Verificar peers (o discovery já tem seu próprio health monitor loop)
                if self._discovery:
                    await self._discovery._check_peer_health()
                # Health check componentes
                await self._component_health_check()
                # Broadcast status para WebSocket clients
                status = await self.get_system_status()
                await self.broadcast_ws({"type": "status", "data": status})
            except Exception as e:
                logger.error(f"Erro no health loop: {e}")
            await asyncio.sleep(30)

    async def _capability_sync_loop(self) -> None:
        """Sincroniza capacidades com peers."""
        while self._running:
            try:
                if self._discovery and self._profiles:
                    peers = self._discovery.get_active_peers()
                    await self._profiles.sync_capabilities_with_peers(peers)
            except Exception as e:
                logger.error(f"Erro no capability sync: {e}")
            await asyncio.sleep(60)

    async def _profile_evolution_loop(self) -> None:
        """Evolui perfis baseado em uso e feedback."""
        while self._running:
            try:
                if self._profiles:
                    await self._profiles.evolve_profiles()
            except Exception as e:
                logger.error(f"Erro na evolução de perfis: {e}")
            await asyncio.sleep(300)  # 5 min

    async def _component_health_check(self) -> None:
        """Verifica saúde de todos os componentes."""
        checks = {
            "bee": self._bee is not None and self._bee.state == BeeState.RUNNING,
            "discovery": self._discovery is not None,
            "profiles": self._profiles is not None,
            "multimodal": self._multimodal is not None,
            "orchestrator": self._orchestrator is not None,
            "sprint_planner": self._sprint_planner is not None,
        }
        
        if not all(checks.values()):
            logger.warning(f"Componentes degradados: {checks}")
            self.state = BeeState.DEGRADED
        elif self.state == BeeState.DEGRADED:
            self.state = BeeState.RUNNING

    def _update_load(self) -> None:
        """Atualiza métricas de carga."""
        import psutil
        cpu = psutil.cpu_percent(interval=0.1) / 100.0
        mem = psutil.virtual_memory().percent / 100.0
        self.load = (cpu + mem) / 2.0
        if self._discovery:
            self._discovery.update_announcement(self.load, self.state)

    # =========================================================================
    # API Pública para Web UI e Integração
    # =========================================================================

    async def process_chat(self, message: str, context: dict | None = None) -> dict:
        """
        Processa mensagem de chat - ponto de entrada unificado.
        
        Fluxo:
        1. Analisa intenção e complexidade
        2. Seleciona/cria perfil adequado
        3. Processa multimodal se necessário (imagens, arquivos)
        4. Orquestra execução (local -> peer -> web)
        5. Retorna resposta estruturada
        """
        context = context or {}
        
        # 1. Análise de intenção
        analysis = await self._analyze_intent(message, context)
        
        # 2. Seleção de perfil
        profile = await self._profiles.select_or_create_profile(analysis)
        
        # 3. Process multimodal data once, then pass only JSON-safe metadata.
        multimodal_context = {}
        task_context = {**context, "analysis": analysis}
        if context.get("attachments"):
            processed = await self._multimodal.process_attachments(
                context["attachments"], profile
            )
            multimodal_context = {
                "ocr_text": processed.get("ocr_text", ""),
                "files": [
                    {
                        "filename": f.filename,
                        "mime_type": f.mime_type,
                        "size_bytes": f.size_bytes,
                        "content": f.content[:5000],
                        "error": f.error,
                    } if isinstance(f, ProcessedFile) else f
                    for f in processed.get("files", [])
                ],
            }
            # Do not retain raw attachments in the task registry/history.
            task_context.pop("attachments", None)
            task_context["multimodal"] = multimodal_context
            task_context["multimodal_processed"] = True

        # 4. Execução orquestrada
        result = await self._orchestrator.execute_task(
            task=analysis.get("task") or message,
            profile=profile,
            context=task_context,
            message=message,
        )
        
        return {
            "response": result.get("answer", ""),
            "profile_used": profile.profile_id,
            "source": result.get("source", "local"),
            "confidence": result.get("confidence", 0.0),
            "metadata": {
                "analysis": analysis,
                "multimodal": multimodal_context,
                "execution": result.get("metadata", {}),
            }
        }

    async def _analyze_intent(self, message: str, context: dict) -> dict:
        """Analisa intenção da mensagem para roteamento."""
        # Usa LLM local para classificação rápida
        prompt = f"""
Classifique esta mensagem para roteamento no Enxame:

Mensagem: {message}
Contexto: {context}

Retorne JSON:
{{
  "task_type": "query|code|analysis|creative|research|document|image|planning",
  "complexity": "simple|medium|complex",
  "domain": "general|technical|legal|medical|financial|creative",
  "requires_multimodal": true|false,
  "requires_tools": ["search", "code", "ocr", "image", "calc"],
  "suggested_profile": "nome_do_perfil_ideal",
  "estimated_steps": 3
}}
"""
        try:
            from core.ollama.client import OllamaClient, OllamaGenerateRequest
            ollama = OllamaClient(self.config.ollama_base_url)
            resp = await ollama.generate(
                OllamaGenerateRequest(
                    model=self.config.model,
                    prompt=prompt,
                    temperature=0.1,
                    num_ctx=2048,
                )
            )
            import json
            return json.loads(resp.strip())
        except Exception:
            # Fallback heurístico
            return {
                "task_type": "query",
                "complexity": "medium",
                "domain": "general",
                "requires_multimodal": bool(context.get("attachments")),
                "requires_tools": ["search"],
                "suggested_profile": "generalist",
                "estimated_steps": 2,
            }

    async def get_system_status(self) -> dict:
        """Retorna status completo do sistema para Web UI."""
        bee_status = {}
        if self._bee:
            bee_status = {
                "node_id": self._bee.node_id,
                "state": self._bee.state.value,
                "peers": len(self._bee._discovery.get_active_peers()) if self._bee._discovery else 0,
            }
        
        discovery_stats = self._discovery.get_stats() if self._discovery else {}
        profile_stats = self._profiles.get_stats() if self._profiles else {}
        multimodal_stats = self._multimodal.get_stats() if self._multimodal else {}
        orchestrator_stats = self._orchestrator.get_stats() if self._orchestrator else {}
        sprint_stats = self._sprint_planner.get_stats() if self._sprint_planner else {}
        
        return {
            "kernel": {
                "node_id": self.node_id,
                "version": "2.0.0",
                "state": self.state.value,
                "load": self.load,
                "uptime_seconds": 0,  # TODO: implementar
            },
            "bee": bee_status,
            "discovery": discovery_stats,
            "profiles": profile_stats,
            "multimodal": multimodal_stats,
            "orchestrator": orchestrator_stats,
            "sprint": sprint_stats,
            "capabilities": self._get_full_capabilities(),
        }

    async def execute_sprint_task(self, sprint_id: str, task_spec: dict) -> dict:
        """Executa tarefa de sprint conforme especificação EIP."""
        if not self._sprint_planner:
            return {"error": "Sprint planner não inicializado"}
        return await self._sprint_planner.execute_task(sprint_id, task_spec)

    async def create_agent_profile(self, spec: dict) -> dict:
        """Cria novo perfil de agente dinamicamente."""
        if not self._profiles:
            return {"error": "Profile manager não inicializado"}
        return await self._profiles.create_profile(spec)

    # =========================================================================
    # Servidor HTTP Unificado (configurado em start())
    # =========================================================================


async def main() -> int:
    import signal
    import argparse
    
    parser = argparse.ArgumentParser(description="Enxame Kernel Evoluído")
    parser.add_argument("--config", type=Path, help="Arquivo de configuração")
    parser.add_argument("--data-dir", type=Path, help="Diretório de dados")
    parser.add_argument("--host", default="0.0.0.0", help="Host de escuta")
    parser.add_argument("--port", type=int, default=8765, help="Porta HTTP")
    parser.add_argument("--ollama-url", default="http://localhost:11434", help="URL do Ollama")
    parser.add_argument("--model", help="Modelo Ollama")
    parser.add_argument("--allow-web", action="store_true", help="Permitir fallback web")
    parser.add_argument("--log-level", default="INFO", help="Nível de log")
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args)
    kernel = EnxameKernel(config)

    # Cross-platform shutdown handling
    shutdown_event = asyncio.Event()
    
    def _signal_handler():
        shutdown_event.set()
    
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except (NotImplementedError, AttributeError):
            # Windows: signal handlers not supported, rely on KeyboardInterrupt
            pass

    try:
        await kernel.start()
        # Detectar suporte a Unicode no console
        use_emoji = sys.stdout.encoding and 'utf' in sys.stdout.encoding.lower()
        ok = "✅" if use_emoji else "[OK]"
        print(f"\n{ok} Enxame Kernel {config.node_id} ONLINE")
        print(f"   HTTP: http://{config.host}:{config.port}")
        print(f"   Health: http://{config.host}:{config.port}/health")
        print(f"   Status: http://{config.host}:{config.port}/api/v1/status")
        print("Pressione Ctrl+C para parar\n")
        
        # Wait for shutdown signal or KeyboardInterrupt
        await shutdown_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        await kernel.stop()
        print("Enxame Kernel parado.")

    return 0


if __name__ == "__main__":
    import sys
    sys.exit(asyncio.run(main()))