from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx


class OllamaError(Exception):
    """Erro de comunicação com Ollama."""


@dataclass(slots=True)
class OllamaGenerateRequest:
    model: str
    prompt: str
    temperature: float = 0.2
    num_ctx: int = 4096
    stream: bool = False
    images: list[str] | None = None
    num_thread: int | None = None
    keep_alive: str = "30m"


@dataclass(slots=True)
class OllamaChatRequest:
    model: str
    messages: list[dict[str, Any]]
    temperature: float = 0.3
    num_ctx: int = 4096
    num_thread: int | None = None
    keep_alive: str = "30m"


@dataclass(slots=True)
class OllamaModel:
    name: str
    size_mb: float
    digest: str | None = None


# Modelos leves, ordenados do menor para o maior. Cada qualificado para um
# patamar de hardware; o primeiro que cabe na máquina é o recomendado.
LIGHT_MODELS: list[tuple[str, float, float]] = [
    # (nome, ram_min_gb, vram_min_gb)
    ('tinyllama:1.1b', 2.0, 0.0),
    ('qwen2.5:0.5b', 2.0, 0.0),
    ('qwen2.5:1.5b', 4.0, 0.0),
    ('llama3.2:1b', 4.0, 0.0),
    ('qwen2.5:3b', 8.0, 0.0),
    ('llama3.2:3b', 8.0, 0.0),
    ('qwen2.5:7b', 16.0, 0.0),
    ('llama3.1:8b', 16.0, 4.0),
]


