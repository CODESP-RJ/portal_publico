"""Base Sigma do OSInfo, com cache em disco de duas semanas.

A consulta segue o mesmo contrato do hub: POST nas listas de materiais e
serviços. Enquanto o arquivo de cache estiver dentro do prazo, a validação
não chama a API de novo. Se a API falhar e ainda existir um cache antigo,
esse cache é usado.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

CACHE_TTL = timedelta(days=14)
REQUEST_TIMEOUT_SECONDS = 300

_RAIZ = Path(__file__).resolve().parents[1]
_DIRETORIO_CACHE = _RAIZ / "data" / "cache" / "sigma"

_ORIGEM = "https://osinfo.prefeitura.rio"
_URLS = {
    "materiais": f"{_ORIGEM}/maps/sigma/server/sigmaService/itemsMaterialList",
    "servicos": f"{_ORIGEM}/maps/sigma/server/sigmaService/itemsServiceList",
}
_COLUNAS = {
    "materiais": (
        "sigm_cd_item",
        "sigm_ds_item",
        "sigm_unidade_medida",
        "sigm_tipo_material",
        "sigm_outro_tipo_material",
        "sigm_complemento_material",
        "sigm_complemento_material_2",
        "sigm_estado",
    ),
    "servicos": (
        "sigs_cd_servico",
        "sigs_ds_servico",
        "sigs_unidade",
        "sigs_complemento",
        "sigs_complemento_2",
        "sigs_estado",
    ),
}
_CODIGO = {"materiais": "sigm_cd_item", "servicos": "sigs_cd_servico"}
_UNIDADE = {"materiais": "sigm_unidade_medida", "servicos": "sigs_unidade"}

_travas: dict[str, threading.Lock] = {}
_trava_guard = threading.Lock()
_memoria: dict[str, tuple[datetime, list[dict[str, str | None]]]] = {}
_aquecimento_iniciado = False


class SigmaIndisponivel(Exception):
    """A base Sigma não pôde ser lida da API nem do cache."""


def iniciar_aquecimento() -> None:
    """Busca materiais e serviços assim que o processo sobe.

    A carga roda em segundo plano e só é disparada uma vez por processo.
    Quem valida enquanto a consulta ainda está em andamento espera essa
    mesma requisição, sem iniciar outra.
    """
    global _aquecimento_iniciado
    with _trava_guard:
        if _aquecimento_iniciado:
            return
        _aquecimento_iniciado = True

    logger.info("Aquecendo o cache Sigma em segundo plano")
    for base in _URLS:
        threading.Thread(
            target=_aquecer_base,
            args=(base,),
            name=f"sigma-cache-{base}",
            daemon=True,
        ).start()


def _aquecer_base(base: str) -> None:
    try:
        _carregar_registros(base)
    except SigmaIndisponivel:
        logger.warning(
            "Aquecimento da base Sigma de %s não concluído; a validação tentará de novo.",
            base,
        )
    except Exception:
        logger.exception("Erro ao aquecer a base Sigma de %s", base)


def carregar_indice(base: str) -> dict[str, str | None]:
    """Mapa código → unidade de medida.

    Em serviços a chave fica em maiúsculas, como a comparação já feita
    contra a planilha local. Em materiais a chave preserva a capitalização.
    """
    if base not in _URLS:
        raise ValueError(f"Base Sigma desconhecida: {base}")

    registros = _carregar_registros(base)
    coluna_codigo = _CODIGO[base]
    coluna_unidade = _UNIDADE[base]
    indice: dict[str, str | None] = {}
    for registro in registros:
        codigo = registro.get(coluna_codigo)
        if not codigo:
            continue
        chave = codigo.upper() if base == "servicos" else codigo
        if chave in indice:
            continue
        indice[chave] = registro.get(coluna_unidade)
    return indice


def _carregar_registros(base: str) -> list[dict[str, str | None]]:
    with _trava(base):
        agora = datetime.now(timezone.utc)
        em_memoria = _memoria.get(base)
        if em_memoria is not None and _fresco(em_memoria[0], agora):
            return em_memoria[1]

        cache = _ler_disco(base)
        if cache is not None and _fresco(cache[0], agora):
            _memoria[base] = cache
            logger.info(
                "Base Sigma de %s lida do cache (%s registros, obtida em %s)",
                base,
                len(cache[1]),
                cache[0].isoformat(),
            )
            return cache[1]

        try:
            registros = _consultar_api(base)
        except SigmaIndisponivel:
            if cache is not None:
                logger.warning(
                    "API Sigma de %s indisponível; usando cache expirado de %s",
                    base,
                    cache[0].isoformat(),
                )
                _memoria[base] = cache
                return cache[1]
            raise

        obtido_em = datetime.now(timezone.utc)
        _gravar_disco(base, registros, obtido_em)
        _memoria[base] = (obtido_em, registros)
        return registros


def _trava(base: str) -> threading.Lock:
    with _trava_guard:
        trava = _travas.get(base)
        if trava is None:
            trava = threading.Lock()
            _travas[base] = trava
        return trava


def _caminho(base: str) -> Path:
    return _DIRETORIO_CACHE / f"sigma_{base}.json"


def _fresco(obtido_em: datetime, agora: datetime) -> bool:
    return agora - obtido_em < CACHE_TTL


def _celula(valor: Any) -> str | None:
    if valor is None:
        return None
    if isinstance(valor, float) and valor != valor:
        return None
    texto = str(valor).strip()
    return texto or None


def _normalizar(base: str, linha: dict) -> dict[str, str | None]:
    por_minusculo = {str(chave).strip().lower(): valor for chave, valor in linha.items()}
    return {coluna: _celula(por_minusculo.get(coluna)) for coluna in _COLUNAS[base]}


def _extrair_linhas(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [linha for linha in payload if isinstance(linha, dict)]
    if isinstance(payload, dict):
        for chave in ("data", "items", "result", "rows", "list", "d"):
            valor = payload.get(chave)
            if isinstance(valor, list):
                return [linha for linha in valor if isinstance(linha, dict)]
        return [payload]
    raise SigmaIndisponivel("Resposta inesperada da API Sigma.")


def _consultar_api(base: str) -> list[dict[str, str | None]]:
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Origin": _ORIGEM,
        "Referer": f"{_ORIGEM}/",
    }
    dados: str | bytes = b""
    if base == "materiais":
        headers["Content-Type"] = "text/plain"
        dados = "true"

    try:
        resposta = requests.post(
            _URLS[base],
            headers=headers,
            data=dados,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.exception("Falha ao consultar a API Sigma de %s", base)
        raise SigmaIndisponivel(f"Não foi possível consultar a base Sigma de {base}.") from exc

    if not resposta.ok:
        raise SigmaIndisponivel(
            f"A API Sigma de {base} respondeu com status {resposta.status_code}."
        )

    try:
        payload = resposta.json()
    except ValueError as exc:
        raise SigmaIndisponivel(f"Resposta inválida da API Sigma de {base}.") from exc

    registros = [_normalizar(base, linha) for linha in _extrair_linhas(payload)]
    logger.info("API Sigma de %s retornou %s registros", base, len(registros))
    return registros


def _ler_disco(base: str) -> tuple[datetime, list[dict[str, str | None]]] | None:
    caminho = _caminho(base)
    if not caminho.exists():
        return None
    try:
        with open(caminho, encoding="utf-8") as arquivo:
            payload = json.load(arquivo)
    except (OSError, json.JSONDecodeError):
        logger.exception("Erro ao ler o cache Sigma de %s", base)
        return None
    if not isinstance(payload, dict):
        return None
    bruto = payload.get("items")
    obtido_raw = payload.get("fetched_at")
    if not isinstance(bruto, list) or not obtido_raw:
        return None
    try:
        obtido_em = datetime.fromisoformat(str(obtido_raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if obtido_em.tzinfo is None:
        obtido_em = obtido_em.replace(tzinfo=timezone.utc)
    registros = [_normalizar(base, linha) for linha in bruto if isinstance(linha, dict)]
    return obtido_em.astimezone(timezone.utc), registros


def _gravar_disco(
    base: str,
    registros: list[dict[str, str | None]],
    obtido_em: datetime,
) -> None:
    caminho = _caminho(base)
    temporario = caminho.with_suffix(".tmp")
    payload = {
        "fetched_at": obtido_em.astimezone(timezone.utc).isoformat(),
        "items": registros,
    }
    try:
        caminho.parent.mkdir(parents=True, exist_ok=True)
        with open(temporario, "w", encoding="utf-8") as arquivo:
            json.dump(payload, arquivo, ensure_ascii=False, separators=(",", ":"))
        temporario.replace(caminho)
        logger.info("Cache Sigma de %s gravado em %s (%s registros)", base, caminho, len(registros))
    except OSError:
        logger.exception("Erro ao gravar o cache Sigma de %s", base)
        try:
            temporario.unlink(missing_ok=True)
        except OSError:
            pass
