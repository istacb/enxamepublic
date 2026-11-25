#!/usr/bin/env python3
"""
bees/decisions.py — Log de decisoes em Markdown local (analogo a salvar_no_vault() do jarvis)

Depois de uma consulta com cruzamento (ou resposta direta), gravar um arquivo
`.md` em `~/.enxame/decisions/` (ou caminho equivalente) com:

- Titulo = pergunta (sanitizado)
- Data e hora
- Fonte(s) consultadas (quais abelhas/nós)
- Escolha (qual abelha respondeu e por que)
- Resposta escolhida
- Pontuacao por fonte
- Estado coletado das maquinas no momento

Cada decisao = um arquivo Markdown separado, com timestamp no nome.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cross import BeeResponse, ScoredResponse
from core.machine import get_machine_snapshot, MachineSnapshot

logger = logging.getLogger("enxame.decisions")


def _sanitize_filename(text: str, max_len: int = 80) -> str:
    """Sanitiza texto para usar como nome de arquivo."""
    # Remove caracteres invalidos
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text)
    # Substitui espacos e caracteres especiais
    text = re.sub(r"[\s]+", "_", text)
    # Remove acentos basicos (opcional)
    text = text.strip("._-")
    # Trunca
    if len(text) > max_len:
        text = text[:max_len].rsplit("_", 1)[0]
    return text or "sem_titulo"


def _get_decisions_dir(data_dir: Path | None = None) -> Path:
    """Retorna o diretorio de decisoes, criando se necessario."""
    if data_dir is None:
        # Usa o mesmo padrao do BeeConfig
        system = os.name
        if system == "nt":  # Windows
            base = Path(os.getenv("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif system == "posix" and sys.platform == "darwin":  # macOS
            base = Path.home() / "Library" / "Application Support"
        else:  # Linux/Unix
            base = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local" / "share"))

        data_dir = base / "enxame" / "bee"

    decisions_dir = data_dir / "decisions"
    decisions_dir.mkdir(parents=True, exist_ok=True)
    return decisions_dir


def _format_breakdown(breakdown: dict[str, int]) -> str:
    """Formata breakdown de pontuacao para Markdown."""
    if not breakdown:
        return "*(nenhum breakdown)*"
    lines = []
    for key, value in breakdown.items():
        lines.append(f"  - **{key}**: {value}")
    return "\n".join(lines)


def _format_machine_snapshot(snapshot: MachineSnapshot) -> str:
    """Formata snapshot da maquina para Markdown (resumido)."""
    lines = [
        f"- **Hostname**: {snapshot.hostname}",
        f"- **Plataforma**: {snapshot.platform} {snapshot.platform_version} ({snapshot.arch})",
        f"- **CPU**: {snapshot.cpu.cores_logical} cores logicos, "
        f"carga {snapshot.cpu.load_1m}/{snapshot.cpu.load_5m}/{snapshot.cpu.load_15m}, "
        f"uso {snapshot.cpu.usage_percent}%",
        f"- **Memoria**: {snapshot.memory.used_gb:.1f}GB / {snapshot.memory.total_gb:.1f}GB "
        f"({snapshot.memory.usage_percent}%)",
        f"- **Swap**: {snapshot.memory.swap_used_gb:.1f}GB / {snapshot.memory.swap_total_gb:.1f}GB "
        f"({snapshot.memory.swap_percent}%)",
    ]

    if snapshot.disks:
        disk_lines = ["- **Discos**:"]
        for d in snapshot.disks[:5]:  # Limita a 5 discos
            disk_lines.append(
                f"  - {d.device} ({d.mountpoint}): "
                f"{d.used_gb:.1f}GB / {d.total_gb:.1f}GB ({d.usage_percent}%)"
            )
        lines.extend(disk_lines)

    if snapshot.containers:
        lines.append(f"- **Containers**: {len(snapshot.containers)} rodando")
        for c in snapshot.containers[:3]:
            lines.append(f"  - {c.name} ({c.image}): {c.status}")

    if snapshot.services:
        active_services = [s for s in snapshot.services if s.active]
        lines.append(f"- **Servicos ativos**: {', '.join(s.name for s in active_services[:5])}")

    if snapshot.ollama_models:
        lines.append(f"- **Modelos Ollama**: {len(snapshot.ollama_models)} instalados")
        for m in snapshot.ollama_models[:3]:
            lines.append(f"  - {m.name} ({m.size_mb:.0f}MB)")

    if snapshot.tools:
        available_tools = [t for t in snapshot.tools if t.available]
        lines.append(f"- **Ferramentas disponiveis**: {len(available_tools)}")
        tool_names = [t.name for t in available_tools[:10]]
        lines.append(f"  - {', '.join(tool_names)}")

    return "\n".join(lines)


async def save_decision(
    question: str,
    chosen_response: BeeResponse,
    all_scored: list[ScoredResponse],
    machine_snapshot: MachineSnapshot | None = None,
    data_dir: Path | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> Path:
    """
    Salva uma decisao como arquivo Markdown.

    Args:
        question: Pergunta original do usuario
        chosen_response: Resposta escolhida (melhor apos cruzamento)
        all_scored: Lista de todas as respostas pontuadas
        machine_snapshot: Snapshot do estado da maquina (opcional, sera coletado se None)
        data_dir: Diretorio de dados da abelha (opcional)
        extra_metadata: Metadados extras para incluir no arquivo

    Returns:
        Path do arquivo criado
    """
    # Coleta snapshot da maquina se nao fornecido
    if machine_snapshot is None:
        logger.debug("Coletando snapshot da maquina para decisao...")
        machine_snapshot = await get_machine_snapshot()

    # Prepara diretorio
    decisions_dir = _get_decisions_dir(data_dir)

    # Gera nome do arquivo: timestamp + pergunta sanitizada
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    question_safe = _sanitize_filename(question)
    filename = f"{timestamp}-{question_safe}.md"
    filepath = decisions_dir / filename

    # Constrói conteúdo Markdown
    lines = [
        f"# Decisao: {question}",
        "",
        f"**Data/Hora**: {datetime.now(UTC).isoformat()} (UTC)",
        f"**ID da Decisao**: {timestamp}-{question_safe}",
        "",
        "## Resposta Escolhida",
        "",
        f"**Abelha**: `{chosen_response.bee_id}` ({chosen_response.bee_role})",
        f"**Capability**: {chosen_response.capability}",
        f"**Confianca**: {chosen_response.confidence:.2f}",
        f"**Fonte**: {chosen_response.source}",
        "",
        "### Conteudo",
        "",
        chosen_response.answer,
        "",
        "## Avaliacao das Fontes (Cruzamento)",
        "",
        f"Total de fontes consultadas: {len(all_scored)}",
        "",
    ]

    # Tabela de pontuacoes
    if all_scored:
        lines.extend([
            "| # | Abelha | Role | Score | Breakdown | Matches |",
            "|---|--------|------|-------|-----------|---------|",
        ])
        for i, scored in enumerate(all_scored):
            r = scored.response
            breakdown_str = ", ".join(f"{k}={v}" for k, v in scored.breakdown.items())
            matches_str = ", ".join(scored.matches) if scored.matches else "-"
            lines.append(
                f"| {i+1} | `{r.bee_id[:8]}` | {r.bee_role} | "
                f"{scored.score} | {breakdown_str} | {matches_str} |"
            )
        lines.append("")

    # Metadados extras
    if extra_metadata:
        lines.extend([
            "## Metadados Extras",
            "",
        ])
        for key, value in extra_metadata.items():
            lines.append(f"- **{key}**: {value}")
        lines.append("")

    # Estado da maquina
    machine_section = [
        "## Estado da Maquina (no momento da decisao)",
        "",
        _format_machine_snapshot(machine_snapshot),
        "",
        "---",
        "",
        "*Arquivo gerado automaticamente pelo sistema de decisoes do Enxame*",
    ]
    lines.extend(machine_section)

    content = "\n".join(lines)

    # Escreve arquivo
    try:
        filepath.write_text(content, encoding="utf-8")
        logger.info(f"Decisao salva em: {filepath}")
    except Exception as e:
        logger.error(f"Erro ao salvar decisao: {e}")
        raise

    return filepath


async def list_decisions(data_dir: Path | None = None, limit: int = 50) -> list[Path]:
    """Lista arquivos de decisao, mais recentes primeiro."""
    decisions_dir = _get_decisions_dir(data_dir)
    if not decisions_dir.exists():
        return []

    files = sorted(
        decisions_dir.glob("*.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True
    )
    return files[:limit]


async def read_decision(filepath: Path) -> str:
    """Le conteudo de um arquivo de decisao."""
    return filepath.read_text(encoding="utf-8")


# =============================================================================
# CLI para teste
# =============================================================================

async def main():
    """Teste rapido do save_decision()."""
    import logging
    import sys

    logging.basicConfig(level=logging.INFO)

    from .cross import BeeResponse, ScoredResponse, score_response, cruzar

    question = "Como configurar o Ollama no Enxame?"

    responses = [
        BeeResponse(
            bee_id="bee-01",
            bee_role="worker",
            capability="llm",
            answer="Para configurar o Ollama no Enxame, defina a variavel OLLAMA_URL=http://localhost:11434 no arquivo .env ou config.json. O Enxame detecta automaticamente se o Ollama esta rodando na porta 11434.",
            confidence=0.9,
        ),
        BeeResponse(
            bee_id="bee-02",
            bee_role="worker",
            capability="llm",
            answer="O Ollama roda na porta 11434 por padrao. No Enxame, configure OLLAMA_BASE_URL no config.json da abelha. Modelos recomendados: llama3.2:3b para 8GB RAM, qwen2:7b para 16GB+.",
            confidence=0.95,
        ),
    ]

    best, scored = await cruzar(question, responses)
    machine_snap = await get_machine_snapshot()

    filepath = await save_decision(
        question=question,
        chosen_response=best,
        all_scored=scored,
        machine_snapshot=machine_snap,
        extra_metadata={"test": True, "user_id": "dev"},
    )

    print(f"Decisao salva em: {filepath}")
    print("\n--- Conteudo ---")
    print(filepath.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import asyncio
    import sys
    asyncio.run(main())