#!/usr/bin/env python3
"""
bees/cross.py — Cruzamento de respostas entre abelhas (análogo a cruzar() do jarvis)

Quando o usuário envia uma consulta e mais de uma abelha com a mesma capability
(ex: 'rag' ou 'llm') está disponível, consultar N abelhas com a mesma pergunta
e aplicar uma função de pontuação para escolher a melhor resposta antes de
devolver ao usuário.

Critérios de pontuação (adaptado do jarvis):
- sem recusa (+3): resposta não começa com "não posso", "sou um modelo", etc.
- cita dado (+3): menciona palavras-chave da pergunta
- verificável (+2): contém números ou caminhos de arquivo
- conciso (+1): menos de 900 caracteres
- concordância (+2): concorda com outra fonte (mesmo número, mesmo caminho,
  ou >15% de vocabulário em comum)

Se houver apenas uma abelha disponível, retornar direto (não adicionar latência).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("enxame.cross")


@dataclass
class BeeResponse:
    """Resposta de uma única abelha."""
    bee_id: str
    bee_role: str
    capability: str
    answer: str
    confidence: float = 0.0
    source: str = "unknown"
    metadata: dict = field(default_factory=dict)


@dataclass
class ScoredResponse:
    """Resposta com pontuação calculada."""
    response: BeeResponse
    score: int
    breakdown: dict[str, int] = field(default_factory=dict)
    matches: list[str] = field(default_factory=list)


# Palavras/frases que indicam recusa
REFUSAL_PATTERNS = [
    r"^não posso",
    r"^não consigo",
    r"^sou um modelo",
    r"^como modelo de linguagem",
    r"^não tenho acesso",
    r"^não disponho",
    r"^não tenho informação",
    r"^não sei",
    r"^não é possível",
    r"^infelizmente não",
    r"^desculpe,? mas não",
    r"^não tenho como",
    r"^estou impossibilitado",
    r"^minhas capacidades não",
    r"^não tenho permissão",
    r"^não estou autorizado",
]

# Compila patterns uma vez
_REFUSAL_REGEX = [re.compile(p, re.IGNORECASE) for p in REFUSAL_PATTERNS]


def _has_refusal(text: str) -> bool:
    """Verifica se a resposta contém recusa."""
    text_lower = text.strip().lower()
    for pattern in _REFUSAL_REGEX:
        if pattern.search(text_lower):
            return True
    return False


def _extract_keywords(question: str) -> list[str]:
    """Extrai palavras-chave da pergunta (remove stopwords básicas)."""
    stopwords = {
        "a", "o", "e", "é", "de", "do", "da", "em", "um", "uma", "para", "com",
        "não", "na", "no", "as", "os", "que", "qual", "quais", "como", "onde",
        "quando", "por", "pra", "pro", "se", "ser", "ter", "fazer", "estar",
        "meu", "minha", "seu", "sua", "nosso", "nosso", "dele", "dela",
        "isto", "isso", "aquilo", "aqui", "ali", "lá", "muito", "pouco",
        "mais", "menos", "bem", "mal", "sim", "não", "também", "mas", "ou",
        "porque", "porquê", "por que", "então", "logo", "pois", "já",
        "ainda", "sempre", "nunca", "às", "à", "pelo", "pela", "pelos",
        "pelas", "deste", "desta", "desse", "dessa", "desses", "dessas",
    }

    # Normaliza e tokeniza
    words = re.findall(r"\b\w+\b", question.lower())
    keywords = [w for w in words if w not in stopwords and len(w) > 2]
    return keywords


def _has_keywords(answer: str, keywords: list[str]) -> int:
    """Conta quantas palavras-chave da pergunta aparecem na resposta."""
    if not keywords:
        return 0
    answer_lower = answer.lower()
    count = sum(1 for kw in keywords if kw in answer_lower)
    return count


def _has_numbers_or_paths(answer: str) -> bool:
    """Verifica se a resposta contém números ou caminhos de arquivo."""
    # Números (incluindo decimais, porcentagens, etc.)
    has_numbers = bool(re.search(r"\b\d+([.,]\d+)?\b", answer))

    # Caminhos de arquivo (Unix e Windows)
    has_paths = bool(re.search(
        r"(?:[~/]|[A-Za-z]:[\\/])(?:[\w\-\.]+[\\/])*[\w\-\.]+", answer
    ))

    # IPs
    has_ips = bool(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", answer))

    # UUIDs
    has_uuids = bool(re.search(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        answer, re.IGNORECASE
    ))

    return has_numbers or has_paths or has_ips or has_uuids


def _is_concise(answer: str, max_chars: int = 900) -> bool:
    """Verifica se a resposta é concisa."""
    return len(answer) <= max_chars


def _vocabulary_overlap(text1: str, text2: str) -> float:
    """Calcula sobreposição de vocabulário (>15% = concordância)."""
    words1 = set(re.findall(r"\b\w{3,}\b", text1.lower()))
    words2 = set(re.findall(r"\b\w{3,}\b", text2.lower()))

    if not words1 or not words2:
        return 0.0

    intersection = words1 & words2
    union = words1 | words2

    return len(intersection) / len(union)


def _agrees_with_others(response: BeeResponse, all_responses: list[BeeResponse]) -> bool:
    """Verifica se a resposta concorda com pelo menos uma outra."""
    for other in all_responses:
        if other.bee_id == response.bee_id:
            continue

        # Verifica concordância por vocabulário
        overlap = _vocabulary_overlap(response.answer, other.answer)
        if overlap > 0.15:
            return True

        # Verifica números iguais
        nums1 = set(re.findall(r"\b\d+([.,]\d+)?\b", response.answer))
        nums2 = set(re.findall(r"\b\d+([.,]\d+)?\b", other.answer))
        if nums1 & nums2:
            return True

        # Verifica caminhos iguais
        paths1 = set(re.findall(
            r"(?:[~/]|[A-Za-z]:[\\/])(?:[\w\-\.]+[\\/])*[\w\-\.]+",
            response.answer
        ))
        paths2 = set(re.findall(
            r"(?:[~/]|[A-Za-z]:[\\/])(?:[\w\-\.]+[\\/])*[\w\-\.]+",
            other.answer
        ))
        if paths1 & paths2:
            return True

    return False


def score_response(response: BeeResponse, question: str, all_responses: list[BeeResponse]) -> ScoredResponse:
    """
    Calcula pontuação de uma resposta com base nos critérios.
    Retorna ScoredResponse com score total e breakdown.
    """
    breakdown = {}
    matches = []
    answer = response.answer
    keywords = _extract_keywords(question)

    # 1. Sem recusa (+3)
    if not _has_refusal(answer):
        breakdown["sem_recusa"] = 3
        matches.append("sem_recusa")
    else:
        breakdown["sem_recusa"] = 0

    # 2. Cita dado/palavras-chave (+3)
    kw_count = _has_keywords(answer, keywords)
    if kw_count > 0:
        # Escala: 1 keyword = +1, 2-3 = +2, 4+ = +3
        pts = min(3, kw_count)
        breakdown["cita_dado"] = pts
        matches.append(f"cita_dado({kw_count} keywords)")
    else:
        breakdown["cita_dado"] = 0

    # 3. Verificável (+2): números, caminhos, IPs, UUIDs
    if _has_numbers_or_paths(answer):
        breakdown["verificavel"] = 2
        matches.append("verificavel")
    else:
        breakdown["verificavel"] = 0

    # 4. Conciso (+1): < 900 chars
    if _is_concise(answer):
        breakdown["conciso"] = 1
        matches.append("conciso")
    else:
        breakdown["conciso"] = 0

    # 5. Concordância (+2): concorda com outra fonte
    if _agrees_with_others(response, all_responses):
        breakdown["concordancia"] = 2
        matches.append("concordancia")
    else:
        breakdown["concordancia"] = 0

    total = sum(breakdown.values())
    return ScoredResponse(response=response, score=total, breakdown=breakdown, matches=matches)


async def cruzar(
    question: str,
    responses: list[BeeResponse],
    min_score: int = 0,
) -> tuple[BeeResponse | None, list[ScoredResponse]]:
    """
    Função principal de cruzamento de respostas.

    Args:
        question: Pergunta original do usuário
        responses: Lista de respostas das abelhas (mesma capability)
        min_score: Score mínimo para considerar a resposta válida

    Returns:
        Tuple (melhor_resposta_ou_None, lista_todas_pontuadas)
        Se apenas uma resposta, retorna ela direto sem pontuação.
    """
    if not responses:
        logger.warning("cruzar() chamado com lista vazia de respostas")
        return None, []

    if len(responses) == 1:
        # Otimização: uma única resposta, retorna direto
        logger.debug("Apenas uma resposta disponível, retornando direta")
        return responses[0], [ScoredResponse(
            response=responses[0],
            score=10,  # score máximo simbólico
            breakdown={"single_response": 10},
            matches=["single_response"]
        )]

    logger.info(f"Cruzando {len(responses)} respostas para: {question[:80]}...")

    # Pontua todas as respostas
    scored = [score_response(r, question, responses) for r in responses]

    # Ordena por score (maior primeiro)
    scored.sort(key=lambda s: s.score, reverse=True)

    # Log para debug
    for i, s in enumerate(scored):
        logger.debug(
            f"  #{i+1} [{s.response.bee_id[:8]}] score={s.score} "
            f"breakdown={s.breakdown} matches={s.matches}"
        )

    # Filtra por score mínimo
    valid = [s for s in scored if s.score >= min_score]

    if not valid:
        logger.warning(f"Nenhuma resposta atingiu score mínimo {min_score}")
        return None, scored

    best = valid[0].response
    logger.info(f"Melhor resposta: {best.bee_id} (score={valid[0].score})")

    return best, scored


# =============================================================================
# Helper: consultar múltiplas abelhas via HTTP
# =============================================================================

async def query_bees_for_cross(
    question: str,
    capability: str,
    bees: list[dict],  # lista de dicts com 'host', 'port', 'node_id'
    timeout: float = 30.0,
) -> list[BeeResponse]:
    """
    Consulta múltiplas abelhas com a mesma capability e coleta respostas
    para passar ao cruzar().

    Args:
        question: Pergunta do usuário
        capability: Capability requerida (ex: 'rag', 'llm')
        bees: Lista de dicts com info das abelhas descobertas
              {'host': '192.168.1.10', 'port': 8765, 'node_id': 'bee-01', 'role': 'worker'}
        timeout: Timeout por requisição

    Returns:
        Lista de BeeResponse (uma por abelha que respondeu)
    """
    import httpx

    async def _query_one(bee: dict) -> BeeResponse | None:
        url = f"http://{bee['host']}:{bee['port']}/api/v1/query"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, json={"query": question})
                if resp.status_code == 200:
                    data = resp.json()
                    return BeeResponse(
                        bee_id=bee.get("node_id", "unknown"),
                        bee_role=bee.get("role", "unknown"),
                        capability=capability,
                        answer=data.get("answer", ""),
                        confidence=data.get("confidence", 0.0),
                        source=data.get("source", "unknown"),
                        metadata=data.get("metadata", {}),
                    )
        except Exception as e:
            logger.warning(f"Erro ao consultar abelha {bee.get('node_id')}: {e}")
        return None

    # Filtra apenas abelhas que têm a capability
    candidates = [b for b in bees if capability in b.get("capabilities", [])]

    if not candidates:
        logger.warning(f"Nenhuma abelha com capability '{capability}' disponível")
        return []

    # Consulta todas em paralelo
    tasks = [_query_one(b) for b in candidates]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    responses = []
    for i, r in enumerate(results):
        if isinstance(r, BeeResponse):
            responses.append(r)
        elif isinstance(r, Exception):
            logger.warning(f"Exceção ao consultar {candidates[i].get('node_id')}: {r}")

    return responses


# =============================================================================
# CLI para teste
# =============================================================================

async def main():
    """Teste rápido do cruzar()."""
    import logging
    logging.basicConfig(level=logging.DEBUG)

    question = "Qual a capital do Brasil e sua população?"

    responses = [
        BeeResponse(
            bee_id="bee-01",
            bee_role="worker",
            capability="llm",
            answer="A capital do Brasil é Brasília, com população de aproximadamente 3 milhões de habitantes.",
            confidence=0.9,
        ),
        BeeResponse(
            bee_id="bee-02",
            bee_role="worker",
            capability="llm",
            answer="Brasília é a capital federal do Brasil. Segundo o IBGE 2022, a população é de 3.094.325 habitantes.",
            confidence=0.95,
        ),
        BeeResponse(
            bee_id="bee-03",
            bee_role="worker",
            capability="llm",
            answer="Não tenho acesso a dados atuais de população.",
            confidence=0.1,
        ),
    ]

    best, scored = await cruzar(question, responses)

    print(f"\nPergunta: {question}")
    print(f"\nMelhor resposta (bee: {best.bee_id}):")
    print(f"  {best.answer}")
    print(f"\nTodas as pontuações:")
    for i, s in enumerate(scored):
        print(f"  #{i+1} {s.response.bee_id}: score={s.score} breakdown={s.breakdown}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())