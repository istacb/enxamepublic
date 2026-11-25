#!/usr/bin/env python3
"""
BEE-0001 — Standalone Bee Service
=================================
Uma Abelha autônoma que opera offline-first, descobre peers via mDNS,
e segue a política LOCAL -> ENXAME -> WEB.

Este é o ponto de entrada principal para executar uma Abelha standalone.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import os
import signal
import sys
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

import aiohttp
from core.exp.admin_access import admin_access_allowed
from core.exp.security import EXPSecurity
from core.machine import get_machine_snapshot

from .capabilities.discovery import discover_capabilities
from .capabilities.selector import recommend_model
from .cluster import (
    ClusterMonitor,
    ClusterRole,
    ClusterState,
    GlobalIndex,
    InternetGate,
    InternetPurpose,
    build_global_index,
    elect_roles,
    load_cluster_state,
    save_cluster_state,
    start_monitoring,
    stop_monitoring,
)
from .config import BeeConfig, load_config
from .discovery import BeeDiscoveryService
from .librarian import LocalBeeLibrarian
from .memory import BeeMemory
from .protocol.envelope import BeeEnvelope
from .protocol.handler import BeeProtocolHandler
from .protocol.messages import (
    BeeMessageType,
    BeePeerLost,
    BeeState,
    BeeStateChange,
    BeeVisionRequest,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("bee")


class BeeService:
    """Serviço principal da Abelha - stand-alone, offline-first."""

    def __init__(self, config: BeeConfig) -> None:
        self.config = config
        self.node_id = config.node_id
        self.state = BeeState.STARTING

        self._security = EXPSecurity(config.shared_secret) if config.shared_secret else None
        self._handler = BeeProtocolHandler(
            node_id=self.node_id,
            shared_secret=config.shared_secret,
        )

        self._librarian: LocalBeeLibrarian | None = None
        self._memory: BeeMemory | None = None
        self._discovery: BeeDiscoveryService | None = None

        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._http_session: aiohttp.ClientSession | None = None

        # Chat streaming task store
        self._chat_tasks: dict[str, asyncio.Queue] = {}

        self._register_protocol_handlers()

        # Capacidades descobertas (BEE-0003)
        self._capabilities: dict[str, Any] | None = None

        # Cluster (EIP-0009)
        self.cluster_state: ClusterState | None = None
        self.cluster_role: ClusterRole | None = None
        self._cluster_monitor: ClusterMonitor | None = None
        self._internet_gate: InternetGate | None = None
        self._global_index: GlobalIndex | None = None

    def _register_protocol_handlers(self) -> None:
        """Registra handlers para mensagens do protocolo BEE."""

        self._handler.register_handler(BeeMessageType.HELLO, self._handle_hello)
        self._handler.register_handler(BeeMessageType.HELLO_ACK, self._handle_hello_ack)
        self._handler.register_handler(BeeMessageType.HEARTBEAT, self._handle_heartbeat)
        self._handler.register_handler(BeeMessageType.HEARTBEAT_ACK, self._handle_heartbeat_ack)
        self._handler.register_handler(BeeMessageType.KNOWLEDGE_QUERY, self._handle_knowledge_query)
        self._handler.register_handler(BeeMessageType.RESEARCH_REQUEST, self._handle_research_request)
        self._handler.register_handler(BeeMessageType.MODEL_REQUEST, self._handle_model_request)
        self._handler.register_handler(BeeMessageType.VISION_REQUEST, self._handle_vision_request)
        self._handler.register_handler(BeeMessageType.CAPABILITY_QUERY, self._handle_capability_query)
        self._handler.register_handler(BeeMessageType.STATE_CHANGE, self._handle_state_change)
        self._handler.register_handler(BeeMessageType.PEER_LOST, self._handle_peer_lost)

    async def _process_chat_task(self, task_id: str, prompt: str, queue: asyncio.Queue) -> None:
        """Processa query e envia tokens via queue para SSE com streaming real."""
        try:
            # Enviar evento start
            await queue.put({"event": "start", "task_id": task_id, "node_id": self.node_id, "role": "worker"})

            # Processar query - usa LOCAL -> ENXAME -> WEB -> MODELO
            result = await self.process_query(prompt)
            answer = result.get("answer", "")
            source = result.get("source", "local")
            confidence = result.get("confidence", 0.0)

            # Se a fonte for "model", usar streaming real do Ollama
            if source == "model" and self._librarian:
                system_prompt = (
                    "Você é a Abelha do sistema Enxame. "
                    "Responda em português brasileiro técnico e objetivo. "
                    "Use seu conhecimento de treinamento. "
                    "Se não souber, diga honestamente que não tem informação suficiente."
                )
                async for chunk in self._librarian.generate_stream(prompt, system_prompt=system_prompt, temperature=0.3):
                    await queue.put({"event": "token", "task_id": task_id, "content": chunk})
                    # Sem sleep artificial - backpressure natural do queue
            else:
                # Para outras fontes (local, enxame, web), enviar palavra por palavra sem delay artificial
                words = answer.split()
                for i, word in enumerate(words):
                    token = word + (" " if i < len(words) - 1 else "")
                    await queue.put({"event": "token", "task_id": task_id, "content": token})

            # Enviar evento final
            await queue.put({
                "event": "final",
                "task_id": task_id,
                "content": answer,
                "source": source,
                "confidence": confidence,
                "model": self.config.model,
            })
        except Exception as e:
            logger.error(f"Erro no processamento de chat task {task_id}: {e}")
            await queue.put({"event": "error", "task_id": task_id, "message": str(e)})
        finally:
            # Marcar fim da task
            await queue.put({"event": "end", "task_id": task_id})
            # Limpar task após um tempo
            await asyncio.sleep(60)
            self._chat_tasks.pop(task_id, None)

    async def start(self, *, start_http: bool = True, http_app: web.Application | None = None) -> None:
        """
        Inicializa todos os componentes da Abelha.
        
        Args:
            start_http: Se True, inicia servidor HTTP próprio.
                       Se False, usa http_app fornecido (para integração com EnxameKernel).
            http_app: Aplicação aiohttp externa para adicionar rotas da Abelha.
        """
        logger.info(f"Iniciando Abelha {self.node_id}...")

        # Shared HTTP session for peer communication
        self._http_session = aiohttp.ClientSession()

        # 1. Carregar identidade persistente
        await self._load_identity()

        # 2. Descobrir capacidades (BEE-0003) - hardware, Ollama, capacidades locais
        logger.info("Descobrindo capacidades do sistema...")
        self._capabilities = await discover_capabilities(
            enxame_data_path=str(self.config.data_dir),
            ollama_base_url=self.config.ollama_base_url,
        )

        # Selecionar melhor modelo baseado no hardware (BEE-0003 §9)
        if self._capabilities and self._capabilities.ollama and self._capabilities.ollama.available:
            hw = self._capabilities.hardware
            ollama = self._capabilities.ollama
            recommended = recommend_model(
                available_models=ollama.models,
                ram_gb=hw.ram_total_gb,
                gpu_vram_gb=hw.gpu_vram_gb,
                has_gpu=hw.gpu_available,
            )
            if recommended:
                self.config.model = recommended
                logger.info(f"Modelo recomendado pelo hardware: {recommended}")
            else:
                logger.warning("Nenhum modelo adequado encontrado, usando configuração padrão")

        # 3. Inicializar memória local (SQLite)
        self._memory = BeeMemory(self.config.data_dir / "memory.db")
        await self._memory.initialize()
        logger.info("Memória local inicializada")

        # 4. Inicializar Bibliotecário Local (RAG offline)
        self._librarian = LocalBeeLibrarian(
            data_dir=self.config.data_dir,
            ollama_url=self.config.ollama_base_url,
            model=self.config.model,
            memory=self._memory,
            embedding_model=self.config.embedding_model,
            offline_mode=self.config.offline_mode,
        )
        await self._librarian.initialize()
        logger.info("Bibliotecário local inicializado")

        # 5. Inicializar descoberta de peers (mDNS) com capacidades descobertas
        self._discovery = BeeDiscoveryService(
            node_id=self.node_id,
            host=self.config.host,
            port=self.config.port,
            capabilities=self._get_capabilities_list(),
            models=self._get_models_list(),
            on_peer_found=self._on_peer_discovered,
            on_peer_lost=self._on_peer_lost,
            heartbeat_timeout=300.0,  # 5 min - mDNS handles presence via Added/Removed events
            get_capabilities=self._get_capabilities_list,
            get_models=self._get_models_list,
        )
        await self._discovery.start()
        logger.info("Descoberta mDNS iniciada")

        # 6. Anunciar presença via mDNS usando BeeDiscoveryService (não NodeAnnouncer)
        self._discovery.start_announcement()
        logger.info(f"Anunciando via mDNS em {self.config.host_ip}:{self.config.port}")

        # 7. Inicializar Cluster (EIP-0009) - aguardar descoberta inicial
        await self._initialize_cluster()

        # 8. Servidor HTTP
        self._own_http_server = False
        if start_http:
            if http_app is not None:
                # Modo integração: adicionar rotas da Abelha à app externa
                await self._add_routes_to_app(http_app)
            else:
                # Modo standalone: iniciar servidor próprio
                await self._start_http_server()
                self._own_http_server = True

        # 9. Iniciar loops de background
        self._running = True
        self._tasks = [
            asyncio.create_task(self._heartbeat_loop()),
            asyncio.create_task(self._peer_maintenance_loop()),
            asyncio.create_task(self._load_metrics_loop()),
        ]

        self.state = BeeState.RUNNING
        logger.info(f"Abelha {self.node_id} ONLINE - Estado: RUNNING")

    async def stop(self) -> None:
        """Finaliza graceful da Abelha."""
        logger.info(f"Parando Abelha {self.node_id}...")
        self.state = BeeState.STOPPING
        self._running = False

        # Notificar peers sobre parada
        if self._handler:
            state_change = self._handler.create_state_change(
                new_state=BeeState.STOPPING,
                reason="shutdown",
                estimated_return_seconds=None,
            )
            # Broadcast para peers ativos
            if self._discovery:
                for peer in self._discovery.get_active_peers():
                    state_change.target_node_id = peer.node_id
                    await self._send_to_peer(peer, state_change)

        # Cancelar tasks de background
        for task in self._tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        # Parar monitoramento de cluster
        if self._cluster_monitor:
            await stop_monitoring(self._cluster_monitor)
            self._cluster_monitor = None

        # Parar servidor HTTP próprio (se iniciamos)
        if getattr(self, '_own_http_server', False) and getattr(self, '_http_runner', None):
            await self._http_runner.cleanup()
            self._http_runner = None

        # Parar anúncio mDNS
        if self._discovery:
            self._discovery.stop_announcement()

        # Parar descoberta
        if self._discovery:
            await self._discovery.stop()

        # Fechar bibliotecário
        if self._librarian:
            await self._librarian.close()

        # Fechar memória
        if self._memory:
            await self._memory.close()

        # Fechar sessão HTTP compartilhada
        if self._http_session:
            await self._http_session.close()
            self._http_session = None

        self.state = BeeState.STOPPED
        logger.info(f"Abelha {self.node_id} OFFLINE")

    async def _initialize_cluster(self) -> None:
        """Inicializa cluster: carrega estado, elege papéis se 3+ peers, inicia monitoramento."""
        # Carregar estado persistido
        self.cluster_state = load_cluster_state(self.config.data_dir)

        # Aguardar descoberta inicial de peers (2s)
        await asyncio.sleep(2)

        peers = []
        if self._discovery:
            peers = self._discovery.get_active_peers()

        logger.info(f"Peers descobertos para cluster: {len(peers)}")

        if len(peers) >= 3:
            # Eleger papéis
            self.cluster_state = elect_roles(peers, self.cluster_state)
            self.cluster_role = self.cluster_state.get_role(self.node_id) or ClusterRole.WORKER

            # Determinar se é Worker Artist
            if self.cluster_role == ClusterRole.WORKER and self.node_id in self.cluster_state.artist_workers:
                self.cluster_role = ClusterRole.WORKER_ARTIST

            logger.info(f"Cluster eleito: Juiz={self.cluster_state.juiz_id}, Bib={self.cluster_state.bibliotecario_id}, Guarda={self.cluster_state.guarda_id}, Workers={len(self.cluster_state.workers)}")
            logger.info(f"Meu papel: {self.cluster_role.value}")

            # Salvar estado
            save_cluster_state(self.config.data_dir, self.cluster_state)

            # Inicializar InternetGate
            self._internet_gate = InternetGate(self.cluster_state, self.node_id)

            # Se sou Bibliotecário, construir índice global
            if self.cluster_role == ClusterRole.BIBLIOTECARIO:
                self._global_index = await build_global_index(self, peers, shared_secret=self.config.shared_secret)
                self.cluster_state.global_index = self._global_index.data
                save_cluster_state(self.config.data_dir, self.cluster_state)

            # Iniciar monitoramento de failover
            self._cluster_monitor = await start_monitoring(
                self, self.cluster_state, save_cluster_state, check_interval=60.0
            )
        else:
            logger.info(f"Menos de 3 peers ({len(peers)}), operando como standalone")
            self.cluster_role = ClusterRole.WORKER
            if self.node_id in (self.cluster_state.artist_workers if self.cluster_state else []):
                self.cluster_role = ClusterRole.WORKER_ARTIST

    def _get_capabilities_list(self) -> list[str]:
        """Retorna lista de capabilities da Abelha baseada em descoberta BEE-0003."""
        if not self._capabilities:
            # Fallback básico
            caps = ["rag", "vector_search", "embeddings", "query", "index", "memory"]
        else:
            caps = self._capabilities.to_manifesto_dict().get("capabilities", [])
            # Adicionar capabilities básicas se não estiverem
            for base in ["rag", "vector_search", "embeddings", "query", "index", "memory"]:
                if base not in caps:
                    caps.append(base)

        if self._librarian and self._librarian.has_ocr():
            if "ocr" not in caps:
                caps.append("ocr")
        if self._librarian and self._librarian.has_vision():
            if "vision" not in caps:
                caps.append("vision")
        if self._librarian and self._librarian.has_zim():
            if "zim" not in caps:
                caps.append("zim")
        if self.config.allow_web:
            if "web_fallback" not in caps:
                caps.append("web_fallback")
        return caps

    def _get_models_list(self) -> list[str]:
        """Retorna lista de modelos disponíveis baseada em descoberta BEE-0003."""
        if self._capabilities and self._capabilities.ollama and self._capabilities.ollama.available:
            return self._capabilities.to_manifesto_dict().get("models", [])
        if self._librarian:
            return self._librarian.get_available_models()
        return []

    def _on_peer_discovered(self, peer: DiscoveredPeer) -> None:
        """Callback quando novo peer é descoberto."""
        logger.info(f"Peer descoberto: {peer.node_id} ({peer.role}) em {peer.host}:{peer.port}")

    def _on_peer_lost(self, node_id: str) -> None:
        """Callback quando peer é perdido."""
        logger.warning(f"Peer perdido: {node_id}")

    async def _load_identity(self) -> None:
        """Carrega ou gera identidade persistente."""
        identity_file = self.config.data_dir / "identity.json"
        if identity_file.exists():
            import json
            with open(identity_file) as f:
                data = json.load(f)
            self.node_id = data.get("node_id", self.node_id)
            logger.info(f"Identidade carregada: {self.node_id}")
        else:
            # Identidade já foi gerada no config
            logger.info(f"Nova identidade: {self.node_id}")

    async def _handle_bee_http_message(self, request: web.Request) -> web.Response:
        """Receive a BEE envelope over HTTP (standalone and unified kernel)."""
        from aiohttp import web

        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("BEE envelope must be a JSON object")
            envelope = BeeEnvelope.from_dict(data)
        except (ValueError, TypeError, KeyError, AttributeError):
            return web.json_response({"error": "invalid BEE envelope"}, status=400)

        if envelope.target_node_id not in (None, self.node_id):
            return web.json_response({"error": "wrong target node"}, status=400)
        if not self._handler.verify_envelope(envelope):
            return web.json_response({"error": "invalid BEE signature"}, status=401)

        response = await self._handler.handle_message(envelope)
        if response is None:
            return web.Response(status=204)
        self._handler.sign_envelope(response)
        return web.json_response(response.to_dict())

    async def _start_http_server(self) -> None:
        """Inicia servidor HTTP para API, WebSocket e UI estática."""
        from pathlib import Path

        from aiohttp import web
        from aiohttp.web import Request, Response

        app = web.Application()

        # =========================================================================
        # Registrar todas as rotas ANTES de iniciar o servidor
        # =========================================================================

        # Health check
        async def health(request: Request) -> Response:
            return web.json_response({
                "status": "ok",
                "node_id": self.node_id,
                "state": self.state.value,
                "peers": len(self._discovery.get_active_peers()) if self._discovery else 0,
                "offline_mode": self.config.offline_mode,
            })

        # Machine info endpoint (localhost only)
        async def machine_info(request: Request) -> Response:
            """Retorna snapshot completo do estado da máquina (apenas localhost)."""
            snapshot = await get_machine_snapshot()
            return web.json_response(snapshot.to_dict())

        # Query endpoint (processa LOCAL -> ENXAME -> WEB)
        async def query(request: Request) -> Response:
            try:
                data = await request.json()
                query_text = data.get("query", "").strip()
                if not query_text:
                    return web.json_response({"error": "query required"}, status=400)

                result = await self.process_query(query_text)
                return web.json_response(result)
            except Exception as e:
                logger.error(f"Erro no query: {e}")
                return web.json_response({"error": str(e)}, status=500)

        # Capabilities endpoint
        async def capabilities(request: Request) -> Response:
            return web.json_response({
                "capabilities": self._get_capabilities_list(),
                "models": self._get_models_list(),
                "indexes": ["documents"] if self._librarian else [],
                "load": self._calculate_load(),
            })

        # Peer discovery endpoint
        async def peers(request: Request) -> Response:
            if not self._discovery:
                return web.json_response({"peers": []})
            peers = self._discovery.get_active_peers()
            return web.json_response({"peers": [
                {
                    "node_id": p.node_id,
                    "role": p.role,
                    "host": p.host,
                    "port": p.port,
                    "capabilities": p.capabilities,
                    "models": p.models,
                    "load": p.load,
                    "state": p.state.value,
                }
                for p in peers
            ]})

        # Cluster discover endpoint - returns current mDNS-discovered peers
        async def discover(request: Request) -> Response:
            if not self._discovery:
                return web.json_response({"peers": []})
            peers = self._discovery.get_active_peers()
            return web.json_response({"peers": [
                {
                    "node_id": p.node_id,
                    "role": p.role,
                    "host": p.host,
                    "port": p.port,
                    "capabilities": p.capabilities,
                    "models": p.models,
                    "load": p.load,
                    "state": p.state.value,
                }
                for p in peers
            ]})

        # Status endpoint (para UI)
        async def status(request: Request) -> Response:
            peer_count = len(self._discovery.get_active_peers()) if self._discovery else 0
            ollama_available = False
            try:
                import httpx
                async with httpx.AsyncClient(timeout=2.0) as client:
                    resp = await client.get(f"{self.config.ollama_base_url}/api/tags")
                    ollama_available = resp.status_code == 200
            except Exception:
                pass

            return web.json_response({
                "kernel": "online" if self.state == BeeState.RUNNING else self.state.value,
                "runtime": "online" if self.state == BeeState.RUNNING else self.state.value,
                "bibliotecario": "online" if self._librarian else "offline",
                "ollama": "online" if ollama_available else "offline",
                "peers": peer_count,
                "offline_mode": self.config.offline_mode,
            })

        # File ingestion endpoint
        async def ingest(request: Request) -> Response:
            try:
                # Multipart form data
                reader = await request.multipart()
                file_field = None
                async for field in reader:
                    if field.name == 'file':
                        file_field = field
                        break

                if not file_field:
                    return web.json_response({"error": "file required"}, status=400)

                filename = file_field.filename
                content = await file_field.read()

                if self._librarian:
                    # Salvar arquivo temporário e processar
                    import tempfile
                    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(filename).suffix) as tmp:
                        tmp.write(content)
                        tmp_path = tmp.name

                    try:
                        result = await self._librarian.indexer.index_file(tmp_path)
                        return web.json_response({
                            "success": True,
                            "document_id": result.get("document_id"),
                            "chunks": result.get("chunks", 0),
                            "filename": filename,
                        })
                    finally:
                        import os
                        os.unlink(tmp_path)
                else:
                    return web.json_response({"error": "Librarian not available"}, status=503)

            except Exception as e:
                logger.error(f"Erro no ingest: {e}")
                return web.json_response({"error": str(e)}, status=500)

        app.router.add_get("/health", health)
        app.router.add_get("/api/v1/machine", machine_info)
        app.router.add_get("/api/v1/status", status)
        app.router.add_post("/api/v1/query", query)
        app.router.add_get("/api/v1/capabilities", capabilities)
        app.router.add_get("/api/v1/peers", peers)
        app.router.add_get("/api/cluster/discover", discover)
        app.router.add_post("/api/v1/bee/message", self._handle_bee_http_message)
        app.router.add_post("/api/v1/ingest", ingest)

        # Config endpoints for Web UI Settings modal
        async def get_config(request: Request) -> Response:
            return web.json_response({
                "offline_mode": self.config.offline_mode,
                "allow_web": self.config.allow_web,
                "confidence_threshold": self.config.confidence_threshold_enxame,
                "preferred_model": self.config.model,
            })

        async def set_config(request: Request) -> Response:
            if not admin_access_allowed(
                request.remote, request.headers.get("X-Enxame-Admin-Token"),
                os.getenv("ENXAME_ADMIN_TOKEN"),
            ):
                return web.json_response({"error": "admin access denied"}, status=403)
            try:
                data = await request.json()
                if "offline_mode" in data:
                    self.config.offline_mode = bool(data["offline_mode"])
                if "allow_web" in data:
                    self.config.allow_web = bool(data["allow_web"])
                if "confidence_threshold" in data:
                    self.config.confidence_threshold_enxame = float(data["confidence_threshold"])
                    self.config.confidence_threshold_web = max(0.8, float(data["confidence_threshold"]) + 0.1)
                if "preferred_model" in data:
                    self.config.model = data["preferred_model"]
                # Persist to config file
                self.config.save()
                return web.json_response({"success": True})
            except Exception as e:
                logger.error(f"Erro ao salvar config: {e}")
                return web.json_response({"error": str(e)}, status=500)

        app.router.add_get("/api/v1/config", get_config)
        app.router.add_post("/api/v1/config", set_config)

        # =========================================================================
        # Compatibilidade com Web UI do Enxame (espera endpoints do Kernel completo)
        # =========================================================================

        # /api/status - formato esperado pela sidebar (sempre inclui a máquina local + peers)
        async def api_status(request: Request) -> Response:
            return web.json_response(await self._build_ui_status_payload())

        # /api/cluster/models - formato esperado pela sidebar
        async def api_cluster_models(request: Request) -> Response:
            models_list = self._get_models_list()
            models_data = []
            for model_name in models_list:
                # Tentar obter info do modelo via Ollama
                size_mb = 0
                is_embedding = "embed" in model_name.lower()
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        resp = await client.post(
                            f"{self.config.ollama_base_url}/api/show",
                            json={"name": model_name}
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            size_mb = data.get("details", {}).get("parameter_size", 0)
                            if size_mb == 0:
                                size_mb = data.get("details", {}).get("size", 0) // (1024 * 1024)
                except Exception:
                    # Estimar tamanho pelo nome
                    if ":3b" in model_name: size_mb = 3000
                    elif ":7b" in model_name: size_mb = 7000
                    elif ":1.8b" in model_name: size_mb = 1800
                    elif ":2b" in model_name: size_mb = 2000
                    else: size_mb = 4000

                models_data.append({
                    "name": model_name,
                    "size_mb": size_mb,
                    "is_embedding": is_embedding,
                })

            # Encontrar o melhor (maior não-embedding)
            non_embed = [m for m in models_data if not m["is_embedding"]]
            best = max(non_embed, key=lambda m: m["size_mb"]) if non_embed else None

            return web.json_response({
                "models": models_data,
                "best": best,
            })

        # /api/session - sessão simples sem auth (standalone)
        async def api_session(request: Request) -> Response:
            import secrets
            token = secrets.token_urlsafe(32)
            return web.json_response({"token": token})

        # /api/chat - cria task de chat e retorna task_id
        async def api_chat(request: Request) -> Response:
            try:
                data = await request.json()
                prompt = data.get("prompt", "").strip()
                if not prompt:
                    return web.json_response({"error": "prompt required"}, status=400)

                # Criar task_id e fila para streaming
                task_id = str(uuid.uuid4())
                queue: asyncio.Queue = asyncio.Queue()
                self._chat_tasks[task_id] = queue

                # Iniciar processamento em background
                asyncio.create_task(self._process_chat_task(task_id, prompt, queue))

                return web.json_response({
                    "task_id": task_id,
                })
            except Exception as e:
                logger.error(f"Erro no chat: {e}")
                return web.json_response({"error": str(e)}, status=500)

        # /api/chat/stream/{taskId} - SSE streaming real
        async def api_chat_stream(request: Request) -> Response:
            task_id = request.match_info.get("task_id", "")
            queue = self._chat_tasks.get(task_id)

            if not queue:
                return web.json_response({"error": "task not found"}, status=404)

            async def stream_response():
                try:
                    while True:
                        event = await queue.get()
                        data = f"data: {json.dumps(event)}\n\n".encode()
                        if event.get("event") == "end":
                            yield data
                            break
                        yield data
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.error(f"Erro no SSE stream: {e}")
                    yield f"data: {json.dumps({'event': 'error', 'task_id': task_id, 'message': str(e)})}\n\n".encode()

            return web.Response(
                body=stream_response(),
                content_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",  # Disable nginx buffering
                }
            )

        app.router.add_get("/api/status", api_status)
        app.router.add_get("/api/cluster/models", api_cluster_models)
        app.router.add_post("/api/session", api_session)
        app.router.add_post("/api/chat", api_chat)
        app.router.add_get("/api/chat/stream/{task_id}", api_chat_stream)

        # Servir arquivos estáticos da Web UI
        # __file__ = .../bees/service.py -> parents[1] = .../enxamepublic
        web_dir = Path(__file__).resolve().parents[1] / "web"
        if web_dir.exists():
            # Rota principal para index.html
            async def index_html(request):
                return web.FileResponse(web_dir / "index.html")

            app.router.add_get('/', index_html)
            # Arquivos estáticos na raiz (css, js, etc.) - serve index.html para /
            app.router.add_static('/', web_dir, show_index=False)
            logger.info(f"Servindo Web UI de {web_dir}")
        else:
            logger.warning(f"Pasta web não encontrada: {web_dir}")

        # =========================================================================
        # Iniciar servidor com retry de porta
        # =========================================================================
        # Try to bind to the configured port, with fallback to alternative ports
        max_port_attempts = 10
        base_port = self.config.port
        runner = None
        site = None

        for attempt in range(max_port_attempts):
            port = base_port + attempt
            try:
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, self.config.host, port)
                await site.start()
                # Update config with the actual port used
                if port != base_port:
                    logger.warning(f"Porta {base_port} ocupada, usando porta {port}")
                    self.config.port = port
                break
            except OSError as e:
                if runner:
                    await runner.cleanup()
                    runner = None
                if attempt == max_port_attempts - 1:
                    logger.error(f"Falha ao iniciar servidor HTTP após {max_port_attempts} tentativas: {e}")
                    raise
                logger.warning(f"Porta {port} ocupada, tentando próxima...")
                continue

        logger.info(f"Servidor HTTP iniciado em {self.config.host}:{self.config.port}")

        self._http_runner = runner

    async def _add_routes_to_app(self, app: web.Application) -> None:
        """Adiciona rotas da Abelha a uma aplicação aiohttp externa (para EnxameKernel)."""
        from aiohttp import web
        from aiohttp.web import Request, Response

        # Health check
        async def health(request: Request) -> Response:
            return web.json_response({
                "status": "ok",
                "node_id": self.node_id,
                "state": self.state.value,
                "peers": len(self._discovery.get_active_peers()) if self._discovery else 0,
            })

        # Query endpoint (processa LOCAL -> ENXAME -> WEB)
        async def query(request: Request) -> Response:
            try:
                data = await request.json()
                query_text = data.get("query", "").strip()
                if not query_text:
                    return web.json_response({"error": "query required"}, status=400)

                result = await self.process_query(query_text)
                return web.json_response(result)
            except Exception as e:
                logger.error(f"Erro no query: {e}")
                return web.json_response({"error": str(e)}, status=500)

        # Capabilities endpoint
        async def capabilities(request: Request) -> Response:
            caps = self._get_capabilities_list()
            if self.cluster_state:
                caps.append("cluster")
            return web.json_response({
                "capabilities": caps,
                "models": self._get_models_list(),
                "indexes": ["documents"] if self._librarian else [],
                "load": self._calculate_load(),
            })

        # Cluster status endpoint (EIP-0009)
        async def cluster_status(request: Request) -> Response:
            if not self.cluster_state:
                return web.json_response({
                    "cluster": False,
                    "message": "Operando como standalone (menos de 3 peers)"
                })

            return web.json_response({
                "cluster": True,
                "epoch": self.cluster_state.epoch,
                "my_role": self.cluster_role.value if self.cluster_role else "unknown",
                "roles": {
                    "juiz": self.cluster_state.juiz_id,
                    "bibliotecario": self.cluster_state.bibliotecario_id,
                    "guarda": self.cluster_state.guarda_id,
                    "workers": self.cluster_state.workers,
                    "artist_workers": self.cluster_state.artist_workers,
                },
                "secondary_roles": {
                    k: [r.value for r in v] for k, v in self.cluster_state.secondary_roles.items()
                },
                "juiz_failover_active": self.cluster_state.is_juiz_failover_active(),
                "juiz_failover_elapsed_hours": round(self.cluster_state.get_juiz_failover_elapsed_hours(), 2),
                "global_index_stats": {
                    "domains": len(self.cluster_state.global_index),
                    "entries": sum(len(v) for v in self.cluster_state.global_index.values()),
                },
                "internet_access": [p.value for p in self._internet_gate.get_allowed_purposes()] if self._internet_gate else [],
            })

        # Peer discovery endpoint
        async def peers(request: Request) -> Response:
            if not self._discovery:
                return web.json_response({"peers": []})
            peers = self._discovery.get_active_peers()
            return web.json_response({"peers": [
                {
                    "node_id": p.node_id,
                    "role": p.role,
                    "host": p.host,
                    "port": p.port,
                    "capabilities": p.capabilities,
                    "models": p.models,
                }
                for p in peers
            ]})

        # Cluster discover endpoint - returns current mDNS-discovered peers
        async def discover(request: Request) -> Response:
            if not self._discovery:
                return web.json_response({"peers": []})
            peers = self._discovery.get_active_peers()
            return web.json_response({"peers": [
                {
                    "node_id": p.node_id,
                    "role": p.role,
                    "host": p.host,
                    "port": p.port,
                    "capabilities": p.capabilities,
                    "models": p.models,
                    "load": p.load,
                    "state": p.state.value,
                }
                for p in peers
            ]})

        # Machine info endpoint (localhost only)
        async def machine_info(request: Request) -> Response:
            """Retorna snapshot completo do estado da máquina (apenas localhost)."""
            snapshot = await get_machine_snapshot()
            return web.json_response(snapshot.to_dict())

        app.router.add_get("/health", health)
        app.router.add_get("/api/v1/machine", machine_info)
        app.router.add_post("/api/v1/query", query)
        app.router.add_get("/api/v1/capabilities", capabilities)
        app.router.add_get("/api/v1/cluster", cluster_status)
        app.router.add_get("/api/v1/peers", peers)
        app.router.add_get("/api/cluster/discover", discover)
        app.router.add_post("/api/v1/bee/message", self._handle_bee_http_message)

        # Compatibilidade com Web UI Unificada
        async def api_status(request: Request) -> Response:
            kernel = app.get("enxame_kernel")
            return web.json_response(await self._build_ui_status_payload(kernel=kernel))

        # /api/cluster/models - formato esperado pela sidebar
        async def api_cluster_models(request: Request) -> Response:
            models_list = self._get_models_list()
            models_data = []
            for model_name in models_list:
                size_mb = 0
                is_embedding = "embed" in model_name.lower()
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=1.5) as client:
                        resp = await client.post(
                            f"{self.config.ollama_base_url}/api/show",
                            json={"name": model_name}
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            size_mb = data.get("details", {}).get("size", 0) // (1024 * 1024)
                except Exception:
                    if ":0.5b" in model_name:
                        size_mb = 450
                    elif ":1.5b" in model_name or ":1.8b" in model_name:
                        size_mb = 1500
                    elif ":2b" in model_name:
                        size_mb = 2000
                    elif ":3b" in model_name:
                        size_mb = 3000
                    elif ":7b" in model_name:
                        size_mb = 4700
                    else:
                        size_mb = 3500

                if not size_mb:
                    size_mb = 2000

                models_data.append({
                    "name": model_name,
                    "size_mb": int(size_mb),
                    "is_embedding": is_embedding,
                })

            non_embed = [m for m in models_data if not m["is_embedding"]]
            best = max(non_embed, key=lambda m: m["size_mb"]) if non_embed else None

            return web.json_response({
                "models": models_data,
                "best": best,
            })

        # /api/session - sessão unificada
        async def api_session(request: Request) -> Response:
            import secrets
            token = secrets.token_urlsafe(32)
            return web.json_response({"token": token})

        # /api/chat - enfileira execução com streaming real token-a-token
        async def api_chat(request: Request) -> Response:
            try:
                data = await request.json()
                prompt = (data.get("prompt") or data.get("message") or "").strip()
                if not prompt:
                    return web.json_response({"error": "prompt required"}, status=400)

                kernel = app.get("enxame_kernel")
                if kernel is not None:
                    queued = kernel.enqueue_ui_chat_stream(
                        prompt=prompt,
                        conversation_id=data.get("conversation_id"),
                        forced_profile=data.get("profile"),
                        target_node=data.get("target_node"),
                        client_ip=request.remote or "local",
                    )
                    return web.json_response(queued)

                task_id = str(uuid.uuid4())
                queue: asyncio.Queue = asyncio.Queue()
                self._chat_tasks[task_id] = queue
                asyncio.create_task(self._process_chat_task(task_id, prompt, queue))
                return web.json_response({"task_id": task_id})
            except Exception as e:
                logger.error(f"Erro no chat: {e}")
                return web.json_response({"error": str(e)}, status=500)

        # /api/chat/stream/{task_id} - SSE streaming real (EnxameKernel ou BeeService standalone)
        async def api_chat_stream(request: Request) -> Response:
            task_id = request.match_info.get("task_id", "")
            kernel = app.get("enxame_kernel")
            kernel_queue = kernel._chat_streams.get(task_id) if kernel is not None else None
            queue = kernel_queue or self._chat_tasks.get(task_id)

            if not queue:
                return web.json_response({"error": "task not found"}, status=404)

            resp = web.StreamResponse(
                status=200,
                reason="OK",
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )
            await resp.prepare(request)
            try:
                while True:
                    event = await queue.get()
                    payload = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode()
                    await resp.write(payload)
                    if event.get("event") == "end":
                        break
            except (asyncio.CancelledError, ConnectionResetError):
                pass
            except Exception as e:
                logger.error(f"Erro no SSE stream: {e}")
                err_event = {"event": "error", "task_id": task_id, "message": str(e)}
                err_payload = f"data: {json.dumps(err_event)}\n\n".encode()
                with suppress(Exception):
                    await resp.write(err_payload)
            return resp

        async def api_node_pause(request: Request) -> Response:
            data = await request.json() if request.can_read_body else {}
            paused = bool(data.get("paused", False))
            node_id = request.match_info.get("node_id", self.node_id)
            if node_id == self.node_id:
                self._paused = paused
            return web.json_response({"ok": True, "node_id": node_id, "paused": paused})

        async def api_pause_all(request: Request) -> Response:
            data = await request.json() if request.can_read_body else {}
            paused = bool(data.get("paused", False))
            self._paused = paused
            return web.json_response({"ok": True, "paused": paused})

        app.router.add_get("/api/status", api_status)
        app.router.add_get("/api/cluster/models", api_cluster_models)
        app.router.add_post("/api/session", api_session)
        app.router.add_post("/api/chat", api_chat)
        app.router.add_get("/api/chat/stream/{task_id}", api_chat_stream)
        app.router.add_post("/api/node/{node_id}/pause", api_node_pause)
        app.router.add_post("/api/cluster/pause-all", api_pause_all)

        logger.info("Rotas da Abelha registradas na aplicação externa")

    async def _build_ui_status_payload(self, kernel: Any = None) -> dict[str, Any]:
        """Monta status completo do cluster incluindo SEMPRE a máquina local + peers + Ollama."""
        import psutil

        vm = psutil.virtual_memory()
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        free_ram_gb = round(vm.available / (1024 ** 3), 2)
        total_ram_gb = round(vm.total / (1024 ** 3), 2)

        hw = getattr(kernel, "hardware_profile", None) if kernel is not None else None
        if kernel is not None:
            roles_info = kernel.get_roles_matrix()
        else:
            roles_info = {"local_roles": ["rainha", "worker_general"]}
        local_roles = roles_info.get("local_roles") or ["worker_general"]
        primary_role = local_roles[0] if local_roles else "worker_general"

        orchestrator = getattr(kernel, "_orchestrator", None) if kernel else None
        active_tasks = len(orchestrator._tasks) if orchestrator else 0
        tasks_total = len(orchestrator._execution_history) if orchestrator else 0

        ollama_online = False
        try:
            import httpx
            async with httpx.AsyncClient(timeout=1.2) as client:
                r = await client.get(f"{self.config.ollama_base_url}/api/tags")
                ollama_online = r.status_code == 200
        except Exception:
            ollama_online = False

        local_agent = {
            "node_id": self.node_id,
            "alias": getattr(hw, "machine_alias", self.node_id),
            "is_local": True,
            "paused": bool(getattr(self, "_paused", False)),
            "cluster_role": primary_role,
            "active_roles": local_roles,
            "cpu_pct": cpu_pct,
            "free_ram_gb": free_ram_gb,
            "ram_total_gb": total_ram_gb,
            "cpu_model": getattr(hw, "cpu_model", ""),
            "cores_physical": getattr(
                hw, "cores_physical", psutil.cpu_count(logical=False) or 1
            ),
            "hardware_tier": getattr(hw, "tier", "padrao"),
            "hardware_tier_label": getattr(hw, "tier_label", "CPU Padrão"),
            "pacing_notice": getattr(hw, "pacing_notice", ""),
            "est_tokens_per_sec": getattr(hw, "est_tokens_per_sec", 10.0),
            "est_image_seconds": getattr(hw, "est_image_seconds", 45),
            "active_tasks": active_tasks,
            "max_concurrency": 2 if getattr(hw, "tier", "") == "legado" else 4,
            "models": self._get_models_list(),
        }

        agents = [local_agent]
        if self._discovery:
            for p in self._discovery.get_active_peers():
                agents.append({
                    "node_id": p.node_id,
                    "alias": p.node_id,
                    "is_local": False,
                    "paused": False,
                    "cluster_role": p.role or "worker_general",
                    "active_roles": [p.role or "worker_general"],
                    "cpu_pct": round((p.load or 0.0) * 100.0, 1),
                    "free_ram_gb": 8.0,
                    "ram_total_gb": 16.0,
                    "hardware_tier": "padrao",
                    "hardware_tier_label": "Peer LAN",
                    "active_tasks": 0,
                    "max_concurrency": 4,
                    "models": p.models,
                })

        return {
            "agents": agents,
            "tasks_total": tasks_total,
            "node": self.node_id,
            "alias": local_agent["alias"],
            "ollama_online": ollama_online,
            "offline_mode": self.config.offline_mode,
            "allow_web": self.config.allow_web,
            "hardware": hw.to_dict() if hw else {},
            "rag_documents": kernel.rag_engine.get_stats()["documents"] if kernel else 0,
            "guardian_stats": kernel.store.get_guardian_stats() if kernel else {},
        }

    def _calculate_load(self) -> float:
        """Calcula carga atual da Abelha (0.0 a 1.0)."""
        import psutil
        cpu = psutil.cpu_percent(interval=0.1) / 100.0
        mem = psutil.virtual_memory().percent / 100.0
        return (cpu + mem) / 2.0

    # =========================================================================
    # Handlers do Protocolo BEE
    # =========================================================================

    async def _handle_hello(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para HELLO - handshake inicial."""
        import secrets

        from .protocol.messages import BeeHello, BeeHelloAck, BeeIdentity, BeeManifesto

        hello = BeeHello.from_dict(envelope.payload)
        logger.info(f"HELLO recebido de {hello.identity.node_id}")

        # Gerar nonce para resposta
        nonce = secrets.token_urlsafe(16)

        # Criar nosso manifesto
        manifesto = BeeManifesto(
            capabilities=self._get_capabilities_list(),
            models=self._get_models_list(),
            indexes=["documents"] if self._librarian else [],
            load=self._calculate_load(),
            uptime_seconds=int(asyncio.get_event_loop().time()),
            version="1.0.0",
        )

        hello_ack = BeeHelloAck(
            identity=BeeIdentity(node_id=self.node_id, protocol_version="1.0"),
            manifesto=manifesto,
            nonce=nonce,
            echo_nonce=hello.nonce,
        )

        return self._handler.create_hello_ack(
            target_node_id=envelope.source_node_id,
            manifesto=manifesto,
            nonce=nonce,
            echo_nonce=hello.nonce,
            correlation_id=envelope.correlation_id or envelope.msg_id,
        )

    async def _handle_hello_ack(self, envelope: BeeEnvelope) -> BeeEnvelope | None:
        """Handler para HELLO_ACK - resposta do handshake."""
        from .protocol.messages import BeeHelloAck
        hello_ack = BeeHelloAck.from_dict(envelope.payload)
        logger.info(f"HELLO_ACK recebido de {hello_ack.identity.node_id}")
        # Armazenar manifesto do peer
        if self._discovery:
            await self._discovery.update_peer_manifesto(envelope.source_node_id, hello_ack.manifesto)
        return None

    async def _handle_heartbeat(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para HEARTBEAT."""
        from .protocol.messages import BeeHeartbeat
        heartbeat = BeeHeartbeat.from_dict(envelope.payload)

        if self._discovery:
            await self._discovery.update_peer_heartbeat(
                envelope.source_node_id,
                heartbeat.state,
                heartbeat.load,
                heartbeat.sequence,
            )

        return self._handler.create_heartbeat_ack(
            target_node_id=envelope.source_node_id,
            ack_sequence=heartbeat.sequence,
            load=self._calculate_load(),
        )

    async def _handle_heartbeat_ack(self, envelope: BeeEnvelope) -> BeeEnvelope | None:
        """Handler para HEARTBEAT_ACK."""
        from .protocol.messages import BeeHeartbeatAck
        ack = BeeHeartbeatAck.from_dict(envelope.payload)
        if self._discovery:
            await self._discovery.confirm_heartbeat(envelope.source_node_id, ack.ack_sequence)
        return None

    async def _handle_knowledge_query(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para KNOWLEDGE_QUERY - consulta leve de conhecimento."""
        from .protocol.messages import BeeKnowledgeQuery
        query = BeeKnowledgeQuery.from_dict(envelope.payload)

        has_knowledge = False
        confidence = 0.0
        document_count = 0
        topics = []

        if self._librarian:
            # Verificação rápida sem RAG completo
            result = await self._librarian.quick_knowledge_check(query.subject, query.keywords)
            has_knowledge = result.get("has_knowledge", False)
            confidence = result.get("confidence", 0.0)
            document_count = result.get("document_count", 0)
            topics = result.get("topics", [])

        return self._handler.create_knowledge_response(
            target_node_id=envelope.source_node_id,
            query_id=query.query_id,
            has_knowledge=has_knowledge,
            confidence=confidence,
            document_count=document_count,
            topics=topics,
            correlation_id=envelope.correlation_id,
        )

    async def _handle_research_request(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para RESEARCH_REQUEST - pesquisa completa com RAG."""
        from .protocol.messages import BeeResearchRequest, ResearchResultItem
        request = BeeResearchRequest.from_dict(envelope.payload)

        results = []
        if self._librarian:
            search_result = await self._librarian.search(request.query, request.max_results)
            for item in search_result.get("results", []):
                results.append(ResearchResultItem(
                    content=item.get("content", ""),
                    source=item.get("source"),
                    confidence=item.get("confidence", 0.0),
                    page=item.get("page"),
                    metadata=item.get("metadata", {}),
                ))

        return self._handler.create_research_result(
            target_node_id=envelope.source_node_id,
            request_id=request.request_id,
            results=results,
            total_results=len(results),
            processing_time_ms=search_result.get("latency_ms", 0) if "search_result" in locals() else 0,
            model_used=self.config.model,
            correlation_id=envelope.correlation_id,
        )

    async def _handle_model_request(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para MODEL_REQUEST - inferência usando modelo local."""
        from .protocol.messages import BeeModelRequest
        request = BeeModelRequest.from_dict(envelope.payload)

        generation = ""
        if self._librarian:
            result = await self._librarian.generate(
                request.prompt,
                request.system_prompt,
                request.max_tokens,
                request.temperature,
            )
            generation = result.get("generation", "")

        return self._handler.create_model_response(
            target_node_id=envelope.source_node_id,
            request_id=request.request_id,
            generation=generation,
            model_used=self.config.model,
            correlation_id=envelope.correlation_id,
        )

    async def _handle_vision_request(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para VISION_REQUEST - análise de imagem usando modelo de visão."""
        request = BeeVisionRequest.from_dict(envelope.payload)

        description = ""
        model_used = None
        error = None
        processing_time_ms = 0

        if self._librarian:
            import time
            start = time.perf_counter()
            try:
                image_bytes = base64.b64decode(request.image_base64)
                if request.structured_output:
                    result = await self._librarian.analyze_image_with_structured_output(image_bytes)
                else:
                    result = await self._librarian.analyze_image(
                        image_bytes,
                        request.prompt,
                        request.system_prompt,
                    )
                description = result.get("description", "")
                model_used = result.get("model")
                error = result.get("error")
            except Exception as e:
                error = str(e)
                logger.error(f"Erro na visão: {e}")
            processing_time_ms = int((time.perf_counter() - start) * 1000)

        return self._handler.create_vision_response(
            target_node_id=envelope.source_node_id,
            request_id=request.request_id,
            description=description,
            model_used=model_used,
            processing_time_ms=processing_time_ms,
            error=error,
            correlation_id=envelope.correlation_id,
        )

    async def _handle_capability_query(self, envelope: BeeEnvelope) -> BeeEnvelope:
        """Handler para CAPABILITY_QUERY."""
        from .protocol.messages import BeeCapabilityQuery
        query = BeeCapabilityQuery.from_dict(envelope.payload)

        has_cap = query.capability in self._get_capabilities_list()

        return self._handler.create_capability_response(
            target_node_id=envelope.source_node_id,
            has_capability=has_cap,
            confidence=1.0 if has_cap else 0.0,
            document_count=0,
            correlation_id=envelope.correlation_id,
        )

    async def _handle_state_change(self, envelope: BeeEnvelope) -> BeeEnvelope | None:
        """Handler para STATE_CHANGE - notificação de mudança de estado de peer."""
        from .protocol.messages import BeeState
        state_change = BeeStateChange.from_dict(envelope.payload)
        logger.info(f"Peer {state_change.node_id} mudou para estado: {state_change.new_state.value} - {state_change.reason}")

        # Atualizar peer no discovery
        if self._discovery and state_change.node_id in self._discovery._peers:
            peer = self._discovery._peers[state_change.node_id]
            peer.state = state_change.new_state
            if state_change.new_state == BeeState.STOPPING:
                # Peer vai parar, remover após timeout estimado
                pass

        # Cluster-specific handling (EIP-0009)
        if self.cluster_state and state_change.reason in ("juiz_failover", "juiz_restored", "new_election"):
            if state_change.reason == "juiz_failover":
                logger.warning(f"Failover de Juiz detectado: {state_change.node_id} assumiu")
                # Atualizar estado local se necessário
            elif state_change.reason == "juiz_restored":
                logger.info(f"Juiz original restaurado: {state_change.node_id}")
            elif state_change.reason == "new_election":
                logger.info("Nova eleição no cluster detectada")
                # Forçar re-eleição local na próxima verificação
                self.cluster_state.epoch = 0  # Marcar para re-eleição

        return None

    async def _handle_peer_lost(self, envelope: BeeEnvelope) -> BeeEnvelope | None:
        """Handler para PEER_LOST - notificação de peer perdido."""
        peer_lost = BeePeerLost.from_dict(envelope.payload)
        logger.warning(f"Peer perdido notificado: {peer_lost.node_id} - {peer_lost.reason}")

        # Remover peer do discovery se estiver lá
        if self._discovery:
            self._discovery._remove_peer(peer_lost.node_id)
        return None

    # =========================================================================
    # Loops de Background
    # =========================================================================

    async def _heartbeat_loop(self) -> None:
        """Envia heartbeats periódicos para peers ativos."""
        while self._running:
            try:
                if self._discovery:
                    peers = self._discovery.get_active_peers()
                    load = self._calculate_load()
                    for peer in peers:
                        envelope = self._handler.create_heartbeat()
                        # Atualizar load no heartbeat
                        envelope.payload["load"] = load
                        await self._send_to_peer(peer, envelope)
            except Exception as e:
                logger.error(f"Erro no heartbeat loop: {e}")
            await asyncio.sleep(self.config.heartbeat_interval)

    async def _peer_maintenance_loop(self) -> None:
        """Mantém lista de peers ativos, remove inativos."""
        while self._running:
            try:
                if self._discovery:
                    await self._discovery.cleanup_stale_peers()
            except Exception as e:
                logger.error(f"Erro no peer maintenance: {e}")
            await asyncio.sleep(30)

    async def _load_metrics_loop(self) -> None:
        """Atualiza métricas de carga e reanuncia via mDNS."""
        while self._running:
            try:
                load = self._calculate_load()
                # Atualizar anúncio mDNS com nova carga via BeeDiscoveryService
                if self._discovery:
                    self._discovery.update_announcement(load, self.state)
            except Exception as e:
                logger.error(f"Erro no load metrics: {e}")
            await asyncio.sleep(60)

    async def _send_to_peer(self, peer: DiscoveredPeer, envelope: BeeEnvelope) -> None:
        """Envia envelope para peer via HTTP."""
        if not self._http_session:
            return
        try:
            url = f"http://{peer.host}:{peer.port}/api/v1/bee/message"
            self._handler.sign_envelope(envelope)
            async with self._http_session.post(url, json=envelope.to_dict(), timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    response_envelope = BeeEnvelope.from_dict(data)
                    if (response_envelope.source_node_id == peer.node_id
                            and self._handler.verify_envelope(response_envelope)):
                        self._handler.complete_pending_request(envelope.correlation_id or envelope.msg_id, response_envelope)
        except Exception as e:
            logger.debug(f"Falha ao enviar para {peer.node_id}: {e}")

    # =========================================================================
    # Pipeline de Query: LOCAL -> ENXAME -> WEB
    # =========================================================================

    async def process_query(self, query: str) -> dict[str, Any]:
        """
        Processa query seguindo a política LOCAL -> ENXAME -> WEB -> MODELO (com cluster).
        
        Returns:
            dict com answer, source, confidence, metadata
        """
        logger.info(f"Processando query: {query[:100]}...")

        # 1. LOCAL - Memória semântica + RAG local
        local_result = await self._query_local(query)
        if local_result["confidence"] >= self.config.confidence_threshold_enxame:
            return {"answer": local_result["answer"], "source": "local", **local_result}

        # 2. ENXAME - Consultar peers se disponíveis
        if self._discovery and self._discovery.get_active_peers():
            enxame_result = await self._query_enxame(query)
            if enxame_result["confidence"] >= self.config.confidence_threshold_web:
                return {"answer": enxame_result["answer"], "source": "enxame", **enxame_result}

        # 3. WEB - Fallback se habilitado E papel permite (EIP-0009)
        if self.config.allow_web and self._librarian and self._internet_gate:
            if self._internet_gate.can_access(InternetPurpose.BIBLIOTECARIO_FALLBACK):
                web_result = await self._librarian.search_web(query)
                return {"answer": web_result.get("answer", ""), "source": "web", **web_result}
            else:
                logger.debug(f"Node {self.node_id} sem permissão de acesso à internet para fallback")

        # 4. MODELO - Usar conhecimento próprio do modelo (offline-first: sem internet, mas com modelo)
        if self._librarian:
            logger.info("Nenhuma fonte local/enxame/web encontrou resposta. Usando conhecimento próprio do modelo...")
            model_result = await self._librarian.generate(
                prompt=query,
                system_prompt=(
                    "Você é a Abelha do sistema Enxame. "
                    "Responda em português brasileiro técnico e objetivo. "
                    "Use seu conhecimento de treinamento. "
                    "Se não souber, diga honestamente que não tem informação suficiente."
                ),
                temperature=0.3,
                max_tokens=1000,
            )
            generation = model_result.get("generation", "").strip()
            if generation and not generation.lower().startswith("erro"):
                return {
                    "answer": generation,
                    "source": "model",
                    "confidence": 0.6,  # Confiança média para conhecimento do modelo
                    "model": model_result.get("model", self.config.model),
                }

        # Fallback final: melhor resultado disponível
        return {
            "answer": local_result.get("answer", "Não encontrei informação relevante."),
            "source": "local",
            "confidence": local_result.get("confidence", 0.0),
            "fallback": True,
        }

    async def _query_local(self, query: str) -> dict[str, Any]:
        """Consulta fontes locais: memória + RAG."""
        # 1. Memória semântica (synchronous)
        if self._memory:
            mem_result = self._memory.search_semantic(query)
            if mem_result and mem_result.get("confidence", 0) > 0.8:
                return {"answer": mem_result["response"], "confidence": mem_result["confidence"], "source_type": "memory"}

        # 2. RAG local via Bibliotecário
        if self._librarian:
            result = await self._librarian.search(query)
            return {
                "answer": result.get("answer", ""),
                "confidence": result.get("confidence", 0.0),
                "source_type": "rag",
                "metadata": result.get("metadata", {}),
            }

        return {"answer": "", "confidence": 0.0, "source_type": "none"}

    async def _query_enxame(self, query: str) -> dict[str, Any]:
        """Consulta peers via protocolo BEE usando índice global do Bibliotecário."""
        if not self._discovery:
            return {"answer": "", "confidence": 0.0}

        peers = self._discovery.get_active_peers()
        if not peers:
            return {"answer": "", "confidence": 0.0}

        # 1. Se temos índice global (sou Bibliotecário ou recebi do Bibliotecário), usar para rotear
        target_peers = []
        if self._global_index:
            target_peers = self._global_index.get_peers_for_subject(query, min_confidence=0.5)
            target_peer_ids = [pk.peer_id for pk in target_peers]
            # Filtrar peers ativos
            target_peers = [p for p in peers if p.node_id in target_peer_ids]
            logger.debug(f"Roteando via índice global: {len(target_peers)} peers alvo para '{query}'")
        elif self.cluster_state and self.cluster_state.bibliotecario_id:
            # Consultar Bibliotecário para saber onde buscar
            bib_peer = next((p for p in peers if p.node_id == self.cluster_state.bibliotecario_id), None)
            if bib_peer:
                from .cluster.global_index import query_bibliotecario_where
                target_ids = await query_bibliotecario_where(bib_peer, query, self._global_index, shared_secret=self.config.shared_secret)
                target_peers = [p for p in peers if p.node_id in target_ids]
                logger.debug(f"Roteando via Bibliotecário: {len(target_peers)} peers alvo para '{query}'")

        # Se não temos roteamento, consultar todos
        if not target_peers:
            target_peers = peers

        # 2. KNOWLEDGE_QUERY para filtrar peers relevantes
        best_peer = None
        best_confidence = 0.0

        for peer in target_peers:
            envelope = self._handler.create_knowledge_query(
                target_node_id=peer.node_id,
                subject=query,
                timeout_ms=2000,
            )
            try:
                response = await self._send_with_response(envelope, peer, timeout_ms=3000)
                if response and response.msg_type == BeeMessageType.KNOWLEDGE_RESPONSE:
                    from .protocol.messages import BeeKnowledgeResponse
                    kq_resp = BeeKnowledgeResponse.from_dict(response.payload)
                    if kq_resp.has_knowledge and kq_resp.confidence > best_confidence:
                        best_confidence = kq_resp.confidence
                        best_peer = peer
            except Exception as e:
                logger.debug(f"Erro consultando peer {peer.node_id}: {e}")
                continue

        # 3. Se encontrou peer relevante, fazer RESEARCH_REQUEST
        if best_peer:
            envelope = self._handler.create_research_request(
                target_node_id=best_peer.node_id,
                query=query,
            )
            try:
                response = await self._send_with_response(envelope, best_peer, timeout_ms=35000)
                if response and response.msg_type == BeeMessageType.RESEARCH_RESULT:
                    from .protocol.messages import BeeResearchResult
                    rr = BeeResearchResult.from_dict(response.payload)
                    if rr.results:
                        answer_parts = [r.content for r in rr.results[:3]]
                        return {
                            "answer": "\n\n".join(answer_parts),
                            "confidence": 0.85,
                            "source": "enxame",
                            "peer": best_peer.node_id,
                            "metadata": {
                                "total_results": rr.total_results,
                                "processing_time_ms": rr.processing_time_ms,
                                "model_used": rr.model_used,
                            },
                        }
            except Exception as e:
                logger.debug(f"Erro em research request para {best_peer.node_id}: {e}")

        return {"answer": "", "confidence": best_confidence}

    async def _send_with_response(self, envelope: BeeEnvelope, peer: DiscoveredPeer, timeout_ms: int = 5000) -> BeeEnvelope | None:
        """Envia envelope para peer e aguarda resposta via HTTP/WebSocket."""
        if not self._http_session:
            return None
        try:
            url = f"http://{peer.host}:{peer.port}/api/v1/bee/message"
            self._handler.sign_envelope(envelope)
            async with self._http_session.post(
                url,
                json=envelope.to_dict(),
                timeout=aiohttp.ClientTimeout(total=timeout_ms / 1000)
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    reply = BeeEnvelope.from_dict(data)
                    if (reply.source_node_id == peer.node_id
                            and reply.target_node_id in (None, self.node_id)
                            and self._handler.verify_envelope(reply)):
                        return reply
        except Exception as e:
            logger.debug(f"Falha ao enviar para {peer.node_id}: {e}")
        return None


async def main() -> int:
    parser = argparse.ArgumentParser(description="ENXAME Bee - Abelha Standalone")
    parser.add_argument("--config", type=Path, help="Arquivo de configuração")
    parser.add_argument("--data-dir", type=Path, help="Diretório de dados")
    parser.add_argument("--host", default="0.0.0.0", help="Host de escuta")
    parser.add_argument("--port", type=int, default=8765, help="Porta HTTP")
    parser.add_argument("--ollama-url", default="http://localhost:11434", help="URL do Ollama")
    parser.add_argument("--model", help="Modelo Ollama a usar")
    parser.add_argument("--allow-web", action="store_true", help="Permitir fallback web")
    parser.add_argument("--shared-secret", help="Segredo compartilhado para HMAC")
    parser.add_argument("--log-level", default="INFO", help="Nível de log")
    args = parser.parse_args()

    logging.getLogger().setLevel(args.log_level)

    # Carregar configuração
    config = load_config(args)

    # Criar e iniciar serviço
    bee = BeeService(config)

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
        await bee.start()
        print(f"\nAbelha {config.node_id} ONLINE em http://{config.host}:{config.port}")
        print("Pressione Ctrl+C para parar\n")

        # Wait for shutdown signal or KeyboardInterrupt
        await shutdown_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        await bee.stop()
        print("Abelha parada.")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