class OllamaClient:
    def __init__(self, base_url: str, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        """Retorna client com connection pooling (por instância)."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=self.timeout, write=30.0, pool=5.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=5, keepalive_expiry=30.0),
                http2=True,
            )
        return self._client

    async def close(self) -> None:
        """Fecha o client HTTP."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def close(self) -> None:
        """Fecha client próprio se houver; shared client gerenciado globalmente."""
        if self._own_client is not None:
            await self._own_client.aclose()
            self._own_client = None

    @classmethod
    async def close_shared(cls) -> None:
        """Fecha client compartido (chamar no shutdown da app)."""
        if cls._shared_client is not None:
            await cls._shared_client.aclose()
            cls._shared_client = None

    # ponytail: nenhuma whitelist. O nó usa o que estiver instalado.
    # Ceiling: não baixa modelos sozinho — apenas recomenda. O auto-download
    # é tratado em ensure_model() com proteção contra re-download desnecessário.

    async def health(self) -> bool:
        client = await self._get_client()
        try:
            resp = await client.get(f'{self.base_url}/api/tags', timeout=10.0)
            return resp.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[OllamaModel]:
        client = await self._get_client()
        try:
            resp = await client.get(f'{self.base_url}/api/tags', timeout=10.0)
            if resp.status_code != 200:
                return []
            data: dict[str, Any] = resp.json()
        except Exception:
            return []
        models: list[OllamaModel] = []
        for m in data.get('models', []):
            name = str(m.get('name', ''))
            size = float(m.get('size', 0)) / (1024 * 1024)
            models.append(OllamaModel(name=name, size_mb=size, digest=m.get('digest')))
        return models

    async def _loaded_models(self) -> list[str]:
        client = await self._get_client()
        try:
            resp = await client.get(f'{self.base_url}/api/ps', timeout=10.0)
            if resp.status_code != 200:
                return []
            data: dict[str, Any] = resp.json()
            return [str(m.get('name', '')) for m in data.get('models', [])]
        except Exception:
            return []

    async def select_best_model(self) -> str | None:
        """Escolhe o maior modelo já instalado. Não baixa nada."""
        models = await self.list_models()
        if not models:
            return None
        loaded = await self._loaded_models()
        candidates = [m for m in models if m.name in loaded] or models
        best = max(candidates, key=lambda m: m.size_mb)
        return best.name

    def _model_family(self, name: str) -> str:
        n = name.lower().split(':')[0]
        return n

    def _recommend_for_hardware(self, ram_gb: float, vram_gb: float) -> str | None:
        """Escolhe o menor modelo que cabe no hardware (mais capaz que caiba)."""
        candidates = [
            m for m in LIGHT_MODELS
            if m[1] <= ram_gb and m[2] <= vram_gb
        ]
        if not candidates:
            return LIGHT_MODELS[0][0] if LIGHT_MODELS else None
        # Retorna o maior que cabe (mais capaz dentro do limite).
        return max(candidates, key=lambda m: m[1])[0]

    async def ensure_model(self, ram_gb: float, vram_gb: float) -> str | None:
        """Garante que haja um modelo adequado ao hardware.

        - Se já houver modelo instalado igual ou superior ao recomendado, não
          baixa nada (usa o que existe).
        - Se não houver nada adequado, baixa o recomendado para o hardware.
        """
        installed = await self.list_models()
        recommended = self._recommend_for_hardware(ram_gb, vram_gb)
        if not recommended:
            return None

        # Compare model variants by catalog order, not disk MB versus minimum RAM GB.
        # A 0.5b model must never satisfy a recommendation for a 7b model.
        rec_family = self._model_family(recommended)
        order = {name: i for i, (name, _, _) in enumerate(LIGHT_MODELS)}
        rec_rank = order[recommended]
        for m in installed:
            if (self._model_family(m.name) == rec_family
                    and order.get(m.name, -1) >= rec_rank):
                return m.name

        # Baixa o recomendado.
        try:
            await self.pull(recommended)
        except OllamaError:
            return None
        return recommended

    async def generate(self, req: OllamaGenerateRequest) -> str:
        client = await self._get_client()

        options: dict[str, Any] = {
            'temperature': req.temperature,
            'num_ctx': req.num_ctx,
        }
        if req.num_thread is not None and req.num_thread > 0:
            options['num_thread'] = req.num_thread

        payload: dict[str, Any] = {
            'model': req.model,
            'prompt': req.prompt,
            'stream': req.stream,
            'keep_alive': req.keep_alive,
            'options': options,
        }
        if req.images is not None:
            payload['images'] = req.images
        try:
            # Try with timeout (real httpx client); fallback for mocks without timeout support
            try:
                resp = await client.post(f'{self.base_url}/api/generate', json=payload, timeout=self.timeout)
            except TypeError:
                resp = await client.post(f'{self.base_url}/api/generate', json=payload)
            if resp.status_code != 200:
                raise OllamaError(f'Falha Ollama: HTTP {resp.status_code} - {resp.text}')
            data: dict[str, Any] = resp.json()
            return str(data.get('response', '')).strip()
        except httpx.TimeoutException as e:
            raise OllamaError(f'Timeout ao gerar: {e}') from e
        except httpx.RequestError as e:
            raise OllamaError(f'Erro de rede: {e}') from e

    async def generate_stream(self, req: OllamaGenerateRequest):
        """Gera resposta com streaming real do Ollama.
        
        Yields:
            str: chunks de texto conforme chegam do modelo.
        """
        client = await self._get_client()

        payload = {
            'model': req.model,
            'prompt': req.prompt,
            'stream': True,
            'options': {
                'temperature': req.temperature,
                'num_ctx': req.num_ctx,
            },
        }
        if req.images is not None:
            payload['images'] = req.images
        try:
            async with client.stream(
                'POST',
                f'{self.base_url}/api/generate',
                json=payload,
                timeout=httpx.Timeout(connect=10.0, read=self.timeout, write=30.0, pool=5.0)
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise OllamaError(f'Falha Ollama: HTTP {resp.status_code} - {body.decode()}')
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        chunk = data.get('response', '')
                        if chunk:
                            yield chunk
                        if data.get('done', False):
                            break
                    except json.JSONDecodeError:
                        continue
        except httpx.TimeoutException as e:
            raise OllamaError(f'Timeout ao gerar: {e}') from e
        except httpx.RequestError as e:
            raise OllamaError(f'Erro de rede: {e}') from e

    async def chat(self, req: OllamaChatRequest) -> str:
        """Executa `/api/chat` multi-turno mantendo o modelo aquecido na RAM (`keep_alive`)."""
        import httpx

        options: dict[str, Any] = {
            'temperature': req.temperature,
            'num_ctx': req.num_ctx,
        }
        if req.num_thread is not None and req.num_thread > 0:
            options['num_thread'] = req.num_thread

        payload: dict[str, Any] = {
            'model': req.model,
            'messages': req.messages,
            'stream': False,
            'keep_alive': req.keep_alive,
            'options': options,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(f'{self.base_url}/api/chat', json=payload)
            if resp.status_code != 200:
                raise OllamaError(f'Falha Ollama chat: HTTP {resp.status_code} - {resp.text}')
            data: dict[str, Any] = resp.json()
            msg = data.get('message') or {}
            return str(msg.get('content', '')).strip()

    async def chat_stream(self, req: OllamaChatRequest):
        """Faz streaming real token-a-token via `/api/chat` em CPU com baixa latência percebida."""
        import json as _json
        import httpx

        options: dict[str, Any] = {
            'temperature': req.temperature,
            'num_ctx': req.num_ctx,
        }
        if req.num_thread is not None and req.num_thread > 0:
            options['num_thread'] = req.num_thread

        payload: dict[str, Any] = {
            'model': req.model,
            'messages': req.messages,
            'stream': True,
            'keep_alive': req.keep_alive,
            'options': options,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            async with client.stream('POST', f'{self.base_url}/api/chat', json=payload) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    raise OllamaError(
                        f"Falha Ollama stream: HTTP {resp.status_code} - {body.decode('utf-8', errors='replace')}"
                    )
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    try:
                        chunk = _json.loads(line)
                    except Exception:
                        continue
                    token = (chunk.get('message') or {}).get('content', '')
                    if token:
                        yield token
                    if chunk.get('done'):
                        break

    async def warmup(self, model: str, num_thread: int | None = None) -> bool:
        """Carrega os pesos do modelo na RAM em background sem gerar tokens."""
        import httpx

        options: dict[str, Any] = {'num_predict': 0}
        if num_thread:
            options['num_thread'] = num_thread
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                r = await client.post(
                    f'{self.base_url}/api/generate',
                    json={'model': model, 'prompt': '', 'keep_alive': '30m', 'options': options},
                )
                return r.status_code == 200
        except Exception:
            return False

    async def pull(self, model: str) -> dict[str, Any]:
        client = await self._get_client()
        try:
            # Pull pode demorar muito; usa timeout estendido só para este request
            pull_timeout = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=5.0)
            try:
                resp = await client.post(
                    f'{self.base_url}/api/pull',
                    json={'model': model, 'stream': False},
                    timeout=pull_timeout
                )
            except Exception:
                # Fallback para mocks/testes que não aceitam timeout
                resp = await client.post(
                    f'{self.base_url}/api/pull',
                    json={'model': model, 'stream': False}
                )
            if resp.status_code != 200:
                raise OllamaError(f'Falha ao baixar modelo {model}: {resp.text}')
            return resp.json()
        except httpx.TimeoutException as e:
            raise OllamaError(f'Timeout ao baixar modelo {model}: {e}') from e
        except httpx.RequestError as e:
            raise OllamaError(f'Erro de rede ao baixar {model}: {e}') from e

    async def close(self) -> None:
        """Fecha conexões (no-op para compatibilidade)."""
        pass
