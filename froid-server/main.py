import asyncio
import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import socket
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Mapping
from urllib.parse import quote, unquote, urlencode
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from froid_core import PERCEPTION_ZONES, SessionState
from froid_deidentify import (
    VERSAO_DEID,
    desidentificar_fala,
    desidentificar_tema,
    vocabulario_da_sessao,
)
import froid_f0
import froid_mailer
import froid_voice
from froid_metrics_engine import calculate_report_metrics
from tenant_access import (
    AccessContext,
    VALID_MODES as TENANT_AUTHORIZATION_MODES,
    VALID_ROLES as TENANT_ROLES,
    decide,
    should_block,
)
from tenant_store import (
    TenantStore,
    organization_id_for_profile as tenant_organization_id_for_profile,
    organization_type_for_account as tenant_organization_type_for_account,
    stable_uuid,
)
import explica_clinico
import explica_embeddings
import data_froid_referencia
import explica_ferramentas
import nr1_explica
import froid_validation
import lgpd_registry
import nr1_compliance
import nr1_effectiveness
from subscriptions import (
    ACTIVE_SUBSCRIPTION_STATUSES,
    AUTO_REPLENISH_TERMS_VERSION,
    PAID_SESSION_STATUSES,
    SESSION_PACKAGES,
    SUPPORTED_BILLING_CURRENCIES,
    SUBSCRIPTION_PLANS,
    StripeSignatureError,
    public_plan_catalog,
    public_package_catalog,
    verify_stripe_event,
    package_price,
)
from secure_tokens import (
    TOKEN_FIELDS, TextCipher, TokenCipher, TokenEncryptionError,
)
from localization import (
    normalize_session_locale,
    session_language,
    summary_prompt,
    summary_system_prompt,
    transcription_prompt,
)
from legal_documents import (
    LEGAL_DOCUMENT_VERSION,
    public_legal_catalog,
    required_document_keys,
)
import leitura_governanca
import email_dominio
import pricing_nr1
import proposta_nr1
import httpx

app = FastAPI(title="FROID Fusion Server", version="3.0.0")
LOGGER = logging.getLogger("froid.persistence")
# ``uvicorn.access`` uses a formatter that requires Uvicorn's internal
# five-item request tuple. Audit events are ordinary structured messages, so
# they must use the general server logger instead.
AUDIT_LOGGER = logging.getLogger("uvicorn.error")
STREAM_LOGGER = logging.getLogger("froid.stream")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "FROID_ALLOWED_ORIGINS",
            "https://www.froid.com.br,https://froid.com.br,http://localhost:5173,http://127.0.0.1:5173",
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With"],
    expose_headers=["Content-Disposition"],
    max_age=600,
)


def _load_local_env():
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8-sig") as env_file:
            for raw_line in env_file:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip().lstrip("\ufeff")
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception:
        pass


_load_local_env()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
OPENAI_TRANSCRIBE_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-4o-transcribe")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
FROID_EXPLICA_MODEL = os.getenv("FROID_EXPLICA_MODEL", "gemini-1.5-pro")
# Caminho Claude do FROID Explica (fase 2, decisao do dono em 15/10/2026).
#
# Com ANTHROPIC_API_KEY presente, o Claude responde PRIMEIRO; Gemini e OpenAI
# ficam como contingencia, e cada troca de motor fica no log. O guia do
# projeto ja dizia: raciocinio pesado e com Claude. Sem a chave o caminho fica
# dormente e nada muda — mecanismo agora, ativacao quando a chave entrar no
# .env de producao. Cada variavel daqui tem a sua linha no docker-compose.yml;
# sem ela, a chave pareceria ligada e nada aconteceria.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
FROID_EXPLICA_CLAUDE_MODEL = os.getenv("FROID_EXPLICA_CLAUDE_MODEL", "claude-opus-5-5")
# Esforco de raciocinio: low | medium | high | xhigh | max. O padrao do modelo
# e "medium"; a leitura clinica integrada (quatro movimentos sobre oito
# cortes) nao e classificacao, e sai em "high".
FROID_EXPLICA_CLAUDE_EFFORT = os.getenv("FROID_EXPLICA_CLAUDE_EFFORT", "high")
# Teto de tempo por chamada, em segundos: o dobro do teto da chamada OpenAI
# (45), porque o raciocinio em "high" e mais longo. O log de uso diz quanto
# cada resposta levou; ajustar por medida, nao por impressao.
FROID_EXPLICA_CLAUDE_TIMEOUT = float(os.getenv("FROID_EXPLICA_CLAUDE_TIMEOUT", "90"))
# Teto de saida do caminho Claude. NAO e o mesmo teto dos outros motores:
# nesta familia o raciocinio conta dentro de `max_tokens`, e a prova real de
# 18/10/2026 mostrou o efeito — com 800 a resposta veio VAZIA (o raciocinio
# consumiu o teto antes do texto); com 16.000, a mesma pergunta gastou 2.648
# tokens de saida para 209 palavras. O contrato e que limita o texto visivel;
# o teto so precisa caber raciocinio mais texto, e cobra-se o que foi usado.
FROID_EXPLICA_CLAUDE_MAX_TOKENS = int(os.getenv("FROID_EXPLICA_CLAUDE_MAX_TOKENS", "16000"))
# Orcamento de tempo de UMA pergunta no laco de ferramentas (revisao
# 20/10/2026, item 19). Antes: 90 s x 3 tentativas x ate 7 chamadas, meia hora
# no pior caso com a rota esperando. Esgotado o orcamento, a chamada seguinte
# pede a resposta final (tool_choice none) em vez de abrir mais um turno.
FROID_EXPLICA_ORCAMENTO_S = float(os.getenv("FROID_EXPLICA_ORCAMENTO_S", "240"))
# Teto de turnos de ferramenta por pergunta (fase 4). Uma pergunta comparativa
# pede duas ou tres consultas; seis e folga. Ao bater, o laco para e o log diz.
MAX_TURNOS_DE_FERRAMENTA = 6
# Teto de saida do FROID Explica clinico.
#
# Subiu para 1800 quando o contrato de resposta pedia seis blocos, e voltou
# para 600 quando o contrato virou "no maximo 150 palavras": o profissional
# reclamou, com razao, que ninguem faz duas consultas se cada uma ocupa quatro
# telas. Quem encurta e o contrato; o teto e so o freio do pior caso, com
# folga de sobra para nao truncar frase no meio.
#
# Em 15/10/2026 o contrato subiu para 200 palavras (decisao do dono: com os
# cortes no prompt, oito cortes com valor e desvio nao cabiam em 150 sem comer
# os movimentos 3 e 4), e o teto acompanhou na mesma proporcao: 600 x 200/150.
FROID_EXPLICA_MAX_TOKENS = int(os.getenv("FROID_EXPLICA_MAX_TOKENS", "800"))
# Teto do MODO DE ANALISE (fase 3, 18/10/2026): tabela por corte mais ate tres
# paragrafos. Derivado: 20 cortes x ~25 tokens por linha + ~1.200 palavras de
# sintese cabem em ~3.000; o resto e folga. Vale para os motores sem
# raciocinio contado; o caminho Claude tem o seu proprio teto.
FROID_EXPLICA_MAX_TOKENS_ANALISE = int(os.getenv("FROID_EXPLICA_MAX_TOKENS_ANALISE", "4000"))


def _modo_e_teto(contexto: Dict[str, Any]) -> Tuple[str, int]:
    """O modo desta pergunta e o teto de saida que vai com ele."""
    modo = explica_clinico.modo_do_contexto(contexto)
    if modo == explica_clinico.MODO_DE_ANALISE:
        return modo, FROID_EXPLICA_MAX_TOKENS_ANALISE
    return modo, FROID_EXPLICA_MAX_TOKENS
FROID_CHROMA_PATH = os.getenv("FROID_CHROMA_PATH", "/data/chroma_db")
FROID_CHROMA_COLLECTION = os.getenv(
    "FROID_CHROMA_COLLECTION",
    "froid_clinical_knowledge",
)
FROID_APPROVED_KNOWLEDGE_DIR = os.getenv(
    "FROID_APPROVED_KNOWLEDGE_DIR",
    os.path.join(os.path.dirname(__file__), "knowledge", "approved"),
)
FROID_DUCKDB_PATH = os.getenv(
    "FROID_DUCKDB_PATH",
    "/data/datamart_anonymous_v3.duckdb",
)
FROID_ALGORITHM_VERSION = os.getenv("FROID_ALGORITHM_VERSION", app.version)
# Piso de coorte das consultas ao Data-FROID: a consulta e BLOQUEADA quando o
# grupo tem MENOS de N sessoes — N passa, N-1 nao.
#
# Decisao do Fabio em 02/10/2026: "bloqueia abaixo de 7". Ate entao o piso era
# 50 e a comparacao era `<=`, o que exigia 51 na pratica, enquanto o glossario
# do site publicava "k >= 50". O numero escrito e o numero aplicado tinham de
# ser o mesmo, e agora sao: a comparacao e `<`.
#
# O piso protege MEDIAS. Trecho de fala devolvido por busca e protegido por
# outra coisa (desidentificacao e a regra de nunca devolver ao profissional
# sessao dele mesmo) — baixar este numero nao afrouxa aquela protecao.
FROID_ANALYTICS_MIN_K = int(os.getenv("FROID_ANALYTICS_MIN_K", "7") or "7")

# A fala do profissional no acervo: DESLIGADA por padrao, e por um motivo.
#
# "Nenhuma fala literal entra no data mart" era uma garantia de seguranca com
# teste proprio — `test_anonymous_datamart_requires_anonymization_and_excludes_
# literal_speech`. Trocar uma garantia dessas nao e coisa que se faca dentro de
# uma tarefa: e decisao do dono, tomada de olhos abertos.
#
# Entao o caminho existe, esta testado, e nao roda. Com a chave desligada o
# acervo grava exatamente o que gravava antes — string vazia — e o motivo fica
# "desligado", que e diferente de "recusado" e diferente de "ninguem alimentou".
#
# Ligar isto significa aceitar que texto DESIDENTIFICADO, e nao anonimo, passa a
# viver numa tabela compartilhada. Ver froid_deidentify para o que a limpeza faz
# e, principalmente, para o que ela nao faz.
FROID_DATAMART_FALA_PROFISSIONAL = (
    os.getenv("FROID_DATAMART_FALA_PROFISSIONAL", "0").strip().lower()
    in ("1", "true", "on", "sim")
)

# A era de cada linha do acervo. Nao e cosmetico: e o que permite a uma consulta
# separar linhas cujas colunas tem o MESMO NOME e significados diferentes.
#
#   <= v3  ausencia de medida gravada como 0.0
#   v4     ausencia gravada como NULL (05/09/2026)
#   v5     cada corte com a PROPRIA fala e o PROPRIO tema (05/10/2026):
#          patient_word_count, professional_word_count, speech_density e
#          intervention_category passam a ser do corte — ate a v4 eram da
#          sessao inteira, repetidos em todo corte; theme e theme_predominant
#          passam a ser o tema da IA desidentificado (ate a v4, lista fixa, quase
#          sempre `nao_classificado`); cut_trigger passa a dizer "manual" quando
#          o corte foi manual; dominant_theme passa a ser o nome da zona.
#
# Linhas < v5 continuam no acervo com os valores que tem. Quem consulta
# contagem por corte, categoria de intervencao ou tema filtra por v5 — ou por
# `transcript_scope = 'corte'`, que so existe a partir dela.
VERSAO_DO_ACERVO = "anonymous_datamart_v5"
#: As eras em que ausencia de medida e NULL (e nao 0.0). Consulta sobre medida
#: acustica filtra por estas; o prompt do Explica as cita a partir daqui.
VERSOES_SEM_ZERO_FALSO = ("anonymous_datamart_v4", VERSAO_DO_ACERVO)

# Uma gravacao no acervo por vez. A ingestao saiu do laco de eventos (ver
# `save_session_report`) e passou a correr numa thread; duas sessoes
# encerrando ao mesmo tempo nao podem abrir o mesmo arquivo DuckDB para escrita
# em paralelo.
_TRAVA_DO_ACERVO = threading.Lock()
FROID_ANALYTICS_MAX_SUPPRESSION_RATIO = min(
    0.10,
    max(0.0, float(os.getenv("FROID_ANALYTICS_MAX_SUPPRESSION_RATIO", "0.10") or "0.10")),
)
FROID_DATAMART_PSEUDONYM_KEY = os.getenv(
    "FROID_DATAMART_PSEUDONYM_KEY", ""
).strip()
# Minimo de 32 bytes, a mesma regua que FROID_LEGAL_AUDIT_HMAC_KEY sempre teve.
#
# A inconsistencia era real e tinha consequencia: qualquer string nao-vazia
# passava por "configurada", e esta chave e a que sustenta o anonimato do
# trabalhador no NR-1 — e o HMAC da matricula. Chave curta se reconstroi por
# forca bruta a partir da folha de pagamento que o empregador ja tem, e ai o
# pseudonimo deixa de pseudonimizar. "Existe" nao era resposta suficiente.
FROID_DATAMART_PSEUDONYM_KEY_FORTE = (
    len(FROID_DATAMART_PSEUDONYM_KEY.encode("utf-8")) >= 32
)
FROID_TURN_URLS = [
    url.strip()
    for url in os.getenv("FROID_TURN_URLS", "").split(",")
    if url.strip().startswith(("turn:", "turns:"))
]
FROID_TURN_SECRET = os.getenv("FROID_TURN_SECRET", "").strip()
FROID_TURN_CREDENTIAL_TTL_SECONDS = max(
    300,
    min(86400, int(os.getenv("FROID_TURN_CREDENTIAL_TTL_SECONDS", "3600") or "3600")),
)
FROID_ICE_TRANSPORT_POLICY = os.getenv(
    "FROID_ICE_TRANSPORT_POLICY", "all"
).strip().lower()
if FROID_ICE_TRANSPORT_POLICY not in {"all", "relay"}:
    FROID_ICE_TRANSPORT_POLICY = "all"
FROID_REQUIRE_TURN = os.getenv("FROID_REQUIRE_TURN", "false").strip().lower() == "true"
FROID_TURN_PROBE_TTL_SECONDS = max(
    10, min(600, int(os.getenv("FROID_TURN_PROBE_TTL_SECONDS", "60") or "60"))
)
# Resultado da ultima sonda: (momento, alcancavel, detalhe).
_TURN_PROBE_CACHE: tuple[float, bool, str] = (0.0, False, "ainda nao sondado")


def _turn_endpoints() -> list[tuple[str, int]]:
    """Host e porta de cada URL de TURN configurada.

    `turn:200.0.0.1:3478?transport=udp` -> ("200.0.0.1", 3478). Aceita tambem
    a forma sem porta, que por RFC vale 3478.
    """
    destinos: list[tuple[str, int]] = []
    for url in FROID_TURN_URLS:
        corpo = url.split(":", 1)[1] if ":" in url else url
        corpo = corpo.split("?", 1)[0]
        if corpo.count(":") == 1:
            host, _, porta = corpo.partition(":")
        else:
            host, porta = corpo, "3478"
        host = host.strip("[]").strip()
        try:
            destinos.append((host, int(porta)))
        except ValueError:
            continue
    return destinos


def _probe_turn_once(host: str, porta: int, timeout: float = 1.5) -> bool:
    """Pergunta ao servidor TURN se ele esta vivo, e espera a resposta.

    STUN Binding Request cru: 20 bytes de cabecalho, sem autenticacao. O
    coturn responde a isso mesmo com `use-auth-secret` ligado — autenticacao so
    e exigida para alocar relay, nao para o binding. Se nada volta, ninguem
    atende naquela porta.

    Existe porque `turn_configured` conferia apenas se as variaveis estavam
    preenchidas. Numa consulta real, elas estavam — e o contêiner do coturn
    nunca havia subido, porque o servico tem `profiles: ["webrtc"]` no compose
    e nao entra em `docker compose up` comum. A checagem dizia "configurado" e
    a chamada nao conectava; nada no sistema ligava as duas coisas.
    """
    transacao = secrets.token_bytes(12)
    # tipo=0x0001 (Binding Request), comprimento=0, magic cookie, transacao.
    # Escrito em hexadecimal de proposito: literal de byte com escapes e
    # exatamente o que se corrompe quando este arquivo e editado por
    # script — e foi o que aconteceu ao escrever esta funcao, no mesmo dia
    # em que a varredura de bytes de controle nasceu. bytes.fromhex nao tem
    # escape nenhum, entao nao ha o que corromper.
    #   0001 = Binding Request | 0000 = comprimento | 2112a442 = magic cookie
    pedido = bytes.fromhex("00010000" "2112a442") + transacao
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        sock.sendto(pedido, (host, porta))
        resposta, _ = sock.recvfrom(1024)
        # 0x0101 = Binding Success. Conferir a transacao impede aceitar
        # pacote perdido de outra conversa como se fosse resposta nossa.
        return (
            len(resposta) >= 20
            and resposta[0:2] == bytes.fromhex("0101")
            and resposta[8:20] == transacao
        )
    except Exception:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def turn_reachable() -> tuple[bool, str]:
    """O TURN responde? Com cache curto, para nao sondar a cada /health."""
    global _TURN_PROBE_CACHE
    if not FROID_TURN_URLS or not FROID_TURN_SECRET:
        return False, "TURN nao configurado"
    agora = time.time()
    quando, alcancavel, detalhe = _TURN_PROBE_CACHE
    if agora - quando < FROID_TURN_PROBE_TTL_SECONDS:
        return alcancavel, detalhe
    destinos = _turn_endpoints()
    if not destinos:
        _TURN_PROBE_CACHE = (agora, False, "nenhuma URL de TURN interpretavel")
        return _TURN_PROBE_CACHE[1], _TURN_PROBE_CACHE[2]
    respondendo = [f"{h}:{p}" for h, p in destinos if _probe_turn_once(h, p)]
    if respondendo:
        _TURN_PROBE_CACHE = (agora, True, f"responde: {', '.join(respondendo)}")
    else:
        alvos = ", ".join(f"{h}:{p}" for h, p in destinos)
        _TURN_PROBE_CACHE = (
            agora,
            False,
            f"nenhum servidor TURN respondeu ao STUN binding em {alvos} — "
            "o contêiner do relay pode não estar no ar (o serviço froid-turn "
            "tem profiles:[webrtc] e não sobe em 'docker compose up' comum), "
            "ou as portas 3478/udp e 49160-49200/udp podem estar fechadas",
        )
    return _TURN_PROBE_CACHE[1], _TURN_PROBE_CACHE[2]

FROID_SESSION_REPORTS_PATH = os.getenv(
    "FROID_SESSION_REPORTS_PATH",
    "/data/session_reports.json",
)
FROID_IDENTITY_STATE_PATH = os.getenv(
    "FROID_IDENTITY_STATE_PATH",
    "/data/identity_state.json",
)
FROID_LEGACY_REPORT_OWNER = os.getenv(
    "FROID_LEGACY_REPORT_OWNER",
    "fbenhayon@gmail.com",
)
FROID_ADMIN_EMAILS = {
    email.strip().lower()
    for email in os.getenv("FROID_ADMIN_EMAILS", "fbenhayon@gmail.com").split(",")
    if email.strip()
}
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_AUTH_CLIENT_ID = (
    os.getenv("GOOGLE_AUTH_CLIENT_ID", "").strip() or GOOGLE_CLIENT_ID
)
GOOGLE_CALENDAR_CLIENT_ID = (
    os.getenv("GOOGLE_CALENDAR_CLIENT_ID", "").strip() or GOOGLE_CLIENT_ID
)
GOOGLE_CALENDAR_CLIENT_SECRET = (
    os.getenv("GOOGLE_CALENDAR_CLIENT_SECRET", "").strip() or GOOGLE_CLIENT_SECRET
)
GOOGLE_AUTH_DEV_FALLBACK = os.getenv("GOOGLE_AUTH_DEV_FALLBACK", "false").lower() in {"1", "true", "yes", "on"}
GOOGLE_CALENDAR_SCOPES = [
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.owned",
]
FROID_LOCAL_AUTH_PASSWORD = os.getenv("FROID_LOCAL_AUTH_PASSWORD", "")
FROID_LOCAL_AUTH_EMAILS = {
    email.strip().lower()
    for email in os.getenv("FROID_LOCAL_AUTH_EMAILS", "").split(",")
    if email.strip()
}
STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_CURRENCY = os.getenv("STRIPE_CURRENCY", "brl")
STRIPE_SUBSCRIPTION_PRICE_IDS = {
    code: os.getenv(f"STRIPE_PRICE_{code.upper()}", "").strip()
    for code in SESSION_PACKAGES
}
FROID_SUBSCRIPTIONS_REQUIRED = os.getenv(
    "FROID_SUBSCRIPTIONS_REQUIRED", "false"
).lower() in {"1", "true", "yes", "on"}
# Fase 7.4 etapa 5: comercio V1 aposentado. Ligado, checkout, confirmacao,
# recarga e webhook V1 respondem 410 e a recarga automatica nunca chama o
# Stripe — toda conta de atendimento ja esta na carteira V2, onde um credito V1
# seria recusado (cliente cobrado sem receber). Volta atras sem deploy.
FROID_V1_COMMERCE_RETIRED = os.getenv(
    "FROID_V1_COMMERCE_RETIRED", "false"
).lower() in {"1", "true", "yes", "on"}


def _v1_commerce_retired_guard() -> None:
    if FROID_V1_COMMERCE_RETIRED:
        raise HTTPException(
            status_code=410,
            detail="compra pelo sistema antigo encerrada; use Administrativo > Psique V2",
        )
# LAPIDE: FROID_PROFESSIONAL_APPROVAL_REQUIRED, retirada em 09/09/2026.
#
# A chave punha todo cadastro novo em `access_approval_status="pending"` e o
# deixava esperando a liberacao manual do FROID. Fazia sentido na fase
# controlada de testes; na fase operacional ela e um cliente parado na porta
# com o cartao na mao. Decisao do dono: cadastro concluido entra.
#
# O que NAO foi retirado, e nao pode ser: a suspensao. Um acesso concedido
# continua podendo ser cortado por endpoint administrativo auditado, e os tres
# portoes (middleware HTTP, feature access e websocket) continuam recusando
# conta suspensa ou rejeitada. O que acabou foi a ESPERA PREVIA, nao o
# controle.
#
# Nao reintroduza a chave sem reintroduzir junto a tela que diz a pessoa o que
# ela esta esperando e ate quando. Foi a falta dessa tela — e nao o portao —
# que produziu conta paga presa em /admin sem saida.
# Cadastro proprio (sem Google). Desligar aqui fecha /api/auth/register sem
# derrubar quem ja tem senha: o login continua valendo.
FROID_REGISTRATION_ENABLED = os.getenv(
    "FROID_REGISTRATION_ENABLED", "true"
).lower() in {"1", "true", "yes", "on"}
# Piso de 6 por decisao de produto: cadastro curto perde menos gente na porta.
# O que sustenta a credencial nao e o comprimento e sim o resto do conjunto —
# e-mail verificado antes de a conta valer, PBKDF2 com 120k iteracoes, limite
# de 10 tentativas por e-mail a cada 15 min e exigencia de letra e numero, que
# tira do caminho justamente "123456" e "senha".
FROID_PASSWORD_MIN_LENGTH = max(
    6, int(os.getenv("FROID_PASSWORD_MIN_LENGTH", "6") or "6")
)
FROID_EMAIL_VERIFICATION_TTL_SECONDS = max(
    900, int(os.getenv("FROID_EMAIL_VERIFICATION_TTL_SECONDS", "86400") or "86400")
)
FROID_PASSWORD_RESET_TTL_SECONDS = max(
    300, int(os.getenv("FROID_PASSWORD_RESET_TTL_SECONDS", "3600") or "3600")
)
FROID_ALLOW_LOCAL_BILLING_FALLBACK = os.getenv(
    "FROID_ALLOW_LOCAL_BILLING_FALLBACK", "false"
).lower() in {"1", "true", "yes", "on"}
# Sessoes de cortesia concedidas no cadastro, para o profissional ou a clinica
# conhecer o produto antes de contratar. Ao esgotar, o acesso volta a seleccao
# de pacotes.
#
# A concessao acontece UMA vez, na criacao do perfil. Regravar o cadastro nao
# renova nada: total_sessions e sempre lido do perfil existente.
#
# Cortesia nao acumula pendencia. Um cliente pagante que fica sem saldo tem a
# sessao entregue e registrada como pendente de acerto — promessa publicada em
# precos.html e que continua valendo para ele. Quem ainda nao comprou nada nao
# tem com o que acertar depois, entao o teste para no numero combinado em vez de
# virar credito nao cobravel.
try:
    FROID_TRIAL_SESSIONS = max(0, int(os.getenv("FROID_TRIAL_SESSIONS", "10")))
except ValueError:
    FROID_TRIAL_SESSIONS = 10
# O PROGRAMA ESCALONADO ESTAVA ANUNCIADO E NAO ERA CUMPRIDO.
#
# `home.html` e `profissionais.html` (as paginas institucionais servidas dentro
# do /app/) prometem "Primeiros 100 profissionais: 20 sessoes gratuitas" e
# "Proximos 100 profissionais: 10 sessoes gratuitas" desde antes de existir
# cortesia nenhuma no servidor. O servidor concedia 5 a todo mundo: o rotulo
# prometia o dobro do que o produto entregava, e quem lia nao tinha como
# perceber. Decisao do dono em 09/09/2026: cumprir o anuncio.
#
# A tabela e a FONTE do numero. As duas paginas sao espelhos dela, e
# `tests/test_cortesia_escalonada.py` confronta o HTML com esta tupla — porque
# numero copiado em prosa comercial diverge em silencio e vira argumento de
# venda errado.
#
# Depois das vagas anunciadas vale FROID_TRIAL_SESSIONS. Com a variavel em 0 a
# cortesia e desligada INTEIRA, tabela inclusive: e a chave que interrompe o
# programa, e uma tabela que sobrevivesse a ela seria uma chave que nao desliga.
FROID_TRIAL_TIERS: tuple[tuple[int, int], ...] = ((100, 20), (100, 10))
FROID_TRIAL_PLAN_ID = "trial-froid"
FROID_TRIAL_CONTACT_EMAIL = "froid@froid.com.br"

# Teto de sessoes entregues sem credito (pendentes de acerto). Ao atingi-lo, o
# profissional/clinica nao inicia novas sessoes ate o administrador regularizar.
# A sessao ja realizada nunca e recusada nem descartada por causa deste limite.
try:
    FROID_MAX_PENDING_SETTLEMENTS = max(
        1, int(os.getenv("FROID_MAX_PENDING_SETTLEMENTS", "10"))
    )
except ValueError:
    FROID_MAX_PENDING_SETTLEMENTS = 10
FROID_LEGAL_ACCEPTANCE_REQUIRED = os.getenv(
    "FROID_LEGAL_ACCEPTANCE_REQUIRED", "false"
).lower() in {"1", "true", "yes", "on"}
FROID_LEGAL_ACCEPTANCE_REQUIRED_BY_JURISDICTION = {
    jurisdiction: os.getenv(
        f"FROID_LEGAL_ACCEPTANCE_REQUIRED_{jurisdiction}",
        "true" if FROID_LEGAL_ACCEPTANCE_REQUIRED else "false",
    ).lower() in {"1", "true", "yes", "on"}
    for jurisdiction in ("BR", "ES", "FR", "US")
}
FROID_LEGAL_AUDIT_HMAC_KEY = os.getenv(
    "FROID_LEGAL_AUDIT_HMAC_KEY", ""
).strip()
TOKEN_CIPHER = TokenCipher.from_csv(os.getenv("FROID_TOKEN_ENCRYPTION_KEYS", ""))
CLINICAL_TEXT_CIPHER = TextCipher.from_csv(
    os.getenv("FROID_CLINICAL_RECORD_ENCRYPTION_KEYS", "")
)
TENANT_STORE = TenantStore.from_env()
FROID_TENANT_AUTHORIZATION_MODE = os.getenv(
    "FROID_TENANT_AUTHORIZATION_MODE", "off"
).strip().lower()
FROID_TENANT_ENFORCEMENT_ORGANIZATIONS = {
    organization_id.strip()
    for organization_id in os.getenv(
        "FROID_TENANT_ENFORCEMENT_ORGANIZATIONS", ""
    ).split(",")
    if organization_id.strip()
}
FROID_SHARED_CREDITS_MODE = os.getenv(
    "FROID_SHARED_CREDITS_MODE", "off"
).strip().lower()
FROID_SHARED_CREDITS_ORGANIZATIONS = {
    organization_id.strip()
    for organization_id in os.getenv(
        "FROID_SHARED_CREDITS_ORGANIZATIONS", ""
    ).split(",")
    if organization_id.strip()
}
if FROID_TENANT_AUTHORIZATION_MODE not in TENANT_AUTHORIZATION_MODES:
    raise RuntimeError(
        "FROID_TENANT_AUTHORIZATION_MODE must be off, observe or enforce"
    )
if FROID_TENANT_AUTHORIZATION_MODE == "enforce" and not TENANT_STORE.enabled:
    raise RuntimeError(
        "Tenant authorization enforcement requires FROID_PERSISTENCE_MODE=dual"
    )
if (
    FROID_TENANT_AUTHORIZATION_MODE == "enforce"
    and not FROID_TENANT_ENFORCEMENT_ORGANIZATIONS
):
    raise RuntimeError(
        "Enforcement requires at least one organization in "
        "FROID_TENANT_ENFORCEMENT_ORGANIZATIONS"
    )
if FROID_SHARED_CREDITS_MODE not in TENANT_AUTHORIZATION_MODES:
    raise RuntimeError("FROID_SHARED_CREDITS_MODE must be off, observe or enforce")
if FROID_SHARED_CREDITS_MODE == "enforce" and (
    not TENANT_STORE.enabled
    or not TENANT_STORE.runtime_database_url
    or not FROID_SHARED_CREDITS_ORGANIZATIONS
):
    raise RuntimeError(
        "Shared credit enforcement requires dual persistence, runtime database "
        "URL and FROID_SHARED_CREDITS_ORGANIZATIONS"
    )

SESSION_USERS = {}
FROID_SESSION_TOKEN_TTL_SECONDS = max(
    300, int(os.getenv("FROID_SESSION_TOKEN_TTL_SECONDS", "28800") or "28800")
)
PATIENT_PORTAL_SESSIONS: Dict[str, dict] = {}
PATIENT_LOGIN_ATTEMPTS: Dict[str, list[float]] = {}

# Baldes genéricos de limitação de taxa (em memória, por processo). Suficiente
# para o servidor único atual; ao escalar para múltiplos workers deve migrar
# para store compartilhado (ver auditoria de segurança).
RATE_LIMIT_BUCKETS: Dict[str, Dict[str, list[float]]] = {}


def _rate_limit_guard(
    bucket: str, key: str, max_hits: int, window_seconds: float, message: str
) -> None:
    """Levanta HTTP 429 se `key` exceder `max_hits` em `window_seconds`.

    Mitiga força bruta em autenticação e enxurradas nos endpoints de ingestão.
    """
    import time as _time

    now = _time.time()
    store = RATE_LIMIT_BUCKETS.setdefault(bucket, {})
    recent = [t for t in store.get(key, []) if t >= now - window_seconds]
    if len(recent) >= max_hits:
        raise HTTPException(status_code=429, detail=message)
    recent.append(now)
    store[key] = recent
    # Poda oportunista para o balde não crescer indefinidamente.
    if len(store) > 4096:
        for k in [k for k, v in store.items() if not v or v[-1] < now - window_seconds]:
            store.pop(k, None)


def _client_ip(request: Request) -> str:
    """IP do cliente considerando o proxy Caddy (X-Forwarded-For)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"
FROID_PATIENT_SESSION_TTL_SECONDS = max(
    900, int(os.getenv("FROID_PATIENT_SESSION_TTL_SECONDS", "7200") or "7200")
)
PROFESSIONAL_PROFILES: Dict[str, dict] = {}
# Cofre de credenciais de quem NAO entra pelo Google. Fica separado do
# perfil de proposito: o perfil e cadastro comercial e clinico, e some
# quando a pessoa refaz o onboarding; a credencial e identidade e nao pode
# ser reescrita por um POST de formulario.
PROFESSIONAL_CREDENTIALS: Dict[str, dict] = {}
PATIENTS: Dict[str, dict] = {}
PATIENTS_BY_CONTACT: Dict[str, str] = {}
SESSION_INVITES: Dict[str, dict] = {}
SESSION_OWNERS: Dict[str, str] = {}
SESSION_ORGANIZATIONS: Dict[str, str] = {}
CONSENT_LEDGER: list[dict] = []
PATIENT_SESSION_ENTRIES: Dict[str, list[dict]] = {}
SESSION_EVENTS: list[dict] = []
SESSION_EVENT_COUNTER = 0
GOOGLE_CALENDAR_CONNECTIONS: Dict[str, dict] = {}
GOOGLE_CALENDAR_OAUTH_STATES: Dict[str, dict] = {}
CALENDAR_TOKEN_MIGRATION_REQUIRED = False
IDENTITY_STATE_LOCK = threading.Lock()


def _local_digits_only(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _local_normalize_email(value: Any) -> str:
    return str(value or "").strip().lower()


def _local_int(value: Any) -> int:
    try:
        return int(value or 0)
    except Exception:
        return 0


def _patient_contact_keys(patient: dict) -> list[str]:
    keys = []
    email = _local_normalize_email(patient.get("email") or "")
    phone = _local_digits_only(patient.get("phone") or "")
    document = _local_digits_only(patient.get("document") or "")
    if email:
        keys.append(f"email:{email}")
    if phone:
        keys.append(f"phone:{phone}")
    if document:
        keys.append(f"document:{document}")
    return keys


def _rebuild_patient_contact_index(
    patients: Dict[str, dict],
    persisted_index: Dict[str, str] | None = None,
) -> Dict[str, str]:
    index: Dict[str, str] = {}
    for contact_key, patient_id in (persisted_index or {}).items():
        if contact_key and str(patient_id) in patients:
            index[str(contact_key)] = str(patient_id)
    for patient_id, patient in patients.items():
        if not isinstance(patient, dict):
            continue
        for contact_key in _patient_contact_keys(patient):
            index[contact_key] = str(patient_id)
    return index


def _load_identity_state() -> None:
    global PROFESSIONAL_PROFILES
    global PROFESSIONAL_CREDENTIALS
    global PATIENTS
    global PATIENTS_BY_CONTACT
    global SESSION_INVITES
    global SESSION_OWNERS
    global SESSION_ORGANIZATIONS
    global CONSENT_LEDGER
    global PATIENT_SESSION_ENTRIES
    global SESSION_EVENTS
    global SESSION_EVENT_COUNTER
    global GOOGLE_CALENDAR_CONNECTIONS
    global CALENDAR_TOKEN_MIGRATION_REQUIRED

    if not FROID_IDENTITY_STATE_PATH or not os.path.exists(FROID_IDENTITY_STATE_PATH):
        return
    try:
        with open(FROID_IDENTITY_STATE_PATH, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except Exception:
        return
    if not isinstance(state, dict):
        return

    raw_profiles = state.get("professional_profiles")
    if isinstance(raw_profiles, dict):
        PROFESSIONAL_PROFILES = {
            _local_normalize_email(email): profile
            for email, profile in raw_profiles.items()
            if _local_normalize_email(email) and isinstance(profile, dict)
        }

    raw_credentials = state.get("professional_credentials")
    if isinstance(raw_credentials, dict):
        PROFESSIONAL_CREDENTIALS = {
            _local_normalize_email(email): credential
            for email, credential in raw_credentials.items()
            if _local_normalize_email(email) and isinstance(credential, dict)
        }

    raw_patients = state.get("patients")
    if isinstance(raw_patients, dict):
        PATIENTS = {
            str(patient_id): patient
            for patient_id, patient in raw_patients.items()
            if patient_id and isinstance(patient, dict)
        }

    persisted_contact_index = state.get("patients_by_contact")
    PATIENTS_BY_CONTACT = _rebuild_patient_contact_index(
        PATIENTS,
        persisted_contact_index if isinstance(persisted_contact_index, dict) else {},
    )

    raw_invites = state.get("session_invites")
    raw_session_owners = state.get("session_owners")
    if isinstance(raw_session_owners, dict):
        SESSION_OWNERS = {
            str(session_id): _local_normalize_email(email)
            for session_id, email in raw_session_owners.items()
            if session_id and _local_normalize_email(email)
        }
    raw_session_organizations = state.get("session_organizations")
    if isinstance(raw_session_organizations, dict):
        SESSION_ORGANIZATIONS = {
            str(session_id): str(organization_id)
            for session_id, organization_id in raw_session_organizations.items()
            if session_id and organization_id
        }
    if isinstance(raw_invites, dict):
        SESSION_INVITES = {
            str(token): invite
            for token, invite in raw_invites.items()
            if token and isinstance(invite, dict)
        }
        for invite in SESSION_INVITES.values():
            session_id = str(invite.get("session_id") or "")
            owner_email = _local_normalize_email(invite.get("professional_email") or "")
            if session_id and owner_email:
                SESSION_OWNERS[session_id] = owner_email
            organization_id = str(invite.get("organization_id") or "")
            if session_id and organization_id:
                SESSION_ORGANIZATIONS[session_id] = organization_id

    raw_ledger = state.get("consent_ledger")
    if isinstance(raw_ledger, list):
        CONSENT_LEDGER = [item for item in raw_ledger if isinstance(item, dict)]

    raw_entries = state.get("patient_session_entries")
    if isinstance(raw_entries, dict):
        PATIENT_SESSION_ENTRIES = {
            str(session_id): [item for item in entries if isinstance(item, dict)]
            for session_id, entries in raw_entries.items()
            if isinstance(entries, list)
        }

    raw_events = state.get("session_events")
    if isinstance(raw_events, list):
        SESSION_EVENTS = [item for item in raw_events if isinstance(item, dict)][-500:]

    # ADMIN_AUDIT_EVENTS is now stored in PostgreSQL; not loaded into memory.

    max_event_id = max(
        [_local_int(event.get("id")) for event in SESSION_EVENTS if isinstance(event, dict)]
        or [0]
    )
    SESSION_EVENT_COUNTER = max(_local_int(state.get("session_event_counter")), max_event_id)

    raw_calendar_connections = state.get("google_calendar_connections")
    if isinstance(raw_calendar_connections, dict):
        GOOGLE_CALENDAR_CONNECTIONS = {}
        for email, connection in raw_calendar_connections.items():
            normalized_email = _local_normalize_email(email)
            if not normalized_email or not isinstance(connection, dict):
                continue
            has_plaintext = any(connection.get(field) for field in TOKEN_FIELDS)
            if TOKEN_CIPHER:
                try:
                    revealed = TOKEN_CIPHER.reveal(connection)
                    revealed.pop("token_storage_locked", None)
                    revealed.pop("token_storage_error", None)
                    GOOGLE_CALENDAR_CONNECTIONS[normalized_email] = revealed
                    CALENDAR_TOKEN_MIGRATION_REQUIRED = (
                        CALENDAR_TOKEN_MIGRATION_REQUIRED
                        or has_plaintext
                        or TOKEN_CIPHER.needs_rotation(connection)
                    )
                except TokenEncryptionError:
                    LOGGER.exception("Unable to decrypt stored Google OAuth tokens")
                    locked = {
                        key: value for key, value in connection.items()
                        if key not in TOKEN_FIELDS
                    }
                    locked["token_storage_locked"] = True
                    locked["token_storage_error"] = True
                    GOOGLE_CALENDAR_CONNECTIONS[normalized_email] = locked
            else:
                metadata = {
                    key: value for key, value in connection.items()
                    if key not in TOKEN_FIELDS
                }
                metadata["token_storage_locked"] = True
                GOOGLE_CALENDAR_CONNECTIONS[normalized_email] = metadata


def _identity_state_snapshot() -> dict:
    calendar_connections = {}
    for email, connection in GOOGLE_CALENDAR_CONNECTIONS.items():
        if TOKEN_CIPHER:
            calendar_connections[email] = TOKEN_CIPHER.protect(connection)
        else:
            calendar_connections[email] = {
                key: value for key, value in connection.items()
                if key not in TOKEN_FIELDS
            }
    return {
        "schema_version": "froid-identity-state-v1",
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "professional_profiles": PROFESSIONAL_PROFILES,
        "professional_credentials": PROFESSIONAL_CREDENTIALS,
        "patients": PATIENTS,
        "patients_by_contact": PATIENTS_BY_CONTACT,
        "session_invites": SESSION_INVITES,
        "session_owners": SESSION_OWNERS,
        "session_organizations": SESSION_ORGANIZATIONS,
        "consent_ledger": CONSENT_LEDGER[-2000:],
        "patient_session_entries": PATIENT_SESSION_ENTRIES,
        "session_events": SESSION_EVENTS[-500:],
        "session_event_counter": SESSION_EVENT_COUNTER,
        "google_calendar_connections": calendar_connections,
    }


def _save_identity_state() -> None:
    if not FROID_IDENTITY_STATE_PATH:
        return
    with IDENTITY_STATE_LOCK:
        state_dir = os.path.dirname(FROID_IDENTITY_STATE_PATH) or "."
        os.makedirs(state_dir, exist_ok=True)
        tmp_path = f"{FROID_IDENTITY_STATE_PATH}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as state_file:
            json.dump(_identity_state_snapshot(), state_file, ensure_ascii=False, indent=2)
        os.replace(tmp_path, FROID_IDENTITY_STATE_PATH)
        os.chmod(FROID_IDENTITY_STATE_PATH, 0o600)
    _mirror_legacy_state_to_postgres()


_load_identity_state()

# A BASE INTERNA DIZIA COISAS QUE O CODIGO NAO FAZ.
#
# Estas linhas sao recuperadas por similaridade e injetadas no prompt do FROID
# Explica como "Fonte interna FROID". Revisadas em 06/09/2026 contra o que
# `froid_voice.extract_voice_features` e `froid_core` de fato calculam, quatro
# delas estavam erradas — e erradas de um jeito que o profissional nao teria
# como perceber:
#
#   - jitter descrito como "derivado de ZCR escalado". Nao e, em ramo nenhum:
#     no ramo real e perturbacao relativa do periodo entre quadros vozeados;
#     no ramo de substituicao e desvio padrao sobre media do vetor espectral.
#   - shimmer descrito como "variacao relativa do envelope RMS". Isso descreve
#     o ramo de substituicao; no ramo real e perturbacao relativa da amplitude
#     entre quadros vozeados.
#   - sub-harmonicos apresentados como reflexo de "tremores do sistema nervoso
#     autonomo", e a combinacao AU15/AU20 como sinal de "retraumatizacao".
#     As duas afirmam fisiologia que o FROID nao mede, e as duas contradizem
#     `knowledge/approved/.../FROID_Fronteira_Medida_Interpretacao.md`, que ja
#     e documento aprovado.
#
# O efeito pratico era o pior possivel: o modelo recebia, no mesmo prompt, uma
# fonte interna afirmando correlato clinico e uma instrucao proibindo
# diagnosticar. Ele dividia a diferenca, e o que saia era a ressalva generica
# que o profissional reclamou.
#
# As chaves que nomeavam um construto clinico ("mfcc7_depressao") foram
# renomeadas: a chave aparece como `source` em /api/knowledge, e um nome de
# campo tambem afirma.
KNOWLEDGE_BASE = {
    "froid_zonas": "As 12 Zonas de Percepcao FROID sao particoes do espaco de sinal medido, derivadas de bandas do espectro vocal e dos sinais faciais. Cada zona tem um eixo de leitura (por exemplo, Zona 12: Crencas e Acoes Conflitantes vs. Congruentes), que e vocabulario clinico e nao categoria diagnostica. Nao existe zona boa ou ruim.",
    "ipm_velocimetro": "O IPM mede a intensidade global da ativacao expressiva contra o REPOUSO DO PROPRIO PACIENTE medido na calibracao da sessao. IPM 50 significa ativacao igual ao repouso dele, nao um valor medio populacional. E magnitude sem direcao: a direcao vem do IDM.",
    "idm_direcao": "O IDM e a media com sinal dos desvios das 12 zonas: positivo indica energia acima da linha de base, negativo abaixo. IDM proximo de zero pode ser equilibrio ou cancelamento entre zonas que se moveram em direcoes opostas, e por isso o mapa zonal completo e exibido ao lado do resumo.",
    "mfcc7_cepstral": "MFCC7 e MFCC9 sao coeficientes cepstrais em escala mel que descrevem detalhe do envelope espectral, associado a configuracao do trato vocal e a estabilidade de timbre. Nao ha limiar de MFCC para condicao clinica alguma, e um coeficiente cepstral nao tem interpretacao absoluta util: le-se contra a linha de base do proprio paciente e em conjunto com pausas, F0 e cadencia.",
    "mfcc9_cepstral": "Deltas e delta-deltas de MFCC descrevem dinamica — variacao e aceleracao do coeficiente. Aceleracao cepstral elevada e um fato de dinamica do sinal, descritivel como instabilidade de timbre ou de formante; chama-la de contracao espastica de corda vocal excede a medida, porque seria afirmacao fisiologica que exigiria verificacao instrumental direta.",
    "shimmer_bioacustico": "Shimmer no FROID e a perturbacao relativa media da amplitude RMS entre quadros vozeados consecutivos (quadros de 40 ms, salto de 20 ms). Nao e shimmer em dB e nao se compara a limiar da literatura fonetica, porque a unidade de analise e o quadro e nao o ciclo glotal. Quando nao ha PCM real do paciente, o motor cai num ramo de substituicao, e o campo voice_features_source declara qual ramo produziu o numero.",
    "jitter_bioacustico": "Jitter no FROID e a perturbacao relativa media do periodo entre quadros vozeados consecutivos, nao o jitter local ciclo a ciclo do Praat: limiares normativos daquela literatura nao se aplicam. Ganha sentido sustentado junto de Shimmer, alteracao de F0 e mudanca de cadencia, sempre contra a linha de base do proprio paciente.",
    "f0_bioacustico": "F0 e a mediana da frequencia fundamental dos quadros vozeados. A variabilidade costuma informar mais que o valor: F0 estavel no mesmo patamar e achatamento prosodico, e F0 no mesmo patamar com variabilidade alta e outra coisa. F0 depende fortemente de sexo, idade e anatomia, entao comparacao entre pacientes nao tem sentido.",
    "zcr_bioacustico": "ZCR e a taxa de cruzamento por zero da forma de onda. Sobe com conteudo de alta frequencia, e fricativas elevam ZCR por razao puramente fonetica. Alteracao isolada de ZCR, sem nenhum outro canal acompanhando, aponta microfone, ambiente ou supressao de ruido antes de apontar qualquer coisa sobre o paciente.",
    "bandas_de_modulacao": "As bandas delta, theta, alpha, beta e gama do FROID sao fracoes da energia do espectro de MODULACAO da envoltoria da fala, e a homonimia com bandas de EEG e coincidencia de nomenclatura de faixa: o FROID nao mede atividade cerebral. Descrevem estrutura temporal da fala, e nao ha estudo publicado que estabeleca ponte entre elas e categoria diagnostica em saude mental.",
    "sub_harmonicos": "As tres faixas sub-harmonicas (5-12, 12-20 e 20-40 Hz) sao percentuais da energia de modulacao da envoltoria, invariantes a ganho de microfone e a duracao da janela por serem fracoes. Descrevem estrutura temporal do sinal; nao medem tremor do sistema nervoso autonomo, e material antigo do FROID que afirme isso e remanescente a corrigir.",
    "indices_dna": "Os indices com prefixo DNA sao desvios RELATIVOS contra a linha de base do paciente, limitados entre 0 e 1. O limite inferior importa na leitura: o indice nao pode ser negativo, e queda abaixo da base produz o mesmo 0 que estar exatamente na base. Os compostos que envolvem face (flooding e somatoafetivo) sao multiplicados por 2,5 quando ha dissonancia facial confirmada, o que significa que rosto fora de quadro derruba o indice sem que a voz tenha mudado.",
    "facs_dissonancia_facial": "A dissonancia facial no FROID e a coocorrencia de Unidades de Acao incompativeis — por exemplo sorriso (AU12) sobre compressao labial (AU23/AU24). Seis das doze zonas tem regra facial propria, cada uma com sua assinatura de AUs. A regra descreve o padrao facial observado e nada alem dele: nao ha inferencia sobre historia de vida, sobrecarga fisiologica ou estado que nao tenha sido expresso.",
    "procedencia_da_medida": "Todo indice do FROID declara a procedencia do que entrou no calculo: voice_features_source, f0_source e facs_source dizem se a leitura veio de PCM e face reais ou de ramo de substituicao. Indice em branco significa NAO MEDIDO, nunca zero, e nunca o ultimo valor conhecido.",
    "fronteira_medida_interpretacao": "O FROID mede sinal acustico e visual. Nenhum indice tem norma populacional ou validade convergente estabelecida contra instrumento psicometrico, e o produto nao emite escore de risco nem classifica a pessoa. A medida e do sistema; a hipotese clinica e do profissional.",
    "ref_mfcc_davis_mermelstein": "Referencia cientifica: Davis e Mermelstein (1980) introduzem representacoes cepstrais em escala Mel para modelagem espectral da fala, fundamento conceitual dos MFCCs.",
    "ref_opensmile_eyben": "Referencia cientifica: Eyben, Wollmer e Schuller (2010) descrevem o openSMILE como toolkit para extracao de features acusticas em fala, musica e reconhecimento afetivo.",
    "ref_facs_ekman": "Referencia cientifica: Ekman, Friesen e Hager consolidam o Facial Action Coding System (FACS), base para codificacao de unidades de acao facial, intensidade e combinacoes expressivas.",
    "ref_praat_boersma": "Referencia cientifica: Boersma e Weenink/Praat sustentam analises acusticas como F0, Jitter, Shimmer e parametros fonatorios em fonetica computacional.",
    "ref_phq9_kroenke": "Referencia cientifica: Kroenke, Spitzer e Williams (2001) validam o PHQ-9 como medida breve de gravidade depressiva.",
    "ref_hamilton_hamd": "Referencia cientifica: Hamilton (1960) estabelece escala clinica para depressao, incluindo sintomas somaticos, retardo e ansiedade.",
    "ref_ymrs_young": "Referencia cientifica: Young, Biggs, Ziegler e Meyer (1978) apresentam a Young Mania Rating Scale para avaliacao de severidade maniforme.",
    # 04/12/2026: a ficha da CADENCIA e das P/MIN FALA (explica_clinico) cita
    # Yamamoto desde 11/11/2026, mas o acervo nao tinha a fonte, e o teste de
    # espelho de nome acusava. O texto e so o que foi conferido no artigo
    # naquele dia (commit 1407a210), sem acrescimo.
    "ref_yamamoto_fala": "Referencia cientifica: Yamamoto et al. (2020), PLOS ONE: em entrevista de 10 minutos (estudo japones), quanto mais grave a depressao, mais lenta a fala, com correlacao de -0,378 com a HAMD-17. E contexto de literatura, nao faixa: o paciente e comparado consigo mesmo.",
    "governanca_lgpd": "Benchmarks populacionais devem usar dados anonimizados e agregados. O FROID aplica k-anonimato minimo para reduzir risco de reidentificacao.",
}

# Aqui existia "mania_ativacao": "A ativacao de mania acompanha pitch/F0
# elevado, loudness, taxa acelerada de fala e fluxo espectral mais incisivo."
#
# Lapide, e nao limpeza silenciosa. A frase era uma afirmacao clinica sem
# citacao, recuperada como "Fonte interna FROID" e apresentada ao modelo com o
# mesmo peso das referencias verificadas. O FROID nao mede mania, nao tem
# estudo de validade convergente para nenhum indice e nao classifica a pessoa;
# a escala validada para severidade maniforme continua na base, com autoria e
# ano, em `ref_ymrs_young`. Nao a reintroduza sem fonte.


KNOWLEDGE_SOURCE_LABELS = {
    "froid_zonas": "Fonte interna FROID: Zonas de Percepcao",
    "ipm_velocimetro": "Fonte interna FROID: IPM",
    "idm_direcao": "Fonte interna FROID: IDM",
    "mfcc7_cepstral": "Fonte interna FROID: coeficientes cepstrais",
    "mfcc9_cepstral": "Fonte interna FROID: dinamica cepstral (deltas)",
    "shimmer_bioacustico": "Fonte interna FROID: Shimmer bioacustico",
    "jitter_bioacustico": "Fonte interna FROID: Jitter bioacustico",
    "f0_bioacustico": "Fonte interna FROID: F0 bioacustico",
    "zcr_bioacustico": "Fonte interna FROID: ZCR bioacustico",
    "bandas_de_modulacao": "Fonte interna FROID: bandas de modulacao vocal",
    "sub_harmonicos": "Fonte interna FROID: faixas sub-harmonicas",
    "indices_dna": "Fonte interna FROID: indices DNA",
    "facs_dissonancia_facial": "Fonte interna FROID: dissonancia facial",
    "procedencia_da_medida": "Fonte interna FROID: procedencia da medida",
    "fronteira_medida_interpretacao": "Fonte interna FROID: fronteira medida/interpretacao",
    "governanca_lgpd": "Fonte interna FROID: governanca e anonimizacao",
    "ref_mfcc_davis_mermelstein": "Referencia cientifica: Davis e Mermelstein (1980), MFCC",
    "ref_opensmile_eyben": "Referencia cientifica: Eyben, Wollmer e Schuller (2010), openSMILE",
    "ref_facs_ekman": "Referencia cientifica: Ekman, Friesen e Hager, FACS",
    "ref_praat_boersma": "Referencia cientifica: Boersma e Weenink, Praat/acustica vocal",
    "ref_phq9_kroenke": "Referencia cientifica: Kroenke, Spitzer e Williams (2001), PHQ-9",
    "ref_hamilton_hamd": "Referencia cientifica: Hamilton (1960), HAM-D",
    "ref_ymrs_young": "Referencia cientifica: Young et al. (1978), YMRS",
    "ref_yamamoto_fala": "Referencia cientifica: Yamamoto et al. (2020), PLOS ONE, fala e gravidade da depressao",
}


SCIENTIFIC_CITATION_MARKERS = {
    "referencia cientifica",
    "referência científica",
    "davis",
    "mermelstein",
    "eyben",
    "wollmer",
    "schuller",
    "opensmile",
    "ekman",
    "friesen",
    "hager",
    "facs",
    "boersma",
    "weenink",
    "praat",
    "kroenke",
    "spitzer",
    "williams",
    "phq-9",
    "phq9",
    "hamilton",
    "ham-d",
    "hamd",
    "young",
    "ymrs",
    # 04/12/2026: sem estes, a linha "- Yamamoto et al. (2020), PLOS ONE..."
    # escrita pelo modelo sem o prefixo "Referencia cientifica:" seria cortada
    # da secao de referencias da resposta, embora a ficha a cite.
    "yamamoto",
    "plos one",
    "doi",
    "pubmed",
    "journal",
    "bibliografia cientifica",
    "artigo",
    "paper",
}


def _is_scientific_citation(citation: str) -> bool:
    normalized = _normalize_search_text(citation)
    return any(marker in normalized for marker in SCIENTIFIC_CITATION_MARKERS)


def _scientific_citations(citations: List[str]) -> List[str]:
    return sorted(
        {
            str(citation or "").strip()
            for citation in citations
            if str(citation or "").strip() and _is_scientific_citation(str(citation))
        }
    )


def _sanitize_reference_sections(text: str) -> str:
    value = str(text or "").strip()
    if not value:
        return value
    match = re.search(r"\n\s*refer[^\n]*utilizad[^\n]*\n", value, flags=re.IGNORECASE)
    if not match:
        return value
    before = value[: match.start()].rstrip()
    reference_block = value[match.end() :].strip()
    lines = [
        line.strip()
        for line in reference_block.splitlines()
        if line.strip().startswith(("-", "*"))
    ]
    scientific_lines = [
        line
        for line in lines
        if _is_scientific_citation(line)
    ]
    if not scientific_lines:
        return before
    return f"{before}\n\nReferencias utilizadas:\n" + "\n".join(scientific_lines)


class FroidExplicaQuery(BaseModel):
    query_text: str = Field(..., min_length=1)
    patient_id: Optional[str] = None
    session_id: Optional[str] = None
    context: Dict[str, Any] = Field(default_factory=dict)
    conversation_history: List[Dict[str, str]] = Field(default_factory=list)
    response_locale: str = "pt-BR"


class FroidExplicaResponse(BaseModel):
    result_text: str
    engine_used: str
    citations: List[str] = Field(default_factory=list)
    safety_check_passed: bool
    intent: str = "knowledge"


class PatientPortalLoginRequest(BaseModel):
    # Aceita CPF OU e-mail no mesmo campo. O aceite do convite deixou de exigir
    # CPF, e sem esta alternativa quem entrou sem informar documento nunca mais
    # consegue voltar ao portal.
    document: str = ""
    email: str = ""
    password: str = ""


class PatientGoogleLoginRequest(BaseModel):
    credential: str = Field(..., min_length=20)


class PatientPasswordUpdate(BaseModel):
    current_password: str = ""
    new_password: str = Field(..., min_length=8, max_length=256)
    password_confirm: str = Field(..., min_length=8, max_length=256)


class PatientPasswordResetRequest(BaseModel):
    # Mesmo campo do login: quem entrou pelo convite informando só o e-mail não
    # tem CPF cadastrado, e quem informou CPF não lembra qual endereço usou.
    document: str = ""
    email: str = ""


class PatientPasswordResetConfirm(BaseModel):
    # Sem min_length no modelo: o comprimento é checado na rota para a pessoa
    # receber a queixa em português, e não um 422 de validação de schema.
    token: str = ""
    password: str = ""
    password_confirm: str = ""


class PatientPortalProfileUpdate(BaseModel):
    name: str = ""
    phone: str = ""
    document: str = ""
    birth_date: str = ""


class PatientConsentPreferences(BaseModel):
    patient_tcle: bool = False
    terms_of_use: bool
    privacy_policy: bool
    sensitive_data_processing: bool
    audio_video_processing: bool


class ClinicalNoteCreate(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class DataSubjectRequestCreate(BaseModel):
    request_type: str
    organization_id: str = ""
    details: str = Field(default="", max_length=4000)


class DataSubjectRequestUpdate(BaseModel):
    status: str
    response_summary: str = Field(default="", max_length=4000)
    legal_basis: str = Field(default="", max_length=1000)
    retention_exception: str = Field(default="", max_length=2000)


DATA_SUBJECT_REQUEST_TYPES = {
    "access", "correction", "portability", "processing_information",
    "consent_withdrawal", "restriction", "deletion", "anonymization",
    "automated_review",
}
DATA_SUBJECT_REQUEST_STATUSES = {
    "submitted", "identity_verified", "in_review", "awaiting_information",
    "approved", "partially_approved", "denied", "completed", "cancelled",
}


def _clean_llm_text(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if "\n" in cleaned:
            first, rest = cleaned.split("\n", 1)
            cleaned = rest if first.strip().lower() in {"json", "sql"} else cleaned
    return cleaned.strip()


def _normalize_search_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").lower()).strip()


# O JSON que o passo de SQL do Data-FROID exige. Com o Claude, a forma e
# garantida pela API (saida estruturada), e nao apenas pedida no texto da
# instrucao — o caminho Gemini ignorava o pedido de JSON ate 18/10/2026.
_ESQUEMA_SQL_DO_DATA_FROID: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "result_sql": {"type": "string"},
        "cohort_sql": {"type": "string"},
    },
    "required": ["result_sql", "cohort_sql"],
    "additionalProperties": False,
}


_CLIENTE_CLAUDE: Dict[str, Any] = {}


def _cliente_claude(anthropic_module: Any) -> Any:
    """Um cliente por processo (revisao 20/10/2026, item 17): o SDK mantem o
    pool de conexoes, e um cliente por chamada o descartava a cada pergunta.
    Recriado se a chave, o tempo limite ou o proprio modulo mudarem (os
    testes trocam o modulo por um duble)."""
    chave = (ANTHROPIC_API_KEY, FROID_EXPLICA_CLAUDE_TIMEOUT)
    # O modulo fica guardado por referencia, nao por id(): um id() de modulo
    # descartado pode ser reusado pelo seguinte, e o cliente velho responderia.
    if _CLIENTE_CLAUDE.get("modulo") is not anthropic_module or _CLIENTE_CLAUDE.get("chave") != chave:
        _CLIENTE_CLAUDE["modulo"] = anthropic_module
        _CLIENTE_CLAUDE["chave"] = chave
        # Uma nova tentativa, nao duas: dentro do laco cada tentativa e um
        # turno inteiro de novo (item 19). 429 e 5xx continuam cobertos.
        _CLIENTE_CLAUDE["cliente"] = anthropic_module.Anthropic(
            api_key=ANTHROPIC_API_KEY,
            timeout=FROID_EXPLICA_CLAUDE_TIMEOUT,
            max_retries=1,
        )
    return _CLIENTE_CLAUDE["cliente"]


def _laco_de_ferramentas(
    client: Any,
    chamada: Dict[str, Any],
    messages: List[Dict[str, Any]],
    acervo: Optional[explica_ferramentas.Acervo],
) -> Any:
    """Chama o modelo ate ele parar de pedir ferramenta; devolve a resposta final.

    Sem acervo e uma chamada so. Com acervo, cada turno executa os pedidos e
    devolve todos os resultados numa so mensagem. Teto de turnos
    (MAX_TURNOS_DE_FERRAMENTA) e orcamento de tempo (FROID_EXPLICA_ORCAMENTO_S):
    atingido um deles, a chamada seguinte vai com `tool_choice` none e o
    modelo responde com o que tem. Extraido de `_claude_responde` na revisao
    de 20/10/2026 (item 23).
    """
    turnos = 0
    inicio = time.monotonic()
    while True:
        response = client.beta.messages.create(messages=messages, **chamada)
        if acervo is None or getattr(response, "stop_reason", None) != "tool_use":
            return response
        turnos += 1
        sem_tempo = time.monotonic() - inicio > FROID_EXPLICA_ORCAMENTO_S
        if turnos > MAX_TURNOS_DE_FERRAMENTA or sem_tempo:
            if chamada.get("tool_choice"):
                # Ja pedimos a resposta final e o modelo pediu ferramenta
                # de novo: nao ha mais o que fazer com este motor.
                LOGGER.warning(
                    "FROID Explica: o modelo pediu ferramenta depois do pedido "
                    "de resposta final; este motor nao respondeu"
                )
                return response
            # Ate 20/10/2026 o teto descartava os turnos ja pagos: a
            # resposta saia vazia e a pergunta caia para o proximo motor,
            # sem ferramenta nenhuma. Agora os pedidos deste turno ainda
            # sao atendidos e a chamada seguinte vai com `tool_choice`
            # none: o modelo responde com o que tem. `none` e o unico
            # valor compativel com raciocinio estendido alem de `auto`.
            LOGGER.warning(
                "FROID Explica: %s; pedindo a resposta final com o que ha",
                f"orcamento de {FROID_EXPLICA_ORCAMENTO_S:.0f} s esgotado apos {turnos} turnos"
                if sem_tempo and turnos <= MAX_TURNOS_DE_FERRAMENTA
                else f"teto de {MAX_TURNOS_DE_FERRAMENTA} turnos de ferramenta atingido",
            )
            chamada["tool_choice"] = {"type": "none"}
        pedidos = [
            bloco
            for bloco in (getattr(response, "content", None) or [])
            if getattr(bloco, "type", "") == "tool_use"
        ]
        # A resposta inteira volta como veio (inclusive os blocos de
        # raciocinio): o modelo precisa dela para continuar.
        messages.append({"role": "assistant", "content": response.content})
        resultados: List[Dict[str, Any]] = []
        for pedido in pedidos:
            conteudo, e_erro = explica_ferramentas.executar(
                acervo, str(getattr(pedido, "name", "")), getattr(pedido, "input", None)
            )
            item: Dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": getattr(pedido, "id", ""),
                "content": conteudo,
            }
            if e_erro:
                item["is_error"] = True
            resultados.append(item)
        # Todos os resultados do turno numa so mensagem: dividi-los
        # ensinaria o modelo a parar de pedir em paralelo.
        messages.append({"role": "user", "content": resultados})


def _claude_responde(
    system_instruction: str,
    prompt: str,
    *,
    max_tokens: int,
    json_schema: Optional[Dict[str, Any]] = None,
    acervo: Optional[explica_ferramentas.Acervo] = None,
    esforco: Optional[str] = None,
    piso_de_tokens: Optional[int] = None,
) -> Tuple[str, str]:
    """Uma pergunta ao Claude, sincrona (roda em thread). Devolve (texto, motor).

    Texto vazio significa "este motor nao respondeu": recusa, ou resposta sem
    bloco de texto. O chamador cai para o proximo motor, e o motivo ja esta
    no log. Temperatura nao existe nesta familia de modelos (a API devolve
    400); o que regula a profundidade e `output_config.effort` — por chamada
    (item 20): o passo de SQL do Data-FROID nao precisa do esforco do caminho
    clinico, e `piso_de_tokens` e o minimo que o raciocinio contado exige em
    cada caminho.
    """
    import anthropic

    client = _cliente_claude(anthropic)
    # A instrucao e estavel entre perguntas e e a parte cara do prompt: fica
    # em cache no servidor da API. O prompt (glossario, cortes, transcricao,
    # pergunta) tambem entra como bloco com cache: dentro de uma pergunta ele
    # e reenviado a cada turno de ferramenta (ate sete vezes), e a leitura de
    # cache custa um decimo da escrita. Entre perguntas da mesma sessao o
    # prefixo so coincide ate o glossario, que depende da pergunta — mudar
    # isso seria reordenar o prompt, decisao de produto e nao de custo.
    system = [
        {
            "type": "text",
            "text": system_instruction,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    messages: List[Dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}
            ],
        }
    ]
    output_config: Dict[str, Any] = {"effort": esforco or FROID_EXPLICA_CLAUDE_EFFORT}
    # O teto pedido pelo chamador foi dimensionado para motores sem raciocinio
    # contado; aqui ele e so o piso.
    piso = FROID_EXPLICA_CLAUDE_MAX_TOKENS if piso_de_tokens is None else int(piso_de_tokens)
    teto = max(int(max_tokens), piso)
    if json_schema:
        output_config["format"] = {"type": "json_schema", "schema": json_schema}
        response = client.messages.create(
            model=FROID_EXPLICA_CLAUDE_MODEL,
            max_tokens=teto,
            system=system,
            messages=messages,
            output_config=output_config,
        )
    else:
        # Recusa por classificador de seguranca re-executa no modelo de
        # contingencia da propria API, dentro da mesma chamada; `response.model`
        # diz qual serviu.
        chamada: Dict[str, Any] = {
            "model": FROID_EXPLICA_CLAUDE_MODEL,
            "max_tokens": teto,
            "system": system,
            "output_config": output_config,
            "betas": ["server-side-fallback-2026-07-01"],
            "fallbacks": "default",
        }
        if acervo is not None:
            # As ferramentas da fase 4: o modelo pede ao servidor o que a
            # pergunta precisa, e cada ferramenta le so o que o solicitante
            # ja pode ver. Sem `tool_choice` forcado — a API devolve 400.
            chamada["tools"] = explica_ferramentas.definicoes()
        response = _laco_de_ferramentas(client, chamada, messages, acervo)
    motor = f"Claude ({getattr(response, 'model', None) or FROID_EXPLICA_CLAUDE_MODEL})"
    parada = getattr(response, "stop_reason", None)
    uso = getattr(response, "usage", None)
    LOGGER.info(
        "FROID Explica: Claude respondeu motor=%s parada=%s entrada=%s saida=%s "
        "cache_lido=%s cache_gravado=%s",
        motor,
        parada,
        getattr(uso, "input_tokens", None),
        getattr(uso, "output_tokens", None),
        getattr(uso, "cache_read_input_tokens", None),
        getattr(uso, "cache_creation_input_tokens", None),
    )
    if parada == "refusal":
        detalhes = getattr(response, "stop_details", None)
        LOGGER.warning(
            "FROID Explica: Claude recusou (categoria=%s): %s",
            getattr(detalhes, "category", None),
            str(getattr(detalhes, "explanation", "") or "")[:200],
        )
        return "", motor
    texto = "".join(
        str(getattr(bloco, "text", "") or "")
        for bloco in (getattr(response, "content", None) or [])
        if getattr(bloco, "type", "") == "text"
    ).strip()
    if not texto and parada == "max_tokens":
        LOGGER.warning(
            "FROID Explica: o raciocinio do Claude consumiu o teto de %s tokens antes de "
            "qualquer texto; suba FROID_EXPLICA_CLAUDE_MAX_TOKENS",
            teto,
        )
    if texto and parada == "max_tokens":
        LOGGER.warning("FROID Explica: Claude parou no teto de %s tokens", teto)
        if json_schema:
            # JSON pela metade nao e JSON: nao ha o que aproveitar.
            return "", motor
        # Meia frase e pior que frase nenhuma, e pior ainda e meia frase que
        # parece inteira. O corte se declara.
        texto += "\n[resposta interrompida no teto de tokens; o fim nao veio]"
    return texto, motor


async def _generate_froid_explain_text(
    system_instruction: str,
    prompt: str,
    *,
    temperature: float = 0.1,
    max_tokens: int = 900,
    json_mode: bool = False,
    json_schema: Optional[Dict[str, Any]] = None,
    acervo: Optional[explica_ferramentas.Acervo] = None,
    instrucao_sem_ferramentas: Optional[str] = None,
    esforco: Optional[str] = None,
    piso_de_tokens: Optional[int] = None,
) -> Tuple[str, str]:
    """A cascata de motores. `system_instruction` e a do Claude (com o bloco
    FERRAMENTAS quando ha acervo); Gemini e OpenAI nao entram no laco e
    recebem `instrucao_sem_ferramentas` — ate 20/10/2026 recebiam a mesma
    instrucao e podiam "consultar o servidor" em texto, sem ferramenta
    nenhuma (padrao 2.4: rotulo que promete o que nao entrega)."""
    instrucao_dos_outros = instrucao_sem_ferramentas or system_instruction
    if ANTHROPIC_API_KEY:
        try:
            text, motor = await asyncio.to_thread(
                _claude_responde,
                system_instruction,
                prompt,
                max_tokens=max_tokens,
                json_schema=json_schema if json_mode else None,
                acervo=acervo,
                esforco=esforco,
                piso_de_tokens=piso_de_tokens,
            )
        except Exception as exc:
            # O nome da classe diz se foi chave, limite, servidor ou rede
            # (AuthenticationError, RateLimitError, APIStatusError,
            # APIConnectionError); o SDK ja tentou de novo 429 e 5xx.
            LOGGER.warning(
                "FROID Explica: motor Claude (%s) falhou com %s: %s; tentando o proximo motor",
                FROID_EXPLICA_CLAUDE_MODEL,
                type(exc).__name__,
                str(exc)[:200],
            )
        else:
            if text:
                return _clean_llm_text(text), motor
            LOGGER.warning(
                "FROID Explica: motor Claude (%s) nao respondeu (recusa ou texto vazio); "
                "tentando o proximo motor",
                FROID_EXPLICA_CLAUDE_MODEL,
            )

    if GEMINI_API_KEY:
        try:
            from google import genai
            from google.genai import types

            def _run_gemini() -> str:
                client = genai.Client(api_key=GEMINI_API_KEY)
                config_kwargs: Dict[str, Any] = {
                    "system_instruction": instrucao_dos_outros,
                    "temperature": temperature,
                    "max_output_tokens": max_tokens,
                }
                if json_mode:
                    # Ate 18/10/2026 o pedido de JSON nao chegava ao Gemini:
                    # `json_mode` so era lido pelo caminho OpenAI.
                    config_kwargs["response_mime_type"] = "application/json"
                response = client.models.generate_content(
                    model=FROID_EXPLICA_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                return str(getattr(response, "text", "") or "").strip()

            text = await asyncio.to_thread(_run_gemini)
        except Exception as exc:
            # Registrado, nao engolido. Ate 15/10/2026 a queda do Gemini para a
            # OpenAI era invisivel — zero linhas de log em 72 horas — e o painel
            # apaga a assinatura do motor: ninguem sabia qual modelo tinha
            # respondido cada pergunta clinica (padrao 2.2).
            LOGGER.warning(
                "FROID Explica: motor Gemini (%s) falhou com %s: %s; tentando o proximo motor",
                FROID_EXPLICA_MODEL,
                type(exc).__name__,
                str(exc)[:200],
            )
        else:
            if text:
                return _clean_llm_text(text), f"Gemini ({FROID_EXPLICA_MODEL})"
            LOGGER.warning(
                "FROID Explica: motor Gemini (%s) devolveu texto vazio; tentando o proximo motor",
                FROID_EXPLICA_MODEL,
            )

    if OPENAI_API_KEY:
        try:
            payload: Dict[str, Any] = {
                "model": OPENAI_MODEL,
                "messages": [
                    {"role": "system", "content": instrucao_dos_outros},
                    {"role": "user", "content": prompt},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            async with httpx.AsyncClient(timeout=45.0) as client:
                response = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {OPENAI_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            response.raise_for_status()
            data = response.json()
            text = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
            if text:
                return _clean_llm_text(text), f"OpenAI ({OPENAI_MODEL})"
            LOGGER.warning(
                "FROID Explica: motor OpenAI (%s) devolveu texto vazio", OPENAI_MODEL
            )
        except Exception as exc:
            LOGGER.warning(
                "FROID Explica: motor OpenAI (%s) falhou com %s: %s",
                OPENAI_MODEL,
                type(exc).__name__,
                str(exc)[:200],
            )

    LOGGER.warning("FROID Explica: nenhum motor respondeu; resposta local de contingencia")
    return "", "local-fallback"


APPROVED_KNOWLEDGE_CACHE: Optional[List[Tuple[str, str]]] = None


def _title_from_markdown_text(path: str, text: str) -> str:
    for line in str(text or "").splitlines():
        match = re.match(r"^\s{0,3}#\s+(.+?)\s*$", line)
        if match:
            return match.group(1).strip()[:180]
    return os.path.splitext(os.path.basename(path))[0].replace("_", " ")[:180]


def _chunk_approved_markdown(text: str, words_per_chunk: int = 700, overlap: int = 100) -> List[str]:
    clean = re.sub(r"```.*?```", " ", str(text or ""), flags=re.DOTALL)
    clean = re.sub(r"\s+", " ", clean).strip()
    words = clean.split()
    if not words:
        return []
    chunks: List[str] = []
    step = max(1, words_per_chunk - overlap)
    for start in range(0, len(words), step):
        chunk = " ".join(words[start : start + words_per_chunk]).strip()
        if len(chunk) >= 80:
            chunks.append(chunk)
        if start + words_per_chunk >= len(words):
            break
    return chunks


def _load_approved_knowledge_docs() -> List[Tuple[str, str]]:
    global APPROVED_KNOWLEDGE_CACHE
    if APPROVED_KNOWLEDGE_CACHE is not None:
        return APPROVED_KNOWLEDGE_CACHE
    docs: List[Tuple[str, str]] = []
    root = FROID_APPROVED_KNOWLEDGE_DIR
    if os.path.exists(root):
        for dirpath, _, filenames in os.walk(root):
            for filename in sorted(filenames):
                if not filename.lower().endswith(".md"):
                    continue
                path = os.path.join(dirpath, filename)
                try:
                    with open(path, "r", encoding="utf-8-sig", errors="ignore") as file:
                        text = file.read()
                    title = _title_from_markdown_text(path, text)
                    for index, chunk in enumerate(_chunk_approved_markdown(text)):
                        label = title if index == 0 else f"{title} (parte {index + 1})"
                        docs.append((label, chunk))
                except Exception:
                    continue
    APPROVED_KNOWLEDGE_CACHE = docs
    return docs


def _query_local_froid_knowledge(query_text: str, limit: int = 4) -> Tuple[List[str], List[str]]:
    query = _normalize_search_text(query_text)
    tokens = {token for token in re.split(r"\W+", query) if len(token) >= 4}
    ranked: List[Tuple[int, str, str]] = []
    for source, content in KNOWLEDGE_BASE.items():
        haystack = _normalize_search_text(f"{source} {content}")
        score = sum(1 for token in tokens if token in haystack)
        if not tokens or score > 0:
            ranked.append((score, source, content))
    for source, content in _load_approved_knowledge_docs():
        haystack = _normalize_search_text(f"{source} {content}")
        score = sum(1 for token in tokens if token in haystack)
        if not tokens or score > 0:
            ranked.append((score, source, content))
    ranked.sort(key=lambda item: item[0], reverse=True)
    selected = [item for item in ranked if item[0] > 0][:limit]
    if not selected:
        return [], []
    return [
        item[2] for item in selected
    ], [
        KNOWLEDGE_SOURCE_LABELS.get(item[1], item[1]) for item in selected
    ]


def _query_chroma_froid_knowledge(query_text: str, limit: int = 4) -> Tuple[List[str], List[str]]:
    if not os.path.exists(FROID_CHROMA_PATH):
        return [], []
    try:
        from chromadb import PersistentClient

        chroma_client = PersistentClient(path=FROID_CHROMA_PATH)
        # O MESMO modelo da indexação, obrigatoriamente. Sem isto a consulta
        # usa o modelo padrão da ChromaDB e o vetor da pergunta sai com
        # dimensão diferente da do índice — o erro cai no except abaixo e o
        # FROID Explica passa a responder sem consultar a base, em silêncio,
        # como se nada tivesse acontecido.
        collection, _ = explica_embeddings.collection_for(
            chroma_client, FROID_CHROMA_COLLECTION
        )
        results = collection.query(query_texts=[query_text], n_results=limit)
        documents = (results.get("documents") or [[]])[0] or []
        metadatas = (results.get("metadatas") or [[]])[0] or []
        citations = [
            str((metadata or {}).get("title") or (metadata or {}).get("source") or "Manual FROID")
            for metadata in metadatas
        ]
        return [str(document) for document in documents if document], citations
    except Exception:
        # Registrado em vez de engolido: uma base de conhecimento que parou de
        # responder é indistinguível de uma que não tinha resposta, e foi assim
        # que uma troca de modelo derrubou a consulta sem ninguém perceber.
        LOGGER.exception("FROID Explica nao conseguiu consultar a base de conhecimento")
        return [], []


# Campos volumosos/textuais tratados em secoes proprias do prompt, fora do
# dump JSON de metricas (evita truncar tudo no limite de caracteres).
_SESSION_TEXT_FIELDS = {
    "session_transcript",
    "patient_speech",
    "professional_speech",
    "portfolio_summary",
}


# Teto do bloco JSON de contexto. Era 5.000 e cortava em silencio: em
# 15/10/2026 a pagina de relatorio mandava 105 mil caracteres e o modelo
# recebia a linha de base pela metade — os oito cortes, a media e a evolucao
# por janela nunca chegaram, e o FROID Explica respondeu "nao ha dados de
# cortes" sobre cortes impressos na tela (sessao froid-mv85lqul447x). O que
# mudou de verdade foi o PRODUTOR: linha de base e cortes agora vem compactos
# e entram numa secao propria do prompt (`explica_clinico.bloco_dos_cortes`),
# fora deste JSON. O teto fica como guarda, e quando atuar ele se DECLARA,
# chave a chave, para que o modelo diga o que nao veio em vez de supor.
LIMITE_DO_CONTEXTO_DA_SESSAO = 30_000
# Campos que ja entram no prompt por secao propria e nao se repetem no JSON.
_CAMPOS_COM_SECAO_PROPRIA = {"panel_baseline", "panel_cuts", "panel_cuts_window"}


def _format_session_context(context: Dict[str, Any]) -> str:
    if not context:
        return "Sem contexto de sessao enviado pelo painel."
    safe_context = {
        key: value
        for key, value in context.items()
        if key not in {"patient_name", "email", "phone", "document"}
        and key not in _SESSION_TEXT_FIELDS
        and key not in _CAMPOS_COM_SECAO_PROPRIA
    }
    partes: List[str] = []
    omitidas: List[str] = []
    usado = 0
    for chave, valor in safe_context.items():
        trecho = json.dumps({chave: valor}, ensure_ascii=False, indent=2)
        if usado + len(trecho) > LIMITE_DO_CONTEXTO_DA_SESSAO:
            omitidas.append(f"{chave} ({len(trecho)} caracteres)")
            continue
        partes.append(trecho)
        usado += len(trecho)
    texto = "\n".join(partes) if partes else "{}"
    if omitidas:
        texto += (
            f"\n[CONTEXTO TRUNCADO pelo servidor no limite de "
            f"{LIMITE_DO_CONTEXTO_DA_SESSAO} caracteres. Ficaram de fora: "
            f"{', '.join(omitidas)}. Se a pergunta depender de alguma delas, "
            "diga que ela nao veio nesta pergunta.]"
        )
    return texto


# Teto da transcricao no prompt. Uma sessao de 57 minutos tem uns 40 mil
# caracteres; o que passar disto e declarado, nunca cortado em silencio.
LIMITE_DA_TRANSCRICAO_NO_PROMPT = 60_000


def _format_session_transcript(context: Dict[str, Any]) -> str:
    """Transcricao da sessao atual com fala do paciente e do profissional
    separadas e identificadas, para o FROID Explica consultar diretamente."""
    if not isinstance(context, dict):
        return "Sem transcricao disponivel nesta sessao."
    if not context.get("transcript_available"):
        return (
            "Nenhuma transcricao foi capturada ainda nesta sessao "
            "(a fala e transcrita quando o audio do paciente esta ativo)."
        )
    legend = str(
        context.get("transcript_speaker_legend")
        or "DR = profissional; PC/PAC = paciente."
    )
    transcript = str(context.get("session_transcript") or "").strip()
    patient_speech = str(context.get("patient_speech") or "").strip()
    professional_speech = str(context.get("professional_speech") or "").strip()
    marcacao = str(context.get("transcript_timestamps") or "").strip()
    parts = [f"Legenda de locutores: {legend}"]
    if marcacao:
        parts.append(f"Instantes: {marcacao}.")
    if transcript:
        # Era `[:8000]`, em silencio, sobre uma transcricao que o painel ja
        # tinha reduzido aos ultimos 8.000 caracteres — tambem em silencio. O
        # modelo lia o fim da sessao como se fosse a sessao, e "releia o trecho
        # inicial" apontava para texto que ele nunca viu. O teto subiu e, quando
        # atua, diz o que ficou de fora.
        faltam = len(transcript) - LIMITE_DA_TRANSCRICAO_NO_PROMPT
        if faltam > 0:
            transcript = transcript[:LIMITE_DA_TRANSCRICAO_NO_PROMPT] + (
                f"\n[TRANSCRICAO TRUNCADA pelo servidor: faltam os ultimos {faltam} "
                "caracteres. Se a pergunta for sobre o fim da sessao, diga que esse "
                "trecho nao veio.]"
            )
        parts.append(f"TRANSCRICAO CRONOLOGICA DA SESSAO:\n{transcript}")
    if patient_speech:
        parts.append(
            "APENAS FALA DO PACIENTE (trecho final, ate 4000 caracteres):\n"
            f"{patient_speech[:4000]}"
        )
    if professional_speech:
        parts.append(
            "APENAS FALA DO PROFISSIONAL (recomendacoes, intervencoes; trecho final, "
            f"ate 4000 caracteres):\n{professional_speech[:4000]}"
        )
    return "\n\n".join(parts)


_COMPARATIVE_QUERY_MARKERS = (
    "compar",
    "outras sess",
    "sessoes anteriores",
    "sessões anteriores",
    "sessoes ja realizadas",
    "sessões já realizadas",
    "carteira",
    "portfolio",
    "portfólio",
    "historico",
    "histórico",
    "evolu",
    "media das sess",
    "média das sess",
    "outros pacientes",
    "casos similares",
    "base populac",
    "ultimas sess",
    "últimas sess",
)


def _is_comparative_question(query_text: str) -> bool:
    normalized = _normalize_search_text(query_text)
    return any(marker in normalized for marker in _COMPARATIVE_QUERY_MARKERS)


# O resumo por sessao e a linha da carteira moraram aqui ate 18/10/2026. Com a
# fase 4 as ferramentas do Explica precisam deles, e um modulo que main importa
# nao pode importar main. Vivem em `explica_ferramentas`; os nomes ficam.
_compact_report_summary = explica_ferramentas.resumo_da_sessao
_linha_da_carteira = explica_ferramentas.linha_da_carteira


def _convites_por_sessao() -> Dict[str, dict]:
    """Indice sessao -> convite, montado uma vez por listagem. O primeiro
    convite de cada sessao vence, como na varredura que ele substitui."""
    indice: Dict[str, dict] = {}
    for invite in SESSION_INVITES.values():
        sid = str(invite.get("session_id") or "")
        if sid and sid not in indice:
            indice[sid] = invite
    return indice


def _relatorios_acessiveis_da_requisicao(request: Request) -> List[dict]:
    """Os relatorios que o solicitante pode ver, lidos do disco UMA vez por
    requisicao (revisao 20/10/2026, item 18) e ja com o paciente do convite.

    Ate entao o Explica lia o acervo inteiro para o resumo da carteira, de
    novo para as ferramentas, e varria os convites linearmente por relatorio.
    A decisao de acesso continua sendo a de `_accessible_session_reports`;
    aqui so se evita repeti-la dentro da mesma pergunta. Levanta a mesma
    HTTPException que ela levanta.
    """
    estado = getattr(request, "state", None)
    cache = getattr(estado, "relatorios_acessiveis_do_explica", None) if estado is not None else None
    if cache is not None:
        return cache
    acessiveis, _contexto = _accessible_session_reports(request, reveal_transcripts=False)
    convites = _convites_por_sessao()
    cache = [
        _enrich_report_patient(dict(relatorio), convites)
        for relatorio in acessiveis
        if isinstance(relatorio, dict)
    ]
    if estado is not None:
        try:
            estado.relatorios_acessiveis_do_explica = cache
        except Exception:  # noqa: BLE001 -- duble de request sem estado gravavel
            pass
    return cache


def _build_portfolio_summary(
    request: Request, current_patient_id: str
) -> list[dict]:
    """Resumos compactos das sessoes que o profissional pode ver (RLS aplicado),
    priorizando o mesmo paciente. Nunca inclui transcricao bruta de outras
    sessoes; respeita os acessos definidos pelo admin em planos multiprofissionais."""
    try:
        accessible = _relatorios_acessiveis_da_requisicao(request)
    except HTTPException:
        return []
    summaries = [_compact_report_summary(report) for report in accessible]
    summaries.sort(key=lambda item: str(item.get("date") or ""), reverse=True)
    patient_id = str(current_patient_id or "").strip()
    if patient_id:
        same_patient = [s for s in summaries if s.get("patient_id") == patient_id]
        others = [s for s in summaries if s.get("patient_id") != patient_id]
        summaries = same_patient[:12] + others[:8]
    else:
        summaries = summaries[:15]
    for item in summaries:
        item["current_patient"] = bool(patient_id) and item.get("patient_id") == patient_id
    return summaries


# Teto da carteira no prompt. Vinte sessoes em JSON ocupavam 12 mil caracteres
# e o `[:4000]` antigo cortava a lista no meio de um registro, em silencio.
# Agora cada sessao e uma linha, e o que nao cabe e declarado em numero.
LIMITE_DA_CARTEIRA_NO_PROMPT = 8_000


def _format_portfolio_summary(context: Dict[str, Any]) -> str:
    summaries = context.get("portfolio_summary") if isinstance(context, dict) else None
    if not summaries:
        return ""
    itens = [item for item in summaries if isinstance(item, dict)]
    cabecalho = (
        f"SESSOES DA CARTEIRA DO PROFISSIONAL ({len(itens)} sessoes; uma linha por "
        "sessao, sem transcricao das outras sessoes; '--' e sem apuracao, nunca zero; "
        "use para comparar evolucao e casos):"
    )
    linhas: List[str] = []
    usado = 0
    omitidas = 0
    for item in itens:
        linha = _linha_da_carteira(item)
        if usado + len(linha) > LIMITE_DA_CARTEIRA_NO_PROMPT:
            omitidas += 1
            continue
        linhas.append(linha)
        usado += len(linha)
    if omitidas:
        linhas.append(
            f"[{omitidas} sessao(oes) omitida(s) por limite de contexto. Se a pergunta "
            "depender delas, diga que nao vieram.]"
        )
    return cabecalho + "\n" + "\n".join(linhas)


def _format_conversation_history(history: List[Dict[str, str]]) -> str:
    if not history:
        return "Sem historico conversacional enviado."
    lines: List[str] = []
    for message in history[-6:]:
        role = str(message.get("role") or "").strip().lower()
        label = "Profissional" if role == "user" else "FROID Explica"
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        lines.append(f"{label}: {content[:1200]}")
    return "\n\n".join(lines)[:5000] or "Sem historico conversacional util."


def _is_source_followup(query_text: str) -> bool:
    query = _normalize_search_text(query_text)
    source_markers = {
        "quais fontes",
        "qual fonte",
        "fontes utilizadas",
        "fontes usadas",
        "de onde",
        "referencias",
        "referencias utilizadas",
        "bibliografia",
        "base utilizada",
    }
    return any(marker in query for marker in source_markers)


def _is_contextual_followup(query_text: str) -> bool:
    query = _normalize_search_text(query_text)
    contextual_markers = {
        "essa metrica",
        "esta metrica",
        "dessa metrica",
        "desta metrica",
        "esse resultado",
        "este resultado",
        "desse resultado",
        "deste resultado",
        "esse parametro",
        "este parametro",
        "desse parametro",
        "deste parametro",
        "esse indice",
        "este indice",
        "desse indice",
        "deste indice",
        "isso representa",
        "isso significa",
        "como posso integrar",
        "como integrar",
        "como incorporar",
        "incorporar nos meus atendimentos",
        "usar isso",
        "utilizar isso",
        "aplicar isso",
        "na pratica",
        "na consulta",
        "em minhas consultas",
        "nos atendimentos",
    }
    return any(marker in query for marker in contextual_markers)


def _is_operational_question(query_text: str) -> bool:
    query = _normalize_search_text(query_text)
    operational_markers = {
        "quantos pacientes",
        "pacientes ativos",
        "pacientes inativos",
        "minha relacao",
        "minha relação",
        "lista de pacientes",
        "relacao de pacientes",
        "relação de pacientes",
        "meus pacientes",
        "paciente selecionado",
        "paciente atual",
        "este paciente",
        "desse paciente",
        "deste paciente",
        "agenda",
        "convites pendentes",
        "sessoes agendadas",
        "sessões agendadas",
    }
    return any(marker in query for marker in operational_markers)


def _retrieval_query_for_payload(payload: "FroidExplicaQuery") -> str:
    if not (
        _is_source_followup(payload.query_text)
        or _is_contextual_followup(payload.query_text)
    ):
        return payload.query_text
    previous = " ".join(
        str(message.get("content") or "")
        for message in payload.conversation_history[-4:]
    )
    return f"{previous}\n\nPergunta atual: {payload.query_text}".strip()


def _operational_fallback_result(query_text: str, context: Dict[str, Any]) -> Optional[str]:
    if not _is_operational_question(query_text):
        return None
    query = _normalize_search_text(query_text)
    if "paciente" in query:
        selected_patient = context.get("selected_patient")
        if isinstance(selected_patient, dict) and (
            "selecionado" in query
            or "este paciente" in query
            or "desse paciente" in query
            or "deste paciente" in query
            or "paciente atual" in query
        ):
            name = selected_patient.get("patient_name") or "Paciente selecionado"
            return (
                "1. Paciente em contexto\n"
                f"- {name}.\n"
                f"- Sessões registradas: {selected_patient.get('total_sessions', '--')}.\n"
                f"- Sessões ativas: {selected_patient.get('active_sessions', '--')}.\n"
                f"- Prioridade: {selected_patient.get('priority', '--')}.\n"
                f"- Estado FROID: {selected_patient.get('state', '--')}.\n"
                f"- Ação sugerida: {selected_patient.get('action', '--')}.\n\n"
                "2. Como utilizar\n"
                "- Use esses dados como resumo operacional do dashboard para decidir revisão, "
                "continuidade, convite de nova sessão ou abertura do histórico individual.\n\n"
                "Referências utilizadas\n"
                "- Contexto operacional do dashboard profissional."
            )
        active_count = _find_context_metric(
            context,
            {"active_patients_count", "activepatientscount", "pacientes_ativos", "active_patients"},
        )
        total_count = _find_context_metric(
            context,
            {"patients_count", "patientscount", "total_patients", "pacientes_total"},
        )
        if active_count is not None:
            # A linha do total sai da f-string aninhada de proposito. O que havia
            # aqui era `f"{f'... {total_count}.\\n' if ... else ''}\n"`, e a barra
            # dobrada imprimia a BARRA e o ENE na tela do profissional:
            # "Total de pacientes no contexto atual: 2.\n". Visto em producao em
            # 08/09/2026 — a mesma armadilha da secao 6 do rigor de engenharia,
            # agora dentro de uma f-string em vez de um heredoc.
            linha_total = (
                f"- Total de pacientes no contexto atual: {total_count}.\n"
                if total_count is not None
                else ""
            )
            return (
                "1. Resultado disponível\n"
                f"- Pacientes ativos identificados no contexto atual: {active_count}.\n"
                f"{linha_total}"
                "\n"
                "2. Como interpretar\n"
                "- Este número vem do contexto operacional enviado pelo painel, não de uma fonte científica.\n\n"
                "Referências utilizadas\n"
                "- Contexto operacional do dashboard profissional."
            )
        return (
            "1. Resultado\n"
            "- Não tenho, nesta conversa, acesso direto à sua relação administrativa de pacientes "
            "nem a um contador operacional enviado pelo dashboard.\n\n"
            "2. O que falta\n"
            "- Para responder com precisão, o painel profissional precisa enviar ao FROID Explica "
            "um campo como `active_patients_count` ou a lista administrativa de pacientes com status ativo.\n\n"
            "3. Próximo passo técnico\n"
            "- Recomendo conectar o FROID Explica ao resumo operacional do dashboard profissional, "
            "permitindo responder perguntas como pacientes ativos, pacientes em revisão, convites pendentes "
            "e sessões recentes.\n\n"
            "Referências utilizadas\n"
            "- Nenhuma referência científica foi usada, pois a pergunta é administrativa/operacional."
        )
    return None


def _find_context_metric(context: Any, names: set[str]) -> Any:
    if isinstance(context, dict):
        for key, value in context.items():
            if str(key).lower() in names:
                return value
        for value in context.values():
            found = _find_context_metric(value, names)
            if found is not None:
                return found
    elif isinstance(context, list):
        for item in context:
            found = _find_context_metric(item, names)
            if found is not None:
                return found
    return None


# Marcadores de intencao. Casados com FRONTEIRA de palavra e sobre texto sem
# acento — ver `explica_clinico.normalizar_pergunta`.
#
# Mencionar a base anonima, a coorte ou o percentil e declaracao EXPLICITA de
# intencao; citar o nome de uma metrica e apenas o assunto.
_MARCADORES_ANALYTICS = (
    "base anonima",
    "base anonimizada",
    "base populacional",
    "data mart",
    "benchmark",
    "populacional",
    "populacao",
    "coorte",
    "percentil",
    "demografico",
    "casos similares",
    "pacientes similares",
    "comparar com outros pacientes",
    "comparacao com outros pacientes",
    "comparar com a populacao",
    "comparacao populacional",
    "estatistica populacional",
    "estatisticas populacionais",
)

_MARCADORES_DE_SESSAO = (
    "sessao atual",
    "desta sessao",
    "da sessao",
    "nesta sessao",
    "media da sessao",
    "media das metricas",
    "metricas da sessao",
    "corte atual",
    "neste corte",
    "deste corte",
    "baseline",
    "ipm",
    "idm",
    "mfcc",
    "mfcc7",
    "mfcc9",
    "f0",
    "zcr",
    "jitter",
    "shimmer",
    "sub harmonico",
    "biomarcador",
    "biomarcadores",
    "dissonancia",
    "dissonancias",
    "zona dominante",
    "tom",
    "palavras por minuto",
)


def _classify_froid_explica_intent(query_text: str) -> str:
    """Qual motor responde: o acervo clinico ou o acervo anonimo agregado.

    DOIS DEFEITOS MORAVAM AQUI, e os dois mandavam a pergunta para o motor
    errado sem nada na resposta indicando a troca.

    1. A ORDEM. Os marcadores de sessao vinham primeiro, e um deles e a string
       "ipm" — de modo que "como o IPM medio deste paciente se compara ao da
       BASE ANONIMA?" era classificada como pergunta de sessao antes de a base
       anonima ser sequer considerada.
    2. O ACENTO. A comparacao usava `_normalize_search_text`, que baixa a caixa
       e colapsa espaco mas NAO tira acento. "base anônima", como o
       profissional escreve, nunca casava com o marcador "base anonima"; nem
       "desta sessão" com "desta sessao". Metade desta tabela era decorativa.

    Marcador curto ("ipm", "f0", "tom") casa com fronteira de palavra: "tom"
    dentro de *sintomas* ja seria o mesmo defeito de substring que "como"
    dentro de *comodidade*.
    """
    query = explica_clinico.normalizar_pergunta(query_text)

    if any(explica_clinico.contem_termo(query, m) for m in _MARCADORES_ANALYTICS):
        return "analytics"
    if any(explica_clinico.contem_termo(query, m) for m in _MARCADORES_DE_SESSAO):
        return "knowledge"
    return "knowledge"


def _fallback_froid_explica_result(query_text: str, context: Dict[str, Any]) -> str:
    """A resposta quando nenhum modelo respondeu. Local, e agora do glossario.

    O que existia aqui era uma cadeia de `if "mfcc7" in query` com cinco
    metricas escritas a mao — as outras trinta caiam num aviso pedindo para
    configurar chave de API. Pior, o texto daquelas cinco descrevia Jitter e
    Shimmer como "indice proxy derivado de ZCR escalado": verdade no ramo de
    substituicao, falso no ramo real, que e o que roda quando ha PCM do
    paciente. O painel exibia a descricao errada da propria medida.

    Agora a queda usa o mesmo catalogo do prompt. Trinta e cinco rotulos, uma
    fonte, e a ficha que sai daqui e a mesma que o modelo teria recebido.
    """
    indices = explica_clinico.indices_citados(query_text)
    zonas = explica_clinico.zonas_citadas(query_text)
    if indices or zonas:
        return (
            "FROID Explica em modo local (nenhum modelo de linguagem respondeu; "
            "a leitura abaixo vem do catalogo do painel, sem consulta cientifica).\n\n"
            + explica_clinico.glossario_do_painel(query_text, context)
        )

    ipm = context.get("ipm_score")
    coherence = context.get("coherence_status")
    dominant = context.get("dominant_zone") or {}
    zone = dominant.get("zone") if isinstance(dominant, dict) else None
    zone_label = (
        f"Zona {zone} ({explica_clinico.ZONAS.get(zone) or dominant.get('theme') or 'eixo nao informado'})"
        if zone
        else "zona dominante ainda indefinida"
    )
    return (
        "FROID Explica em modo local: nenhum modelo de linguagem respondeu, e a "
        "pergunta nao nomeia um indice do painel que eu possa explicar sem eles.\n\n"
        "O que ha de contexto agora:\n"
        f"- IPM: {ipm if ipm is not None else 'sem apuracao'}\n"
        f"- Coerencia: {coherence or 'sem apuracao'}\n"
        f"- {zone_label}\n\n"
        "Para resposta ancorada na base cientifica, e preciso GEMINI_API_KEY ou "
        "OPENAI_API_KEY configurada e a base ChromaDB dos manuais FROID carregada. "
        "Perguntando pelo nome de um indice da tabela do painel (por exemplo "
        "IND. ESPECTRAL, SUB-H 5-12, DNA FLOOD ou uma zona), a explicacao sai "
        "mesmo sem modelo."
    )


def _acervo_do_explica(
    request: Request, payload: FroidExplicaQuery
) -> Optional[explica_ferramentas.Acervo]:
    """O que as ferramentas do Explica podem ler: exatamente o que o painel lista.

    Sai de `_accessible_session_reports`, a mesma decisao de posse, atribuicao
    e visibilidade de clinica da tela, lida uma vez por pergunta. A transcricao
    de uma sessao so e decifrada quando uma ferramenta a pede, SO ela (ate
    20/10/2026 cada pedido decifrava o acervo inteiro) e pela mesma regra do
    acervo — nenhuma ferramenta tem um caminho proprio de acesso.
    """
    try:
        relatorios = _relatorios_acessiveis_da_requisicao(request)
    except HTTPException as erro:
        LOGGER.warning("FROID Explica: sem acervo para as ferramentas (%s)", erro.detail)
        return None
    por_id = {
        str(r.get("sessionId") or r.get("session_id") or ""): r for r in relatorios
    }

    def transcricao_de(session_id: str) -> Optional[Dict[str, Any]]:
        relatorio = por_id.get(session_id)
        if relatorio is None:
            return None
        return _revelar_transcricao(dict(relatorio))

    return explica_ferramentas.Acervo(
        relatorios=relatorios,
        sessao_atual=str(payload.session_id or ""),
        paciente_atual=str(
            payload.patient_id or (payload.context or {}).get("patient_id") or ""
        ),
        transcricao_de=transcricao_de,
        referencia_populacional=(
            _referencia_populacional_do_data_froid if os.path.exists(FROID_DUCKDB_PATH) else None
        ),
    )


def _referencia_populacional_do_data_froid(entrada: Mapping[str, Any]) -> str:
    """Fase 5 do Explica: a distribuicao de uma medida no acervo anonimo, pelo
    mesmo piso de coorte e a mesma regra de versoes da rota de analytics —
    sem SQL escrito pelo modelo (lista fechada de medidas, parametros)."""
    conn = _duckdb_connection()
    if conn is None:
        raise explica_ferramentas.ErroDeFerramenta(
            "o acervo anonimo do Data-FROID nao pode ser aberto neste momento"
        )
    valor_bruto = str(entrada.get("valor_do_paciente") or "").strip().replace(",", ".")
    valor: Optional[float] = None
    if valor_bruto:
        try:
            valor = float(valor_bruto)
        except ValueError:
            raise explica_ferramentas.ErroDeFerramenta(
                f"valor_do_paciente '{valor_bruto}' nao e um numero"
            ) from None
    filtros = {chave: str(entrada.get(chave) or "") for chave in data_froid_referencia.FILTROS}
    try:
        resultado = data_froid_referencia.consultar(
            conn,
            str(entrada.get("medida") or ""),
            piso=FROID_ANALYTICS_MIN_K,
            versoes_sem_zero_falso=VERSOES_SEM_ZERO_FALSO,
            valor=valor,
            filtros=filtros,
        )
    except data_froid_referencia.MedidaDesconhecida as erro:
        raise explica_ferramentas.ErroDeFerramenta(
            f"medida '{erro}' nao esta na lista; use uma das medidas do esquema"
        ) from None
    except data_froid_referencia.CoorteInsuficiente as erro:
        raise explica_ferramentas.ErroDeFerramenta(str(erro)) from None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 -- fechar e cortesia; o read_only nao segura nada
            pass
    return data_froid_referencia.formatar(resultado)


async def _query_froid_knowledge(
    payload: FroidExplicaQuery, request: Optional[Request] = None
) -> FroidExplicaResponse:
    response_locale = normalize_session_locale(payload.response_locale)
    # A METRICA GANHA DO PORTAO ADMINISTRATIVO, e a ordem aqui e a decisao.
    #
    # 08/09/2026, relatado em producao: "para que serve o DMFCC7 e como essa
    # metrica pode me ajudar [...] para ajudar MEUS PACIENTES" respondeu
    # "Pacientes ativos identificados no contexto atual: 2". A pergunta nunca
    # chegou ao acervo — `_is_operational_question` casa "meus pacientes", que
    # ali era oracao subordinada, e este portao devolvia o texto administrativo
    # antes de qualquer recuperacao. Mesma coisa com "o indice Gama".
    #
    # E o mesmo defeito de precedencia ja corrigido em
    # `_classify_froid_explica_intent`, e a prova de que la eu corrigi o LUGAR e
    # nao a REGRA (secao 2.8): eram dois portoes, e so um foi consertado.
    #
    # Nomear um indice do painel ou uma zona e declaracao de assunto; falar em
    # "meus pacientes" no meio de uma frase nao e. O portao continua valendo
    # para quem de fato pergunta pela carteira.
    pergunta_sobre_metrica = bool(
        explica_clinico.indices_citados(payload.query_text)
        or explica_clinico.zonas_citadas(payload.query_text)
    )
    operational_result = (
        _operational_fallback_result(payload.query_text, payload.context)
        if response_locale == "pt-BR" and not pergunta_sobre_metrica
        else ""
    )
    if operational_result:
        return FroidExplicaResponse(
            result_text=operational_result,
            engine_used="FROID Explica Operacional - local",
            citations=[],
            safety_check_passed=True,
            intent="knowledge",
        )

    retrieval_query = _retrieval_query_for_payload(payload)
    chroma_docs, chroma_citations = _query_chroma_froid_knowledge(retrieval_query)
    local_docs, local_citations = _query_local_froid_knowledge(retrieval_query)
    context_chunks = (chroma_docs + local_docs)[:8]
    context_labels = (chroma_citations + local_citations)[:8]
    # A FONTE VEM DA FICHA DO INDICE, e nao do que a busca por similaridade
    # trouxe por perto. Uma pergunta sobre ZCR saiu no painel assinada com
    # "Davis e Mermelstein (1980), MFCC" — o trecho do MFCC veio por
    # vizinhanca de vocabulario e o rotulo foi junto, porque o filtro
    # perguntava so "parece cientifico", nunca "e sobre isto". Citacao errada
    # empresta autoridade de um estudo que nao fala daquela medida.
    #
    # Indice sem fonte devolve lista vazia, e a instrucao manda omitir a
    # secao: IPM, IDM, zonas, bandas e indices DNA sao composicoes proprias
    # do FROID, sem estudo publicado que as sustente.
    referencias_da_ficha = explica_clinico.referencias_citadas(payload.query_text)
    citations = (
        referencias_da_ficha
        if explica_clinico.indices_citados(payload.query_text)
        else _scientific_citations(context_labels)
    )
    context_str = "\n\n".join(
        f"[Fonte: {source}]\n{doc}"
        for source, doc in zip(context_labels, context_chunks)
    )
    session_context = _format_session_context(payload.context)
    session_transcript = _format_session_transcript(payload.context)
    portfolio_summary = _format_portfolio_summary(payload.context)
    conversation_history = _format_conversation_history(payload.conversation_history)
    # A instrucao e o prompt vivem em `explica_clinico`, e nao mais aqui.
    #
    # O que estava neste ponto era um paragrafo unico pedindo resposta
    # "objetiva" e um prompt sem glossario. Faltavam as duas pontas: o modelo
    # nao tinha como saber que `IND. ESPECTRAL` na tela e `spectral_band_index`
    # no contexto, e nada exigia que a resposta trouxesse a formula, a regua e
    # o caminho clinico. O resultado, medido em sessao real, foi "essa metrica
    # nao esta mencionada nas informacoes disponiveis" sobre uma metrica que
    # estava no proprio payload.
    # Um contrato por modo (fase 3): ao vivo e curto; analise abre com a
    # tabela por corte e nao tem teto fixo de palavras. O painel declara o
    # modo; o teto de saida acompanha.
    modo, teto_de_saida = _modo_e_teto(payload.context)
    # Ferramentas so no caminho Claude (fase 4): os outros motores nao entram
    # no laco e seguem com o contexto que o navegador manda.
    acervo = (
        await asyncio.to_thread(_acervo_do_explica, request, payload)
        if request is not None and ANTHROPIC_API_KEY
        else None
    )
    frase_de_idioma = session_language(response_locale).summary_instruction
    system_instruction = explica_clinico.instrucao(
        frase_de_idioma, modo=modo, com_ferramentas=acervo is not None
    )
    # Os motores sem laco de ferramentas nao podem ouvir falar delas.
    instrucao_sem_ferramentas = (
        explica_clinico.instrucao(frase_de_idioma, modo=modo, com_ferramentas=False)
        if acervo is not None
        else system_instruction
    )
    prompt = explica_clinico.montar_prompt(
        pergunta=payload.query_text,
        contexto=payload.context,
        contexto_cientifico=context_str,
        contexto_da_sessao=session_context,
        transcricao=session_transcript,
        carteira=portfolio_summary,
        historico=conversation_history,
    )
    LOGGER.info("FROID Explica: modo=%s teto=%s", modo, teto_de_saida)
    text, engine = await _generate_froid_explain_text(
        system_instruction,
        prompt,
        temperature=0.1,
        # 900 nao cabia o contrato de resposta. Medido no proprio contrato:
        # valor, formula, regua, o que abre, o que derruba e o limite nao
        # entram em 900 tokens sem que o modelo corte justamente a parte que
        # o profissional veio buscar.
        max_tokens=teto_de_saida,
        acervo=acervo,
        instrucao_sem_ferramentas=instrucao_sem_ferramentas,
    )
    if acervo is not None and acervo.chamadas:
        LOGGER.info(
            "FROID Explica: %d chamada(s) de ferramenta nesta pergunta: %s",
            len(acervo.chamadas),
            ", ".join(nome for nome, _entrada in acervo.chamadas),
        )
    if not text:
        text = _fallback_froid_explica_result(payload.query_text, payload.context)
    return FroidExplicaResponse(
        result_text=text,
        engine_used=f"FROID Explica RAG - {engine}",
        citations=citations,
        safety_check_passed=True,
        intent="knowledge",
    )


SQL_FORBIDDEN_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|copy|pragma|export|import|read_csv|read_parquet|load|install)\b",
    re.IGNORECASE,
)


def _strip_sql(sql_text: str) -> str:
    sql = _clean_llm_text(sql_text)
    sql = sql.replace("```sql", "").replace("```", "").strip()
    if sql.endswith(";"):
        sql = sql[:-1].strip()
    return sql


#: Colunas que nenhuma consulta do Explica pode citar. Sao texto bruto ou quase:
#: a fala desidentificada do profissional (que tera caminho proprio, com as suas
#: regras, na busca por tema) e os vetores JSON que carregam tudo o que a linha
#: tem. O tema NAO esta aqui: ele e curto, desidentificado, e o piso por linha
#: (abaixo) so o mostra quando sete sessoes distintas o repetem.
COLUNAS_VEDADAS_NA_CONSULTA = frozenset(
    {
        "professional_summary_anon", "cut_summary_anon", "patient_summary_anon",
        "summary_text_anon", "cut_context_json", "biomarker_snapshot_json",
        "subharmonic_snapshot_json",
    }
)


def _nos_da_arvore(no):
    """Todos os dicionarios da arvore JSON que o DuckDB devolve, em qualquer nivel."""
    if isinstance(no, dict):
        yield no
        for valor in no.values():
            yield from _nos_da_arvore(valor)
    elif isinstance(no, list):
        for item in no:
            yield from _nos_da_arvore(item)


def _arvore_da_consulta(conn, sql: str) -> dict:
    """O SQL lido pelo PROPRIO DuckDB (`json_serialize_sql`), nao por regex.

    Regex sobre SQL e palpite: `SELECT *` pode vir como `SELECT c.*`, uma
    coluna vedada pode entrar por subconsulta ou CTE com outro apelido. A
    arvore do parser nao tem como esconder nada disso.
    """
    try:
        bruto = conn.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0]
        arvore = json.loads(bruto)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"SQL bloqueado: nao foi possivel analisar ({exc})")
    if arvore.get("error"):
        raise HTTPException(
            status_code=400,
            detail=f"SQL bloqueado: {arvore.get('error_message') or 'sintaxe invalida'}",
        )
    declaracoes = arvore.get("statements") or []
    if len(declaracoes) != 1:
        raise HTTPException(status_code=400, detail="SQL bloqueado: uma unica consulta por vez")
    return declaracoes[0].get("node") or {}


def _validate_duckdb_select(sql_text: str, conn=None) -> str:
    """As regras de forma. Com `conn`, tambem as regras de conteudo, pela arvore.

    O que a arvore barra, e por que (apurado na auditoria de 05/10/2026):
    - `*` em qualquer SELECT: devolveria toda coluna da linha, inclusive as
      vedadas, sem nunca escrever o nome delas;
    - UNION/EXCEPT/INTERSECT: montam linha a linha o que a agregacao esconde;
    - referencia a coluna vedada, em qualquer nivel da consulta.
    """
    sql = _strip_sql(sql_text)
    lowered = sql.lower()
    if not re.match(r"^\s*(select|with)\b", lowered):
        raise HTTPException(status_code=400, detail="SQL bloqueado: apenas SELECT e WITH são permitidos")
    if ";" in sql:
        raise HTTPException(status_code=400, detail="SQL bloqueado: multiplas instrucoes não são permitidas")
    if SQL_FORBIDDEN_RE.search(sql):
        raise HTTPException(status_code=400, detail="SQL bloqueado por conter comando não permitido")
    allowed_tables = {"anonymous_sessions", "anonymous_session_cuts"}
    if not any(table in lowered for table in allowed_tables):
        raise HTTPException(
            status_code=400,
            detail="SQL deve consultar apenas anonymous_sessions ou anonymous_session_cuts",
        )
    if conn is None:
        return sql
    raiz = _arvore_da_consulta(conn, sql)
    for no in _nos_da_arvore(raiz):
        tipo = str(no.get("type") or no.get("class") or "")
        if tipo == "STAR":
            raise HTTPException(status_code=400, detail="SQL bloqueado: SELECT * nao e permitido")
        if tipo == "SET_OPERATION_NODE":
            raise HTTPException(status_code=400, detail="SQL bloqueado: UNION/EXCEPT/INTERSECT nao sao permitidos")
        if no.get("class") == "COLUMN_REF":
            nomes = [str(n).lower() for n in (no.get("column_names") or [])]
            if nomes and nomes[-1] in COLUNAS_VEDADAS_NA_CONSULTA:
                raise HTTPException(
                    status_code=400,
                    detail=f"SQL bloqueado: a coluna {nomes[-1]} nao pode ser consultada",
                )
    return sql


def _coluna_de_sessoes(conn, sql: str, columns: List[str]) -> int:
    """O indice, no resultado, da coluna COUNT(DISTINCT session_hash) do SELECT de topo.

    E ela que sustenta o piso POR LINHA. O piso de coorte (`cohort_sql`) era a
    unica guarda, e rodava numa consulta separada, escrita pelo mesmo modelo:
    nada obrigava os filtros a serem os mesmos, e nada impedia um GROUP BY com
    grupos de uma sessao — cada linha do resultado era, na pratica, uma pessoa.
    Sem esta coluna a consulta e recusada; com ela, cada linha e conferida.
    """
    raiz = _arvore_da_consulta(conn, sql)
    if raiz.get("type") != "SELECT_NODE":
        raise HTTPException(status_code=400, detail="SQL bloqueado: o nivel superior tem de ser um SELECT")
    for posicao, item in enumerate(raiz.get("select_list") or []):
        if item.get("class") != "FUNCTION" or str(item.get("function_name", "")).lower() != "count":
            continue
        if not item.get("distinct"):
            continue
        filhos = item.get("children") or []
        if len(filhos) != 1 or filhos[0].get("class") != "COLUMN_REF":
            continue
        nomes = [str(n).lower() for n in (filhos[0].get("column_names") or [])]
        if nomes and nomes[-1] == "session_hash" and posicao < len(columns):
            return posicao
    raise HTTPException(
        status_code=400,
        detail=(
            "SQL bloqueado: o SELECT precisa incluir COUNT(DISTINCT session_hash) AS sessoes "
            "para que cada linha do resultado seja conferida contra o piso de coorte"
        ),
    )


def _suprimir_abaixo_do_piso(rows: List[tuple], indice: int, piso: int) -> tuple[List[tuple], int]:
    """Linha com menos de `piso` sessoes distintas nao e mostrada — nem o seu rotulo.

    Esconder so os numeros e deixar a chave do grupo (um tema, uma faixa) ja
    diria que existe uma sessao assim. A linha inteira sai, e a quantidade de
    linhas suprimidas e DECLARADA ao leitor: suprimir oculta, declarar documenta.
    """
    mantidas: List[tuple] = []
    suprimidas = 0
    for row in rows:
        sessoes = _medida(row[indice]) if indice < len(row) else None
        if sessoes is None or sessoes < piso:
            suprimidas += 1
            continue
        mantidas.append(row)
    return mantidas, suprimidas


def _duckdb_connection():
    if not os.path.exists(FROID_DUCKDB_PATH):
        return None
    try:
        import duckdb

        return duckdb.connect(database=FROID_DUCKDB_PATH, read_only=True)
    except Exception:
        return None


def _fallback_analytics_sql(query_text: str) -> Dict[str, str]:
    """As consultas de queda, cada media acompanhada do seu proprio N.

    O RISCO QUE ISTO FECHA: desde a v4 do acervo, coluna de medida nao apurada
    e NULL, e `AVG()` ignora NULL. Sem o `COUNT(coluna)` ao lado, uma coorte de
    100 sessoes das quais 30 nao tiveram voz medida responderia `n=100` com uma
    media calculada sobre 70 — e nada na resposta acusaria. O `cohort_size` conta
    sessoes; `n_<coluna>` conta quantas dessas sessoes de fato mediram aquilo.
    As duas contagens divergirem e informacao clinica, nao ruido.
    """
    query = _normalize_search_text(query_text)
    if "corte" in query or "10 minuto" in query or "janela" in query:
        result_sql = (
            "SELECT cut_label, COUNT(DISTINCT session_hash) AS sessoes, "
            "AVG(ipm_avg) AS ipm_medio, COUNT(ipm_avg) AS n_ipm, "
            "AVG(idm_avg) AS idm_medio, COUNT(idm_avg) AS n_idm, "
            "AVG(words_per_minute) AS palavras_por_minuto_media, "
            "COUNT(words_per_minute) AS n_palavras_por_minuto, "
            "AVG(dissonance_count) AS dissonancias_medias, "
            "COUNT(dissonance_count) AS n_dissonancias "
            "FROM anonymous_session_cuts GROUP BY cut_label ORDER BY cut_label"
        )
        cohort_sql = "SELECT COUNT(DISTINCT session_hash) AS cohort_size FROM anonymous_session_cuts"
    elif "zona" in query:
        result_sql = (
            "SELECT dominant_zone, COUNT(DISTINCT session_hash) AS sessoes, "
            "AVG(ipm_score) AS ipm_medio, COUNT(ipm_score) AS n_ipm, "
            "AVG(vocal_tension) AS tensao_vocal_media, COUNT(vocal_tension) AS n_tensao_vocal "
            "FROM anonymous_sessions GROUP BY dominant_zone ORDER BY sessoes DESC LIMIT 12"
        )
        cohort_sql = "SELECT COUNT(DISTINCT session_hash) AS cohort_size FROM anonymous_sessions"
    elif "medic" in query or "ssri" in query:
        result_sql = (
            "SELECT ssri_medication, COUNT(DISTINCT session_hash) AS sessoes, "
            "AVG(ipm_score) AS ipm_medio, COUNT(ipm_score) AS n_ipm, "
            "AVG(vocal_tension) AS tensao_vocal_media, COUNT(vocal_tension) AS n_tensao_vocal "
            "FROM anonymous_sessions GROUP BY ssri_medication ORDER BY sessoes DESC"
        )
        cohort_sql = "SELECT COUNT(DISTINCT session_hash) AS cohort_size FROM anonymous_sessions"
    else:
        result_sql = (
            "SELECT age_bucket, gender, COUNT(DISTINCT session_hash) AS sessoes, "
            "AVG(ipm_score) AS ipm_medio, COUNT(ipm_score) AS n_ipm, "
            "AVG(vocal_tension) AS tensao_vocal_media, COUNT(vocal_tension) AS n_tensao_vocal, "
            "AVG(session_duration) AS duracao_media "
            "FROM anonymous_sessions GROUP BY age_bucket, gender ORDER BY sessoes DESC LIMIT 20"
        )
        cohort_sql = "SELECT COUNT(DISTINCT session_hash) AS cohort_size FROM anonymous_sessions"
    return {
        "result_sql": result_sql,
        "cohort_sql": cohort_sql,
    }


def _parse_analytics_sql_payload(text: str, query_text: str) -> Dict[str, str]:
    if not text:
        return _fallback_analytics_sql(query_text)
    try:
        parsed = _parse_json_object(text)
        result_sql = str(parsed.get("result_sql") or parsed.get("sql") or "").strip()
        cohort_sql = str(parsed.get("cohort_sql") or "").strip()
        if result_sql and cohort_sql:
            return {"result_sql": result_sql, "cohort_sql": cohort_sql}
    except Exception:
        pass
    result_sql = _strip_sql(text)
    return {
        "result_sql": result_sql,
        "cohort_sql": f"SELECT COUNT(*) AS cohort_size FROM ({result_sql}) AS target_cohort",
    }


SEM_APURACAO_NA_TABELA = "sem apuracao"


def _format_query_table(columns: List[str], rows: List[tuple], limit: int = 50) -> str:
    """A tabela que vai para o modelo narrador e para a tela.

    `str(None)` imprimia o literal `None`, que nao diz nada a quem le e e
    ambiguo para o modelo que resume o resultado logo em seguida. Desde a v4 do
    acervo, NULL numa coluna de medida significa uma coisa so — nao houve
    apuracao — e a celula passa a dizer isso.
    """
    if not rows:
        return "Sem linhas retornadas."
    selected_rows = rows[:limit]
    lines = [" | ".join(columns)]
    for row in selected_rows:
        lines.append(
            " | ".join(
                SEM_APURACAO_NA_TABELA if value is None else str(value) for value in row
            )
        )
    return "\n".join(lines)


async def _query_froid_analytics(payload: FroidExplicaQuery) -> FroidExplicaResponse:
    conn = _duckdb_connection()
    if conn is None:
        return FroidExplicaResponse(
            result_text=(
                "Data mart anonimo ainda nao esta disponivel no servidor. "
                f"Configure FROID_DUCKDB_PATH apontando para {FROID_DUCKDB_PATH} "
                "com a tabela anonymous_sessions para habilitar benchmarks populacionais."
            ),
            engine_used="FROID Explica Analytics - offline",
            citations=["Data Mart Populacional Anonimizado"],
            safety_check_passed=False,
            intent="analytics",
        )

    sql_instruction = (
        "Voce traduz perguntas clinicas agregadas para DuckDB com seguranca LGPD. "
        "Existem duas tabelas anonimas: anonymous_sessions e anonymous_session_cuts. "
        "anonymous_sessions contem: session_hash VARCHAR, age_bucket VARCHAR, gender VARCHAR, "
        "ipm_score DOUBLE, dominant_zone INTEGER, vocal_tension DOUBLE, ssri_medication BOOLEAN, "
        "session_duration INTEGER, schema_version VARCHAR, created_at VARCHAR, session_modality VARCHAR, "
        "spoken_language VARCHAR, analysis_language VARCHAR, report_locale VARCHAR, "
        "session_kind VARCHAR, treatment_phase VARCHAR, session_ordinal INTEGER, "
        "interval_since_previous_days DOUBLE, baseline_ipm DOUBLE, baseline_idm DOUBLE, "
        "baseline_zone INTEGER, baseline_tone VARCHAR, baseline_words_per_minute DOUBLE, "
        "average_idm DOUBLE, average_words_per_minute DOUBLE, dissonance_count INTEGER, "
        "average_spectral_beta DOUBLE, average_spectral_gamma DOUBLE, average_spectral_band_index DOUBLE, "
        "average_mfcc7_delta DOUBLE, average_mfcc9_delta_delta DOUBLE, "
        "baseline_spectral_beta DOUBLE, baseline_spectral_gamma DOUBLE, "
        "cuts_count INTEGER, clinical_notes_count INTEGER, summary_theme VARCHAR, "
        "summary_text_anon VARCHAR, stt_model VARCHAR, llm_model VARCHAR, algorithm_version VARCHAR, "
        "audio_quality VARCHAR, media_interruptions INTEGER, confidence_score DOUBLE, "
        "consent_anonymous_research BOOLEAN, session_type VARCHAR, previous_sessions_count INTEGER, "
        "delta_ipm_from_session_baseline DOUBLE, delta_idm_from_session_baseline DOUBLE, "
        "delta_ipm_vs_last3 DOUBLE, delta_idm_vs_last3 DOUBLE, delta_ipm_vs_historical DOUBLE, "
        "delta_idm_vs_historical DOUBLE, longitudinal_trend VARCHAR, emotional_stability VARCHAR, "
        "recurring_themes VARCHAR, recurring_zones VARCHAR, recurring_risks VARCHAR, metrics_version VARCHAR, "
        "weights_version VARCHAR, privacy_tier VARCHAR, pii_excluded BOOLEAN, raw_audio_retained BOOLEAN, "
        "literal_transcript_retained BOOLEAN, media_loss_events INTEGER, "
        "summary_theme_deid_reason VARCHAR. "
        "anonymous_session_cuts contem: session_hash VARCHAR, cut_hash VARCHAR, cut_index INTEGER, cut_label VARCHAR, "
        "start_second INTEGER, end_second INTEGER, duration_seconds INTEGER, relative_position DOUBLE, "
        "sample_count INTEGER, speech_density DOUBLE, patient_professional_word_ratio DOUBLE, ipm_avg DOUBLE, "
        "idm_avg DOUBLE, dominant_zone INTEGER, coherence_status VARCHAR, emotional_tone VARCHAR, "
        "words_per_minute DOUBLE, theme VARCHAR, dissonance_count INTEGER, mfcc7 DOUBLE, mfcc9 DOUBLE, "
        "f0_mean DOUBLE, zcr DOUBLE, jitter DOUBLE, shimmer DOUBLE, "
        "jitter_proxy_index DOUBLE, shimmer_proxy_index DOUBLE, jitter_unit VARCHAR, shimmer_unit VARCHAR, "
        "subharmonic_5_12 DOUBLE, "
        "subharmonic_12_20 DOUBLE, subharmonic_20_40 DOUBLE, vocal_basal_85_165 DOUBLE, "
        "spectral_delta_0_4 DOUBLE, spectral_theta_4_8 DOUBLE, spectral_alpha_8_12 DOUBLE, "
        "spectral_beta_12_30 DOUBLE, spectral_gamma_30_80 DOUBLE, spectral_band_index DOUBLE, "
        "mfcc7_delta DOUBLE, mfcc9_delta DOUBLE, mfcc7_delta_delta DOUBLE, mfcc9_delta_delta DOUBLE, "
        "cut_trigger VARCHAR, cut_summary_anon VARCHAR, "
        "patient_summary_anon VARCHAR, professional_summary_anon VARCHAR, patient_word_count INTEGER, "
        "professional_word_count INTEGER, intervention_category VARCHAR, patient_response VARCHAR, "
        "ipm_delta_from_baseline DOUBLE, idm_delta_from_baseline DOUBLE, "
        "dissonance_delta_from_baseline DOUBLE, ipm_delta_previous_cut DOUBLE, "
        "idm_delta_previous_cut DOUBLE, dissonance_delta_previous_cut DOUBLE, "
        "quality_confidence DOUBLE, stt_model VARCHAR, llm_model VARCHAR, algorithm_version VARCHAR, "
        "audio_quality VARCHAR, theme_predominant VARCHAR, relevant_dissonances VARCHAR, "
        "ipm_delta_after_intervention DOUBLE, "
        "idm_delta_after_intervention DOUBLE, dissonance_delta_after_intervention DOUBLE, "
        "dominant_zone_shift VARCHAR, emotional_tone_shift VARCHAR, cadence_shift VARCHAR, "
        "semantic_coherence_shift VARCHAR, biomarker_snapshot_json VARCHAR, subharmonic_snapshot_json VARCHAR, "
        "cut_context_json VARCHAR, previous_cut_context VARCHAR, next_cut_context VARCHAR, "
        "response_ipm_direction VARCHAR, response_idm_direction VARCHAR, response_dissonance_direction VARCHAR, "
        "metrics_version VARCHAR, weights_version VARCHAR, media_loss_events INTEGER, "
        "theme_deid_reason VARCHAR, transcript_scope VARCHAR. "
        # SEM ESTE PARAGRAFO, O ACERVO HONESTO PRODUZ RESPOSTA DESONESTA.
        #
        # Ate a v3, ausencia de medida era gravada como 0.0 e entrava na media
        # puxando-a para baixo. Desde a v4 e NULL, e `AVG()` ignora NULL — o que
        # e correto e, sozinho, perigoso: a media passa a ser de um subconjunto
        # que nao aparece em lugar nenhum da resposta. O modelo precisa saber
        # disso para escrever o `COUNT` ao lado, senao devolve `n=100` sobre uma
        # media de 70 e ninguem tem como perceber.
        "IMPORTANTE — colunas de MEDIDA (ipm_score, ipm_avg, idm_avg, vocal_tension, "
        "jitter, shimmer, f0_mean, zcr, mfcc*, spectral_*, subharmonic_*, os delta_* e "
        "os baseline_*) podem ser NULL: NULL significa NAO APURADO nessa sessao ou corte, "
        "nunca zero. AVG/SUM ignoram NULL silenciosamente, entao para TODA coluna de "
        "medida agregada inclua tambem COUNT(<coluna>) AS n_<coluna>, para que o leitor "
        "veja sobre quantos registros a media foi calculada. Nunca use "
        "coalesce(<coluna de medida>, 0) nem IFNULL: isso reintroduz o zero que a v4 "
        "eliminou. schema_version distingue as eras — linhas 'anonymous_datamart_v3' e "
        "anteriores gravavam 0.0 por ausencia; filtre por "
        f"schema_version IN {VERSOES_SEM_ZERO_FALSO!r} quando a pergunta depender de medida "
        f"acustica. Em anonymous_session_cuts, patient_word_count, professional_word_count, "
        "speech_density, intervention_category, theme e theme_predominant so sao DO CORTE a "
        f"partir de '{VERSAO_DO_ACERVO}' (ou transcript_scope = 'corte'); antes disso eram da "
        "sessao inteira repetidos em cada corte, ou uma categoria fixa. theme e "
        "theme_predominant sao texto curto escrito pela IA e desidentificado: referencias "
        "aparecem como marcadores [NOME], [DATA], [LOCAL]; vazio com theme_deid_reason diz "
        "por que nao ha tema. dominant_zone e baseline_zone valem 1..12 ou NULL. "
        "Retorne somente JSON valido com result_sql e cohort_sql. "
        "result_sql deve ser SELECT agregado, sem dados individuais, e OBRIGATORIAMENTE "
        "incluir no SELECT de nivel superior COUNT(DISTINCT session_hash) AS sessoes: cada "
        "linha do resultado so e exibida quando esse numero atinge o piso de coorte, e sem "
        "a coluna a consulta e recusada. Nao use SELECT *, UNION, nem as colunas "
        "professional_summary_anon, cut_summary_anon, patient_summary_anon, summary_text_anon, "
        "cut_context_json, biomarker_snapshot_json e subharmonic_snapshot_json. "
        "cohort_sql deve retornar COUNT(DISTINCT session_hash) AS cohort_size a partir da coorte consultada "
        "com os mesmos filtros de coorte usados no result_sql. Nao use markdown."
    )
    sql_text, sql_engine = await _generate_froid_explain_text(
        sql_instruction,
        payload.query_text,
        temperature=0.0,
        max_tokens=500,
        json_mode=True,
        json_schema=_ESQUEMA_SQL_DO_DATA_FROID,
        # Duas consultas SQL curtas sobre um esquema descrito na instrucao:
        # nao e o caminho clinico (item 20).
        esforco="low",
        piso_de_tokens=2_000,
    )
    sql_payload = _parse_analytics_sql_payload(sql_text, payload.query_text)
    try:
        result_sql = _validate_duckdb_select(sql_payload["result_sql"], conn)
        cohort_sql = _validate_duckdb_select(sql_payload["cohort_sql"], conn)
    except HTTPException:
        try:
            conn.close()
        except Exception:
            pass
        raise

    try:
        cohort_row = conn.execute(cohort_sql).fetchone()
        cohort_size = int(cohort_row[0] if cohort_row else 0)
    except Exception as exc:
        try:
            conn.close()
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"Erro de validacao SQL: {exc}")

    if cohort_size < FROID_ANALYTICS_MIN_K:
        try:
            conn.close()
        except Exception:
            pass
        return FroidExplicaResponse(
            result_text=(
                "Acesso bloqueado por governanca de dados e LGPD. "
                f"A coorte resultante contém {cohort_size} registros. O Data-FROID "
                f"exige coortes de pelo menos {FROID_ANALYTICS_MIN_K}. Refine para uma "
                "coorte maior ou use apenas a leitura qualitativa da sessão atual."
            ),
            engine_used=f"FROID Explica Analytics - {sql_engine}",
            citations=["Data Mart Populacional Anonimizado"],
            safety_check_passed=False,
            intent="analytics",
        )

    try:
        result = conn.execute(result_sql)
        columns = [description[0] for description in result.description]
        rows = result.fetchmany(50)
        indice_sessoes = _coluna_de_sessoes(conn, result_sql, columns)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Erro ao executar SQL analitico: {exc}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

    rows, suprimidas = _suprimir_abaixo_do_piso(rows, indice_sessoes, FROID_ANALYTICS_MIN_K)
    if not rows:
        return FroidExplicaResponse(
            result_text=(
                "Acesso bloqueado por governanca de dados e LGPD. "
                f"Nenhuma linha do resultado reune {FROID_ANALYTICS_MIN_K} sessoes distintas "
                f"({suprimidas} linha(s) suprimida(s)). Refine para uma coorte maior ou use "
                "apenas a leitura qualitativa da sessão atual."
            ),
            engine_used=f"FROID Explica Analytics - {sql_engine}",
            citations=["Data Mart Populacional Anonimizado"],
            safety_check_passed=False,
            intent="analytics",
        )
    table_text = _format_query_table(columns, rows)
    if suprimidas:
        table_text += (
            f"\n({suprimidas} linha(s) suprimida(s) por reunir menos de "
            f"{FROID_ANALYTICS_MIN_K} sessoes distintas)"
        )
    report_instruction = (
        "Voce e o estatistico medico do FROID. Analise somente dados agregados anonimizados. "
        "Explique padroes, limites e implicacoes clinicas sem diagnosticar individuos. "
        "Celulas com 'sem apuracao' significam que a medida NAO foi feita — nao as leia "
        "como zero nem as ignore em silencio. Quando houver coluna n_<medida> menor que o "
        "numero de registros da coorte, diga sobre quantos registros a media foi de fato "
        "calculada: uma media de 70 sessoes apresentada como sendo de 100 e o erro que "
        "esta instrucao existe para impedir."
    )
    report_prompt = (
        f"Pergunta original: {payload.query_text}\n"
        f"Coorte aprovada: n={cohort_size}\n"
        f"Resultado agregado:\n{table_text}"
    )
    report_text, report_engine = await _generate_froid_explain_text(
        report_instruction,
        report_prompt,
        temperature=0.25,
        max_tokens=900,
        esforco="medium",
        piso_de_tokens=4_000,
    )
    if not report_text:
        report_text = (
            f"Coorte aprovada com n={cohort_size}. Resultado agregado:\n{table_text}"
        )

    return FroidExplicaResponse(
        result_text=report_text,
        engine_used=f"FROID Explica Analytics - {report_engine}",
        citations=["Data Mart Populacional Anonimizado"],
        safety_check_passed=True,
        intent="analytics",
    )


class SessionReportStoreUnavailable(RuntimeError):
    """O acervo existe e nao pode ser lido.

    Existe para separar duas respostas que ate aqui tinham a mesma cara: "voce
    nao tem relatorio nenhum" e "eu nao consegui ler o teu acervo". As duas
    chegavam ao painel como lista vazia, com HTTP 200, e o profissional lia a
    segunda como a primeira.
    """


def _load_session_reports(
    *, reveal_transcripts: bool = True, strict: bool = False
) -> Dict[str, dict]:
    """Le o acervo de relatorios do disco.

    ``strict`` decide o que fazer quando a LEITURA FALHA — nunca o que fazer
    quando ela devolve pouco. Arquivo ausente e vazio de verdade nos dois
    modos. Arquivo ilegivel levanta ``SessionReportStoreUnavailable`` em modo
    estrito, e degrada para {} fora dele, porque os chamadores de escrita e de
    contagem nao podem derrubar a requisicao inteira por causa do acervo.

    Quem responde uma LISTAGEM a um humano usa strict=True. Sempre.
    """
    try:
        if not os.path.exists(FROID_SESSION_REPORTS_PATH):
            return {}
        with open(FROID_SESSION_REPORTS_PATH, "r", encoding="utf-8") as report_file:
            data = json.load(report_file)
        if not isinstance(data, dict):
            raise SessionReportStoreUnavailable(
                "session_reports.json nao contem um objeto JSON"
            )
        reports = {}
        for session_id, report in data.items():
            if not isinstance(report, dict):
                continue
            if report.get("transcript_encrypted") and not reveal_transcripts:
                reports[session_id] = dict(report)
                continue
            reports[session_id] = _revelar_transcricao(report)
        return reports
    except SessionReportStoreUnavailable:
        LOGGER.exception("Unable to load persisted session reports")
        if strict:
            raise
        return {}
    except Exception as erro:
        LOGGER.exception("Unable to load persisted session reports")
        if strict:
            raise SessionReportStoreUnavailable(str(erro)) from erro
        return {}


def _revelar_transcricao(report: dict) -> dict:
    """Decifra a transcricao de UM relatorio; sem cifra ou com falha, o
    registro sai trancado e DECLARADO (transcript_storage_locked), nunca
    descartado. Regra unica para o carregador e para as ferramentas do
    Explica (revisao 20/10/2026, item 18)."""
    if not report.get("transcript_encrypted"):
        return report
    if not CLINICAL_TEXT_CIPHER:
        locked = dict(report)
        locked["transcript"] = ""
        locked["transcript_storage_locked"] = True
        return locked
    try:
        revelado = CLINICAL_TEXT_CIPHER.reveal(report, "transcript", "transcript_encrypted")
        revelado.pop("transcript_storage_locked", None)
        revelado.pop("transcript_storage_error", None)
        return revelado
    except Exception:
        # Larga o suficiente de proposito. Antes so TokenEncryptionError era
        # contida aqui, e qualquer outra falha de decifragem — chave
        # rotacionada, campo com formato inesperado — subia ate o except do
        # carregador e transformava o acervo INTEIRO em {}. Um registro ruim
        # apagava a lista de todo mundo.
        LOGGER.exception("Unable to decrypt clinical transcript")
        locked = dict(report)
        locked["transcript"] = ""
        locked["transcript_storage_locked"] = True
        locked["transcript_storage_error"] = True
        return locked


def _save_session_reports(reports: Dict[str, dict]) -> None:
    protected_reports = {}
    for session_id, report in reports.items():
        protected = dict(report)
        if protected.get("transcript"):
            if not CLINICAL_TEXT_CIPHER:
                raise RuntimeError("FROID_CLINICAL_RECORD_ENCRYPTION_KEYS is required")
            protected = CLINICAL_TEXT_CIPHER.protect(
                protected, "transcript", "transcript_encrypted"
            )
        protected_reports[session_id] = protected
    report_dir = os.path.dirname(FROID_SESSION_REPORTS_PATH) or "."
    os.makedirs(report_dir, exist_ok=True)
    tmp_path = f"{FROID_SESSION_REPORTS_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as report_file:
        json.dump(protected_reports, report_file, ensure_ascii=False, indent=2)
    os.replace(tmp_path, FROID_SESSION_REPORTS_PATH)
    os.chmod(FROID_SESSION_REPORTS_PATH, 0o600)
    _mirror_legacy_state_to_postgres(protected_reports)


def _report_for_api(report: dict) -> dict:
    public_report = dict(report or {})
    public_report.pop("transcript_encrypted", None)
    return public_report


def _mirror_legacy_state_to_postgres(reports: Optional[Dict[str, dict]] = None) -> None:
    """Best-effort Phase 1 mirror; legacy JSON remains authoritative."""
    if not TENANT_STORE.enabled:
        return
    try:
        TENANT_STORE.sync_all(
            _identity_state_snapshot(),
            reports
            if reports is not None
            else _load_session_reports(reveal_transcripts=False),
        )
    except Exception:
        LOGGER.exception(
            "PostgreSQL mirror failed; the authoritative legacy write was preserved"
        )


# The migration can mirror safely only after the mirror helper has been defined.
if CALENDAR_TOKEN_MIGRATION_REQUIRED:
    _save_identity_state()


def _tipos_de_cadastro(profile) -> list[str]:
    """Os cadastros que esta conta carrega. Um, ou dois.

    Ate 09/09/2026 um e-mail valia UM produto: o `account_type` do perfil
    decidia se a pessoa tinha o painel clinico ou o NR-1, e a travessia era
    recusada com 409 — porque trocar o tipo da organizacao devolve
    `patients.read_all` a quem esta do lado do empregador.

    A recusa continua valendo, e nao foi afrouxada: ela protege a MESMA
    organizacao, e e exatamente por isso que o segundo produto e uma SEGUNDA
    organizacao, nunca a primeira convertida. `account_type` segue sendo o
    cadastro em que a conta nasceu; `second_account` e o que veio depois.
    """
    if not isinstance(profile, dict):
        return []
    tipos = [str(profile.get("account_type") or "individual").strip().lower()]
    segundo = profile.get("second_account")
    if isinstance(segundo, dict):
        tipo = str(segundo.get("account_type") or "").strip().lower()
        if tipo in {"individual", "organization", "nr1_company"}:
            tipos.append(tipo)
    return tipos


def _documento_da_empresa_nr1(profile) -> str:
    """O CNPJ que responde pela avaliacao NR-1, no cadastro primario ou no segundo.

    Uma fonte so: quem confere a prontidao do NR-1 e quem provisiona a
    organizacao precisam da mesma resposta, e copia dessa decisao ja divergiu
    em silencio neste repositorio.
    """
    if not isinstance(profile, dict):
        return ""
    if str(profile.get("account_type") or "").strip().lower() == "nr1_company":
        return _local_digits_only(profile.get("organization_document"))
    segundo = profile.get("second_account")
    if (
        isinstance(segundo, dict)
        and str(segundo.get("account_type") or "").strip().lower() == "nr1_company"
    ):
        return _local_digits_only(segundo.get("organization_document"))
    return ""


def _cadastro_clinico(account_type) -> bool:
    """O cadastro consome sessao? So esses entram na fila da cortesia.

    A empresa contratante do NR-1 nao compra sessao nenhuma: o produto dela
    corre por contrato e o preco acompanha o efetivo. Ate 09/09/2026 ela
    recebia o mesmo lote de cortesia dos clinicos, e o efeito era visivel — o
    painel dela abria com "Saldo: 5 sessoes" de um produto que ela nao contratou
    (foi a queixa apurada na conta da TATICCA), e cada empresa cadastrada
    consumia uma vaga de uma promocao dirigida a profissionais e clinicas.
    """
    return str(account_type or "individual").lower() != "nr1_company"


def _trial_sessions_for_position(position: int) -> int:
    """Quantas sessoes de cortesia a vaga `position` recebe (1-based).

    Le FROID_TRIAL_TIERS, que e a fonte do numero anunciado nas paginas
    institucionais. Fora das vagas anunciadas vale FROID_TRIAL_SESSIONS.
    """
    if FROID_TRIAL_SESSIONS <= 0:
        # A chave desliga o programa inteiro, tabela inclusive.
        return 0
    restante = max(1, _local_int(position) or 1)
    for vagas, sessoes in FROID_TRIAL_TIERS:
        if restante <= vagas:
            return sessoes
        restante -= vagas
    return FROID_TRIAL_SESSIONS


def _next_trial_position() -> int:
    """A vaga do proximo cadastro clinico na fila da promocao.

    Conta os cadastros clinicos que JA existem, inclusive os anteriores a este
    programa: "os 100 primeiros profissionais" sao os primeiros da plataforma, e
    nao os primeiros depois desta mudanca. Quem ja esta cadastrado nao recebe
    credito retroativo — mas ocupa a vaga que de fato ocupou.

    O maximo entre a contagem e a maior vaga ja gravada impede que a fila ande
    para tras: perfil removido nao devolve vaga, e duas pessoas nunca recebem o
    mesmo numero.
    """
    total = 0
    maior = 0
    for perfil in PROFESSIONAL_PROFILES.values():
        if not isinstance(perfil, dict):
            continue
        # Pelos DOIS cadastros da conta, e nao so pelo primario.
        #
        # A empresa NR-1 que acrescenta o Psique tem `account_type` nao-clinico
        # e um `second_account` clinico: lendo so o primario ela recebia a
        # cortesia, gravava a vaga — e ficava invisivel para a fila, que
        # devolveria o mesmo numero ao profissional seguinte. Duas contas com a
        # mesma vaga tornam a promocao inauditavel, que e a unica coisa que a
        # vaga existe para garantir.
        if not any(_cadastro_clinico(t) for t in _tipos_de_cadastro(perfil)):
            continue
        total += 1
        maior = max(maior, max(0, _local_int(perfil.get("trial_position"))))
    return max(total, maior) + 1


def _trial_state(profile: Optional[dict]) -> dict:
    """Onde a conta esta no periodo de cortesia.

    Conta "em cortesia" e a que recebeu as sessoes de teste e NUNCA comprou.
    Assim que houver uma compra registrada, ela deixa de estar em cortesia para
    sempre — inclusive se o saldo comprado zerar depois. E a partir dai vale a
    regra do cliente pagante: sessao entregue vira pendencia de acerto, nunca
    recusa.
    """
    vazio = {
        "on_trial": False,
        "trial_sessions": 0,
        "trial_used": 0,
        "trial_remaining": 0,
        "trial_exhausted": False,
        "trial_position": 0,
    }
    if not isinstance(profile, dict):
        return vazio
    concedidas = max(0, _local_int(profile.get("trial_sessions")))
    if concedidas <= 0:
        return vazio
    compras = profile.get("session_credit_purchases")
    if isinstance(compras, list) and compras:
        return vazio
    usadas = max(0, _local_int(profile.get("used_sessions")))
    restantes = max(0, concedidas - usadas)
    return {
        "on_trial": True,
        "trial_sessions": concedidas,
        "trial_used": min(usadas, concedidas),
        "trial_remaining": restantes,
        "trial_exhausted": restantes <= 0,
        # Viaja com o estado para que a tela possa dizer POR QUE o lote foi
        # este, e para que o suporte confira a vaga sem abrir o arquivo.
        "trial_position": max(0, _local_int(profile.get("trial_position"))),
    }


def _trial_blocks_new_session(email: str) -> bool:
    """Se a cortesia acabou e nada foi comprado, nao se inicia outra sessao.

    Esta e a UNICA recusa nova do modulo, e ela vale so para conta que nunca
    comprou. Nao alcanca o salvamento de relatorio — /api/session-reports nao
    passa por portao nenhum de assinatura, de proposito, para que uma sessao ja
    atendida nunca seja descartada.
    """
    estado = _trial_state(PROFESSIONAL_PROFILES.get(_normalize_email(email)))
    return bool(estado["on_trial"] and estado["trial_exhausted"])


def _trial_block_detail(email: str) -> str:
    """O aviso diz o lote QUE ESTA CONTA recebeu, e nao o padrao do servidor.

    Com o programa escalonado o numero deixou de ser um so: o profissional da
    vaga 40 recebeu 20 sessoes, o da vaga 150 recebeu 10. Ler a constante do
    modulo aqui poria "As 10 sessoes de cortesia foram utilizadas" na tela de
    quem tinha 20 — rotulo que descreve outra coisa, e o leitor confia nele.
    """
    estado = _trial_state(PROFESSIONAL_PROFILES.get(_normalize_email(email)))
    concedidas = max(0, _local_int(estado.get("trial_sessions")))
    # Sem lote conhecido a frase sai sem numero. Preencher com o padrao seria
    # afirmar uma concessao que nao foi apurada.
    quantas = f"As {concedidas} sessões" if concedidas else "As sessões"
    return (
        f"{quantas} de cortesia foram utilizadas. "
        "Escolha um pacote para continuar. Outras configurações podem ser "
        f"tratadas por {FROID_TRIAL_CONTACT_EMAIL}."
    )


# Fase 7.4, etapa 3: conta nova nasce na carteira unica V2, com o trial V2
# (10 creditos/14 dias, decisao do dono de 05/10/2026) no lugar da cortesia V1.
# Desligado por padrao; volta atras sem deploy.
FROID_PSIQUE_V2_NEW_ACCOUNTS = os.getenv(
    "FROID_PSIQUE_V2_NEW_ACCOUNTS", "false"
).strip().lower() in {"1", "true", "yes", "on"}

PSIQUE_V2_TRIAL_BLOCK_DETAIL = (
    "Seu período de teste terminou e ainda não há créditos comprados. "
    "Compre créditos em Administrativo para iniciar uma nova sessão."
)


def _psique_v2_identidade_para_trial(user: dict, email: str):
    """A identidade ja provada pelo login, no formato que o trial V2 exige.

    Google prova o e-mail; senha so vale com e-mail verificado (caixa ou convite
    de clinica). Sem prova, devolve None e a conta segue a cortesia V1.
    `legacy_history_checked`: o chamador so usa isto para perfil NOVO, entao nao
    ha beneficio V1 anterior neste e-mail.
    """
    from psique_identity import TrialIdentity

    provedor = str((user or {}).get("provider") or "").strip().lower()
    agora = datetime.now(timezone.utc)
    if provedor == "google":
        return TrialIdentity(email=email, verified_at=agora, verification_ref="google-login",
                             legacy_benefit_ref=None, legacy_history_checked=True)
    if provedor == "password":
        credencial = PROFESSIONAL_CREDENTIALS.get(email)
        if isinstance(credencial, dict) and credencial.get("email_verified"):
            via = str(credencial.get("verified_via") or "email")
            # Identidade criada so pelo convite de clinica nunca provou a caixa:
            # nasce no V2, mas o trial sai INELIGIBLE (sem creditos gratis). Sem
            # isto, um administrador fabricaria testes com e-mails inventados.
            sem_prova_de_caixa = via == "clinic_invitation"
            return TrialIdentity(email=email, verified_at=agora,
                                 verification_ref=f"password-{via}",
                                 legacy_benefit_ref=("clinic-invitation-sem-prova-de-caixa"
                                                     if sem_prova_de_caixa else None),
                                 legacy_history_checked=True)
    return None


def _psique_v2_conta_nova_pode_nascer(user: dict, email: str, account_type: str,
                                      organization_document) -> bool:
    """Pre-condicoes para a conta nova nascer no V2; qualquer falta = cortesia V1.

    A organizacao tem de ser SO desta conta: uma clinica que ja existe pelo CNPJ
    tem colegas com saldo V1, e converte-la aqui mexeria no saldo deles.
    """
    if not (FROID_PSIQUE_V2_NEW_ACCOUNTS and FROID_PSIQUE_V2_BILLING_ENABLED
            and TENANT_STORE.enabled):
        return False
    if not os.getenv("FROID_RUNTIME_DATABASE_URL", "").strip():
        return False
    if _psique_v2_identidade_para_trial(user, email) is None:
        return False
    try:
        from psique_identity import TrialKeyring

        TrialKeyring.from_env().tokens(email, [])
    except Exception:
        LOGGER.warning("Conta nova fica na cortesia V1: chave do trial V2 ausente ou invalida.")
        return False
    organizacao = str(tenant_organization_id_for_profile(email, account_type, organization_document))
    for outro_email, perfil in PROFESSIONAL_PROFILES.items():
        if _normalize_email(outro_email) == email or not isinstance(perfil, dict):
            continue
        outra = str(tenant_organization_id_for_profile(
            _normalize_email(outro_email),
            str(perfil.get("account_type") or "individual").lower(),
            perfil.get("organization_document")))
        if outra == organizacao:
            return False
    return True


def _psique_v2_nascer(user: dict, email: str, account_type: str, organization_document) -> dict:
    """Converte a carteira recem-criada pelo espelho (V1, saldo 0) e concede o trial V2.

    Mesma maquina da etapa 1 (backfill da 048, net=0) seguida do GRANT_TRIAL.
    Levanta excecao em qualquer falha; o chamador devolve a conta a cortesia V1.
    """
    import psycopg as _psycopg
    from psique_credits import PsiqueCredits
    from psique_identity import EvidenceError, TrialKeyring

    identidade = _psique_v2_identidade_para_trial(user, email)
    if identidade is None:
        raise EvidenceError("VERIFIED_IDENTITY_REQUIRED")
    runtime_dsn = os.getenv("FROID_RUNTIME_DATABASE_URL", "").strip()
    organizacao = str(tenant_organization_id_for_profile(email, account_type, organization_document))
    usuario = str(stable_uuid("user", email))
    membro = str(stable_uuid("membership", organizacao, usuario))
    contexto = AccessContext.create(
        organization_id=organizacao, membership_id=membro, user_id=usuario, roles=["owner"],
        organization_type=tenant_organization_type_for_account(account_type))

    def _sem_material(*_args, **_kwargs):
        raise EvidenceError("LOADER_NOT_USED_BY_ACCOUNT_BIRTH")

    servico = PsiqueCredits(
        lambda: _psycopg.connect(runtime_dsn, autocommit=True, connect_timeout=10),
        identity_loader=lambda _user_id: identidade, material_loader=_sem_material,
        keyring=TrialKeyring.from_env())
    if TENANT_STORE.organization_other_members(organizacao, usuario):
        # O arquivo de perfis nao enxerga membros que so existem no banco
        # (convidados). Organizacao compartilhada nao e convertida por cadastro.
        raise EvidenceError("ORGANIZACAO_COMPARTILHADA")
    conversao = servico.backfill_from_v1(contexto, 0, ever_purchased=False,
                                         note="Fase 7.4: conta nova nasce no V2")
    trial = servico.grant_trial(contexto)
    return {"conversao": conversao, "trial": trial, "organization_id": organizacao}


def _conta_no_psique_v2(email: str, profile: Optional[dict]) -> bool:
    """A conta deste perfil ja vive na carteira unica V2?

    Marca gravada no nascimento (etapa 3) ou, para quem foi convertido depois
    (etapa 4), a carteira da organizacao do proprio perfil. Falha de leitura =
    False: a regra V1 continua valendo, como antes.
    """
    if not isinstance(profile, dict):
        return False
    if str(profile.get("credit_origin") or "").startswith("psique_v2"):
        return True
    if not (globals().get("FROID_PSIQUE_V2_BILLING_ENABLED", False) and TENANT_STORE.enabled):
        return False
    organizacao = str(tenant_organization_id_for_profile(
        _normalize_email(email), str(profile.get("account_type") or "individual").lower(),
        profile.get("organization_document")))
    return _organization_uses_psique_v2(organizacao)


MEMBER_QUOTA_BLOCK_DETAIL = (
    "O limite de sessões atribuído a você nesta clínica foi atingido. "
    "Peça ao responsável pela clínica para ampliar a sua cota."
)


def _member_quota_block_detail(context: Optional[AccessContext]) -> str:
    """Portao de cota por membro no inicio da sessao. Devolve o aviso, ou "".

    Regra do dono (18/10/2026): a sessao so e recusada pelo limite que o
    responsavel atribuiu ao profissional ou pelo esgotamento do pool. A
    cobranca acontece so ao arquivar o relatorio e, por politica, nunca recusa
    o atendimento (migration 052 conta e protege ali); entao o unico lugar em
    que o limite BARRA e aqui, antes de a sessao existir. Sem cota atribuida,
    nada muda. Falha de leitura libera e fica no log: e portao de cota, nao
    de seguranca.
    """
    if context is None or not TENANT_STORE.enabled:
        return ""
    try:
        cota = TENANT_STORE.member_quota(
            organization_id=context.organization_id, membership_id=context.membership_id
        )
    except Exception:
        LOGGER.exception(
            "Portao de cota nao conseguiu ler a cota do membro %s em %s; liberando.",
            context.membership_id,
            context.organization_id,
        )
        return ""
    if cota and cota["remaining"] <= 0:
        LOGGER.info(
            "Portao de cota: membro %s em %s atingiu %s/%s sessoes",
            context.membership_id,
            context.organization_id,
            cota["consumed_sessions"],
            cota["quota_sessions"],
        )
        return MEMBER_QUOTA_BLOCK_DETAIL
    return ""


def _psique_v2_start_block_detail(context: Optional[AccessContext]) -> str:
    """Portao V2 de inicio de sessao (D2a). Devolve o aviso, ou "" se pode iniciar.

    So vale para organizacao ja na carteira unica V2. Pode iniciar quem tem saldo
    disponivel (trial ativo incluso) OU ja comprou alguma vez. Falha de leitura
    NUNCA bloqueia: e portao de receita, nao pode impedir atendimento por defeito
    de infraestrutura. Nao alcanca o salvamento de relatorio (politica A da 7.2).
    """
    if context is None or not (FROID_PSIQUE_V2_BILLING_ENABLED and TENANT_STORE.enabled):
        return ""
    if not _organization_uses_psique_v2(context.organization_id):
        return ""
    try:
        if TENANT_STORE.psique_v2_ever_purchased(context.organization_id):
            return ""
        saldo = _psique_session_charger().balance(context)
        if _local_int(saldo.get("available_balance")) > 0:
            return ""
    except Exception:
        LOGGER.exception("Portao V2 de inicio nao conseguiu ler a carteira de %s; liberando.",
                         context.organization_id)
        return ""
    return PSIQUE_V2_TRIAL_BLOCK_DETAIL


def _professional_access_status(email: str) -> dict:
    owner_email = _normalize_email(email)
    profile = PROFESSIONAL_PROFILES.get(owner_email) if owner_email else None
    selected_plan = str((profile or {}).get("selected_plan") or "").strip()
    lgpd_acknowledged = bool((profile or {}).get("lgpd_acknowledged"))
    has_profile = bool(profile)
    profile_fields = (profile or {}).get("profile_fields")
    profile_fields = profile_fields if isinstance(profile_fields, dict) else {}
    account_type = str((profile or {}).get("account_type") or "individual").lower()
    tipos_de_cadastro = _tipos_de_cadastro(profile)
    tipos_clinicos = [t for t in tipos_de_cadastro if t != "nr1_company"]
    # A chave de conferencia sai do lado CLINICO da conta, que nem sempre e o
    # cadastro primario: a empresa que acrescenta o Psique responde por CNPJ no
    # NR-1 e por CPF no consultorio.
    professional_cpf = _local_digits_only(
        profile_fields.get("legalRepresentativeCpf")
        if "organization" in tipos_clinicos
        else profile_fields.get("cpf") or (profile or {}).get("document")
    )
    payment_status = str((profile or {}).get("payment_status") or "").lower()
    total_sessions = max(0, _local_int((profile or {}).get("total_sessions")))
    used_sessions = max(0, _local_int((profile or {}).get("used_sessions")))
    remaining_sessions = max(
        0,
        _local_int((profile or {}).get("remaining_sessions") if profile else 0)
        if (profile or {}).get("remaining_sessions") is not None
        else total_sessions - used_sessions,
    )
    # O portao virou "suspensao apenas": quem se cadastrou entra; quem foi
    # cortado por decisao administrativa, nao.
    #
    # "pending" e o estado dos cadastros gravados enquanto a liberacao previa
    # existia. Le-los aqui como liberados e o que de fato solta essas contas,
    # sem varrer nem reescrever a base — e por isso a conversao mora na leitura
    # e nao numa migracao: nenhum dado precisa ser reescrito para a decisao
    # valer, e voltar atras nao exige desfazer escrita nenhuma.
    approval_status = str(
        (profile or {}).get("access_approval_status") or "approved"
    ).strip().lower()
    if approval_status == "pending":
        approval_status = "approved"
    if approval_status not in {"approved", "rejected", "suspended"}:
        # Valor que nenhum caminho de escrita produz: so o endpoint
        # administrativo grava este campo, e ele valida contra conjunto
        # fechado. Ausencia de suspensao explicita nao bloqueia — mas tambem
        # nao passa em silencio, porque estado corrompido sem aviso e
        # indistinguivel de estado integro.
        LOGGER.warning(
            "access_approval_status desconhecido em %s: %r — tratado como liberado",
            owner_email,
            approval_status,
        )
        approval_status = "approved"
    access_allowed = approval_status == "approved"
    # "Pronto para usar" significa coisas diferentes para produtos diferentes, e
    # aplicar a régua do clínico à empresa mantinha o cadastro NR-1 preso em
    # onboarding para sempre.
    #
    # O produto clínico é vendido por pacote de sessões: sem plano escolhido, sem
    # pagamento e sem crédito restante não há o que liberar, porque cada sessão
    # consome um crédito.
    #
    # A empresa contratante do NR-1 não compra sessão nenhuma. Ela contrata a
    # avaliação de riscos psicossociais, cujo preço acompanha o efetivo e corre
    # por contrato, não por consumo. Exigir dela plano, pagamento de pacote e
    # crédito de sessão é exigir o que o produto dela não tem — e o efeito era
    # concreto: `onboarding_required` nunca ficava falso, e a empresa era
    # devolvida do painel NR-1 toda vez que tentava entrar.
    #
    # O que faz sentido exigir dela: existir, ter declarado o CNPJ que responde
    # pela avaliação, ter reconhecido o tratamento de dados, e ter passado pela
    # aprovação quando ela é exigida.
    #
    # E "pronto" deixou de ser UM booleano quando a mesma conta passou a poder
    # carregar os dois produtos (09/09/2026). A clinica que contrata o NR-1 da
    # propria empresa fica pronta no NR-1 antes de comprar o primeiro pacote de
    # sessoes; com um `access_ready` unico ela seria devolvida do painel de
    # conformidade por falta de credito CLINICO — a mesma regua trocada que
    # este bloco inteiro existe para impedir, agora dentro de uma conta so.
    tem_produto_nr1 = "nr1_company" in tipos_de_cadastro
    tem_produto_clinico = bool(tipos_clinicos)
    organization_document = _documento_da_empresa_nr1(profile)
    nr1_pronto = (
        tem_produto_nr1
        and has_profile
        and lgpd_acknowledged
        and len(organization_document) == 14
        and access_allowed
    )
    clinico_pronto = (
        tem_produto_clinico
        and has_profile
        and lgpd_acknowledged
        and bool(selected_plan)
        and bool(professional_cpf)
        and payment_status in PAID_SESSION_STATUSES
        and remaining_sessions > 0
        and access_allowed
    )
    # Sessoes entregues sem credito disponivel. O atendimento nunca e bloqueado
    # nem o registro clinico descartado por questao de credito: a pendencia fica
    # registrada e e avisada a cada acesso para o administrador acertar.
    pending_settlement = max(
        0, _local_int((profile or {}).get("pending_settlement_count"))
    )
    settlement_blocked = pending_settlement >= FROID_MAX_PENDING_SETTLEMENTS
    if settlement_blocked:
        # Bloqueia o INICIO de novas sessoes; nunca a gravacao de uma ja feita.
        # E alcanca so o lado clinico: sessao e credito nao existem no NR-1, e
        # fechar a conformidade por saldo de consultorio deixaria a empresa sem
        # o inventario que a fiscalizacao cobra dela.
        clinico_pronto = False
    trial = _trial_state(profile)
    if trial["trial_exhausted"]:
        # Mesmo efeito: o painel devolve a pessoa para a selecao de pacotes.
        clinico_pronto = False
    # Fase 7.4: conta na carteira unica V2 nao tem saldo no JSON (a conta nova
    # nasce com 0 aqui e 10 creditos de teste la). Saldo, trial e pendencia sao
    # decididos pela carteira V2 e pelo portao V2 no INICIO de sessao, com a
    # mensagem certa; aplicar a regra V1 aqui mandaria quem tem credito para a
    # tela "seus creditos acabaram". So consulta o banco quando a regra V1
    # barraria, para nao pesar no login de ninguem.
    conta_v2 = False
    if tem_produto_clinico and not clinico_pronto and has_profile:
        conta_v2 = _conta_no_psique_v2(owner_email, profile)
        if conta_v2:
            # Plano e pagamento sao campos do V1: a compra V2 nao os atualiza.
            clinico_pronto = lgpd_acknowledged and bool(professional_cpf) and access_allowed
    access_ready = nr1_pronto or clinico_pronto
    return {
        "has_profile": has_profile,
        # O tipo ja escolhido viaja com o estado de acesso para que a tela de
        # escolha saiba, ANTES do formulario, que a travessia clinico<->empresa
        # sera recusada. Sem isto a pessoa preenche o cadastro guiado inteiro e
        # so leva o "nao" no fim, com o trabalho ja feito. Vazio quando ainda
        # nao ha perfil.
        "account_type": account_type if has_profile else "",
        # Os dois cadastros que a conta carrega, primario primeiro. A tela de
        # escolha le isto para saber se a outra porta e "acrescentar" ou "voce
        # ja tem": antes ela conhecia so o primario e apresentava o outro
        # produto como indisponivel para sempre.
        "account_types": tipos_de_cadastro if has_profile else [],
        # Prontidao por produto. `onboarding_required` continua significando
        # "nao esta pronto para NADA", que e o que o roteador precisa; quem
        # precisa saber QUAL dos dois abriu le daqui.
        "products": {
            "clinical": {"available": tem_produto_clinico, "ready": clinico_pronto},
            "nr1": {"available": tem_produto_nr1, "ready": nr1_pronto},
        },
        "lgpd_acknowledged": lgpd_acknowledged,
        "selected_plan": selected_plan,
        "payment_status": payment_status or ("pending_checkout" if selected_plan else "not_started"),
        "onboarding_required": not access_ready,
        # Conta na carteira unica V2: o saldo daqui (JSON) nao e a autoridade.
        "psique_v2": conta_v2,
        "total_sessions": total_sessions,
        "used_sessions": used_sessions,
        "remaining_sessions": remaining_sessions,
        "pending_settlement_count": pending_settlement,
        "pending_settlement_limit": FROID_MAX_PENDING_SETTLEMENTS,
        "settlement_pending": pending_settlement > 0,
        "settlement_blocked": settlement_blocked,
        "settlement_warning": (
            (
                f"Limite de {FROID_MAX_PENDING_SETTLEMENTS} sessões em aberto atingido. "
                "Renove o plano para liberar novas sessões; as pendentes serão "
                "creditadas automaticamente ao FROID na renovação."
            )
            if settlement_blocked
            else (
                f"{pending_settlement} de {FROID_MAX_PENDING_SETTLEMENTS} sessão(ões) "
                "realizada(s) sem crédito disponível aguardam acerto."
            )
            if pending_settlement
            else ""
        ),
        **trial,
        "trial_contact_email": FROID_TRIAL_CONTACT_EMAIL,
        "trial_notice": (
            (
                f"As {trial['trial_sessions']} sessões de cortesia foram "
                "utilizadas. Escolha um pacote para continuar."
            )
            if trial["trial_exhausted"]
            else (
                f"{trial['trial_remaining']} de {trial['trial_sessions']} "
                "sessões de cortesia disponíveis."
            )
            if trial["on_trial"]
            else ""
        ),
        "admin": _is_admin_email(owner_email),
        # A empresa NR-1 nao tem CPF a informar: a chave dela e o CNPJ, e
        # pedi-lo seria coletar dado pessoal sem finalidade.
        "cpf_required": tem_produto_clinico and not bool(professional_cpf),
        "company_document_required": tem_produto_nr1
        and len(organization_document) != 14,
        # Os nomes mudaram junto com a regra. `manual_approval_ready` passaria
        # a afirmar que uma aprovacao manual esta pronta num sistema onde ela
        # nao existe mais, e rotulo que descreve outra coisa e pior que rotulo
        # nenhum: quem le confia nele.
        #
        # `access_blocked` responde a unica pergunta que sobrou — esta conta foi
        # cortada? — e `access_block_status` diz por qual decisao.
        "access_blocked": not access_allowed,
        "access_block_status": "" if access_allowed else approval_status,
    }


def _contas_bloqueadas() -> list[str]:
    """As contas cortadas por decisao administrativa, como `email:motivo`.

    Le o campo gravado em vez de chamar _professional_access_status por perfil:
    aquela funcao registra aviso para valor desconhecido, e /api/ready pode ser
    sondado em laco — um alerta legitimo repetido a cada segundo deixa de ser
    alerta.
    """
    bloqueadas = []
    for email, profile in PROFESSIONAL_PROFILES.items():
        if not isinstance(profile, dict):
            continue
        gravado = str(profile.get("access_approval_status") or "").strip().lower()
        if gravado in {"suspended", "rejected"}:
            bloqueadas.append(f"{email}:{gravado}")
    return sorted(bloqueadas)


def _report_access_gate_state() -> None:
    """Diz, no arranque, o que a mudanca do portao fez com a base que existia.

    A liberacao previa acabou em 09/09/2026, e contas gravadas com "pending"
    passaram a entrar sem que nenhum dado fosse reescrito. Transicao que nao
    aparece em lugar nenhum e indistinguivel de transicao que nao aconteceu:
    esta linha e o unico registro de que ela ocorreu, e de sobre quem.

    A segunda metade importa mais que a primeira. "Ninguem mais espera" e lido
    com facilidade como "ninguem mais esta bloqueado", e as contas suspensas
    continuam fora — se elas nao forem ditas em voz alta aqui, a unica forma de
    descobrir uma seria o cliente ligar reclamando.
    """
    esperando = sorted(
        email
        for email, profile in PROFESSIONAL_PROFILES.items()
        if isinstance(profile, dict)
        and str(profile.get("access_approval_status") or "").strip().lower() == "pending"
    )
    bloqueadas = _contas_bloqueadas()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.access_gate",
                "gate": "suspension_only",
                "profiles": len(PROFESSIONAL_PROFILES),
                # Quem estava na fila de espera e entrou por esta mudanca.
                "released_from_pending": len(esperando),
                "released_accounts": esperando[:100],
                # Quem continua fora, e por que. Nao e efeito colateral: e
                # decisao administrativa que segue valendo.
                "blocked": len(bloqueadas),
                "blocked_accounts": bloqueadas[:100],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


_report_access_gate_state()


def _settle_pending_sessions(profile: dict, already_deducted: bool) -> int:
    """Credita ao FROID as sessões em aberto assim que o plano é renovado.

    ``already_deducted`` distingue os dois caminhos de compra:

    * Troca de plano recalcula ``remaining = total - used``. Como
      ``_register_pending_settlement`` já incrementou ``used_sessions`` quando
      entregou a sessão sem crédito, essa conta **já** desconta as pendentes —
      descontar de novo cobraria a mesma sessão duas vezes. Aqui só limpamos.
    * Compra avulsa soma ``remaining += total``, partindo de zero, e portanto
      não desconta nada; nesse caso a quitação sai dos créditos novos.

    Devolve quantas sessões foram quitadas.
    """
    pending = profile.get("pending_settlement_session_ids")
    pending = pending if isinstance(pending, list) else []
    if not pending:
        profile["pending_settlement_count"] = 0
        return 0
    settled = len(pending)
    if not already_deducted:
        remaining = max(0, _local_int(profile.get("remaining_sessions")))
        settled = min(settled, remaining)
        if settled <= 0:
            profile["pending_settlement_count"] = len(pending)
            return 0
        profile["remaining_sessions"] = remaining - settled
    profile["pending_settlement_session_ids"] = pending[settled:]
    profile["pending_settlement_count"] = len(pending) - settled
    history = profile.get("settlement_history")
    history = history if isinstance(history, list) else []
    history.append(
        {
            "settled_sessions": settled,
            "settled_session_ids": pending[:settled],
            "charged_against_new_credits": not already_deducted,
            "settled_at": _utc_now_iso(),
        }
    )
    profile["settlement_history"] = history[-200:]
    return settled


def _register_pending_settlement(email: str, session_id: str, profile: dict) -> dict:
    """Contabiliza uma sessao entregue sem credito, para acerto posterior.

    Nunca levanta erro: o relatorio clinico e o atendimento tem precedencia
    sobre a cobranca. A divida fica explicita no status de acesso.
    """
    pending = profile.get("pending_settlement_session_ids")
    pending = pending if isinstance(pending, list) else []
    if session_id not in {str(item) for item in pending}:
        pending = [*pending, session_id]
    consumed = profile.get("consumed_session_ids")
    consumed = consumed if isinstance(consumed, list) else []
    if session_id not in {str(item) for item in consumed}:
        consumed = [*consumed, session_id]
    profile["pending_settlement_session_ids"] = pending[-500:]
    profile["pending_settlement_count"] = len(pending)
    profile["consumed_session_ids"] = consumed[-500:]
    profile["used_sessions"] = max(0, _local_int(profile.get("used_sessions"))) + 1
    profile["remaining_sessions"] = 0
    profile["last_session_consumed_at"] = _utc_now_iso()
    PROFESSIONAL_PROFILES[email] = profile
    _save_identity_state()
    LOGGER.warning(
        "Sessão %s entregue sem crédito disponível para %s; pendente de acerto.",
        session_id,
        email,
    )
    return _professional_access_status(email)


def _consume_professional_session_credit(owner_email: str, session_id: str) -> dict:
    email = _normalize_email(owner_email)
    if not email or not session_id:
        return {}
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        return {}
    consumed = profile.get("consumed_session_ids")
    if not isinstance(consumed, list):
        consumed = []
    if session_id in {str(item) for item in consumed}:
        return _professional_access_status(email)

    if max(0, _local_int(profile.get("remaining_sessions"))) <= 0:
        # Esgotamento nao pode custar o registro clinico nem interromper o
        # atendimento: a sessao e contabilizada como pendente de acerto e o
        # aviso acompanha cada acesso ate o administrador resolver.
        return _register_pending_settlement(email, session_id, profile)

    total_sessions = max(0, _local_int(profile.get("total_sessions")))
    used_sessions = max(0, _local_int(profile.get("used_sessions"))) + 1
    profile["used_sessions"] = used_sessions
    profile["remaining_sessions"] = max(0, total_sessions - used_sessions)
    profile["last_session_consumed_at"] = _utc_now_iso()
    profile["consumed_session_ids"] = [*consumed, session_id][-500:]
    PROFESSIONAL_PROFILES[email] = profile
    _save_identity_state()
    return _professional_access_status(email)


def _apply_shared_wallet_compatibility(
    owner_email: str, session_id: str, wallet_result: dict
) -> dict:
    email = _normalize_email(owner_email)
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        return {
            "remaining_sessions": max(0, _local_int(wallet_result.get("balance"))),
            "shared_wallet": wallet_result,
        }
    consumed = profile.get("consumed_session_ids")
    consumed = consumed if isinstance(consumed, list) else []
    if session_id not in {str(item) for item in consumed}:
        consumed = [*consumed, session_id][-500:]
    balance = max(0, _local_int(wallet_result.get("balance")))
    total = max(0, _local_int(profile.get("total_sessions")))
    profile["remaining_sessions"] = balance
    profile["used_sessions"] = max(0, total - balance)
    profile["consumed_session_ids"] = consumed
    profile["last_session_consumed_at"] = _utc_now_iso()
    PROFESSIONAL_PROFILES[email] = profile
    _save_identity_state()
    return {
        **_professional_access_status(email),
        "shared_wallet": wallet_result,
    }


_ORGS_PSIQUE_V2: set = set()


def _organization_uses_psique_v2(organization_id: str) -> bool:
    """A carteira desta organizacao ja e a unica do V2 (Fase 7)?

    So entao o atendimento desconta do saldo da organizacao pela maquina V2.
    A leitura usa a conexao administrativa do TENANT_STORE; qualquer falha
    degrada para o caminho V1 — a pergunta de roteamento nunca derruba o save.
    """
    if not organization_id:
        return False
    if organization_id in _ORGS_PSIQUE_V2:
        return True
    try:
        if TENANT_STORE.organization_credit_model(organization_id) == "psique_v2":
            # So o sim e guardado: a carteira vira V2 e nunca volta a V1.
            _ORGS_PSIQUE_V2.add(organization_id)
            return True
        return False
    except Exception:
        LOGGER.exception(
            "Nao foi possivel ler o modelo de credito de %s; mantendo o caminho V1.",
            organization_id,
        )
        return False


def _consume_session_credit_v2(
    context: AccessContext, owner_email: str, session_id: str
) -> dict:
    """Desconta a sessao da carteira unica V2 (Fase 7.2), com a politica A.

    Nunca bloqueia o registro clinico: sem saldo a sessao vira pendencia no
    proprio ledger V2 e o status carrega a divida; a idempotencia e por
    session_id. Falha de infraestrutura levanta 503 — o relatorio ja esta
    salvo e e preservado pelo chamador, e uma nova tentativa nao cobra duas
    vezes. O caminho nao depende do Stripe (servico dedicado so com o DSN de
    runtime), para que uma indisponibilidade de pagamento jamais afete o
    atendimento.
    """
    try:
        result = _psique_session_charger().charge_session(context, session_id)
    except Exception as exc:
        # Revisao 06/10/2026: era 503 so para CreditError (o resto virava 500) e a
        # nova tentativa do cliente nao cobrava nunca (so relatorio NOVO cobra).
        # Agora o atendimento recebe sucesso (politica A) e o relatorio fica
        # marcado credit_charge="falhou"; a proxima gravacao dele tenta de novo.
        LOGGER.exception(
            "Cobranca V2 da sessao %s falhou (%s); relatorio preservado, nova tentativa na proxima gravacao.",
            session_id,
            getattr(exc, "code", type(exc).__name__),
        )
        return {
            **_professional_access_status(owner_email),
            "credit_model": "psique_v2",
            "credit_charge": "falhou",
        }
    available = max(0, _local_int(result.get("available_balance")))
    pending_total = max(0, _local_int(result.get("pending_total")))
    return {
        "credit_model": "psique_v2",
        "credit_charge": "ok",
        "shared_credit_mode": "psique_v2",
        "remaining_sessions": available,
        "settlement_pending": bool(result.get("pending")),
        "pending_settlement_count": pending_total,
        "psique_v2": {
            "charged": bool(result.get("charged")),
            "pending": bool(result.get("pending")),
            "settled_pending": max(0, _local_int(result.get("settled_pending"))),
            "balance": max(0, _local_int(result.get("balance"))),
            "available_balance": available,
            "pending_total": pending_total,
        },
    }


def _consume_session_credit(
    context: Optional[AccessContext], owner_email: str, session_id: str
) -> dict:
    organization_id = context.organization_id if context else ""
    # Fase 7: organizacao ja na carteira unica V2 desconta a sessao do saldo da
    # organizacao (maquina V2); as demais seguem no consumo por-profissional V1,
    # ate a 7.3 migra-las. Caminho duplo temporario e explicito.
    if (
        context is not None
        and FROID_PSIQUE_V2_BILLING_ENABLED
        and TENANT_STORE.enabled
        and _organization_uses_psique_v2(organization_id)
    ):
        return _consume_session_credit_v2(context, owner_email, session_id)
    mode = _shared_credit_mode_for(organization_id)
    if mode != "enforce":
        status = _consume_professional_session_credit(owner_email, session_id)
        status["shared_credit_mode"] = mode
        if mode == "observe" and context:
            try:
                wallet = TENANT_STORE.wallet_status(
                    organization_id=context.organization_id,
                    membership_id=context.membership_id,
                )
                status["shared_wallet_observation"] = {
                    "balance": wallet["balance"],
                    "authority": wallet["authority"],
                    "matches_legacy": wallet["balance"]
                    == max(0, _local_int(status.get("remaining_sessions"))),
                }
            except Exception:
                LOGGER.exception("Unable to observe shared wallet reconciliation")
        return status
    if context is None:
        raise HTTPException(status_code=403, detail="contexto organizacional ausente")
    try:
        result = TENANT_STORE.apply_credit_event(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
            delta=-1,
            event_type="consumption",
            idempotency_key=f"session:{session_id}",
            session_id=session_id,
            metadata={"source": "session_report"},
        )
    except Exception as exc:
        message = str(exc).lower()
        if "insufficient" in message:
            # Pool da organizacao zerado: entrega a sessao, registra a pendencia
            # e avisa. O saldo compartilhado permanece em zero (nunca negativo),
            # preservando a invariante provada da carteira.
            profile = PROFESSIONAL_PROFILES.get(_normalize_email(owner_email))
            status = (
                _register_pending_settlement(
                    _normalize_email(owner_email), session_id, profile
                )
                if isinstance(profile, dict)
                else {"settlement_pending": True, "pending_settlement_count": 1}
            )
            status["shared_credit_mode"] = "enforce"
            status["organization_pool_exhausted"] = True
            return status
        if "not active" in message:
            raise HTTPException(status_code=409, detail="carteira compartilhada ainda não ativada")
        LOGGER.exception("Shared wallet consumption failed")
        raise HTTPException(status_code=503, detail="falha ao consumir crédito organizacional")
    status = _apply_shared_wallet_compatibility(owner_email, session_id, result)
    status["shared_credit_mode"] = "enforce"
    if int(result.get("balance") or 0) == 0:
        try:
            asyncio.get_running_loop().create_task(
                _run_automatic_recharge(context.organization_id)
            )
            status["automatic_recharge"] = "scheduled"
        except RuntimeError:
            LOGGER.exception("Unable to schedule automatic recharge")
    return status


def _report_owner_email(report: dict) -> str:
    direct = _normalize_email(
        report.get("professionalEmail")
        or report.get("professional_email")
        or ((report.get("professional") or {}) if isinstance(report.get("professional"), dict) else {}).get("email")
        or ""
    )
    if direct:
        return direct
    return _normalize_email(FROID_LEGACY_REPORT_OWNER)


def _report_organization_id(report: dict) -> str:
    direct = str(
        report.get("organizationId") or report.get("organization_id") or ""
    ).strip()
    if direct:
        return direct
    return str(stable_uuid("organization", _report_owner_email(report)))


def _can_access_report(report: dict, owner_email: str) -> bool:
    return _report_owner_email(report) == _normalize_email(owner_email)


def _report_within_context(
    report: dict, owner_email: str, context: Optional[AccessContext]
) -> bool:
    """Este relatorio esta ao alcance de quem esta pedindo?

    UMA pergunta, UMA resposta, UM lugar. A regra ja esteve escrita quatro
    vezes neste arquivo — na listagem e, a mao, em tres rotas de relatorio
    unico — e as copias divergiram: a listagem passou a respeitar autoria e as
    copias continuaram recusando o proprio autor, entao o paciente aparecia no
    painel e a sessao dele devolvia 403. O sintoma na tela era pior que o erro:
    "o relatorio da sessao ainda nao foi gerado neste navegador", uma frase
    falsa sobre um relatorio que existe, foi gerado e estava sendo recusado.

    A autoria vence a organizacao corrente pelo mesmo motivo da listagem: o
    prontuario e de quem o escreveu, e trocar de organizacao nao transfere a
    autoria de nada. Nao afrouxa isolamento — _can_access_report compara o
    e-mail do autor com o de quem pede, entao ninguem alcanca relatorio alheio
    por aqui; e onde ha politica de tenant, decide() continua decidindo depois.
    """
    if context is None:
        return True
    if _report_organization_id(report) == context.organization_id:
        return True
    return _can_access_report(report, owner_email)


def _find_invite_by_session(
    session_id: str, convites: Optional[Dict[str, dict]] = None
) -> Optional[dict]:
    if not session_id:
        return None
    if convites is not None:
        return convites.get(str(session_id))
    for invite in SESSION_INVITES.values():
        if str(invite.get("session_id") or "") == str(session_id):
            return invite
    return None


def _invite_patient_key(invite: dict) -> str:
    patient_id = str(invite.get("patient_id") or "").strip()
    if patient_id:
        return f"id:{patient_id}"
    email = _normalize_email(invite.get("patient_email") or "")
    if email:
        return f"email:{email}"
    phone = _digits_only(invite.get("patient_phone") or "")
    if phone:
        return f"phone:{phone}"
    return f"name:{str(invite.get('patient_name') or 'paciente').strip().lower()}"


def _invite_patient_identity(invite: dict) -> dict:
    patient_id = str(invite.get("patient_id") or "").strip()
    patient = PATIENTS.get(patient_id) if patient_id else {}
    patient = patient if isinstance(patient, dict) else {}
    return {
        "id": patient_id,
        "name": patient.get("name") or invite.get("patient_name") or "Paciente sem nome",
        "email": patient.get("email") or invite.get("patient_email") or "",
        "phone": patient.get("phone") or invite.get("patient_phone") or "",
        "document": patient.get("document") or "",
    }


def _receivable_item(invite: dict) -> dict:
    payment = invite.get("payment") if isinstance(invite.get("payment"), dict) else {}
    due_cents = _receivable_due_cents(invite)
    received_cents = min(_receivable_received_cents(invite), due_cents)
    return {
        "invite_id": invite.get("id") or "",
        "session_id": invite.get("session_id") or "",
        "created_at": invite.get("created_at") or "",
        "accepted_at": invite.get("accepted_at") or "",
        "session_count": max(1, _local_int(payment.get("package_sessions") or 1)),
        "payment_mode": payment.get("mode") or "",
        "payment_status": payment.get("payment_status") or "",
        "session_value_cents": _local_int(payment.get("session_value_cents") or 0),
        "session_value_brl": payment.get("session_value_brl") or _format_brl(_local_int(payment.get("session_value_cents") or 0)),
        "due_cents": due_cents,
        "received_cents": received_cents,
        "pending_cents": max(0, due_cents - received_cents),
        "due_brl": _format_brl(due_cents),
        "received_brl": _format_brl(received_cents),
        "pending_brl": _format_brl(max(0, due_cents - received_cents)),
        "received_at": payment.get("received_at") or "",
    }


def _receivable_due_cents(invite: dict) -> int:
    payment = invite.get("payment") if isinstance(invite.get("payment"), dict) else {}
    return max(
        0,
        _local_int(payment.get("package_total_cents") or payment.get("session_value_cents") or 0),
    )


def _receivable_received_cents(invite: dict) -> int:
    payment = invite.get("payment") if isinstance(invite.get("payment"), dict) else {}
    explicit = payment.get("received_cents")
    if explicit is not None:
        return max(0, _local_int(explicit))
    status = str(payment.get("payment_status") or "").lower()
    if status in {"paid", "received", "recebido", "completed"}:
        return _receivable_due_cents(invite)
    return 0


def _receivable_status(due_cents: int, received_cents: int) -> str:
    if due_cents <= 0:
        return "sem_valor"
    if received_cents >= due_cents:
        return "recebido"
    if received_cents > 0:
        return "parcial"
    return "pendente"


def _invite_organization_id(invite: dict) -> str:
    explicit = str((invite or {}).get("organization_id") or "").strip()
    if explicit:
        return explicit
    owner_email = _normalize_email((invite or {}).get("professional_email") or "")
    return str(stable_uuid("organization", owner_email)) if owner_email else ""


def _can_access_invite_finance(
    invite: dict, owner_email: str, organization_id: str = ""
) -> bool:
    invite_owner = _normalize_email(invite.get("professional_email") or "")
    owner_matches = (
        invite_owner == _normalize_email(owner_email)
        if invite_owner
        else _normalize_email(owner_email) == _normalize_email(FROID_LEGACY_REPORT_OWNER)
    )
    return owner_matches and (
        not organization_id
        or _invite_organization_id(invite) == str(organization_id)
    )


def _patient_payload_from_invite(invite: Optional[dict]) -> dict:
    if not invite:
        return {}
    patient_id = str(invite.get("patient_id") or "")
    registered = (PATIENTS.get(patient_id) if patient_id else {}) or {}
    return {
        "id": patient_id or registered.get("id") or "",
        "name": registered.get("name") or invite.get("patient_name") or "",
        "email": registered.get("email") or invite.get("patient_email") or "",
        "phone": registered.get("phone") or invite.get("patient_phone") or "",
        "document": registered.get("document") or "",
    }


def _enrich_report_patient(report: dict, convites: Optional[Dict[str, dict]] = None) -> dict:
    """`convites` e o indice de `_convites_por_sessao()`, para listagens: sem
    ele, cada relatorio varre todos os convites."""
    if not isinstance(report, dict):
        return report
    session_id = str(report.get("sessionId") or report.get("session_id") or "")
    existing = report.get("patient") if isinstance(report.get("patient"), dict) else {}
    invite_patient = _patient_payload_from_invite(_find_invite_by_session(session_id, convites))
    patient = {
        **invite_patient,
        **existing,
    }
    patient_id = patient.get("id") or report.get("patientId") or ""
    patient_name = patient.get("name") or report.get("patientName") or ""
    patient_document = patient.get("document") or report.get("patientDocument") or ""
    if patient_id or patient_name or patient_document:
        patient.update(
            {
                "id": patient_id,
                "name": patient_name,
                "document": patient_document,
            }
        )
        report["patient"] = patient
        report["patientId"] = patient_id
        report["patientName"] = patient_name
        report["patientDocument"] = patient_document
    return report


def _patient_public_identity(patient: dict) -> dict:
    if not isinstance(patient, dict):
        return {}
    return {
        "id": str(patient.get("id") or ""),
        "name": str(patient.get("name") or ""),
        "email": _normalize_email(patient.get("email") or ""),
        "phone": _digits_only(patient.get("phone") or ""),
        "document": _digits_only(patient.get("document") or ""),
        "birth_date": str(patient.get("birth_date") or ""),
        "created_at": str(patient.get("created_at") or ""),
        "updated_at": str(patient.get("updated_at") or ""),
    }


def _patient_identity_matches(candidate: dict, email: str, document: str, phone: str) -> bool:
    if not isinstance(candidate, dict):
        return False
    candidate_email = _normalize_email(candidate.get("email") or "")
    candidate_document = _digits_only(candidate.get("document") or "")
    candidate_phone = _digits_only(candidate.get("phone") or "")
    email_match = bool(email and candidate_email and candidate_email == email)
    document_match = bool(document and candidate_document and candidate_document == document)
    phone_match = bool(phone and candidate_phone and candidate_phone == phone)
    return email_match and (document_match or phone_match)


def _patient_identity_from_report(report: dict) -> dict:
    enriched = _enrich_report_patient(dict(report or {}))
    patient = enriched.get("patient") if isinstance(enriched.get("patient"), dict) else {}
    return _patient_public_identity(
        {
            **patient,
            "id": patient.get("id") or enriched.get("patientId") or "",
            "name": patient.get("name") or enriched.get("patientName") or "",
            "document": patient.get("document") or enriched.get("patientDocument") or "",
        }
    )


def _patient_record_for_report(report: dict) -> Optional[dict]:
    """Cadastro do paciente a que um relatório pertence, se houver.

    Um relatório pode existir sem cadastro correspondente — sessão avulsa, ou
    paciente que nunca aceitou o convite. Quem chama precisa tratar o None: a
    ausência de cadastro não é erro, é um estado normal do produto.
    """
    enriched = _enrich_report_patient(dict(report or {}))
    patient = enriched.get("patient") if isinstance(enriched.get("patient"), dict) else {}

    patient_id = str(patient.get("id") or enriched.get("patientId") or "").strip()
    if patient_id and isinstance(PATIENTS.get(patient_id), dict):
        return PATIENTS[patient_id]

    document = _digits_only(patient.get("document") or enriched.get("patientDocument") or "")
    if document:
        found = _find_registered_patient_by_document(document)
        if found:
            return found

    contact_key = _patient_contact_key(
        _normalize_email(patient.get("email") or ""),
        _digits_only(patient.get("phone") or ""),
    )
    if contact_key:
        mapped = PATIENTS_BY_CONTACT.get(contact_key)
        if mapped and isinstance(PATIENTS.get(mapped), dict):
            return PATIENTS[mapped]
    return None


def _professional_linked_to_patient(owner_email: str, patient_id: str) -> bool:
    """Este profissional atendeu este paciente?

    Sem esta checagem qualquer profissional autenticado leria e alteraria o
    acesso de qualquer paciente da base, bastando o id. Vale convite emitido por
    ele, ou relatório que ele possa acessar.
    """
    if not owner_email or not patient_id:
        return False
    for invite in SESSION_INVITES.values():
        if (
            _normalize_email(invite.get("professional_email") or "") == owner_email
            and str(invite.get("patient_id") or "") == patient_id
        ):
            return True
    for report in _load_session_reports().values():
        if not isinstance(report, dict):
            continue
        if not _can_access_report(report, owner_email):
            continue
        if (_patient_record_for_report(report) or {}).get("id") == patient_id:
            return True
    return False


def _find_registered_patient_by_document(document: str) -> Optional[dict]:
    normalized_document = _digits_only(document)
    if not normalized_document:
        return None
    patient_id = PATIENTS_BY_CONTACT.get(f"document:{normalized_document}")
    if patient_id and isinstance(PATIENTS.get(patient_id), dict):
        return PATIENTS[patient_id]
    for patient in PATIENTS.values():
        if _digits_only(patient.get("document") or "") == normalized_document:
            return patient
    return None


def _find_registered_patient_by_email(email: str) -> Optional[dict]:
    normalized_email = _normalize_email(email)
    if not normalized_email:
        return None
    matches = {
        str(patient.get("id") or patient_id): patient
        for patient_id, patient in PATIENTS.items()
        if isinstance(patient, dict)
        and _normalize_email(patient.get("email") or "") == normalized_email
    }
    if len(matches) != 1:
        return None
    return next(iter(matches.values()))


def _patient_session_matches_report(report: dict, patient_session: dict) -> bool:
    patient = _patient_identity_from_report(report)
    session_patient_id = str(patient_session.get("id") or "")
    if session_patient_id and patient.get("id") and session_patient_id == str(patient.get("id")):
        return True
    return _patient_identity_matches(
        patient,
        _normalize_email(patient_session.get("email") or ""),
        _digits_only(patient_session.get("document") or ""),
        _digits_only(patient_session.get("phone") or ""),
    )


# Blocos de conteúdo que o profissional pode marcar ou desmarcar no documento do
# paciente. A chave é a mesma do relatório, então a seleção age no lugar onde o
# dado realmente está — não há uma segunda lista para sair de sincronia.
#
# O que NÃO está aqui é deliberado: id, sessionId, createdAt, durationSeconds,
# patient, professional, professionalEmail e transcriptRetention identificam o
# documento e a quem ele pertence. Sem eles o paciente teria um relatório que não
# diz de quem é, de quando é, nem quem o assina — e a retenção de transcrição é
# informação que a LGPD manda estar disponível ao titular.
# A ORDEM AQUI É A ORDEM DAS SEÇÕES NO DOCUMENTO, e o rótulo é o que o
# profissional lê no checklist. Espelhada em PATIENT_ITEM_KEYS, no gerador do
# painel — se as duas divergirem, o profissional marca numa ordem e o documento
# sai em outra.
#
# Os rótulos descrevem o que o PACIENTE vai ver, e não o nome técnico do campo:
# quem marca precisa saber o que está entregando.
PATIENT_REPORT_ITEMS: tuple[tuple[str, str], ...] = (
    ("baseline", "A referência do dia (calibração de 60 s)"),
    ("sessionAverage", "A sessão no conjunto (índices médios)"),
    ("sessionSummary", "Resumo da sessão"),
    ("conversationSummaries", "Percurso da sessão, trecho a trecho"),
    ("tenMinuteCuts", "Medidas trecho a trecho"),
    ("dissonances", "Sinais registrados"),
    # "metricsAnalysis" (Medidas detalhadas) saiu do catálogo em 04/09/2026.
    # Vinte e uma linhas de MFCC, ZCR, jitter e shimmer que não dizem nada a
    # quem não é do ofício — e numa sessão sem apuração acústica saíam todas em
    # 0,00, derrubando junto a credibilidade das leituras que estavam certas.
    # Continua inteira no relatório do profissional.
    ("clinicalNotes", "Observações registradas durante a sessão"),
    ("professionalNotes", "Anotações do seu profissional (o texto que você redigiu)"),
)

# O QUE NÃO ESTÁ NO CATÁLOGO, e por quê.
#
# Uma única seção fica fora e é sempre entregue: "O que este documento não é" —
# não é diagnóstico, não é avaliação sobre quem a pessoa é, não substitui o
# profissional. O produto inteiro se define por essa fronteira, e o risco que ela
# cobre não é o profissional decidir retirá-la: é retirá-la por descuido, num dia
# corrido. Torná-la opcional abriria caminho para o sistema produzir exatamente o
# documento que ele nega ser.
#
# "Como ler este documento" também fica fora, mas é CONDICIONAL: só entra quando
# o documento leva alguma medida, porque é dela que a seção fala. Num documento
# só de texto ela explicaria números que não estão lá.
#
# "Anotações do seu profissional" ESTAVA fora e voltou para o catálogo. Ser a
# palavra do profissional justifica a seção existir, não ser obrigatória — e sem
# texto redigido ela imprimia uma caixa dizendo que não havia nada, o que é pior
# do que não imprimir. Mandar só as medidas, sem recado, é decisão clínica.

PATIENT_REPORT_ITEM_KEYS: tuple[str, ...] = tuple(key for key, _ in PATIENT_REPORT_ITEMS)

# Chaves que entram sempre, independentemente do checklist.
PATIENT_REPORT_ALWAYS: tuple[str, ...] = (
    "id",
    "sessionId",
    "createdAt",
    "durationSeconds",
    "patient",
    "professional",
    "professionalEmail",
    "transcriptRetention",
    "metricsAnalysisError",
)


def _normalize_patient_report_items(value) -> list[str]:
    """Filtra a seleção contra a lista conhecida, preservando a ordem canônica.

    Vem do cliente, então nada aqui confia na entrada: chave desconhecida é
    descartada em silêncio em vez de virar campo extra no documento.
    """
    if not isinstance(value, (list, tuple, set)):
        return []
    chosen = {str(item) for item in value}
    return [key for key in PATIENT_REPORT_ITEM_KEYS if key in chosen]


def _patient_results_enabled(patient: dict | None) -> bool:
    """O paciente pode ver sessões e relatórios na área dele?

    Decisão do profissional, tomada no convite e alterável depois. A ausência do
    campo significa cadastro anterior a este controle: mantém o acesso que já
    tinha, porque tirar acesso em silêncio de quem já via seria pior do que o
    contrário. O padrão para convite NOVO é definido na criação, não aqui.
    """
    if not isinstance(patient, dict):
        return False
    value = patient.get("portal_results_enabled")
    if value is None:
        return True
    return bool(value)


def _report_patient_release(report: dict) -> dict:
    """Estado de liberação do relatório para o paciente.

    Relatório sem o campo é anterior a este controle e conta como liberado com
    todos os itens — mesma razão da função acima.
    """
    raw = report.get("patientRelease") if isinstance(report, dict) else None
    if not isinstance(raw, dict):
        return {
            "released": True,
            "items": list(PATIENT_REPORT_ITEM_KEYS),
            "releasedAt": "",
            "releasedBy": "",
            "notes": "",
            "legacy": True,
        }
    items = _normalize_patient_report_items(raw.get("items"))
    return {
        "released": bool(raw.get("released")),
        "items": items,
        "releasedAt": str(raw.get("releasedAt") or ""),
        "releasedBy": str(raw.get("releasedBy") or ""),
        "notes": str(raw.get("notes") or ""),
        "legacy": False,
    }


def _sanitize_report_for_patient(report: dict, items: list[str] | None = None) -> dict:
    enriched = _enrich_report_patient(dict(report or {}))
    selected = (
        list(PATIENT_REPORT_ITEM_KEYS)
        if items is None
        else _normalize_patient_report_items(items)
    )
    allowed_keys = list(PATIENT_REPORT_ALWAYS) + selected
    sanitized = {key: enriched.get(key) for key in allowed_keys if key in enriched}
    # O TEXTO DO PROFISSIONAL NAO SAI DAQUI.
    #
    # A copia acima levava `dissonances` INTEIRO, por referencia — e cada item
    # carrega `report`, montado por buildDissonanceReportText, que concatena o
    # rotulo tecnico ("Shutdown psiquico / dissociacao") e a linha literal
    # "Sugestao tecnica ao profissional: ...".
    #
    # A tela do portal e o PDF ja passavam pela traducao de
    # dissonance-patient-view. Faltava a rota: o botao "Baixar todos" serializa
    # a resposta crua, e mesmo sem ele o texto ja chegava ao navegador do
    # paciente no payload. Cortar na renderizacao nao resolve o que o servidor
    # entrega.
    #
    # Fica so o que a traducao precisa para funcionar: `title` e a chave, e sem
    # ela o sinal e OMITIDO no cliente.
    if isinstance(sanitized.get("dissonances"), list):
        sanitized["dissonances"] = [
            {
                "id": item.get("id"),
                "timestamp": item.get("timestamp"),
                "elapsedSeconds": item.get("elapsedSeconds"),
                "zone": item.get("zone"),
                "title": item.get("title"),
            }
            for item in sanitized["dissonances"]
            if isinstance(item, dict)
        ]
    if "dissonances" in selected and isinstance(enriched.get("facialEvents"), list):
        # Tradução canônica no servidor; jamais entregar AUs/texto profissional.
        from froid_facs import FACIAL_SCHEMA, PATIENT_FACIAL_TITLE, PATIENT_FACIAL_DESCRIPTION
        sanitized["facialEvents"] = [
            {"id": item.get("id"), "schema_version": FACIAL_SCHEMA,
             "started_at_ms": item.get("started_at_ms"),
             "patient_title": PATIENT_FACIAL_TITLE,
             "patient_description": PATIENT_FACIAL_DESCRIPTION}
            for item in enriched["facialEvents"]
            if isinstance(item, dict) and item.get("schema_version") == FACIAL_SCHEMA
            and item.get("confirmed") is True and item.get("source") == "real_facs"
        ]
    sanitized["patient"] = _patient_identity_from_report(enriched)
    sanitized["patientReportItems"] = selected
    return sanitized


def _reports_for_patient_session(patient_session: dict) -> list[dict]:
    """Relatórios que o PACIENTE pode ver.

    Dois portões, e os dois vivem aqui no servidor e não na tela: a permissão do
    paciente e a liberação daquela sessão específica. Item não selecionado não é
    escondido no cliente — ele não sai daqui.
    """
    patient_id = str(patient_session.get("id") or "") if isinstance(patient_session, dict) else ""
    patient = PATIENTS.get(patient_id) if patient_id else None
    if not _patient_results_enabled(patient):
        return []

    reports = []
    for report in _load_session_reports().values():
        if not isinstance(report, dict):
            continue
        if not _patient_session_matches_report(report, patient_session):
            continue
        release = _report_patient_release(report)
        if not release["released"]:
            continue
        sanitized = _sanitize_report_for_patient(report, release["items"])
        # Texto congelado na liberação. Vai como patientNotes e não como o campo
        # do profissional, para deixar explícito que é a versão liberada — e só
        # vai se o item correspondente estiver marcado, como qualquer outro.
        sanitized["patientNotes"] = (
            release["notes"] if "professionalNotes" in release["items"] else ""
        )
        reports.append(sanitized)

    reports.sort(
        key=lambda report: str(report.get("createdAt") or report.get("created_at") or ""),
        reverse=True,
    )
    return reports


def _reports_for_patient_privacy_export(patient_session: dict) -> list[dict]:
    """Relatórios do titular para a exportação LGPD — SEM os dois portões.

    Portabilidade é direito do titular sobre o dado dele, e não uma vista de
    produto que o profissional configura. A permissão de acesso aos resultados e
    a liberação por sessão governam o que aparece na ÁREA do paciente; nenhuma
    das duas pode reduzir o que ele leva embora quando exerce o direito.

    Sem esta função a exportação passaria por _reports_for_patient_session e um
    paciente com o acesso desligado exportaria zero sessões — o que seria um
    defeito de conformidade, não uma decisão de produto.
    """
    reports = [
        _sanitize_report_for_patient(report)
        for report in _load_session_reports().values()
        if isinstance(report, dict) and _patient_session_matches_report(report, patient_session)
    ]
    reports.sort(
        key=lambda report: str(report.get("createdAt") or report.get("created_at") or ""),
        reverse=True,
    )
    return reports


def _privacy_export_report(report: dict) -> dict:
    """Return immediate portable results without free clinical text or third-party data."""
    allowed_keys = (
        "id", "sessionId", "createdAt", "durationSeconds", "patient",
        "baseline", "sessionAverage", "metricsAnalysis", "metricsAnalysisError",
        "transcriptRetention",
    )
    return {key: report.get(key) for key in allowed_keys if key in report}


def _safe_float(value, default: float = 0.0) -> float:
    """LAPIDE. Sem chamadores desde 04/09/2026, e de proposito.

    Esta funcao converteu, por meses, ausencia de medida em `0.0` na gravacao do
    acervo anonimo. Num relatorio real de 04/09/2026 o paciente recebeu vinte e
    uma linhas em `0,00` — nenhuma delas uma medida de zero. As posicoes de
    escrita que a usavam passaram a `_medida` / `_delta` / `_primeiro_presente`,
    e `tests/test_ausencia_no_acervo.py` varre os quatro comandos para que ela
    nao volte.

    NAO REMOVA sem antes tratar duas coisas:

    1. `tests/test_data_subject_rights.py` recorta `_privacy_export_report` pela
       fronteira literal `"def _safe_float"`. Apagar esta definicao faz aquele
       recorte engolir o resto do arquivo, e um teste de SEGURANCA passa a
       afirmar outra coisa sem falhar.
    2. Ela fica aqui tambem como aviso: `float(x)` com valor de queda numerico e
       exatamente o defeito. Quem precisar de um conversor tolerante para
       CONTAGEM use `_safe_int`; para MEDIDA, `_medida`, que nao tem queda.
    """
    try:
        return float(value)
    except Exception:
        return default


def _medida(value) -> Optional[float]:
    """O que se grava quando pode nao ter havido medida.

    Devolve o numero quando ele existe, e `None` quando nao existe. Sem valor
    de queda, de proposito: `None` vira NULL no acervo, e NULL e a unica forma
    de "nao apurado" que sobrevive a uma consulta — `AVG()` o ignora em vez de
    puxar a media para baixo com zeros que ninguem mediu.

    Num relatorio real de 04/09/2026 vinte e uma linhas sairam em `0,00` porque
    `_safe_float` converteu os `None` que o motor devolveu com honestidade. A
    apresentacao ja foi corrigida pela procedencia; esta funcao e a causa raiz.

    ZERO MEDIDO CONTINUA ZERO. A distincao nao e "zero significa ausencia" —
    isso seria adivinhar, e trocar uma suposicao por outra. E o proprio `None`
    que chega do navegador, onde `averageNumeric` ja o produz quando nenhuma
    amostra foi finita.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        numero = float(value)
    except (TypeError, ValueError):
        return None
    return numero if math.isfinite(numero) else None


def _delta(atual, referencia) -> Optional[float]:
    """Diferenca que so existe se os dois lados existirem.

    Um delta sobre um operando ausente nao e zero: e incomputavel. Gravar zero
    aqui afirmaria "nao mudou nada" sobre uma sessao em que nao se mediu nada —
    a mesma mentira do `0,00`, agora com sinal.
    """
    a, b = _medida(atual), _medida(referencia)
    if a is None or b is None:
        return None
    return a - b


def _primeiro_presente(*valores) -> Optional[float]:
    """O primeiro valor MEDIDO da lista, nao o primeiro valor verdadeiro.

    `a or b or c` descarta um `a` medido igual a 0.0 e devolve `b` — o zero e
    falsy. Ja aconteceu nesta casa (`0.0 or -120.0` devolvendo o fundo de
    escala). Aqui a pergunta e "existe?", nao "e diferente de zero?".
    """
    for valor in valores:
        numero = _medida(valor)
        if numero is not None:
            return numero
    return None


def _zona(value) -> Optional[int]:
    """Zona de percepcao, ou NULL. Nunca zero.

    As zonas do FROID sao 1..12. `_safe_int` devolvia 0 para ausencia, e o
    `GROUP BY dominant_zone` do Data-FROID passava a ter um balde "0" — que le
    como uma zona a mais e e, na verdade, "nao apurada".
    """
    numero = _medida(value)
    if numero is None:
        return None
    inteiro = int(numero)
    return inteiro if 1 <= inteiro <= 12 else None


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _safe_str(value, max_chars: int = 4000) -> str:
    text = str(value or "").strip()
    return text[:max_chars]


def _safe_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "sim", "on", "paid", "pago"}:
        return True
    if text in {"0", "false", "no", "nao", "não", "off"}:
        return False
    return default


def _anonymous_session_hash(report: dict) -> str:
    if not FROID_DATAMART_PSEUDONYM_KEY:
        raise RuntimeError("FROID_DATAMART_PSEUDONYM_KEY is required")
    session_id = str(report.get("sessionId") or report.get("session_id") or "").strip()
    if not session_id:
        raise ValueError("Data-FROID requires a technical session identifier")
    raw = f"{session_id}:{report.get('createdAt') or ''}"
    return hmac.new(
        FROID_DATAMART_PSEUDONYM_KEY.encode("utf-8"),
        raw.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _anonymous_cut_hash(session_hash: str, cut_index: int, start_second: int, end_second: int) -> str:
    raw = f"{session_hash}:{cut_index}:{start_second}:{end_second}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


#: Rotulos que o PROPRIO sistema emite, aceitos inteiros.
#:
#: A lista de palavras de `_anonymous_category` existe para barrar texto livre
#: que carregue fala ou identificador. Ela barrava tambem vinte rotulos que o
#: navegador e este arquivo produzem — e de um jeito enviesado: `melhora`
#: passava e `piora` virava `nao_apurado`; `estavel` passava e `oscilante`
#: virava `nao_apurada`; `primeira_sessao` virava `seguimento`, uma afirmacao
#: falsa; todo corte automatico (`automatico_10min`) perdia o gatilho. O acervo
#: so guardava as noticias boas. Apurado em 02/10/2026.
#:
#: Tabela explicita, e nao mais palavras soltas na lista: liberar `sem` ou
#: `zona` como palavra autorizaria combinacoes que ninguem emite. O teste
#: `test_rotulos_do_sistema_no_acervo` confere cada rotulo contra a fonte.
ROTULOS_EMITIDOS_PELO_SISTEMA = frozenset(
    {
        # sessao (buildAnonymizedContext, LiveSession.tsx)
        "seguimento", "primeira_sessao",
        "inicio", "meio", "manutencao",
        "remote", "presential", "presential_mobile",
        "sem_historico", "melhora", "piora", "estabilidade",
        "nao_apurado", "nao_apurada", "estavel", "oscilante",
        "suficiente", "baixa_amostragem",
        # corte
        "final", "automatico_10min", "manual", "automatico",
        "mudanca_zona", "sem_mudanca_zona",
        "mudanca_tom", "sem_mudanca_tom",
        "mudanca_coerencia", "sem_mudanca_coerencia",
        "aumento", "reducao",
        # servidor (_infer_patient_response, categoria de intervencao)
        "melhora_regulacao", "aumento_ativacao",
        "sem_recorte_temporal", "sem_atribuicao_de_falante", "sem_fala_profissional",
    }
)


def _rotulo_da_zona(value) -> Optional[str]:
    """O nome da zona de percepcao, em forma de rotulo, ou NULL.

    `dominant_theme` recebia o nome da zona ("Tristeza vs. Paz Interior") e o
    passava pela lista de palavras de `_anonymous_category` — que nao conhece
    "vs", "paz" nem "interior". Toda linha do acervo gravava
    `nao_classificado`: uma coluna inteira sem leitor possivel. Apurado em
    05/10/2026. A fonte e a tabela do motor; o rotulo deriva dela, nao e copia.
    """
    zona = _zona(value)
    if zona is None:
        return None
    nome = unicodedata.normalize("NFKD", PERCEPTION_ZONES.get(zona, "")).encode("ascii", "ignore").decode("ascii")
    rotulo = re.sub(r"[^a-z0-9]+", "_", nome.lower()).strip("_")
    return rotulo or None


def _anonymous_category(value: Any, default: str = "nao_classificado") -> str:
    """Keep taxonomy labels while rejecting text that can carry literal speech or PII."""
    text = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if not text:
        return default
    if len(text) > 80 or len(text.split()) > 6:
        return default
    pii_patterns = (
        r"@", r"https?://", r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b",
        r"\b\+?\d[\d\s().-]{7,}\d\b", r"\b\d{2}/\d{2}/\d{4}\b",
    )
    if any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in pii_patterns):
        return default
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")
    safe_tokens = {
        "a", "ao", "da", "das", "de", "do", "dos", "e", "em", "na", "nas", "no", "nos",
        "unknown", "nao", "informada", "informado", "apurada", "apurado", "classificado",
        "automatico", "baseline", "cut", "fim", "sessao", "seguimento", "inicial", "remota", "presencial",
        "ansiedade", "depressao", "estresse", "trauma", "dissociacao", "mania", "ativacao", "regulacao",
        "emocional", "estabilidade", "instabilidade", "neutro", "positivo", "negativo", "triste", "alegre",
        "raiva", "medo", "culpa", "vergonha", "luto", "relacionamento", "familia", "trabalho", "sono",
        "saude", "dor", "conflito", "mudanca", "perda", "autocuidado", "acolhimento", "silencio",
        "terapeutico", "grounding", "psicoeducacao", "reestruturacao", "cognitiva", "validacao", "pergunta",
        "aberta", "orientacao", "pratica", "confrontacao", "encerramento", "sintese", "intervencao", "geral",
        "melhora", "aumento", "resposta", "coerente", "incoerente", "estavel", "crescente", "decrescente",
        "feminino", "masculino", "nao_binario", "binario", "online", "hibrida", "boa", "regular", "baixa",
    }
    if normalized in ROTULOS_EMITIDOS_PELO_SISTEMA:
        return normalized
    tokens = [token for token in normalized.split("_") if token and not token.isdigit()]
    if not tokens or any(token not in safe_tokens for token in tokens):
        return default
    return normalized[:80] or default


def _anonymous_age_bucket(value: Any) -> str:
    text = str(value or "").strip().lower().replace(" ", "")
    if re.fullmatch(r"\d{1,3}[-_]\d{1,3}", text):
        return text.replace("-", "_")
    return "unknown"


def _safe_technical_id(value: Any, default: str, max_chars: int = 120) -> str:
    text = str(value or "").strip()
    return text[:max_chars] if re.fullmatch(r"[A-Za-z0-9._:/+-]{1,120}", text) else default


def _anonymous_category_list(value: Any, limit: int = 20) -> list[str]:
    raw_items = value if isinstance(value, list) else []
    categories = []
    for item in raw_items[:limit]:
        category = _anonymous_category(item, "")
        if category and category not in categories:
            categories.append(category)
    return categories


def _ensure_duckdb_columns(conn, table: str, columns: Dict[str, str]) -> None:
    """Acrescenta as colunas que faltam. O esquema e lido UMA vez por tabela.

    Antes, cada coluna disparava o seu proprio `PRAGMA table_info`: eram ~280
    leituras de esquema por sessao gravada, dentro do laco de eventos de um
    servidor de um worker so — tempo em que nenhum tique de sessao ao vivo era
    atendido.
    """
    try:
        existentes = {
            str(row[1]).lower()
            for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()
        }
    except Exception:
        return
    for column, definition in columns.items():
        if column.lower() in existentes:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        except Exception:
            pass


def _session_context(report: dict) -> dict:
    context = report.get("anonymizedContext")
    return context if isinstance(context, dict) else {}


def _summary_for_cut(report: dict, start_second: int) -> dict:
    """O resumo da IA que deu origem ao corte, casado pelo SEGUNDO de inicio.

    Antes casava por minuto de inicio e de fim, com `round` no fim — enquanto o
    navegador casa com `ceil`. Os dois divergiriam no primeiro corte que nao
    terminasse em minuto cheio; ninguem percebia porque o resultado nunca era
    lido. O inicio basta: dois cortes nao comecam no mesmo segundo, e e com
    `floor(startSecond)` que `buildReportCuts` monta o corte a partir do resumo.
    """
    for item in report.get("conversationSummaries") or []:
        if not isinstance(item, dict):
            continue
        inicio = _medida(item.get("startSecond"))
        if inicio is None:
            minuto = _medida(item.get("startMinute"))
            inicio = None if minuto is None else minuto * 60
        if inicio is not None and int(inicio) == start_second:
            return item
    return {}


def _transcript_for_range(
    report: dict, start_second: int, end_second: int
) -> Optional[str]:
    """A fala do corte — e so a dele. `None` quando nao ha como recortar.

    Ate 02/10/2026 esta funcao ignorava os dois limites e devolvia a transcricao
    INTEIRA para todo corte: contagem de palavras, densidade de fala e categoria
    de intervencao eram da sessao toda, repetidas em cada linha do acervo, e o
    tema de um corte vinha acompanhado da fala de todos os outros.

    A linha do tempo vem do navegador em `transcriptLineSeconds`: um segundo por
    linha de `transcript`, na mesma ordem — `transcript` e exatamente as linhas
    dos segmentos unidas por `\\n`, e nenhum segmento contem quebra de linha. A
    regra de pertencimento e a mesma do navegador (`collectTranscript`):
    `inicio <= segundo < fim`.

    Sem linha do tempo, ou com ela desalinhada, a resposta e `None` — nunca a
    sessao inteira, que era a suposicao antiga, e nunca string vazia, que leria
    como "ninguem falou neste corte".
    """
    transcript = str(report.get("transcript") or "")
    linhas = transcript.split("\n")
    segundos = report.get("transcriptLineSeconds")
    if not transcript.strip() or not isinstance(segundos, list) or len(segundos) != len(linhas):
        return None
    medidos = [_medida(segundo) for segundo in segundos]
    if any(segundo is None for segundo in medidos):
        return None
    return "\n".join(
        linha
        for linha, segundo in zip(linhas, medidos)
        if start_second <= segundo < end_second
    )


def _speaker_text(transcript: str, speaker: str) -> str:
    if not transcript:
        return ""
    pattern = r"(?:^|\n)\s*" + re.escape(speaker) + r"\s*-\s*([^\n]+)"
    parts = re.findall(pattern, transcript, flags=re.IGNORECASE)
    return " ".join(part.strip() for part in parts if part.strip())


def _word_count(text: str) -> int:
    return len(re.findall(r"\b[\wÀ-ÿ]{2,}\b", str(text or ""), flags=re.UNICODE))


def _sem_acento_simples(texto: str) -> str:
    """Indicio escrito sem acento tem de casar com fala transcrita com acento."""
    return "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )


#: Taxonomia da intervencao, com o peso vindo da especificidade do indicio.
#:
#: A versao anterior contava indicios de peso igual e casava por SUBSTRING, o que
#: produziu tres defeitos que se somavam:
#:
#:   - "?" no balde `pergunta_aberta`: toda fala terminada em interrogacao caia
#:     ali. Como quase toda intervencao clinica contem uma pergunta, esse balde
#:     engolia o acervo inteiro e a coluna deixava de discriminar qualquer coisa.
#:   - substring sem fronteira: "como" casava dentro de "comodidade", "corpo"
#:     dentro de "corporativo", "evita" dentro de "evitavel".
#:   - empate resolvido pela ORDEM DA LISTA: com dois baldes em 1 ponto, vencia o
#:     que estivesse escrito primeiro. `acolhimento` ganhava por ser o primeiro.
#:
#: Agora o peso e o numero de palavras do indicio — "sistema nervoso" vale 2 e
#: "corpo" vale 1, porque a expressao de duas palavras e evidencia muito mais
#: forte —, o casamento e por fronteira de palavra, e empate nao classifica.
BALDES_DE_INTERVENCAO: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("acolhimento", ("estou aqui", "vamos com calma", "pode falar", "te escuto", "acolho")),
    ("silencio_terapeutico", ("pausa", "silencio", "podemos esperar", "sem pressa")),
    ("grounding_regulacao", ("respira", "aterrar", "grounding", "no corpo", "observe", "presenca")),
    ("psicoeducacao", ("explicar", "psicoeduc", "entenda", "funciona assim", "sistema nervoso")),
    ("reestruturacao_cognitiva", ("pensamento", "crenca", "evidencia", "outra leitura", "reinterpretar")),
    ("validacao_emocional", ("faz sentido", "compreendo", "e natural sentir", "tem razao de sentir")),
    ("pergunta_aberta", ("o que voce", "como voce", "o que aconteceria", "me conta", "e se voce")),
    ("orientacao_pratica", ("tarefa", "exercicio", "praticar", "anotar", "ficou combinado")),
    ("confrontacao_terapeutica", ("percebe", "contradicao", "esse padrao", "voce evita", "resistencia")),
    ("encerramento_sintese", ("resumindo", "sintese", "encerrar", "proxima sessao", "combinamos")),
)

#: Piso de evidencia. Um indicio de uma palavra so nao classifica nada — e a
#: unica coisa pior do que nao classificar e classificar errado, porque a linha
#: entra no acervo com a mesma aparencia de uma classificada com certeza.
PISO_DE_EVIDENCIA = 2


def _infer_intervention_category(text: str) -> str:
    clean = _sem_acento_simples(str(text or "").lower())
    if not clean:
        return "nao_classificada"

    pontos: list[tuple[str, int]] = []
    for categoria, indicios in BALDES_DE_INTERVENCAO:
        total = 0
        for indicio in indicios:
            alvo = _sem_acento_simples(indicio)
            if re.search(r"(?<![a-z])" + re.escape(alvo) + r"(?![a-z])", clean):
                total += len(alvo.split())
        pontos.append((categoria, total))

    pontos.sort(key=lambda item: item[1], reverse=True)
    melhor, segundo = pontos[0], pontos[1]
    if melhor[1] < PISO_DE_EVIDENCIA or melhor[1] == segundo[1]:
        # Empate nao classifica. Antes, a ordem da lista decidia — o que e um
        # criterio, mas nao um criterio sobre o texto.
        return "intervencao_geral"
    return melhor[0]


def _infer_patient_response(
    cut: dict, previous_cut: Optional[dict], baseline: dict, *, voz_apurada: Optional[bool] = None
) -> str:
    """Como o paciente respondeu entre um corte e o anterior.

    Sem os dois lados medidos nao ha resposta a classificar. Antes, os `None`
    viravam 0.0 e a subtracao dava 0.0 — que cai em "estabilidade": o rotulo
    mais tranquilizador do conjunto, afirmado sobre uma sessao em que nada foi
    medido. Agora a ausencia tem rotulo proprio.
    """
    ipm = None if voz_apurada is False else _medida(cut.get("ipmAvg"))
    reference_ipm = (
        None
        if voz_apurada is False
        else _primeiro_presente(
            (previous_cut or {}).get("ipmAvg"), baseline.get("ipmAvg")
        )
    )
    dissonance = _medida(cut.get("dissonanceCount"))
    reference_dissonance = _primeiro_presente(
        (previous_cut or {}).get("dissonanceCount"), baseline.get("dissonanceCount")
    )
    ipm_delta = _delta(ipm, reference_ipm)
    dissonance_delta = _delta(dissonance, reference_dissonance)
    if ipm_delta is None or dissonance_delta is None:
        return "nao_apurado"
    if ipm_delta <= -0.5 and dissonance_delta <= 0:
        return "melhora_regulacao"
    if ipm_delta >= 0.5 or dissonance_delta > 0:
        return "aumento_ativacao"
    return "estabilidade"


def _cut_confidence(cut: dict) -> Optional[float]:
    """Quanto do corte foi de fato coberto por amostra e por fala.

    Devolve `None` quando nao ha do que calcular cobertura. Um corte sem
    `sampleCount` produzia confianca 0.35 * (wpm/80) — um numero com tres casas
    saido de nada, e que subia para a media da sessao como se fosse medida.
    """
    sample_count = _medida(cut.get("sampleCount"))
    if sample_count is None:
        return None
    inicio, fim = _medida(cut.get("startSecond")), _medida(cut.get("endSecond"))
    if inicio is None or fim is None:
        return None
    duration = max(1.0, fim - inicio)
    coverage = min(1.0, sample_count / max(1.0, duration / 10.0))
    # Ritmo de fala vem da transcricao do navegador e nao depende da apuracao
    # acustica: ausente aqui significa que nao houve palavra contada, o que e
    # uma medida de cobertura, nao uma lacuna.
    speech = min(1.0, (_medida(cut.get("wordsPerMinute")) or 0.0) / 80.0)
    return round((coverage * 0.65) + (speech * 0.35), 3)


def _append_anonymous_datamart_row(report: dict) -> None:
    with _TRAVA_DO_ACERVO:
        _gravar_no_acervo(report)


def _gravar_no_acervo(report: dict) -> None:
    conn = None
    transaction_started = False
    session_hash = ""
    try:
        import duckdb

        context = _session_context(report)
        os.makedirs(os.path.dirname(FROID_DUCKDB_PATH) or ".", exist_ok=True)
        conn = duckdb.connect(database=FROID_DUCKDB_PATH, read_only=False)
        session_hash = _anonymous_session_hash(report)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS privacy_ingestion_audit (
                session_hash VARCHAR,
                accepted BOOLEAN,
                reason VARCHAR,
                checked_at VARCHAR,
                pipeline_version VARCHAR
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS anonymous_sessions (
                session_hash VARCHAR,
                age_bucket VARCHAR,
                gender VARCHAR,
                ipm_score DOUBLE,
                dominant_zone INTEGER,
                vocal_tension DOUBLE,
                ssri_medication BOOLEAN,
                session_duration INTEGER,
                schema_version VARCHAR,
                created_at VARCHAR,
                session_modality VARCHAR,
                spoken_language VARCHAR,
                analysis_language VARCHAR,
                report_locale VARCHAR,
                session_kind VARCHAR,
                treatment_phase VARCHAR,
                session_ordinal INTEGER,
                interval_since_previous_days DOUBLE,
                baseline_ipm DOUBLE,
                baseline_idm DOUBLE,
                baseline_zone INTEGER,
                baseline_tone VARCHAR,
                baseline_words_per_minute DOUBLE,
                average_idm DOUBLE,
                average_words_per_minute DOUBLE,
                dissonance_count INTEGER,
                cuts_count INTEGER,
                clinical_notes_count INTEGER,
                summary_theme VARCHAR,
                summary_text_anon VARCHAR,
                stt_model VARCHAR,
                llm_model VARCHAR,
                algorithm_version VARCHAR,
                audio_quality VARCHAR,
                media_interruptions INTEGER,
                confidence_score DOUBLE,
                consent_anonymous_research BOOLEAN,
                session_type VARCHAR,
                previous_sessions_count INTEGER,
                delta_ipm_from_session_baseline DOUBLE,
                delta_idm_from_session_baseline DOUBLE,
                delta_ipm_vs_last3 DOUBLE,
                delta_idm_vs_last3 DOUBLE,
                delta_ipm_vs_historical DOUBLE,
                delta_idm_vs_historical DOUBLE,
                longitudinal_trend VARCHAR,
                emotional_stability VARCHAR,
                recurring_themes VARCHAR,
                recurring_zones VARCHAR,
                recurring_risks VARCHAR,
                metrics_version VARCHAR,
                weights_version VARCHAR,
                privacy_tier VARCHAR,
                pii_excluded BOOLEAN,
                raw_audio_retained BOOLEAN,
                literal_transcript_retained BOOLEAN,
                media_loss_events INTEGER,
                average_spectral_beta DOUBLE,
                average_spectral_gamma DOUBLE,
                average_spectral_band_index DOUBLE,
                average_mfcc7_delta DOUBLE,
                average_mfcc9_delta_delta DOUBLE,
                baseline_spectral_beta DOUBLE,
                baseline_spectral_gamma DOUBLE,
                ingestion_basis VARCHAR
            )
            """
        )
        _ensure_duckdb_columns(
            conn,
            "anonymous_sessions",
            {
                "session_hash": "VARCHAR",
                "schema_version": "VARCHAR",
                "created_at": "VARCHAR",
                "session_modality": "VARCHAR",
                "spoken_language": "VARCHAR",
                "analysis_language": "VARCHAR",
                "report_locale": "VARCHAR",
                "session_kind": "VARCHAR",
                "treatment_phase": "VARCHAR",
                "session_ordinal": "INTEGER",
                "interval_since_previous_days": "DOUBLE",
                "baseline_ipm": "DOUBLE",
                "baseline_idm": "DOUBLE",
                "baseline_zone": "INTEGER",
                "baseline_tone": "VARCHAR",
                "baseline_words_per_minute": "DOUBLE",
                "average_idm": "DOUBLE",
                "average_words_per_minute": "DOUBLE",
                "dissonance_count": "INTEGER",
                "cuts_count": "INTEGER",
                "clinical_notes_count": "INTEGER",
                "summary_theme": "VARCHAR",
                "summary_text_anon": "VARCHAR",
                "stt_model": "VARCHAR",
                "llm_model": "VARCHAR",
                "algorithm_version": "VARCHAR",
                "audio_quality": "VARCHAR",
                "media_interruptions": "INTEGER",
                "confidence_score": "DOUBLE",
                "consent_anonymous_research": "BOOLEAN",
                "session_type": "VARCHAR",
                "previous_sessions_count": "INTEGER",
                "delta_ipm_from_session_baseline": "DOUBLE",
                "delta_idm_from_session_baseline": "DOUBLE",
                "delta_ipm_vs_last3": "DOUBLE",
                "delta_idm_vs_last3": "DOUBLE",
                "delta_ipm_vs_historical": "DOUBLE",
                "delta_idm_vs_historical": "DOUBLE",
                "longitudinal_trend": "VARCHAR",
                "emotional_stability": "VARCHAR",
                "recurring_themes": "VARCHAR",
                "recurring_zones": "VARCHAR",
                "recurring_risks": "VARCHAR",
                "metrics_version": "VARCHAR",
                "weights_version": "VARCHAR",
                "privacy_tier": "VARCHAR",
                "pii_excluded": "BOOLEAN",
                "raw_audio_retained": "BOOLEAN",
                "literal_transcript_retained": "BOOLEAN",
                "media_loss_events": "INTEGER",
                "average_spectral_beta": "DOUBLE",
                "average_spectral_gamma": "DOUBLE",
                "average_spectral_band_index": "DOUBLE",
                "average_mfcc7_delta": "DOUBLE",
                "average_mfcc9_delta_delta": "DOUBLE",
                "baseline_spectral_beta": "DOUBLE",
                "baseline_spectral_gamma": "DOUBLE",
                "ingestion_basis": "VARCHAR",
                "summary_theme_deid_reason": "VARCHAR",
            },
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS anonymous_session_cuts (
                session_hash VARCHAR,
                cut_hash VARCHAR,
                cut_index INTEGER,
                cut_label VARCHAR,
                start_second INTEGER,
                end_second INTEGER,
                duration_seconds INTEGER,
                relative_position DOUBLE,
                sample_count INTEGER,
                speech_density DOUBLE,
                patient_professional_word_ratio DOUBLE,
                ipm_avg DOUBLE,
                idm_avg DOUBLE,
                dominant_zone INTEGER,
                dominant_theme VARCHAR,
                coherence_status VARCHAR,
                emotional_tone VARCHAR,
                words_per_minute DOUBLE,
                theme VARCHAR,
                dissonance_count INTEGER,
                mfcc7 DOUBLE,
                mfcc9 DOUBLE,
                f0_mean DOUBLE,
                zcr DOUBLE,
                jitter DOUBLE,
                shimmer DOUBLE,
                jitter_proxy_index DOUBLE,
                shimmer_proxy_index DOUBLE,
                jitter_unit VARCHAR,
                shimmer_unit VARCHAR,
                subharmonic_5_12 DOUBLE,
                subharmonic_12_20 DOUBLE,
                subharmonic_20_40 DOUBLE,
                vocal_basal_85_165 DOUBLE,
                spectral_delta_0_4 DOUBLE,
                spectral_theta_4_8 DOUBLE,
                spectral_alpha_8_12 DOUBLE,
                spectral_beta_12_30 DOUBLE,
                spectral_gamma_30_80 DOUBLE,
                spectral_band_index DOUBLE,
                mfcc7_delta DOUBLE,
                mfcc9_delta DOUBLE,
                mfcc7_delta_delta DOUBLE,
                mfcc9_delta_delta DOUBLE,
                cut_trigger VARCHAR,
                cut_summary_anon VARCHAR,
                patient_summary_anon VARCHAR,
                professional_summary_anon VARCHAR,
                patient_word_count INTEGER,
                professional_word_count INTEGER,
                intervention_category VARCHAR,
                patient_response VARCHAR,
                ipm_delta_from_baseline DOUBLE,
                idm_delta_from_baseline DOUBLE,
                dissonance_delta_from_baseline DOUBLE,
                ipm_delta_previous_cut DOUBLE,
                idm_delta_previous_cut DOUBLE,
                dissonance_delta_previous_cut DOUBLE,
                quality_confidence DOUBLE,
                stt_model VARCHAR,
                llm_model VARCHAR,
                algorithm_version VARCHAR,
                audio_quality VARCHAR,
                theme_predominant VARCHAR,
                relevant_dissonances VARCHAR,
                ipm_delta_after_intervention DOUBLE,
                idm_delta_after_intervention DOUBLE,
                dissonance_delta_after_intervention DOUBLE,
                dominant_zone_shift VARCHAR,
                emotional_tone_shift VARCHAR,
                cadence_shift VARCHAR,
                semantic_coherence_shift VARCHAR,
                biomarker_snapshot_json VARCHAR,
                subharmonic_snapshot_json VARCHAR,
                cut_context_json VARCHAR,
                previous_cut_context VARCHAR,
                next_cut_context VARCHAR,
                response_ipm_direction VARCHAR,
                response_idm_direction VARCHAR,
                response_dissonance_direction VARCHAR,
                metrics_version VARCHAR,
                weights_version VARCHAR,
                media_loss_events INTEGER
            )
            """
        )
        _ensure_duckdb_columns(
            conn,
            "anonymous_session_cuts",
            {
                "cut_hash": "VARCHAR",
                "duration_seconds": "INTEGER",
                "relative_position": "DOUBLE",
                "speech_density": "DOUBLE",
                "patient_professional_word_ratio": "DOUBLE",
                "cut_trigger": "VARCHAR",
                "cut_summary_anon": "VARCHAR",
                "patient_summary_anon": "VARCHAR",
                "professional_summary_anon": "VARCHAR",
                "professional_deid_reason": "VARCHAR",
                "professional_deid_version": "VARCHAR",
                "patient_word_count": "INTEGER",
                "professional_word_count": "INTEGER",
                "intervention_category": "VARCHAR",
                "patient_response": "VARCHAR",
                "ipm_delta_from_baseline": "DOUBLE",
                "idm_delta_from_baseline": "DOUBLE",
                "dissonance_delta_from_baseline": "DOUBLE",
                "ipm_delta_previous_cut": "DOUBLE",
                "idm_delta_previous_cut": "DOUBLE",
                "dissonance_delta_previous_cut": "DOUBLE",
                "quality_confidence": "DOUBLE",
                "stt_model": "VARCHAR",
                "llm_model": "VARCHAR",
                "algorithm_version": "VARCHAR",
                "audio_quality": "VARCHAR",
                "theme_predominant": "VARCHAR",
                "relevant_dissonances": "VARCHAR",
                "ipm_delta_after_intervention": "DOUBLE",
                "idm_delta_after_intervention": "DOUBLE",
                "dissonance_delta_after_intervention": "DOUBLE",
                "dominant_zone_shift": "VARCHAR",
                "emotional_tone_shift": "VARCHAR",
                "cadence_shift": "VARCHAR",
                "semantic_coherence_shift": "VARCHAR",
                "biomarker_snapshot_json": "VARCHAR",
                "subharmonic_snapshot_json": "VARCHAR",
                "subharmonic_20_40": "DOUBLE",
                "vocal_basal_85_165": "DOUBLE",
                "spectral_delta_0_4": "DOUBLE",
                "spectral_theta_4_8": "DOUBLE",
                "spectral_alpha_8_12": "DOUBLE",
                "spectral_beta_12_30": "DOUBLE",
                "spectral_gamma_30_80": "DOUBLE",
                "spectral_band_index": "DOUBLE",
                "jitter_proxy_index": "DOUBLE",
                "shimmer_proxy_index": "DOUBLE",
                "jitter_unit": "VARCHAR",
                "shimmer_unit": "VARCHAR",
                "mfcc7_delta": "DOUBLE",
                "mfcc9_delta": "DOUBLE",
                "mfcc7_delta_delta": "DOUBLE",
                "mfcc9_delta_delta": "DOUBLE",
                "cut_context_json": "VARCHAR",
                "previous_cut_context": "VARCHAR",
                "next_cut_context": "VARCHAR",
                "response_ipm_direction": "VARCHAR",
                "response_idm_direction": "VARCHAR",
                "response_dissonance_direction": "VARCHAR",
                "metrics_version": "VARCHAR",
                "weights_version": "VARCHAR",
                "media_loss_events": "INTEGER",
                "theme_deid_reason": "VARCHAR",
                "transcript_scope": "VARCHAR",
            },
        )
        conn.execute("BEGIN TRANSACTION")
        transaction_started = True
        average = report.get("sessionAverage") or {}
        baseline = report.get("baseline") or {}
        session_summary = report.get("sessionSummary") or {}
        ten_minute_cuts = [
            cut for cut in (report.get("tenMinuteCuts") or []) if isinstance(cut, dict)
        ]
        # O tema e a chave pela qual o FROID Explica vai consultar o acervo.
        # Passa pela desidentificacao, e nao mais pela lista fixa de palavras
        # que o reduzia a `nao_classificado` (froid_deidentify, "O TEMA DO
        # CORTE"). Os nomes ditos na sessao sao a referencia do que tirar.
        vocabulario = vocabulario_da_sessao(str(report.get("transcript") or ""))

        def _tema(valor) -> tuple[str, str]:
            """O tema da IA, limpo — ou a declaracao de que nao houve tema da IA.

            So o tema escrito pela IA entra. `sessionAverage.theme` e
            `cut.theme` NAO sao temas: sao as seis palavras mais frequentes da
            fala dos DOIS lados (`inferThemeFromTranscript`), inclusive do
            paciente — uma forma degradada da fala dele, que o acervo nao
            recebe em forma nenhuma. Sem resumo da IA o campo fica vazio e o
            motivo diz por que.
            """
            texto = str(valor or "").strip()
            if not texto:
                return "", "sem_resumo_da_ia"
            return desidentificar_tema(texto, vocabulario)

        summary_theme, summary_theme_motivo = _tema(session_summary.get("theme"))
        # A PROCEDENCIA, lida uma vez e usada em todo o resto.
        #
        # `ipmAvg` e `idmAvg` chegam do navegador ja zerados: `LiveSession.tsx`
        # faz `rounded(...) || 0`, e o `rounded` devolvia `null` corretamente. Ou
        # seja, para esses dois campos a ausencia morre ANTES do servidor, e aqui
        # nao ha `None` para preservar.
        #
        # A distincao volta por AFIRMACAO REGISTRADA, nao por adivinhacao: o
        # relatorio declara quantas amostras tinham voz REAL. Zero amostras com
        # voz e a afirmacao de que nenhum indice acustico da sessao foi medido —
        # e IPM e IDM derivam do vetor espectral, que exige PCM real. Inferir
        # "zero significa ausencia" seria trocar uma suposicao por outra; ler a
        # declaracao nao e.
        #
        # VERIFICADO em 05/09/2026, porque o portao APAGA numero que chega como
        # numero: `froid_voice.extract_voice_features` tem um unico
        # `return features`, com `zcr` e `voice_spectral_12` escritos no mesmo
        # dicionario — nao existe caminho que produza o espectro sem o zcr. Logo
        # `voice_features_source == "real_pcm"` se e somente se o IPM foi medido.
        #
        # `None` (relatorio anterior ao registro de procedencia) nao afirma nada
        # em nenhuma direcao, e o valor passa como esta — a mesma postura do PDF.
        #
        # LIMITE DECLARADO: a procedencia e de SESSAO, nao de corte. Sessao com
        # voz em parte dos cortes ainda grava zero nos cortes sem voz. So a
        # correcao do `|| 0` no navegador resolve esse caso.
        procedencia = report.get("procedenciaDosDados")
        voz_apurada: Optional[bool] = None
        if isinstance(procedencia, dict):
            amostras_com_voz = _medida(procedencia.get("amostrasComVozReal"))
            if amostras_com_voz is not None:
                voz_apurada = amostras_com_voz > 0

        def _acustico(value) -> Optional[float]:
            """Indice que so existe se a voz tiver sido apurada."""
            return None if voz_apurada is False else _medida(value)

        def _contagem_acustica(value) -> Optional[int]:
            """Contagem de dissonancias — que tambem depende da voz.

            Um `0` aqui parecia contagem legitima e nao e. `isReportableDissonance`
            exige `facial_dissonance_detected` E `|deviation_score| > 1.5`, e o
            desvio de zona vem do vetor espectral. Sem voz apurada nenhuma zona
            pode ser reportavel, entao o zero nao significa "nenhuma dissonancia
            encontrada" e sim "nada foi avaliado" — a mesma mentira do `0,00`,
            numa coluna inteira.
            """
            if voz_apurada is False:
                return None
            numero = _medida(value)
            return None if numero is None else int(numero)

        # Zona dominante ausente e NULL, nao zona 0.
        #
        # `_safe_int` devolvia 0, e zona 0 nao existe — sao 1..12. O
        # `GROUP BY dominant_zone` do Data-FROID ganhava um balde "0" que era
        # ausencia disfarcada de zona.
        dominant_zone = _primeiro_presente(
            average.get("dominantZone"), baseline.get("dominantZone")
        )
        # Primeiro valor PRESENTE, nao primeiro valor verdadeiro: um jitter
        # medido de 0.0 e falsy e a cadeia `or` o descartava, fazendo o campo
        # passar a valer o shimmer sem nada acusar.
        vocal_tension = _primeiro_presente(
            average.get("jitter"),
            average.get("shimmer"),
            average.get("subharmonic5_12"),
        )
        cuts_confidence = [_cut_confidence(cut) for cut in ten_minute_cuts]
        cuts_confidence = [c for c in cuts_confidence if c is not None]
        confidence_score = (
            sum(cuts_confidence) / len(cuts_confidence) if cuts_confidence else None
        )
        audio_quality = _anonymous_category(
            context.get("audio_quality") or context.get("audioQuality") or "nao_informada",
            "nao_informada",
        )
        consent_research = False
        conn.execute("DELETE FROM anonymous_session_cuts WHERE session_hash = ?", [session_hash])
        try:
            conn.execute("DELETE FROM anonymous_sessions WHERE session_hash = ?", [session_hash])
        except Exception:
            pass
        conn.execute(
            """
            INSERT INTO anonymous_sessions (
                session_hash, age_bucket, gender, ipm_score, dominant_zone, vocal_tension,
                ssri_medication, session_duration, schema_version, created_at,
                session_modality, spoken_language, analysis_language, report_locale,
                session_kind, treatment_phase, session_ordinal,
                interval_since_previous_days, baseline_ipm, baseline_idm, baseline_zone,
                baseline_tone, baseline_words_per_minute, average_idm,
                average_words_per_minute, dissonance_count, cuts_count,
                clinical_notes_count, summary_theme, summary_text_anon, stt_model,
                llm_model, algorithm_version, audio_quality, media_interruptions,
                confidence_score, consent_anonymous_research
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                session_hash,
                _anonymous_age_bucket(context.get("age_bucket") or context.get("ageBucket")),
                _anonymous_category(context.get("gender") or "unknown", "unknown"),
                _acustico(average.get("ipmAvg")),
                _zona(dominant_zone),
                vocal_tension,
                _safe_bool(context.get("ssri_medication") or context.get("ssriMedication"), False),
                _safe_int(report.get("durationSeconds")),
                # v4 = ausencia grava NULL; ate v3 gravava 0.0.
                #
                # CUIDADO: ha TRES "v3" diferentes por perto, e eles nao andam
                # juntos. Este e o `schema_version` da LINHA — o que mudou aqui.
                # `data-froid-privacy-v3` e a versao do PORTAO de anonimizacao
                # (`privacy_ingestion_audit`), inalterada. E
                # `datamart_anonymous_v3.duckdb` e o nome do ARQUIVO do banco,
                # tambem inalterado: mesmo banco, mesmas tabelas, so o conteudo
                # da coluna mudou. Confundir os tres levaria alguem a migrar
                # arquivo ou a afrouxar o portao para "acompanhar a versao".
                #
                # A troca de versao NAO e cosmetica: sem ela, linhas antigas com
                # `0.0` por ausencia e linhas novas com NULL convivem no mesmo
                # `AVG()` — e o resultado e pior que qualquer uma das duas eras,
                # porque parte da coorte puxa a media para baixo e a outra parte
                # nao, sem nada distinguir. Com a versao, toda consulta consegue
                # separar. As linhas <= v3 nao sao recuperaveis: o valor de
                # origem nunca entrou no acervo.
                #
                # v5 (05/10/2026): as colunas por corte passaram a ser do corte.
                # A lista do que mudou esta em VERSAO_DO_ACERVO.
                VERSAO_DO_ACERVO,
                _safe_str(report.get("createdAt") or datetime.now(timezone.utc).isoformat(), 80),
                _anonymous_category(context.get("session_modality") or context.get("sessionModality") or "unknown", "unknown"),
                normalize_session_locale(context.get("spoken_language") or context.get("spokenLanguage") or report.get("spokenLanguage")),
                normalize_session_locale(context.get("analysis_language") or context.get("analysisLanguage") or report.get("analysisLanguage")),
                normalize_session_locale(context.get("report_locale") or context.get("reportLocale") or report.get("reportLocale")),
                _anonymous_category(context.get("session_kind") or context.get("sessionKind") or "seguimento", "seguimento"),
                _anonymous_category(context.get("treatment_phase") or context.get("treatmentPhase") or "nao_informada", "nao_informada"),
                _safe_int(context.get("session_ordinal") or context.get("sessionOrdinal")),
                _primeiro_presente(context.get("interval_since_previous_days"), context.get("intervalSincePreviousDays")),
                _acustico(baseline.get("ipmAvg")),
                _acustico(baseline.get("idmAvg")),
                _zona(baseline.get("dominantZone")),
                _anonymous_category(baseline.get("emotionalTone") or ""),
                _medida(baseline.get("wordsPerMinute")),
                _acustico(average.get("idmAvg")),
                _medida(average.get("wordsPerMinute")),
                _contagem_acustica(average.get("dissonanceCount")),
                len(ten_minute_cuts),
                len(report.get("clinicalNotes") or []),
                summary_theme,
                "",
                _safe_technical_id(context.get("stt_model") or context.get("sttModel") or OPENAI_TRANSCRIBE_MODEL, OPENAI_TRANSCRIBE_MODEL),
                _safe_technical_id(context.get("llm_model") or context.get("llmModel") or FROID_EXPLICA_MODEL, FROID_EXPLICA_MODEL),
                _safe_technical_id(context.get("algorithm_version") or context.get("algorithmVersion") or FROID_ALGORITHM_VERSION, FROID_ALGORITHM_VERSION, 80),
                audio_quality,
                _safe_int(context.get("media_interruptions") or context.get("mediaInterruptions")),
                confidence_score,
                consent_research,
            ],
        )
        conn.execute(
            """
            UPDATE anonymous_sessions SET
                session_type = ?, previous_sessions_count = ?,
                delta_ipm_from_session_baseline = ?, delta_idm_from_session_baseline = ?,
                delta_ipm_vs_last3 = ?, delta_idm_vs_last3 = ?,
                delta_ipm_vs_historical = ?, delta_idm_vs_historical = ?,
                longitudinal_trend = ?, emotional_stability = ?,
                recurring_themes = ?, recurring_zones = ?, recurring_risks = ?,
                metrics_version = ?, weights_version = ?, privacy_tier = ?,
                pii_excluded = ?, raw_audio_retained = ?, literal_transcript_retained = ?,
                media_loss_events = ?, average_spectral_beta = ?,
                average_spectral_gamma = ?, average_spectral_band_index = ?,
                average_mfcc7_delta = ?, average_mfcc9_delta_delta = ?,
                baseline_spectral_beta = ?, baseline_spectral_gamma = ?
            WHERE session_hash = ?
            """,
            [
                _anonymous_category(
                    context.get("session_type")
                    or context.get("sessionType")
                    or context.get("session_kind")
                    or context.get("sessionKind")
                    or "seguimento",
                    "seguimento",
                ),
                _safe_int(context.get("previous_sessions_count") or context.get("previousSessionsCount")),
                _primeiro_presente(context.get("delta_ipm_from_session_baseline"), context.get("deltaIpmFromSessionBaseline")),
                _primeiro_presente(context.get("delta_idm_from_session_baseline"), context.get("deltaIdmFromSessionBaseline")),
                _primeiro_presente(context.get("delta_ipm_vs_last3"), context.get("deltaIpmVsLast3")),
                _primeiro_presente(context.get("delta_idm_vs_last3"), context.get("deltaIdmVsLast3")),
                _primeiro_presente(context.get("delta_ipm_vs_historical"), context.get("deltaIpmVsHistorical")),
                _primeiro_presente(context.get("delta_idm_vs_historical"), context.get("deltaIdmVsHistorical")),
                _anonymous_category(context.get("longitudinal_trend") or context.get("longitudinalTrend") or "nao_apurado", "nao_apurado"),
                _anonymous_category(context.get("emotional_stability") or context.get("emotionalStability") or "nao_apurada", "nao_apurada"),
                _safe_str(json.dumps(_anonymous_category_list(context.get("recurring_themes") or context.get("recurringThemes") or []), ensure_ascii=False), 1200),
                _safe_str(json.dumps(_anonymous_category_list(context.get("recurring_zones") or context.get("recurringZones") or []), ensure_ascii=False), 1200),
                _safe_str(json.dumps(_anonymous_category_list(context.get("recurring_risks") or context.get("recurringRisks") or []), ensure_ascii=False), 1200),
                _safe_technical_id(
                    context.get("metrics_version") or context.get("metricsVersion") or "froid-metrics-v3",
                    "froid-metrics-v3",
                    80,
                ),
                _safe_technical_id(
                    context.get("weights_version") or context.get("weightsVersion") or "froid-weights-v1",
                    "froid-weights-v1",
                    80,
                ),
                "anonymous_research_datamart",
                True,
                False,
                False,
                _safe_int(context.get("media_loss_events") or context.get("mediaLossEvents") or context.get("media_interruptions") or context.get("mediaInterruptions")),
                _medida(average.get("spectralBeta12_30")),
                _medida(average.get("spectralGamma30_80")),
                _medida(average.get("spectralBandIndex")),
                _medida(average.get("mfcc7Delta")),
                _medida(average.get("mfcc9DeltaDelta")),
                _medida(baseline.get("spectralBeta12_30")),
                _medida(baseline.get("spectralGamma30_80")),
                session_hash,
            ],
        )
        conn.execute(
            "UPDATE anonymous_sessions SET ingestion_basis='post_anonymization', "
            "summary_theme_deid_reason=? WHERE session_hash=?",
            [summary_theme_motivo, session_hash],
        )
        previous_cut: Optional[dict] = None
        for index, cut in enumerate(ten_minute_cuts):
            start_second = _safe_int(cut.get("startSecond"))
            end_second = _safe_int(cut.get("endSecond"))
            summary = _summary_for_cut(report, start_second)
            transcript = _transcript_for_range(report, start_second, end_second)
            # Sem linha do tempo nao ha fala DESTE corte: as contagens ficam
            # NULL (nao apurado) e o escopo diz por que. Zero afirmaria que
            # ninguem falou; a sessao inteira afirmaria que tudo foi dito aqui.
            recortado = transcript is not None
            transcript_scope = "corte" if recortado else "sem_linha_do_tempo"
            transcript = transcript or ""
            patient_text = _speaker_text(transcript, "PC")
            professional_text = _speaker_text(transcript, "DR.")
            # ATRIBUICAO NAO SE PRESUME.
            #
            # Aqui havia `patient_text = transcript` quando nenhum prefixo era
            # reconhecido: toda a fala do corte, dos DOIS lados, era carimbada
            # como do paciente. Isso alimenta o acervo anonimo — a contagem de
            # palavras por falante, a categoria da intervencao do profissional
            # e a resposta do paciente saem daqui.
            #
            # E o acervo existe justamente para distinguir o que o profissional
            # propos do que o paciente encontrou. Atribuir ao paciente uma fala
            # de origem desconhecida nao e um arredondamento: e inverter o dado
            # que da sentido a pergunta, e o erro fica gravado em milhares de
            # linhas sem ninguem poder audita-lo depois.
            #
            # Sem prefixo, a fala fica NAO ATRIBUIDA. O corte entra no acervo
            # com as metricas que tem e sem inventar de quem era a voz.
            atribuicao_desconhecida = (
                bool(transcript.strip()) and not patient_text and not professional_text
            )
            patient_word_count = _word_count(patient_text) if recortado else None
            professional_word_count = _word_count(professional_text) if recortado else None
            # A fala do PROFISSIONAL entra no acervo com a forma preservada e as
            # referencias trocadas por marcador. A do paciente nao entra literal
            # em forma nenhuma — a assimetria e deliberada e esta explicada em
            # froid_deidentify.
            #
            # O motivo da recusa e gravado junto. Sem ele, acervo vazio fica
            # indistinguivel de acervo que ninguem alimentou, e a diferenca entre
            # "recusei 90% por ambiguidade" e "o pipeline nao roda" so apareceria
            # quando alguem fosse consultar e nao achasse nada.
            if FROID_DATAMART_FALA_PROFISSIONAL:
                professional_summary_anon, motivo_deid = desidentificar_fala(
                    professional_text
                )
                if not recortado:
                    # Sem linha do tempo a fala do corte e "" e a limpeza
                    # devolveria "vazio" — que leria como "o profissional nao
                    # falou". O motivo verdadeiro e outro.
                    motivo_deid = "sem_recorte_temporal"
            else:
                professional_summary_anon, motivo_deid = "", "desligado"
            duration_seconds = max(1, end_second - start_second)
            relative_position = (
                round(start_second / max(1, _safe_int(report.get("durationSeconds"))), 4)
                if _safe_int(report.get("durationSeconds")) > 0
                else 0.0
            )
            speech_density = (
                round(
                    (patient_word_count + professional_word_count)
                    / max(1.0, duration_seconds / 60.0),
                    3,
                )
                if recortado
                else None
            )
            patient_professional_word_ratio = (
                round(patient_word_count / max(1, professional_word_count), 3)
                if recortado
                else None
            )
            cut_hash = _anonymous_cut_hash(session_hash, index, start_second, end_second)
            cut_context = {}
            if isinstance(context.get("cuts"), list) and index < len(context.get("cuts") or []):
                maybe_cut_context = (context.get("cuts") or [])[index]
                if isinstance(maybe_cut_context, dict):
                    cut_context = maybe_cut_context
            # A categoria e SEMPRE deste classificador, sobre a fala DR. do corte.
            #
            # Ate 02/10/2026 o rotulo enviado pelo navegador vinha primeiro — e o
            # navegador sempre envia. Ele usava `inferInterventionCategory`, a
            # versao antiga: substring sem fronteira ("como" dentro de
            # comodidade), indicio de uma palavra valendo ponto e empate decidido
            # pela ordem da lista. Os tres defeitos foram corrigidos AQUI, e a
            # correcao nunca rodou num relatorio novo.
            #
            # Sem saber de quem era a fala, nao se classifica a intervencao: o
            # classificador le o texto do PROFISSIONAL, e texto de origem
            # desconhecida nao e texto do profissional.
            if not recortado:
                categoria = "sem_recorte_temporal"
            elif atribuicao_desconhecida:
                categoria = "sem_atribuicao_de_falante"
            elif not professional_text:
                categoria = "sem_fala_profissional"
            else:
                categoria = _infer_intervention_category(professional_text)
            intervention_category = _anonymous_category(categoria, "intervencao_geral")
            # Tema do corte: o da IA, que resumiu ESTE trecho. O recuo para o
            # `themePredominant` do navegador cobre relatorio sem resumo casado.
            theme_predominant, theme_motivo = _tema(
                summary.get("theme")
                or cut_context.get("theme_predominant")
                or cut_context.get("themePredominant")
            )
            # `theme` e `theme_predominant` passam a ser a MESMA coisa: o tema
            # da IA, limpo. A coluna `theme` recebia `cut.theme`, a bolsa de
            # palavras frequentes dos dois falantes; ver `_tema`.
            cut_theme = theme_predominant
            # O gatilho vem do resumo que fechou ESTE corte. O navegador
            # carimbava "automatico_10min" em todo corte que nao fosse o
            # final, inclusive nos manuais — o rotulo descrevia outra coisa.
            cut_trigger = _anonymous_category(
                summary.get("trigger")
                or cut_context.get("cut_trigger")
                or cut_context.get("cutTrigger")
                or "automatico",
                "automatico",
            )
            patient_response = _anonymous_category(
                cut_context.get("patient_response")
                or cut_context.get("patientResponse")
                or _infer_patient_response(cut, previous_cut, baseline, voz_apurada=voz_apurada),
                # A queda deixa de ser "estabilidade": um rotulo recusado pelo
                # sanitizador virava a afirmacao mais tranquilizadora do
                # conjunto, sobre um corte do qual nao se sabia nada.
                "nao_apurado",
            )
            # As REFERENCIAS dos deltas, cada uma podendo nao existir.
            #
            # `previous_*` e o corte anterior quando ele existe, senao a linha de
            # base; `None` quando nenhum dos dois foi medido. `_primeiro_presente`
            # em vez de `or`: um corte anterior com dissonancia ZERO e uma
            # referencia valida, e o `or` a descartava por ser falsy.
            baseline_ipm_ref = _acustico(baseline.get("ipmAvg"))
            baseline_idm_ref = _acustico(baseline.get("idmAvg"))
            baseline_dissonance = _contagem_acustica(baseline.get("dissonanceCount"))
            cut_ipm = _acustico(cut.get("ipmAvg"))
            cut_idm = _acustico(cut.get("idmAvg"))
            cut_dissonance = _contagem_acustica(cut.get("dissonanceCount"))
            previous_ipm = (
                None
                if voz_apurada is False
                else _primeiro_presente((previous_cut or {}).get("ipmAvg"), baseline.get("ipmAvg"))
            )
            previous_idm = (
                None
                if voz_apurada is False
                else _primeiro_presente((previous_cut or {}).get("idmAvg"), baseline.get("idmAvg"))
            )
            previous_dissonance = (
                None
                if voz_apurada is False
                else _primeiro_presente(
                    (previous_cut or {}).get("dissonanceCount"), baseline.get("dissonanceCount")
                )
            )
            conn.execute(
                """
                INSERT INTO anonymous_session_cuts (
                    session_hash, cut_index, cut_label, start_second, end_second,
                    sample_count, ipm_avg, idm_avg, dominant_zone, dominant_theme,
                    coherence_status, emotional_tone, words_per_minute, theme,
                    dissonance_count, mfcc7, mfcc9, f0_mean, zcr, jitter, shimmer,
                    subharmonic_5_12, subharmonic_12_20, subharmonic_20_40,
                    vocal_basal_85_165, spectral_delta_0_4, spectral_theta_4_8,
                    spectral_alpha_8_12, spectral_beta_12_30, spectral_gamma_30_80,
                    spectral_band_index, mfcc7_delta, mfcc9_delta,
                    mfcc7_delta_delta, mfcc9_delta_delta, cut_trigger,
                    cut_summary_anon, patient_summary_anon, professional_summary_anon,
                    professional_deid_reason, professional_deid_version,
                    patient_word_count, professional_word_count, intervention_category,
                    patient_response, ipm_delta_from_baseline, idm_delta_from_baseline,
                    dissonance_delta_from_baseline, ipm_delta_previous_cut,
                    idm_delta_previous_cut, dissonance_delta_previous_cut,
                    quality_confidence, stt_model, llm_model, algorithm_version, audio_quality
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    session_hash,
                    index,
                    _anonymous_category(cut.get("label") or "", "cut"),
                    start_second,
                    end_second,
                    _safe_int(cut.get("sampleCount")),
                    cut_ipm,
                    cut_idm,
                    _zona(cut.get("dominantZone")),
                    _rotulo_da_zona(cut.get("dominantZone")),
                    _anonymous_category(cut.get("coherenceStatus") or ""),
                    _anonymous_category(cut.get("emotionalTone") or ""),
                    _medida(cut.get("wordsPerMinute")),
                    cut_theme,
                    _contagem_acustica(cut.get("dissonanceCount")),
                    _medida(cut.get("mfcc7")),
                    _medida(cut.get("mfcc9")),
                    _medida(cut.get("f0Mean")),
                    _medida(cut.get("zcr")),
                    _medida(cut.get("jitter")),
                    _medida(cut.get("shimmer")),
                    _medida(cut.get("subharmonic5_12")),
                    _medida(cut.get("subharmonic12_20")),
                    _medida(cut.get("subharmonic20_40")),
                    _medida(cut.get("vocalBasal85_165")),
                    _medida(cut.get("spectralDelta0_4")),
                    _medida(cut.get("spectralTheta4_8")),
                    _medida(cut.get("spectralAlpha8_12")),
                    _medida(cut.get("spectralBeta12_30")),
                    _medida(cut.get("spectralGamma30_80")),
                    _medida(cut.get("spectralBandIndex")),
                    _medida(cut.get("mfcc7Delta")),
                    _medida(cut.get("mfcc9Delta")),
                    _medida(cut.get("mfcc7DeltaDelta")),
                    _medida(cut.get("mfcc9DeltaDelta")),
                    cut_trigger,
                    "",  # cut_summary_anon: o tema ja carrega isso, categorizado.
                    "",  # patient_summary_anon: a fala do paciente NAO entra.
                    professional_summary_anon,
                    motivo_deid,
                    VERSAO_DEID,
                    patient_word_count,
                    professional_word_count,
                    intervention_category,
                    patient_response,
                    _delta(cut_ipm, baseline_ipm_ref),
                    _delta(cut_idm, baseline_idm_ref),
                    _delta(cut_dissonance, baseline_dissonance),
                    _delta(cut_ipm, previous_ipm),
                    _delta(cut_idm, previous_idm),
                    _delta(cut_dissonance, previous_dissonance),
                    _cut_confidence(cut),
                    _safe_technical_id(cut_context.get("stt_model") or cut_context.get("sttModel") or OPENAI_TRANSCRIBE_MODEL, OPENAI_TRANSCRIBE_MODEL),
                    _safe_technical_id(cut_context.get("llm_model") or cut_context.get("llmModel") or FROID_EXPLICA_MODEL, FROID_EXPLICA_MODEL),
                    _safe_technical_id(cut_context.get("algorithm_version") or cut_context.get("algorithmVersion") or FROID_ALGORITHM_VERSION, FROID_ALGORITHM_VERSION, 80),
                    _anonymous_category(cut_context.get("audio_quality") or cut_context.get("audioQuality") or audio_quality, "nao_informada"),
                ],
            )
            biomarker_snapshot = {
                "mfcc7": cut.get("mfcc7"),
                "mfcc9": cut.get("mfcc9"),
                "mfcc7_delta": cut.get("mfcc7Delta"),
                "mfcc9_delta": cut.get("mfcc9Delta"),
                "mfcc7_delta_delta": cut.get("mfcc7DeltaDelta"),
                "mfcc9_delta_delta": cut.get("mfcc9DeltaDelta"),
                "f0_mean": cut.get("f0Mean"),
                "zcr": cut.get("zcr"),
                "jitter": cut.get("jitter"),
                "shimmer": cut.get("shimmer"),
                "jitter_proxy_index": cut.get("jitter"),
                "shimmer_proxy_index": cut.get("shimmer"),
                "jitter_unit": "internal_proxy_0_1_zcr_scaled",
                "shimmer_unit": "internal_proxy_0_1_envelope_cv",
                "spectral_delta_0_4": cut.get("spectralDelta0_4"),
                "spectral_theta_4_8": cut.get("spectralTheta4_8"),
                "spectral_alpha_8_12": cut.get("spectralAlpha8_12"),
                "spectral_beta_12_30": cut.get("spectralBeta12_30"),
                "spectral_gamma_30_80": cut.get("spectralGamma30_80"),
                "spectral_band_index": cut.get("spectralBandIndex"),
            }
            subharmonic_snapshot = {
                "subharmonic_5_12": cut.get("subharmonic5_12"),
                "subharmonic_12_20": cut.get("subharmonic12_20"),
                "subharmonic_20_40": cut.get("subharmonic20_40"),
                "vocal_basal_85_165": cut.get("vocalBasal85_165"),
                "dna_infrasound_nuclear": cut.get("dnaInfrasoundNuclear"),
                "dna_limbic_modulation": cut.get("dnaLimbicModulation"),
                "dna_vocal_basal_tension": cut.get("dnaVocalBasalTension"),
                "dna_autonomic_flooding": cut.get("dnaAutonomicFlooding"),
                "dna_dissociative_shutdown": cut.get("dnaDissociativeShutdown"),
                "dna_neurogenic_resonance": cut.get("dnaNeurogenicResonance"),
                "dna_somatoaffective_dissonance": cut.get("dnaSomatoaffectiveDissonance"),
                "dna_subharmonic_index": cut.get("dnaSubharmonicIndex"),
            }
            previous_context_label = f"cut_{index - 1}" if previous_cut else "baseline"
            next_cut = ten_minute_cuts[index + 1] if index + 1 < len(ten_minute_cuts) else None
            next_context_label = (
                f"cut_{index + 1}"
                if isinstance(next_cut, dict)
                else "fim_sessao"
            )
            cut_context_vector = {
                "schema": "anonymous_cut_context_v1",
                "cut_hash": cut_hash,
                "cut_index": index,
                "cut_label": _anonymous_category(cut.get("label") or "", "cut"),
                "time": {
                    "start_second": start_second,
                    "end_second": end_second,
                    "duration_seconds": duration_seconds,
                    "relative_position": relative_position,
                    "trigger": cut_trigger,
                },
                "semantic": {
                    "theme": cut_theme,
                    "theme_predominant": theme_predominant,
                    "transcript_scope": transcript_scope,
                    "coherence_status": _anonymous_category(cut.get("coherenceStatus") or ""),
                    "patient_word_count": patient_word_count,
                    "professional_word_count": professional_word_count,
                    "speech_density": speech_density,
                    "patient_professional_word_ratio": patient_professional_word_ratio,
                },
                "intervention": {
                    "category": intervention_category,
                    "patient_response": patient_response,
                    "response_ipm_direction": _anonymous_category(cut_context.get("response_ipm_direction") or cut_context.get("responseIpmDirection") or "nao_apurado", "nao_apurado"),
                    "response_idm_direction": _anonymous_category(cut_context.get("response_idm_direction") or cut_context.get("responseIdmDirection") or "nao_apurado", "nao_apurado"),
                    "response_dissonance_direction": _anonymous_category(cut_context.get("response_dissonance_direction") or cut_context.get("responseDissonanceDirection") or "nao_apurado", "nao_apurado"),
                },
                "metrics": {
                    "ipm_avg": cut.get("ipmAvg"),
                    "idm_avg": cut.get("idmAvg"),
                    "dominant_zone": cut.get("dominantZone"),
                    "dominant_theme": _rotulo_da_zona(cut.get("dominantZone")),
                    "emotional_tone": _anonymous_category(cut.get("emotionalTone") or ""),
                    "words_per_minute": cut.get("wordsPerMinute"),
                    "dissonance_count": cut.get("dissonanceCount"),
                    "jitter_proxy_index": cut.get("jitter"),
                    "shimmer_proxy_index": cut.get("shimmer"),
                    "jitter_unit": "internal_proxy_0_1_zcr_scaled",
                    "shimmer_unit": "internal_proxy_0_1_envelope_cv",
                    "spectral_band_context": "voice_modulation_not_eeg",
                    "spectral_delta_0_4": cut.get("spectralDelta0_4"),
                    "spectral_theta_4_8": cut.get("spectralTheta4_8"),
                    "spectral_alpha_8_12": cut.get("spectralAlpha8_12"),
                    "spectral_beta_12_30": cut.get("spectralBeta12_30"),
                    "spectral_gamma_30_80": cut.get("spectralGamma30_80"),
                    "spectral_band_index": cut.get("spectralBandIndex"),
                    "mfcc7_delta": cut.get("mfcc7Delta"),
                    "mfcc9_delta": cut.get("mfcc9Delta"),
                    "mfcc7_delta_delta": cut.get("mfcc7DeltaDelta"),
                    "mfcc9_delta_delta": cut.get("mfcc9DeltaDelta"),
                    "quality_confidence": _cut_confidence(cut),
                },
                "deltas": {
                    "ipm_from_baseline": _delta(cut_ipm, baseline_ipm_ref),
                    "idm_from_baseline": _delta(cut_idm, baseline_idm_ref),
                    "dissonance_from_baseline": _delta(cut_dissonance, baseline_dissonance),
                    "ipm_previous_cut": _delta(cut_ipm, previous_ipm),
                    "idm_previous_cut": _delta(cut_idm, previous_idm),
                    "dissonance_previous_cut": _delta(cut_dissonance, previous_dissonance),
                },
                "bioacoustics": biomarker_snapshot,
                "subharmonics": subharmonic_snapshot,
                "context_links": {
                    "previous_cut_context": previous_context_label,
                    "next_cut_context": next_context_label,
                },
                "quality": {
                    "audio_quality": _anonymous_category(cut_context.get("audio_quality") or cut_context.get("audioQuality") or audio_quality, "nao_informada"),
                    "media_loss_events": _safe_int(cut_context.get("media_loss_events") or cut_context.get("mediaLossEvents") or context.get("media_loss_events") or context.get("mediaLossEvents")),
                    "stt_model": _safe_technical_id(cut_context.get("stt_model") or cut_context.get("sttModel") or OPENAI_TRANSCRIBE_MODEL, OPENAI_TRANSCRIBE_MODEL),
                    "llm_model": _safe_technical_id(cut_context.get("llm_model") or cut_context.get("llmModel") or FROID_EXPLICA_MODEL, FROID_EXPLICA_MODEL),
                    "algorithm_version": _safe_technical_id(cut_context.get("algorithm_version") or cut_context.get("algorithmVersion") or FROID_ALGORITHM_VERSION, FROID_ALGORITHM_VERSION, 80),
                },
            }
            conn.execute(
                """
                UPDATE anonymous_session_cuts SET
                    cut_hash = ?, duration_seconds = ?, relative_position = ?,
                    speech_density = ?, patient_professional_word_ratio = ?,
                    theme_predominant = ?, relevant_dissonances = ?,
                    ipm_delta_after_intervention = ?,
                    idm_delta_after_intervention = ?, dissonance_delta_after_intervention = ?,
                    dominant_zone_shift = ?, emotional_tone_shift = ?, cadence_shift = ?,
                    semantic_coherence_shift = ?, biomarker_snapshot_json = ?,
                    subharmonic_snapshot_json = ?, cut_context_json = ?,
                    jitter_proxy_index = ?, shimmer_proxy_index = ?,
                    jitter_unit = ?, shimmer_unit = ?,
                    previous_cut_context = ?, next_cut_context = ?, response_ipm_direction = ?,
                    response_idm_direction = ?, response_dissonance_direction = ?,
                    metrics_version = ?, weights_version = ?, media_loss_events = ?,
                    theme_deid_reason = ?, transcript_scope = ?
                WHERE session_hash = ? AND cut_index = ?
                """,
                [
                    cut_hash,
                    duration_seconds,
                    relative_position,
                    speech_density,
                    patient_professional_word_ratio,
                    theme_predominant,
                    "",
                    _primeiro_presente(cut_context.get("ipm_delta_after_intervention"), cut_context.get("ipmDeltaAfterIntervention")),
                    _primeiro_presente(cut_context.get("idm_delta_after_intervention"), cut_context.get("idmDeltaAfterIntervention")),
                    _primeiro_presente(cut_context.get("dissonance_delta_after_intervention"), cut_context.get("dissonanceDeltaAfterIntervention")),
                    _anonymous_category(cut_context.get("dominant_zone_shift") or cut_context.get("dominantZoneShift") or "nao_apurado", "nao_apurado"),
                    _anonymous_category(cut_context.get("emotional_tone_shift") or cut_context.get("emotionalToneShift") or "nao_apurado", "nao_apurado"),
                    _anonymous_category(cut_context.get("cadence_shift") or cut_context.get("cadenceShift") or "nao_apurado", "nao_apurado"),
                    _anonymous_category(cut_context.get("semantic_coherence_shift") or cut_context.get("semanticCoherenceShift") or "nao_apurado", "nao_apurado"),
                    _safe_str(json.dumps(biomarker_snapshot, ensure_ascii=False, sort_keys=True), 1200),
                    _safe_str(json.dumps(subharmonic_snapshot, ensure_ascii=False, sort_keys=True), 1200),
                    _safe_str(json.dumps(cut_context_vector, ensure_ascii=False, sort_keys=True), 6000),
                    _medida(cut.get("jitter")),
                    _medida(cut.get("shimmer")),
                    "internal_proxy_0_1_zcr_scaled",
                    "internal_proxy_0_1_envelope_cv",
                    _safe_str(previous_context_label, 240),
                    _safe_str(next_context_label, 240),
                    _anonymous_category(cut_context.get("response_ipm_direction") or cut_context.get("responseIpmDirection") or "nao_apurado", "nao_apurado"),
                    _anonymous_category(cut_context.get("response_idm_direction") or cut_context.get("responseIdmDirection") or "nao_apurado", "nao_apurado"),
                    _anonymous_category(cut_context.get("response_dissonance_direction") or cut_context.get("responseDissonanceDirection") or "nao_apurado", "nao_apurado"),
                    _safe_technical_id(cut_context.get("metrics_version") or cut_context.get("metricsVersion") or context.get("metrics_version") or context.get("metricsVersion") or "froid-metrics-v3", "froid-metrics-v3", 80),
                    _safe_technical_id(cut_context.get("weights_version") or cut_context.get("weightsVersion") or context.get("weights_version") or context.get("weightsVersion") or "froid-weights-v1", "froid-weights-v1", 80),
                    _safe_int(cut_context.get("media_loss_events") or cut_context.get("mediaLossEvents") or context.get("media_loss_events") or context.get("mediaLossEvents")),
                    theme_motivo,
                    transcript_scope,
                    session_hash,
                    index,
                ],
            )
            previous_cut = cut
        conn.execute(
            "DELETE FROM privacy_ingestion_audit WHERE session_hash=?",
            [session_hash],
        )
        conn.execute(
            "INSERT INTO privacy_ingestion_audit VALUES (?, true, 'approved', ?, 'data-froid-privacy-v3')",
            [session_hash, datetime.now(timezone.utc).isoformat()],
        )
        conn.execute("COMMIT")
        transaction_started = False
        conn.close()
    except Exception as exc:
        try:
            if conn is not None:
                if transaction_started:
                    conn.execute("ROLLBACK")
                conn.close()
            if session_hash and os.path.exists(FROID_DUCKDB_PATH):
                import duckdb
                audit_connection = duckdb.connect(database=FROID_DUCKDB_PATH, read_only=False)
                audit_connection.execute(
                    "DELETE FROM privacy_ingestion_audit WHERE session_hash=?",
                    [session_hash],
                )
                audit_connection.execute(
                    "INSERT INTO privacy_ingestion_audit VALUES (?, false, ?, ?, 'data-froid-privacy-v3')",
                    [session_hash, type(exc).__name__, datetime.now(timezone.utc).isoformat()],
                )
                audit_connection.close()
        except Exception:
            LOGGER.exception("Unable to record Data-FROID quarantine event")
        LOGGER.exception("Data-FROID anonymization gate rejected session")


def _attach_metrics_analysis(report: dict) -> dict:
    try:
        report["metricsAnalysis"] = calculate_report_metrics(report)
        report.pop("metricsAnalysisError", None)
    except Exception as exc:
        report["metricsAnalysisError"] = str(exc)
    return report


class ConnectionManager:
    """O socket do profissional vai e volta. A MEDIDA da sessão, não.

    Apurado em 06/09/2026, depois de uma sessão remota de 18 minutos em que o
    profissional via e ouvia o paciente e NENHUM índice do servidor funcionava.

    O defeito estava aqui: `connect` construía um `SessionState` NOVO a cada
    conexão, e `disconnect` apagava a entrada inteira. O estado, porém, é onde
    se acumula tudo o que o dispositivo do PACIENTE alimenta por endpoints
    próprios — a F0 medida do PCM, os biomarcadores vocais, as AUs faciais, o
    buffer rolante de áudio — e, sobretudo, a BASELINE, que exige 60 segundos
    contínuos para travar.

    O painel do profissional reconecta com facilidade: há um watchdog de 8
    segundos que fecha o socket quando o tique não chega, mais qualquer
    oscilação de rede ou aba em segundo plano. Cada reconexão zerava tudo. Se
    ela acontecesse mais de uma vez por minuto — e acontecia —, a baseline
    NUNCA travava, e a sessão inteira corria publicando "sem apuração" com o
    paciente falando normalmente do outro lado.

    A pista que fechou o diagnóstico: o gráfico de IPM do painel mostrava 93 a
    100 enquanto o resto exibia 0%. Aquele número vem de
    `computeLocalIpmFromBioacoustics`, calculado NO NAVEGADOR do profissional a
    partir do áudio WebRTC do paciente — áudio real, presente o tempo todo. O
    contraste entre os dois provava que o sinal chegava e que só o estado do
    servidor estava vazio.

    Agora o estado é indexado pela SESSÃO e sobrevive à troca de socket. O
    portão continua onde estava: o estado só nasce quando o profissional abre a
    sessão, então o dispositivo do paciente não cria estado sozinho.
    """

    # Sessão de atendimento tem teto de 55 minutos na interface. Seis horas dá
    # folga para pausa, reabertura e relatório sem vazar memória para sempre.
    TTL_DO_ESTADO_S = 6 * 3600

    def __init__(self):
        self.active_sessions: Dict[str, Dict] = {}
        # session_id -> {"state": SessionState, "tocado_em": float}
        self.session_states: Dict[str, Dict] = {}

    def _descartar_estados_vencidos(self) -> None:
        limite = time.time() - self.TTL_DO_ESTADO_S
        vencidos = [
            sid
            for sid, registro in self.session_states.items()
            if registro.get("tocado_em", 0) < limite and sid not in self.active_sessions
        ]
        for sid in vencidos:
            self.session_states.pop(sid, None)

    def _estado_da_sessao(self, session_id: str) -> SessionState:
        registro = self.session_states.get(session_id)
        if registro:
            registro["tocado_em"] = time.time()
            return registro["state"]
        self._descartar_estados_vencidos()
        state = SessionState(session_id=session_id)
        self.session_states[session_id] = {"state": state, "tocado_em": time.time()}
        return state

    def state_for(self, session_id: str) -> Optional[SessionState]:
        """O estado da sessão, exista socket aberto ou não.

        É o que os endpoints acústico e facial precisam: durante a janela de
        reconexão do painel — segundos, e várias vezes por sessão — o PCM que o
        paciente continuava enviando era descartado, porque a busca era por
        `active_sessions`. Aqui ele passa a ser absorvido.

        Devolve `None` quando o profissional nunca abriu a sessão, que é a
        recusa que já existia e continua valendo.
        """
        registro = self.session_states.get(session_id)
        if not registro:
            return None
        registro["tocado_em"] = time.time()
        return registro["state"]

    def encerrar_sessao(self, session_id: str) -> None:
        """Libera o estado quando a sessão termina de verdade (relatório salvo)."""
        self.session_states.pop(session_id, None)

    async def connect(self, websocket: WebSocket, session_id: str) -> str:
        await websocket.accept()
        connection_id = secrets.token_urlsafe(12)
        self.active_sessions[session_id] = {
            "connection_id": connection_id,
            "ws": websocket,
            # REAPROVEITA. Construir um `SessionState` novo aqui era o defeito:
            # jogava fora a baseline e todos os marcadores que o dispositivo do
            # paciente já tinha alimentado.
            "state": self._estado_da_sessao(session_id),
        }
        return connection_id

    def is_current(self, session_id: str, connection_id: str) -> bool:
        entry = self.active_sessions.get(session_id)
        return bool(entry and entry.get("connection_id") == connection_id)

    def disconnect(self, session_id: str, connection_id: str | None = None):
        entry = self.active_sessions.get(session_id)
        if entry and (connection_id is None or entry.get("connection_id") == connection_id):
            # Sai o SOCKET. O estado da sessão fica, e é reencontrado na
            # reconexão — que é justamente o que não acontecia.
            del self.active_sessions[session_id]

    async def broadcast_payload(self, session_id: str, payload: dict):
        if session_id in self.active_sessions:
            try:
                await self.active_sessions[session_id]["ws"].send_json(payload)
                return True
            except Exception:
                STREAM_LOGGER.exception("Falha ao enviar análise da sessão %s", session_id)
        return False

manager = ConnectionManager()


class RtcSignalManager:
    def __init__(self):
        self.rooms: Dict[str, Dict[str, WebSocket]] = {}

    async def connect(self, websocket: WebSocket, session_id: str, role: str):
        await websocket.accept()
        room = self.rooms.setdefault(session_id, {})
        old_socket = room.get(role)
        if old_socket and old_socket is not websocket:
            try:
                await old_socket.close(code=4000)
            except Exception:
                pass
        room[role] = websocket
        peer_role = "patient" if role == "professional" else "professional"
        peer_socket = room.get(peer_role)
        await websocket.send_json(
            {
                "type": "signal-ready",
                "role": role,
                "peer_connected": bool(peer_socket),
            }
        )
        if peer_socket:
            await self._safe_send(
                peer_socket,
                {"type": "peer-joined", "role": role},
            )

    def disconnect(self, session_id: str, role: str, websocket: WebSocket):
        room = self.rooms.get(session_id)
        if not room or room.get(role) is not websocket:
            return None
        del room[role]
        peer_role = "patient" if role == "professional" else "professional"
        peer_socket = room.get(peer_role)
        if not room:
            self.rooms.pop(session_id, None)
        return peer_socket

    def role_connected(self, session_id: str, role: str) -> bool:
        return bool((self.rooms.get(session_id) or {}).get(role))

    async def relay(self, session_id: str, role: str, message: dict):
        room = self.rooms.get(session_id) or {}
        peer_role = "patient" if role == "professional" else "professional"
        peer_socket = room.get(peer_role)
        if not peer_socket:
            own_socket = room.get(role)
            if own_socket:
                await self._safe_send(own_socket, {"type": "peer-waiting"})
            return
        payload = dict(message or {})
        payload["from"] = role
        if await self._safe_send(peer_socket, payload):
            return
        if room.get(peer_role) is peer_socket:
            del room[peer_role]
        own_socket = room.get(role)
        if own_socket:
            await self._safe_send(own_socket, {"type": "peer-waiting"})

    async def _safe_send(self, websocket: WebSocket, payload: dict):
        try:
            await websocket.send_json(payload)
            return True
        except Exception:
            return False


rtc_signals = RtcSignalManager()


@app.get("/api/rtc/config")
async def rtc_configuration(
    request: Request,
    session_id: str = "",
    invite: str = "",
):
    professional = _current_user_from_request(request)
    invite_record = SESSION_INVITES.get(invite) if invite else None
    patient_authorized = bool(
        invite_record
        and invite_record.get("status") == "accepted"
        and str(invite_record.get("session_id") or "") == session_id
    )
    professional_authorized = bool(
        professional
        and session_id
        and _normalize_email(SESSION_OWNERS.get(session_id) or "")
        == _normalize_email(professional.get("email") or "")
    )
    if not patient_authorized and not professional_authorized:
        raise HTTPException(status_code=401, detail="acesso RTC não autorizado")
    ice_servers: list[dict[str, Any]] = [
        {"urls": ["stun:stun.l.google.com:19302"]}
    ]
    expires_at = 0
    if FROID_TURN_URLS and FROID_TURN_SECRET:
        expires_at = int(time.time()) + FROID_TURN_CREDENTIAL_TTL_SECONDS
        username = f"{expires_at}:{secrets.token_urlsafe(8)}"
        credential = base64.b64encode(
            hmac.new(
                FROID_TURN_SECRET.encode("utf-8"),
                username.encode("utf-8"),
                hashlib.sha1,
            ).digest()
        ).decode("ascii")
        ice_servers.append(
            {
                "urls": FROID_TURN_URLS,
                "username": username,
                "credential": credential,
                "credentialType": "password",
            }
        )
    return JSONResponse(
        content={
            "iceServers": ice_servers,
            "iceTransportPolicy": (
                FROID_ICE_TRANSPORT_POLICY
                if FROID_TURN_URLS and FROID_TURN_SECRET
                else "all"
            ),
            "turnConfigured": bool(FROID_TURN_URLS and FROID_TURN_SECRET),
            "credentialExpiresAt": expires_at,
        },
        headers={"Cache-Control": "no-store, max-age=0"},
    )


def _decode_audio_bytes(body: dict):
    for key in ("audio_bytes", "audio", "audio_chunk", "file"):
        value = body.get(key)
        if isinstance(value, bytes):
            return value
        if isinstance(value, str) and value:
            try:
                return base64.b64decode(value, validate=True)
            except Exception:
                return None
    if isinstance(body.get("audio_base64"), str) and body.get("audio_base64"):
        try:
            return base64.b64decode(body["audio_base64"], validate=True)
        except Exception:
            return None
    if isinstance(body.get("audio_chunks"), list):
        chunks = []
        for chunk in body["audio_chunks"]:
            if isinstance(chunk, str):
                try:
                    chunks.append(base64.b64decode(chunk, validate=True))
                except Exception:
                    continue
            elif isinstance(chunk, bytes):
                chunks.append(chunk)
        if chunks:
            return b"".join(chunks)
    return None


def _audio_filename(body: dict) -> str:
    filename = (body.get("filename") or "").strip()
    if filename and "." in filename and "/" not in filename and "\\" not in filename:
        return filename

    mime_type = (body.get("mime_type") or "").lower()
    if "mp4" in mime_type or "m4a" in mime_type:
        ext = "m4a"
    elif "mpeg" in mime_type or "mp3" in mime_type:
        ext = "mp3"
    elif "wav" in mime_type:
        ext = "wav"
    elif "ogg" in mime_type:
        ext = "ogg"
    else:
        ext = "webm"
    return f"froid-session.{ext}"


def _limit_words(text: str, max_words: int) -> str:
    return " ".join(str(text or "").split()[:max_words]).strip()


def _transcribe_sync(
    audio_bytes: bytes,
    filename: str,
    prompt: str = "",
    spoken_locale: str = "pt-BR",
) -> str:
    from openai import OpenAI

    client = OpenAI(api_key=OPENAI_API_KEY)
    audio_file = io.BytesIO(audio_bytes)
    audio_file.name = filename
    kwargs = {
        "model": OPENAI_TRANSCRIBE_MODEL,
        "file": audio_file,
        "language": session_language(spoken_locale).provider_language,
        "response_format": "json",
        "temperature": 0,
    }
    if prompt:
        kwargs["prompt"] = prompt
    response = client.audio.transcriptions.create(**kwargs)
    if isinstance(response, str):
        return response.strip()
    if isinstance(response, dict):
        return str(response.get("text") or "").strip()
    text = getattr(response, "text", None)
    return text.strip() if isinstance(text, str) else ""


def _parse_json_object(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end >= start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_session_event(event_type: str, invite: dict, extra: dict | None = None) -> dict:
    global SESSION_EVENT_COUNTER
    SESSION_EVENT_COUNTER += 1
    event = {
        "id": SESSION_EVENT_COUNTER,
        "type": event_type,
        "session_id": invite.get("session_id"),
        "invite_id": invite.get("id"),
        "professional_email": _normalize_email(invite.get("professional_email") or ""),
        "organization_id": _invite_organization_id(invite),
        "patient_name": invite.get("patient_name"),
        "patient_known": bool(invite.get("patient_known")),
        "created_at": _utc_now_iso(),
    }
    if extra:
        event.update(extra)
    SESSION_EVENTS.append(event)
    if len(SESSION_EVENTS) > 500:
        del SESSION_EVENTS[: len(SESSION_EVENTS) - 500]
    _save_identity_state()
    return event


def _digits_only(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _normalize_email(value: str) -> str:
    return str(value or "").strip().lower()


def _password_hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256",
        str(password or "").encode("utf-8"),
        str(salt or "").encode("utf-8"),
        120_000,
    ).hex()


def _set_patient_password(patient: dict, password: str) -> None:
    salt = secrets.token_hex(16)
    patient["password_salt"] = salt
    patient["password_hash"] = _password_hash(password, salt)
    patient["password_set_at"] = _utc_now_iso()


def _verify_patient_password(patient: dict, password: str) -> bool:
    if not isinstance(patient, dict):
        return False
    salt = str(patient.get("password_salt") or "")
    expected = str(patient.get("password_hash") or "")
    if not salt or not expected or not password:
        return False
    return secrets.compare_digest(_password_hash(password, salt), expected)


def _issue_patient_portal_session(
    patient: dict, auth_provider: str = "password"
) -> dict:
    token = secrets.token_urlsafe(32)
    patient_session = {
        **_patient_public_identity(patient),
        "role": "patient",
        "_auth_provider": str(auth_provider or "password"),
        "issued_at": _utc_now_iso(),
        "_session_expires_at": datetime.now(timezone.utc).timestamp()
        + FROID_PATIENT_SESSION_TTL_SECONDS,
    }
    PATIENT_PORTAL_SESSIONS[token] = patient_session
    return {"token": token, "patient": _patient_public_identity(patient_session)}


def _patient_contact_key(email: str = "", phone: str = "") -> str:
    normalized_email = _normalize_email(email)
    normalized_phone = _digits_only(phone)
    if normalized_email:
        return f"email:{normalized_email}"
    if normalized_phone:
        return f"phone:{normalized_phone}"
    return ""


def _public_invite_url(base_url: str, token: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        base = os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")
    if not base.endswith("/app"):
        base = f"{base}/app"
    return f"{base}/#/convite/{token}"


def _public_patient_session_url(base_url: str, session_id: str, token: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        base = os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")
    if not base.endswith("/app"):
        base = f"{base}/app"
    return f"{base}/#/paciente/sessao/{session_id}?invite={token}"


def _consent_hash(payload: dict) -> str:
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _legal_audit_key_configured() -> bool:
    return len(FROID_LEGAL_AUDIT_HMAC_KEY.encode("utf-8")) >= 32


def _legal_hmac(value: str) -> str:
    if not _legal_audit_key_configured():
        return ""
    return hmac.new(
        FROID_LEGAL_AUDIT_HMAC_KEY.encode("utf-8"),
        str(value or "").encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _legal_request_fingerprint(request: Request) -> str:
    remote = request.client.host if request.client else ""
    agent = request.headers.get("user-agent", "")[:1000]
    return _legal_hmac(f"{remote}|{agent}")


def _normalize_legal_jurisdiction(value: object) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or ""))
    normalized = "".join(character for character in normalized if not unicodedata.combining(character))
    token = normalized.strip().lower().replace("_", "-")
    if token in {"es", "es-es", "esp", "espanha", "espana", "spain"}:
        return "ES"
    if token in {"fr", "fr-fr", "franca", "france"}:
        return "FR"
    if token in {"us", "en-us", "usa", "estados unidos", "united states", "united states of america"}:
        return "US"
    return "BR"


def _legal_acceptance_required(jurisdiction: object) -> bool:
    return FROID_LEGAL_ACCEPTANCE_REQUIRED_BY_JURISDICTION.get(
        _normalize_legal_jurisdiction(jurisdiction),
        False,
    )


def _validated_legal_acceptances(
    payload: object, account_type: str, *, required: bool
) -> dict[str, dict]:
    submitted = payload if isinstance(payload, dict) else {}
    catalog = public_legal_catalog()
    if required and not (
        catalog["supplier"].get("configured")
        and _legal_audit_key_configured()
        and TENANT_STORE.enabled
    ):
        raise HTTPException(
            status_code=503,
            detail="configuração jurídica do fornecedor incompleta",
        )
    documents = catalog["documents"]
    accepted: dict[str, dict] = {}
    for key in required_document_keys(account_type):
        candidate = submitted.get(key) if isinstance(submitted.get(key), dict) else {}
        document = documents[key]
        valid = (
            candidate.get("accepted") is True
            and candidate.get("version") == document["version"]
            and candidate.get("sha256") == document["sha256"]
        )
        if required and not valid:
            raise HTTPException(
                status_code=428,
                detail=f"aceite jurídico atual obrigatório: {key}",
            )
        if valid:
            accepted[key] = {
                "version": document["version"],
                "sha256": document["sha256"],
                "accepted_at": _utc_now_iso(),
            }
    return accepted


def _legal_subject_kind(account_type: str) -> str:
    """A natureza do sujeito, como o livro de aceites a registra.

    A coluna aceita 'professional', 'organization' ou 'patient' por CHECK do
    banco (migration 009). A empresa contratante do NR-1 nao tem valor proprio
    ali e entra como 'professional' desde o primeiro cadastro dela, em
    22/08/2026 — rotulo errado, e conhecido.

    Nao e corrigido aqui porque corrigi-lo exige ALTER na CHECK de uma tabela
    append-only que ja guarda aceites reais, e essa e decisao do dono, nao
    efeito colateral de outra tarefa. O que o rotulo NAO faz e mudar resultado:
    o comprovante recupera por subject_reference_hash, e nenhuma leitura filtra
    por esta coluna. Registrado numa funcao so para parar de existir em tres
    copias — que e como um rotulo errado vira dois rotulos errados diferentes.
    """
    return "organization" if account_type == "organization" else "professional"


def _legal_renewal_context(account_type: str) -> str:
    """O rotulo do ato. O comprovante o imprime, entao ele precisa ser verdade."""
    if account_type == "nr1_company":
        return "nr1_company_legal_renewal"
    return "professional_legal_renewal"


def _record_legal_renewal(
    *, request: Request, body: object, email: str, profile: dict,
    organization_id: str,
) -> dict:
    """Grava o aceite dos documentos VIGENTES e atualiza o perfil.

    Uma implementacao para os dois caminhos — o do profissional e o da
    organizacao. Duas copias da mesma regra divergem, e a que divergisse aqui
    gravaria aceite com o hash de um catalogo e deixaria o perfil apontando
    para outro: o comprovante ficaria certo e o acesso errado, ou o contrario.
    """
    submitted = body if isinstance(body, dict) else {}
    account_type = str(profile.get("account_type") or "individual")
    legal_acceptances = _validated_legal_acceptances(
        submitted.get("legal_acceptances"),
        account_type,
        required=True,
    )
    _record_legal_documents(
        request=request,
        subject_reference=email,
        subject_kind=_legal_subject_kind(account_type),
        organization_id=organization_id,
        acceptances=legal_acceptances,
        context=_legal_renewal_context(account_type),
    )
    profile["legal_acceptances"] = legal_acceptances
    profile["updated_at"] = _utc_now_iso()
    PROFESSIONAL_PROFILES[email] = profile
    _save_identity_state()
    return {"status": "accepted", "legal_acceptances": legal_acceptances}


def _record_legal_documents(
    *, request: Request, subject_reference: str, subject_kind: str,
    organization_id: str, acceptances: dict[str, dict], context: str,
    commercial_snapshot: Optional[dict] = None,
) -> None:
    subject_hash = _legal_hmac(subject_reference)
    if not subject_hash:
        # `_legal_hmac` devolve vazio quando FROID_LEGAL_AUDIT_HMAC_KEY tem
        # menos de 32 bytes. Sair em silencio aqui gravava o cadastro com
        # sucesso e o aceite em lugar nenhum: a pessoa marca a caixa, a tela
        # confirma, e nao existe prova de que marcou. E o defeito que so
        # aparece quando alguem pede o comprovante — meses depois, e do lado
        # errado de uma discussao.
        #
        # /ready ja publica `legal_audit_hmac_configured`; o que faltava era o
        # caminho de gravacao recusar em vez de seguir.
        raise HTTPException(
            status_code=503,
            detail=(
                "registro de aceite indisponivel: FROID_LEGAL_AUDIT_HMAC_KEY "
                "precisa ter ao menos 32 bytes no servidor. O cadastro nao foi "
                "concluido para nao produzir contratacao sem prova de aceite."
            ),
        )
    fingerprint = _legal_request_fingerprint(request)
    for key, acceptance in acceptances.items():
        TENANT_STORE.record_legal_acceptance(
            organization_id=organization_id,
            subject_kind=subject_kind,
            subject_reference_hash=subject_hash,
            document_key=key,
            document_version=str(acceptance.get("version") or ""),
            document_sha256=str(acceptance.get("sha256") or ""),
            acceptance_context=context,
            commercial_snapshot=commercial_snapshot or {},
            request_fingerprint_hash=fingerprint,
            accepted_at=str(acceptance.get("accepted_at") or ""),
        )


def _patient_consent_preferences(patient: dict) -> dict:
    preferences = patient.get("consent_preferences")
    if isinstance(preferences, dict) and preferences:
        return dict(preferences)
    patient_id = str(patient.get("id") or "")
    for entry in reversed(CONSENT_LEDGER):
        if str(entry.get("patient_id") or "") == patient_id:
            consent = entry.get("consent")
            if isinstance(consent, dict) and consent:
                return dict(consent)
    return {}


def _parse_money_cents(value) -> int:
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(round(value * 100)))
    text = str(value or "").strip()
    if not text:
        return 0
    text = text.replace("R$", "").replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return max(0, int(round(float(text) * 100)))
    except Exception:
        return 0


def _format_brl(cents: int, currency: str = "brl") -> str:
    cents = max(0, int(cents or 0))
    reais = cents // 100
    centavos = cents % 100
    if str(currency or "").lower() == "usd":
        return f"US$ {reais}.{centavos:02d}"
    if str(currency or "").lower() == "eur":
        return f"€ {reais},{centavos:02d}"
    if str(currency or "").lower() == "cny":
        return f"CNY {reais}.{centavos:02d}"
    return f"R$ {reais},{centavos:02d}"


def _normalize_stripe_currency(value: Any) -> str:
    currency = str(value or "").strip().lower()
    return currency if currency in SUPPORTED_BILLING_CURRENCIES else ""


def _commercial_order_snapshot(
    package_code: str,
    package: dict,
    currency: str,
    commercial_price: dict,
    auto_replenish: bool,
) -> dict:
    return {
        "package_code": package_code,
        "plan_code": str(package["plan_code"]),
        "sessions": int(package["sessions"]),
        "currency": currency,
        "unit_amount_minor": int(commercial_price["unit_amount_minor"]),
        "total_amount_minor": int(commercial_price["total_amount_minor"]),
        "auto_replenish": bool(auto_replenish),
    }


def _commercial_order_sha256(snapshot: dict) -> str:
    return hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_checkout_legal_metadata(
    metadata: dict,
    *,
    package_code: str,
    package: dict,
    currency: str,
    commercial_price: dict,
    auto_replenish: bool,
) -> None:
    if metadata.get("legal_acceptance_required") != "true":
        return
    expected_snapshot = _commercial_order_snapshot(
        package_code, package, currency, commercial_price, auto_replenish
    )
    if (
        metadata.get("legal_terms_version") != LEGAL_DOCUMENT_VERSION
        or not hmac.compare_digest(
            str(metadata.get("order_sha256") or ""),
            _commercial_order_sha256(expected_snapshot),
        )
    ):
        raise HTTPException(
            status_code=409,
            detail="evidência jurídica do checkout não confere",
        )


def _plan_amount_for_currency(plan: dict, currency: str) -> int:
    prices = plan.get("prices") if isinstance(plan.get("prices"), dict) else {}
    normalized = _normalize_stripe_currency(currency) or _normalize_stripe_currency(plan.get("currency")) or "usd"
    if normalized in prices:
        return max(0, _local_int(prices.get(normalized)))
    return max(0, _local_int(plan.get("amount_cents")))


def _plan_public(plan: dict, currency: str = "") -> dict:
    normalized = _normalize_stripe_currency(currency) or _normalize_stripe_currency(plan.get("currency")) or "usd"
    amount_cents = _plan_amount_for_currency(plan, normalized)
    return {
        **plan,
        "currency": normalized,
        "amount_cents": amount_cents,
        "amount_brl": _format_brl(amount_cents, normalized),
    }


FROID_ACCESS_PLANS = {
    "single_session": {
        "id": "single_session",
        "name": "Sessao avulsa FROID",
        "description": "Credito individual para uma sessao FROID.",
        "session_credits": 1,
        "amount_cents": 0,
        "prices": {"usd": 0, "eur": 0, "brl": 0},
        "currency": "usd",
    },
    "professional_pack_25": {
        "id": "professional_pack_25",
        "name": "Pacote profissional 25 sessoes",
        "description": "Pacote mensal com 25 sessoes FROID.",
        "session_credits": 25,
        "amount_cents": 150,
        "prices": {"usd": 150, "eur": 150, "brl": 800},
        "currency": "usd",
    },
    "developer_pack_25": {
        "id": "developer_pack_25",
        "name": "Pacote desenvolvedor 25 sessoes",
        "description": "Pacote tecnico de desenvolvimento e testes com 25 sessoes.",
        "session_credits": 25,
        "amount_cents": 250,
        "prices": {"usd": 250, "eur": 250, "brl": 1300},
        "currency": "usd",
    },
}


def _apply_session_credit_purchase(
    email: str,
    plan_id: str,
    purchase_type: str,
    contracted_sessions: int,
    bonus_sessions: int,
    total_sessions: int,
    unit_amount_cents: int,
    package_total_cents: int,
    status: str,
    checkout_session_id: str = "",
) -> dict:
    owner_email = _normalize_email(email)
    if not owner_email:
        return {}
    profile = PROFESSIONAL_PROFILES.get(owner_email)
    if not isinstance(profile, dict):
        return {}
    purchases = profile.get("session_credit_purchases")
    if not isinstance(purchases, list):
        purchases = []
    if checkout_session_id and any(
        str(item.get("checkout_session_id") or "") == checkout_session_id
        for item in purchases
        if isinstance(item, dict)
    ):
        return profile

    current_total = max(0, _local_int(profile.get("total_sessions")))
    current_contracted = max(0, _local_int(profile.get("contracted_sessions")))
    current_bonus = max(0, _local_int(profile.get("bonus_sessions")))
    total_sessions = max(0, _local_int(total_sessions))
    contracted_sessions = max(0, _local_int(contracted_sessions))
    bonus_sessions = max(0, _local_int(bonus_sessions))
    if purchase_type == "add_sessions":
        profile["contracted_sessions"] = current_contracted + contracted_sessions
        profile["bonus_sessions"] = current_bonus + bonus_sessions
        profile["total_sessions"] = current_total + total_sessions
        profile["remaining_sessions"] = max(
            0,
            _local_int(profile.get("remaining_sessions")) + total_sessions,
        )
        # Sessoes entregues sem credito sao cobradas destes creditos novos.
        settled_sessions = _settle_pending_sessions(profile, already_deducted=False)
    else:
        profile["contracted_sessions"] = contracted_sessions
        profile["bonus_sessions"] = bonus_sessions
        profile["total_sessions"] = total_sessions
        profile["remaining_sessions"] = max(
            0,
            total_sessions - max(0, _local_int(profile.get("used_sessions"))),
        )
        # (total - usadas) ja desconta as pendentes: so registra a quitacao.
        settled_sessions = _settle_pending_sessions(profile, already_deducted=True)
    profile["selected_plan"] = plan_id
    profile["session_unit_amount_cents"] = max(0, _local_int(unit_amount_cents))
    profile["package_total_cents"] = max(0, _local_int(package_total_cents))
    profile["payment_status"] = status
    profile["updated_at"] = _utc_now_iso()
    purchases.append(
        {
            "id": f"purchase-{uuid.uuid4().hex[:12]}",
            "plan_id": plan_id,
            "purchase_type": purchase_type,
            "contracted_sessions": contracted_sessions,
            "bonus_sessions": bonus_sessions,
            "total_sessions": total_sessions,
            "package_total_cents": max(0, _local_int(package_total_cents)),
            "status": status,
            "checkout_session_id": checkout_session_id,
            "settled_pending_sessions": settled_sessions,
            "created_at": _utc_now_iso(),
        }
    )
    profile["session_credit_purchases"] = purchases[-200:]
    PROFESSIONAL_PROFILES[owner_email] = profile
    _save_identity_state()
    return profile


def _public_app_base_url(base_url: str = "") -> str:
    base = str(base_url or "").strip().rstrip("/")
    if base:
        return base
    return os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")


def _public_google_calendar_redirect_uri(base_url: str = "") -> str:
    return f"{_public_app_base_url(base_url)}/api/google-calendar/callback"


def _current_user_from_request(request: Request) -> Optional[dict]:
    auth_header = request.headers.get("authorization", "")
    token = (
        auth_header.replace("Bearer ", "", 1).strip()
        if auth_header.startswith("Bearer ")
        else ""
    )
    if not token:
        return None
    return _session_user_for_token(token)


def _session_user_for_token(token: str) -> Optional[dict]:
    """O profissional dono deste token, ou None se a sessao nao vale mais.

    A JANELA E DESLIZANTE, e nao um prazo fixo desde o login.

    Ate 20/09/2026 `_session_expires_at` era escrito uma unica vez, na emissao
    do token, e nada o renovava: a sessao de trabalho morria
    FROID_SESSION_TOKEN_TTL_SECONDS depois do login, em uso ou nao. Num
    atendimento real daquele dia o prazo venceu no meio da consulta. A chamada
    continuou — ela e ponto a ponto —, mas o canal de analise passou a ser
    recusado, as medicoes pararam, e no fim o relatorio nao pode ser arquivado:
    "nao autenticado", com um paciente do outro lado.

    Nada avisava, e nada podia avisar: o prazo nao aparece em lugar nenhum da
    tela, e o painel nao le o `expires_in` que o login devolve.

    Agora o prazo conta a partir do ULTIMO uso. Quem esta trabalhando nao e
    interrompido; quem largou a aba aberta continua expirando no mesmo tempo de
    inatividade de antes. Nenhuma janela foi alargada — o que mudou e de onde
    ela e contada.
    """
    if not token:
        return None
    user = SESSION_USERS.get(token)
    if not isinstance(user, dict):
        return None
    agora = datetime.now(timezone.utc).timestamp()
    if float(user.get("_session_expires_at") or 0) <= agora:
        SESSION_USERS.pop(token, None)
        return None
    user["_session_expires_at"] = agora + FROID_SESSION_TOKEN_TTL_SECONDS
    return user


def _require_current_user(request: Request) -> dict:
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    return user


def _legacy_tenant_context(email: str) -> dict:
    normalized_email = _normalize_email(email)
    organization_id = stable_uuid("organization", normalized_email)
    user_id = stable_uuid("user", normalized_email)
    membership_id = stable_uuid("membership", organization_id, user_id)
    profile = PROFESSIONAL_PROFILES.get(normalized_email) or {}
    return {
        "organization_id": str(organization_id),
        "organization_name": str(
            profile.get("organization_name")
            or profile.get("owner_name")
            or normalized_email
        ),
        "membership_id": str(membership_id),
        "user_id": str(user_id),
        "status": "active",
        "roles": ["owner", "professional"],
        "organization_type": "legacy",
        "legacy_fallback": True,
    }


def _tenant_contexts_for_email(email: str) -> list[dict]:
    normalized_email = _normalize_email(email)
    if not normalized_email:
        return []
    if TENANT_STORE.enabled:
        try:
            contexts = TENANT_STORE.access_contexts(normalized_email)
            if contexts:
                return contexts
        except Exception:
            LOGGER.exception("Unable to load tenant access contexts")
            if FROID_TENANT_AUTHORIZATION_MODE == "enforce":
                return []
    if FROID_TENANT_AUTHORIZATION_MODE == "enforce":
        return []
    return [_legacy_tenant_context(normalized_email)]


def _tenant_authorization_mode_for(organization_id: str) -> str:
    if FROID_TENANT_AUTHORIZATION_MODE != "enforce":
        return FROID_TENANT_AUTHORIZATION_MODE
    return (
        "enforce"
        if str(organization_id or "") in FROID_TENANT_ENFORCEMENT_ORGANIZATIONS
        else "observe"
    )


def _shared_credit_mode_for(organization_id: str) -> str:
    if FROID_SHARED_CREDITS_MODE != "enforce":
        return FROID_SHARED_CREDITS_MODE
    return (
        "enforce"
        if str(organization_id or "") in FROID_SHARED_CREDITS_ORGANIZATIONS
        else "observe"
    )


def _attach_tenant_contexts(user: dict) -> dict:
    enriched = dict(user or {})
    contexts = _tenant_contexts_for_email(enriched.get("email") or "")
    active_id = str(enriched.get("active_organization_id") or "")
    if not any(item.get("organization_id") == active_id for item in contexts):
        active_id = str((contexts[0] if contexts else {}).get("organization_id") or "")
    enriched["organizations"] = [
        {
            **context,
            "authorization_mode": _tenant_authorization_mode_for(
                context.get("organization_id") or ""
            ),
        }
        for context in contexts
    ]
    enriched["active_organization_id"] = active_id
    enriched["tenant_authorization_mode"] = FROID_TENANT_AUTHORIZATION_MODE
    return enriched


def _tenant_context_from_request(request: Request) -> Optional[AccessContext]:
    user = _require_current_user(request)
    contexts = user.get("organizations")
    # Memberships and roles are security state, not durable session claims.
    # Refresh from PostgreSQL so revocation/offboarding takes effect immediately.
    if TENANT_STORE.enabled:
        refreshed = _attach_tenant_contexts(user)
        user.update(refreshed)
        contexts = refreshed.get("organizations") or []
    elif not isinstance(contexts, list) or not contexts:
        refreshed = _attach_tenant_contexts(user)
        user.update(refreshed)
        contexts = refreshed.get("organizations") or []
    requested_id = str(
        request.headers.get("x-froid-organization-id")
        or user.get("active_organization_id")
        or ""
    )
    selected = next(
        (
            item
            for item in contexts
            if isinstance(item, dict)
            and str(item.get("organization_id") or "") == requested_id
        ),
        None,
    )
    if selected is None and len(contexts) == 1 and isinstance(contexts[0], dict):
        selected = contexts[0]
    if selected is None:
        return None
    return AccessContext.create(
        organization_id=selected.get("organization_id") or "",
        membership_id=selected.get("membership_id") or "",
        user_id=selected.get("user_id") or "",
        roles=selected.get("roles") or [],
        status=selected.get("status") or "",
        organization_type=selected.get("organization_type") or "clinic",
    )


def _audit_context_from_session(user: Optional[dict]) -> Optional[dict]:
    """Read non-sensitive audit identifiers without trusting them for access."""
    if not isinstance(user, dict):
        return None
    contexts = user.get("organizations")
    if not isinstance(contexts, list):
        return None
    active_id = str(user.get("active_organization_id") or "")
    selected = next(
        (
            item
            for item in contexts
            if isinstance(item, dict)
            and str(item.get("organization_id") or "") == active_id
        ),
        contexts[0] if len(contexts) == 1 and isinstance(contexts[0], dict) else None,
    )
    return selected if isinstance(selected, dict) else None


@app.middleware("http")
async def security_audit_middleware(request: Request, call_next):
    """Correlate every HTTP action without copying clinical or secret payloads."""
    started = time.perf_counter()
    supplied_request_id = str(request.headers.get("x-request-id") or "").strip()
    request_id = (
        supplied_request_id
        if re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", supplied_request_id)
        else uuid.uuid4().hex
    )
    user = _current_user_from_request(request)
    audit_context = _audit_context_from_session(user)
    response = None
    status_code = 500
    try:
        approval_exempt = (
            "/api/auth/",
            "/api/legal/",
            "/api/professional/profile",
            "/api/professional/legal-acceptances",
            "/api/subscriptions/",
            "/api/billing/",
        )
        approval = (
            _professional_access_status(user.get("email") or "")
            if isinstance(user, dict)
            else {}
        )
        if (
            user
            and request.url.path.startswith("/api/")
            and not _is_admin_email(user.get("email") or "")
            and not any(request.url.path.startswith(prefix) for prefix in approval_exempt)
            and approval.get("access_blocked")
        ):
            status_code = 403
            # A mensagem diz o que aconteceu e o que fazer.
            #
            # Ate 09/09/2026 este 403 significava "espere a liberação" e era o
            # caminho normal de todo cadastro novo. Não é mais: agora ele só
            # ocorre sobre conta cortada por decisão administrativa, e dizer
            # "aguardando aprovação" a quem foi suspenso manda a pessoa esperar
            # uma coisa que não vai chegar sozinha.
            response = JSONResponse(
                status_code=403,
                content={
                    "detail": (
                        "acesso suspenso pelo FROID. Escreva para "
                        f"{FROID_TRIAL_CONTACT_EMAIL} para regularizar."
                        if approval.get("access_block_status") == "suspended"
                        else "cadastro recusado pelo FROID. Escreva para "
                        f"{FROID_TRIAL_CONTACT_EMAIL}."
                    ),
                    "access_blocked": True,
                    "access_block_status": approval.get("access_block_status") or "",
                    "account_type": approval.get("account_type") or "",
                },
            )
            response.headers["x-request-id"] = request_id
            return response
        response = await call_next(request)
        status_code = int(response.status_code)
        response.headers["x-request-id"] = request_id
        return response
    finally:
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        route = request.scope.get("route")
        route_template = str(getattr(route, "path", "") or "unmatched")[:300]
        outcome = (
            "success" if status_code < 400
            else "denied" if status_code in {401, 402, 403}
            else "error"
        )
        event = {
            "event": "froid.http_audit",
            "request_id": request_id,
            "method": request.method,
            "route": route_template,
            "status_code": status_code,
            "outcome": outcome,
            "duration_ms": elapsed_ms,
            "organization_id": str((audit_context or {}).get("organization_id") or ""),
            "actor_user_id": str((audit_context or {}).get("user_id") or ""),
        }
        AUDIT_LOGGER.info(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        if audit_context and TENANT_STORE.enabled:
            try:
                await asyncio.to_thread(
                    TENANT_STORE.record_access_audit,
                    organization_id=str(audit_context.get("organization_id") or ""),
                    actor_user_id=str(audit_context.get("user_id") or ""),
                    action=f"http.{request.method.lower()}",
                    resource_type="api_route",
                    resource_id=route_template,
                    outcome=outcome,
                    metadata={
                        "request_id": request_id,
                        "status_code": status_code,
                        "duration_ms": elapsed_ms,
                    },
                )
            except Exception:
                LOGGER.exception(
                    "Unable to persist HTTP audit event request_id=%s", request_id
                )


# A GUARDA DOCUMENTAL SOBREVIVE AO FIM DO PLANO.
#
# Ate 12/09/2026 este portao era CEGO: `_authorize_tenant_request` o chamava na
# primeira linha, antes de saber o que estava sendo pedido, e plano vencido
# devolvia 402 para tudo — inclusive para LER a sessao que o profissional ja
# tinha realizado e pela qual ja havia pago.
#
# Prender prontuario por inadimplencia nao e alavanca comercial: a obrigacao de
# guarda documental e do PROFISSIONAL perante o conselho dele, e ela nao some
# porque a fatura atrasou. O que se bloqueia e consumo novo; o que ja foi
# produzido continua legivel pelo tempo necessario a retirada.
#
# Decisao do dono em 12/09/2026: noventa dias contados do fim do periodo pago.
LEITURA_APOS_ENCERRAMENTO_DIAS = 90

# O QUE A JANELA ABRE — e por que sao exatamente estes dois nomes.
#
# Os nomes aqui sao os da ACAO PEDIDA que chega a `decide()`, e nao os das
# CONCESSOES que os papeis carregam. A distincao derrubaria esta lista em
# silencio: um papel carrega `reports.read_all`/`reports.read_assigned`, mas o
# que a rota pede e `reports.read`. Escrever a concessao aqui nao casaria com
# pedido nenhum, a janela nunca abriria, e nada acusaria erro.
#
#   organization.read -> `_accessible_session_reports`, a listagem dos
#       relatorios, e a leitura dos comprovantes de aceite.
#   reports.read      -> GET do relatorio, das metricas e do patient-release.
#
# Fora da lista, e portanto ainda bloqueados: `reports.write` (relatorio novo),
# `reports.update` (nota clinica, liberacao ao paciente), `reports.delete` e
# `audit.read`. E tudo que passa por `_require_professional_feature_access` —
# sessao, transcricao, insights, agenda e o FROID Explica — continua fechado
# porque aquele portao nao informa permissao nenhuma e cai no default vazio.
#
# Nao ha rota de EXPORTACAO do profissional para liberar: o download e montado
# no navegador (`report-pdf.ts` -> `buildProfessionalReport`/`openPrintable`) a
# partir do relatorio ja lido. Abrir a leitura abre a extracao; a unica rota de
# export do servidor, `/api/patient-portal/privacy/export`, e do paciente.
#
# Alem da acao, a janela exige o VERBO GET. Sem isso ela se apoiaria na boa
# vontade do vocabulario: `organization.read` tambem chega ao portao vindo de
# `renew_organization_legal_acceptances`, que e um POST que GRAVA aceite. Com o
# verbo, "somente leitura" e verdade por construcao, e nao por coincidencia de
# nomes. `organization.read` em GET alcanca dois lugares, ambos corretos: a
# listagem de relatorios e a leitura dos comprovantes de aceite — que sao
# justamente a prova do que a pessoa assinou.
PERMISSOES_DE_GUARDA_DOCUMENTAL = frozenset({"organization.read", "reports.read"})


def _dentro_da_janela_de_guarda(subscription: Optional[dict]) -> bool:
    """Ainda ha direito de leitura depois do fim do periodo pago?

    Sem data de fim a resposta e NAO. Assinatura sem `current_period_end` e
    estado que nao sabemos datar, e abrir acesso por nao saber seria o oposto
    de falhar fechado — a janela tem de nascer de uma data apurada, nunca de
    uma suposicao sobre quando o plano terminou.
    """
    if not subscription:
        return False
    fim = subscription.get("current_period_end")
    if not fim:
        return False
    if isinstance(fim, str):
        try:
            fim = datetime.fromisoformat(fim.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(fim, datetime):
        return False
    if fim.tzinfo is None:
        fim = fim.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) <= fim + timedelta(
        days=LEITURA_APOS_ENCERRAMENTO_DIAS
    )


def _require_active_subscription_for_context(
    context: Optional[AccessContext],
    permission: str = "",
    metodo: str = "",
) -> Optional[dict]:
    """Fail closed for professional features when commercial access is enforced.

    `permission` e o que esta sendo pedido e `metodo` e o verbo HTTP. Os dois
    defaults vazios sao deliberados: quem chama sem dizer o que quer nao entra
    na janela de guarda. Assim os portoes que nao tem essa informacao — o de
    features profissionais, o do websocket e o do evento de auditoria do
    cliente — continuam fechando como sempre fecharam, sem precisar saber que
    a janela existe.
    """
    if not FROID_SUBSCRIPTIONS_REQUIRED:
        return None
    if not TENANT_STORE.enabled:
        raise HTTPException(
            status_code=503,
            detail="validação de assinatura temporariamente indisponível",
        )
    if context is None or context.status != "active":
        raise HTTPException(status_code=402, detail="plano FROID ativo obrigatório")
    try:
        subscription = TENANT_STORE.subscription_status(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    except Exception:
        LOGGER.exception("Unable to validate required FROID subscription")
        raise HTTPException(
            status_code=503,
            detail="validação de assinatura temporariamente indisponível",
        )
    if (
        not subscription
        or subscription.get("status") not in ACTIVE_SUBSCRIPTION_STATUSES
    ):
        if (
            metodo == "GET"
            and permission in PERMISSOES_DE_GUARDA_DOCUMENTAL
            and _dentro_da_janela_de_guarda(subscription)
        ):
            # Plano encerrado, janela aberta: le o que ja existe, e so isso.
            return subscription
        raise HTTPException(status_code=402, detail="plano FROID ativo obrigatório")
    return subscription


def _require_professional_feature_access(request: Request) -> Optional[AccessContext]:
    """Authenticate and apply the subscription gate to a professional feature."""
    user = _require_current_user(request)
    approval = _professional_access_status(user.get("email") or "")
    if approval.get("access_blocked"):
        detail = (
            "acesso profissional suspenso pelo FROID"
            if approval.get("access_block_status") == "suspended"
            else "cadastro profissional recusado pelo FROID"
        )
        raise HTTPException(status_code=403, detail=detail)
    context = _tenant_context_from_request(request)
    _require_active_subscription_for_context(context)
    return context


def _require_professional_websocket_access(user: dict) -> Optional[AccessContext]:
    """Apply the same fail-closed gate before accepting professional sockets."""
    approval = _professional_access_status(user.get("email") or "")
    if approval.get("access_blocked"):
        raise HTTPException(
            status_code=403,
            detail="acesso profissional suspenso pelo FROID",
        )
    contexts = _tenant_contexts_for_email(user.get("email") or "")
    active_id = str(user.get("active_organization_id") or "")
    selected = next(
        (
            item
            for item in contexts
            if isinstance(item, dict)
            and str(item.get("organization_id") or "") == active_id
        ),
        contexts[0] if len(contexts) == 1 else None,
    )
    context = (
        AccessContext.create(
            organization_id=selected.get("organization_id") or "",
            membership_id=selected.get("membership_id") or "",
            user_id=selected.get("user_id") or "",
            roles=selected.get("roles") or [],
            status=selected.get("status") or "",
            organization_type=selected.get("organization_type") or "clinic",
        )
        if isinstance(selected, dict)
        else None
    )
    _require_active_subscription_for_context(context)
    return context


def _session_matches_context(session_id: str, context: Optional[AccessContext]) -> bool:
    organization_id = str(SESSION_ORGANIZATIONS.get(session_id) or "")
    return not organization_id or bool(
        context and organization_id == context.organization_id
    )


async def _record_websocket_audit(
    *,
    action: str,
    session_id: str,
    role: str,
    outcome: str,
    context: Optional[AccessContext] = None,
    organization_id: str = "",
    close_code: int = 0,
) -> None:
    """Registra uma conexao de WebSocket — e, na recusa, POR QUE foi recusada.

    `close_code` entrou em 20/09/2026. Ate ali a recusa era gravada sem o
    motivo: todas as seis causas produziam a mesma linha "outcome":"denied", e
    descobrir qual tinha sido exigia deduzir pelo unico sinal indireto que
    sobrava — se o evento trazia `organization_id` preenchido, porque so o
    ramo do recorte por organizacao passava `context`. Levou uma investigacao
    inteira, num dia em que havia paciente esperando. Agora e um grep.

    Isto e a regra 1.3 aplicada ao log: recusar em silencio e recusar sem
    motivo sao a mesma falha vista de dois lugares.
    """
    safe_session_reference = hashlib.sha256(
        str(session_id or "").encode("utf-8")
    ).hexdigest()[:16]
    request_id = uuid.uuid4().hex
    tenant_id = context.organization_id if context else str(organization_id or "")
    safe_role = str(role or "unknown")[:32]
    event = {
        "event": "froid.websocket_audit",
        "request_id": request_id,
        "action": action,
        "session_reference": safe_session_reference,
        "role": safe_role,
        "outcome": outcome,
        "close_code": int(close_code or 0),
        "organization_id": tenant_id,
        "actor_user_id": context.user_id if context else "",
    }
    AUDIT_LOGGER.info(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
    if tenant_id and TENANT_STORE.enabled:
        try:
            await asyncio.to_thread(
                TENANT_STORE.record_access_audit,
                organization_id=tenant_id,
                actor_user_id=context.user_id if context else "",
                action=f"websocket.{action}",
                resource_type="clinical_session",
                resource_id=session_id,
                outcome=outcome,
                metadata={"request_id": request_id, "role": safe_role},
            )
        except Exception:
            LOGGER.exception(
                "Unable to persist WebSocket audit event request_id=%s", request_id
            )


def _authorize_tenant_request(
    request: Request,
    permission: str,
    *,
    resource_type: str,
    resource_id: str = "",
    resource_organization_id: str = "",
    assigned: bool = False,
    owns_resource: bool = False,
    context_override: Optional[AccessContext] = None,
) -> Optional[AccessContext]:
    context = context_override or _tenant_context_from_request(request)
    _require_active_subscription_for_context(context, permission, request.method)
    if FROID_TENANT_AUTHORIZATION_MODE == "off":
        return context
    decision = decide(
        context,
        permission,
        resource_organization_id=resource_organization_id,
        assigned=assigned,
        owns_resource=owns_resource,
    )
    effective_mode = _tenant_authorization_mode_for(
        context.organization_id if context else resource_organization_id
    )
    if not decision.allowed:
        try:
            TENANT_STORE.record_access_audit(
                organization_id=(context.organization_id if context else resource_organization_id),
                actor_user_id=(context.user_id if context else ""),
                action=permission,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome="denied" if should_block(effective_mode, decision) else "observed_denial",
                metadata={"reason": decision.reason},
            )
        except Exception:
            LOGGER.exception("Unable to record tenant authorization audit")
    if should_block(effective_mode, decision):
        raise HTTPException(status_code=403, detail="acesso restrito nesta organização")
    return context


def _require_tenant_management_context(
    request: Request, organization_id: str, permission: str
) -> AccessContext:
    if not TENANT_STORE.enabled:
        raise HTTPException(
            status_code=409,
            detail="gestão multi-organização requer persistência dual",
        )
    context = _tenant_context_from_request(request)
    decision = decide(
        context,
        permission,
        resource_organization_id=str(organization_id or ""),
    )
    if not decision.allowed or context is None:
        # "permissão organizacional insuficiente" é verdade e não ensina nada.
        # Quem recebe essa frase não sabe se está na organização errada, com o
        # papel errado, com a associação suspensa, ou se o produto não existe
        # para aquele tipo de organização — e todas as quatro produzem
        # exatamente o mesmo texto. Um administrador clicando nos links do NR-1
        # recebia isso em todos eles, sem nenhum caminho para descobrir por quê.
        #
        # O que vai abaixo é sobre a PRÓPRIA associação de quem pediu: o papel
        # que ele tem e o tipo da organização em que está. Não é vazamento —
        # ele já é essa pessoa. O que continua fora é qualquer informação sobre
        # organização de terceiro.
        if context is None:
            detalhe = (
                "sua conta não tem associação ativa com esta organização. "
                "Se você trocou de organização há pouco, recarregue a página."
            )
        else:
            papeis = ", ".join(sorted(context.roles)) or "nenhum papel atribuído"
            detalhe = (
                f"esta ação exige a permissão '{permission}', que nenhum dos "
                f"seus papéis nesta organização carrega. Seus papéis aqui: "
                f"{papeis}. Tipo da organização: {context.organization_type}. "
                f"Motivo técnico: {decision.reason}."
            )
        raise HTTPException(
            status_code=403,
            detail=f"permissão organizacional insuficiente — {detalhe}",
        )
    subscription = _require_active_subscription_for_context(
        context, permission, request.method
    )
    if subscription is None:
        subscription = TENANT_STORE.subscription_status(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    if permission == "audit.read" and subscription:
        if not bool((subscription.get("entitlements") or {}).get("audit_export")):
            raise HTTPException(status_code=403, detail="plano sem trilha de auditoria avançada")
    return context


def _record_tenant_success(
    context: Optional[AccessContext], action: str, resource_type: str,
    resource_id: str = "", metadata: Optional[dict] = None,
) -> None:
    if context is None:
        return
    try:
        TENANT_STORE.record_access_audit(
            organization_id=context.organization_id,
            actor_user_id=context.user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=metadata,
        )
    except Exception:
        LOGGER.exception("Unable to record successful tenant audit event")


def _current_patient_from_request(request: Request) -> Optional[dict]:
    auth_header = request.headers.get("authorization", "")
    token = (
        auth_header.replace("Bearer ", "", 1).strip()
        if auth_header.startswith("Bearer ")
        else ""
    )
    if not token:
        return None
    patient_session = PATIENT_PORTAL_SESSIONS.get(token)
    if not isinstance(patient_session, dict):
        return None
    if float(patient_session.get("_session_expires_at") or 0) <= datetime.now(timezone.utc).timestamp():
        PATIENT_PORTAL_SESSIONS.pop(token, None)
        return None
    return patient_session


def _require_current_patient(request: Request) -> dict:
    patient_session = _current_patient_from_request(request)
    if not patient_session:
        raise HTTPException(status_code=401, detail="paciente não autenticado")
    return patient_session


def _protect_data_subject_details(details: str) -> dict:
    clean_details = str(details or "").strip()
    if not clean_details:
        return {}
    if not CLINICAL_TEXT_CIPHER:
        raise HTTPException(
            status_code=503,
            detail="proteção dos detalhes da solicitação temporariamente indisponível",
        )
    return CLINICAL_TEXT_CIPHER.protect(
        {"details": clean_details}, "details", "details_encrypted"
    )


def _reveal_data_subject_request(item: dict) -> dict:
    public_item = dict(item or {})
    payload = public_item.get("request_payload")
    payload = dict(payload) if isinstance(payload, dict) else {}
    if payload.get("details_encrypted") and CLINICAL_TEXT_CIPHER:
        try:
            payload = CLINICAL_TEXT_CIPHER.reveal(
                payload, "details", "details_encrypted"
            )
        except TokenEncryptionError:
            payload = {"details": "", "details_locked": True}
    else:
        payload.pop("details_encrypted", None)
    public_item["request_payload"] = payload
    encrypted_response = str(public_item.get("response_summary") or "")
    if encrypted_response:
        if CLINICAL_TEXT_CIPHER:
            try:
                response = CLINICAL_TEXT_CIPHER.reveal(
                    {"response_encrypted": encrypted_response},
                    "response",
                    "response_encrypted",
                )
                public_item["response_summary"] = response.get("response") or ""
            except TokenEncryptionError:
                public_item["response_summary"] = ""
                public_item["response_locked"] = True
        else:
            public_item["response_summary"] = ""
            public_item["response_locked"] = True
    return public_item


def _protect_data_subject_response(response_summary: str) -> str:
    clean_response = str(response_summary or "").strip()
    if not clean_response:
        return ""
    if not CLINICAL_TEXT_CIPHER:
        raise HTTPException(
            status_code=503,
            detail="proteção da resposta ao titular temporariamente indisponível",
        )
    protected = CLINICAL_TEXT_CIPHER.protect(
        {"response": clean_response}, "response", "response_encrypted"
    )
    return str(protected.get("response_encrypted") or "")


def _is_admin_email(email: str) -> bool:
    return _normalize_email(email) in FROID_ADMIN_EMAILS


def _require_admin_user(request: Request) -> dict:
    user = _require_current_user(request)
    if not _is_admin_email(user.get("email") or ""):
        raise HTTPException(status_code=403, detail="acesso administrativo restrito")
    return user


def _record_admin_audit_event(
    request: Request,
    action: str,
    target: str,
    detail: Optional[dict] = None,
    *,
    resource_type: str,
) -> bool:
    """Registra a operacao administrativa na trilha. Devolve se registrou.

    Tres defeitos moravam nesta funcao, e o efeito dos tres era o mesmo: a tela
    de controle de acesso devolvia "500 -- Internal Server Error", em texto
    puro, DEPOIS de a operacao ja ter sido gravada e comitada no banco.

    1. Os argumentos nao existiam. `record_access_audit` recebe `resource_type`
       e `resource_id`; esta chamada mandava `target`, `ip_address` e
       `user_agent`, e omitia `resource_type`, que e obrigatorio. TypeError na
       primeira linha, em toda chamada. Onze outras chamadas no arquivo estao
       certas -- esta, a unica que serve o painel administrativo, era a errada.
    2. A excecao escapava do endpoint. Como a chamada fica FORA do try/except
       que cobre a operacao, o operador via um 500 generico e concluia que a
       suspensao nao tinha acontecido -- quando ela tinha. Estado real e estado
       relatado em desacordo, na tela cuja unica funcao e mudar estado.
    3. `resource_type` era adivinhado por ninguem: agora e obrigatorio e
       nomeado em cada chamada, porque a trilha sem tipo de recurso nao permite
       filtrar "quem mexeu em acesso" depois.

    Falhar aqui nao pode desfazer nem mascarar a operacao, mas tambem nao pode
    passar em silencio: a tela promete ao operador que "fica registrada na
    trilha de auditoria". Entao a falha e registrada no log e devolvida a quem
    chamou, para chegar a resposta.
    """
    user = _current_user_from_request(request)
    if not user:
        # If no user, we cannot record an audit event due to NOT NULL constraints.
        # In practice, this function should only be called from authenticated endpoints.
        logging.warning("auditoria administrativa nao registrada (%s): sem usuario", action)
        return False
    actor_user_id = user.get("id")
    # Determine organization_id: prefer active_organization_id, else first organization.
    organization_id = user.get("active_organization_id")
    if not organization_id:
        orgs = user.get("organizations") or []
        if orgs:
            organization_id = orgs[0].get("organization_id")
    # If still none, we cannot insert due to NOT NULL constraint; skip.
    if not organization_id:
        logging.warning(
            "auditoria administrativa nao registrada (%s): admin sem organizacao", action
        )
        return False
    # Prepare metadata: include the original detail and admin_email for reference.
    metadata = {
        "detail": detail or {},
        "admin_email": _normalize_email(user.get("email") or ""),
    }
    try:
        TENANT_STORE.record_access_audit(
            organization_id=organization_id,
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=target,
            outcome="success",
            ip_address=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
            metadata=metadata,
        )
    except Exception:
        logging.exception("auditoria administrativa nao registrada (%s)", action)
        return False
    return True


def _calendar_connection_public(connection: Optional[dict]) -> dict:
    if not connection:
        return {"connected": False}
    return {
        "connected": True,
        "professional_email": connection.get("professional_email") or "",
        "google_email": connection.get("google_email") or "",
        "scope": connection.get("scope") or "",
        "selected_calendar_id": connection.get("selected_calendar_id") or "primary",
        "selected_calendar_summary": connection.get("selected_calendar_summary") or "Agenda principal",
        "connected_at": connection.get("connected_at") or "",
        "updated_at": connection.get("updated_at") or "",
        "expires_at": connection.get("expires_at") or "",
    }


def _calendar_configured() -> bool:
    return bool(GOOGLE_CALENDAR_CLIENT_ID and GOOGLE_CALENDAR_CLIENT_SECRET)


def _calendar_auth_url(email: str, redirect_uri: str) -> str:
    state = secrets.token_urlsafe(32)
    GOOGLE_CALENDAR_OAUTH_STATES[state] = {
        "email": _normalize_email(email),
        "redirect_uri": redirect_uri,
        "created_at": datetime.now(timezone.utc).timestamp(),
    }
    params = {
        "client_id": GOOGLE_CALENDAR_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_CALENDAR_SCOPES),
        "access_type": "offline",
        "include_granted_scopes": "false",
        "prompt": "consent",
        "state": state,
        "login_hint": email,
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"


async def _exchange_google_calendar_code(code: str, redirect_uri: str) -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CALENDAR_CLIENT_ID,
                "client_secret": GOOGLE_CALENDAR_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Falha ao conectar Google Agenda: {response.text[:300]}")
    return response.json()


async def _refresh_google_calendar_token(email: str, connection: dict) -> dict:
    refresh_token = connection.get("refresh_token") or ""
    if not refresh_token:
        raise HTTPException(status_code=409, detail="Reconecte o Google Agenda para renovar o acesso")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": GOOGLE_CALENDAR_CLIENT_ID,
                "client_secret": GOOGLE_CALENDAR_CLIENT_SECRET,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=409, detail="Falha ao renovar Google Agenda; reconecte a conta")
    payload = response.json()
    now = datetime.now(timezone.utc).timestamp()
    connection.update(
        {
            "access_token": payload.get("access_token") or connection.get("access_token") or "",
            "expires_at": now + int(payload.get("expires_in") or 0),
            "scope": payload.get("scope") or connection.get("scope") or "",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    GOOGLE_CALENDAR_CONNECTIONS[email] = connection
    _save_identity_state()
    return connection


async def _calendar_access_token(email: str) -> str:
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(_normalize_email(email))
    if not connection:
        raise HTTPException(status_code=404, detail="Google Agenda não conectado")
    expires_at = float(connection.get("expires_at") or 0)
    if expires_at <= datetime.now(timezone.utc).timestamp() + 60:
        connection = await _refresh_google_calendar_token(email, connection)
    token = connection.get("access_token") or ""
    if not token:
        raise HTTPException(status_code=404, detail="Google Agenda sem token ativo")
    return token


def _selected_calendar_id(connection: Optional[dict], fallback: str = "primary") -> str:
    calendar_id = str((connection or {}).get("selected_calendar_id") or fallback or "primary").strip()
    return calendar_id or "primary"


def _is_recommended_froid_calendar(summary: Any) -> bool:
    normalized = " ".join(str(summary or "").strip().casefold().split())
    return normalized == "froid" or normalized.startswith("froid -")


async def _google_userinfo(access_token: str) -> dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    return response.json() if response.status_code < 400 else {}


def _build_whatsapp_message(invite: dict) -> str:
    payment = invite.get("payment") or {}
    patient_name = invite.get("patient_name") or "paciente"
    is_known = bool(invite.get("patient_known"))
    lines = [
        f"Ola, {patient_name}. Voce recebeu um convite para uma sessao FROID.",
        f"Sessao: {invite.get('session_id')}",
    ]
    if is_known:
        lines.append(
            "Seu cadastro ja consta no FROID. Use o link abaixo para confirmar o convite e seguir para a sessao:"
        )
    else:
        lines.append(
            "Use o link abaixo para concluir seu cadastro, aceitar os termos LGPD e seguir para a sessao:"
        )
    lines.append(str(invite.get("invite_url") or ""))
    if payment.get("session_value_brl"):
        lines.append(f"Valor da sessao: {payment.get('session_value_brl')}.")
    if payment.get("mode") == "package":
        lines.append(
            f"Formato financeiro: pacote com {payment.get('package_sessions') or 0} sessoes previamente acertadas."
        )
        if payment.get("package_total_brl"):
            lines.append(f"Valor total do pacote: {payment.get('package_total_brl')}.")
    elif payment.get("mode") == "single":
        lines.append("Formato financeiro: sessao avulsa.")
        if payment.get("pix_code"):
            lines.append(f"PIX copia e cola: {payment.get('pix_code')}")
    lines.append("Antes da sessao, confirme seu cadastro e aceite os termos LGPD no link.")
    # Boas praticas, no texto que o paciente recebe. Determinacao do dono,
    # 06/10/2026. As duas sao sobre o que o SISTEMA precisa para medir, e nao
    # conselho generico:
    #
    #  - os 60 segundos sao a janela da baseline de voz do paciente, que o painel
    #    mostra como "Coletando baseline do PC: Xs / 60s"; ela comeca quando o
    #    audio dele chega, e paciente calado nesse trecho deixa a sessao sem
    #    referencia propria para comparar o resto;
    #  - fala sobreposta e o caso em que as duas vozes entram na mesma medida.
    #
    # Sem acento de proposito: a mensagem segue no mesmo estilo das linhas acima.
    lines.append("")
    lines.append("Boas Praticas para uma Sessao FROID:")
    lines.append(
        "1. Inicie sua sessao falando: nos primeiros 60 segundos o FROID estara"
        " capturando a sua voz."
    )
    lines.append("2. Evite falas sobrepostas: fale um de cada vez.")
    return "\n".join(lines)


_TEAM_ROLE_PRIORITY = (
    ("owner", "administrador", "administrador"),
    ("administrator", "administrador", "administrador"),
    ("supervisor", "supervisor", "supervisor"),
    ("professional", "profissional", "profissional"),
)


def _team_invite_role(roles) -> tuple:
    """Papel que nomeia o convite de equipe: (trecho do link, rotulo).

    Cada papel tem a sua pagina (/entrar-clinica/profissional|supervisor|
    administrador). Convite com mais de um papel segue o de maior alcance, e
    o proprietario cai em administrador (a tela de gestao e a mesma)."""
    wanted = {str(role).strip().lower() for role in (roles or [])}
    for role, slug, label in _TEAM_ROLE_PRIORITY:
        if role in wanted:
            return slug, label
    return "profissional", "profissional"


def _public_team_invite_url(base_url: str, token: str, role_slug: str) -> str:
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        base = os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")
    if not base.endswith("/app"):
        base = f"{base}/app"
    return f"{base}/#/entrar-clinica/{role_slug}?token={token}"


def _build_team_invite_message(invite: dict) -> str:
    """Mensagem do convite de equipe, no mesmo formato do convite de paciente
    (_build_whatsapp_message): saudacao, identificador, link, orientacao.
    Sem acento de proposito, no mesmo estilo das linhas do paciente."""
    role = invite.get("role") or "profissional"
    clinic = invite.get("clinic_name") or "nossa clinica"
    lines = [
        f"Ola. Voce recebeu um convite para integrar a equipe de {clinic} no FROID, como {role}.",
        f"Convite: {invite.get('display_id')}",
        "Use o link abaixo para concluir seu cadastro e entrar na clinica:",
        str(invite.get("invite_url") or ""),
    ]
    if invite.get("invited_email"):
        lines.append(f"O e-mail {invite.get('invited_email')} ja esta no convite.")
    lines.append(
        f"O link vale por {invite.get('expires_in_hours') or 72} horas e e de uso unico."
        " Nao o repasse a terceiros."
    )
    return "\n".join(lines)


def _effective_professional_access_status(user: dict) -> dict:
    """Combine legacy onboarding evidence with authoritative tenant billing."""
    legacy = _professional_access_status(user.get("email") or "")
    fail_closed = {
        **legacy,
        "payment_status": "subscription_unavailable",
        "remaining_sessions": 0,
        "onboarding_required": True,
    }
    if not TENANT_STORE.enabled:
        return fail_closed if FROID_SUBSCRIPTIONS_REQUIRED else legacy
    contexts = user.get("organizations") if isinstance(user, dict) else []
    contexts = contexts if isinstance(contexts, list) else []
    active_id = str(user.get("active_organization_id") or "")
    context = next(
        (
            item for item in contexts
            if isinstance(item, dict)
            and str(item.get("organization_id") or "") == active_id
        ),
        contexts[0] if len(contexts) == 1 and isinstance(contexts[0], dict) else None,
    )
    if not context:
        return fail_closed if FROID_SUBSCRIPTIONS_REQUIRED else legacy
    try:
        subscription = TENANT_STORE.subscription_status(
            organization_id=str(context.get("organization_id") or ""),
            membership_id=str(context.get("membership_id") or ""),
        )
        if not subscription:
            return fail_closed if FROID_SUBSCRIPTIONS_REQUIRED else legacy
        wallet = TENANT_STORE.wallet_status(
            organization_id=str(context.get("organization_id") or ""),
            membership_id=str(context.get("membership_id") or ""),
        )
    except Exception:
        LOGGER.exception("Unable to derive authoritative subscription access")
        return fail_closed if FROID_SUBSCRIPTIONS_REQUIRED else legacy
    balance = max(0, _local_int(wallet.get("balance")))
    billing_active = (
        subscription.get("status") in ACTIVE_SUBSCRIPTION_STATUSES
        and wallet.get("authority") == "shared"
        and balance > 0
    )
    profile_ready = (
        bool(legacy.get("has_profile"))
        and bool(legacy.get("lgpd_acknowledged"))
        and not bool(legacy.get("cpf_required"))
        and not legacy.get("access_blocked")
    )
    return {
        **legacy,
        "selected_plan": subscription.get("package_code") or subscription.get("plan_code"),
        "payment_status": subscription.get("status") or "not_started",
        "remaining_sessions": balance,
        "total_sessions": max(
            balance,
            _local_int(legacy.get("total_sessions")),
        ),
        "onboarding_required": not (profile_ready and billing_active),
        "subscription": subscription,
        "shared_wallet": wallet,
    }


async def _transcribe_with_openai(
    audio_bytes: bytes,
    fallback_text: str = "",
    filename: str = "froid-session.webm",
    prompt: str = "",
    spoken_locale: str = "pt-BR",
) -> tuple[str, str]:
    if not audio_bytes:
        return fallback_text, ""
    if not OPENAI_API_KEY:
        return fallback_text, "OPENAI_API_KEY ausente no backend"
    try:
        transcript = await asyncio.to_thread(
            _transcribe_sync,
            audio_bytes,
            filename,
            prompt,
            spoken_locale,
        )
        if transcript:
            return transcript, ""
    except Exception as exc:
        return fallback_text, str(exc)
    return fallback_text, ""


def _password_policy_error(password: str) -> str:
    """Devolve a queixa a mostrar, ou string vazia se a senha serve."""
    senha = str(password or "")
    if len(senha) < FROID_PASSWORD_MIN_LENGTH:
        return (
            f"A senha precisa ter no mínimo {FROID_PASSWORD_MIN_LENGTH} caracteres"
        )
    if len(senha) > 256:
        return "A senha excede o limite de 256 caracteres"
    if not any(ch.isalpha() for ch in senha) or not any(ch.isdigit() for ch in senha):
        return "A senha precisa combinar letras e números"
    return ""


def _set_professional_password(credential: dict, password: str) -> None:
    salt = secrets.token_hex(16)
    credential["password_salt"] = salt
    credential["password_hash"] = _password_hash(password, salt)
    credential["password_set_at"] = _utc_now_iso()


def _verify_professional_password(credential: dict, password: str) -> bool:
    if not isinstance(credential, dict):
        return False
    salt = str(credential.get("password_salt") or "")
    expected = str(credential.get("password_hash") or "")
    if not salt or not expected or not password:
        return False
    return secrets.compare_digest(_password_hash(password, salt), expected)


def _credential_token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _issue_credential_token(credential: dict, kind: str, ttl_seconds: int) -> str:
    """Emite token de uso único e guarda apenas o hash.

    O estado de identidade é persistido em disco e espelhado no Postgres. Um
    token de verificação em claro nesse arquivo valeria tanto quanto a senha:
    quem lesse o backup entraria como a pessoa.
    """
    token = secrets.token_urlsafe(32)
    credential[f"{kind}_token_hash"] = _credential_token_hash(token)
    credential[f"{kind}_expires_ts"] = (
        datetime.now(timezone.utc).timestamp() + ttl_seconds
    )
    credential[f"{kind}_sent_at"] = _utc_now_iso()
    return token


def _consume_credential_token(kind: str, token: str) -> Optional[dict]:
    """Localiza a credencial dona do token e o queima na mesma passagem.

    Queima antes de checar a validade: um token expirado não sobrevive à
    tentativa de uso, e não há como ficar tentando o mesmo valor até a virada
    de algum relógio.
    """
    if not token:
        return None
    token_hash = _credential_token_hash(token)
    agora = datetime.now(timezone.utc).timestamp()
    for credential in PROFESSIONAL_CREDENTIALS.values():
        armazenado = str(credential.get(f"{kind}_token_hash") or "")
        if not armazenado or not secrets.compare_digest(armazenado, token_hash):
            continue
        expira = credential.get(f"{kind}_expires_ts")
        credential.pop(f"{kind}_token_hash", None)
        credential.pop(f"{kind}_expires_ts", None)
        try:
            valido = float(expira) >= agora
        except (TypeError, ValueError):
            valido = False
        return credential if valido else None
    return None


def _revoke_professional_sessions(email: str) -> None:
    """Derruba toda sessão viva daquele e-mail (troca ou reset de senha)."""
    alvo = _normalize_email(email)
    if not alvo:
        return
    for token, session_user in list(SESSION_USERS.items()):
        if _normalize_email((session_user or {}).get("email") or "") == alvo:
            SESSION_USERS.pop(token, None)


def _public_app_link(hash_path: str) -> str:
    base = os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")
    if not base.endswith("/app"):
        base = f"{base}/app"
    return f"{base}/#{hash_path}"


async def _deliver_credential_email(
    to_address: str, subject: str, text_body: str, html_body: str
) -> None:
    try:
        await asyncio.to_thread(
            froid_mailer.send_email, to_address, subject, text_body, html_body
        )
    except froid_mailer.MailerError:
        raise HTTPException(
            status_code=503,
            detail=(
                "Não foi possível enviar o e-mail agora. "
                "Tente novamente em alguns minutos."
            ),
        )


def _credential_email_bodies(titulo: str, chamada: str, link: str, validade: str):
    """Corpo texto e HTML das mensagens de credencial.

    Sempre em duas partes: cliente que bloqueia HTML precisa conseguir ler o
    link, senão a verificação vira um beco sem saída para quem usa leitor de
    tela ou webmail corporativo restrito.
    """
    texto = f"""{titulo}

{chamada}

{link}

O link vale por {validade} e só pode ser usado uma vez.
Se não foi você quem pediu, ignore esta mensagem: nada acontece enquanto o
link não for aberto.

FROID"""
    html = (
        "<div style='font-family:system-ui,sans-serif;line-height:1.6;color:#0f172a'>"
        "<p style='letter-spacing:.3em;font-weight:900;color:#0e7490'>FROID</p>"
        f"<h1 style='font-size:20px'>{titulo}</h1>"
        f"<p>{chamada}</p>"
        f"<p><a href='{link}' style='display:inline-block;background:#0891b2;"
        "color:#fff;padding:12px 20px;border-radius:8px;text-decoration:none;"
        "font-weight:700'>Abrir link seguro</a></p>"
        f"<p style='font-size:13px;color:#475569'>O link vale por {validade} e "
        "só pode ser usado uma vez. Se não foi você quem pediu, ignore esta "
        "mensagem.</p>"
        f"<p style='font-size:12px;color:#64748b;word-break:break-all'>{link}</p>"
        "</div>"
    )
    return texto, html


def _expirar_sessoes_de(email: str) -> int:
    """Derruba as sessoes em memoria de um e-mail.

    Sem isto, quem ja estava logado continuaria com o token valido ate o TTL.
    O dado ja estaria protegido -- `_tenant_context_from_request` reconsulta o
    Postgres a cada requisicao -- mas a pessoa veria telas vazias em vez da
    mensagem, que e exatamente o que se quis evitar.
    """
    alvo = _normalize_email(email)
    if not alvo:
        return 0
    tokens = [
        token
        for token, sessao in SESSION_USERS.items()
        if isinstance(sessao, dict) and _normalize_email(sessao.get("email") or "") == alvo
    ]
    for token in tokens:
        SESSION_USERS.pop(token, None)
    return len(tokens)


def _expirar_sessoes_da_organizacao(organization_id: str) -> int:
    """Derruba as sessoes de quem tem vinculo com a organizacao."""
    alvo = str(organization_id or "").strip()
    if not alvo:
        return 0
    tokens = []
    for token, sessao in SESSION_USERS.items():
        if not isinstance(sessao, dict):
            continue
        for contexto in sessao.get("organizations") or []:
            if isinstance(contexto, dict) and str(contexto.get("organization_id") or "") == alvo:
                tokens.append(token)
                break
    for token in tokens:
        SESSION_USERS.pop(token, None)
    return len(tokens)


ACESSO_REVOGADO = (
    "Acesso restrito, entre em contato com froid@froid.com.br "
    "para maiores detalhes"
)


def _guard_acesso_revogado(session_user: dict) -> None:
    """Recusa a sessão de quem teve acesso e perdeu.

    A checagem é deliberadamente estreita. Lista de organizações vazia NÃO
    basta: o profissional autônomo entra pelo cadastro próprio e nunca teve
    vínculo, e recusá-lo trancaria a maior parte do produto clínico para fora.

    Só se recusa quem tem vínculo registrado e nenhum ativo — revogado,
    suspenso, conta desabilitada ou organização suspensa. Sem isto, essa pessoa
    autenticava normalmente e caía numa tela sem organização alguma, que ela
    leria como defeito do sistema e não como decisão de quem opera.
    """
    if not TENANT_STORE.enabled:
        return
    # Lista de organizacoes nao basta como prova de acesso, e foi assim que a
    # primeira versao desta guarda deixou passar uma conta revogada.
    #
    # `_tenant_contexts_for_email` FABRICA um contexto quando o banco nao
    # devolve nenhum -- o `_legacy_tenant_context`, criado por compatibilidade
    # com contas anteriores a migracao multi-tenant. E banco sem contexto e
    # exatamente o que uma revogacao produz. Resultado: revogar todos os
    # vinculos fazia aparecer uma organizacao sintetica, a guarda via lista
    # cheia e liberava, e a pessoa entrava num painel sem permissao para nada.
    #
    # Entao o que libera e contexto REAL, vindo do banco. O sintetico se
    # identifica sozinho com `legacy_fallback`.
    reais = [
        contexto
        for contexto in (session_user.get("organizations") or [])
        if isinstance(contexto, dict) and not contexto.get("legacy_fallback")
    ]
    if reais:
        return
    try:
        revogado = TENANT_STORE.access_was_revoked(session_user.get("email") or "")
    except Exception:
        # Banco indisponível não pode virar bloqueio de quem tem acesso
        # legítimo. Falha aberta aqui, porque o dado continua protegido pelas
        # políticas de leitura — a sessão sozinha não abre nada.
        return
    if revogado:
        raise HTTPException(status_code=403, detail=ACESSO_REVOGADO)


def _issue_session(user: dict):
    token = secrets.token_urlsafe(32)
    session_user = dict(user or {})
    session_user["email"] = _normalize_email(session_user.get("email") or "")
    session_user = _attach_tenant_contexts(session_user)
    _guard_acesso_revogado(session_user)
    session_user["access_status"] = _effective_professional_access_status(session_user)
    session_user["_session_expires_at"] = (
        datetime.now(timezone.utc).timestamp() + FROID_SESSION_TOKEN_TTL_SECONDS
    )
    SESSION_USERS[token] = session_user
    public_user = {
        key: value for key, value in session_user.items() if not key.startswith("_")
    }
    return {
        "token": token,
        "expires_in": FROID_SESSION_TOKEN_TTL_SECONDS,
        "user": public_user,
    }


def _verify_local_login(body: dict) -> dict:
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    if not email:
        raise HTTPException(status_code=400, detail="email obrigatório")

    # Conta real com senha vem primeiro: o formulário de e-mail e senha da tela
    # de login continua apontando para cá, e quem se cadastrou sem Google
    # precisa entrar por ele. A lista local de desenvolvimento segue existindo
    # como fallback, nunca como atalho por cima de uma credencial real.
    credencial = PROFESSIONAL_CREDENTIALS.get(email)
    if isinstance(credencial, dict) and credencial.get("password_hash"):
        if not _verify_professional_password(credencial, password):
            raise HTTPException(status_code=401, detail="E-mail ou senha inválidos")
        if not credencial.get("email_verified"):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Confirme seu e-mail antes de entrar. "
                    "Verifique a caixa de entrada ou peça um novo link."
                ),
            )
        credencial["last_auth_at"] = _utc_now_iso()
        _save_identity_state()
        return {
            "email": email,
            "provider": "password",
            "name": str(credencial.get("name") or "") or email.split("@", 1)[0],
        }

    if FROID_LOCAL_AUTH_PASSWORD and FROID_LOCAL_AUTH_EMAILS:
        if not secrets.compare_digest(password, FROID_LOCAL_AUTH_PASSWORD):
            raise HTTPException(status_code=401, detail="senha inválida")
        if FROID_LOCAL_AUTH_EMAILS and email not in FROID_LOCAL_AUTH_EMAILS:
            raise HTTPException(status_code=403, detail="email não autorizado")
    else:
        raise HTTPException(status_code=401, detail="E-mail ou senha inválidos")

    return {
        "email": email,
        "provider": "local-dev",
        "name": body.get("name") or email.split("@", 1)[0],
    }


async def _verify_google_credential(credential: str) -> dict:
    if not GOOGLE_AUTH_CLIENT_ID:
        raise HTTPException(
            status_code=503, detail="GOOGLE_AUTH_CLIENT_ID não configurado"
        )

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": credential},
        )

    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Credencial Google inválida")

    profile = response.json()
    if profile.get("aud") != GOOGLE_AUTH_CLIENT_ID:
        raise HTTPException(status_code=401, detail="Credencial Google de outro aplicativo")
    if str(profile.get("email_verified", "")).lower() != "true":
        raise HTTPException(status_code=401, detail="E-mail Google não verificado")

    email = (profile.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Credencial Google sem e-mail")

    return {
        "email": email,
        "name": profile.get("name") or email.split("@", 1)[0],
        "picture": profile.get("picture") or "",
        "provider": "google",
        "google_sub": profile.get("sub") or "",
    }


async def froid_stream_loop(session_id: str, connection_id: str):
    """Laço de tick da sessão (1/s): calcula o payload multimodal e o envia ao
    profissional. Uma exceção num único tick (ex.: dado de borda inesperado de
    um marcador real) NÃO PODE encerrar o laço para o resto da sessão — sem
    isolamento, o IPM e os biomarcadores ficam congelados em silêncio até o
    fim do encontro, sem sinal algum para o profissional. Cada tick é isolado:
    uma falha é registrada e o laço segue para o próximo segundo."""
    entry = manager.active_sessions.get(session_id)
    if not entry: return
    state: SessionState = entry["state"]
    from froid_facs import facial_event_updates
    facial_versions = {}
    while manager.is_current(session_id, connection_id):
        try:
            # NADA E GERADO AQUI. O laco chamava dois geradores a cada
            # segundo — ruido gaussiano para o espectro e moeda viciada para a
            # dissonancia facial — e o motor so os descartava se houvesse
            # medida real. Agora ele recebe vazio e, sem medida, declara que
            # nao houve apuracao.
            payload = state.process_tick()
            # AUSENCIA TRANSITORIA NAO VIAJA.
            #
            # O laco corre 1x/s; a DSP da janela recebida corre numa thread e
            # nem sempre termina dentro do mesmo segundo. Entre a chegada do
            # PCM e o fim do calculo, `process_tick` declara ausencia — e essa
            # ausencia e FALSA: a janela chegou e esta sendo medida agora.
            #
            # Publicada, ela chegava ao painel como um tique sem apuracao no
            # meio de tiques medidos, e a tela apagava e reacendia. O motor ja
            # separa esse caso dos demais: `analisando`/`analise_pendente` e a
            # unica combinacao que significa "ainda nao sei", em vez de "nao
            # houve". Só ela e retida; silencio, PCM vencido e ausencia de
            # audio continuam sendo publicados no tique em que acontecem.
            #
            # A espera e limitada pelo proprio motor, nao por um relogio daqui:
            # passados `VALIDADE_VOZ_S` (4s) o PCM vence, `estado` deixa de ser
            # `analisando` e o tique seguinte publica a ausencia de verdade —
            # folga confortavel ante o watchdog de 8s do painel.
            diagnostico = (payload.get("audio_meta") or {}).get("diagnostico_acustico") or {}
            ausencia_transitoria = (
                payload.get("apuracao_disponivel") is False
                and diagnostico.get("estado") == "analisando"
                and diagnostico.get("motivo") == "analise_pendente"
            )
            if not ausencia_transitoria:
                events, next_versions = facial_event_updates(payload.get("facial_events", []), facial_versions)
                payload["facial_events"] = events
                if await manager.broadcast_payload(session_id, payload) is not False:
                    facial_versions = next_versions
            elif ((payload.get("facial_analysis") or {}).get("status") == "measured"
                  or payload.get("facial_events")):
                events, next_versions = facial_event_updates(payload.get("facial_events", []), facial_versions)
                facial_payload = {
                    "session_id": session_id, "timestamp_ms": payload["timestamp_ms"],
                    "facial_only": True, "facial_analysis": payload["facial_analysis"],
                    "facial_events": events, "perception_zones": [], "realtime_alerts": [],
                }
                if await manager.broadcast_payload(session_id, facial_payload) is not False:
                    facial_versions = next_versions
        except Exception:
            STREAM_LOGGER.exception(
                "froid_stream_loop: tick falhou (session_id=%s) — seguindo para o próximo tick",
                session_id,
            )
        await asyncio.sleep(1.0)


def _sanitized_acoustic_capture(value: object) -> Optional[dict]:
    """Somente declaracoes tecnicas permitidas; nunca ids/nomes de dispositivos."""
    if not isinstance(value, dict):
        return None
    result = {
        key: value.get(key) if isinstance(value.get(key), bool) else None
        for key in (
            "mesmo_dispositivo", "audio_bruto", "echo_cancellation",
            "noise_suppression", "auto_gain_control",
        )
    }
    for key in ("canais", "taxa_amostragem"):
        number = value.get(key)
        result[key] = number if type(number) is int and number > 0 else None
    return result


@app.post("/api/froid/{session_id}/acoustic-f0")
async def submit_acoustic_f0(session_id: str, request: Request):
    """Recebe uma janela de PCM cru (int16 mono) do navegador e mede a F0 real
    da voz do paciente por YIN, atualizando o estado da sessão ativa. Aceita
    autenticação do paciente (convite aceito) ou do profissional (dono da
    sessão)."""
    body = await request.json()
    invite = str(body.get("invite") or request.query_params.get("invite") or "")
    professional = _current_user_from_request(request)
    invite_record = SESSION_INVITES.get(invite) if invite else None
    patient_authorized = bool(
        invite_record
        and invite_record.get("status") == "accepted"
        and str(invite_record.get("session_id") or "") == session_id
    )
    professional_authorized = bool(
        professional
        and session_id
        and _normalize_email(SESSION_OWNERS.get(session_id) or "")
        == _normalize_email(professional.get("email") or "")
    )
    if not patient_authorized and not professional_authorized:
        raise HTTPException(status_code=401, detail="acesso acústico não autorizado")

    # Guarda de enxurrada: uso legítimo envia ~1 janela/s; teto bem acima disso
    # (240/min) apenas bloqueia flood sem afetar a captura normal.
    _rate_limit_guard(
        "acoustic", session_id or _client_ip(request), 240, 60.0,
        "Taxa de envio acústico excedida.",
    )

    # Pelo ESTADO DA SESSÃO, e não pelo socket aberto.
    #
    # Buscar em `active_sessions` descartava todo o PCM que chegasse durante
    # uma reconexão do painel — segundos, e várias vezes por sessão, porque o
    # watchdog do navegador fecha o socket a cada 8 s sem tique. O paciente
    # falava, o áudio subia, e o servidor jogava fora.
    state = manager.state_for(session_id)
    if state is None:
        # A sessão de análise do profissional ainda não foi aberta nenhuma vez;
        # o cliente continua enviando e a F0 passa a valer quando ela abrir.
        return {"status": "session_inactive", "f0_mean": None,
                "diagnostico_acustico": None}

    try:
        sample_rate = int(body.get("sample_rate") or 16000)
    except (TypeError, ValueError):
        sample_rate = 16000
    if sample_rate < 4000 or sample_rate > 96000:
        raise HTTPException(status_code=400, detail="sample_rate inválido")
    pcm_b64 = body.get("pcm_base64") or ""
    if not isinstance(pcm_b64, str) or not pcm_b64:
        raise HTTPException(status_code=400, detail="pcm_base64 ausente")
    try:
        pcm_bytes = base64.b64decode(pcm_b64, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="pcm_base64 inválido")
    # Teto de tamanho: ~5 s a 48 kHz int16 mono.
    if len(pcm_bytes) > 500_000:
        raise HTTPException(status_code=413, detail="quadro de áudio grande demais")
    if not pcm_bytes or len(pcm_bytes) % 2:
        raise HTTPException(status_code=400, detail="PCM int16 deve conter amostras completas")

    stream_id = body.get("capture_stream_id")
    sequence = body.get("capture_sequence")
    if stream_id is not None or sequence is not None:
        if (not isinstance(stream_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", stream_id)
                or type(sequence) is not int or sequence < 0):
            raise HTTPException(status_code=400, detail="sequência de captura inválida")

    signal = froid_f0.pcm16_bytes_to_float(pcm_bytes)
    # Buffer rolante (~3s) dá resolução às bandas de modulação lentas; todos os
    # biomarcadores vocais reais são extraídos dele e injetados na sessão.
    try:
        buffer = state.ingest_pcm(
            signal, sample_rate, capture_stream_id=stream_id,
            capture_sequence=sequence,
            captura_cliente=_sanitized_acoustic_capture(body.get("captura_cliente")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    pcm_revision = state.pcm_revision
    # A DSP (YIN + FFT + Hilbert + MFCC) é pesada; roda em thread pool para NÃO
    # bloquear o event loop — mantendo o laço de tick fluido com várias sessões
    # simultâneas. numpy libera o GIL nas operações vetoriais, então paraleliza
    # de fato entre núcleos.
    features = await asyncio.to_thread(
        froid_voice.extract_voice_features, signal, sample_rate, modulation_signal=buffer
    )
    applied = state.update_voice_features(features, pcm_revision=pcm_revision)
    diagnostic = state.acoustic_diagnostics()
    return {
        "status": "processed" if applied else "superseded",
        "f0_mean": features.get("f0_mean") if applied and diagnostic["estado"] != "sem_audio" else None,
        "f0_voiced_ratio": diagnostic["f0_voiced_ratio"],
        "markers_computed": len(features) if applied else None,
        "source": "real_pcm" if diagnostic["estado"] == "medida" else "sem_apuracao",
        "sample_rate": sample_rate,
        "diagnostico_acustico": diagnostic,
    }


@app.post("/api/froid/{session_id}/facial-aus")
async def submit_facial_aus(session_id: str, request: Request):
    """Recebe medidas faciais; interpretação única em sete famílias descritivas.

    Mesma autenticação: convite aceito ou profissional dono da sessão.
    """
    body = await request.json()
    invite = str(body.get("invite") or request.query_params.get("invite") or "")
    professional = _current_user_from_request(request)
    invite_record = SESSION_INVITES.get(invite) if invite else None
    patient_authorized = bool(
        invite_record
        and invite_record.get("status") == "accepted"
        and str(invite_record.get("session_id") or "") == session_id
    )
    professional_authorized = bool(
        professional
        and session_id
        and _normalize_email(SESSION_OWNERS.get(session_id) or "")
        == _normalize_email(professional.get("email") or "")
    )
    if not patient_authorized and not professional_authorized:
        raise HTTPException(status_code=401, detail="acesso facial não autorizado")

    # Uso legítimo envia ~3 quadros/s; teto de 600/min bloqueia apenas flood.
    _rate_limit_guard(
        "facial", session_id or _client_ip(request), 600, 60.0,
        "Taxa de envio facial excedida.",
    )

    # Idem: as AUs faciais que chegassem durante a reconexão do painel eram
    # descartadas, e a leitura facial da sessão saía incompleta sem motivo.
    state = manager.state_for(session_id)
    if state is None:
        return {"status": "session_inactive", "facs_source": "none"}

    blendshapes = body.get("blendshapes")
    capture_status = body.get("capture_status")
    absence_reasons = {
        "no_face": "Sem capacidade de apuração: nenhum rosto detectado no quadro.",
        "capture_error": "Sem capacidade de apuração: falha na captura facial.",
        "stopped": "Sem capacidade de apuração: captura facial interrompida.",
    }
    if isinstance(capture_status, str) and capture_status in absence_reasons:
        accepted = state.update_facial_features({}, body.get("frame"), absence_reasons[capture_status])
        return {"status": "accepted" if accepted else "ignored_frame",
                "facs_source": state._facial_tracker().current["facs_source"],
                "facial_analysis": state._facial_tracker().current}
    if not isinstance(blendshapes, dict) or not blendshapes:
        raise HTTPException(status_code=400, detail="blendshapes ausentes")
    # Teto defensivo: o padrão ARKit expõe 52 formas; aceitamos folga.
    if len(blendshapes) > 128:
        raise HTTPException(status_code=413, detail="blendshapes em excesso")
    # Validação estrita no motor: não converter string, NaN, bool ou ausência em zero.
    accepted = state.update_facial_features(blendshapes, body.get("frame"))
    return {
        "status": "accepted" if accepted else "ignored_frame",
        "facs_source": state._facial_tracker().current["facs_source"],
        "action_units": state.latest_facial_aus,
        "facial_analysis": state._facial_tracker().current,
        "active_zones": [],
    }


async def _recusar_websocket(websocket: WebSocket, code: int) -> None:
    """Recusa que CHEGA ao outro lado.

    O `accept()` aqui nao e cortesia: e o canal. Fechar um WebSocket ANTES de
    aceitar nao entrega codigo nenhum — o uvicorn transforma o `websocket.close`
    pre-handshake num HTTP 403 e descarta o codigo inteiro
    (`uvicorn/protocols/websockets/websockets_impl.py`, no ramo
    `message_type == "websocket.close"` de antes do handshake: ele so guarda
    `initial_response = (HTTPStatus.FORBIDDEN, [], b"")`). O navegador nao ve
    4401 nem 4403: ve o handshake falhar, e entrega ao `onclose` o codigo 1006.

    O estrago media-se em consultorio. 1006 nao esta na lista de codigos
    terminais do cliente, entao `shouldReconnectRtcSignaling` autoriza a
    reconexao — oito vezes, com recuo exponencial, cerca de 23 segundos contra
    uma recusa que e deterministica e nunca vai mudar de ideia. Depois disso a
    tela mostra a frase generica ("nao foi possivel manter a conexao"), e as
    quatro frases que existem para dizer o motivo — conta errada, saldo,
    convite invalido, cadastro pendente — nunca podem aparecer. Elas foram
    escritas, testadas, e eram inalcancaveis.

    Do lado do profissional o sintoma e pior que a frase errada: se quem foi
    recusado e o PACIENTE, ele nunca entra na sala, nenhum `peer-joined` chega,
    nenhuma oferta e feita, e o painel fica em "Aguardando paciente..." para
    sempre — sem nada na tela que diga que houve uma recusa. Apurado em
    19/09/2026, depois de uma sessao real abandonada apos 2min30 de espera.

    Aceitar primeiro custa um handshake e faz o motivo chegar. O ramo de papel
    invalido desta mesma rota ja fazia certo desde sempre; era o unico, e por
    isso era o unico cujo erro o cliente via.

    O texto de cada codigo NAO viaja daqui: quem o escreve e
    `motivoDaRecusaDeSinalizacao`, no cliente. Duas versoes da mesma frase em
    lados diferentes divergem — e o cliente e quem sabe em que idioma a pessoa
    esta lendo.
    """
    try:
        await websocket.accept()
        await websocket.close(code=code)
    except Exception:
        # Cliente que ja desistiu do handshake. Nao ha a quem informar.
        pass


@app.websocket("/ws/fusion/{session_id}")
async def websocket_fusion(websocket: WebSocket, session_id: str):
    token = str(websocket.query_params.get("token") or "")
    user = _session_user_for_token(token)
    # As duas recusas saiam pelo MESMO 4401, e a tela dizia "esta sessao
    # pertence a outra conta" para as duas. Em 20/09/2026, num atendimento real,
    # foi isso que o profissional leu enquanto o problema era outro: o token de
    # login tinha deixado de valer. Ele foi conferir de qual conta era a sessao,
    # que estava certa, enquanto a acao que resolvia era entrar de novo.
    #
    # Sao causas diferentes, com acoes diferentes, e agora com codigos
    # diferentes: 4401 nao autenticado, 4404 sessao de outra conta.
    if not user:
        await _record_websocket_audit(
            action="connect", session_id=session_id, role="professional",
            outcome="denied", close_code=4401,
        )
        await _recusar_websocket(websocket, 4401)
        return
    if SESSION_OWNERS.get(session_id) != _normalize_email(user.get("email") or ""):
        await _record_websocket_audit(
            action="connect", session_id=session_id, role="professional",
            outcome="denied", close_code=4404,
        )
        await _recusar_websocket(websocket, 4404)
        return
    try:
        context = _require_professional_websocket_access(user)
    except HTTPException as exc:
        await _record_websocket_audit(
            action="connect", session_id=session_id, role="professional",
            outcome="denied", close_code=4402 if exc.status_code == 402 else 1013,
        )
        await _recusar_websocket(websocket, 4402 if exc.status_code == 402 else 1013)
        return
    if not _session_matches_context(session_id, context):
        # REGISTRADO, E NAO RECUSADO. Decisao do dono do produto, 20/09/2026:
        # autoria antes de recorte.
        #
        # Quando esta linha roda, a checagem de dono acima ja provou que quem
        # conecta E o autor desta sessao. Logo este teste so conseguiria barrar
        # ele mesmo, operando sob outra organizacao da propria conta — ele nao
        # protege ninguem de ninguem, porque disso a checagem de dono ja cuidou.
        #
        # E foi o que aconteceu: onze recusas no comeco de um atendimento real,
        # com o paciente ja na sala, e sem saida nenhuma na tela, porque o
        # painel clinico nao tem seletor de organizacao (retirado de proposito
        # — ver lib/contexto-organizacao.ts). A organizacao ativa de um login e
        # escolhida pelo servidor quando a anterior nao esta na lista, entao ela
        # muda entre logins sem ninguem pedir.
        #
        # A divergencia continua sendo anotada, porque ela e sintoma de uma
        # duplicacao de organizacoes que segue aberta no banco.
        await _record_websocket_audit(
            action="connect", session_id=session_id, role="professional",
            outcome="organization_mismatch", context=context,
        )
    connection_id = await manager.connect(websocket, session_id)
    await _record_websocket_audit(
        action="connect", session_id=session_id, role="professional",
        outcome="success", context=context,
    )
    task = asyncio.create_task(froid_stream_loop(session_id, connection_id))
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping": await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(session_id, connection_id); task.cancel()
        await _record_websocket_audit(
            action="disconnect", session_id=session_id, role="professional",
            outcome="success", context=context,
        )
    except Exception:
        manager.disconnect(session_id, connection_id); task.cancel()
        await _record_websocket_audit(
            action="disconnect", session_id=session_id, role="professional",
            outcome="error", context=context,
        )


@app.websocket("/ws/rtc/{session_id}/{role}")
async def websocket_rtc_signaling(websocket: WebSocket, session_id: str, role: str):
    if role not in {"professional", "patient"}:
        await _record_websocket_audit(
            action="connect", session_id=session_id, role=role,
            outcome="denied", close_code=1008,
        )
        await websocket.accept()
        await websocket.send_json({"type": "error", "detail": "role invalido"})
        await websocket.close(code=1008)
        return

    if role == "professional":
        token = str(websocket.query_params.get("token") or "")
        user = _session_user_for_token(token)
        # Mesma separacao da rota de fusao, pelo mesmo motivo: token morto e
        # sessao de outra conta pedem acoes opostas de quem esta na tela.
        if not user:
            await _record_websocket_audit(
                action="connect", session_id=session_id, role=role,
                outcome="denied", close_code=4401,
            )
            await _recusar_websocket(websocket, 4401)
            return
        if SESSION_OWNERS.get(session_id) != _normalize_email(user.get("email") or ""):
            await _record_websocket_audit(
                action="connect", session_id=session_id, role=role,
                outcome="denied", close_code=4404,
            )
            await _recusar_websocket(websocket, 4404)
            return
        try:
            context = _require_professional_websocket_access(user)
        except HTTPException as exc:
            await _record_websocket_audit(
                action="connect", session_id=session_id, role=role,
                outcome="denied", close_code=4402 if exc.status_code == 402 else 1013,
            )
            await _recusar_websocket(websocket, 4402 if exc.status_code == 402 else 1013)
            return
        if not _session_matches_context(session_id, context):
            # Registrado, e nao recusado — mesma razao da rota de fusao logo
            # acima: a checagem de dono ja provou a autoria, e este teste so
            # alcancaria o proprio autor.
            await _record_websocket_audit(
                action="connect", session_id=session_id, role=role,
                outcome="organization_mismatch", context=context,
            )
    else:
        invite_token = str(websocket.query_params.get("invite") or "")
        invite = SESSION_INVITES.get(invite_token)
        if (
            not isinstance(invite, dict)
            or str(invite.get("session_id") or "") != session_id
            or invite.get("status") != "accepted"
            or (
                SESSION_ORGANIZATIONS.get(session_id)
                and _invite_organization_id(invite)
                != SESSION_ORGANIZATIONS.get(session_id)
            )
        ):
            await _record_websocket_audit(
                action="connect", session_id=session_id, role=role,
                outcome="denied", close_code=4403,
            )
            await _recusar_websocket(websocket, 4403)
            return

    await rtc_signals.connect(websocket, session_id, role)
    websocket_organization_id = (
        context.organization_id
        if role == "professional"
        else _invite_organization_id(invite)
    )
    await _record_websocket_audit(
        action="connect", session_id=session_id, role=role,
        outcome="success", context=context if role == "professional" else None,
        organization_id=websocket_organization_id,
    )
    try:
        while True:
            message = await websocket.receive_json()
            if not isinstance(message, dict):
                continue
            await rtc_signals.relay(session_id, role, message)
    except WebSocketDisconnect:
        peer_socket = rtc_signals.disconnect(session_id, role, websocket)
        if peer_socket:
            await rtc_signals._safe_send(
                peer_socket,
                {"type": "peer-left", "role": role},
            )
        await _record_websocket_audit(
            action="disconnect", session_id=session_id, role=role,
            outcome="success", context=context if role == "professional" else None,
            organization_id=websocket_organization_id,
        )
    except Exception:
        peer_socket = rtc_signals.disconnect(session_id, role, websocket)
        if peer_socket:
            await rtc_signals._safe_send(
                peer_socket,
                {"type": "peer-left", "role": role},
            )
        await _record_websocket_audit(
            action="disconnect", session_id=session_id, role=role,
            outcome="error", context=context if role == "professional" else None,
            organization_id=websocket_organization_id,
        )


@app.get("/api/legal/documents")
def legal_documents(jurisdiction: str = "BR"):
    """Public, versioned copy used by every acceptance surface."""
    normalized_jurisdiction = _normalize_legal_jurisdiction(jurisdiction)
    return {
        **public_legal_catalog(),
        "jurisdiction": normalized_jurisdiction,
        "acceptance_required": _legal_acceptance_required(normalized_jurisdiction),
    }


# Teto de entrada da rota PUBLICA de simulacao. Nao e regra comercial: e
# defesa de uma rota sem autenticacao. Efetivo acima disso nao e empresa, e
# multiplicacao de inteiro gigante so serve para gastar CPU de graca.
NR1_PRICING_MAX_TRABALHADORES = 200_000
NR1_PRICING_MAX_ESTABELECIMENTOS = 5_000


def _nr1_pricing_tabela_vigente() -> tuple[dict, str]:
    """A tabela comercial ativa, e DE ONDE ela veio.

    Le do Postgres quando ha espelho, e confere a digital gravada contra a
    recalculada antes de deixar qualquer coisa precificar. Tabela adulterada no
    banco nao produz preco errado: produz recusa, como no motor de origem.

    Sem espelho, a unica tabela que existe e a do modulo — e a resposta declara
    isso em vez de fingir que veio do banco. A migration 032 semeia exatamente
    os mesmos numeros, e `test_pricing_nr1.py` compara os dois lado a lado, de
    modo que a divergencia falha na bateria e nao em producao.
    """
    try:
        do_banco = TENANT_STORE.nr1_active_pricing_table()
    except Exception:
        LOGGER.exception("Unable to read NR-1 pricing table")
        raise HTTPException(
            status_code=503,
            detail="tabela comercial indisponível no momento",
        )
    if do_banco is None:
        return pricing_nr1.TABELA_VIGENTE, "modulo"
    gravado = str(do_banco.pop("configHash", ""))
    if not hmac.compare_digest(gravado, pricing_nr1.pricing_hash(do_banco)):
        # O nome do erro e o do motor de origem de proposito: quem conhece um
        # reconhece o outro. E a recusa e o comportamento correto — precificar
        # com tabela cuja digital nao fecha produziria proposta que ninguem
        # consegue reproduzir depois.
        LOGGER.error("PRICING_HASH_MISMATCH on active NR-1 pricing table")
        raise HTTPException(
            status_code=503,
            detail=(
                "PRICING_HASH_MISMATCH: a tabela comercial ativa no banco não "
                "confere com a própria impressão digital, e por isso nada é "
                "precificado até que seja corrigida."
            ),
        )
    return do_banco, "postgres"


def _nr1_pricing_com_rotulos(calculo: dict) -> dict:
    """Todo valor em centavos sai TAMBEM escrito, e por UM formatador so.

    Existe porque o painel formatava a memoria de calculo com
    `toLocaleString("pt-BR")` e imprimia o total com o rotulo do servidor — na
    MESMA tabela. O `toLocaleString` separa "R$" do numero com espaco NAO
    SEPARAVEL (U+00A0) e `formatar_brl` usa espaco comum (U+0020): duas
    convencoes tipograficas diferentes, uma embaixo da outra, no documento que
    sustenta o preco. Formatar no servidor deixa uma fonte so.
    """
    calculo["monthlyTotalLabel"] = pricing_nr1.formatar_brl(calculo["monthlyTotalCents"])
    calculo["perWorkerMonthLabel"] = pricing_nr1.formatar_brl(
        calculo["perWorkerMonthCents"]
    )
    calculo["baseSubtotalLabel"] = pricing_nr1.formatar_brl(calculo["baseSubtotalCents"])
    calculo["tierBreakdown"] = [
        {**faixa, "subtotalLabel": pricing_nr1.formatar_brl(faixa["subtotalCents"])}
        for faixa in calculo["tierBreakdown"]
    ]
    return calculo


def _nr1_pricing_tabela_publica() -> dict:
    """A tabela vigente como o site e o painel a leem."""
    tabela, procedencia = _nr1_pricing_tabela_vigente()
    return {
        "source": procedencia,
        "code": tabela["code"],
        "version": tabela["version"],
        "validFrom": tabela["validFrom"],
        "baseEstablishmentCents": tabela["baseEstablishmentCents"],
        "baseEstablishmentLabel": pricing_nr1.formatar_brl(
            tabela["baseEstablishmentCents"]
        ),
        "tiers": [
            {
                "order": faixa["order"],
                "lowerBound": faixa["lowerBound"],
                "upperBound": faixa["upperBound"],
                "workerPriceCents": faixa["workerPriceCents"],
                "workerPriceLabel": pricing_nr1.formatar_brl(faixa["workerPriceCents"]),
            }
            for faixa in tabela["tiers"]
        ],
        "sha256": pricing_nr1.pricing_hash(tabela),
    }


@app.get("/api/nr1/pricing/table")
def nr1_pricing_table():
    """A tabela comercial vigente, com a digital. Publica: ja esta impressa no site."""
    return _nr1_pricing_tabela_publica()


@app.get("/api/nr1/pricing/simulate")
def nr1_pricing_simulate(trabalhadores: int, estabelecimentos: int = 1):
    """Valor mensal e por trabalhador, com a memoria de calculo e a digital.

    Publica e sem gravacao. Gravar aqui encheria a tabela de evidencia com
    trafego anonimo e tiraria dela justamente o que a torna prova: cada linha
    corresponder a uma cotacao de alguem. O registro acontece no aceite, onde
    existe organizacao.
    """
    if trabalhadores > NR1_PRICING_MAX_TRABALHADORES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"efetivo acima de {NR1_PRICING_MAX_TRABALHADORES:,} trabalhadores "
                "nao e simulado por esta rota; fale com o time comercial"
            ).replace(",", "."),
        )
    if estabelecimentos > NR1_PRICING_MAX_ESTABELECIMENTOS:
        raise HTTPException(
            status_code=400, detail="número de estabelecimentos acima do simulável"
        )
    tabela, procedencia = _nr1_pricing_tabela_vigente()
    try:
        calculo = pricing_nr1.simular(trabalhadores, estabelecimentos, tabela)
    except pricing_nr1.TabelaInvalida as erro:
        # A mensagem do motor ja diz QUAL regra falhou. Trocar por "dados
        # invalidos" obrigaria quem esta na tela a adivinhar.
        raise HTTPException(status_code=400, detail=str(erro))
    calculo = _nr1_pricing_com_rotulos(calculo)
    calculo["pricingTable"] = {
        **calculo["pricingTable"],
        "baseEstablishmentCents": tabela["baseEstablishmentCents"],
        "source": procedencia,
    }
    return calculo


def _midia_turn() -> tuple[bool, str]:
    """A sonda, blindada: /health nunca pode cair por causa dela.

    Health que quebra quando a checagem quebra e pior que health incompleto —
    quem o consulta perde a informacao toda, inclusive a que estava boa.
    """
    try:
        return turn_reachable()
    except Exception:
        LOGGER.exception("Unable to probe TURN")
        return False, "falha ao sondar o TURN"


@app.get("/health")
def health():
    return {
        "status": "ok",
        "active_sessions": len(manager.active_sessions),
        "persistence": TENANT_STORE.status(),
        "tenant_authorization_mode": FROID_TENANT_AUTHORIZATION_MODE,
        "tenant_enforcement_organizations": len(
            FROID_TENANT_ENFORCEMENT_ORGANIZATIONS
        ),
        "media": {
            # `turn_configured` responde "as variaveis estao preenchidas".
            # `turn_reachable` responde "alguem atende naquela porta". Sao
            # perguntas diferentes, e por muito tempo so a primeira era feita:
            # numa consulta real as variaveis estavam certas, o contêiner do
            # relay nunca havia subido, e nada no sistema ligava as duas
            # coisas. Quem le /health precisa das duas respostas.
            "turn_configured": bool(FROID_TURN_URLS and FROID_TURN_SECRET),
            "turn_reachable": _midia_turn()[0],
            "turn_detail": _midia_turn()[1],
            "ice_transport_policy": FROID_ICE_TRANSPORT_POLICY,
        },
    }


@app.get("/ready")
def readiness():
    result = TENANT_STORE.readiness()
    legal_catalog = public_legal_catalog()
    any_legal_acceptance_required = any(
        FROID_LEGAL_ACCEPTANCE_REQUIRED_BY_JURISDICTION.values()
    )
    security_checks = {
        "clinical_record_encryption_configured": bool(CLINICAL_TEXT_CIPHER),
        # Era `bool(...)`: qualquer string nao-vazia passava. E esta a chave
        # que sustenta o anonimato do trabalhador no NR-1 — o HMAC da
        # matricula. Chave curta se reconstroi por forca bruta a partir da
        # folha de pagamento que o empregador ja tem.
        "datamart_pseudonym_key_configured": FROID_DATAMART_PSEUDONYM_KEY_FORTE,
        "google_token_encryption_configured": (
            bool(TOKEN_CIPHER) if _calendar_configured() else True
        ),
        "rtc_relay_configured": (
            bool(FROID_TURN_URLS and FROID_TURN_SECRET)
            if FROID_REQUIRE_TURN
            else True
        ),
        # A checagem que muda o veredito. Com FROID_REQUIRE_TURN ligado, o
        # servidor declara que a chamada DEPENDE do relay — e entao "as
        # variaveis estao preenchidas" nao e resposta: o que decide se a
        # sessao conecta e o relay atender.
        "rtc_relay_reachable": (
            _midia_turn()[0] if FROID_REQUIRE_TURN else True
        ),
    }
    billing_checks = {
        "stripe_secret_configured": bool(STRIPE_SECRET_KEY),
        "stripe_webhook_secret_configured": bool(STRIPE_WEBHOOK_SECRET),
        "subscription_prices_configured": all(STRIPE_SUBSCRIPTION_PRICE_IDS.values()),
        "subscription_persistence_enabled": TENANT_STORE.enabled,
    }
    result["checks"]["subscriptions_required"] = FROID_SUBSCRIPTIONS_REQUIRED
    # A liberacao previa acabou em 09/09/2026. Publicar aqui o portao que de
    # fato existe evita que uma sonda continue vigiando uma chave retirada e
    # conclua, do silencio, que esta tudo como antes.
    result["professional_access_gate"] = "suspension_only"
    result["blocked_professional_access"] = len(_contas_bloqueadas())
    result["checks"].update(security_checks)
    result["checks"].update(billing_checks)
    result["checks"]["legal_supplier_configured"] = (
        bool(legal_catalog["supplier"].get("configured"))
        if any_legal_acceptance_required else True
    )
    result["checks"]["legal_audit_hmac_configured"] = (
        _legal_audit_key_configured()
        if any_legal_acceptance_required else True
    )
    result["checks"]["legal_ledger_persistence_enabled"] = (
        TENANT_STORE.enabled if any_legal_acceptance_required else True
    )
    if not all(security_checks.values()):
        result["ready"] = False
    if FROID_SUBSCRIPTIONS_REQUIRED and not all(billing_checks.values()):
        result["ready"] = False
    if any_legal_acceptance_required and not (
        legal_catalog["supplier"].get("configured")
        and _legal_audit_key_configured()
        and TENANT_STORE.enabled
    ):
        result["ready"] = False
    return JSONResponse(status_code=200 if result["ready"] else 503, content=result)

@app.post("/session/create")
def create_session(request: Request):
    user = _require_current_user(request)
    context = _require_professional_feature_access(request)
    # O outro ponto de inicio: aqui a sessao passa a existir e ganha dono.
    # Bloquear nos dois — aqui e em /api/session-invites — cobre a sessao
    # presencial e a remota sem alcancar reconexao de socket (que reaproveita um
    # session_id ja criado) nem o salvamento do relatorio.
    org_v2 = bool(context and _organization_uses_psique_v2(context.organization_id))
    if not org_v2 and _trial_blocks_new_session(user.get("email") or ""):
        raise HTTPException(status_code=402, detail=_trial_block_detail(user.get("email") or ""))
    bloqueio_v2 = _psique_v2_start_block_detail(context) if org_v2 else ""
    if bloqueio_v2:
        raise HTTPException(status_code=402, detail=bloqueio_v2)
    # Cota por membro: vale para V1 e V2, e e o unico ponto em que o limite
    # atribuido pelo responsavel barra uma sessao (a cobranca nunca recusa).
    bloqueio_de_cota = _member_quota_block_detail(context)
    if bloqueio_de_cota:
        raise HTTPException(status_code=402, detail=bloqueio_de_cota)
    session_id = str(uuid.uuid4())
    SESSION_OWNERS[session_id] = _normalize_email(user.get("email") or "")
    if context:
        SESSION_ORGANIZATIONS[session_id] = context.organization_id
    _save_identity_state()
    return {"session_id": session_id, "organization_id": context.organization_id if context else ""}

@app.post("/api/session-invites")
async def create_session_invite(request: Request):
    current_user = _require_current_user(request)
    context = _require_professional_feature_access(request)
    # Ponto de inicio explicito de uma sessao. O bloqueio da cortesia vive aqui,
    # e nao dentro de _require_professional_feature_access, porque aquele portao
    # e compartilhado por dezoito endpoints — entre eles /api/session-summary,
    # que roda no FIM do atendimento. Bloquear la derrubaria sessao em
    # andamento, que e exatamente o que este item nao pode fazer.
    # Revisao 06/10/2026: a cortesia V1 nao barra conta ja no V2 (quem esgotou a
    # cortesia e comprou V2 ficava preso); o portao V2 decide. Leituras de banco
    # fora do laco de eventos, para nao travar sessoes ao vivo.
    org_v2 = bool(context and await asyncio.to_thread(
        _organization_uses_psique_v2, context.organization_id))
    if not org_v2 and _trial_blocks_new_session(current_user.get("email") or ""):
        raise HTTPException(status_code=402, detail=_trial_block_detail(current_user.get("email") or ""))
    bloqueio_v2 = (await asyncio.to_thread(_psique_v2_start_block_detail, context)
                   if org_v2 else "")
    if bloqueio_v2:
        raise HTTPException(status_code=402, detail=bloqueio_v2)
    body = await request.json()
    professional_email = _normalize_email(current_user.get("email") or "")
    patient_name = str(body.get("patient_name") or "").strip()
    patient_email = _normalize_email(body.get("patient_email") or "")
    patient_phone = _digits_only(body.get("patient_phone") or "")
    payment_mode = str(body.get("payment_mode") or "").strip().lower()
    pix_code = str(body.get("pix_code") or "").strip()
    package_sessions = int(body.get("package_sessions") or 0)
    session_value_cents = _parse_money_cents(
        body.get("session_value_cents")
        if body.get("session_value_cents") is not None
        else body.get("session_value")
    )
    session_id = str(body.get("session_id") or f"froid-{uuid.uuid4().hex[:12]}")
    session_mode = str(body.get("session_mode") or "remote").strip().lower()
    spoken_language = normalize_session_locale(body.get("spoken_language"))
    analysis_language = normalize_session_locale(
        body.get("analysis_language"), spoken_language
    )
    report_locale = normalize_session_locale(
        body.get("report_locale"), analysis_language
    )
    patient_ui_locale = normalize_session_locale(
        body.get("patient_ui_locale"), spoken_language
    )
    if session_mode not in {"remote", "presential_mobile"}:
        raise HTTPException(status_code=400, detail="modalidade de sessão inválida")
    if not _session_matches_context(session_id, context):
        raise HTTPException(status_code=409, detail="sessão pertence a outra organização")
    existing_owner = _normalize_email(SESSION_OWNERS.get(session_id) or "")
    if existing_owner and existing_owner != professional_email:
        raise HTTPException(status_code=409, detail="sessão pertence a outro profissional")

    if not patient_name:
        raise HTTPException(status_code=400, detail="Nome do paciente obrigatório")
    if not patient_email and not patient_phone:
        raise HTTPException(status_code=400, detail="Informe email ou WhatsApp do paciente")
    if payment_mode not in {"package", "single"}:
        raise HTTPException(status_code=400, detail="payment_mode deve ser package ou single")
    if session_value_cents <= 0:
        raise HTTPException(status_code=400, detail="Informe o valor da sessão")
    if payment_mode == "package" and package_sessions <= 0:
        raise HTTPException(status_code=400, detail="Informe o número de sessões do pacote")
    if payment_mode == "single" and not pix_code:
        raise HTTPException(status_code=400, detail="Código PIX obrigatório para sessão avulsa")
    if patient_email:
        recusa = await _dominio_que_nao_recebe(
            patient_email, "o paciente não receberia nada nesse endereço", "session-invites",
        )
        if recusa:
            return recusa

    contact_key = _patient_contact_key(patient_email, patient_phone)
    known_patient_id = PATIENTS_BY_CONTACT.get(contact_key)
    token = secrets.token_urlsafe(24)
    base_url = body.get("base_url") or ""
    invite_url = _public_invite_url(base_url, token)
    patient_session_url = _public_patient_session_url(base_url, session_id, token)
    now = _utc_now_iso()
    package_total_cents = (
        session_value_cents * package_sessions if payment_mode == "package" else session_value_cents
    )
    # Decisão do profissional, tomada no convite: este paciente poderá ver as
    # próprias sessões e relatórios na área dele? Aqui a ausência do campo NEGA:
    # corpo que não afirma nada não libera dado clínico, e é essa a garantia que
    # este `bool(...)` sustenta. O padrão do produto é outra coisa e vive na
    # tela — desde 20/09/2026 o formulário de convite manda a caixa marcada.
    # Cadastros anteriores a este controle seguem como estão; quem trata disso é
    # _patient_results_enabled.
    patient_results_enabled = bool(body.get("patient_results_enabled"))

    invite = {
        "id": str(uuid.uuid4()),
        "token": token,
        "session_id": session_id,
        "session_mode": session_mode,
        "patient_results_enabled": patient_results_enabled,
        "spoken_language": spoken_language,
        "analysis_language": analysis_language,
        "report_locale": report_locale,
        "patient_ui_locale": patient_ui_locale,
        "status": "pending",
        "patient_id": known_patient_id,
        "patient_known": bool(known_patient_id),
        "patient_name": patient_name,
        "patient_email": patient_email,
        "patient_phone": patient_phone,
        "professional_email": professional_email,
        "organization_id": context.organization_id if context else "",
        "payment": {
            "mode": payment_mode,
            "package_sessions": package_sessions if payment_mode == "package" else 0,
            "session_value_cents": session_value_cents,
            "session_value_brl": _format_brl(session_value_cents),
            "package_total_cents": package_total_cents,
            "package_total_brl": _format_brl(package_total_cents),
            "pix_code": pix_code if payment_mode == "single" else "",
            "payment_status": "prearranged" if payment_mode == "package" else "pending_pix",
        },
        "invite_url": invite_url,
        "patient_session_url": patient_session_url,
        "created_at": now,
        "expires_at": body.get("expires_at") or "",
        "accepted_at": "",
    }
    invite["whatsapp_message"] = _build_whatsapp_message(invite)
    invite["whatsapp_url"] = (
        f"https://wa.me/{patient_phone}?text={quote(invite['whatsapp_message'])}"
        if patient_phone
        else ""
    )
    SESSION_INVITES[token] = invite
    SESSION_OWNERS[session_id] = professional_email
    if context:
        SESSION_ORGANIZATIONS[session_id] = context.organization_id
    _record_session_event("invite_created", invite)
    _save_identity_state()
    return invite


@app.get("/api/sessions/{session_id}/configuration")
async def get_professional_session_configuration(session_id: str, request: Request):
    """Return server-authoritative session language and modality."""
    current_user = _require_current_user(request)
    # A chamada FICA — ela é o portão de acesso e levanta sozinha quando recusa.
    # O que saiu foi o valor de retorno, que não tem mais leitor aqui.
    _require_professional_feature_access(request)
    professional_email = _normalize_email(current_user.get("email") or "")
    # O recorte por organização saiu daqui em 20/09/2026, pela mesma razão das
    # rotas de WebSocket: a autoria já é exigida na linha de cima, no mesmo
    # `if`. Com ela satisfeita, o recorte só alcançava o próprio autor — e o que
    # ele produzia era um 404 "configuração da sessão não encontrada" sobre uma
    # sessão que existe e é dele, no meio do atendimento.
    #
    # A divergência não deixa de ser vista: o canal de análise da mesma sessão a
    # grava como `"outcome":"organization_mismatch"` no log de auditoria.
    invite = next(
        (
            item
            for item in SESSION_INVITES.values()
            if str(item.get("session_id") or "") == session_id
            and _normalize_email(item.get("professional_email") or "") == professional_email
        ),
        None,
    )
    if not invite:
        raise HTTPException(status_code=404, detail="configuração da sessão não encontrada")
    spoken_language = normalize_session_locale(invite.get("spoken_language"))
    analysis_language = normalize_session_locale(invite.get("analysis_language"), spoken_language)
    report_locale = normalize_session_locale(invite.get("report_locale"), analysis_language)
    patient_ui_locale = normalize_session_locale(invite.get("patient_ui_locale"), spoken_language)
    return {
        "session_id": session_id,
        "session_mode": invite.get("session_mode") or "remote",
        "spoken_language": spoken_language,
        "analysis_language": analysis_language,
        "report_locale": report_locale,
        "patient_ui_locale": patient_ui_locale,
        "patient": {
            "id": invite.get("patient_id") or "",
            "name": invite.get("patient_name") or "",
            "email": invite.get("patient_email") or "",
            "phone": invite.get("patient_phone") or "",
        },
    }


@app.get("/api/professional/receivables")
async def professional_receivables(request: Request):
    user = _require_current_user(request)
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=403, detail="contexto organizacional indisponível")
    owner_email = _normalize_email(user.get("email") or "")
    grouped: Dict[str, dict] = {}

    for invite in SESSION_INVITES.values():
        if not isinstance(invite, dict) or not _can_access_invite_finance(
            invite, owner_email, context.organization_id if context else ""
        ):
            continue
        key = _invite_patient_key(invite)
        patient = _invite_patient_identity(invite)
        payment = invite.get("payment") if isinstance(invite.get("payment"), dict) else {}
        due_cents = _receivable_due_cents(invite)
        received_cents = min(_receivable_received_cents(invite), due_cents)
        row = grouped.setdefault(
            key,
            {
                "patient_key": key,
                "patient": patient,
                "total_due_cents": 0,
                "total_received_cents": 0,
                "total_pending_cents": 0,
                "session_count": 0,
                "package_count": 0,
                "single_count": 0,
                "last_invite_at": "",
                "items": [],
            },
        )
        row["total_due_cents"] += due_cents
        row["total_received_cents"] += received_cents
        row["session_count"] += max(1, _local_int(payment.get("package_sessions") or 1))
        if payment.get("mode") == "package":
            row["package_count"] += 1
        else:
            row["single_count"] += 1
        created_at = str(invite.get("created_at") or "")
        if created_at > str(row.get("last_invite_at") or ""):
            row["last_invite_at"] = created_at
        row["items"].append(_receivable_item(invite))

    rows = []
    for row in grouped.values():
        row["total_pending_cents"] = max(0, row["total_due_cents"] - row["total_received_cents"])
        row["status"] = _receivable_status(row["total_due_cents"], row["total_received_cents"])
        row["total_due_brl"] = _format_brl(row["total_due_cents"])
        row["total_received_brl"] = _format_brl(row["total_received_cents"])
        row["total_pending_brl"] = _format_brl(row["total_pending_cents"])
        rows.append(row)

    status_rank = {"pendente": 0, "parcial": 1, "sem_valor": 2, "recebido": 3}
    rows.sort(
        key=lambda item: (
            status_rank.get(str(item.get("status") or ""), 9),
            item.get("patient", {}).get("name") or "",
        )
    )
    totals_due = sum(_local_int(row["total_due_cents"]) for row in rows)
    totals_received = sum(_local_int(row["total_received_cents"]) for row in rows)
    return {
        "rows": rows,
        "summary": {
            "patients": len(rows),
            "total_due_cents": totals_due,
            "total_received_cents": totals_received,
            "total_pending_cents": max(0, totals_due - totals_received),
            "total_due_brl": _format_brl(totals_due),
            "total_received_brl": _format_brl(totals_received),
            "total_pending_brl": _format_brl(max(0, totals_due - totals_received)),
        },
    }


@app.post("/api/professional/receivables/update")
async def update_professional_receivable(request: Request):
    user = _require_current_user(request)
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=403, detail="contexto organizacional indisponível")
    owner_email = _normalize_email(user.get("email") or "")
    body = await request.json()
    patient_key = str(body.get("patient_key") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    received_cents = body.get("received_cents")
    if not patient_key:
        raise HTTPException(status_code=400, detail="patient_key obrigatório")
    if action not in {"paid", "pending", "partial"}:
        raise HTTPException(status_code=400, detail="action deve ser paid, pending ou partial")

    matching = [
        invite
        for invite in SESSION_INVITES.values()
        if isinstance(invite, dict)
        and _invite_patient_key(invite) == patient_key
        and _can_access_invite_finance(
            invite, owner_email, context.organization_id if context else ""
        )
    ]
    if not matching:
        raise HTTPException(status_code=404, detail="Recebimento não encontrado")

    remaining_partial = max(0, _local_int(received_cents)) if action == "partial" else 0
    now = _utc_now_iso()
    for invite in matching:
        payment = invite.setdefault("payment", {})
        due_cents = _receivable_due_cents(invite)
        if action == "paid":
            payment["received_cents"] = due_cents
            payment["payment_status"] = "paid"
            payment["received_at"] = now
        elif action == "pending":
            payment["received_cents"] = 0
            payment["payment_status"] = "pending_pix" if payment.get("mode") == "single" else "prearranged"
            payment["received_at"] = ""
        else:
            applied = min(due_cents, remaining_partial)
            payment["received_cents"] = applied
            payment["payment_status"] = "partial" if applied < due_cents else "paid"
            payment["received_at"] = now if applied else ""
            remaining_partial = max(0, remaining_partial - applied)
    _save_identity_state()
    return {"updated": True, "patient_key": patient_key}


@app.get("/api/admin/overview")
async def admin_overview(request: Request):
    _require_admin_user(request)
    reports = [
        report
        for report in _load_session_reports().values()
        if isinstance(report, dict)
    ]
    professional_rows = []
    for email, profile in PROFESSIONAL_PROFILES.items():
        if not isinstance(profile, dict):
            continue
        access = _professional_access_status(email)
        professional_reports = [
            report for report in reports if _report_owner_email(report) == _normalize_email(email)
        ]
        professional_invites = [
            invite
            for invite in SESSION_INVITES.values()
            if isinstance(invite, dict)
            and _normalize_email(invite.get("professional_email") or "") == _normalize_email(email)
        ]
        due_cents = sum(_receivable_due_cents(invite) for invite in professional_invites)
        received_cents = sum(
            min(_receivable_received_cents(invite), _receivable_due_cents(invite))
            for invite in professional_invites
        )
        professional_rows.append(
            {
                "email": email,
                "name": profile.get("owner_name") or profile.get("organization_name") or email,
                "account_type": profile.get("account_type") or "",
                "payment_status": profile.get("payment_status") or "",
                "selected_plan": profile.get("selected_plan") or "",
                "total_sessions": access.get("total_sessions", 0),
                "used_sessions": access.get("used_sessions", 0),
                "remaining_sessions": access.get("remaining_sessions", 0),
                # Conta na carteira V2: os numeros acima sao do V1 (zerados na conta
                # nova, congelados na convertida); a tela avisa em vez de mostra-los.
                "psique_v2": _conta_no_psique_v2(email, profile),
                "access_blocked": access.get("access_blocked", False),
                "access_block_status": access.get("access_block_status", ""),
                "reports_count": len(professional_reports),
                "patients_count": len({
                    str((report.get("patient") or {}).get("id") or report.get("patientId") or report.get("patientName") or "")
                    for report in professional_reports
                    if isinstance(report, dict)
                }),
                "invites_count": len(professional_invites),
                "due_cents": due_cents,
                "received_cents": received_cents,
                "pending_cents": max(0, due_cents - received_cents),
                "due_brl": _format_brl(due_cents),
                "received_brl": _format_brl(received_cents),
                "pending_brl": _format_brl(max(0, due_cents - received_cents)),
                "updated_at": profile.get("updated_at") or "",
            }
        )

    patient_rows = []
    for patient_id, patient in PATIENTS.items():
        if not isinstance(patient, dict):
            continue
        patient_reports = [
            report
            for report in reports
            if str((report.get("patient") or {}).get("id") or report.get("patientId") or "") == str(patient_id)
        ]
        # Quem atende este paciente, deduzido dos relatorios que existem sobre
        # ele. Um paciente pode ser atendido por mais de um profissional --
        # encaminhamento, segunda opiniao, troca de terapeuta -- e a lista
        # administrativa nao mostrava nenhum deles.
        atendentes = []
        for email_atendente in sorted(
            {
                _report_owner_email(report)
                for report in patient_reports
                if _report_owner_email(report)
            }
        ):
            perfil = PROFESSIONAL_PROFILES.get(email_atendente) or {}
            atendentes.append(
                {
                    "email": email_atendente,
                    "name": perfil.get("owner_name")
                    or perfil.get("organization_name")
                    or email_atendente,
                }
            )

        patient_rows.append(
            {
                "id": patient_id,
                "name": patient.get("name") or "Paciente sem nome",
                "email": patient.get("email") or "",
                "phone": patient.get("phone") or "",
                "sessions_count": len(patient_reports),
                "professionals": atendentes,
                "created_at": patient.get("created_at") or "",
                "updated_at": patient.get("updated_at") or "",
            }
        )

    total_due = sum(_local_int(row.get("due_cents")) for row in professional_rows)
    total_received = sum(_local_int(row.get("received_cents")) for row in professional_rows)
    professional_rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    patient_rows.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
    return {
        "summary": {
            "professionals": len(professional_rows),
            # Deixou de existir fila de aprovacao para o operador processar.
            # O numero que sobrou e o que ele de fato precisa acompanhar: quantos
            # acessos ELE cortou. Manter o contador antigo, sempre em zero,
            # seria uma caixa vazia dizendo que nao ha nada a fazer sobre algo
            # que ja nao existe.
            "blocked_professional_access": sum(
                1 for row in professional_rows if row.get("access_blocked")
            ),
            "patients": len(patient_rows),
            "session_reports": len(reports),
            "invites": len(SESSION_INVITES),
            "total_due_cents": total_due,
            "total_received_cents": total_received,
            "total_pending_cents": max(0, total_due - total_received),
            "total_due_brl": _format_brl(total_due),
            "total_received_brl": _format_brl(total_received),
            "total_pending_brl": _format_brl(max(0, total_due - total_received)),
        },
        "professionals": professional_rows,
        "patients": patient_rows[:300],
    }


@app.get("/api/admin/professionals/{professional_email}")
async def admin_professional_detail(professional_email: str, request: Request):
    _require_admin_user(request)
    email = _normalize_email(unquote(professional_email))
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profissional não encontrado")
    _record_admin_audit_event(
        request,
        action="admin_open_professional",
        target=email,
        resource_type="professional",
        detail={"profile_id": profile.get("id") or ""},
    )

    reports = [
        _report_for_api(_enrich_report_patient(report))
        for report in _load_session_reports().values()
        if isinstance(report, dict) and _report_owner_email(report) == email
    ]
    reports.sort(
        key=lambda report: str(report.get("createdAt") or report.get("created_at") or ""),
        reverse=True,
    )
    invites = [
        invite
        for invite in SESSION_INVITES.values()
        if isinstance(invite, dict)
        and _normalize_email(invite.get("professional_email") or "") == email
    ]
    invites.sort(key=lambda invite: str(invite.get("created_at") or ""), reverse=True)

    patient_map: Dict[str, dict] = {}
    for invite in invites:
        patient = _invite_patient_identity(invite)
        key = str(patient.get("id") or patient.get("email") or patient.get("phone") or patient.get("name") or "")
        if key:
            patient_map[key] = patient
    for report in reports:
        patient = report.get("patient") if isinstance(report.get("patient"), dict) else {}
        key = str(patient.get("id") or report.get("patientId") or report.get("patientName") or "")
        if key:
            patient_map[key] = {
                "id": patient.get("id") or report.get("patientId") or "",
                "name": patient.get("name") or report.get("patientName") or "Paciente sem nome",
                "email": patient.get("email") or "",
                "phone": patient.get("phone") or "",
                "document": patient.get("document") or report.get("patientDocument") or "",
            }

    receivable_items = []
    due_cents = 0
    received_cents = 0
    for invite in invites:
        item = _receivable_item(invite)
        due_cents += _local_int(item.get("due_cents"))
        received_cents += _local_int(item.get("received_cents"))
        receivable_items.append(
            {
                **item,
                "patient": _invite_patient_identity(invite),
                "status": invite.get("status") or "",
            }
        )

    report_rows = []
    for report in reports[:120]:
        session_average = report.get("sessionAverage") if isinstance(report.get("sessionAverage"), dict) else {}
        report_rows.append(
            {
                "session_id": report.get("sessionId") or report.get("session_id") or "",
                "created_at": report.get("createdAt") or report.get("created_at") or "",
                "patient": report.get("patient") or {},
                "ipm": session_average.get("ipmAvg"),
                "idm": session_average.get("idmAvg"),
                "dominant_zone": session_average.get("dominantZone"),
                "theme": session_average.get("theme") or session_average.get("dominantTheme") or "",
                "summary": ((report.get("sessionSummary") or {}) if isinstance(report.get("sessionSummary"), dict) else {}).get("summary") or "",
            }
        )

    return {
        "profile": profile,
        "access_status": _professional_access_status(email),
        "summary": {
            "patients": len(patient_map),
            "reports": len(reports),
            "invites": len(invites),
            "total_due_cents": due_cents,
            "total_received_cents": received_cents,
            "total_pending_cents": max(0, due_cents - received_cents),
            "total_due_brl": _format_brl(due_cents),
            "total_received_brl": _format_brl(received_cents),
            "total_pending_brl": _format_brl(max(0, due_cents - received_cents)),
        },
        "patients": list(patient_map.values())[:300],
        "receivables": receivable_items[:300],
        "reports": report_rows,
    }


@app.get("/api/admin/patients/{patient_id}")
async def admin_patient_detail(patient_id: str, request: Request):
    """Perfil TRANSVERSAL do paciente para o administrador: reúne os relatórios
    do paciente de TODOS os profissionais (a página do profissional é escopada
    ao dono; esta não). Somente leitura."""
    _require_admin_user(request)
    pid = unquote(patient_id)
    patient = PATIENTS.get(pid) if isinstance(PATIENTS.get(pid), dict) else None

    reports = []
    for report in _load_session_reports().values():
        if not isinstance(report, dict):
            continue
        rp = report.get("patient") if isinstance(report.get("patient"), dict) else {}
        rid = str(rp.get("id") or report.get("patientId") or "")
        if rid != str(pid):
            continue
        reports.append(_report_for_api(_enrich_report_patient(report)))
    reports.sort(
        key=lambda report: str(report.get("createdAt") or report.get("created_at") or ""),
        reverse=True,
    )

    if patient is None and not reports:
        raise HTTPException(status_code=404, detail="paciente não encontrado")

    _record_admin_audit_event(
        request,
        action="admin_open_patient",
        target=str(pid),
        resource_type="patient",
        detail={"reports": len(reports)},
    )

    # Identidade consolidada (preferindo o cadastro; caindo no relatório).
    latest_rp = (reports[0].get("patient") if reports else {}) or {}
    identity = {
        "id": str(pid),
        "name": (patient or {}).get("name") or latest_rp.get("name") or "Paciente sem nome",
        "email": (patient or {}).get("email") or latest_rp.get("email") or "",
        "phone": (patient or {}).get("phone") or latest_rp.get("phone") or "",
        "created_at": (patient or {}).get("created_at") or "",
        "updated_at": (patient or {}).get("updated_at") or "",
    }

    professionals: Dict[str, dict] = {}
    report_rows = []
    for report in reports[:200]:
        owner = _report_owner_email(report)
        owner_profile = PROFESSIONAL_PROFILES.get(owner) if isinstance(PROFESSIONAL_PROFILES.get(owner), dict) else {}
        owner_name = (owner_profile or {}).get("owner_name") or (owner_profile or {}).get("organization_name") or owner
        if owner:
            professionals[owner] = {"email": owner, "name": owner_name}
        session_average = report.get("sessionAverage") if isinstance(report.get("sessionAverage"), dict) else {}
        report_rows.append(
            {
                "session_id": report.get("sessionId") or report.get("session_id") or "",
                "created_at": report.get("createdAt") or report.get("created_at") or "",
                "professional_email": owner,
                "professional_name": owner_name,
                "ipm": session_average.get("ipmAvg"),
                "idm": session_average.get("idmAvg"),
                "dominant_zone": session_average.get("dominantZone"),
                "coherence": session_average.get("coherenceStatus") or "",
                "theme": session_average.get("theme") or session_average.get("dominantTheme") or "",
                "summary": ((report.get("sessionSummary") or {}) if isinstance(report.get("sessionSummary"), dict) else {}).get("summary") or "",
            }
        )

    return {
        "patient": identity,
        "summary": {
            "reports": len(reports),
            "professionals": len(professionals),
        },
        "professionals": list(professionals.values()),
        "reports": report_rows,
    }


@app.post("/api/admin/professionals/{professional_email}/access-approval")
async def admin_professional_access_approval(professional_email: str, request: Request):
    admin = _require_admin_user(request)
    email = _normalize_email(unquote(professional_email))
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=404, detail="profissional não encontrado")

    body = await request.json()
    next_status = str(body.get("status") or "").strip().lower()
    # "pending" saiu do conjunto porque deixou de bloquear: aceita-lo seria
    # oferecer ao operador um botao que nao faz nada e que a tela apresentaria
    # como se tivesse feito.
    if next_status not in {"approved", "rejected", "suspended"}:
        raise HTTPException(status_code=400, detail="status de acesso inválido")
    note = str(body.get("note") or "").strip()[:1000]
    previous_status = str(
        profile.get("access_approval_status") or "approved"
    ).strip().lower()
    now = _utc_now_iso()
    profile["access_approval_status"] = next_status
    profile["access_approval_updated_at"] = now
    profile["access_approval_updated_by"] = _normalize_email(admin.get("email") or "")
    profile["access_approval_note"] = note
    if next_status == "approved":
        profile["access_approved_at"] = now
        profile["access_approved_by"] = _normalize_email(admin.get("email") or "")
    PROFESSIONAL_PROFILES[email] = profile
    # Sem isto a aprovacao vivia SO em memoria.
    #
    # Este era o unico endpoint administrativo que muta perfil, e o unico que
    # nao persistia. O efeito e cruel de diagnosticar: aprovar funciona, a tela
    # muda, o cliente entra — e no proximo `docker compose up` do backend a
    # aprovacao desaparece e ele volta para "aguardando liberacao" sem que nada
    # tenha sido desfeito por ninguem. Num dia de deploy, aprovar e reconstruir
    # o container produz exatamente o sintoma de "o botao nao fez nada".
    #
    # E como o espelho do PostgreSQL roda dentro de _save_identity_state, a
    # aprovacao tambem nunca chegava ao banco onde o modulo NR-1 vive.
    _save_identity_state()
    _record_admin_audit_event(
        request,
        action="admin_professional_access_approval",
        target=email,
        resource_type="professional",
        detail={
            "previous_status": previous_status,
            "new_status": next_status,
            "note": note,
        },
    )
    return {
        "status": "ok",
        "professional_email": email,
        "access_status": _professional_access_status(email),
    }


# ---------------------------------------------------------------------------
# Controle administrativo de acesso.
#
# Tres alavancas separadas de proposito, porque a escolha errada causa dano
# colateral: desabilitar a PESSOA quando se queria tirar o acesso dela a UM
# cliente derruba o acesso dela a todos os outros. O endpoint nao adivinha qual
# alavanca o operador quis; ele exige que a alavanca seja nomeada na URL.
#
# Toda operacao devolve `atingidos`, e o store recusa qualquer coisa acima de
# um. E toda operacao entra na trilha de auditoria com quem fez e o que mudou.
# ---------------------------------------------------------------------------


def _exigir_store_ativo() -> None:
    if not TENANT_STORE.enabled:
        raise HTTPException(
            status_code=503,
            detail="controle de acesso indisponivel: armazenamento multi-tenant desligado",
        )


@app.get("/api/admin/access")
async def admin_access_snapshot(request: Request):
    """Estado atual de um e-mail ou de uma organizacao. Consulte ANTES de mexer."""
    _require_admin_user(request)
    _exigir_store_ativo()
    email = _normalize_email(request.query_params.get("email") or "")
    organization_id = str(request.query_params.get("organization_id") or "").strip()
    if not email and not organization_id:
        raise HTTPException(
            status_code=400, detail="informe email ou organization_id"
        )
    try:
        return TENANT_STORE.access_snapshot(
            email=email, organization_id=organization_id
        )
    except Exception as erro:
        # Endpoint administrativo: expor a causa aqui e seguro e necessario.
        # 500 generico numa tela que bloqueia acesso de cliente deixa o
        # operador adivinhando, e adivinhar nesta tela custa caro.
        logging.exception("falha no snapshot de acesso")
        raise HTTPException(
            status_code=500,
            detail="consulta de acesso falhou: %s: %s"
            % (type(erro).__name__, erro),
        )


@app.post("/api/admin/access/user")
async def admin_set_user_access(request: Request):
    """Desabilita ou reabilita UMA pessoa, em todas as organizacoes dela."""
    admin = _require_admin_user(request)
    _exigir_store_ativo()
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    status = str(body.get("status") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="email obrigatorio")
    if status not in TENANT_STORE.ESTADOS_USUARIO:
        raise HTTPException(status_code=400, detail="estado invalido para usuario")
    ator = _normalize_email(admin.get("email") or "")
    if email == ator and status != "active":
        # Sem isto o administrador se tranca para fora e nao ha como voltar
        # pela interface -- so por SQL no servidor.
        raise HTTPException(
            status_code=400, detail="um administrador nao pode desabilitar a propria conta"
        )
    try:
        resultado = TENANT_STORE.set_user_status(email, status, ator=ator)
    except (ValueError, RuntimeError) as erro:
        raise HTTPException(status_code=400, detail=str(erro))
    except Exception as erro:
        logging.exception("falha na operacao de acesso")
        raise HTTPException(
            status_code=500,
            detail="operacao de acesso falhou: %s: %s" % (type(erro).__name__, erro),
        )
    if not resultado.get("encontrado"):
        raise HTTPException(status_code=404, detail="usuario nao encontrado")
    _expirar_sessoes_de(email)
    registrada = _record_admin_audit_event(
        request,
        action="admin_set_user_access",
        target=email,
        resource_type="user",
        detail={"anterior": resultado.get("anterior"), "atual": status},
    )
    # A tela promete ao operador que a operacao "fica registrada na trilha de
    # auditoria". Quando o registro nao acontece, quem le a tela precisa saber:
    # trilha incompleta que se parece com trilha completa e o pior dos dois.
    resultado["auditoria"] = "registrada" if registrada else "nao registrada"
    return resultado


@app.post("/api/admin/access/organization")
async def admin_set_organization_access(request: Request):
    """Suspende ou reativa UMA organizacao, com todos os usuarios dela."""
    admin = _require_admin_user(request)
    _exigir_store_ativo()
    body = await request.json()
    organization_id = str(body.get("organization_id") or "").strip()
    status = str(body.get("status") or "").strip().lower()
    if not organization_id:
        raise HTTPException(status_code=400, detail="organization_id obrigatorio")
    if status not in TENANT_STORE.ESTADOS_ORGANIZACAO:
        raise HTTPException(status_code=400, detail="estado invalido para organizacao")
    try:
        resultado = TENANT_STORE.set_organization_status(
            organization_id, status, ator=_normalize_email(admin.get("email") or "")
        )
    except (ValueError, RuntimeError) as erro:
        raise HTTPException(status_code=400, detail=str(erro))
    except Exception as erro:
        logging.exception("falha na operacao de acesso")
        raise HTTPException(
            status_code=500,
            detail="operacao de acesso falhou: %s: %s" % (type(erro).__name__, erro),
        )
    if not resultado.get("encontrado"):
        raise HTTPException(status_code=404, detail="organizacao nao encontrada")
    _expirar_sessoes_da_organizacao(organization_id)
    registrada = _record_admin_audit_event(
        request,
        action="admin_set_organization_access",
        target=organization_id,
        resource_type="organization",
        detail={
            "nome": resultado.get("nome"),
            "anterior": resultado.get("anterior"),
            "atual": status,
            "usuarios_afetados": resultado.get("usuarios_afetados"),
        },
    )
    # A tela promete ao operador que a operacao "fica registrada na trilha de
    # auditoria". Quando o registro nao acontece, quem le a tela precisa saber:
    # trilha incompleta que se parece com trilha completa e o pior dos dois.
    resultado["auditoria"] = "registrada" if registrada else "nao registrada"
    return resultado


@app.post("/api/admin/access/membership")
async def admin_set_membership_access(request: Request):
    """Revoga ou restaura o vinculo de UMA pessoa com UMA organizacao.

    E a alavanca cirurgica: as demais organizacoes da mesma pessoa ficam
    intactas. E a certa para retirar um acesso de teste.
    """
    admin = _require_admin_user(request)
    _exigir_store_ativo()
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    organization_id = str(body.get("organization_id") or "").strip()
    status = str(body.get("status") or "").strip().lower()
    if not email or not organization_id:
        raise HTTPException(
            status_code=400, detail="email e organization_id obrigatorios"
        )
    if status not in TENANT_STORE.ESTADOS_VINCULO:
        raise HTTPException(status_code=400, detail="estado invalido para vinculo")
    try:
        resultado = TENANT_STORE.set_membership_status(
            email, organization_id, status,
            ator=_normalize_email(admin.get("email") or ""),
        )
    except (ValueError, RuntimeError) as erro:
        raise HTTPException(status_code=400, detail=str(erro))
    except Exception as erro:
        logging.exception("falha na operacao de acesso")
        raise HTTPException(
            status_code=500,
            detail="operacao de acesso falhou: %s: %s" % (type(erro).__name__, erro),
        )
    if not resultado.get("encontrado"):
        raise HTTPException(status_code=404, detail="vinculo nao encontrado")
    _expirar_sessoes_de(email)
    registrada = _record_admin_audit_event(
        request,
        action="admin_set_membership_access",
        target="%s@%s" % (email, organization_id),
        resource_type="membership",
        detail={
            "organizacao": resultado.get("nome"),
            "anterior": resultado.get("anterior"),
            "atual": status,
        },
    )
    # A tela promete ao operador que a operacao "fica registrada na trilha de
    # auditoria". Quando o registro nao acontece, quem le a tela precisa saber:
    # trilha incompleta que se parece com trilha completa e o pior dos dois.
    resultado["auditoria"] = "registrada" if registrada else "nao registrada"
    return resultado

@app.get("/api/session-invites/{token}")
async def get_session_invite(token: str):
    invite = SESSION_INVITES.get(token)
    if not invite:
        raise HTTPException(status_code=404, detail="Convite não encontrado")
    _record_session_event("invite_opened", invite)
    patient = PATIENTS.get(str(invite.get("patient_id") or ""))
    password_only = bool(isinstance(patient, dict) and patient.get("password_hash"))
    # O que este paciente JA autorizou, para a tela do convite seguinte poder
    # mostrar o que esta sendo reafirmado.
    #
    # Sem isto a simplificacao viraria um "de acordo" sobre coisa nenhuma: a
    # pessoa confirmaria autorizacoes que a tela nao nomeia. Confirmar o que
    # nao se ve nao e confirmar.
    #
    # Sai so no fluxo de paciente recorrente, e sai so a LISTA das chaves
    # ativas, a data e a versao — nada do conteudo clinico. Quem tem o token ja
    # recebe nome, e-mail e telefone deste mesmo endpoint, entao isto nao abre
    # classe nova de exposicao.
    consent_on_file: list[str] = []
    consent_updated_at = ""
    consent_version = ""
    if password_only and isinstance(patient, dict):
        preferencias = _patient_consent_preferences(patient)
        consent_on_file = sorted(
            chave for chave, valor in preferencias.items() if valor is True
        )
        consent_updated_at = str(
            patient.get("consent_updated_at") or patient.get("lgpd_consent_at") or ""
        )
        consent_version = str(patient.get("lgpd_consent_version") or "")
    return {
        **invite,
        "password_only": password_only,
        "consent_on_file": consent_on_file,
        "consent_updated_at": consent_updated_at,
        "consent_version": consent_version,
    }


@app.post("/api/session-invites/{token}/accept")
async def accept_session_invite(token: str, request: Request):
    # Limita tentativas por IP para conter varredura de tokens de convite.
    _rate_limit_guard(
        "invite_accept", _client_ip(request), 30, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    invite = SESSION_INVITES.get(token)
    if not invite:
        raise HTTPException(status_code=404, detail="Convite não encontrado")
    if invite.get("status") == "accepted":
        return invite

    body = await request.json()
    password = str(body.get("password") or "")
    required_consents = [
        "terms_of_use",
        "privacy_policy",
        "sensitive_data_processing",
        "audio_video_processing",
    ]
    legal_jurisdiction = _normalize_legal_jurisdiction(
        invite.get("patient_ui_locale") or invite.get("spoken_language")
    )
    legal_acceptance_required = _legal_acceptance_required(legal_jurisdiction)
    if legal_acceptance_required:
        required_consents.append("patient_tcle")
    now = _utc_now_iso()
    known_patient_id = str(invite.get("patient_id") or "")
    known_patient = PATIENTS.get(known_patient_id) if known_patient_id else None
    returning_patient = bool(
        isinstance(known_patient, dict) and known_patient.get("password_hash")
    )

    if returning_patient:
        patient = known_patient
        if not _verify_patient_password(patient, password):
            raise HTTPException(status_code=401, detail="Senha do paciente inválida")
        consent = _patient_consent_preferences(patient)
        if consent and not patient.get("consent_preferences"):
            patient["consent_preferences"] = consent
            patient["consent_updated_at"] = patient.get("lgpd_consent_at") or now
        missing = [key for key in required_consents if consent.get(key) is not True]
        legal_version_outdated = (
            legal_acceptance_required
            and patient.get("lgpd_consent_version") != LEGAL_DOCUMENT_VERSION
        )
        if missing or legal_version_outdated:
            raise HTTPException(
                status_code=403,
                detail="Autorização do paciente inativa ou desatualizada. Atualize-a no Portal do Paciente.",
            )
        # A reafirmacao e EXIGIDA, e nao decorativa.
        #
        # Nas sessoes seguintes o paciente nao repete as seis autorizacoes: ele
        # confirma, num clique, que as que ja deu seguem valendo. Isso so se
        # sustenta se o clique existir de verdade — caixa que a tela mostra e o
        # servidor ignora e teatro, e teatro num registro de consentimento e
        # pior do que nao ter caixa nenhuma.
        #
        # As duas guardas acima continuam antes desta: reafirmar nao substitui
        # ter a autorizacao em ficha, nem revalida versao vencida de documento.
        if body.get("consent_reaffirmed") is not True:
            raise HTTPException(
                status_code=400,
                detail="Confirme que suas autorizações seguem válidas para esta sessão.",
            )
        consent_reaffirmed = True
        patient_id = known_patient_id
        patient_name = str(patient.get("name") or invite.get("patient_name") or "").strip()
        patient_email = _normalize_email(patient.get("email") or "")
        patient_phone = _digits_only(patient.get("phone") or "")
        consent_source = "persisted_patient_authorization"
    else:
        patient_name = str(body.get("name") or invite.get("patient_name") or "").strip()
        patient_email = _normalize_email(body.get("email") or invite.get("patient_email") or "")
        patient_phone = _digits_only(body.get("phone") or invite.get("patient_phone") or "")
        document = _digits_only(body.get("document") or "")
        sex = str(body.get("sex") or "").strip()[:20]
        birth_date = str(body.get("birth_date") or "").strip()
        consent = body.get("consent") or {}
        consent_reaffirmed = False
        missing = [key for key in required_consents if consent.get(key) is not True]
        if missing:
            raise HTTPException(status_code=400, detail=f"Consentimentos obrigatorios ausentes: {', '.join(missing)}")
        if not patient_name:
            raise HTTPException(status_code=400, detail="Nome do paciente obrigatório")
        if not patient_email:
            raise HTTPException(status_code=400, detail="E-mail do paciente obrigatório")
        # Fase de testes: CPF e confirmação de e-mail nao sao mais exigidos; a
        # senha continua obrigatoria.
        if len(password) < 8:
            raise HTTPException(status_code=400, detail="Senha do paciente obrigatória com no minimo 8 caracteres")
        recusa = await _dominio_que_nao_recebe(
            patient_email, "não conseguiríamos falar com você nesse endereço",
            "session-invites/accept",
        )
        if recusa:
            return recusa

        contact_key = _patient_contact_key(patient_email, patient_phone)
        patient_id = (
            known_patient_id
            or PATIENTS_BY_CONTACT.get(contact_key)
            or PATIENTS_BY_CONTACT.get(f"document:{document}")
            or str(uuid.uuid4())
        )
        patient = {
            "id": patient_id,
            "name": patient_name,
            "email": patient_email,
            "phone": patient_phone,
            "document": document,
            "sex": sex,
            "birth_date": birth_date,
            "created_at": PATIENTS.get(patient_id, {}).get("created_at") or now,
            "updated_at": now,
            "lgpd_consent_version": LEGAL_DOCUMENT_VERSION,
            "legal_jurisdiction": legal_jurisdiction,
            "lgpd_consent_at": now,
            "consent_preferences": consent,
            "consent_updated_at": now,
            # Escolha feita pelo profissional ao criar o convite. Num cadastro
            # que já existe, a escolha anterior prevalece: um convite novo para
            # um paciente conhecido não deve reabrir nem fechar o acesso dele
            # sem que alguém decida isso explicitamente na ficha.
            "portal_results_enabled": (
                PATIENTS.get(patient_id, {}).get("portal_results_enabled")
                if patient_id in PATIENTS
                else bool(invite.get("patient_results_enabled"))
            ),
        }
        _set_patient_password(patient, password)
        PATIENTS[patient_id] = patient
        for patient_contact_key in _patient_contact_keys(patient):
            PATIENTS_BY_CONTACT[patient_contact_key] = patient_id
        consent_source = "initial_registration"

    patient_portal_session = _issue_patient_portal_session(patient)

    ledger_payload = {
        "patient_id": patient_id,
        "invite_id": invite.get("id"),
        "session_id": invite.get("session_id"),
        "consent": consent,
        "source": consent_source,
        # Distingue no registro o aceite ORIGINAL da reafirmacao de uma
        # sessao seguinte. Sem este campo as duas linhas ficariam iguais na
        # trilha, e nao haveria como responder "quando ela consentiu?"
        # separado de "quando ela confirmou que seguia valendo?".
        "reaffirmed": consent_reaffirmed,
        "version": "FROID-LGPD-v1.0",
        "accepted_at": now,
        "remote_addr": request.client.host if request.client else "",
        "user_agent": request.headers.get("user-agent", ""),
    }
    ledger_entry = {
        **ledger_payload,
        "hash": _consent_hash(ledger_payload),
    }
    CONSENT_LEDGER.append(ledger_entry)

    if consent.get("patient_tcle") is True:
        legal_catalog = public_legal_catalog()["documents"]
        patient_legal_acceptances = {
            key: {
                "version": legal_catalog[key]["version"],
                "sha256": legal_catalog[key]["sha256"],
                "accepted_at": now,
            }
            for key in ("patient_tcle", "terms", "privacy")
        }
        _record_legal_documents(
            request=request,
            subject_reference=patient_id,
            subject_kind="patient",
            organization_id=_invite_organization_id(invite),
            acceptances=patient_legal_acceptances,
            context="patient_invite_acceptance",
        )

    invite.update(
        {
            "status": "accepted",
            "patient_id": patient_id,
            "patient_known": True,
            "patient_name": patient_name,
            "patient_email": patient_email,
            "patient_phone": patient_phone,
            "accepted_at": now,
            "consent_hash": ledger_entry["hash"],
            "session_url": invite.get("patient_session_url")
            or _public_patient_session_url("", str(invite.get("session_id") or ""), token),
        }
    )
    _record_session_event("invite_accepted", invite)
    return {
        **invite,
        "patient": patient_portal_session["patient"],
        "patient_portal_token": patient_portal_session["token"],
        "consent": ledger_entry,
    }


@app.post("/api/patient-sessions/{session_id}/join")
async def join_patient_session(session_id: str, request: Request):
    body = await request.json()
    invite_token = str(body.get("invite_token") or "").strip()
    invite = SESSION_INVITES.get(invite_token)
    if not invite or str(invite.get("session_id") or "") != session_id:
        raise HTTPException(status_code=404, detail="Sessão do paciente não encontrada")
    if (
        SESSION_ORGANIZATIONS.get(session_id)
        and _invite_organization_id(invite) != SESSION_ORGANIZATIONS.get(session_id)
    ):
        raise HTTPException(status_code=403, detail="sessão pertence a outra organização")
    if invite.get("status") != "accepted":
        raise HTTPException(
            status_code=403,
            detail="Confirme o cadastro e os consentimentos antes de entrar na sessão",
        )

    now = _utc_now_iso()
    entry = {
        "session_id": session_id,
        "invite_id": invite.get("id"),
        "patient_id": invite.get("patient_id"),
        "patient_name": invite.get("patient_name"),
        "joined_at": now,
        "remote_addr": request.client.host if request.client else "",
        "user_agent": request.headers.get("user-agent", ""),
    }
    PATIENT_SESSION_ENTRIES.setdefault(session_id, []).append(entry)
    event = _record_session_event("patient_joined", invite, {"joined_at": now})
    return {
        "status": "joined",
        "session_id": session_id,
        "patient_name": invite.get("patient_name"),
        "session_mode": invite.get("session_mode") or "remote",
        "spoken_language": normalize_session_locale(invite.get("spoken_language")),
        "analysis_language": normalize_session_locale(
            invite.get("analysis_language"),
            normalize_session_locale(invite.get("spoken_language")),
        ),
        "report_locale": normalize_session_locale(
            invite.get("report_locale"),
            normalize_session_locale(invite.get("spoken_language")),
        ),
        "patient_ui_locale": normalize_session_locale(
            invite.get("patient_ui_locale"),
            normalize_session_locale(invite.get("spoken_language")),
        ),
        "joined_at": now,
        "join_count": len(PATIENT_SESSION_ENTRIES.get(session_id, [])),
        "event_id": event.get("id"),
    }


@app.post("/api/patient-auth/login")
async def patient_portal_login(payload: PatientPortalLoginRequest, request: Request):
    # CPF ou e-mail no mesmo campo. A presença do "@" decide como interpretar:
    # aplicar _digits_only num e-mail extrairia digitos avulsos do texto e
    # consultaria um documento que ninguem digitou.
    identificador = str(payload.document or payload.email or "").strip()
    password = str(payload.password or "")
    if "@" in identificador:
        document = ""
        email = _normalize_email(identificador)
    else:
        document = _digits_only(identificador)
        email = ""
    if (not document and not email) or not password:
        raise HTTPException(
            status_code=400,
            detail="Informe CPF ou e-mail e a senha para acessar o portal do paciente",
        )
    now = datetime.now(timezone.utc).timestamp()
    remote_reference = request.client.host if request.client else "unknown"
    attempt_key = hashlib.sha256(
        f"{remote_reference}:{document or email}".encode("utf-8")
    ).hexdigest()
    recent_attempts = [
        attempt for attempt in PATIENT_LOGIN_ATTEMPTS.get(attempt_key, [])
        if attempt >= now - 900
    ]
    if len(recent_attempts) >= 5:
        raise HTTPException(
            status_code=429,
            detail="Muitas tentativas. Aguarde 15 minutos antes de tentar novamente.",
        )
    recent_attempts.append(now)
    PATIENT_LOGIN_ATTEMPTS[attempt_key] = recent_attempts
    patient = (
        _find_registered_patient_by_document(document)
        if document
        else _find_registered_patient_by_email(email)
    )
    # Recusa uniforme: identificador inexistente e senha errada respondem igual.
    # Duas mensagens distintas transformavam a rota em consulta de quem e
    # paciente no FROID — e "este CPF esta em tratamento" e justamente o tipo de
    # informacao que nao pode ser confirmada a um estranho.
    if not patient or not _verify_patient_password(patient, password):
        raise HTTPException(
            status_code=401, detail="CPF/e-mail ou senha inválido"
        )
    PATIENT_LOGIN_ATTEMPTS.pop(attempt_key, None)
    patient["last_auth_at"] = _utc_now_iso()
    patient["last_auth_provider"] = "password"
    _save_identity_state()
    return _issue_patient_portal_session(patient, "password")


@app.post("/api/patient-auth/google")
async def patient_portal_google_login(
    payload: PatientGoogleLoginRequest, request: Request
):
    google_identity = await _verify_google_credential(payload.credential)
    patient = _find_registered_patient_by_email(
        google_identity.get("email") or ""
    )
    if not patient:
        raise HTTPException(
            status_code=403,
            detail=(
                "Esta conta Google não corresponde ao e-mail de um paciente "
                "já cadastrado no FROID"
            ),
        )
    google_sub = str(google_identity.get("google_sub") or "").strip()
    bound_google_sub = str(patient.get("google_sub") or "").strip()
    if not google_sub or (bound_google_sub and bound_google_sub != google_sub):
        raise HTTPException(
            status_code=403,
            detail="Conta Google diferente da vinculada a este paciente",
        )
    patient["google_sub"] = google_sub
    patient["google_linked_at"] = patient.get("google_linked_at") or _utc_now_iso()
    patient["last_auth_at"] = _utc_now_iso()
    patient["last_auth_provider"] = "google"
    patient["updated_at"] = _utc_now_iso()
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.patient_google_auth",
                "outcome": "success",
                "patient_id": str(patient.get("id") or ""),
                "remote_addr": request.client.host if request.client else "",
            },
            ensure_ascii=False,
        )
    )
    return _issue_patient_portal_session(patient, "google")


@app.get("/api/patient-auth/me")
async def patient_portal_me(request: Request):
    patient_session = _require_current_patient(request)
    return {"patient": _patient_public_identity(patient_session)}


@app.post("/api/patient-auth/logout")
async def patient_portal_logout(request: Request):
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "", 1).strip() if auth_header.startswith("Bearer ") else ""
    if token:
        PATIENT_PORTAL_SESSIONS.pop(token, None)
    return {"status": "ok"}


# Nome do par de campos que o token de nova senha grava no cadastro do
# paciente. Só o hash é guardado — o cadastro inteiro vai para o estado de
# identidade em disco e para o Postgres, e um token em claro ali valeria tanto
# quanto a senha.
PATIENT_RESET_TOKEN_KIND = "patient_reset"


def _consume_patient_reset_token(token: str) -> Optional[dict]:
    """Localiza o paciente dono do token de nova senha e o queima na passagem.

    Existe separado de `_consume_credential_token` porque aquele percorre
    PROFESSIONAL_CREDENTIALS, e o paciente não tem cofre de credencial: a senha
    dele mora no próprio cadastro. A queima vem antes da checagem de validade
    pelo mesmo motivo da versão profissional — assim não há como ficar tentando
    o mesmo valor até a virada de algum relógio.
    """
    if not token:
        return None
    token_hash = _credential_token_hash(token)
    agora = datetime.now(timezone.utc).timestamp()
    for patient in PATIENTS.values():
        if not isinstance(patient, dict):
            continue
        armazenado = str(patient.get(f"{PATIENT_RESET_TOKEN_KIND}_token_hash") or "")
        if not armazenado or not secrets.compare_digest(armazenado, token_hash):
            continue
        expira = patient.get(f"{PATIENT_RESET_TOKEN_KIND}_expires_ts")
        patient.pop(f"{PATIENT_RESET_TOKEN_KIND}_token_hash", None)
        patient.pop(f"{PATIENT_RESET_TOKEN_KIND}_expires_ts", None)
        try:
            valido = float(expira) >= agora
        except (TypeError, ValueError):
            valido = False
        return patient if valido else None
    return None


def _revoke_patient_portal_sessions(patient_id: str) -> None:
    """Derruba toda sessão viva daquele paciente no portal."""
    alvo = str(patient_id or "")
    if not alvo:
        return
    for session_token, active_session in list(PATIENT_PORTAL_SESSIONS.items()):
        if str((active_session or {}).get("id") or "") == alvo:
            PATIENT_PORTAL_SESSIONS.pop(session_token, None)


async def _notify_patient_password_changed(patient: dict, origem: str) -> None:
    """Avisa o titular, depois do fato, que a senha do portal mudou.

    Este é o aviso que fecha o ciclo: quem recebe uma troca que não pediu
    descobre no mesmo minuto, e não na próxima vez que tentar entrar. Sem ele,
    um link de recuperação interceptado trocaria a senha em silêncio.

    A senha já está gravada quando isto roda, então falha de SMTP não pode
    virar erro na resposta — a pessoa leria "não foi possível" sobre uma troca
    que aconteceu, e tentaria de novo com um token já queimado. O aviso não
    leva link nem token: ele só informa, e quem precisa agir volta pela tela de
    acesso.
    """
    destino = _normalize_email(patient.get("email") or "")
    if not destino or not froid_mailer.mailer_enabled():
        return
    assunto = "Sua senha de acesso ao FROID foi alterada"
    motivo = {
        "email_reset": "por meio do link de nova senha enviado a este endereço",
        "google_recovery": "depois de uma entrada pela conta Google vinculada",
        "authenticated_change": "dentro do portal, com a sessão já aberta",
    }.get(origem, "no portal do paciente")
    texto = f"""{assunto}

A senha de acesso ao portal do paciente foi alterada {motivo}.

Se foi você, não é preciso fazer nada.

Se não foi você, cadastre uma nova senha agora em "esqueceu a senha?", na
tela de acesso do paciente, e avise o profissional que acompanha você. As
sessões que estavam abertas neste cadastro já foram encerradas.

FROID"""
    html = (
        "<div style='font-family:system-ui,sans-serif;line-height:1.6;color:#0f172a'>"
        "<p style='letter-spacing:.3em;font-weight:900;color:#0e7490'>FROID</p>"
        f"<h1 style='font-size:20px'>{assunto}</h1>"
        f"<p>A senha de acesso ao portal do paciente foi alterada {motivo}.</p>"
        "<p>Se foi você, não é preciso fazer nada.</p>"
        "<p style='font-size:13px;color:#475569'>Se não foi você, cadastre uma "
        "nova senha agora em \"esqueceu a senha?\", na tela de acesso do "
        "paciente, e avise o profissional que acompanha você. As sessões que "
        "estavam abertas neste cadastro já foram encerradas.</p>"
        "</div>"
    )
    try:
        await asyncio.to_thread(
            froid_mailer.send_email, destino, assunto, texto, html
        )
    except froid_mailer.MailerError:
        LOGGER.warning(
            json.dumps(
                {
                    "event": "froid.patient_password_notice_failed",
                    "patient_id": str(patient.get("id") or ""),
                    "origin": origem,
                },
                ensure_ascii=False,
            )
        )


async def _send_patient_password_reset_email(patient: dict) -> str:
    """Envia o link de nova senha do portal do paciente.

    Devolve o link apenas no modo de desenvolvimento sem SMTP; em produção
    devolve string vazia, porque quem precisa dele é a caixa de entrada.
    """
    token = _issue_credential_token(
        patient, PATIENT_RESET_TOKEN_KIND, FROID_PASSWORD_RESET_TTL_SECONDS
    )
    link = _public_app_link("/paciente/nova-senha?token=" + quote(token, safe=""))
    minutos = max(5, FROID_PASSWORD_RESET_TTL_SECONDS // 60)
    assunto = "Nova senha de acesso ao portal do paciente FROID"
    texto, html = _credential_email_bodies(
        assunto,
        (
            "Recebemos um pedido para cadastrar uma nova senha de acesso ao "
            "portal do paciente no FROID."
        ),
        link,
        "{} minuto(s)".format(minutos),
    )
    if froid_mailer.dev_echo_enabled():
        LOGGER.warning(
            "FROID_SMTP_DEV_ECHO ativo: link de nova senha do paciente não enviado"
        )
        return link
    await _deliver_credential_email(
        _normalize_email(patient.get("email") or ""), assunto, texto, html
    )
    return ""


@app.post("/api/patient-auth/password-reset")
async def patient_password_reset_request(
    payload: PatientPasswordResetRequest, request: Request
):
    """Pede o link para cadastrar uma nova senha de acesso ao portal.

    Resposta uniforme, exista ou não o cadastro. Uma recusa distinta faria da
    rota uma consulta pública de quem é paciente no FROID — o mesmo motivo pelo
    qual o login não separa "CPF inexistente" de "senha errada".

    Até aqui a única saída para quem esquecia a senha era entrar pelo Google
    com o mesmo endereço; quem não tem conta Google ficava sem porta.
    """
    _rate_limit_guard(
        "patient_reset", _client_ip(request), 10, 3600.0,
        "Muitos pedidos de nova senha. Tente novamente em uma hora.",
    )
    identificador = str(payload.document or payload.email or "").strip()
    resposta = {"status": "reset_sent"}
    if not identificador:
        return resposta
    _rate_limit_guard(
        "patient_reset_id", identificador.lower(), 5, 3600.0,
        "Muitos pedidos para este cadastro. Tente novamente em uma hora.",
    )
    # A presença do "@" decide como interpretar, igual ao login: aplicar
    # _digits_only num e-mail extrairia dígitos avulsos de um texto e
    # consultaria um documento que ninguém digitou.
    if "@" in identificador:
        patient = _find_registered_patient_by_email(_normalize_email(identificador))
    else:
        patient = _find_registered_patient_by_document(_digits_only(identificador))
    # Sem e-mail no cadastro não há para onde mandar o link. O convite aceito
    # só por telefone deixa esse caso existir, e ele responde como os outros.
    if not isinstance(patient, dict) or not _normalize_email(patient.get("email") or ""):
        return resposta
    link = await _send_patient_password_reset_email(patient)
    _save_identity_state()
    if link:
        resposta["dev_link"] = link
    return resposta


@app.post("/api/patient-auth/password-reset/confirm")
async def patient_password_reset_confirm(
    payload: PatientPasswordResetConfirm, request: Request
):
    """Queima o token e grava a nova senha do portal.

    Derruba as sessões vivas do paciente: se o pedido nasceu porque alguém
    entrou na conta, deixar a sessão do invasor de pé anularia a troca.
    """
    _rate_limit_guard(
        "patient_reset_confirm", _client_ip(request), 30, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    password = str(payload.password or "")
    confirm = str(payload.password_confirm or password)
    if password != confirm:
        raise HTTPException(
            status_code=400, detail="A confirmação da senha não confere"
        )
    # Mesmo piso do aceite do convite. Exigir aqui mais do que lá recusaria uma
    # senha que o próprio cadastro aceitou minutos antes.
    if len(password) < 8 or len(password) > 256:
        raise HTTPException(
            status_code=400,
            detail="A senha do paciente precisa ter entre 8 e 256 caracteres",
        )
    patient = _consume_patient_reset_token(str(payload.token or "").strip())
    if not isinstance(patient, dict):
        # O token pode ter sido queimado agora mesmo por estar vencido; o estado
        # precisa registrar a queima mesmo com a requisição terminando em erro.
        _save_identity_state()
        raise HTTPException(
            status_code=400,
            detail="Link de nova senha inválido ou expirado. Peça outro na tela de acesso.",
        )
    patient_id = str(patient.get("id") or "")
    _set_patient_password(patient, password)
    patient["updated_at"] = _utc_now_iso()
    patient["password_updated_via"] = "email_reset"
    _revoke_patient_portal_sessions(patient_id)
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.patient_password_reset",
                "patient_id": patient_id,
                "remote_addr": _client_ip(request),
            },
            ensure_ascii=False,
        )
    )
    await _notify_patient_password_changed(patient, "email_reset")
    # Abrir o link prova a caixa de entrada: quem acabou de definir a senha
    # entra direto, sem repetir CPF e senha na tela seguinte.
    return _issue_patient_portal_session(patient, "password")


@app.put("/api/patient-portal/password")
async def patient_portal_update_password(
    payload: PatientPasswordUpdate, request: Request
):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    patient = PATIENTS.get(patient_id)
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Paciente não localizado")
    if payload.new_password != payload.password_confirm:
        raise HTTPException(status_code=400, detail="Confirmação da nova senha não confere")
    authenticated_with_google = (
        str(patient_session.get("_auth_provider") or "") == "google"
    )
    if not authenticated_with_google and not _verify_patient_password(
        patient, payload.current_password
    ):
        raise HTTPException(status_code=401, detail="Senha atual inválida")
    _set_patient_password(patient, payload.new_password)
    patient["updated_at"] = _utc_now_iso()
    patient["password_updated_via"] = (
        "google_recovery" if authenticated_with_google else "authenticated_change"
    )
    for session_token, active_session in list(PATIENT_PORTAL_SESSIONS.items()):
        if (
            active_session is not patient_session
            and str(active_session.get("id") or "") == patient_id
        ):
            PATIENT_PORTAL_SESSIONS.pop(session_token, None)
    patient_session.update(_patient_public_identity(patient))
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.patient_password_updated",
                "patient_id": patient_id,
                "method": patient["password_updated_via"],
                "remote_addr": request.client.host if request.client else "",
            },
            ensure_ascii=False,
        )
    )
    # O aviso vale para toda troca, e não só para a que vem por e-mail: um
    # aviso que dispara em um caminho e cala no outro deixa justamente o
    # caminho silencioso como o preferido de quem não deveria estar ali.
    await _notify_patient_password_changed(patient, patient["password_updated_via"])
    return {"status": "ok"}


@app.get("/api/patient-portal/reports")
async def patient_portal_reports(request: Request):
    patient_session = _require_current_patient(request)
    reports = _reports_for_patient_session(patient_session)
    # A lista vazia tem duas causas muito diferentes — ainda não há sessão, ou o
    # profissional não habilitou o acesso — e sem este campo a área diria
    # "nenhum resultado localizado" nos dois casos. Para quem teve sessão e não
    # vê nada, essa frase é simplesmente falsa.
    patient_id = str(patient_session.get("id") or "")
    results_enabled = _patient_results_enabled(PATIENTS.get(patient_id) if patient_id else None)
    return {
        "patient": _patient_public_identity(patient_session),
        "reports": reports,
        "total": len(reports),
        "resultsEnabled": results_enabled,
    }


@app.put("/api/patient-portal/profile")
async def patient_portal_update_profile(payload: PatientPortalProfileUpdate, request: Request):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    patient = PATIENTS.get(patient_id) if patient_id else None
    if not isinstance(patient, dict):
        patient = None
        for candidate_id, candidate in PATIENTS.items():
            if _patient_identity_matches(
                candidate,
                _normalize_email(patient_session.get("email") or ""),
                _digits_only(patient_session.get("document") or ""),
                _digits_only(patient_session.get("phone") or ""),
            ):
                patient_id = str(candidate_id)
                patient = candidate
                break
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Cadastro do paciente não encontrado para atualização")

    now = _utc_now_iso()
    requested_document = _digits_only(payload.document or patient.get("document") or "")
    existing_document_owner = PATIENTS_BY_CONTACT.get(f"document:{requested_document}")
    if requested_document and existing_document_owner and str(existing_document_owner) != patient_id:
        raise HTTPException(status_code=409, detail="documento já vinculado a outro cadastro")
    patient.update(
        {
            "name": str(payload.name or patient.get("name") or "").strip(),
            "phone": _digits_only(payload.phone or patient.get("phone") or ""),
            "document": requested_document,
            "birth_date": str(payload.birth_date or patient.get("birth_date") or "").strip(),
            "updated_at": now,
        }
    )
    PATIENTS[patient_id] = patient
    rebuilt = _rebuild_patient_contact_index(PATIENTS, PATIENTS_BY_CONTACT)
    PATIENTS_BY_CONTACT.clear()
    PATIENTS_BY_CONTACT.update(rebuilt)
    patient_session.update(_patient_public_identity(patient))
    _save_identity_state()
    return {"patient": _patient_public_identity(patient)}


@app.get("/api/patient-portal/consent")
async def patient_portal_consent(request: Request):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    patient = PATIENTS.get(patient_id)
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Cadastro do paciente não encontrado")
    preferences = _patient_consent_preferences(patient)
    legal_acceptance_required = _legal_acceptance_required(
        patient.get("legal_jurisdiction") or "BR"
    )
    return {
        "consent": preferences,
        "version": patient.get("lgpd_consent_version") or LEGAL_DOCUMENT_VERSION,
        "updated_at": patient.get("consent_updated_at") or patient.get("lgpd_consent_at"),
        "session_authorization_active": (
            (
                not legal_acceptance_required
                or patient.get("lgpd_consent_version") == LEGAL_DOCUMENT_VERSION
            )
            and all(
                preferences.get(key) is True
                for key in (
                    *(("patient_tcle",) if legal_acceptance_required else ()),
                    "terms_of_use",
                    "privacy_policy",
                    "sensitive_data_processing",
                    "audio_video_processing",
                )
            )
        ),
    }


@app.put("/api/patient-portal/consent")
async def patient_portal_update_consent(
    payload: PatientConsentPreferences, request: Request
):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    patient = PATIENTS.get(patient_id)
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Cadastro do paciente não encontrado")
    now = _utc_now_iso()
    preferences = payload.model_dump()
    patient["consent_preferences"] = preferences
    patient["consent_updated_at"] = now
    patient["lgpd_consent_version"] = LEGAL_DOCUMENT_VERSION
    ledger_payload = {
        "patient_id": patient_id,
        "invite_id": "",
        "session_id": "",
        "consent": preferences,
        "version": LEGAL_DOCUMENT_VERSION,
        "accepted_at": now,
        "source": "patient_portal_update",
        "remote_addr": request.client.host if request.client else "",
        "user_agent": request.headers.get("user-agent", ""),
    }
    CONSENT_LEDGER.append(
        {**ledger_payload, "hash": _consent_hash(ledger_payload)}
    )
    if preferences.get("patient_tcle") is True:
        legal_catalog = public_legal_catalog()["documents"]
        _record_legal_documents(
            request=request,
            subject_reference=patient_id,
            subject_kind="patient",
            organization_id="",
            acceptances={
                key: {
                    "version": legal_catalog[key]["version"],
                    "sha256": legal_catalog[key]["sha256"],
                    "accepted_at": now,
                }
                for key in ("patient_tcle", "terms", "privacy")
            },
            context="patient_portal_consent_update",
        )
    _save_identity_state()
    return await patient_portal_consent(request)


@app.get("/api/patient-portal/privacy")
async def patient_portal_privacy_overview(request: Request):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    identity_document = _digits_only(patient_session.get("document") or "")
    if not TENANT_STORE.enabled:
        raise HTTPException(
            status_code=503,
            detail="portal de direitos requer persistência protegida disponível",
        )
    scopes = TENANT_STORE.patient_privacy_scopes(patient_id, identity_document)
    requests = [
        _reveal_data_subject_request(item)
        for item in TENANT_STORE.list_patient_data_subject_requests(
            patient_id, identity_document
        )
    ]
    return {
        "patient": _patient_public_identity(patient_session),
        "organizations": scopes,
        "requests": requests,
        "rights": sorted(DATA_SUBJECT_REQUEST_TYPES),
        "processing": {
            "categories": [
                "cadastro e autenticação",
                "áudio e transcrição clínica, quando aplicável",
                "métricas vocais e multimodais",
                "relatórios, cortes semânticos e resumos",
                "segurança, auditoria e prevenção de fraude",
                "faturamento e gestão de sessões",
                "Data-FROID após anonimização",
            ],
            "automated_decision": False,
            "clinical_decision_owner": "profissional habilitado",
            "datamart_rule": "somente dados aprovados pelo gate de anonimização",
        },
    }


@app.post("/api/patient-portal/privacy/requests", status_code=201)
async def patient_portal_create_privacy_request(
    payload: DataSubjectRequestCreate, request: Request
):
    patient_session = _require_current_patient(request)
    request_type = str(payload.request_type or "").strip().lower()
    if request_type not in DATA_SUBJECT_REQUEST_TYPES:
        raise HTTPException(status_code=400, detail="direito solicitado não reconhecido")
    if not TENANT_STORE.enabled:
        raise HTTPException(
            status_code=503,
            detail="portal de direitos requer persistência protegida disponível",
        )
    patient_id = str(patient_session.get("id") or "")
    identity_document = _digits_only(patient_session.get("document") or "")
    try:
        created = TENANT_STORE.create_data_subject_requests(
            legacy_patient_id=patient_id,
            identity_document=identity_document,
            request_type=request_type,
            request_payload=_protect_data_subject_details(payload.details),
            organization_id=str(payload.organization_id or "").strip(),
        )
    except ValueError as exc:
        status_code = 409 if "transition" in str(exc) else 404
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    return {
        "status": "submitted",
        "requests": [_reveal_data_subject_request(item) for item in created],
        "total": len(created),
    }


@app.get("/api/patient-portal/privacy/export")
async def patient_portal_privacy_export(request: Request):
    patient_session = _require_current_patient(request)
    patient_id = str(patient_session.get("id") or "")
    identity_document = _digits_only(patient_session.get("document") or "")
    # Exportação de titular: caminho próprio, sem os portões da área do paciente.
    reports = _reports_for_patient_privacy_export(patient_session)
    consents = [
        {
            "version": item.get("version"),
            "accepted_at": item.get("accepted_at"),
            "consent": item.get("consent") or {},
            "hash": item.get("hash"),
        }
        for item in CONSENT_LEDGER
        if str(item.get("patient_id") or "") == patient_id
    ]
    requests = (
        [
            _reveal_data_subject_request(item)
            for item in TENANT_STORE.list_patient_data_subject_requests(
                patient_id, identity_document
            )
        ]
        if TENANT_STORE.enabled
        else []
    )
    return {
        "export_version": "FROID-LGPD-export-v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "patient": _patient_public_identity(patient_session),
        "organizations": (
            TENANT_STORE.patient_privacy_scopes(patient_id, identity_document)
            if TENANT_STORE.enabled else []
        ),
        "consents": consents,
        "available_session_records": [
            _privacy_export_report(report) for report in reports
        ],
        "privacy_requests": requests,
        "limitations": [
            "Transcrições integrais e registros que possam conter dados de terceiros são fornecidos após revisão do pedido de acesso ou portabilidade.",
            "Registros cuja conservação seja obrigatória podem ser bloqueados em vez de eliminados.",
        ],
    }


@app.get("/api/organizations/{organization_id}/privacy-requests")
async def organization_privacy_requests(
    organization_id: str, request: Request, limit: int = 200
):
    context = _require_tenant_management_context(
        request, organization_id, "privacy.read"
    )
    items = TENANT_STORE.list_organization_data_subject_requests(
        organization_id=organization_id,
        membership_id=context.membership_id,
        limit=limit,
    )
    _record_tenant_success(
        context, "privacy.request.list", "data_subject_request"
    )
    return {
        "requests": [_reveal_data_subject_request(item) for item in items],
        "total": len(items),
    }


@app.patch("/api/organizations/{organization_id}/privacy-requests/{request_id}")
async def organization_update_privacy_request(
    organization_id: str,
    request_id: str,
    payload: DataSubjectRequestUpdate,
    request: Request,
):
    context = _require_tenant_management_context(
        request, organization_id, "privacy.manage"
    )
    status = str(payload.status or "").strip().lower()
    if status not in DATA_SUBJECT_REQUEST_STATUSES:
        raise HTTPException(status_code=400, detail="status de solicitação inválido")
    if status in {"completed", "denied", "partially_approved"} and not payload.response_summary.strip():
        raise HTTPException(
            status_code=400,
            detail="conclusão ou decisão restritiva exige resposta ao titular",
        )
    if status in {"denied", "partially_approved"} and not (
        payload.legal_basis.strip() or payload.retention_exception.strip()
    ):
        raise HTTPException(
            status_code=400,
            detail="decisão restritiva exige fundamento ou exceção de retenção",
        )
    try:
        updated = TENANT_STORE.update_data_subject_request(
            organization_id=organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
            request_id=request_id,
            status=status,
            response_summary=_protect_data_subject_response(payload.response_summary),
            legal_basis=str(payload.legal_basis or "").strip(),
            retention_exception=str(payload.retention_exception or "").strip(),
        )
    except ValueError as exc:
        status_code = 409 if "transition" in str(exc) else 404
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    _record_tenant_success(
        context,
        "privacy.request.update",
        "data_subject_request",
        request_id,
        {"status": status},
    )
    return {"request": _reveal_data_subject_request(updated)}


@app.get("/api/session-events/latest")
async def get_latest_session_event(request: Request):
    user = _require_current_user(request)
    context = _require_professional_feature_access(request)
    owner_email = _normalize_email(user.get("email") or "")
    visible = [
        event for event in SESSION_EVENTS
        if _normalize_email(event.get("professional_email") or "") == owner_email
        and _invite_organization_id(event) == (context.organization_id if context else "")
    ]
    latest_id = visible[-1]["id"] if visible else 0
    return {"latest_id": latest_id}


@app.get("/api/session-events")
async def get_session_events(request: Request, after: int = 0):
    user = _require_current_user(request)
    context = _require_professional_feature_access(request)
    owner_email = _normalize_email(user.get("email") or "")
    events = [
        event for event in SESSION_EVENTS
        if int(event.get("id") or 0) > after
        and _normalize_email(event.get("professional_email") or "") == owner_email
        and _invite_organization_id(event) == (context.organization_id if context else "")
    ]
    return {
        "latest_id": events[-1]["id"] if events else after,
        "events": events[-50:],
    }


@app.get("/api/session-waiting")
async def get_waiting_patient_sessions(request: Request):
    user = _require_current_user(request)
    context = _require_professional_feature_access(request)
    owner_email = _normalize_email(user.get("email") or "")
    organization_id = context.organization_id if context else ""
    completed_session_ids = set(_load_session_reports(reveal_transcripts=False))
    waiting = []

    for invite in SESSION_INVITES.values():
        session_id = str(invite.get("session_id") or "").strip()
        if (
            not session_id
            or session_id in completed_session_ids
            or invite.get("status") != "accepted"
            or _normalize_email(invite.get("professional_email") or "") != owner_email
            or _invite_organization_id(invite) != organization_id
            or not rtc_signals.role_connected(session_id, "patient")
        ):
            continue

        entries = PATIENT_SESSION_ENTRIES.get(session_id) or []
        latest_entry = entries[-1] if entries else {}
        waiting.append(
            {
                "session_id": session_id,
                "patient_id": invite.get("patient_id"),
                "patient_name": invite.get("patient_name") or "Paciente",
                "patient_email": invite.get("patient_email") or "",
                "patient_phone": invite.get("patient_phone") or "",
                "session_mode": invite.get("session_mode") or "remote",
                "joined_at": latest_entry.get("joined_at")
                or invite.get("accepted_at")
                or invite.get("created_at"),
                "patient_connected": True,
            }
        )

    waiting.sort(key=lambda item: str(item.get("joined_at") or ""), reverse=True)
    return {"waiting": waiting}

@app.get("/api/auth/config")
def auth_config():
    return {
        "google_client_id": GOOGLE_AUTH_CLIENT_ID,
        "google_auth_configured": bool(GOOGLE_AUTH_CLIENT_ID),
        "dev_fallback_enabled": GOOGLE_AUTH_DEV_FALLBACK,
        "local_login_enabled": bool(
            (FROID_LOCAL_AUTH_PASSWORD and FROID_LOCAL_AUTH_EMAILS)
            or GOOGLE_AUTH_DEV_FALLBACK
        ),
        # A tela de login precisa saber se pode oferecer "criar conta". Sem
        # entrega de e-mail configurada o cadastro não se completa, então o
        # botão não deve aparecer prometendo o que o servidor não cumpre.
        "registration_enabled": bool(
            FROID_REGISTRATION_ENABLED
            and (froid_mailer.mailer_enabled() or froid_mailer.dev_echo_enabled())
        ),
        "password_login_enabled": True,
        "password_min_length": FROID_PASSWORD_MIN_LENGTH,
        "email_delivery_configured": froid_mailer.mailer_enabled(),
        # Onboarding sem pacote: a conta nova entra no teste (V2, ou a
        # cortesia V1 de reserva) e compra depois, em Administrativo.
        "onboarding_trial_first": bool(
            FROID_PSIQUE_V2_NEW_ACCOUNTS and FROID_PSIQUE_V2_BILLING_ENABLED
        ),
        # A tela esconde a compra V1 (Configuracoes) e o onboarding nao paga V1.
        "v1_commerce_retired": FROID_V1_COMMERCE_RETIRED,
    }

@app.post("/api/auth/google")
async def auth_google(request: Request):
    # Mitigação de força bruta/credential stuffing na autenticação profissional.
    _rate_limit_guard(
        "auth_pro", _client_ip(request), 15, 900.0,
        "Muitas tentativas de login. Aguarde alguns minutos e tente novamente.",
    )
    body = await request.json()
    credential = body.get("credential") or body.get("id_token") or body.get("token")
    if credential:
        user = await _verify_google_credential(credential)
        return _issue_session(user)

    return _issue_session(_verify_local_login(body))

@app.post("/api/auth/google-dev")
async def auth_google_dev(request: Request):
    if not GOOGLE_AUTH_DEV_FALLBACK:
        raise HTTPException(status_code=404, detail="rota de desenvolvimento desabilitada")
    body = await request.json()
    return _issue_session(_verify_local_login(body))

def _valid_email_shape(email: str) -> bool:
    """Checagem de forma, não de existência. Quem prova o endereço é o e-mail
    de verificação — validar demais aqui só rejeitaria endereço legítimo."""
    valor = _normalize_email(email)
    if not valor or len(valor) > 320 or valor.count("@") != 1:
        return False
    local, _, dominio = valor.partition("@")
    if not local or not dominio or "." not in dominio:
        return False
    return " " not in valor and ".." not in valor


async def _dominio_que_nao_recebe(
    email: str, consequencia: str, rota: str,
) -> Optional[JSONResponse]:
    """A resposta 422, pronta, quando o domínio do e-mail não recebe mensagens.

    Vale para todo formulário em que alguém digita um endereço NOVO para o qual
    o FROID envia mensagem ou com o qual a pessoa vai entrar (origem: o pedido
    do kit com ".com.be", 02/12/2026; email_dominio.py). `detail` é o texto
    pronto, que o painel já mostra; `dominio` e `sugestao` servem às páginas
    do site em outros idiomas. DNS fora do ar não recusa ninguém: fica no log.
    """
    if not email_dominio.checagem_ligada():
        return None
    verificacao = await asyncio.to_thread(email_dominio.verificar, email)
    if verificacao.recebe is None:
        LOGGER.warning(json.dumps({"event": "froid.email_domain_unverified", "rota": rota}))
        return None
    if verificacao.recebe:
        return None
    LOGGER.info(json.dumps({"event": "froid.email_domain_refused", "rota": rota,
                            "com_sugestao": bool(verificacao.sugestao)}))
    return JSONResponse(
        status_code=422,
        content={
            "detail": email_dominio.mensagem(verificacao, consequencia),
            "dominio": verificacao.dominio,
            "sugestao": verificacao.sugestao,
        },
    )


async def _send_verification_email(credential: dict, continue_to: str = "") -> str:
    """Envia o convite de verificação. Devolve o link apenas no modo de
    desenvolvimento sem SMTP; em produção devolve string vazia.

    `continue_to` permite que a confirmação do e-mail leve de volta a um fluxo
    em curso — hoje, o aceite de convite de clinica — para o convidado nao ter
    de voltar sozinho. So um caminho interno previsto viaja no link; qualquer
    outro e ignorado (anti open-redirect)."""
    token = _issue_credential_token(
        credential, "verification", FROID_EMAIL_VERIFICATION_TTL_SECONDS
    )
    link = _public_app_link("/verificar-email?token=" + quote(token, safe=""))
    # So o formato exato do link de convite viaja (revisao 06/10/2026).
    if re.fullmatch(
        r"/entrar-clinica(/(profissional|supervisor|administrador))?\?token=[A-Za-z0-9_-]{8,200}",
        continue_to or "",
    ):
        link = link + "&seguir=" + quote(continue_to, safe="")
    horas = max(1, FROID_EMAIL_VERIFICATION_TTL_SECONDS // 3600)
    assunto = "Confirme seu e-mail no FROID"
    texto, html = _credential_email_bodies(
        assunto,
        (
            "Você criou um acesso profissional no FROID. Confirme este endereço "
            "para continuar o cadastro e escolher o produto."
        ),
        link,
        "{} hora(s)".format(horas),
    )
    if froid_mailer.dev_echo_enabled():
        LOGGER.warning("FROID_SMTP_DEV_ECHO ativo: link de verificação não enviado")
        return link
    await _deliver_credential_email(
        str(credential.get("email") or ""), assunto, texto, html
    )
    return ""


async def _send_password_reset_email(credential: dict) -> str:
    token = _issue_credential_token(
        credential, "reset", FROID_PASSWORD_RESET_TTL_SECONDS
    )
    link = _public_app_link("/recuperar-senha?token=" + quote(token, safe=""))
    minutos = max(5, FROID_PASSWORD_RESET_TTL_SECONDS // 60)
    assunto = "Definir nova senha no FROID"
    texto, html = _credential_email_bodies(
        assunto,
        "Recebemos um pedido para redefinir a senha do seu acesso profissional.",
        link,
        "{} minuto(s)".format(minutos),
    )
    if froid_mailer.dev_echo_enabled():
        LOGGER.warning("FROID_SMTP_DEV_ECHO ativo: link de recuperação não enviado")
        return link
    await _deliver_credential_email(
        str(credential.get("email") or ""), assunto, texto, html
    )
    return ""


@app.post("/api/auth/register")
async def auth_register(request: Request):
    """Cadastro de profissional ou empresa sem conta Google.

    A resposta é sempre a mesma, exista ou não a conta. Um cadastro que
    respondesse "e-mail já usado" viraria consulta pública de quem atende pelo
    FROID — e a clientela de um psicólogo não é informação de domínio público.
    Quem já tem conta verificada recebe, no lugar do convite, o caminho de
    recuperação de senha.
    """
    if not FROID_REGISTRATION_ENABLED:
        raise HTTPException(status_code=404, detail="cadastro próprio desabilitado")
    _rate_limit_guard(
        "auth_register", _client_ip(request), 10, 3600.0,
        "Muitas tentativas de cadastro. Tente novamente em uma hora.",
    )
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    if not _valid_email_shape(email):
        raise HTTPException(status_code=400, detail="Informe um e-mail válido")
    password = str(body.get("password") or "")
    confirm = str(body.get("password_confirm") or password)
    if password != confirm:
        raise HTTPException(status_code=400, detail="A confirmação da senha não confere")
    queixa = _password_policy_error(password)
    if queixa:
        raise HTTPException(status_code=400, detail=queixa)
    # Não revela se a conta existe: depende só do domínio digitado.
    recusa = await _dominio_que_nao_recebe(
        email, "a confirmação do cadastro não chegaria", "auth/register",
    )
    if recusa:
        return recusa
    nome = str(body.get("name") or "").strip()[:300] or email.split("@", 1)[0]
    # Para onde levar depois de confirmar o e-mail (ex.: voltar ao aceite do
    # convite de clinica). Validado em _send_verification_email; so caminho
    # interno previsto viaja.
    continue_to = str(body.get("continue_to") or "").strip()

    _rate_limit_guard(
        "auth_register_email", email, 5, 3600.0,
        "Muitas tentativas de cadastro para este e-mail. Tente novamente em uma hora.",
    )

    agora = _utc_now_iso()
    existente = PROFESSIONAL_CREDENTIALS.get(email)
    resposta = {"status": "verification_sent"}

    if isinstance(existente, dict) and existente.get("email_verified"):
        # Conta existe e o endereço já foi provado. Trocar a senha aqui seria
        # sequestro de conta por formulário público: o caminho legítimo é a
        # recuperação, que também passa pela caixa de entrada.
        link = await _send_password_reset_email(existente)
        _save_identity_state()
        LOGGER.info(
            json.dumps(
                {
                    "event": "froid.professional_register",
                    "outcome": "already_registered",
                    "remote_addr": _client_ip(request),
                },
                ensure_ascii=False,
            )
        )
        if link:
            resposta["dev_link"] = link
        return resposta

    credencial = existente if isinstance(existente, dict) else {
        "email": email,
        "created_at": agora,
        "email_verified": False,
    }
    credencial["email"] = email
    credencial["name"] = nome
    credencial["provider"] = "password"
    credencial["updated_at"] = agora
    _set_professional_password(credencial, password)
    PROFESSIONAL_CREDENTIALS[email] = credencial
    link = await _send_verification_email(credencial, continue_to)
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.professional_register",
                "outcome": "verification_sent",
                "remote_addr": _client_ip(request),
            },
            ensure_ascii=False,
        )
    )
    if link:
        resposta["dev_link"] = link
    return resposta


@app.post("/api/auth/resend-verification")
async def auth_resend_verification(request: Request):
    """Reenvia a verificação. Resposta uniforme, pelo mesmo motivo do cadastro."""
    _rate_limit_guard(
        "auth_resend", _client_ip(request), 10, 3600.0,
        "Muitos reenvios. Tente novamente em uma hora.",
    )
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    resposta = {"status": "verification_sent"}
    if not _valid_email_shape(email):
        return resposta
    _rate_limit_guard(
        "auth_resend_email", email, 5, 3600.0,
        "Muitos reenvios para este e-mail. Tente novamente em uma hora.",
    )
    credencial = PROFESSIONAL_CREDENTIALS.get(email)
    if not isinstance(credencial, dict) or credencial.get("email_verified"):
        return resposta
    link = await _send_verification_email(credencial)
    _save_identity_state()
    if link:
        resposta["dev_link"] = link
    return resposta


@app.post("/api/auth/verify-email")
async def auth_verify_email(request: Request):
    """Queima o token e já devolve a sessão.

    Abrir o link prova o controle da caixa de entrada, que é exatamente o que o
    Google provava antes. Pedir a senha de novo aqui não acrescentaria
    segurança nenhuma e só perderia gente no meio do caminho.
    """
    _rate_limit_guard(
        "auth_verify", _client_ip(request), 30, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    body = await request.json()
    token = str(body.get("token") or "").strip()
    credencial = _consume_credential_token("verification", token)
    if not isinstance(credencial, dict):
        _save_identity_state()
        raise HTTPException(
            status_code=400,
            detail="Link de verificação inválido ou expirado. Peça um novo e-mail.",
        )
    credencial["email_verified"] = True
    credencial["email_verified_at"] = _utc_now_iso()
    credencial["updated_at"] = _utc_now_iso()
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.professional_email_verified",
                "remote_addr": _client_ip(request),
            },
            ensure_ascii=False,
        )
    )
    return _issue_session(
        {
            "email": str(credencial.get("email") or ""),
            "name": str(credencial.get("name") or ""),
            "provider": "password",
        }
    )


@app.post("/api/auth/login")
async def auth_password_login(request: Request):
    """Login por senha de quem se cadastrou sem Google."""
    _rate_limit_guard(
        "auth_pro", _client_ip(request), 15, 900.0,
        "Muitas tentativas de login. Aguarde alguns minutos e tente novamente.",
    )
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    password = str(body.get("password") or "")
    if not email or not password:
        raise HTTPException(status_code=400, detail="Informe e-mail e senha")
    _rate_limit_guard(
        "auth_pro_email", email, 10, 900.0,
        "Muitas tentativas para este e-mail. Aguarde alguns minutos.",
    )
    credencial = PROFESSIONAL_CREDENTIALS.get(email)
    if not isinstance(credencial, dict) or not _verify_professional_password(
        credencial, password
    ):
        raise HTTPException(status_code=401, detail="E-mail ou senha inválidos")
    if not credencial.get("email_verified"):
        # Só chega aqui quem já acertou a senha, então não há vazamento: é a
        # dona da conta e precisa saber por que não entra.
        raise HTTPException(
            status_code=403,
            detail=(
                "Confirme seu e-mail antes de entrar. "
                "Verifique a caixa de entrada ou peça um novo link."
            ),
        )
    credencial["last_auth_at"] = _utc_now_iso()
    _save_identity_state()
    return _issue_session(
        {
            "email": email,
            "name": str(credencial.get("name") or ""),
            "provider": "password",
        }
    )


@app.post("/api/auth/password-reset")
async def auth_password_reset_request(request: Request):
    """Pede o link de nova senha. Resposta uniforme."""
    _rate_limit_guard(
        "auth_reset", _client_ip(request), 10, 3600.0,
        "Muitos pedidos de recuperação. Tente novamente em uma hora.",
    )
    body = await request.json()
    email = _normalize_email(body.get("email") or "")
    resposta = {"status": "reset_sent"}
    if not _valid_email_shape(email):
        return resposta
    _rate_limit_guard(
        "auth_reset_email", email, 5, 3600.0,
        "Muitos pedidos para este e-mail. Tente novamente em uma hora.",
    )
    credencial = PROFESSIONAL_CREDENTIALS.get(email)
    if not isinstance(credencial, dict):
        return resposta
    link = await _send_password_reset_email(credencial)
    _save_identity_state()
    if link:
        resposta["dev_link"] = link
    return resposta


@app.post("/api/auth/password-reset/confirm")
async def auth_password_reset_confirm(request: Request):
    """Consome o token e grava a nova senha.

    Derruba todas as sessões vivas daquele e-mail: se a recuperação foi pedida
    porque alguém entrou na conta, deixar a sessão do invasor de pé anularia o
    efeito de trocar a senha.
    """
    _rate_limit_guard(
        "auth_reset_confirm", _client_ip(request), 30, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    body = await request.json()
    token = str(body.get("token") or "").strip()
    password = str(body.get("password") or "")
    confirm = str(body.get("password_confirm") or password)
    if password != confirm:
        raise HTTPException(status_code=400, detail="A confirmação da senha não confere")
    queixa = _password_policy_error(password)
    if queixa:
        raise HTTPException(status_code=400, detail=queixa)
    credencial = _consume_credential_token("reset", token)
    if not isinstance(credencial, dict):
        _save_identity_state()
        raise HTTPException(
            status_code=400,
            detail="Link de recuperação inválido ou expirado. Peça um novo e-mail.",
        )
    email = _normalize_email(credencial.get("email") or "")
    _set_professional_password(credencial, password)
    # Abrir o link de recuperação prova a caixa de entrada tanto quanto o de
    # verificação: quem redefiniu a senha por e-mail está verificado.
    credencial["email_verified"] = True
    credencial["email_verified_at"] = (
        credencial.get("email_verified_at") or _utc_now_iso()
    )
    credencial["updated_at"] = _utc_now_iso()
    _revoke_professional_sessions(email)
    _save_identity_state()
    LOGGER.info(
        json.dumps(
            {
                "event": "froid.professional_password_reset",
                "remote_addr": _client_ip(request),
            },
            ensure_ascii=False,
        )
    )
    return _issue_session(
        {
            "email": email,
            "name": str(credencial.get("name") or ""),
            "provider": "password",
        }
    )


@app.get("/api/auth/me")
async def auth_me(request: Request):
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "", 1).strip() if auth_header.startswith("Bearer ") else ""
    user = _session_user_for_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    user = dict(user)
    user = _attach_tenant_contexts(user)
    # A guarda vive aqui e no login, e nao em cada rota: esta e a chamada que o
    # front faz a cada carregamento de pagina, entao a revogacao aparece como
    # mensagem no proximo carregamento em vez de virar tela vazia. O dado em si
    # ja esta protegido antes disto — `_tenant_context_from_request` reconsulta
    # o Postgres a cada requisicao e os chamadores recusam sem contexto.
    _guard_acesso_revogado(user)
    user["access_status"] = _effective_professional_access_status(user)
    SESSION_USERS[token] = user
    return {key: value for key, value in user.items() if not key.startswith("_")}


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "", 1).strip() if auth_header.startswith("Bearer ") else ""
    if token:
        SESSION_USERS.pop(token, None)
    return {"status": "ok"}


@app.post("/api/auth/active-organization")
async def set_active_organization(request: Request):
    auth_header = request.headers.get("authorization", "")
    token = auth_header.replace("Bearer ", "", 1).strip() if auth_header.startswith("Bearer ") else ""
    user = _session_user_for_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    body = await request.json()
    organization_id = str(body.get("organization_id") or "").strip()
    enriched = _attach_tenant_contexts(user)
    if not any(
        str(item.get("organization_id") or "") == organization_id
        for item in enriched.get("organizations") or []
        if isinstance(item, dict)
    ):
        raise HTTPException(status_code=403, detail="organização não pertence ao usuário")
    _guard_acesso_revogado(enriched)
    enriched["active_organization_id"] = organization_id
    SESSION_USERS[token] = enriched
    return {"status": "ok", "active_organization_id": organization_id}


@app.get("/api/organizations")
async def list_current_user_organizations(request: Request):
    user = _require_current_user(request)
    enriched = _attach_tenant_contexts(user)
    user.update(enriched)
    return {
        "organizations": enriched.get("organizations") or [],
        "active_organization_id": enriched.get("active_organization_id") or "",
        "authorization_mode": FROID_TENANT_AUTHORIZATION_MODE,
    }


@app.get("/api/organizations/{organization_id}/members")
async def list_organization_members(organization_id: str, request: Request):
    context = _require_tenant_management_context(request, organization_id, "members.manage")
    members = TENANT_STORE.list_members(organization_id)
    _record_tenant_success(
        context, "member.list", "organization_membership",
        metadata={"result_count": len(members)},
    )
    return {"members": members}


@app.post("/api/organizations/{organization_id}/members/invitations")
async def invite_organization_member(organization_id: str, request: Request):
    context = _require_tenant_management_context(
        request, organization_id, "members.manage"
    )
    body = await request.json()
    invited_email = _normalize_email(body.get("email") or "")
    roles = {
        str(role).strip().lower()
        for role in (body.get("roles") if isinstance(body.get("roles"), list) else ["professional"])
        if str(role).strip()
    }
    if not invited_email:
        raise HTTPException(status_code=400, detail="email do profissional obrigatório")
    recusa = await _dominio_que_nao_recebe(
        invited_email, "a pessoa convidada não conseguiria entrar com esse endereço",
        "members/invitations",
    )
    if recusa:
        return recusa
    if not roles or roles - TENANT_ROLES:
        raise HTTPException(status_code=400, detail="papéis organizacionais inválidos")
    if "owner" in roles and "owner" not in context.roles:
        raise HTTPException(status_code=403, detail="somente proprietário pode convidar outro proprietário")
    expires_hours = min(168, max(1, _local_int(body.get("expires_hours") or 72)))
    invitation_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(invitation_token.encode("utf-8")).hexdigest()
    invitation_id = TENANT_STORE.create_member_invitation(
        organization_id=organization_id,
        invited_by_membership_id=context.membership_id,
        invited_email=invited_email,
        token_hash=token_hash,
        roles=roles,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=expires_hours),
    )
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="member.invite",
        resource_type="membership_invitation",
        resource_id=invitation_id,
        metadata={"roles": sorted(roles), "expires_hours": expires_hours},
    )
    role_slug, role_label = _team_invite_role(roles)
    team_invite = {
        "invitation_id": invitation_id,
        "display_id": "froid-" + invitation_id.replace("-", "")[:12],
        "invitation_token": invitation_token,
        "expires_in_hours": expires_hours,
        "role": role_label,
        "invite_url": _public_team_invite_url(
            str(body.get("base_url") or ""), invitation_token, role_slug
        ),
        "invited_email": invited_email,
        "clinic_name": " ".join(str(body.get("clinic_name") or "").split())[:120],
        "note": "o token é exibido uma única vez e deve ser enviado ao destinatário por canal seguro",
    }
    team_invite["whatsapp_message"] = _build_team_invite_message(team_invite)
    return team_invite


@app.get("/api/organization-invitations/{token}")
async def organization_invitation_details(token: str, request: Request):
    # Publico de proposito (espelho do GET do convite de paciente): a tela
    # mostra clinica + e-mail convidado e decide o formulario. Nao resgata nada.
    # Rate-limit por IP contra varredura de tokens.
    _rate_limit_guard(
        "org_invite_details", _client_ip(request), 60, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    if not TENANT_STORE.enabled:
        raise HTTPException(status_code=409, detail="persistência dual obrigatória")
    token_value = str(token or "").strip()
    if not token_value:
        raise HTTPException(status_code=400, detail="token de convite obrigatório")
    token_hash = hashlib.sha256(token_value.encode("utf-8")).hexdigest()
    details = TENANT_STORE.member_invitation_details(token_hash=token_hash)
    if not details:
        raise HTTPException(status_code=404, detail="convite inválido ou expirado")
    if details.get("status") != "pending" or details.get("expired"):
        # Link velho (aceito, revogado, vencido) nao revela e-mail, clinica nem papel.
        return {"status": details.get("status"), "expired": bool(details.get("expired"))}
    # A tela decide o formulario como a do paciente decide o "password_only".
    try:
        identidade = _identidade_do_convidado(_normalize_email(details.get("invited_email") or ""))
    except Exception:
        LOGGER.exception("Nao foi possivel classificar a identidade do convidado")
        raise HTTPException(status_code=503, detail="convite indisponível no momento; tente em instantes")
    papeis = {str(r).strip().lower() for r in (details.get("roles") or [])}
    details["has_password"] = identidade["tipo"] == "senha"
    details["google_only"] = identidade["tipo"] == "sem_senha"
    details["blocked"] = identidade["tipo"] == "desativada"
    details["requires_session"] = bool(papeis - PAPEIS_DO_ACEITE_PUBLICO)
    return details


# Papeis que o aceite PUBLICO pode conceder. Gestao (owner/administrator) le a
# clinica inteira; por link de WhatsApp encaminhavel, nao. Esses aceitam pelo
# caminho com sessao (Google ou login com e-mail verificado). Revisao 06/10/2026.
PAPEIS_DO_ACEITE_PUBLICO = frozenset({"professional", "supervisor"})


def _identidade_do_convidado(email: str) -> dict:
    """Como o e-mail convidado ja existe no FROID (revisao de seguranca 06/10/2026).

    - "senha": credencial com senha E e-mail provado -> o aceite pede essa senha;
    - "sem_senha": a identidade existe (perfil, membership ou usuario) mas sem
      senha provada -- tipicamente conta so-Google. Criar senha aqui seria TOMAR a
      conta de outra pessoa: o aceite publico recusa e manda para o Google;
    - "nova": nenhuma identidade (credencial nao verificada, deixada por um
      cadastro abandonado, nao conta: o aceite a substitui, como o register faz);
    - "desativada": a plataforma desativou a pessoa; o convite nao a reativa.
    Falha ao ler o banco levanta: na duvida, nao se cria senha sobre ninguem.
    """
    credencial = PROFESSIONAL_CREDENTIALS.get(email)
    if (isinstance(credencial, dict) and credencial.get("password_hash")
            and credencial.get("email_verified")):
        status = TENANT_STORE.user_status(email)
        return {"tipo": "desativada" if status not in {"", "active"} else "senha",
                "credencial": credencial}
    status = TENANT_STORE.user_status(email)
    if status not in {"", "active"}:
        return {"tipo": "desativada", "credencial": None}
    if status or PROFESSIONAL_PROFILES.get(email):
        return {"tipo": "sem_senha", "credencial": None}
    return {"tipo": "nova", "credencial": None}


@app.post("/api/organization-invitations/accept")
async def accept_organization_invitation(request: Request):
    user = _require_current_user(request)
    if not TENANT_STORE.enabled:
        raise HTTPException(status_code=409, detail="persistência dual obrigatória")
    body = await request.json()
    invitation_token = str(body.get("invitation_token") or "").strip()
    if not invitation_token:
        raise HTTPException(status_code=400, detail="token de convite obrigatório")
    token_hash = hashlib.sha256(invitation_token.encode("utf-8")).hexdigest()
    try:
        context = TENANT_STORE.accept_member_invitation(
            token_hash=token_hash,
            email=user.get("email") or "",
            display_name=user.get("name") or "",
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="convite destinado a outro email")
    except ValueError as exc:
        if str(exc) == "organization_member_limit_reached":
            raise HTTPException(status_code=409, detail="limite de profissionais do plano atingido")
        if str(exc) == "organization_subscription_inactive":
            raise HTTPException(status_code=402, detail="plano FROID inativo")
        if str(exc) == "user_disabled":
            raise HTTPException(status_code=403, detail="acesso desativado pela plataforma FROID")
        raise HTTPException(status_code=404, detail="convite inválido ou expirado")
    TENANT_STORE.record_access_audit(
        organization_id=context["organization_id"],
        actor_user_id=context["user_id"],
        action="member.join",
        resource_type="organization_membership",
        resource_id=context["membership_id"],
    )
    refreshed = _attach_tenant_contexts(user)
    user.update(refreshed)
    return {"status": "accepted", "membership": context}


@app.post("/api/organization-invitations/{token}/accept")
async def accept_organization_invitation_pelo_link(token: str, request: Request):
    """Aceite PUBLICO do convite de equipe — espelho do aceite do paciente
    (/api/session-invites/{token}/accept). Decisao do dono em 05/10/2026, depois
    de cinco tentativas falhadas do modelo "entre logado com o e-mail convidado".

    O convidado abre o link, cria a senha (ou informa a que ja tem) e entra na
    clinica num passo so, sem sessao previa: o e-mail NAO vem do formulario nem
    do navegador — vem do proprio convite, que a clinica emitiu para aquele
    endereco. Assim a trava invited_email x e-mail casa por construcao, e um
    navegador logado com OUTRA conta (a dona da clinica, no caso real) nao
    atrapalha mais.

    Procedencia: como no paciente, a entrega do link pela clinica e a prova; nao
    ha confirmacao de caixa. A credencial fica marcada verified_via =
    clinic_invitation para isso ser auditavel. Senha ja existente NUNCA e
    redefinida por aqui (anti-sequestro): o convite exige a senha atual.
    """
    _rate_limit_guard(
        "org_invite_accept", _client_ip(request), 30, 900.0,
        "Muitas tentativas. Aguarde alguns minutos e tente novamente.",
    )
    if not TENANT_STORE.enabled:
        raise HTTPException(status_code=409, detail="persistência dual obrigatória")
    token_value = str(token or "").strip()
    if not token_value:
        raise HTTPException(status_code=400, detail="token de convite obrigatório")
    token_hash = hashlib.sha256(token_value.encode("utf-8")).hexdigest()
    details = TENANT_STORE.member_invitation_details(token_hash=token_hash)
    if not details or details.get("status") != "pending" or details.get("expired"):
        raise HTTPException(status_code=404, detail="convite inválido ou expirado")
    email = _normalize_email(details.get("invited_email") or "")
    if not _valid_email_shape(email):
        raise HTTPException(status_code=404, detail="convite inválido ou expirado")
    # Chave por convite + e-mail: quem tem o link nao consegue esgotar o limite
    # de outro convite do mesmo e-mail (bloqueio do convidado legitimo).
    _rate_limit_guard(
        "org_invite_accept_email", token_hash[:16] + ":" + email, 10, 900.0,
        "Muitas tentativas para este convite. Aguarde alguns minutos.",
    )
    papeis = {str(r).strip().lower() for r in (details.get("roles") or [])}
    if papeis - PAPEIS_DO_ACEITE_PUBLICO:
        raise HTTPException(
            status_code=403,
            detail=("Convite de gestão da clínica: entre com a sua conta (Google ou "
                    "e-mail e senha) e aceite pelo painel."),
        )
    try:
        identidade = _identidade_do_convidado(email)
    except Exception:
        LOGGER.exception("Nao foi possivel classificar a identidade do convidado")
        raise HTTPException(status_code=503, detail="convite indisponível no momento; tente em instantes")
    if identidade["tipo"] == "desativada":
        raise HTTPException(status_code=403, detail="acesso desativado pela plataforma FROID")
    if identidade["tipo"] == "sem_senha":
        raise HTTPException(
            status_code=409,
            detail=("Este e-mail já tem acesso FROID pelo Google. Use “Continuar com o "
                    "Google” nesta página para entrar na clínica."),
        )
    body = await request.json()
    password = str(body.get("password") or "")
    existente = identidade["credencial"]
    tem_senha = identidade["tipo"] == "senha"
    # 1) Valida tudo ANTES de mudar qualquer estado.
    if tem_senha:
        if not _verify_professional_password(existente, password):
            raise HTTPException(status_code=401, detail="Senha incorreta para este e-mail")
        nome = str(existente.get("name") or "").strip() or email.split("@", 1)[0]
    else:
        confirm = str(body.get("password_confirm") or password)
        if password != confirm:
            raise HTTPException(status_code=400, detail="A confirmação da senha não confere")
        queixa = _password_policy_error(password)
        if queixa:
            raise HTTPException(status_code=400, detail=queixa)
        nome = str(body.get("name") or "").strip()[:300]
        if not nome:
            raise HTTPException(status_code=400, detail="Informe seu nome")
    # 2) Vinculo com a clinica (limite de membros e assinatura valem aqui).
    try:
        context = TENANT_STORE.accept_member_invitation(
            token_hash=token_hash, email=email, display_name=nome,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="convite destinado a outro email")
    except ValueError as exc:
        if str(exc) == "organization_member_limit_reached":
            raise HTTPException(status_code=409, detail="limite de profissionais do plano atingido")
        if str(exc) == "organization_subscription_inactive":
            raise HTTPException(status_code=402, detail="plano FROID inativo")
        if str(exc) == "user_disabled":
            raise HTTPException(status_code=403, detail="acesso desativado pela plataforma FROID")
        raise HTTPException(status_code=404, detail="convite inválido ou expirado")
    # 3) So entao a credencial. Identidade "nova": credencial nova (substitui uma
    # nao verificada deixada por cadastro abandonado -- nunca uma provada). A de
    # quem ja tinha senha provada nao e tocada.
    agora = _utc_now_iso()
    if not tem_senha:
        credencial = {
            "email": email, "name": nome, "provider": "password",
            "created_at": agora, "updated_at": agora,
            "email_verified": True, "verified_via": "clinic_invitation", "verified_at": agora,
        }
        _set_professional_password(credencial, password)
    else:
        credencial = existente
    credencial["last_auth_at"] = agora
    PROFESSIONAL_CREDENTIALS[email] = credencial
    # O vinculo ja foi gravado (passo 2). Daqui para baixo nada pode transformar
    # um aceite feito em erro: o convidado receberia 500 e, ao tentar de novo,
    # "convite expirado". Falhas viram registro; a sessao, se falhar, o login cobre.
    try:
        _save_identity_state()
    except Exception:
        LOGGER.exception("Aceite de convite gravado, mas o estado de identidade nao salvou")
    try:
        TENANT_STORE.record_access_audit(
            organization_id=context["organization_id"],
            actor_user_id=context["user_id"],
            action="member.join",
            resource_type="organization_membership",
            resource_id=context["membership_id"],
            ip_address=_client_ip(request),
            user_agent=str(request.headers.get("user-agent") or "")[:300],
            metadata={"via": "invitation_link", "credential_created": not tem_senha},
        )
    except Exception:
        LOGGER.exception("Aceite de convite gravado, mas a auditoria falhou")
    try:
        sessao = _issue_session({"email": email, "name": nome, "provider": "password"})
    except Exception:
        LOGGER.exception("Aceite de convite gravado, mas a sessao nao foi emitida")
        return {"status": "accepted", "membership": context, "session": "login_required"}
    return {"status": "accepted", "membership": context, **sessao}


@app.delete("/api/organizations/{organization_id}/members/{membership_id}")
async def revoke_organization_member(
    organization_id: str, membership_id: str, request: Request
):
    context = _require_tenant_management_context(
        request, organization_id, "members.manage"
    )
    if membership_id == context.membership_id:
        raise HTTPException(
            status_code=409,
            detail="use o fluxo de transferência de propriedade para remover a própria conta",
        )
    try:
        TENANT_STORE.revoke_membership(
            organization_id=organization_id,
            membership_id=membership_id,
            allow_owner_revoke="owner" in context.roles,
        )
    except PermissionError:
        raise HTTPException(status_code=403, detail="somente proprietário pode remover proprietário")
    except ValueError as exc:
        reason = str(exc)
        if reason == "cannot_revoke_last_owner":
            raise HTTPException(status_code=409, detail="não é permitido remover o último proprietário")
        raise HTTPException(status_code=404, detail="vínculo profissional não encontrado")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="member.revoke",
        resource_type="organization_membership",
        resource_id=membership_id,
    )
    return {"status": "revoked", "membership_id": membership_id}


@app.get(
    "/api/organizations/{organization_id}/patients/{patient_id}/assignments"
)
async def list_patient_assignments(
    organization_id: str, patient_id: str, request: Request
):
    context = _require_tenant_management_context(
        request, organization_id, "assignments.manage"
    )
    assignments = TENANT_STORE.list_patient_assignments(
        organization_id=organization_id, patient_id=patient_id
    )
    _record_tenant_success(
        context, "patient.assignment.list", "patient", patient_id,
        {"result_count": len(assignments)},
    )
    return {"assignments": assignments}


@app.post(
    "/api/organizations/{organization_id}/patients/{patient_id}/assignments"
)
async def create_patient_assignment(
    organization_id: str, patient_id: str, request: Request
):
    context = _require_tenant_management_context(
        request, organization_id, "assignments.manage"
    )
    body = await request.json()
    membership_id = str(body.get("membership_id") or "").strip()
    assignment_type = str(body.get("assignment_type") or "care_team").strip()
    if assignment_type not in {"primary", "care_team", "supervisor", "read_only"}:
        raise HTTPException(status_code=400, detail="tipo de atribuição inválido")
    if assignment_type == "supervisor":
        subscription = TENANT_STORE.subscription_status(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
        if not subscription or not bool(
            (subscription.get("entitlements") or {}).get("supervision")
        ):
            raise HTTPException(status_code=403, detail="supervisão não incluída no plano")
    if not membership_id:
        raise HTTPException(status_code=400, detail="vínculo profissional obrigatório")
    try:
        assignment_id = TENANT_STORE.assign_patient(
            organization_id=organization_id,
            patient_id=patient_id,
            membership_id=membership_id,
            assignment_type=assignment_type,
        )
    except ValueError as exc:
        reason = str(exc)
        if reason == "patient_not_found":
            raise HTTPException(status_code=404, detail="paciente não encontrado na organização")
        if reason == "assignment_role_mismatch":
            raise HTTPException(
                status_code=409,
                detail="papel incompatível com a atribuição clínica",
            )
        if reason == "primary_assignment_exists":
            raise HTTPException(
                status_code=409,
                detail="paciente já possui profissional primário ativo",
            )
        raise HTTPException(status_code=404, detail="profissional ativo não encontrado na organização")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="patient.assign",
        resource_type="patient_assignment",
        resource_id=assignment_id,
        metadata={
            "patient_id": patient_id,
            "membership_id": membership_id,
            "assignment_type": assignment_type,
        },
    )
    return {"status": "assigned", "assignment_id": assignment_id}


@app.delete(
    "/api/organizations/{organization_id}/patients/{patient_id}/assignments/{assignment_id}"
)
async def delete_patient_assignment(
    organization_id: str,
    patient_id: str,
    assignment_id: str,
    request: Request,
):
    context = _require_tenant_management_context(
        request, organization_id, "assignments.manage"
    )
    try:
        TENANT_STORE.revoke_patient_assignment(
            organization_id=organization_id,
            patient_id=patient_id,
            assignment_id=assignment_id,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="atribuição ativa não encontrada")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="patient.unassign",
        resource_type="patient_assignment",
        resource_id=assignment_id,
        metadata={"patient_id": patient_id},
    )
    return {"status": "revoked", "assignment_id": assignment_id}


# ---------------------------------------------------------------------------
# NR-1 psychosocial compliance (Portaria MTE 1.419/2024)
#
# The employer-facing surface. None of these routes can reach an individual
# answer: the aggregate comes out of a k-clamped SQL function and the runtime
# database role holds no SELECT on the raw answer tables.
# ---------------------------------------------------------------------------
def _require_enterprise_context(
    request: Request, organization_id: str, permission: str
) -> AccessContext:
    context = _require_tenant_management_context(request, organization_id, permission)
    if not context.is_enterprise:
        raise HTTPException(
            status_code=409,
            detail="módulo NR-1 disponível apenas para organizações do tipo enterprise",
        )
    return context


def _nr1_representativeness(progress: dict) -> nr1_compliance.Representativeness:
    """O Portão A tal como o banco o aplicou, para poder explicá-lo.

    Os parâmetros vêm dos critérios vinculados à campanha. Quando ela não tem
    critérios, o progresso devolve nulo e vale o padrão da plataforma — a mesma
    resolução que froid_nr1_required_sample faz por coalesce, e é de propósito
    que os dois lados decidam igual: quem lê a tela e quem lê o SQL precisam
    chegar ao mesmo número.
    """
    overrides = {
        "margin_of_error": progress.get("sampling_margin_of_error"),
        "confidence_z": progress.get("sampling_confidence_z"),
        "census_threshold": progress.get("census_threshold_ratio"),
    }
    return nr1_compliance.representativeness(
        int(progress.get("target_headcount") or 0),
        int(progress.get("substantive_responses") or 0),
        **{name: float(value) for name, value in overrides.items() if value is not None},
    )


def _nr1_representativeness_payload(
    verdict: nr1_compliance.Representativeness,
) -> dict:
    """O veredito em forma serializável, para a tela dizer quanto falta."""
    return {
        "population": verdict.population,
        "achieved": verdict.achieved,
        "required": verdict.required,
        "mode": verdict.mode,
        "met": verdict.met,
        "confidence": round(verdict.confidence, 4),
        "margin_of_error": verdict.margin_of_error,
    }


def _nr1_criteria_for(context: AccessContext) -> nr1_compliance.GradationCriteria:
    """The organization's documented criteria, or the seeded default.

    Subitem 1.5.4.4.2.2 makes the gradations the organization's own, and the
    Manual requires the same ones across every risk type in the PGR — so a
    client already running a 3x3 matrix keeps it, and FROID grades on that.
    """
    try:
        document = TENANT_STORE.nr1_active_criteria(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    except Exception:
        LOGGER.exception("Unable to read NR-1 criteria; falling back to default")
        return nr1_compliance.DEFAULT_CRITERIA
    if not document:
        return nr1_compliance.DEFAULT_CRITERIA
    try:
        return nr1_compliance.GradationCriteria.from_document(document)
    except ValueError:
        LOGGER.exception("Stored NR-1 criteria are invalid; falling back to default")
        return nr1_compliance.DEFAULT_CRITERIA


def _nr1_review_interval_months(context: AccessContext) -> int:
    """O teto de revisão que 1.5.4.4.6 impõe a esta organização.

    Dois anos, ou até três quando ela tem sistema de gestão de SST certificado
    (1.5.4.4.6.1) — o Manual do GRO cita a ISO 45001:2018 como exemplo. O banco
    já impede esticar sem a certificação, por CHECK em gro_risk_criteria; aqui
    só se lê o que ficou publicado.
    """
    try:
        document = TENANT_STORE.nr1_active_criteria(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    except Exception:
        LOGGER.exception("Unable to read NR-1 review interval; falling back to 24")
        return 24
    if not document:
        return 24
    return max(1, min(36, int(document.get("review_interval_months") or 24)))


@app.post("/api/leads/nr1")
async def register_nr1_lead(request: Request):
    """Contato deixado no diagnóstico de prontidão do site.

    Endpoint público, sem autenticação — e por isso com três cuidados.

    Limite de taxa por IP, porque formulário aberto na internet é alvo de
    robô antes de ser alvo de cliente.

    Nada de dado sensível: aqui entram nome, e-mail corporativo, empresa,
    cargo e o resultado da calculadora. O contexto vale mais do que parece
    para o comercial — saber, antes de ligar, que aquele lead tem 40 pessoas
    e portanto o caminho dele é a AEP evita uma conversa que terminaria em
    frustração dos dois lados.

    E o e-mail é chave única: quem volta ao site e recalcula atualiza a
    própria visita em vez de virar duas pessoas na base.
    """
    _rate_limit_guard(
        "leads", _client_ip(request), 5, 3600.0,
        "Muitos envios deste endereço. Tente novamente mais tarde.",
    )
    body = await request.json()

    def _texto(chave: str, limite: int) -> str:
        return str(body.get(chave) or "").strip()[:limite]

    nome = _texto("nome", 120)
    email = _texto("email", 180)
    empresa = _texto("empresa", 180)
    if len(nome) < 2 or "@" not in email or not empresa:
        raise HTTPException(
            status_code=400, detail="nome, e-mail e empresa são obrigatórios"
        )
    if not TENANT_STORE.enabled:
        # Sem persistência dual não há onde gravar. Devolver 200 fingindo que
        # gravou perderia o lead em silêncio, que é pior que a falha visível.
        raise HTTPException(status_code=503, detail="cadastro indisponível no momento")
    origem = _texto("origem", 60) or "diagnostico-nr1"
    # 02/12/2026: um pedido do kit chegou com ".com.be" no lugar de ".com.br"
    # e ninguém soube. O domínio que não recebe e-mail é recusado AQUI, antes
    # de gravar, com a correção provável.
    recusa = await _dominio_que_nao_recebe(
        email,
        "o kit não chegaria" if origem == ORIGEM_KIT_NR1 else "não conseguiríamos responder",
        "leads/nr1",
    )
    if recusa:
        return recusa
    lead = {
        "nome": nome, "email": email, "empresa": empresa,
        "cargo": _texto("cargo", 120), "telefone": _texto("telefone", 40),
        "contexto": _texto("contexto", 300), "origem": origem,
        "cnpj": "", "estabelecimentos": None, "trabalhadores": None,
    }
    if origem == ORIGEM_KIT_NR1:
        # 24/11/2026, pedido do dono: o kit vem com a proposta já calculada, e
        # para calculá-la estes três campos são obrigatórios. Cada recusa diz
        # QUAL campo falhou (regra 2.11).
        cnpj = proposta_nr1.normalizar_cnpj(_texto("cnpj", 40))
        if not cnpj:
            raise HTTPException(status_code=400, detail="CNPJ inválido: confira os 14 caracteres.")
        estabelecimentos = proposta_nr1.inteiro_positivo(
            body.get("estabelecimentos"), proposta_nr1.MAX_ESTABELECIMENTOS)
        if estabelecimentos is None:
            raise HTTPException(
                status_code=400,
                detail="Informe o número de estabelecimentos (um número inteiro a partir de 1).")
        trabalhadores = proposta_nr1.inteiro_positivo(
            body.get("trabalhadores"), proposta_nr1.MAX_TRABALHADORES)
        if trabalhadores is None:
            raise HTTPException(
                status_code=400,
                detail="Informe o número de trabalhadores (um número inteiro a partir de 1).")
        lead.update(cnpj=cnpj, estabelecimentos=estabelecimentos, trabalhadores=trabalhadores)
    try:
        lead_id = TENANT_STORE.register_marketing_lead(**lead)
    except Exception:
        LOGGER.exception("Falha ao registrar lead do diagnóstico NR-1")
        raise HTTPException(status_code=503, detail="cadastro indisponível no momento")
    if origem != ORIGEM_KIT_NR1:
        # Até 23/11/2026 esta frase prometia "o material chega no seu e-mail"
        # sem que nada fosse enviado. Agora diz só o que de fato aconteceu.
        return {"status": "ok", "mensagem": "Recebemos seu contato."}
    # 23/11/2026, determinação do dono: o kit sai SÓ por e-mail, num link
    # individual que expira. A resposta não traz link nenhum — até aqui trazia
    # o endereço público do PDF, e um e-mail inventado liberava o kit na tela.
    retrato = _retrato_da_proposta_nr1(lead, lead_id)
    enviado_ao_visitante, equipe_avisada = await _entregar_kit_nr1(lead, retrato)
    validade = f"{KIT_NR1_VALIDADE_HORAS} horas"
    if enviado_ao_visitante and retrato:
        mensagem = (
            f"Enviamos para {email} os links do kit e da proposta. Eles valem por "
            f"{validade}. Se não chegar em alguns minutos, confira a caixa de spam."
        )
    elif enviado_ao_visitante:
        mensagem = (
            f"Enviamos para {email} o link do kit, válido por {validade}. Não "
            "conseguimos calcular a proposta agora; nossa equipe foi avisada e "
            "vai enviá-la."
        )
    elif equipe_avisada:
        mensagem = (
            "Recebemos seu cadastro, mas não conseguimos enviar o e-mail agora. "
            f"Nossa equipe já foi avisada e vai enviar o kit e a proposta para {email}."
        )
    else:
        mensagem = (
            "Recebemos seu cadastro, mas não conseguimos enviar o e-mail agora. "
            f"Tente de novo mais tarde ou peça o kit e a proposta por {CONTATO_DESTINO}."
        )
    # As duas marcas a mais deixam as páginas em en/fr/es dizerem o mesmo que
    # `mensagem` no idioma delas, sem traduzir texto no servidor.
    return {
        "status": "ok",
        "email_enviado": enviado_ao_visitante,
        "proposta_calculada": retrato is not None,
        "equipe_avisada": equipe_avisada,
        "mensagem": mensagem,
    }


# O kit de demonstração NR-1 (PDF gerado por tools/gerar-kit-demonstracao-nr1.py
# a partir do piloto simulado) e a origem que o formulário do site envia.
#
# O PDF mora DENTRO do backend, fora da pasta pública do site: até 23/11/2026
# ficava em froid-site-dev/site-assets/docs/, e qualquer um com o endereço o
# baixava sem cadastro. Agora só sai por GET /api/kit-nr1/<token>, com o token
# individual que vai no e-mail. A validade é decisão do dono, não medida: era
# 7 dias; desde 24/11/2026 é 24 horas, aqui e só aqui. O mesmo token abre a
# proposta personalizada em GET /api/proposta-nr1/<token>.
ORIGEM_KIT_NR1 = "kit-demonstracao-nr1"
KIT_NR1_ARQUIVO = Path(__file__).resolve().parent / "assets" / "froid-kit-demonstracao-nr1.pdf"
KIT_NR1_ROTA = "/api/kit-nr1/"
# A planilha de estrutura e convites (tools/gerar-planilha-estrutura-nr1.py,
# fórmulas recalculadas) vai junto com o kit, pelo mesmo token (01/12/2026).
KIT_NR1_PLANILHA = Path(__file__).resolve().parent / "assets" / "froid-planilha-estrutura-nr1.xlsx"
KIT_NR1_PLANILHA_ROTA = "/api/kit-nr1-planilha/"
PROPOSTA_NR1_ROTA = "/api/proposta-nr1/"
KIT_NR1_VALIDADE_HORAS = 24
KIT_NR1_PAGINA_DO_FORMULARIO = "/nr1/apresentacao-nr1.html#pedir-kit"


def _hash_do_token_do_kit(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _milhar(numero: int) -> str:
    """1.200, e não 1200 nem 1,200: o e-mail é lido em pt-BR."""
    return f"{int(numero):,}".replace(",", ".")


def _retrato_da_proposta_nr1(lead: dict, lead_id: Optional[str]) -> Optional[dict]:
    """A proposta calculada agora, pela tabela vigente — ou None, com o motivo no log.

    None não perde o pedido: o kit segue, a tela diz que a proposta não foi
    calculada e a equipe recebe o aviso para enviá-la à mão (regra 2.2).
    """
    if not lead_id:
        LOGGER.warning(json.dumps({"event": "froid.proposta_nr1_without_lead_id"}))
        return None
    try:
        tabela, procedencia = _nr1_pricing_tabela_vigente()
        return proposta_nr1.montar_retrato(
            lead=lead, lead_id=lead_id, tabela=tabela, procedencia=procedencia,
            emitida_em=datetime.now(timezone.utc),
        )
    except HTTPException as erro:
        LOGGER.warning(json.dumps({"event": "froid.proposta_nr1_pricing_unavailable",
                                   "detail": str(erro.detail)[:200]}))
    except pricing_nr1.TabelaInvalida as erro:
        LOGGER.warning(json.dumps({"event": "froid.proposta_nr1_pricing_refused",
                                   "detail": str(erro)[:200]}))
    except Exception:
        LOGGER.exception(json.dumps({"event": "froid.proposta_nr1_build_failed"}))
    return None


async def _entregar_kit_nr1(lead: dict, retrato: Optional[dict] = None) -> tuple[bool, bool]:
    """Gera o link individual, manda ao visitante e avisa a equipe.

    O lead já está gravado quando isto roda; falha de SMTP não o perde, e por
    isso não vira 503. Mas não fica muda (regra 2.2): cada falha grava o
    próprio motivo no log, sem o e-mail nem o nome de quem pediu.

    O visitante recebe primeiro, para o aviso à equipe dizer se o kit chegou
    a ele — sem isso a equipe não saberia que precisa mandar à mão.
    Devolve (visitante recebeu, equipe foi avisada), para a tela dizer a verdade.
    """
    if not froid_mailer.mailer_enabled():
        LOGGER.warning(json.dumps({"event": "froid.kit_nr1_mailer_disabled"}))
        return False, False
    token = secrets.token_urlsafe(32)
    try:
        link_gravado = await asyncio.to_thread(
            TENANT_STORE.registrar_link_do_kit,
            email=lead["email"],
            token_sha256=_hash_do_token_do_kit(token),
            validade_horas=KIT_NR1_VALIDADE_HORAS,
            proposta=retrato,
        )
    except Exception:
        LOGGER.exception(json.dumps({"event": "froid.kit_nr1_link_store_failed"}))
        link_gravado = False
    else:
        if not link_gravado:
            LOGGER.warning(json.dumps({"event": "froid.kit_nr1_link_without_lead"}))

    entregue = False
    validade = f"{KIT_NR1_VALIDADE_HORAS} horas"
    if link_gravado:
        link = _public_app_base_url() + KIT_NR1_ROTA + token
        if retrato:
            proposta = (
                f"E esta é a proposta nº {retrato['numero']} para a {lead['empresa']}, "
                f"já calculada para {_milhar(retrato['estabelecimentos'])} estabelecimento(s) e "
                f"{_milhar(retrato['trabalhadores'])} trabalhadores ({retrato['mensal']} por mês, "
                "sem custo até a entrega do primeiro relatório de avaliação):\n\n"
                f"{_public_app_base_url() + PROPOSTA_NR1_ROTA + token}\n\n"
                "Na página da proposta há um botão para salvá-la em PDF.\n\n"
            )
        else:
            proposta = (
                "A proposta com os dados da sua empresa não pôde ser calculada agora; "
                "nossa equipe foi avisada e vai enviá-la.\n\n"
            )
        visitante = (
            f"Olá, {lead['nome']}.\n\n"
            "Obrigado pelo interesse no FROID NR-1/ISO 45003. Este é o link do kit "
            "de demonstração com os documentos que estruturamos para o GRO/PGR — "
            "critérios, AEP, classificação dos fatores, inventário de riscos e "
            "plano de ação:\n\n"
            f"{link}\n\n"
            f"{proposta}"
            "Junto vai a planilha de estrutura e convites. Ela mostra como "
            "informar os estabelecimentos, os setores, os grupos por função e a "
            "lista de convites (só matrícula ou código do contrato, sem nome, CPF "
            "ou e-mail de ninguém), com as instruções na primeira aba:\n\n"
            f"{_public_app_base_url() + KIT_NR1_PLANILHA_ROTA + token}\n\n"
            f"Os links são pessoais e valem por {validade}. Depois "
            "disso, basta pedir de novo no site.\n\n"
            "Os documentos do kit usam uma empresa fictícia, com dados simulados e sem "
            "validade documental. Nossa equipe pode entrar em contato para mostrar "
            "o processo com a estrutura da sua empresa; se preferir não receber "
            f"contato, responda a este e-mail pedindo a exclusão.\n\nFROID\n{CONTATO_DESTINO}\n"
        )
        try:
            await asyncio.to_thread(
                froid_mailer.send_email, lead["email"],
                "FROID — Kit de demonstração e proposta NR-1", visitante, "", CONTATO_DESTINO,
            )
            entregue = True
        except froid_mailer.MailerError:
            LOGGER.warning(json.dumps({"event": "froid.kit_nr1_visitor_send_failed"}))

    situacao = (
        "Kit enviado ao visitante por e-mail (link individual, "
        f"válido por {validade})."
        if entregue
        else "ATENÇÃO: o kit NÃO chegou ao visitante. Envie o PDF manualmente "
        "respondendo a este e-mail."
    )
    if retrato:
        situacao_proposta = (
            f"Proposta nº {retrato['numero']}: {retrato['mensal']} por mês "
            f"(tabela {retrato['tabela']['codigo']})"
            + (", enviada no mesmo e-mail." if entregue else ", NÃO enviada.")
        )
    else:
        situacao_proposta = (
            "ATENÇÃO: a proposta NÃO foi calculada (tabela comercial indisponível; "
            "o motivo está no log do backend). Envie-a manualmente."
        )
    equipe = (
        "Novo pedido do kit de demonstração NR-1 pelo site.\n\n"
        f"{situacao}\n{situacao_proposta}\n\n"
        f"Nome: {lead['nome']}\n"
        f"E-mail: {lead['email']}\n"
        f"Telefone: {lead['telefone'] or 'não informado'}\n"
        f"Empresa: {lead['empresa']}\n"
        f"CNPJ: {proposta_nr1.formatar_cnpj(lead.get('cnpj') or '') or 'não informado'}\n"
        f"Estabelecimentos: {lead.get('estabelecimentos') or 'não informado'}\n"
        f"Trabalhadores: {lead.get('trabalhadores') or 'não informado'}\n"
        f"Cargo: {lead['cargo'] or 'não informado'}\n"
        f"Contexto: {lead['contexto'] or 'não informado'}\n\n"
        "O contato fica gravado na base de leads "
        "(python tools/exportar_leads.py dentro do contêiner do backend).\n"
    )
    equipe_avisada = False
    try:
        await asyncio.to_thread(
            froid_mailer.send_email, CONTATO_DESTINO,
            f"[Site FROID] Kit NR-1 pedido por {lead['empresa']}",
            equipe, "", lead["email"],
        )
        equipe_avisada = True
    except froid_mailer.MailerError:
        LOGGER.warning(json.dumps({"event": "froid.kit_nr1_team_notice_failed"}))
    return entregue, equipe_avisada


def _pagina_do_kit_indisponivel(titulo: str, texto: str) -> str:
    """Página curta para link vencido ou desconhecido, com o caminho de volta."""
    return (
        "<!doctype html><html lang=\"pt-BR\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex\">"
        f"<title>{titulo} — FROID</title></head>"
        "<body style=\"font-family:system-ui,sans-serif;max-width:36rem;margin:4rem auto;"
        "padding:0 1.25rem;line-height:1.5;color:#1e293b\">"
        f"<h1 style=\"font-size:1.4rem\">{titulo}</h1><p>{texto}</p>"
        f"<p><a href=\"{KIT_NR1_PAGINA_DO_FORMULARIO}\">Pedir o kit de demonstração no site</a></p>"
        f"<p style=\"color:#64748b;font-size:.9rem\">Dúvidas: {CONTATO_DESTINO}</p>"
        "</body></html>"
    )


@app.get(KIT_NR1_ROTA + "{token}")
async def baixar_kit_nr1(token: str, request: Request):
    """Entrega o PDF do kit a quem tem um link individual válido.

    Três respostas distintas (regra 2.11): link válido entrega o PDF; link
    vencido diz que venceu e manda pedir de novo; link desconhecido diz que não
    é um link do kit. O limite por IP impede varrer tokens no braço.
    """
    return await _entregar_arquivo_do_kit(
        token, request, KIT_NR1_ARQUIVO, "application/pdf",
        'inline; filename="froid-kit-demonstracao-nr1.pdf"',
    )


@app.get(KIT_NR1_PLANILHA_ROTA + "{token}")
async def baixar_planilha_do_kit_nr1(token: str, request: Request):
    """A planilha de estrutura e convites, pelo mesmo link individual do kit.

    Decisão do dono, 01/12/2026: "planilha vai junto com o kit". Mesmo token,
    mesma validade e mesmas três respostas do PDF.
    """
    return await _entregar_arquivo_do_kit(
        token, request, KIT_NR1_PLANILHA,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        'attachment; filename="FROID-NR1-planilha-estrutura-e-convites.xlsx"',
    )


async def _entregar_arquivo_do_kit(
    token: str, request: Request, arquivo: Path, media_type: str, disposicao: str,
):
    _rate_limit_guard(
        "kit-nr1", _client_ip(request), 30, 3600.0,
        "Muitas tentativas deste endereço. Tente novamente mais tarde.",
    )
    if not TENANT_STORE.enabled or len(token) > 100:
        situacao = "inexistente" if TENANT_STORE.enabled else "indisponivel"
    else:
        try:
            situacao = await asyncio.to_thread(
                TENANT_STORE.abrir_link_do_kit,
                token_sha256=_hash_do_token_do_kit(token),
            )
        except Exception:
            LOGGER.exception(json.dumps({"event": "froid.kit_nr1_link_lookup_failed"}))
            situacao = "indisponivel"
    if situacao == "valido":
        try:
            conteudo = await asyncio.to_thread(arquivo.read_bytes)
        except OSError:
            LOGGER.exception(json.dumps({"event": "froid.kit_nr1_file_missing",
                                         "arquivo": arquivo.name}))
            situacao = "indisponivel"
        else:
            return Response(
                content=conteudo,
                media_type=media_type,
                headers={
                    "Content-Disposition": disposicao,
                    "Cache-Control": "private, no-store",
                    "X-Robots-Tag": "noindex",
                },
            )
    if situacao == "expirado":
        return HTMLResponse(
            _pagina_do_kit_indisponivel(
                "Este link do kit expirou",
                f"O link do kit de demonstração vale por {KIT_NR1_VALIDADE_HORAS} "
                "horas. Peça de novo no site e enviaremos um link novo para o seu e-mail.",
            ),
            status_code=410,
        )
    if situacao == "inexistente":
        return HTMLResponse(
            _pagina_do_kit_indisponivel(
                "Link do kit não encontrado",
                "Este endereço não corresponde a um link do kit de demonstração. "
                "Se você pediu o kit mais de uma vez, vale só o link do e-mail mais "
                "recente.",
            ),
            status_code=404,
        )
    return HTMLResponse(
        _pagina_do_kit_indisponivel(
            "Kit indisponível no momento",
            "Não conseguimos abrir o kit agora. Tente de novo em alguns minutos.",
        ),
        status_code=503,
    )


@app.get(PROPOSTA_NR1_ROTA + "{token}")
async def abrir_proposta_nr1(token: str, request: Request):
    """A proposta personalizada, pelo mesmo link individual do kit.

    Mostra só o retrato gravado no pedido (proposta_nr1.montar_retrato): o
    valor é o que foi calculado então, com a tabela que o produziu. Quatro
    respostas distintas (regra 2.11): válida, vencida, link desconhecido, e
    link válido de um pedido em que a proposta não pôde ser calculada.
    """
    _rate_limit_guard(
        "kit-nr1", _client_ip(request), 30, 3600.0,
        "Muitas tentativas deste endereço. Tente novamente mais tarde.",
    )
    retrato = None
    if not TENANT_STORE.enabled or len(token) > 100:
        situacao = "inexistente" if TENANT_STORE.enabled else "indisponivel"
    else:
        try:
            situacao, retrato = await asyncio.to_thread(
                TENANT_STORE.abrir_proposta,
                token_sha256=_hash_do_token_do_kit(token),
            )
        except Exception:
            LOGGER.exception(json.dumps({"event": "froid.proposta_nr1_lookup_failed"}))
            situacao = "indisponivel"
    if situacao == "valido" and retrato:
        try:
            pagina = proposta_nr1.renderizar(retrato)
        except Exception:
            LOGGER.exception(json.dumps({"event": "froid.proposta_nr1_render_failed"}))
            situacao = "indisponivel"
        else:
            return HTMLResponse(
                pagina,
                headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"},
            )
    if situacao == "expirado":
        return HTMLResponse(
            _pagina_do_kit_indisponivel(
                "Este link da proposta expirou",
                f"O link da proposta vale por {KIT_NR1_VALIDADE_HORAS} horas. Peça de "
                "novo no site e enviaremos um link novo, com a proposta recalculada.",
            ),
            status_code=410,
        )
    if situacao == "inexistente":
        return HTMLResponse(
            _pagina_do_kit_indisponivel(
                "Link da proposta não encontrado",
                "Este endereço não corresponde a uma proposta. Se você pediu mais de "
                "uma vez, vale só o link do e-mail mais recente.",
            ),
            status_code=404,
        )
    if situacao == "sem_proposta":
        return HTMLResponse(
            _pagina_do_kit_indisponivel(
                "Proposta ainda não calculada",
                "Não conseguimos calcular a proposta no momento do seu pedido. Nossa "
                f"equipe foi avisada e vai enviá-la por e-mail. Dúvidas: {CONTATO_DESTINO}.",
            ),
            status_code=404,
        )
    return HTMLResponse(
        _pagina_do_kit_indisponivel(
            "Proposta indisponível no momento",
            "Não conseguimos abrir a proposta agora. Tente de novo em alguns minutos.",
        ),
        status_code=503,
    )


# Para onde vai a mensagem escrita no formulário de Sobre & Contato. O padrão
# é o mesmo endereço que as quatro versões da página publicam — se os dois
# divergirem, o visitante lê um endereço e escreve para outro. É o espelho da
# regra 2.7 aplicado a endereço, e `test_contato_site.py` confronta esta
# constante com o que cada página exibe.
CONTATO_DESTINO = (
    str(os.getenv("FROID_CONTATO_DESTINO", "") or "").strip() or "froid@froid.com.br"
)


@app.post("/api/contato")
async def receber_mensagem_de_contato(request: Request):
    """Mensagem deixada no formulário de Sobre & Contato do site.

    Endpoint público, sem autenticação, e por isso com os mesmos cuidados do
    formulário de leads: limite por IP, porque formulário aberto na internet é
    alvo de robô antes de ser alvo de cliente, e teto de tamanho em cada campo.

    A mensagem **não** é gravada em lugar nenhum: ela vira e-mail para
    `CONTATO_DESTINO` e acabou. A escolha é deliberada — `marketing_leads`
    grava e nenhuma tela lê, então mandar a mensagem para lá seria escrevê-la
    num lugar onde ninguém a encontraria. A caixa de entrada é o leitor.

    Por isso, também, falha de SMTP devolve 503 e não 200: quem escreveu
    precisa saber que a mensagem não saiu, senão fica esperando resposta de um
    e-mail que nunca chegou. É a regra 1.3 — falhe fechado, e diga que fechou.
    """
    _rate_limit_guard(
        "contato", _client_ip(request), 5, 3600.0,
        "Muitas mensagens deste endereço. Tente novamente mais tarde.",
    )
    body = await request.json()

    def _texto(chave: str, limite: int) -> str:
        return str(body.get(chave) or "").strip()[:limite]

    nome = _texto("nome", 120)
    email = _texto("email", 180)
    telefone = _texto("telefone", 40)
    mensagem = _texto("mensagem", 4000)
    assunto_origem = _texto("origem", 60) or "sobre-contato"

    if len(nome) < 2 or "@" not in email or len(mensagem) < 10:
        raise HTTPException(
            status_code=400,
            detail="nome, e-mail e uma mensagem de ao menos 10 caracteres são obrigatórios",
        )
    recusa = await _dominio_que_nao_recebe(email, "não conseguiríamos responder", "contato")
    if recusa:
        return recusa
    if not froid_mailer.mailer_enabled():
        # Sem SMTP não há para onde mandar. Devolver 200 fingindo que enviou
        # perderia a mensagem em silêncio, que é pior que a falha visível.
        raise HTTPException(
            status_code=503, detail="envio indisponível no momento"
        )

    assunto = f"[Site FROID] Mensagem de {nome}"
    corpo = (
        f"Mensagem enviada pelo formulário de contato do site ({assunto_origem}).\n\n"
        f"Nome: {nome}\n"
        f"E-mail: {email}\n"
        f"Telefone: {telefone or 'não informado'}\n\n"
        f"Mensagem:\n{mensagem}\n"
    )
    try:
        await asyncio.to_thread(
            froid_mailer.send_email,
            CONTATO_DESTINO,
            assunto,
            corpo,
            "",
            email,
        )
    except froid_mailer.MailerError:
        # O log fica com o tipo da falha; o texto da mensagem e o e-mail de
        # quem escreveu não vão parar no arquivo de log.
        LOGGER.warning(
            json.dumps(
                {"event": "froid.site_contact_send_failed", "origem": assunto_origem},
                ensure_ascii=False,
            )
        )
        raise HTTPException(
            status_code=503, detail="envio indisponível no momento"
        )
    return {
        "status": "ok",
        "mensagem": "Mensagem enviada. Respondemos no e-mail que você informou.",
    }


# ----------------------------------------------------------------------
# Validade convergente.
#
# O profissional aplica o instrumento e registra o escore; nenhum endpoint
# aqui aplica ou pontua questionário. Essa ausência é o que mantém o FROID
# como instrumentação e fora da definição de instrumento de avaliação
# psicológica.
# ----------------------------------------------------------------------


@app.get("/api/organizations/{organization_id}/validation/consent/{patient_id}")
async def read_research_consent(organization_id: str, patient_id: str, request: Request):
    """Estado do consentimento de pesquisa deste paciente."""
    context = _require_tenant_management_context(
        request, organization_id, "patients.read_assigned"
    )
    return TENANT_STORE.validation_consent_state(
        organization_id=context.organization_id,
        membership_id=context.membership_id,
        patient_id=patient_id,
    )


@app.post("/api/organizations/{organization_id}/validation/consent/{patient_id}")
async def set_research_consent(organization_id: str, patient_id: str, request: Request):
    """Registra ou revoga a participação.

    Revogar não marca uma coluna: apaga os pares deste paciente da base do
    estudo, que é o que o TCLE promete.
    """
    context = _require_tenant_management_context(
        request, organization_id, "patients.manage"
    )
    body = await request.json()
    granted = bool(body.get("granted"))
    # Retirar sempre pode. Consentir, só depois do parecer do CEP: colher
    # aceite antes da aprovação é colher aceite para um estudo que ainda não
    # existe no formato aprovado.
    if granted and not froid_validation.collection_allowed():
        raise HTTPException(
            status_code=409,
            detail="coleta bloqueada: parecer do CEP ainda não registrado "
                   "(FROID_RESEARCH_CAAE)",
        )
    resultado = TENANT_STORE.validation_set_consent(
        organization_id=context.organization_id,
        membership_id=context.membership_id,
        patient_id=patient_id,
        registered_by=context.user_id,
        granted=granted,
        consent_version=LEGAL_DOCUMENT_VERSION,
    )
    return resultado


def _observacoes_com_procedencia(observations) -> list:
    """Normaliza a procedência de cada observação antes de gravar.

    A fração de voz medida vem da tela, e a tela pode omiti-la: relatório
    antigo não a registrava, e cliente desatualizado não a envia. Omitida, ela
    fica NULL — e `froid_validation_pairs` exclui NULL de propósito, porque
    procedência desconhecida é a dúvida inteira, não um detalhe ausente.

    Valor fora de 0..1 é dado corrompido, não um extremo legítimo: vira NULL
    em vez de ser truncado, para não inventar uma procedência que ninguém
    mediu.
    """
    normalizadas = []
    for obs in list(observations or []):
        if not isinstance(obs, dict):
            continue
        copia = dict(obs)
        try:
            fracao = float(copia.get("voice_measured_ratio"))
        except (TypeError, ValueError):
            fracao = None
        copia["voice_measured_ratio"] = (
            fracao if fracao is not None and 0.0 <= fracao <= 1.0 else None
        )
        normalizadas.append(copia)
    return normalizadas


@app.post("/api/organizations/{organization_id}/validation/administrations")
async def record_validation_administration(organization_id: str, request: Request):
    """Escore do instrumento aplicado pelo profissional, e os padrões da janela."""
    context = _require_tenant_management_context(
        request, organization_id, "reports.write"
    )
    if not froid_validation.collection_allowed():
        raise HTTPException(
            status_code=409,
            detail="coleta bloqueada: parecer do CEP ainda não registrado "
                   "(FROID_RESEARCH_CAAE)",
        )
    body = await request.json()
    patient_id = str(body.get("patient_id") or "")
    if not patient_id:
        raise HTTPException(status_code=400, detail="patient_id é obrigatório")
    try:
        score = float(body.get("total_score"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="total_score inválido")
    try:
        return TENANT_STORE.validation_record_administration(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            patient_id=patient_id,
            instrument_code=str(body.get("instrument") or "PHQ-9"),
            total_score=score,
            administered_by=context.user_id,
            administered_at=str(body.get("administered_at") or "")
            or datetime.now(timezone.utc).isoformat(),
            session_id=body.get("session_id"),
            observations=_observacoes_com_procedencia(body.get("observations")),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/organizations/{organization_id}/validation/patients/{patient_id}")
async def read_validation_history(organization_id: str, patient_id: str, request: Request):
    context = _require_tenant_management_context(
        request, organization_id, "patients.read_assigned"
    )
    return {
        "consent": TENANT_STORE.validation_consent_state(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            patient_id=patient_id,
        ),
        "administrations": TENANT_STORE.validation_patient_history(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            patient_id=patient_id,
        ),
    }


@app.get("/api/organizations/{organization_id}/validation/progress")
async def read_validation_progress(organization_id: str, request: Request):
    """Progresso da coleta. Sem coeficiente, deliberadamente.

    Correlação parcial numa tela de uso diário vira número que a pessoa
    lembra e repete fora de contexto. Progresso não tem esse risco.
    """
    context = _require_tenant_management_context(
        request, organization_id, "reports.read_assigned"
    )
    coletados = {
        f"{item['pattern_key']}:{item['instrument']}": item["pairs"]
        for item in TENANT_STORE.validation_progress(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    }
    return {
        "target": froid_validation.TARGET_PAIRS,
        "pilot": froid_validation.PILOT_PAIRS,
        "floor": froid_validation.MIN_PAIRS,
        # Sem parecer do CEP a tela some, em vez de oferecer o que o backend
        # vai recusar.
        "collection_allowed": froid_validation.collection_allowed(),
        "ethics_approval": froid_validation.ethics_approval(),
        "hypotheses": [
            {
                "pattern_key": p.pattern_key,
                "instrument": p.instrument,
                "expected_direction": p.expected_direction,
                "pairs": coletados.get(f"{p.pattern_key}:{p.instrument}", 0),
            }
            for p in froid_validation.DECLARED_PAIRINGS
        ],
    }


@app.get("/api/organizations/{organization_id}/validation/report")
async def read_validation_report(organization_id: str, request: Request):
    """As três hipóteses avaliadas contra os pares coletados."""
    context = _require_tenant_management_context(
        request, organization_id, "reports.read_all"
    )
    saida = []
    for pairing in froid_validation.DECLARED_PAIRINGS:
        xs, ys = TENANT_STORE.validation_pairs(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            pattern_key=pairing.pattern_key,
            instrument_code=pairing.instrument,
        )
        resultado = froid_validation.evaluate(pairing, xs, ys)
        saida.append({
            "pattern_key": resultado.pattern_key,
            "instrument": resultado.instrument,
            "expected_direction": pairing.expected_direction,
            "n": resultado.n,
            "progress": resultado.progress,
            "is_final": resultado.is_final,
            "r": resultado.r,
            "interval": resultado.interval,
            "verdict": resultado.verdict,
            "detail": resultado.detail,
            "statement": froid_validation.evidence_statement(resultado),
        })
    return {"target": froid_validation.TARGET_PAIRS, "results": saida}


@app.get("/api/organizations/{organization_id}/nr1/criteria")
async def read_nr1_criteria(organization_id: str, request: Request):
    """Documento de critérios do GRO — the third mandatory PGR document."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    criteria = _nr1_criteria_for(context)
    return {
        "published": criteria.source != "froid-default",
        "version": criteria.version,
        "source": criteria.source,
        "document": criteria.as_document(),
    }


@app.post("/api/organizations/{organization_id}/nr1/criteria")
async def publish_nr1_criteria(organization_id: str, request: Request):
    """Publish an immutable version of the criteria.

    Accepts a full document, or a matrix shape to rescale the FROID default onto
    the gradations the organization already uses for its other risks.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    body = await request.json()
    document = body.get("document")
    if not isinstance(document, dict):
        severity_max = _local_int(body.get("severity_levels")) or 5
        probability_max = _local_int(body.get("probability_levels")) or 5
        try:
            document = nr1_compliance.criteria_for_scale(
                severity_max, probability_max
            ).as_document()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        try:
            nr1_compliance.GradationCriteria.from_document(document)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"critérios inválidos: {exc}")

    document.setdefault("classification_rules", {
        "basis": "NR-1 1.5.4.4.3",
        "note": (
            "Riscos classificados para determinar a necessidade de adoção ou "
            "manutenção de medidas e a elaboração do plano de ação."
        ),
    })
    document.setdefault("decision_rules", {
        "priority": (
            "Nível de risco, seguido do número de trabalhadores possivelmente "
            "atingidos (NR-1 1.5.5.2.1.1)."
        ),
        "measure_hierarchy": list(nr1_compliance.MEASURE_HIERARCHY),
        "effectiveness": (
            "Eficácia aferida por comparação da unidade contra a própria linha "
            "de base; medida sem eficácia demonstrada deve ser corrigida "
            "(NR-1 1.5.5.3.2.1)."
        ),
    })

    try:
        published = TENANT_STORE.nr1_publish_criteria(
            organization_id=organization_id,
            membership_id=context.membership_id,
            document=document,
            review_interval_months=_local_int(body.get("review_interval_months")) or 24,
            has_certified_sst_system=bool(body.get("has_certified_sst_system")),
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to publish NR-1 criteria")
        raise HTTPException(status_code=400, detail="não foi possível publicar os critérios")

    _record_tenant_success(
        context, "nr1.criteria.publish", "gro_risk_criteria",
        published["criteria_id"], {"version": published["version"]},
    )
    return published


@app.post("/api/organizations/{organization_id}/nr1/aep")
async def create_nr1_aep(organization_id: str, request: Request):
    """Open an Avaliação Ergonômica Preliminar for one evaluation unit."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    body = await request.json()
    unit_id = str(body.get("unit_id") or "").strip()
    if not unit_id:
        raise HTTPException(status_code=400, detail="unidade de avaliação obrigatória")
    try:
        created = TENANT_STORE.nr1_create_aep(
            organization_id=organization_id,
            membership_id=context.membership_id,
            unit_id=unit_id,
            reference_period=str(body.get("reference_period") or "").strip(),
            criteria_id=str(body.get("criteria_id") or "").strip() or None,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to open AEP")
        raise HTTPException(status_code=400, detail="não foi possível abrir a AEP")
    _record_tenant_success(
        context, "nr1.aep.create", "aep_assessment", created["aep_id"]
    )
    return created


@app.post("/api/organizations/{organization_id}/nr1/aep/{aep_id}/evidence")
async def add_nr1_aep_evidence(organization_id: str, aep_id: str, request: Request):
    """Attach one piece of evidence, naming the method it came from.

    A questionnaire never stands alone: the MTE is explicit that its results do
    not by themselves prove risk management, so every AEP records which methods
    grounded it.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    body = await request.json()
    method = str(body.get("method") or "").strip()
    allowed_methods = {
        "activity_observation", "worker_dialogue", "questionnaire",
        "workshop", "focus_group", "document_analysis", "cipa_manifestation",
    }
    if method not in allowed_methods:
        raise HTTPException(status_code=400, detail="método de evidência inválido")
    summary = str(body.get("summary") or "").strip()
    collected_on = body.get("collected_on")
    if not summary or not collected_on:
        raise HTTPException(status_code=400, detail="data e descrição são obrigatórias")
    try:
        evidence_id = TENANT_STORE.nr1_add_aep_evidence(
            organization_id=organization_id,
            membership_id=context.membership_id,
            aep_id=aep_id,
            method=method,
            collected_on=collected_on,
            summary=summary,
            collected_by=str(body.get("collected_by") or "").strip(),
            campaign_id=str(body.get("campaign_id") or "").strip() or None,
            evidence_reference=str(body.get("evidence_reference") or "").strip(),
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to record AEP evidence")
        raise HTTPException(status_code=400, detail="não foi possível registrar a evidência")
    _record_tenant_success(
        context, "nr1.aep.evidence", "aep_assessment", aep_id, {"method": method}
    )
    return {"evidence_id": evidence_id, "aep_id": aep_id, "method": method}


@app.get("/api/organizations/{organization_id}/nr1/aep")
async def list_nr1_aep(organization_id: str, request: Request):
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        items = TENANT_STORE.nr1_list_aep(
            organization_id=organization_id,
            membership_id=context.membership_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    _record_tenant_success(
        context, "nr1.aep.list", "aep_assessment", organization_id,
        {"result_count": len(items)},
    )
    return {"assessments": items}


@app.patch("/api/organizations/{organization_id}/nr1/aep/{aep_id}")
async def update_nr1_aep(organization_id: str, aep_id: str, request: Request):
    """Fill in the AEP while it is being conducted.

    The body can only reach the descriptive fields. Status and the conclusion
    date are not editable here: dating and signing the document is a separate,
    audited act.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    body = await request.json()
    fields = {
        name: body[name]
        for name in TENANT_STORE.NR1_AEP_EDITABLE_FIELDS
        if name in body
    }
    aet_required = body.get("aet_required")
    if aet_required is not None:
        aet_required = bool(aet_required)
    if not fields and aet_required is None:
        raise HTTPException(status_code=400, detail="nenhum campo editável informado")
    try:
        updated = TENANT_STORE.nr1_update_aep(
            organization_id=organization_id,
            membership_id=context.membership_id,
            aep_id=aep_id,
            fields=fields,
            aet_required=aet_required,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError as exc:
        if str(exc) == "no_editable_field":
            raise HTTPException(status_code=400, detail="nenhum campo editável informado")
        raise HTTPException(
            status_code=409,
            detail="AEP não encontrada ou já concluída — conclua uma nova revisão",
        )
    _record_tenant_success(
        context, "nr1.aep.update", "aep_assessment", aep_id,
        {"fields": sorted(fields)},
    )
    return updated


@app.post("/api/organizations/{organization_id}/nr1/aep/{aep_id}/conclude")
async def conclude_nr1_aep(organization_id: str, aep_id: str, request: Request):
    """Date and sign the AEP.

    Refused unless the real work is described, a responsible is named and at
    least one piece of evidence was recorded. An undated, unsigned or unfounded
    document is not evidence of diligence — it is the absence of it.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    try:
        concluded = TENANT_STORE.nr1_conclude_aep(
            organization_id=organization_id,
            membership_id=context.membership_id,
            aep_id=aep_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(
            status_code=409,
            detail=(
                "para concluir, a AEP precisa da descrição do trabalho real, "
                "de um responsável nomeado e de ao menos uma evidência"
            ),
        )
    _record_tenant_success(
        context, "nr1.aep.conclude", "aep_assessment", aep_id
    )
    return concluded


@app.get("/api/organizations/{organization_id}/nr1/aep/{aep_id}")
async def read_nr1_aep(organization_id: str, aep_id: str, request: Request):
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        aep = TENANT_STORE.nr1_get_aep(
            organization_id=organization_id,
            membership_id=context.membership_id,
            aep_id=aep_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    if aep is None:
        raise HTTPException(status_code=404, detail="AEP não encontrada")
    methods = {item["method"] for item in aep["evidence"]}
    aep["method_count"] = len(methods)
    # Surfaced rather than blocked: the norm does not forbid a single method,
    # but an AEP resting only on a questionnaire is the exact shape the FAQ
    # says does not prove risk management on its own.
    aep["single_method_warning"] = (
        methods == {"questionnaire"}
        or (len(methods) == 1 and aep["status"] == "concluded")
    )
    _record_tenant_success(context, "nr1.aep.read", "aep_assessment", aep_id)
    return aep


@app.post("/api/organizations/{organization_id}/nr1/effectiveness")
async def review_nr1_effectiveness(organization_id: str, request: Request):
    """Did the prevention measures work? Measured, not asserted.

    Compares a follow-up campaign against an earlier baseline for the same unit
    and dimension. Feeds the eficácia term that 1.5.4.4.5.3 puts inside the
    probability, and flags measures that 1.5.5.3.2.1 obliges correcting.

    A POST because it records the review: the verdict becomes the efficacy the
    next cycle grades against, so it is an act, not a lookup.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    body = await request.json()
    baseline_id = str(body.get("baseline_campaign_id") or "").strip()
    followup_id = str(body.get("followup_campaign_id") or "").strip()
    if not baseline_id or not followup_id:
        raise HTTPException(
            status_code=400,
            detail="baseline_campaign_id e followup_campaign_id são obrigatórios",
        )
    if baseline_id == followup_id:
        raise HTTPException(
            status_code=400, detail="a comparação exige duas campanhas distintas"
        )
    try:
        baseline_rows = TENANT_STORE.nr1_dimension_scores(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=baseline_id,
        )
        followup_rows = TENANT_STORE.nr1_dimension_scores(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=followup_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to compare NR-1 campaigns")
        raise HTTPException(status_code=503, detail="comparação indisponível")

    if not baseline_rows or not followup_rows:
        return {
            "baseline_campaign_id": baseline_id,
            "followup_campaign_id": followup_id,
            "comparable": False,
            "reviews": [],
            "notice": (
                "Comparação indisponível: as duas campanhas precisam estar "
                "encerradas e ter atingido o piso de coorte."
            ),
        }

    # Os mesmos criterios que graduam o inventario decidem em que escala a
    # exigencia da atividade e lida aqui. Sem passa-los, a comparacao usava a
    # escala padrao do FROID mesmo para quem publicou uma matriz propria.
    verdicts = nr1_effectiveness.compare_campaigns(
        (nr1_compliance.DimensionScore(**row) for row in baseline_rows),
        (nr1_compliance.DimensionScore(**row) for row in followup_rows),
        _nr1_criteria_for(context),
    )
    payload = [
        {
            "unit_id": verdict.unit_id,
            "dimension_id": verdict.dimension_id,
            "baseline_cohort": verdict.baseline_cohort,
            "followup_cohort": verdict.followup_cohort,
            "baseline_mean": verdict.baseline_mean,
            "followup_mean": verdict.followup_mean,
            "effect_size": verdict.effect_size,
            # A margem viaja junto com o efeito de propósito: sem ela, quem lê
            # não distingue um resultado de um ruído.
            "effect_margin": verdict.effect_margin,
            "significant": verdict.significant,
            "verdict": verdict.verdict,
            "measure_efficacy": verdict.measure_efficacy,
            "requires_correction": verdict.requires_correction,
            "rationale": verdict.rationale,
        }
        for verdict in verdicts
    ]

    if payload and "nr1.inventory.manage" in context.permissions:
        try:
            TENANT_STORE.nr1_store_effectiveness(
                organization_id=organization_id,
                membership_id=context.membership_id,
                baseline_campaign_id=baseline_id,
                followup_campaign_id=followup_id,
                verdicts=payload,
            )
        except Exception:
            LOGGER.exception("Unable to persist NR-1 effectiveness review")

    _record_tenant_success(
        context, "nr1.effectiveness.review", "assessment_campaign", followup_id,
        {"result_count": len(payload)},
    )
    return {
        "baseline_campaign_id": baseline_id,
        "followup_campaign_id": followup_id,
        "comparable": True,
        "notice": "",
        "requires_correction": sum(
            1 for item in payload if item["requires_correction"]
        ),
        "reviews": payload,
    }


@app.get("/api/organizations/{organization_id}/nr1/campaigns")
async def list_nr1_campaigns(organization_id: str, request: Request):
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        campaigns = TENANT_STORE.nr1_list_campaigns(
            organization_id=organization_id,
            membership_id=context.membership_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    _record_tenant_success(
        context, "nr1.campaign.list", "assessment_campaign", organization_id,
        {"result_count": len(campaigns)},
    )
    return {"campaigns": campaigns}


@app.post("/api/organizations/{organization_id}/nr1/campaigns")
async def create_nr1_campaign(organization_id: str, request: Request):
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    body = await request.json()
    instrument_id = str(body.get("instrument_id") or "").strip()
    title = str(body.get("title") or "").strip()
    opens_at = body.get("opens_at")
    closes_at = body.get("closes_at")
    if not instrument_id or not title or not opens_at or not closes_at:
        raise HTTPException(
            status_code=400,
            detail="instrumento, título e janela de coleta são obrigatórios",
        )
    try:
        created = TENANT_STORE.nr1_create_campaign(
            organization_id=organization_id,
            membership_id=context.membership_id,
            instrument_id=instrument_id,
            title=title,
            opens_at=opens_at,
            closes_at=closes_at,
            unit_id=str(body.get("unit_id") or "").strip() or None,
            reference_period=str(body.get("reference_period") or "").strip(),
            target_headcount=_local_int(body.get("target_headcount")),
            # A base legal entra na estrutura, nao no texto livre: o campo e
            # preenchido por campanha, por gente diferente, sob pressa.
            purpose_notice=lgpd_registry.compose_purpose_notice(
                str(body.get("purpose_notice") or "")
            ),
            support_channel_label=str(body.get("support_channel_label") or "").strip(),
            support_channel_detail=str(body.get("support_channel_detail") or "").strip(),
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to create NR-1 campaign")
        raise HTTPException(status_code=400, detail="não foi possível criar a campanha")
    _record_tenant_success(
        context, "nr1.campaign.create", "assessment_campaign",
        created["campaign_id"],
    )
    return created


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/open")
async def open_nr1_campaign(organization_id: str, campaign_id: str, request: Request):
    """Start collection.

    The database refuses to open a campaign without a support channel and a
    purpose notice, so this cannot be shipped by accident.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    try:
        opened = TENANT_STORE.nr1_open_campaign(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=409, detail="campanha não está em rascunho")
    except Exception as exc:
        LOGGER.exception("Unable to open NR-1 campaign")
        detail = str(exc)
        if "efetivo de trabalhadores" in detail:
            raise HTTPException(
                status_code=400,
                detail=(
                    "informe o efetivo de trabalhadores do período de "
                    "referência antes de abrir a coleta: é ele que define "
                    "quantas respostas tornam o resultado representativo"
                ),
            )
        if "canal de apoio" in detail or "aviso de finalidade" in detail:
            raise HTTPException(
                status_code=400,
                detail=(
                    "informe o aviso de finalidade e o canal de apoio ao "
                    "colaborador antes de abrir a coleta"
                ),
            )
        raise HTTPException(status_code=400, detail="não foi possível abrir a campanha")
    _record_tenant_success(
        context, "nr1.campaign.open", "assessment_campaign", campaign_id
    )
    return opened


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/close")
async def close_nr1_campaign(organization_id: str, campaign_id: str, request: Request):
    """End collection, which is what makes the aggregate readable.

    Results are withheld while a campaign is open on purpose: a cohort that is
    still growing can be differenced one respondent at a time, and no cohort
    floor protects against that.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    try:
        closed = TENANT_STORE.nr1_close_campaign(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=409, detail="campanha não está aberta")
    # O numero de elos rompidos entra na trilha. "Executou" nao e prova de
    # nada; "rompeu 152 elos" e conferivel contra a contagem de respostas, e
    # zero num universo de 152 respostas seria o sintoma de que a rotina parou
    # de funcionar sem ninguem notar.
    _record_tenant_success(
        context,
        "nr1.campaign.close",
        "assessment_campaign",
        campaign_id,
        metadata={"links_severed": closed.get("links_severed", 0)},
    )
    return closed


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/cancel")
async def cancel_nr1_campaign(organization_id: str, campaign_id: str, request: Request):
    """Tira da frente um rascunho vazio. Cancelar nao e excluir.

    Ate 09/09/2026 campanha criada por engano ficava para sempre. Nao havia
    rota que a removesse, e o proprio FROID Explica responde "nao se exclui" —
    doutrina correta, porque o inventario de riscos tem guarda de vinte anos e
    apagar a campanha que o originou apagaria a evidencia que defende a
    empresa. So que ela nao alcanca o caso que de fato acontece: o rascunho
    duplicado, sem convite nenhum, sem resposta nenhuma e sem inventario
    nenhum. Esse nao e evidencia de coisa alguma, e ficava competindo por
    atencao numa lista onde a campanha errada ja custou convites emitidos no
    lugar errado.

    O estado 'cancelled' e valido em assessment_campaigns desde a migration
    010, e nenhum caminho de codigo chegava nele: a saida estava desenhada no
    banco e nao tinha camada acima (padrao 2.1). A linha continua no banco,
    auditavel, com tudo o que registrou.

    Os dois portoes ficam no SQL, nao aqui, para que nao dependam desta rota
    ser a unica chamadora: so 'draft', e so com zero convites.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    try:
        cancelled = TENANT_STORE.nr1_cancel_campaign(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        # Uma recusa so, com os dois motivos, porque distinguir qual deles
        # barrou exigiria uma segunda consulta a mesma tabela e a acao a tomar
        # e a mesma nos dois casos.
        raise HTTPException(
            status_code=409,
            detail=(
                "só é possível cancelar campanha em rascunho e sem nenhum "
                "convite emitido: campanha aberta pode já ter respostas, "
                "campanha encerrada sustenta o inventário, e rascunho com "
                "convite tem links distribuídos que voltariam a valer se a "
                "coleta abrisse"
            ),
        )
    _record_tenant_success(
        context, "nr1.campaign.cancel", "assessment_campaign", campaign_id
    )
    return cancelled


def _nr1_subject_pseudonym(organization_id: str, payroll_number: str) -> str:
    """Salted pseudonym for one worker, scoped to the organization.

    Keyed HMAC rather than a plain digest: without the server key nobody can
    rebuild the table by hashing a payroll list they already hold.
    """
    if not FROID_DATAMART_PSEUDONYM_KEY:
        raise RuntimeError("FROID_DATAMART_PSEUDONYM_KEY is required")
    raw = f"nr1:{organization_id}:{str(payroll_number).strip().lower()}"
    return hmac.new(
        FROID_DATAMART_PSEUDONYM_KEY.encode("utf-8"),
        raw.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _nr1_token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/invitations")
async def create_nr1_invitations(
    organization_id: str, campaign_id: str, request: Request
):
    """Turn a payroll list into single-use anonymous invitation links.

    The response carries the raw tokens once, for distribution. They are not
    recoverable afterwards: only their digest is stored.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    body = await request.json()
    subjects = body.get("subjects")
    if not isinstance(subjects, list) or not subjects:
        raise HTTPException(status_code=400, detail="lista de colaboradores obrigatória")
    if len(subjects) > 5000:
        raise HTTPException(status_code=400, detail="limite de 5000 convites por chamada")

    prepared: list[dict] = []
    links: list[dict] = []
    try:
        for subject in subjects:
            payroll_number = str((subject or {}).get("payroll_number") or "").strip()
            if not payroll_number:
                raise HTTPException(status_code=400, detail="matrícula obrigatória")
            token = secrets.token_urlsafe(32)
            pseudonym = _nr1_subject_pseudonym(organization_id, payroll_number)
            prepared.append(
                {
                    "pseudonym": pseudonym,
                    "token_hash": _nr1_token_hash(token),
                    "unit_id": str((subject or {}).get("unit_id") or "").strip() or None,
                }
            )
            # Echoed back so the employer can dispatch the link, paired with the
            # payroll number it already holds. FROID never stores the pairing.
            links.append(
                {
                    "payroll_number": payroll_number,
                    "token": token,
                    "pseudonym": pseudonym,
                }
            )
    except RuntimeError:
        raise HTTPException(status_code=503, detail="chave de pseudonimização não configurada")

    # Leitura de Governança: convite para grupo por função só sai quando o
    # grupo pode ser lido. Grupo sem estabelecimento sairia do inventário sem
    # dizer onde está o risco; função atravessando endereços com menos de
    # leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS não protege quem responde.
    # Decisão do dono, 30/11/2026: o servidor recusa, e não só avisa — o
    # anonimato da liderança não pode depender de alguém lembrar de conferir.
    unidades_citadas = {item["unit_id"] for item in prepared if item["unit_id"]}
    if unidades_citadas:
        try:
            grupos = TENANT_STORE.nr1_function_groups(
                organization_id=organization_id, membership_id=context.membership_id,
            )
        except RuntimeError:
            raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
        for grupo in grupos:
            if grupo["unit_id"] not in unidades_citadas:
                continue
            situacao = leitura_governanca.situacao_do_grupo(
                grupo["name"], grupo["establishments"], grupo["people"],
            )
            if not situacao["convidavel"]:
                raise HTTPException(status_code=409, detail=situacao["motivo"])

    try:
        criados = TENANT_STORE.nr1_create_invitations(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
            subjects=prepared,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to create NR-1 invitations")
        raise HTTPException(status_code=400, detail="não foi possível registrar os convites")

    # Só devolve o link do convite que existe.
    #
    # Quem já tinha convite nesta campanha é ignorado pelo ON CONFLICT, e o
    # token recém-gerado para ele nunca chegou ao banco. Devolvê-lo junto dos
    # demais entregava ao RH uma planilha com links mortos indistinguíveis dos
    # vivos — e o trabalhador que recebesse um deles leria "convite
    # indisponível" sem que ninguém soubesse por quê.
    gravados = set(criados)
    emitidos = [
        {"payroll_number": link["payroll_number"], "token": link["token"]}
        for link in links
        if link["pseudonym"] in gravados
    ]
    ja_convidados = [
        link["payroll_number"] for link in links if link["pseudonym"] not in gravados
    ]

    _record_tenant_success(
        context, "nr1.invitation.create", "assessment_campaign", campaign_id,
        {"result_count": len(emitidos)},
    )
    return {
        "campaign_id": campaign_id,
        "created": len(emitidos),
        "links": emitidos,
        # A matrícula volta porque foi o empregador quem a enviou: ele precisa
        # saber quem já tinha convite para não ficar esperando resposta de quem
        # nunca recebeu link novo.
        "already_invited": ja_convidados,
    }


@app.post(
    "/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/invitations/reissue"
)
async def reissue_nr1_invitations(
    organization_id: str, campaign_id: str, request: Request
):
    """Emite um link novo para quem perdeu o dele, e só para quem não respondeu.

    Rota separada da emissão, e não uma opção dela, porque o efeito é
    destrutivo: o link anterior para de funcionar no instante em que o novo é
    gravado. Isso precisa ser um ato deliberado, com nome próprio na trilha de
    auditoria, e não uma caixa marcada por engano no meio do fluxo normal.

    Quem já respondeu não recebe link novo, e a recusa é do banco, não daqui.

    **O que esta rota revela, dito de propósito.** Quem opera o RH já tem o
    pareamento matrícula-link no CSV que baixou, e já podia descobrir quem
    respondeu abrindo cada link e vendo qual recusa. Esta rota não cria esse
    conhecimento — mas torna barato obtê-lo em lote, e isso é diferença real.
    As contenções são três: o lote é limitado, toda reemissão vira evento de
    auditoria com autor e contagem, e a resposta não diz POR QUE alguém não foi
    reemitido. "Sem convite pendente" cobre tanto quem já respondeu quanto quem
    nunca foi convidado — o servidor não afirma qual dos dois.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.campaigns.manage"
    )
    body = await request.json()
    matriculas = body.get("payroll_numbers")
    if not isinstance(matriculas, list) or not matriculas:
        raise HTTPException(status_code=400, detail="lista de matrículas obrigatória")
    if len(matriculas) > 50:
        raise HTTPException(
            status_code=400,
            detail=(
                "limite de 50 matrículas por reemissão: reemitir em massa é "
                "redistribuir a campanha inteira, e isso é campanha nova"
            ),
        )

    prepared: list[dict] = []
    links: list[dict] = []
    try:
        for entrada in matriculas:
            payroll_number = str(entrada or "").strip()
            if not payroll_number:
                raise HTTPException(status_code=400, detail="matrícula obrigatória")
            token = secrets.token_urlsafe(32)
            pseudonym = _nr1_subject_pseudonym(organization_id, payroll_number)
            prepared.append(
                {"pseudonym": pseudonym, "token_hash": _nr1_token_hash(token)}
            )
            links.append(
                {
                    "payroll_number": payroll_number,
                    "token": token,
                    "pseudonym": pseudonym,
                }
            )
    except RuntimeError:
        raise HTTPException(status_code=503, detail="chave de pseudonimização não configurada")

    try:
        reemitidos = TENANT_STORE.nr1_reissue_invitations(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
            subjects=prepared,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to reissue NR-1 invitations")
        raise HTTPException(status_code=400, detail="não foi possível reemitir os convites")

    trocados = set(reemitidos)
    emitidos = [
        {"payroll_number": link["payroll_number"], "token": link["token"]}
        for link in links
        if link["pseudonym"] in trocados
    ]
    sem_convite = [
        link["payroll_number"] for link in links if link["pseudonym"] not in trocados
    ]

    _record_tenant_success(
        context, "nr1.invitation.reissue", "assessment_campaign", campaign_id,
        {"result_count": len(emitidos)},
    )
    return {
        "campaign_id": campaign_id,
        "reissued": len(emitidos),
        "links": emitidos,
        "sem_convite_pendente": sem_convite,
    }


@app.post("/api/organizations/{organization_id}/nr1/explica")
async def nr1_explica_query(organization_id: str, request: Request):
    """Pergunta aberta sobre a NR-1, respondida a partir do acervo corporativo.

    Rota SEPARADA de `/api/froid-explica/query`, e a separacao e a fronteira do
    produto, nao arrumacao de codigo. Aquela rota exige aprovacao profissional
    e assinatura, e injeta resumo da carteira de pacientes quando a pergunta e
    comparativa. Reaproveita-la para o empregador levaria dado clinico para o
    lado errado da fronteira por um caminho que ninguem estaria olhando.

    Aqui a autorizacao e a mesma do painel agregado — quem pode ler o resultado
    da propria organizacao pode perguntar sobre a norma que o produziu — e o
    acervo consultado e uma collection propria, sem material clinico dentro.

    Quando nao ha acervo indexado ou o modelo nao responde, devolve
    `disponivel: false` em vez de erro: a tela tem conteudo curado proprio e
    continua respondendo sem esta rota. Uma tela de duvida que quebra na frente
    do cliente e pior do que uma tela que responde menos.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    body = await request.json()
    pergunta = str(body.get("pergunta") or body.get("query_text") or "").strip()
    if not pergunta:
        raise HTTPException(status_code=400, detail="pergunta obrigatória")
    if len(pergunta) > 800:
        raise HTTPException(
            status_code=400,
            detail="pergunta muito longa: resuma em uma ou duas frases",
        )

    trechos, prompt = nr1_explica.preparar(pergunta)
    if not trechos:
        # Acervo ausente nao e falha do usuario nem do servidor: e estado
        # conhecido, e a tela sabe o que fazer com ele.
        return {
            "disponivel": False,
            "motivo": "acervo_nao_indexado",
            "resposta": "",
            "citacoes": [],
        }

    texto, motor = await _generate_froid_explain_text(
        nr1_explica.INSTRUCAO, prompt, temperature=0.1, max_tokens=800, piso_de_tokens=4_000
    )
    if not texto:
        return {
            "disponivel": False,
            "motivo": "gerador_indisponivel",
            "resposta": "",
            "citacoes": nr1_explica.citacoes(trechos),
        }

    _record_tenant_success(
        context, "nr1.explica.query", "assessment_campaign", organization_id,
        {"result_count": len(trechos)},
    )
    return {
        "disponivel": True,
        "resposta": texto,
        "citacoes": nr1_explica.citacoes(trechos),
        "motor": motor,
    }


@app.get("/api/nr1/questionnaire")
async def read_nr1_questionnaire(request: Request):
    """Fetch the form for one invitation token. No login, no tenant header.

    Fails uniformly: an unknown token, a used one and a closed campaign all
    return the same 404, so the endpoint cannot be used to probe who was
    invited or who already answered.
    """
    token = str(request.query_params.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="token obrigatório")
    try:
        payload = TENANT_STORE.nr1_questionnaire_for_token(
            token_hash=_nr1_token_hash(token)
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to load NR-1 questionnaire")
        raise HTTPException(status_code=503, detail="questionário indisponível")
    if not payload:
        raise HTTPException(
            status_code=404, detail="convite indisponível ou fora da janela de coleta"
        )
    return payload


@app.post("/api/nr1/responses")
async def submit_nr1_response(request: Request):
    """Anonymous questionnaire submission. No login, no tenant header.

    Intentionally uniform in its failure mode: an expired token, a closed
    campaign and an already-used token all return the same 409, so the endpoint
    cannot be used to probe who was invited or who already answered.
    """
    body = await request.json()
    token = str(body.get("token") or "").strip()
    answers = body.get("answers")
    if not token or not isinstance(answers, dict) or not answers:
        raise HTTPException(status_code=400, detail="token e respostas são obrigatórios")
    normalized: dict[str, int] = {}
    for item_id, value in answers.items():
        try:
            normalized[str(item_id)] = int(value)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="resposta inválida")
    try:
        accepted = TENANT_STORE.nr1_submit_response(
            token_hash=_nr1_token_hash(token), answers=normalized
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=400, detail="respostas inválidas")
    except Exception:
        LOGGER.exception("Unable to record NR-1 response")
        raise HTTPException(status_code=503, detail="coleta indisponível")
    if not accepted:
        raise HTTPException(
            status_code=409, detail="convite indisponível ou fora da janela de coleta"
        )
    return {"status": "recorded"}


def _require_nr1_persistence() -> None:
    """Falha com uma frase util quando o modulo NR-1 nao esta ligado.

    O tenant_store levanta RuntimeError quando FROID_PERSISTENCE_MODE nao e
    'dual' ou quando falta o papel de runtime. Sem esta traducao, quem esta
    cadastrando a empresa recebe um 500 mudo no meio do formulario e nao tem
    como saber que o problema e de configuracao do servidor, e nao do que
    digitou.
    """
    if not TENANT_STORE.enabled or not TENANT_STORE.runtime_database_url:
        raise HTTPException(
            status_code=503,
            detail=(
                "modulo NR-1 indisponivel: requer FROID_PERSISTENCE_MODE=dual, "
                "FROID_DATABASE_URL e FROID_RUNTIME_DATABASE_URL configurados "
                "no servidor."
            ),
        )


@app.get("/api/organizations/{organization_id}/nr1/instruments")
async def list_nr1_instruments(organization_id: str, request: Request):
    """Os instrumentos publicados que uma campanha pode usar.

    A criacao de campanha sempre exigiu `instrument_id` e nenhuma rota o
    devolvia — na pratica, so era possivel criar campanha com o UUID em maos.
    A tela ficava impossivel de construir sem fixar o id no front, que e a
    quinta copia espelhada de um parametro que so o banco decide.

    Escopo de organizacao na URL apesar de o catalogo ser global: quem pergunta
    precisa ser membro de uma organizacao enterprise, e e o mesmo contexto que
    a tela ja tem em maos. Nao ha dado de terceiro aqui — o instrumento e o
    mesmo para todas as empresas.
    """
    _require_enterprise_context(request, organization_id, "nr1.unit.list")
    _require_nr1_persistence()
    try:
        instrumentos = TENANT_STORE.nr1_list_instruments()
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to list NR-1 instruments")
        raise HTTPException(status_code=503, detail="catálogo de instrumentos indisponível")
    return {"instruments": instrumentos}


@app.get("/api/organizations/{organization_id}/legal-acceptances")
async def list_organization_legal_acceptances(organization_id: str, request: Request):
    """O que ESTA pessoa aceitou, com versao, impressao digital e data.

    A materia-prima do comprovante de aceite, que e um documento diferente do
    contrato: o contrato prova o texto, o comprovante prova a contratacao
    daquele texto por aquela pessoa naquela data.

    Devolve as aceitacoes do proprio solicitante, nao as da organizacao
    inteira. Nao e limitacao: o comprovante e a prova de um ato, e o ato tem um
    autor. Listar as de terceiros exporia quem mais da empresa se cadastrou —
    dado que nenhuma tela precisa e que ninguem pediu.
    """
    user = _require_current_user(request)
    context = _require_tenant_management_context(
        request, organization_id, "organization.read"
    )
    email = _normalize_email(user.get("email") or "")
    assinatura = _legal_hmac(email)
    # O catalogo nao e parametrizado por jurisdicao: `public_legal_catalog()`
    # devolve os textos, e so `acceptance_required` varia por pais. Passar
    # jurisdicao aqui seria inventar uma assinatura que a funcao nao tem.
    catalogo = public_legal_catalog()
    if not assinatura:
        # Sem chave nao ha o que procurar, e dizer "nenhum aceite" seria mentir
        # por omissao: a diferenca entre "nunca aceitou" e "nao consigo
        # verificar" e a diferenca inteira num documento de prova.
        return {
            "ledger_configured": False,
            "acceptances": [],
            "organization_id": context.organization_id,
            "subject_email": email,
            "documents": catalogo.get("documents", {}),
            "supplier": catalogo.get("supplier", {}),
        }
    try:
        registros = TENANT_STORE.list_legal_acceptances(
            subject_reference_hash=assinatura
        )
    except Exception:
        LOGGER.exception("Unable to list legal acceptances")
        raise HTTPException(status_code=503, detail="registro de aceites indisponível")
    return {
        "ledger_configured": True,
        "acceptances": registros,
        "organization_id": context.organization_id,
        "subject_email": email,
        # O catalogo vigente viaja junto para que o comprovante possa imprimir
        # a INTEGRA do que foi aceito, e nao so a referencia. Cabe a tela
        # comparar o sha256 registrado com o do catalogo: divergiu, o texto
        # vigente nao e o texto aceito, e o comprovante precisa dizer isso em
        # vez de imprimir o texto de hoje sob a data de ontem.
        "documents": catalogo.get("documents", {}),
        "supplier": catalogo.get("supplier", {}),
    }


@app.post("/api/organizations/{organization_id}/nr1/pricing/acceptance")
async def nr1_pricing_acceptance(organization_id: str, request: Request):
    """Grava o valor mensal aceito, RECALCULADO no servidor.

    O numero nao vem da tela. Aceitar o total que o navegador enviou seria
    aceitar o total que o navegador escolheu — e o valor aceito e a metade
    comercial de uma prova: o contrato remete a Proposta Comercial quanto a
    preco, prazo e vigencia, e ate agora o sistema nao guardava nenhuma
    evidencia de QUAL proposta a empresa aceitou. Numa discussao sobre valor, o
    contrato dizia "veja a Proposta" e nao havia proposta registrada.

    Efetivo e numero de estabelecimentos tambem sao lidos do banco, das
    unidades que a propria empresa cadastrou nos passos anteriores. Aceitar o
    efetivo informado no corpo permitiria declarar 10 trabalhadores, aceitar o
    preco de 10 e operar com 300.

    Fica no mesmo livro append-only do aceite juridico, com versao e sha256 da
    TABELA COMERCIAL no lugar do documento — mesma forma, mesma prova.
    """
    user = _require_current_user(request)
    context = _require_enterprise_context(request, organization_id, "nr1.unit.list")
    # Confirmar preco e ato de contratacao, como assinar o contrato. O
    # compliance_manager conduz o programa e nao obriga a empresa.
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(
            status_code=403, detail="papel sem permissão para aceitar contratação"
        )
    _require_nr1_persistence()

    unidades = TENANT_STORE.nr1_list_units(
        organization_id=organization_id, membership_id=context.membership_id
    )
    estabelecimentos = [u for u in unidades if u["unit_type"] == "site"]
    trabalhadores = sum(int(u.get("headcount") or 0) for u in estabelecimentos)
    if not estabelecimentos or trabalhadores <= 0:
        raise HTTPException(
            status_code=409,
            detail=(
                "cadastre os estabelecimentos e o efetivo de cada um antes de "
                "confirmar o valor"
            ),
        )

    tabela, procedencia = _nr1_pricing_tabela_vigente()
    calculo = _nr1_pricing_com_rotulos(
        pricing_nr1.simular(trabalhadores, len(estabelecimentos), tabela)
    )

    body = await request.json()
    if not isinstance(body, dict) or body.get("accepted") is not True:
        raise HTTPException(status_code=400, detail="confirmação do valor é obrigatória")
    # A tela diz QUAL numero mostrou. Divergiu, ela esta desatualizada — e
    # gravar o aceite mesmo assim registraria concordancia com um valor que a
    # pessoa nao viu.
    visto = body.get("monthly_total_cents")
    if visto is not None:
        # `int("abc")` levantaria ValueError e viraria 500 — erro de servidor
        # para um dado que veio do cliente. 400 diz de quem e o problema.
        try:
            visto = int(visto)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="monthly_total_cents deve ser inteiro em centavos"
            )
    if visto is not None and visto != calculo["monthlyTotalCents"]:
        raise HTTPException(
            status_code=409,
            detail=(
                "o valor exibido não é o valor vigente para a estrutura "
                "cadastrada; recarregue a página antes de confirmar"
            ),
        )

    # Leitura de Governança: só com a marcação explícita da empresa, e só se a
    # estrutura cadastrada a sustenta. O adicional é RECALCULADO aqui, como o
    # resto: a tela informa a escolha, nunca o valor.
    if body.get("leitura_governanca") is True:
        resumo = _nr1_leitura_governanca_resumo(context, unidades, calculo)
        if not resumo["adicional"]:
            raise HTTPException(
                status_code=409,
                detail=(
                    "a estrutura cadastrada não sustenta a Leitura de Governança: "
                    + (resumo["motivo"] or "nenhuma função atravessa os estabelecimentos")
                ),
            )
        calculo = {**calculo, "leituraGovernanca": resumo["adicional"]}

    email = _normalize_email(user.get("email") or "")
    perfil = PROFESSIONAL_PROFILES.get(email)
    account_type = str((perfil or {}).get("account_type") or "nr1_company")
    _record_legal_documents(
        request=request,
        subject_reference=email,
        subject_kind=_legal_subject_kind(account_type),
        organization_id=context.organization_id,
        acceptances={
            "nr1_commercial_proposal": {
                "version": calculo["pricingTable"]["version"],
                "sha256": calculo["pricingTable"]["sha256"],
                "accepted_at": _utc_now_iso(),
            }
        },
        context="nr1_pricing_acceptance",
        commercial_snapshot={**calculo, "pricingTableSource": procedencia},
    )
    return {"status": "accepted", **calculo}


@app.post("/api/organizations/{organization_id}/legal-acceptances")
async def renew_organization_legal_acceptances(organization_id: str, request: Request):
    """Reaceite dos documentos vigentes por quem contrata pela organizacao.

    Existia so para o profissional, em `/api/professional/legal-acceptances`,
    com tela em Settings. A empresa contratante do NR-1 nao tinha caminho
    nenhum: quando o texto mudava e LEGAL_DOCUMENT_VERSION subia, o aceite dela
    passava a provar um texto superado, o comprovante denunciava a divergencia
    — corretamente — e nao havia botao para aceitar o novo.

    Apareceu em 11/09/2026, ao substituir o contrato do NR-1. Comprovante que
    aponta o problema e nao oferece saida transforma a prova do aceite num
    defeito sem conserto pela tela, e o unico caminho seria refazer o cadastro.
    """
    user = _require_current_user(request)
    context = _require_tenant_management_context(
        request, organization_id, "organization.read"
    )
    # Aceitar contrato e ato de contratacao. O compliance_manager conduz o
    # programa e nao assina pela empresa: dar-lhe esse poder produziria aceite
    # valido na aparencia e questionavel na origem, que e pior do que nenhum.
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(
            status_code=403, detail="papel sem permissão para aceitar contratação"
        )
    email = _normalize_email(user.get("email") or "")
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=409, detail="cadastro ausente")
    return _record_legal_renewal(
        request=request,
        body=await request.json(),
        email=email,
        profile=profile,
        organization_id=context.organization_id,
    )


@app.get("/api/organizations/{organization_id}/nr1/units")
async def list_nr1_units(organization_id: str, request: Request):
    """Estrutura da empresa: estabelecimentos e os setores de cada um.

    Precede tudo no modulo NR-1. Sem estabelecimento nao ha unidade de
    resultado, e sem setor nao ha recorte publicavel — a campanha nem chega a
    ser desenhavel.
    """
    context = _require_enterprise_context(request, organization_id, "nr1.unit.list")
    _require_nr1_persistence()
    unidades = TENANT_STORE.nr1_list_units(
        organization_id=organization_id,
        membership_id=context.membership_id,
        include_archived=str(request.query_params.get("include_archived") or "")
        .strip()
        .lower()
        in {"1", "true", "yes"},
    )
    estabelecimentos = [u for u in unidades if u["unit_type"] == "site"]
    return {
        "units": unidades,
        "site_count": len(estabelecimentos),
        "sector_count": len([u for u in unidades if u["unit_type"] == "sector"]),
        # O piso de anonimato e propriedade da UNIDADE, nao da empresa: uma
        # matriz grande nao salva a filial pequena. Devolver o efetivo por
        # estabelecimento deixa a tela avisar antes de a campanha ser montada.
        "headcount_by_site": {
            site["unit_id"]: site["headcount"] for site in estabelecimentos
        },
    }


@app.post("/api/organizations/{organization_id}/nr1/units", status_code=201)
async def create_nr1_unit(organization_id: str, request: Request):
    context = _require_enterprise_context(request, organization_id, "nr1.unit.manage")
    _require_nr1_persistence()
    body = await request.json()
    try:
        criada = TENANT_STORE.nr1_create_unit(
            organization_id=organization_id,
            membership_id=context.membership_id,
            name=str(body.get("name") or ""),
            unit_type=str(body.get("unit_type") or "sector"),
            parent_unit_id=(str(body.get("parent_unit_id")).strip() or None)
            if body.get("parent_unit_id")
            else None,
            external_code=str(body.get("external_code") or ""),
            headcount=_local_int(body.get("headcount")),
        )
    except ValueError as exc:
        # Regra de estrutura violada e erro do cliente, nao falha do servidor:
        # setor sem estabelecimento, pai de outra organizacao, nome vazio.
        raise HTTPException(status_code=400, detail=str(exc))
    return criada


@app.patch("/api/organizations/{organization_id}/nr1/units/{unit_id}")
async def update_nr1_unit(organization_id: str, unit_id: str, request: Request):
    """Renomeia, recontabiliza ou arquiva. Nao existe exclusao.

    O inventario de riscos aponta para a unidade e precisa sobreviver vinte anos
    (1.5.7.3.3.1). Apagar a linha deixaria o registro antigo sem referencia.
    """
    context = _require_enterprise_context(request, organization_id, "nr1.unit.manage")
    _require_nr1_persistence()
    body = await request.json()
    campos = {
        chave: body[chave]
        for chave in ("name", "external_code", "headcount", "status")
        if chave in body
    }
    if not campos:
        raise HTTPException(status_code=400, detail="nada a atualizar")
    if "headcount" in campos:
        campos["headcount"] = _local_int(campos["headcount"])
    try:
        return TENANT_STORE.nr1_update_unit(
            organization_id=organization_id,
            membership_id=context.membership_id,
            unit_id=unit_id,
            **campos,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _nr1_leitura_governanca_resumo(
    context: AccessContext, unidades: list[dict], calculo: Optional[dict],
) -> dict:
    """Quem pode contratar a Leitura de Governança, e por quanto, AGORA.

    Tudo é derivado da estrutura que a empresa cadastrou e das fontes únicas
    (leitura_governanca, pricing_nr1). `adicional` só existe quando a empresa
    alcança o mínimo de estabelecimentos E tem ao menos uma função que
    atravessa endereços e é lida separadamente.
    """
    estabelecimentos = [u for u in unidades if u["unit_type"] == "site"]
    grupos = TENANT_STORE.nr1_function_groups(
        organization_id=context.organization_id, membership_id=context.membership_id,
    )
    funcoes = [
        {
            **grupo,
            **leitura_governanca.situacao_do_grupo(
                grupo["name"], grupo["establishments"], grupo["people"],
            ),
        }
        for grupo in grupos
    ]
    disponivel = leitura_governanca.pode_oferecer(len(estabelecimentos))
    elegiveis = [f for f in funcoes if f["atravessa"] and f["lida_separadamente"]]
    motivo = ""
    if not disponivel:
        motivo = (
            f"disponível a partir de {leitura_governanca.ESTABELECIMENTOS_MINIMOS} "
            "estabelecimentos"
        )
    elif not elegiveis:
        motivo = (
            "nenhuma função atravessa os estabelecimentos com ao menos "
            f"{leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS} pessoas"
        )
    adicional = None
    if disponivel and elegiveis and calculo:
        # O percentual sobe com o número de grupos (pricing_nr1, escalonamento
        # de 01/12/2026); a implantação é cobrada na entrega do 1º relatório.
        grupos_lidos = len(elegiveis)
        centavos = pricing_nr1.adicional_leitura_governanca(
            calculo["monthlyTotalCents"], grupos_lidos
        )
        total = calculo["monthlyTotalCents"] + centavos
        implantacao = pricing_nr1.implantacao_leitura_governanca(total)
        adicional = {
            "percentual": pricing_nr1.percentual_leitura_governanca(grupos_lidos),
            "grupos": grupos_lidos,
            "monthlyAddonCents": centavos,
            "monthlyAddonLabel": pricing_nr1.formatar_brl(centavos),
            "monthlyTotalWithAddonCents": total,
            "monthlyTotalWithAddonLabel": pricing_nr1.formatar_brl(total),
            "setupCents": implantacao,
            "setupLabel": pricing_nr1.formatar_brl(implantacao),
            "functions": [f["unit_id"] for f in elegiveis],
        }
    return {
        "nome": leitura_governanca.NOME,
        "estabelecimentos_minimos": leitura_governanca.ESTABELECIMENTOS_MINIMOS,
        "pessoas_na_funcao_minimas": leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS,
        "estabelecimentos": len(estabelecimentos),
        "disponivel": disponivel,
        "funcoes": funcoes,
        "adicional": adicional,
        "motivo": motivo,
    }


@app.get("/api/organizations/{organization_id}/nr1/leitura-governanca")
async def nr1_leitura_governanca(organization_id: str, request: Request):
    """Funções de liderança, onde cada uma existe e o adicional, se couber.

    A etapa "Funções de liderança" do cadastro e a etapa "Valor" leem daqui;
    os limites e o valor não são escritos na tela.
    """
    context = _require_enterprise_context(request, organization_id, "nr1.unit.list")
    _require_nr1_persistence()
    unidades = TENANT_STORE.nr1_list_units(
        organization_id=organization_id, membership_id=context.membership_id
    )
    estabelecimentos = [u for u in unidades if u["unit_type"] == "site"]
    trabalhadores = sum(int(u.get("headcount") or 0) for u in estabelecimentos)
    calculo = None
    if estabelecimentos and trabalhadores > 0:
        tabela, _procedencia = _nr1_pricing_tabela_vigente()
        calculo = pricing_nr1.simular(trabalhadores, len(estabelecimentos), tabela)
    return _nr1_leitura_governanca_resumo(context, unidades, calculo)


@app.put("/api/organizations/{organization_id}/nr1/units/{unit_id}/coverage")
async def nr1_set_unit_coverage(organization_id: str, unit_id: str, request: Request):
    """Grava em quais estabelecimentos a função existe, e com quantas pessoas.

    Substitui a lista inteira. O efetivo da função passa a ser a soma.
    """
    context = _require_enterprise_context(request, organization_id, "nr1.unit.manage")
    _require_nr1_persistence()
    body = await request.json()
    entradas = body.get("coverage") if isinstance(body, dict) else None
    if not isinstance(entradas, list):
        raise HTTPException(status_code=400, detail="coverage deve ser uma lista")
    if len(entradas) > 5000:
        raise HTTPException(status_code=400, detail="limite de 5000 estabelecimentos por função")
    try:
        grupo = TENANT_STORE.nr1_set_function_coverage(
            organization_id=organization_id,
            membership_id=context.membership_id,
            unit_id=unit_id,
            entries=entradas,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _record_tenant_success(
        context, "nr1.unit.coverage", "organization_unit", unit_id,
        {"result_count": grupo["establishments"]},
    )
    return {
        **grupo,
        **leitura_governanca.situacao_do_grupo(
            grupo["name"], grupo["establishments"], grupo["people"],
        ),
    }


def _nr1_declared_findings(
    context: AccessContext,
    campaign_id: str,
    criteria,
    progress: dict,
    total: int,
) -> list[dict]:
    """Recortes que os portões reprovaram, prontos para o painel e o inventário.

    Suprimir é ocultar; declarar insuficiente é documentar. A diferença não é
    de redação: painel vazio é lido pelo cliente como "não há risco aqui", que é
    exatamente a conclusão que a ausência de dado não autoriza — e o contrato
    revisado em 25/08/2026 passou a proibi-la expressamente.

    Devolve lista vazia enquanto a coleta está aberta: ali nada foi reprovado
    ainda, e declarar insuficiência de uma campanha em andamento seria afirmar
    sobre um resultado que ainda não existe.
    """
    if progress.get("status") != "closed":
        return []
    try:
        rows = TENANT_STORE.nr1_unclassifiable_cohorts(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except Exception:
        # Falhar aqui não pode derrubar o painel de quem TEM resultado: a
        # declaração é acréscimo, e o agregado é o serviço.
        LOGGER.exception("Unable to read unclassifiable NR-1 cohorts")
        return []
    achados = nr1_compliance.unclassifiable_findings(rows, criteria)
    return [
        {
            "unit_id": achado.unit_id,
            "dimension_id": achado.dimension_id,
            "nr1_factor": achado.nr1_factor,
            "risk_level": achado.risk_level,
            "gate": achado.gate,
            # A amostra exigida sai do efetivo que a própria contratante
            # declarou. O que NÃO sai daqui é quantas respostas o recorte
            # reunido tem: esse número está abaixo do piso por definição.
            "required_responses": achado.required_responses,
            "declared_headcount": achado.declared_headcount,
            "escalation": achado.escalation,
        }
        for achado in achados
    ]


def _nr1_campaign_header(context: AccessContext, campaign_id: str) -> dict:
    """Título, período e janela da campanha, para o cabeçalho do documento.

    Vem da lista de campanhas porque o progresso só conta adesão. Falha aqui
    devolve dicionário vazio em vez de derrubar a leitura do inventário: o
    documento vale sem o cabeçalho completo, e não vale sem as linhas.
    """
    try:
        campanhas = TENANT_STORE.nr1_list_campaigns(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
    except Exception:
        LOGGER.exception("Unable to read campaign header for inventory")
        return {}
    for campanha in campanhas:
        if str(campanha.get("campaign_id")) == str(campaign_id):
            return {
                "title": campanha.get("title"),
                "reference_period": campanha.get("reference_period"),
                "opens_at": campanha.get("opens_at"),
                "closes_at": campanha.get("closes_at"),
                "unit_name": campanha.get("unit_name"),
            }
    return {}


def _nr1_campaign_level_declaration(progress: dict) -> list[dict]:
    """A insuficiência do conjunto, quando não há quebra por recorte a mostrar.

    Abaixo do piso da campanha o SQL não devolve verdito por unidade — numa
    campanha minúscula, dizer quais unidades apareceram revelaria quais tiveram
    ao menos uma resposta. A declaração existe mesmo assim, porque o que não
    pode acontecer é a tela não dizer nada.
    """
    if progress.get("status") != "closed":
        return []
    return [
        {
            "unit_id": None,
            "dimension_id": None,
            "nr1_factor": None,
            "risk_level": nr1_compliance.UNCLASSIFIABLE_LEVEL,
            "gate": "campanha_abaixo_do_piso",
            "required_responses": None,
            "declared_headcount": None,
            "escalation": nr1_compliance.escalation_note("campanha_abaixo_do_piso"),
        }
    ]


@app.get("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/panel")
async def read_nr1_panel(organization_id: str, campaign_id: str, request: Request):
    """Aggregated psychosocial panel, or an explicit suppression notice."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        progress = TENANT_STORE.nr1_campaign_progress(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
        rows = TENANT_STORE.nr1_dimension_scores(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=404, detail="campanha não encontrada")
    except Exception:
        LOGGER.exception("Unable to aggregate NR-1 campaign")
        raise HTTPException(status_code=503, detail="painel NR-1 indisponível")

    # O piso que o banco aplica conta respostas substantivas, não convites
    # respondidos. Explicar a supressão pelo número errado manda o gestor
    # perseguir uma meta que já foi atingida.
    total = int(
        progress.get("substantive_responses", progress.get("responses") or 0) or 0
    )
    verdict = _nr1_representativeness(progress)
    criteria = _nr1_criteria_for(context)
    # Os recortes que os portões reprovaram. Vêm ANTES da bifurcação porque
    # existem nos dois casos: quando nada passou e quando parte passou. Um
    # painel que mostra três setores e cala sobre o quarto afirma, pelo
    # silêncio, que o quarto está bem.
    declarados = _nr1_declared_findings(
        context, campaign_id, criteria, progress, total
    )
    if not rows:
        # Distinguish the reasons, otherwise an open campaign that already
        # cleared the floor would report an empty notice and look broken.
        if progress.get("status") != "closed":
            notice = (
                "A coleta ainda está aberta. Nenhum resultado é liberado "
                "enquanto a coorte continua crescendo, porque quem observasse o "
                "painel a cada nova resposta poderia deduzir a resposta "
                "individual por diferença. Encerre a campanha para ver a "
                "gradação."
            )
        else:
            # Ordem deliberada: o piso de anonimato vem primeiro porque não se
            # negocia — enquanto ele não cair, discutir tamanho de amostra é
            # conversa sobre o portão errado.
            notice = (
                nr1_compliance.suppression_notice(total)
                or nr1_compliance.representativeness_notice(verdict)
                or "Nenhum recorte atingiu o piso mínimo de coorte."
            )
        _record_tenant_success(
            context, "nr1.panel.suppressed", "assessment_campaign", campaign_id,
            {"status": progress.get("status")},
        )
        return {
            "campaign_id": campaign_id,
            "reportable": False,
            "risks": [],
            # Nada classificado não é o mesmo que nada a dizer. Quando nem a
            # campanha atinge o piso, froid_nr1_unclassifiable_cohorts não
            # devolve quebra por unidade — de propósito, porque numa campanha
            # minúscula isso revelaria quais unidades tiveram ao menos uma
            # resposta — e a insuficiência declarada é a do conjunto.
            "declared": declarados or _nr1_campaign_level_declaration(progress),
            "progress": progress,
            "representativeness": _nr1_representativeness_payload(verdict),
            "notice": notice,
        }

    graded = nr1_compliance.grade_all(
        (nr1_compliance.DimensionScore(**row) for row in rows), criteria
    )
    _record_tenant_success(
        context, "nr1.panel.read", "assessment_campaign", campaign_id,
        {"result_count": len(graded)},
    )
    return {
        "campaign_id": campaign_id,
        "reportable": True,
        "notice": "",
        "progress": progress,
        "representativeness": _nr1_representativeness_payload(verdict),
        # Campanha que publica parte dos recortes precisa dizer o que aconteceu
        # com o resto. Sem isto o painel mostra os setores que foram bem e cala
        # sobre os que não formaram coorte — e um setor ausente da tela é lido
        # como setor sem problema.
        "declared": declarados,
        "risks": [
            {
                "dimension_id": risk.dimension_id,
                "nr1_factor": risk.nr1_factor,
                "unit_id": risk.unit_id,
                "cohort_size": risk.cohort_size,
                # Uma casa decimal numa escala de 1 a 5. As três que vinham do
                # SQL eram precisão falsa e ampliavam a superfície de
                # diferenciação entre ciclos sem informar nada a mais.
                "mean_score": round(risk.mean_score, 1),
                # A proporção sai em FAIXA, e a exata não sai.
                #
                # O tamanho da coorte é publicado exato — e tem de ser, porque é
                # o que sustenta a leitura do resultado. Publicando junto a
                # proporção com três casas, uma multiplicação devolvia a
                # contagem de pessoas na faixa crítica. Numa coorte de 15, 0,067
                # é exatamente uma pessoa.
                "critical_ratio_band": nr1_compliance.critical_ratio_band(
                    risk.critical_ratio
                ),
                "exposure_level": risk.exposure_level,
                "severity": risk.severity,
                "probability": risk.probability,
                "risk_level": risk.risk_level,
                "consequence": risk.consequence,
                "measure_efficacy": risk.measure_efficacy,
                "exposed_workers": risk.exposed_workers,
                "rationale": risk.rationale,
            }
            for risk in graded
        ],
    }


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/inventory")
async def generate_nr1_inventory(
    organization_id: str, campaign_id: str, request: Request
):
    """Grade the campaign and persist the risk inventory that feeds the PGR."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.inventory.manage"
    )
    try:
        progress = TENANT_STORE.nr1_campaign_progress(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
        rows = TENANT_STORE.nr1_dimension_scores(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=404, detail="campanha não encontrada")

    total = int(
        progress.get("substantive_responses", progress.get("responses") or 0) or 0
    )
    # Coleta aberta continua sendo 409, e por outro motivo: não é insuficiência
    # de evidência, é resultado que ainda não existe. Gerar inventário de
    # campanha em andamento congelaria uma foto que a próxima resposta muda.
    if progress.get("status") != "closed":
        raise HTTPException(
            status_code=409,
            detail="encerre a coleta antes de gerar o inventário",
        )

    criteria = _nr1_criteria_for(context)
    # Campanha encerrada SEMPRE gera documento, mesmo sem nada classificado.
    #
    # Até 25/08/2026 esta função devolvia 409 quando nenhum recorte passava nos
    # portões: a empresa pagava o ciclo e não recebia documento nenhum, e ficava
    # sem nada para mostrar a uma fiscalização que continua cobrando dela. Pior,
    # a ausência de documento era lida como ausência de risco.
    #
    # 1.5.7.3.1 manda consolidar no inventário os dados da identificação de
    # perigos e das avaliações — não apenas os riscos que couberam numa
    # classificação. E 1.5.4.2.1.3 é explícito ao mandar registrar no inventário
    # o risco cuja medida não pôde ser adotada de imediato.
    declarados = _nr1_declared_findings(
        context, campaign_id, criteria, progress, total
    )
    if not rows and not declarados:
        declarados = _nr1_campaign_level_declaration(progress)
        # A declaração de campanha não tem dimensão nem unidade, e o inventário
        # exige as duas. Ela vive na resposta e no aviso, não como linha.
        declarados_para_gravar: list[dict] = []
    else:
        declarados_para_gravar = [
            {
                "unit_id": achado["unit_id"],
                "dimension_id": achado["dimension_id"],
                "nr1_factor": achado["nr1_factor"],
                "cohort_size": None,
                "mean_score": None,
                "severity": None,
                "probability": None,
                "risk_level": nr1_compliance.UNCLASSIFIABLE_LEVEL,
                "risk_classification": nr1_compliance.UNCLASSIFIABLE_LEVEL,
                "rationale": achado["escalation"],
                "suppression_gate": achado["gate"],
                "escalation_note": achado["escalation"],
                "exposed_workers": achado["declared_headcount"] or 0,
            }
            for achado in declarados
        ]

    graded = nr1_compliance.grade_all(
        (nr1_compliance.DimensionScore(**row) for row in rows), criteria
    )
    stored = TENANT_STORE.nr1_store_inventory(
        organization_id=organization_id,
        membership_id=context.membership_id,
        campaign_id=campaign_id,
        graded_rows=[
            {
                "unit_id": risk.unit_id,
                "dimension_id": risk.dimension_id,
                "nr1_factor": risk.nr1_factor,
                "cohort_size": risk.cohort_size,
                "mean_score": risk.mean_score,
                "severity": risk.severity,
                "probability": risk.probability,
                "risk_level": risk.risk_level,
                "rationale": risk.rationale,
                # 1.5.7.3.2 "d", "e", "f" and "g"
                "selected_consequence": risk.consequence,
                "possible_harms": list(risk.consequences_considered),
                "exposed_workers": risk.exposed_workers,
                "measure_efficacy": risk.measure_efficacy,
                "exposure_level": risk.exposure_level,
                "risk_classification": risk.risk_level,
            }
            for risk in graded
        ]
        # As linhas declaradas entram no MESMO documento, e não num anexo.
        # Separá-las produziria um inventário que parece completo e uma folha à
        # parte que ninguém abre — que é exatamente como se perde a informação
        # de que um setor não foi avaliado.
        + declarados_para_gravar,
        review_interval_months=_nr1_review_interval_months(context),
    )

    # Os dois documentos obrigatórios do PGR (1.5.7.1) nascem juntos. Gerar o
    # inventário e deixar o plano para depois é o estado em que a empresa fica
    # com metade do exigido — que foi exatamente o estado do produto até aqui,
    # porque o rascunho voltava na resposta e não era gravado em lugar nenhum.
    seed = nr1_compliance.action_plan_seed(graded)
    try:
        plan_rows = TENANT_STORE.nr1_generate_action_plan(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
            seed_rows=seed,
        )
    except Exception:
        # O inventário já foi gravado e vale por si. Falhar a resposta inteira
        # aqui faria a empresa perder o documento que deu certo por causa do que
        # ainda pode ser refeito pelo endpoint de plano.
        LOGGER.exception("Inventory stored but action plan seeding failed")
        plan_rows = 0

    _record_tenant_success(
        context, "nr1.inventory.generate", "assessment_campaign", campaign_id,
        {"result_count": stored, "action_plan_rows": plan_rows},
    )
    return {
        "campaign_id": campaign_id,
        "inventory_rows": stored,
        # Quantas linhas do inventário são declaração de insuficiência, e não
        # classificação. Separadas na RESPOSTA — nunca no documento — para que a
        # tela possa dizer "12 riscos classificados, 3 recortes sem coorte" em
        # vez de anunciar 15 riscos avaliados, que seria falso.
        "declared_rows": len(declarados_para_gravar),
        "declared": declarados,
        "action_plan_rows": plan_rows,
        "action_plan_seed": seed,
    }


@app.get("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/inventory")
async def list_nr1_inventory(
    organization_id: str, campaign_id: str, request: Request,
    establishment_id: Optional[str] = None,
):
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    # O inventário de UM estabelecimento (1.5.3.1.1.1): os setores dele e os
    # grupos por função que o cobrem. Identificador malformado é erro de quem
    # chamou, e não "campanha não encontrada".
    if establishment_id is not None:
        try:
            establishment_id = str(uuid.UUID(establishment_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="estabelecimento inválido")
    try:
        inventory = TENANT_STORE.nr1_list_inventory(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
            establishment_id=establishment_id,
        )
        progress = TENANT_STORE.nr1_campaign_progress(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError:
        raise HTTPException(status_code=404, detail="campanha não encontrada")

    # A declaração da campanha inteira não é linha do inventário, e não pode
    # ser: `dimension_id` é NOT NULL, e insuficiência do conjunto não tem
    # dimensão. Mas ela precisa chegar a quem lê o documento — senão a campanha
    # que não fechou produz uma folha em branco, que é exatamente a leitura
    # ("não há risco aqui") que este módulo inteiro existe para impedir.
    #
    # Vai ao lado das linhas, e não no lugar delas: quando há classificação, as
    # duas coisas convivem.
    declaracao_da_campanha = (
        _nr1_campaign_level_declaration(progress) if not inventory else []
    )

    criteria = _nr1_criteria_for(context)
    _record_tenant_success(
        context, "nr1.inventory.read", "assessment_campaign", campaign_id,
        {"result_count": len(inventory)},
    )
    return {
        "campaign_id": campaign_id,
        "inventory": inventory,
        "declared_campaign": declaracao_da_campanha,
        # O cabeçalho que um documento de conformidade precisa ter para ser
        # lido fora da tela: quem, quando, sobre quantos, e sob qual régua.
        "campaign": {
            "status": progress.get("status"),
            "target_headcount": progress.get("target_headcount"),
            "responses": progress.get("responses"),
            "substantive_responses": progress.get("substantive_responses"),
            "invited": progress.get("invited"),
            # Título, período e janela vivem na campanha, não no progresso —
            # que só conta adesão. Sem eles o documento sai sem saber a que
            # período de referência se refere, que é a primeira coisa que um
            # auditor procura.
            **_nr1_campaign_header(context, campaign_id),
        },
        "criteria": {
            "version": criteria.version,
            "source": criteria.source,
            "published": criteria.source != "froid-default",
        },
    }


# ---------------------------------------------------------------------------
# Plano de ação — o segundo documento obrigatório do PGR (1.5.7.1 "b").
#
# Até aqui o FROID entregava um dos dois. action_plan_seed() devolvia um
# rascunho no corpo da resposta de geração do inventário e ele evaporava: não
# havia rota que escrevesse psychosocial_action_plan, embora a tabela, as
# políticas de RLS, os grants ao froid_runtime e a permissão
# nr1.action_plan.manage existissem desde a migration 010.
# ---------------------------------------------------------------------------

_ACTION_PLAN_STATUSES = frozenset({"planned", "in_progress", "done", "cancelled"})

# As CHECK da migration 026 foram escritas para o gestor ler, mas o psycopg
# entrega a mensagem do Postgres embrulhada em ruído. O mapa traduz o nome da
# restrição violada na frase que explica QUAL exigência da norma foi tocada —
# porque "violates check constraint" não ensina ninguém a preencher o documento.
_ACTION_PLAN_CONSTRAINT_MESSAGES = {
    "psychosocial_action_plan_done_needs_implementation": (
        "medida não pode ser concluída sem a data em que foi implementada "
        "(NR-1 1.5.5.3.1)"
    ),
    "psychosocial_action_plan_done_needs_schedule": (
        "medida não pode ser concluída sem responsável e sem prazo "
        "(NR-1 1.5.5.2.2)"
    ),
    "psychosocial_action_plan_done_needs_monitoring": (
        "medida não pode ser concluída sem forma de acompanhamento e de "
        "aferição de resultados (NR-1 1.5.5.2.2)"
    ),
    "psychosocial_action_plan_measure_not_blank": (
        "descreva a medida antes de tirá-la do rascunho"
    ),
    "psychosocial_action_plan_cancel_needs_reason": (
        "cancelar uma medida planejada para um risco identificado exige "
        "justificativa escrita; sem ela o cancelamento é indistinguível de "
        "esquecimento"
    ),
    "psychosocial_action_plan_efficacy_after_implementation": (
        "não se julga a eficácia de medida que ainda não foi implementada — a "
        "eficácia entra no cálculo da probabilidade do risco (NR-1 1.5.4.4.5.3)"
    ),
    "psychosocial_action_plan_review_pairs_with_verdict": (
        "o veredito de eficácia e a data da revisão andam juntos"
    ),
    "psychosocial_action_plan_plan_action_check": (
        "a medida é introduzida, aprimorada ou mantida (NR-1 1.5.5.2.1)"
    ),
}


def _nr1_constraint_message(exc: Exception) -> str:
    texto = str(exc)
    for nome, mensagem in _ACTION_PLAN_CONSTRAINT_MESSAGES.items():
        if nome in texto:
            return mensagem
    if "nao pode ser apagada" in texto:
        return (
            "a data de implementação registrada não pode ser apagada "
            "(NR-1 1.5.5.3.1)"
        )
    if "nao muda de risco" in texto:
        return "uma medida não muda de risco; cancele esta e abra outra no risco correto"
    return "não foi possível atualizar a medida"


def _nr1_parse_date(valor: Any, rotulo: str):
    if valor in (None, ""):
        return None
    try:
        return date.fromisoformat(str(valor).strip()[:10])
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"{rotulo} em formato inválido; use AAAA-MM-DD"
        )


def _nr1_parse_datetime(valor: Any, rotulo: str):
    """Aceita data ou data-hora, e assume UTC quando o fuso não vem.

    Um cronograma preenchido por gestor chega com 'AAAA-MM-DD' na maior parte
    das vezes; recusar isso seria fazer o documento depender do formato em vez do
    fato.
    """
    if valor in (None, ""):
        return None
    texto = str(valor).strip().replace("Z", "+00:00")
    try:
        quando = datetime.fromisoformat(texto)
    except ValueError:
        try:
            quando = datetime.combine(
                date.fromisoformat(texto[:10]), datetime.min.time()
            )
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{rotulo} em formato inválido")
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=timezone.utc)
    return quando


def _nr1_action_plan_summary(itens: List[dict]) -> dict:
    """O que um gestor precisa ver antes de abrir o documento inteiro.

    `overdue` conta medida com prazo vencido que ainda não foi implementada — é
    a métrica que a fiscalização transforma em pergunta, porque o prazo foi a
    própria organização que escreveu (1.5.5.2.2).

    `awaiting_residual_review` conta medida implementada cuja reavaliação de
    risco residual ainda não foi feita. É a alínea "a" de 1.5.4.4.6 em aberto: a
    obrigação nasceu no dia da implementação e segue pendente.
    """
    hoje = datetime.now(timezone.utc).date()
    por_status: Dict[str, int] = {status: 0 for status in sorted(_ACTION_PLAN_STATUSES)}
    vencidas = 0
    aguardando_residual = 0
    for item in itens:
        status = str(item.get("status") or "planned")
        por_status[status] = por_status.get(status, 0) + 1
        prazo = item.get("due_date")
        if (
            prazo is not None
            and item.get("implemented_at") is None
            and status not in ("done", "cancelled")
            and prazo < hoje
        ):
            vencidas += 1
        if item.get("implemented_at") is not None and item.get("effectiveness") is None:
            aguardando_residual += 1
    return {
        "total": len(itens),
        "by_status": por_status,
        "overdue": vencidas,
        "awaiting_residual_review": aguardando_residual,
    }


def _nr1_seed_rows_for_campaign(
    context, organization_id: str, campaign_id: str
) -> List[dict]:
    """Rascunhos de medida derivados do inventário desta campanha.

    Reaproveita a mesma agregação que o painel usa, e portanto os mesmos dois
    portões: se a coorte não libera resultado, não há inventário e não há plano.
    """
    rows = TENANT_STORE.nr1_dimension_scores(
        organization_id=organization_id,
        membership_id=context.membership_id,
        campaign_id=campaign_id,
    )
    if not rows:
        return []
    criteria = _nr1_criteria_for(context)
    graded = nr1_compliance.grade_all(
        (nr1_compliance.DimensionScore(**row) for row in rows), criteria
    )
    return nr1_compliance.action_plan_seed(graded)


@app.get("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/action-plan")
async def list_nr1_action_plan(organization_id: str, campaign_id: str, request: Request):
    """O plano de ação como documento, na ordem de prioridade de 1.5.5.2.1.1."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        itens = TENANT_STORE.nr1_list_action_plan(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    _record_tenant_success(
        context, "nr1.action_plan.read", "assessment_campaign", campaign_id,
        {"result_count": len(itens)},
    )
    return {
        "campaign_id": campaign_id,
        "action_plan": itens,
        "summary": _nr1_action_plan_summary(itens),
    }


@app.post("/api/organizations/{organization_id}/nr1/campaigns/{campaign_id}/action-plan")
async def generate_nr1_action_plan(
    organization_id: str, campaign_id: str, request: Request
):
    """Abre as linhas de plano que faltam para os riscos já inventariados.

    Idempotente: só cria medida para risco que ainda não tem nenhuma viva, então
    chamar de novo depois de a empresa ter preenchido o plano não sobrescreve
    trabalho feito.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.action_plan.manage"
    )
    try:
        seed = _nr1_seed_rows_for_campaign(context, organization_id, campaign_id)
        if not seed:
            raise HTTPException(
                status_code=409,
                detail=(
                    "não há inventário liberado para esta campanha; gere o "
                    "inventário antes do plano de ação"
                ),
            )
        criadas = TENANT_STORE.nr1_generate_action_plan(
            organization_id=organization_id,
            membership_id=context.membership_id,
            campaign_id=campaign_id,
            seed_rows=seed,
        )
    except HTTPException:
        raise
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to generate NR-1 action plan")
        raise HTTPException(status_code=400, detail="não foi possível gerar o plano de ação")
    _record_tenant_success(
        context, "nr1.action_plan.generate", "assessment_campaign", campaign_id,
        {"result_count": criadas},
    )
    return {"campaign_id": campaign_id, "created": criadas, "seeded_risks": len(seed)}


@app.get("/api/organizations/{organization_id}/nr1/responsibles")
async def list_nr1_responsibles(organization_id: str, request: Request):
    """Quem pode ser nomeado responsável por uma medida (NR-1 1.5.5.2.2).

    Rota própria porque quem preenche o plano é o `compliance_manager`, que não
    tem `members.manage` e portanto não alcança a listagem administrativa de
    membros. Devolve o mínimo — identificação da associação e nome de exibição —
    e nada mais: é a lista de quem pode assinar uma medida, não um diretório.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.action_plan.manage"
    )
    try:
        pessoas = TENANT_STORE.nr1_list_responsibles(organization_id)
    except Exception:
        LOGGER.exception("Unable to list NR-1 responsibles")
        raise HTTPException(status_code=400, detail="não foi possível listar os responsáveis")
    _record_tenant_success(
        context, "nr1.action_plan.responsibles", "organization", organization_id,
        {"result_count": len(pessoas)},
    )
    return {"responsibles": pessoas}


@app.post("/api/organizations/{organization_id}/nr1/action-plan/items", status_code=201)
async def add_nr1_action_plan_item(organization_id: str, request: Request):
    """Segunda medida para o mesmo risco.

    A hierarquia de 1.5.5.1.2 frequentemente exige combinar: uma medida coletiva
    e, enquanto ela não fica de pé, uma administrativa em caráter complementar. A
    norma não limita o plano a uma medida por risco.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.action_plan.manage"
    )
    body = await request.json()
    inventory_id = str(body.get("inventory_id") or "").strip()
    measure = str(body.get("measure") or "").strip()
    measure_type = str(body.get("measure_type") or "").strip()
    plan_action = str(body.get("plan_action") or "introduce").strip()
    if not inventory_id or not measure:
        raise HTTPException(status_code=400, detail="risco e descrição da medida são obrigatórios")
    if measure_type not in nr1_compliance.MEASURE_HIERARCHY:
        raise HTTPException(status_code=400, detail="tipo de medida fora da hierarquia da NR-1")
    if plan_action not in nr1_compliance.PLAN_ACTIONS:
        raise HTTPException(
            status_code=400,
            detail="a medida é introduzida, aprimorada ou mantida (NR-1 1.5.5.2.1)",
        )
    try:
        item_id = TENANT_STORE.nr1_add_action_plan_item(
            organization_id=organization_id,
            membership_id=context.membership_id,
            inventory_id=inventory_id,
            measure=measure[:4000],
            measure_type=measure_type,
            plan_action=plan_action,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="risco não encontrado no inventário")
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to add NR-1 action plan item")
        raise HTTPException(status_code=400, detail="não foi possível acrescentar a medida")
    _record_tenant_success(
        context, "nr1.action_plan.item.create", "psychosocial_action_plan", item_id,
        {"measure_type": measure_type, "plan_action": plan_action},
    )
    return {"item_id": item_id, "inventory_id": inventory_id}


@app.patch("/api/organizations/{organization_id}/nr1/action-plan/items/{item_id}")
async def update_nr1_action_plan_item(
    organization_id: str, item_id: str, request: Request
):
    """Preenche o cronograma, registra a implementação e o veredito de eficácia.

    As garantias que importam não estão aqui: estão em CHECK e trigger na
    migration 026, onde nenhum caminho de código as contorna — concluir sem data
    de implementação, sem responsável, sem prazo ou sem forma de aferição é
    recusado pelo banco, e a data de implementação registrada não pode ser
    apagada. O que se faz aqui é recusar cedo, com mensagem melhor.
    """
    context = _require_enterprise_context(
        request, organization_id, "nr1.action_plan.manage"
    )
    body = await request.json()
    campos: Dict[str, Any] = {}

    if "measure" in body:
        campos["measure"] = str(body.get("measure") or "")[:4000]
    if "measure_type" in body:
        valor = str(body.get("measure_type") or "").strip()
        if valor not in nr1_compliance.MEASURE_HIERARCHY:
            raise HTTPException(status_code=400, detail="tipo de medida fora da hierarquia da NR-1")
        campos["measure_type"] = valor
    if "plan_action" in body:
        valor = str(body.get("plan_action") or "").strip()
        if valor not in nr1_compliance.PLAN_ACTIONS:
            raise HTTPException(
                status_code=400,
                detail="a medida é introduzida, aprimorada ou mantida (NR-1 1.5.5.2.1)",
            )
        campos["plan_action"] = valor
    if "status" in body:
        valor = str(body.get("status") or "").strip()
        if valor not in _ACTION_PLAN_STATUSES:
            raise HTTPException(status_code=400, detail="situação da medida inválida")
        campos["status"] = valor
    if "responsible_membership_id" in body:
        valor = body.get("responsible_membership_id")
        campos["responsible_membership_id"] = str(valor).strip() or None if valor else None
    for texto in ("evidence", "monitoring_method", "result_measurement"):
        if texto in body:
            campos[texto] = str(body.get(texto) or "")[:4000]
    if "due_date" in body:
        campos["due_date"] = _nr1_parse_date(body.get("due_date"), "prazo")
    if "implemented_at" in body:
        quando = _nr1_parse_datetime(body.get("implemented_at"), "data de implementação")
        if quando is not None and quando > datetime.now(timezone.utc):
            raise HTTPException(
                status_code=400,
                detail="não se registra implementação no futuro; o registro é de fato ocorrido (NR-1 1.5.5.3.1)",
            )
        campos["implemented_at"] = quando
    if "effectiveness" in body:
        valor = body.get("effectiveness")
        if valor is not None:
            valor = str(valor).strip()
            if valor not in nr1_compliance.VALID_EFFICACY:
                raise HTTPException(status_code=400, detail="veredito de eficácia inválido")
        campos["effectiveness"] = valor
        # Veredito e data andam juntos: o banco recusa um sem o outro, e deixar
        # o cliente descobrir isso por erro de constraint seria pior.
        if "effectiveness_reviewed_at" not in body:
            campos["effectiveness_reviewed_at"] = (
                datetime.now(timezone.utc) if valor else None
            )
    if "effectiveness_reviewed_at" in body:
        campos["effectiveness_reviewed_at"] = _nr1_parse_datetime(
            body.get("effectiveness_reviewed_at"), "data da revisão de eficácia"
        )

    if not campos:
        raise HTTPException(status_code=400, detail="nada a atualizar")
    try:
        resultado = TENANT_STORE.nr1_update_action_plan_item(
            organization_id=organization_id,
            membership_id=context.membership_id,
            item_id=item_id,
            fields=campos,
        )
    except ValueError as exc:
        if str(exc) == "action_plan_item_not_found":
            raise HTTPException(status_code=404, detail="medida não encontrada")
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception as exc:
        # As mensagens das CHECK da 026 são escritas para o gestor ler; repassar
        # a do banco ajuda mais que "não foi possível atualizar".
        LOGGER.exception("Unable to update NR-1 action plan item")
        raise HTTPException(status_code=400, detail=_nr1_constraint_message(exc))
    _record_tenant_success(
        context, "nr1.action_plan.item.update", "psychosocial_action_plan", item_id,
        {"fields": resultado.get("updated_fields")},
    )
    return resultado


@app.get("/api/organizations/{organization_id}/nr1/dossiers")
async def preview_nr1_compliance_dossier(organization_id: str, request: Request):
    """Prévia atual e versões imutáveis do dossiê, sempre em dados agregados."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        return TENANT_STORE.nr1_compliance_dossier_preview(
            organization_id=organization_id,
            membership_id=context.membership_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError as exc:
        if str(exc) == "organization_not_found":
            raise HTTPException(status_code=404, detail="organização não encontrada")
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        LOGGER.exception("Unable to build NR-1 compliance dossier")
        raise HTTPException(status_code=503, detail="dossiê NR-1 indisponível")


@app.post("/api/organizations/{organization_id}/nr1/dossiers", status_code=201)
async def seal_nr1_compliance_dossier(organization_id: str, request: Request):
    """Registra nova versão append-only e encadeia seu SHA-256 à anterior."""
    context = _require_enterprise_context(
        request, organization_id, "nr1.action_plan.manage"
    )
    try:
        result = TENANT_STORE.nr1_seal_compliance_dossier(
            organization_id=organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        LOGGER.exception("Unable to seal NR-1 compliance dossier")
        raise HTTPException(status_code=503, detail="não foi possível registrar o dossiê")
    return result


@app.get("/api/organizations/{organization_id}/nr1/dossiers/{dossier_id}")
async def read_nr1_compliance_dossier(
    organization_id: str, dossier_id: str, request: Request
):
    context = _require_enterprise_context(
        request, organization_id, "nr1.aggregate.read"
    )
    try:
        result = TENANT_STORE.nr1_get_compliance_dossier(
            organization_id=organization_id,
            membership_id=context.membership_id,
            dossier_id=dossier_id,
        )
    except RuntimeError:
        raise HTTPException(status_code=409, detail="módulo NR-1 requer persistência dual")
    except Exception:
        LOGGER.exception("Unable to read NR-1 compliance dossier")
        raise HTTPException(status_code=503, detail="dossiê NR-1 indisponível")
    if result is None:
        raise HTTPException(status_code=404, detail="versão do dossiê não encontrada")
    return result


@app.get("/api/organizations/{organization_id}/wallet")
async def get_organization_wallet(organization_id: str, request: Request):
    context = _require_tenant_management_context(
        request, organization_id, "credits.read"
    )
    try:
        wallet = TENANT_STORE.wallet_status(
            organization_id=organization_id,
            membership_id=context.membership_id,
        )
        _record_tenant_success(context, "wallet.read", "organization_wallet", organization_id)
        return wallet
    except ValueError:
        raise HTTPException(status_code=404, detail="carteira organizacional não encontrada")
    except Exception:
        LOGGER.exception("Unable to read organization wallet")
        raise HTTPException(status_code=503, detail="carteira organizacional indisponível")


@app.post("/api/organizations/{organization_id}/wallet/activate")
async def activate_organization_wallet(organization_id: str, request: Request):
    context = _require_tenant_management_context(
        request, organization_id, "credits.manage"
    )
    body = await request.json()
    if "expected_legacy_balance" not in body:
        raise HTTPException(status_code=400, detail="saldo legado esperado obrigatório")
    expected_balance = _local_int(body.get("expected_legacy_balance"))
    if expected_balance < 0:
        raise HTTPException(status_code=400, detail="saldo legado esperado inválido")
    try:
        result = TENANT_STORE.activate_shared_wallet(
            organization_id=organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
            expected_legacy_balance=expected_balance,
        )
    except Exception as exc:
        message = str(exc).lower()
        if "reconciliation" in message:
            raise HTTPException(
                status_code=409,
                detail="saldo legado diverge da carteira; reconciliação obrigatória",
            )
        LOGGER.exception("Unable to activate organization wallet")
        raise HTTPException(status_code=503, detail="falha ao ativar carteira organizacional")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="wallet.activate",
        resource_type="organization_wallet",
        resource_id=organization_id,
        metadata={"expected_legacy_balance": expected_balance, **result},
    )
    return {"status": "ok", **result}


@app.get("/api/organizations/{organization_id}/usage")
async def get_organization_usage(organization_id: str, request: Request):
    """Relatório consolidado da clínica para o gestor.

    Exige ``reports.read_all`` (owner/administrator/supervisor): o relatório
    expõe o consumo e a carteira de pacientes de TODA a equipe, então um
    profissional comum não pode lê-lo.
    """
    context = _require_tenant_management_context(
        request, organization_id, "reports.read_all"
    )
    try:
        report = TENANT_STORE.organization_usage_report(
            organization_id=organization_id,
            membership_id=context.membership_id,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="carteira organizacional não encontrada")
    except Exception:
        LOGGER.exception("Unable to build organization usage report")
        raise HTTPException(status_code=503, detail="relatório organizacional indisponível")
    _record_tenant_success(context, "usage.read", "organization", organization_id)
    return report


@app.put("/api/organizations/{organization_id}/members/{target_membership_id}/quota")
async def set_organization_member_quota(
    organization_id: str, target_membership_id: str, request: Request
):
    """Define ou remove a cota individual de um profissional.

    Corpo: ``{"quota_sessions": 20}`` para definir; ``{"quota_sessions": null}``
    para remover e devolver o profissional ao pool livre.
    """
    context = _require_tenant_management_context(
        request, organization_id, "credits.manage"
    )
    body = await request.json()
    if "quota_sessions" not in body:
        raise HTTPException(status_code=400, detail="quota_sessions obrigatório")
    raw_quota = body.get("quota_sessions")
    quota = None
    if raw_quota is not None:
        quota = _local_int(raw_quota)
        if quota < 0:
            raise HTTPException(status_code=400, detail="cota não pode ser negativa")
    try:
        result = TENANT_STORE.set_member_quota(
            organization_id=organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
            target_membership_id=target_membership_id,
            quota_sessions=quota,
        )
    except Exception as exc:
        message = str(exc).lower()
        if "target membership not in organization" in message:
            raise HTTPException(status_code=404, detail="profissional não pertence à organização")
        if "role cannot manage member quotas" in message:
            raise HTTPException(status_code=403, detail="perfil não pode gerenciar cotas")
        LOGGER.exception("Unable to set member quota")
        raise HTTPException(status_code=503, detail="falha ao definir cota do profissional")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="member_quota.remove" if result["removed"] else "member_quota.set",
        resource_type="organization_member_quota",
        resource_id=target_membership_id,
        metadata=result,
    )
    return {"status": "ok", **result}


@app.put("/api/organizations/{organization_id}/report-visibility")
async def set_organization_report_visibility(organization_id: str, request: Request):
    """Define quem, dentro da clínica, enxerga os relatórios dos pacientes.

    ``restricted`` (padrão): supervisor/gestor veem a clínica inteira; o
    profissional vê apenas o paciente atribuído a ele.
    ``clinic_wide``: todos os profissionais da clínica veem os relatórios da
    clínica, para análise conjunta de conduta.

    Prerrogativa do gestor (``credits.manage`` = owner/administrator). Amplia o
    acesso a dado sensível de saúde, então fica registrado em auditoria.
    """
    context = _require_tenant_management_context(
        request, organization_id, "credits.manage"
    )
    body = await request.json()
    visibility = str(body.get("report_visibility") or "").strip().lower()
    if visibility not in {"restricted", "clinic_wide"}:
        raise HTTPException(
            status_code=400,
            detail="report_visibility deve ser 'restricted' ou 'clinic_wide'",
        )
    try:
        result = TENANT_STORE.set_report_visibility(
            organization_id=organization_id,
            membership_id=context.membership_id,
            actor_user_id=context.user_id,
            visibility=visibility,
        )
    except Exception as exc:
        if "role cannot manage report visibility" in str(exc).lower():
            raise HTTPException(status_code=403, detail="perfil não pode alterar a visibilidade")
        LOGGER.exception("Unable to set report visibility")
        raise HTTPException(status_code=503, detail="falha ao definir a visibilidade")
    TENANT_STORE.record_access_audit(
        organization_id=organization_id,
        actor_user_id=context.user_id,
        action="report_visibility.set",
        resource_type="organization",
        resource_id=organization_id,
        metadata=result,
    )
    return {"status": "ok", **result}


@app.get("/api/organizations/{organization_id}/audit-events")
async def list_organization_audit_events(
    organization_id: str, request: Request, limit: int = 100
):
    context = _require_tenant_management_context(
        request, organization_id, "audit.read"
    )
    try:
        events = TENANT_STORE.list_audit_events(
            organization_id=organization_id,
            membership_id=context.membership_id,
            limit=limit,
        )
    except Exception:
        LOGGER.exception("Unable to list organization audit events")
        raise HTTPException(status_code=503, detail="trilha de auditoria indisponível")
    _record_tenant_success(
        context, "audit.read", "audit_event",
        metadata={"result_count": len(events)},
    )
    return {"events": events}


@app.post("/api/audit/client-event")
async def record_client_audit_event(request: Request):
    context = _tenant_context_from_request(request)
    _require_active_subscription_for_context(context)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    body = await request.json()
    action = str(body.get("action") or "").strip().lower()
    allowed_actions = {"receipt.export", "report.export", "report.share"}
    if action not in allowed_actions:
        raise HTTPException(status_code=400, detail="evento de auditoria inválido")
    permitted_roles = (
        {"owner", "administrator", "professional"}
        if action == "receipt.export"
        else {"owner", "administrator", "supervisor", "professional"}
    )
    if not (set(context.roles) & permitted_roles):
        raise HTTPException(status_code=403, detail="papel sem permissão para exportar")
    resource_id = str(body.get("resource_id") or "").strip()[:200]
    if not resource_id:
        raise HTTPException(status_code=400, detail="recurso auditado obrigatório")
    TENANT_STORE.record_access_audit(
        organization_id=context.organization_id,
        actor_user_id=context.user_id,
        action=action,
        resource_type=action.split(".", 1)[0],
        resource_id=resource_id,
        metadata={"source": "web", "surface": str(body.get("surface") or "")[:80]},
    )
    return {"status": "recorded"}


@app.get("/api/google-calendar/status")
async def google_calendar_status(request: Request):
    user = _require_current_user(request)
    email = _normalize_email(user.get("email") or "")
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email)
    return {
        "configured": _calendar_configured(),
        **_calendar_connection_public(connection),
        "redirect_uri": _public_google_calendar_redirect_uri(str(request.base_url).rstrip("/")),
    }


@app.post("/api/google-calendar/connect")
async def google_calendar_connect(request: Request):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    if not _calendar_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "Configure GOOGLE_CALENDAR_CLIENT_ID e "
                "GOOGLE_CALENDAR_CLIENT_SECRET no servidor"
            ),
        )
    if not TOKEN_CIPHER:
        raise HTTPException(
            status_code=503,
            detail="Configure FROID_TOKEN_ENCRYPTION_KEYS antes de conectar o Google",
        )
    body = await request.json()
    email = _normalize_email(user.get("email") or "")
    redirect_uri = _public_google_calendar_redirect_uri(body.get("base_url") or "")
    return {
        "auth_url": _calendar_auth_url(email, redirect_uri),
        "redirect_uri": redirect_uri,
    }


@app.get("/api/google-calendar/callback")
async def google_calendar_callback(code: str = "", state: str = "", error: str = ""):
    app_base = _public_app_base_url("")
    if error:
        return RedirectResponse(f"{app_base}/#/settings?calendar=error")
    oauth_state = GOOGLE_CALENDAR_OAUTH_STATES.pop(state, None)
    if not code or not oauth_state:
        return RedirectResponse(f"{app_base}/#/settings?calendar=invalid_state")
    email = _normalize_email(oauth_state.get("email") or "")
    redirect_uri = str(oauth_state.get("redirect_uri") or _public_google_calendar_redirect_uri(""))
    token_payload = await _exchange_google_calendar_code(code, redirect_uri)
    now = datetime.now(timezone.utc)
    previous = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    access_token = token_payload.get("access_token") or ""
    userinfo = await _google_userinfo(access_token) if access_token else {}
    connection = {
        **previous,
        "professional_email": email,
        "google_email": userinfo.get("email") or previous.get("google_email") or email,
        "access_token": access_token,
        "refresh_token": token_payload.get("refresh_token") or previous.get("refresh_token") or "",
        "scope": token_payload.get("scope") or "",
        "token_type": token_payload.get("token_type") or "Bearer",
        "expires_at": now.timestamp() + int(token_payload.get("expires_in") or 0),
        "connected_at": previous.get("connected_at") or now.isoformat(),
        "updated_at": now.isoformat(),
    }
    GOOGLE_CALENDAR_CONNECTIONS[email] = connection
    _save_identity_state()
    return RedirectResponse(f"{app_base}/#/settings?calendar=connected")


@app.post("/api/google-calendar/disconnect")
async def google_calendar_disconnect(request: Request):
    user = _require_current_user(request)
    email = _normalize_email(user.get("email") or "")
    GOOGLE_CALENDAR_CONNECTIONS.pop(email, None)
    _save_identity_state()
    return {"connected": False}


@app.get("/api/google-calendar/calendars")
async def google_calendar_calendars(request: Request):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    token = await _calendar_access_token(email)
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            "https://www.googleapis.com/calendar/v3/users/me/calendarList",
            params={"minAccessRole": "owner", "maxResults": 100},
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Falha ao listar agendas Google: {response.text[:300]}")
    payload = response.json()
    selected_id = _selected_calendar_id(connection)
    calendars = []
    for item in payload.get("items", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        summary = item.get("summary") or item.get("id") or "Agenda"
        calendars.append(
            {
                "id": item.get("id"),
                "summary": summary,
                "primary": bool(item.get("primary")),
                "accessRole": item.get("accessRole") or "",
                "backgroundColor": item.get("backgroundColor") or "",
                "selected": str(item.get("id") or "") == selected_id,
                "recommended": _is_recommended_froid_calendar(summary),
            }
        )
    recommended = next(
        (calendar["id"] for calendar in calendars if calendar["recommended"]),
        "",
    )
    return {
        "selected_calendar_id": selected_id,
        "recommended_calendar_id": recommended,
        "items": calendars,
    }


@app.post("/api/google-calendar/select-calendar")
async def google_calendar_select_calendar(request: Request):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    body = await request.json()
    calendar_id = str(body.get("calendar_id") or "").strip()
    if not calendar_id:
        raise HTTPException(status_code=400, detail="calendar_id obrigatório")
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email)
    if not connection:
        raise HTTPException(status_code=404, detail="Google Agenda não conectado")
    token = await _calendar_access_token(email)
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            "https://www.googleapis.com/calendar/v3/users/me/calendarList/"
            f"{quote(calendar_id, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
    calendar = response.json() if response.status_code < 400 else {}
    if (
        response.status_code >= 400
        or not isinstance(calendar, dict)
        or calendar.get("accessRole") != "owner"
    ):
        raise HTTPException(
            status_code=403,
            detail="Selecione uma agenda Google própria autorizada para o FROID",
        )
    verified_summary = str(
        calendar.get("summary") or calendar.get("id") or calendar_id
    ).strip()
    connection.update(
        {
            "selected_calendar_id": calendar_id,
            "selected_calendar_summary": verified_summary,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    GOOGLE_CALENDAR_CONNECTIONS[email] = connection
    _save_identity_state()
    return _calendar_connection_public(connection)


@app.get("/api/google-calendar/events")
async def google_calendar_events(
    request: Request,
    max_results: int = 30,
    time_min: str = "",
    time_max: str = "",
    calendar_id: str = "",
):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    token = await _calendar_access_token(email)
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    selected_calendar = _selected_calendar_id(connection, calendar_id or "primary")
    params = {
        "timeMin": time_min or datetime.now(timezone.utc).isoformat(),
        "maxResults": max(1, min(max_results, 100)),
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    if time_max:
        params["timeMax"] = time_max
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            f"https://www.googleapis.com/calendar/v3/calendars/{quote(selected_calendar, safe='')}/events",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Falha ao ler Google Agenda: {response.text[:300]}")
    payload = response.json()
    return {
        "items": [
            {
                "id": item.get("id"),
                "summary": item.get("summary") or "(sem titulo)",
                "start": item.get("start") or {},
                "end": item.get("end") or {},
                "htmlLink": item.get("htmlLink") or "",
            }
            for item in payload.get("items", [])
            if isinstance(item, dict)
        ]
    }


@app.post("/api/google-calendar/events")
async def google_calendar_create_event(request: Request):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    token = await _calendar_access_token(email)
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    body = await request.json()
    summary = str(body.get("summary") or "Sessao FROID").strip()
    start = str(body.get("start") or "").strip()
    end = str(body.get("end") or "").strip()
    if not start or not end:
        raise HTTPException(status_code=400, detail="Informe start e end em ISO 8601")
    event = {
        "summary": summary,
        "description": str(body.get("description") or "").strip(),
        "start": {"dateTime": start, "timeZone": body.get("timeZone") or "America/Sao_Paulo"},
        "end": {"dateTime": end, "timeZone": body.get("timeZone") or "America/Sao_Paulo"},
    }
    attendees = body.get("attendees")
    if isinstance(attendees, list):
        event["attendees"] = [
            {"email": _normalize_email(item.get("email") if isinstance(item, dict) else item)}
            for item in attendees
            if _normalize_email(item.get("email") if isinstance(item, dict) else item)
        ]
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            f"https://www.googleapis.com/calendar/v3/calendars/{quote(_selected_calendar_id(connection, body.get('calendar_id') or 'primary'), safe='')}/events",
            params={"sendUpdates": "all" if event.get("attendees") else "none"},
            headers={"Authorization": f"Bearer {token}"},
            json=event,
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Falha ao criar evento Google Agenda: {response.text[:300]}")
    return response.json()


@app.patch("/api/google-calendar/events/{event_id}")
async def google_calendar_update_event(event_id: str, request: Request):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    token = await _calendar_access_token(email)
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    body = await request.json()
    calendar_id = _selected_calendar_id(connection, body.get("calendar_id") or "primary")
    allowed = {key: body[key] for key in ["summary", "description", "start", "end", "attendees"] if key in body}
    if not allowed:
        raise HTTPException(status_code=400, detail="Informe campos para atualizar")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.patch(
            f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}",
            params={"sendUpdates": "all" if allowed.get("attendees") else "none"},
            headers={"Authorization": f"Bearer {token}"},
            json=allowed,
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"Falha ao alterar evento Google Agenda: {response.text[:300]}")
    return response.json()


@app.delete("/api/google-calendar/events/{event_id}")
async def google_calendar_delete_event(event_id: str, request: Request, calendar_id: str = ""):
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    email = _normalize_email(user.get("email") or "")
    token = await _calendar_access_token(email)
    connection = GOOGLE_CALENDAR_CONNECTIONS.get(email) or {}
    selected_calendar = _selected_calendar_id(connection, calendar_id or "primary")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.delete(
            f"https://www.googleapis.com/calendar/v3/calendars/{quote(selected_calendar, safe='')}/events/{quote(event_id, safe='')}",
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code not in {200, 204}:
        raise HTTPException(status_code=400, detail=f"Falha ao excluir evento Google Agenda: {response.text[:300]}")
    return {"deleted": True, "event_id": event_id}


@app.get("/api/access/plans")
async def access_plans(currency: str = ""):
    selected_currency = _normalize_stripe_currency(currency) or _normalize_stripe_currency(STRIPE_CURRENCY) or "usd"
    return {
        "currency": selected_currency,
        "plans": [
            _plan_public(plan, selected_currency)
            for plan in FROID_ACCESS_PLANS.values()
        ],
    }


@app.get("/api/professional/profile")
async def get_professional_profile(request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")

    email = _normalize_email(user.get("email") or "")
    profile = PROFESSIONAL_PROFILES.get(email)
    return {
        "has_profile": bool(profile),
        "profile": profile,
        "access_status": _professional_access_status(email),
    }


@app.post("/api/professional/legal-acceptances")
async def renew_professional_legal_acceptances(request: Request):
    """Record the current legal documents without rewriting the professional profile."""
    user = _require_current_user(request)
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(status_code=403, detail="papel sem permissão para aceitar contratação")
    email = _normalize_email(user.get("email") or "")
    profile = PROFESSIONAL_PROFILES.get(email)
    if not isinstance(profile, dict):
        raise HTTPException(status_code=409, detail="cadastro profissional ausente")
    return _record_legal_renewal(
        request=request,
        body=await request.json(),
        email=email,
        profile=profile,
        organization_id=context.organization_id,
    )


def _assert_account_type_transition(
    owner_email: str, account_type: str, organization_document: str
) -> None:
    """Impede que uma organizacao atravesse a fronteira do 'enterprise'.

    Empresa NR-1 e clinica com o MESMO CNPJ resolvem para o MESMO
    organization_id, e o upsert de organizacoes faz ON CONFLICT DO UPDATE do
    organization_type. Sem esta trava, reenviar o perfil com account_type
    trocado rebaixa a organizacao de 'enterprise' para 'clinic' — e o dono do
    lado do empregador recupera patients.read_all e reports.read_all sobre a
    empresa inteira. O painel nao oferece esse caminho, mas a rota e uma API
    publica autenticada: a barreira nao pode ser o roteador do navegador.

    Subir de clinica para empresa e igualmente recusado. Nao e simetrico por
    elegancia: uma clinica que virasse 'enterprise' perderia o acesso clinico
    dos proprios profissionais, quebrando o atendimento em vez de vazar dado.
    Os dois sentidos exigem decisao administrativa, nao um POST de formulario.
    """
    alvo = tenant_organization_type_for_account(account_type)

    # Verdade local, sempre disponivel: o proprio perfil ja gravado. Vale
    # inclusive com o Postgres desligado, que e o caso de instalacao pequena.
    perfil = PROFESSIONAL_PROFILES.get(_normalize_email(owner_email))
    if isinstance(perfil, dict) and perfil.get("account_type"):
        anterior = tenant_organization_type_for_account(perfil.get("account_type"))
        if (anterior == "enterprise") != (alvo == "enterprise"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Este cadastro já existe como "
                    + ("empresa contratante do NR-1" if anterior == "enterprise"
                       else "cadastro clínico")
                    + ". A troca entre empresa e clínica muda quem pode ler "
                    "prontuário e exige atendimento do suporte FROID."
                ),
            )

    # Verdade compartilhada: a organizacao do CNPJ pode ter sido criada por
    # OUTRA pessoa. Sem esta segunda pergunta, um cadastro novo com o CNPJ de
    # uma empresa NR-1 existente a rebaixaria para clinica.
    if not TENANT_STORE.enabled:
        return
    organizacao = tenant_organization_id_for_profile(
        owner_email, account_type, organization_document
    )
    try:
        atual = TENANT_STORE.organization_type(organizacao)
    except Exception:
        LOGGER.exception("Unable to read organization type for transition guard")
        # Falha fechada: sem conseguir conferir o tipo vigente, nao se grava um
        # cadastro que pode atravessar a fronteira.
        raise HTTPException(
            status_code=503,
            detail="Não foi possível validar o tipo da organização agora.",
        )
    if not atual or atual == "legacy":
        return
    if (atual == "enterprise") != (alvo == "enterprise"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Já existe uma organização com este CNPJ cadastrada como "
                + ("empresa contratante do NR-1" if atual == "enterprise"
                   else "cadastro clínico")
                + ". A troca entre empresa e clínica muda quem pode ler "
                "prontuário e exige atendimento do suporte FROID."
            ),
        )


def _assert_second_account_is_another_organization(
    owner_email: str,
    existing: dict,
    account_type: str,
    organization_document,
) -> None:
    """O segundo produto e uma SEGUNDA organizacao, e nunca a primeira convertida.

    Aqui mora o perigo inteiro desta funcionalidade. Empresa NR-1 e clinica com
    o MESMO CNPJ resolvem para o MESMO organization_id, e o upsert de
    organizacoes faz ON CONFLICT DO UPDATE do organization_type — entao uma
    clinica que "acrescentasse" o NR-1 com o proprio CNPJ nao ganharia um
    segundo cadastro: rebaixaria (ou promoveria) o unico que tem, e os papeis do
    lado do empregador recuperariam patients.read_all e reports.read_all sobre a
    empresa inteira. E exatamente o que _assert_account_type_transition impede,
    e continuaria impedindo — se este caminho nao existisse ao lado dele.

    Por isso a primeira pergunta nao e sobre tipo, e sim sobre IDENTIDADE: as
    duas organizacoes tem de ser duas. A empresa contratante precisa de um CNPJ
    proprio, distinto do da clinica.
    """
    alvo = tenant_organization_type_for_account(account_type)
    tipo_primario = str((existing or {}).get("account_type") or "").strip().lower()
    documento_primario = (
        str((existing or {}).get("organization_document") or "")
        if tipo_primario != "individual"
        else ""
    )
    id_primario = tenant_organization_id_for_profile(
        owner_email, tipo_primario or "individual", documento_primario
    )
    id_segundo = tenant_organization_id_for_profile(
        owner_email, account_type, organization_document
    )
    if id_primario == id_segundo:
        raise HTTPException(
            status_code=409,
            detail=(
                "Esta conta já tem um cadastro nesta mesma organização. A "
                "empresa contratante do NR-1 e o cadastro clínico precisam de "
                "organizações distintas — o mesmo CNPJ não pode ser as duas "
                "coisas, porque isso mudaria quem pode ler prontuário."
            ),
        )

    # Trocar o CNPJ do segundo cadastro criaria uma TERCEIRA organizacao e
    # deixaria a pessoa com vinculo ativo na anterior, que o espelho nao revoga.
    # Sem caminho de remocao, o conserto do erro de digitacao passa pelo
    # suporte — e uma conta com tres organizacoes seria descoberta tarde.
    segundo = (existing or {}).get("second_account")
    if isinstance(segundo, dict):
        anterior = _digits_only(segundo.get("organization_document") or "")
        agora = _digits_only(organization_document or "")
        if anterior and agora and anterior != agora:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Este cadastro já está vinculado a outro CNPJ. Trocar a "
                    f"empresa exige atendimento do suporte FROID "
                    f"({FROID_TRIAL_CONTACT_EMAIL})."
                ),
            )

    # E a mesma segunda pergunta da trava da travessia: a organizacao do CNPJ
    # pode ter sido criada por OUTRA pessoa, e um cadastro novo nao pode
    # atravessa-la.
    if not TENANT_STORE.enabled:
        return
    try:
        atual = TENANT_STORE.organization_type(id_segundo)
    except Exception:
        LOGGER.exception("Unable to read organization type for second account")
        # Falha fechada, pelo mesmo motivo da trava vizinha.
        raise HTTPException(
            status_code=503,
            detail="Não foi possível validar o tipo da organização agora.",
        )
    if not atual or atual == "legacy":
        return
    if (atual == "enterprise") != (alvo == "enterprise"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Já existe uma organização com este CNPJ cadastrada como "
                + ("empresa contratante do NR-1" if atual == "enterprise"
                   else "cadastro clínico")
                + ". A troca entre empresa e clínica muda quem pode ler "
                "prontuário e exige atendimento do suporte FROID."
            ),
        )


def _perfil_com_segundo_produto(
    existing: dict,
    account_type: str,
    body: dict,
    legal_acceptances: dict,
    profile_fields: dict,
    professional_cpf: str,
    now: str,
) -> dict:
    """Acrescenta um produto ao cadastro sem reescrever o que ja estava la.

    O corpo que chega aqui descreve a organizacao NOVA: a empresa manda razao
    social, CNPJ e responsavel; o cadastro clinico manda CPF e conselho. Aplicar
    esse corpo por cima do perfil inteiro trocaria o nome, o telefone e o
    documento do cadastro que ja existe pelos da outra ponta — e o cliente
    descobriria pelo relatorio saindo com o nome errado.

    Por isso so tres coisas mudam: a identidade da segunda organizacao, o
    reconhecimento de tratamento de dados (que e do titular e vale para os dois)
    e os aceites juridicos (que se somam, nunca se substituem).
    """
    perfil = dict(existing)
    perfil["updated_at"] = now
    anterior = perfil.get("second_account")
    anterior = anterior if isinstance(anterior, dict) else {}
    perfil["second_account"] = {
        "account_type": account_type,
        "organization_name": str(body.get("organization_name") or "").strip(),
        "organization_legal_name": str(body.get("organization_legal_name") or "").strip(),
        "organization_document": str(body.get("organization_document") or "").strip(),
        "created_at": str(anterior.get("created_at") or now),
    }
    if body.get("lgpd_acknowledged"):
        perfil["lgpd_acknowledged"] = True
        perfil["lgpd_acknowledged_at"] = (
            body.get("lgpd_acknowledged_at")
            or perfil.get("lgpd_acknowledged_at")
            or now
        )
    if legal_acceptances:
        # Somados: o contrato do NR-1 nao revoga o do Psique, e vice-versa.
        anteriores = perfil.get("legal_acceptances")
        perfil["legal_acceptances"] = {
            **(anteriores if isinstance(anteriores, dict) else {}),
            **legal_acceptances,
        }
    if professional_cpf:
        # A chave de conferencia do lado clinico chega junto com o lado clinico.
        campos = perfil.get("profile_fields")
        campos = dict(campos) if isinstance(campos, dict) else {}
        campos.update({k: v for k, v in (profile_fields or {}).items() if v})
        perfil["profile_fields"] = campos
    return perfil


@app.post("/api/professional/profile")
async def save_professional_profile(request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")

    body = await request.json()
    owner_email = _normalize_email(user.get("email") or body.get("email") or "")
    if not owner_email:
        raise HTTPException(status_code=400, detail="email profissional obrigatório")

    account_type = str(body.get("account_type") or "individual").strip().lower()
    # "nr1_company" e a empresa CONTRATANTE da avaliacao NR-1, e nao uma
    # variacao de clinica. A diferenca nao e de rotulo: ela decide o
    # organization_type, e so 'enterprise' aciona o estreitamento que retira do
    # empregador as permissoes clinicas identificadas. Cadastrada como
    # "organization", a empresa viraria clinica e o dono dela guardaria
    # patients.read_all e reports.read_all — a fronteira que o produto inteiro
    # existe para sustentar.
    if account_type not in {"individual", "organization", "nr1_company"}:
        raise HTTPException(status_code=400, detail="tipo de cadastro inválido")

    # Atravessar a fronteira do 'enterprise' deixou de ser uma TROCA e passou a
    # ser uma ADICAO (09/09/2026, decisao do dono para a fase operacional).
    #
    # A trava antiga devolvia 409 nos dois sentidos, e o motivo dela continua
    # inteiro: reescrever o account_type do perfil rebaixaria a organizacao e
    # devolveria o prontuario ao empregador. A saida nao foi afrouxar a trava —
    # foi parar de reescrever. O cadastro primario fica como esta, e o produto
    # novo vira uma SEGUNDA organizacao, com a trava vizinha garantindo que ela
    # e mesmo outra.
    existing = PROFESSIONAL_PROFILES.get(owner_email) or {}
    tipo_primario = str(existing.get("account_type") or "").strip().lower()
    acrescenta_produto = bool(tipo_primario) and (
        tenant_organization_type_for_account(tipo_primario) == "enterprise"
    ) != (tenant_organization_type_for_account(account_type) == "enterprise")
    if acrescenta_produto:
        _assert_second_account_is_another_organization(
            owner_email, existing, account_type, body.get("organization_document")
        )
    else:
        _assert_account_type_transition(
            owner_email, account_type, body.get("organization_document")
        )

    professionals = [
        {
            "name": str(item.get("name") or "")[:300],
            "email": _normalize_email(item.get("email") or "")[:320],
            "phone": str(item.get("phone") or "")[:80],
        }
        for item in (
            body.get("professionals")
            if isinstance(body.get("professionals"), list) else []
        )[:100]
        if isinstance(item, dict)
    ]
    raw_patient_base_access = (
        body.get("patient_base_access")
        if isinstance(body.get("patient_base_access"), list)
        else []
    )
    patient_base_access = [
        str(item)[:500] for item in raw_patient_base_access[:500]
        if isinstance(item, (str, int))
    ]
    raw_profile_fields = (
        body.get("profile_fields") if isinstance(body.get("profile_fields"), dict) else {}
    )
    profile_fields = {
        str(key)[:100]: str(value or "")[:4000]
        for key, value in list(raw_profile_fields.items())[:150]
        if isinstance(value, (str, int, float, bool)) or value is None
    }
    legal_jurisdiction = _normalize_legal_jurisdiction(
        body.get("legal_jurisdiction") or profile_fields.get("country") or "BR"
    )
    referrals = [
        {
            "name": str(item.get("name") or "")[:300],
            "email": _normalize_email(item.get("email") or "")[:320],
            "phone": str(item.get("phone") or "")[:80],
        }
        for item in (
            body.get("referrals") if isinstance(body.get("referrals"), list) else []
        )[:100]
        if isinstance(item, dict)
    ]
    # A chave de conferência depende de QUEM se cadastra, e confundir as duas
    # travava o cadastro da empresa no primeiro passo.
    #
    # Profissional autônomo e clínica são identificados por uma pessoa: o CPF do
    # profissional ou o do representante legal. A empresa contratante do NR-1
    # não é — ela responde por um CNPJ, e é o CNPJ que amarra o cadastro à
    # organização que a fiscalização vai auditar. Pedir o CPF de quem preenche o
    # formulário seria coletar dado pessoal sem finalidade: o responsável pelo
    # programa é registrado pelo nome e pelo cargo, como 1.5.7.2 pede, e não por
    # documento de identidade.
    if account_type == "nr1_company":
        company_document = _digits_only(body.get("organization_document") or "")
        if len(company_document) != 14:
            raise HTTPException(
                status_code=400,
                detail="CNPJ da empresa contratante é obrigatório e deve ter 14 dígitos",
            )
        professional_cpf = ""
    else:
        professional_cpf = _digits_only(
            profile_fields.get("legalRepresentativeCpf")
            if account_type == "organization"
            else profile_fields.get("cpf") or body.get("document") or ""
        )
        if not professional_cpf:
            raise HTTPException(status_code=400, detail="CPF obrigatório como chave de conferência do profissional")

    legal_acceptances = _validated_legal_acceptances(
        body.get("legal_acceptances"),
        account_type,
        required=_legal_acceptance_required(legal_jurisdiction),
    )

    now = datetime.now(timezone.utc).isoformat()
    # Cadastro concluido entra. O unico estado que sobrevive a regravacao do
    # perfil e a suspensao — senao bastaria reenviar o formulario para desfazer
    # um corte administrativo, e o botao "Suspender acesso" nao valeria nada.
    approval_status = str(existing.get("access_approval_status") or "").strip().lower()
    if approval_status not in {"suspended", "rejected"}:
        approval_status = "approved"
    existing_used_sessions = max(0, _local_int(existing.get("used_sessions")))
    existing_consumed_sessions = (
        existing.get("consumed_session_ids")
        if isinstance(existing.get("consumed_session_ids"), list)
        else []
    )
    total_sessions = max(0, _local_int(existing.get("total_sessions")))
    # Cortesia so na criacao. `existing` vazio significa cadastro novo — e e por
    # isso que quem ja esta cadastrado em producao nao ganha credito retroativo.
    trial_granted_at = str(existing.get("trial_granted_at") or "")
    trial_sessions = max(0, _local_int(existing.get("trial_sessions")))
    trial_position = max(0, _local_int(existing.get("trial_position")))
    # A cortesia e do FROID Psique, e por isso a empresa NR-1 fica de fora:
    # ver _cadastro_clinico.
    #
    # A condicao era `not existing` — "so na criacao do perfil". Deixou de
    # bastar quando a empresa passou a poder acrescentar o Psique: para ela o
    # perfil JA existe, e a regra antiga a deixaria com o painel clinico aberto
    # e zero sessao, sem nunca ter recebido a cortesia que todo profissional
    # novo recebe. A regra certa sempre foi "a primeira vez que esta conta ganha
    # o lado clinico", e continua concedendo uma vez so: nao ha caminho que
    # retire o lado clinico de uma conta, entao `ja_tinha_lado_clinico` nunca
    # volta a ser falso.
    tipos_existentes = _tipos_de_cadastro(existing) if existing else []
    ja_tinha_lado_clinico = any(_cadastro_clinico(t) for t in tipos_existentes)
    conceder_cortesia = (
        FROID_TRIAL_SESSIONS > 0
        and _cadastro_clinico(account_type)
        and not ja_tinha_lado_clinico
    )
    # Fase 7.4 etapa 3: perfil NOVO cuja organizacao e so dele nasce no V2 (trial
    # V2 no lugar da cortesia V1). O status "trialing" continua abrindo o acesso.
    nasce_v2 = False
    if conceder_cortesia:
        nasce_v2 = bool(
            not existing
            and _psique_v2_conta_nova_pode_nascer(
                user, owner_email, account_type, body.get("organization_document")
            )
        )
        if nasce_v2:
            trial_granted_at = now
    if conceder_cortesia and not nasce_v2:
        # A vaga e gravada e nunca recalculada. Recalcular faria o mesmo perfil
        # valer numeros diferentes conforme a base crescesse, e quem recebeu 20
        # leria 10 na tela no mes seguinte.
        trial_position = _next_trial_position()
        trial_sessions = _trial_sessions_for_position(trial_position)
        trial_granted_at = now
        total_sessions = trial_sessions
    profile = {
        "id": existing.get("id") or f"prof-{uuid.uuid4().hex[:12]}",
        "owner_email": owner_email,
        "owner_name": str(body.get("owner_name") or user.get("name") or "").strip(),
        "account_type": account_type,
        "legal_jurisdiction": legal_jurisdiction,
        "document": str(body.get("document") or "").strip(),
        "phone": str(body.get("phone") or "").strip(),
        "organization_name": str(body.get("organization_name") or "").strip(),
        "organization_document": str(body.get("organization_document") or "").strip(),
        "professionals": professionals,
        "patient_base_access": patient_base_access,
        "profile_fields": profile_fields,
        "referrals": referrals,
        "lgpd_acknowledged": bool(body.get("lgpd_acknowledged")),
        "lgpd_acknowledged_at": body.get("lgpd_acknowledged_at") or existing.get("lgpd_acknowledged_at"),
        "legal_acceptances": legal_acceptances or existing.get("legal_acceptances") or {},
        "monthly_consultations": max(
            0, min(100_000, _local_int(body.get("monthly_consultations")))
        ),
        "selected_plan": (
            FROID_TRIAL_PLAN_ID
            if conceder_cortesia
            else str(existing.get("selected_plan") or "").strip()
        ),
        "contracted_sessions": max(0, _local_int(existing.get("contracted_sessions"))),
        "bonus_sessions": max(0, _local_int(existing.get("bonus_sessions"))),
        # Cortesia fica em campo proprio, separada de contratadas e de bonus:
        # é o que permite distinguir "nunca comprou" de "comprou e acabou", e
        # essa distincao decide se o excedente vira pendencia ou bloqueio.
        "trial_sessions": trial_sessions,
        "trial_granted_at": trial_granted_at,
        # A vaga na fila da promocao, gravada uma vez. E o que permite auditar
        # por que esta conta recebeu 20 e a seguinte recebeu 10.
        "trial_position": trial_position,
        "total_sessions": total_sessions,
        "used_sessions": existing_used_sessions,
        "remaining_sessions": max(0, total_sessions - existing_used_sessions),
        "consumed_session_ids": existing_consumed_sessions[-500:],
        "session_unit_amount_cents": max(0, _local_int(existing.get("session_unit_amount_cents"))),
        "package_total_cents": max(0, _local_int(existing.get("package_total_cents"))),
        "payment_status": (
            # "trialing" ja e aceito por access_ready e por
            # ACTIVE_SUBSCRIPTION_STATUSES: a cortesia entra pela porta que ja
            # existia, sem afrouxar nenhum portao.
            "trialing"
            if conceder_cortesia
            else existing.get("payment_status") or "not_started"
        ),
        "access_approval_status": approval_status,
        "access_approval_requested_at": (
            existing.get("access_approval_requested_at") or now
        ),
        "access_approval_updated_at": existing.get("access_approval_updated_at") or "",
        "access_approval_updated_by": existing.get("access_approval_updated_by") or "",
        "access_approval_note": existing.get("access_approval_note") or "",
        "access_approved_at": existing.get("access_approved_at") or "",
        "access_approved_by": existing.get("access_approved_by") or "",
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
    }
    if legal_acceptances:
        # A organizacao gravada aqui precisa ser a MESMA em que o cadastro vai
        # viver, e nao era.
        #
        # `stable_uuid("organization", owner_email)` deriva do e-mail, que e a
        # regra do profissional autonomo. Clinica e empresa NR-1 derivam do
        # CNPJ (organization_id_for_profile), porque varias pessoas do mesmo
        # CNPJ compartilham a organizacao. O efeito era que o aceite da empresa
        # ficava arquivado sob um id que nao corresponde a nenhuma organizacao
        # dela: qualquer leitura por organizacao devolvia vazio, e o contrato
        # aceito parecia nao ter sido aceito.
        #
        # Nao ha correcao retroativa possivel — legal_acceptance_events e
        # append-only por trigger, e assim deve continuar. Por isso o
        # comprovante procura pelo SUJEITO, que sempre esteve certo.
        _record_legal_documents(
            request=request,
            subject_reference=owner_email,
            subject_kind=_legal_subject_kind(account_type),
            organization_id=tenant_organization_id_for_profile(
                owner_email, account_type, body.get("organization_document")
            ),
            acceptances=legal_acceptances,
            context="professional_onboarding",
        )
    if acrescenta_produto:
        # O corpo descreve a organizacao NOVA. Aplicar o dicionario montado
        # acima trocaria nome, telefone e documento do cadastro que ja existe
        # pelos da outra ponta.
        profile = _perfil_com_segundo_produto(
            existing,
            account_type,
            body,
            legal_acceptances,
            profile_fields,
            professional_cpf,
            now,
        )
        if conceder_cortesia:
            # A empresa que acrescenta o Psique e um cliente clinico novo, e
            # entra na mesma fila.
            profile["trial_position"] = trial_position
            profile["trial_sessions"] = trial_sessions
            profile["trial_granted_at"] = trial_granted_at
            profile["total_sessions"] = total_sessions
            profile["remaining_sessions"] = max(
                0, total_sessions - max(0, _local_int(profile.get("used_sessions")))
            )
            profile["selected_plan"] = FROID_TRIAL_PLAN_ID
            profile["payment_status"] = "trialing"
    if nasce_v2:
        profile["credit_origin"] = "psique_v2_trial"
    PROFESSIONAL_PROFILES[owner_email] = profile
    _save_identity_state()
    nascimento_v2: dict = {}
    if nasce_v2:
        # O espelho acabou de criar organizacao, membership e a carteira V1 com
        # saldo 0. Converte e concede o trial. Se falhar ANTES de converter, a
        # conta volta a cortesia V1 (nenhum cadastro novo fica sem como atender).
        # Se converteu e so o trial falhou, cortesia V1 seria saldo de mentira
        # (o consumo ja e V2): fica marcado para o operador conceder.
        try:
            nascimento_v2 = await asyncio.to_thread(
                _psique_v2_nascer, user, owner_email, account_type,
                body.get("organization_document"),
            )
        except Exception as exc:
            codigo = str(getattr(exc, "code", "") or type(exc).__name__)
            organizacao_nova = str(tenant_organization_id_for_profile(
                owner_email, account_type, body.get("organization_document")))
            if _organization_uses_psique_v2(organizacao_nova):
                LOGGER.error("Conta nova %s convertida ao V2 SEM trial (%s).",
                             organizacao_nova, codigo)
                profile["credit_origin"] = "psique_v2_sem_trial"
                nascimento_v2 = {"erro": codigo, "convertida": True}
            else:
                LOGGER.exception("Conta nova nao nasceu no V2; voltando a cortesia V1.")
                posicao = _next_trial_position()
                sessoes = _trial_sessions_for_position(posicao)
                profile.update({
                    "credit_origin": "v1_trial_fallback",
                    "trial_position": posicao,
                    "trial_sessions": sessoes,
                    "trial_granted_at": now,
                    "total_sessions": sessoes,
                    "remaining_sessions": sessoes,
                })
                nascimento_v2 = {"erro": codigo, "convertida": False}
            PROFESSIONAL_PROFILES[owner_email] = profile
            _save_identity_state()
    # A organizacao acaba de ser provisionada a partir deste perfil, e quem
    # chamou ainda nao sabe o id dela. Sem devolve-lo aqui, o cadastro guiado da
    # empresa monta a proxima chamada como /api/organizations//nr1/units e
    # quebra no passo seguinte — o usuario recem-criado nao tem
    # active_organization_id em lugar nenhum.
    contextos = _tenant_contexts_for_email(owner_email)
    # Com duas organizacoes na conta, `contextos[0]` deixou de ser a resposta
    # certa: o cadastro guiado da empresa monta a chamada seguinte como
    # /api/organizations/<id>/nr1/units, e receber ali o id da CLINICA levaria a
    # um 409 "modulo NR-1 disponivel apenas para organizacoes enterprise" —
    # sobre um cadastro que acabou de ser aceito. Devolve-se a organizacao do
    # produto que este POST gravou.
    quer_enterprise = (
        tenant_organization_type_for_account(account_type) == "enterprise"
    )
    escolhida = next(
        (
            contexto
            for contexto in contextos
            if (str(contexto.get("organization_type") or "") == "enterprise")
            == quer_enterprise
        ),
        contextos[0] if contextos else {},
    )
    return {
        "status": "ok",
        "profile": profile,
        "access_status": _professional_access_status(owner_email),
        "organizations": contextos,
        "organization_id": str(escolhida.get("organization_id") or ""),
        "credit_origin": str(profile.get("credit_origin") or "v1"),
        **({"psique_v2_birth": nascimento_v2} if nasce_v2 else {}),
    }


@app.get("/api/subscriptions/plans")
async def subscription_plans(request: Request, currency: str = "brl"):
    _require_current_user(request)
    selected_currency = _normalize_stripe_currency(currency) or "brl"
    return {
        "plans": [
            {
                **plan,
                "available": any(
                    package["plan_code"] == plan["code"]
                    and bool(STRIPE_SUBSCRIPTION_PRICE_IDS.get(package["code"]))
                    for package in SESSION_PACKAGES.values()
                ),
            }
            for plan in public_plan_catalog()
        ],
        "currency": selected_currency,
        "supported_currencies": list(SUPPORTED_BILLING_CURRENCIES),
        "packages": [{
            **package,
            "selected_price": package_price(package, selected_currency),
            "available": bool(STRIPE_SUBSCRIPTION_PRICE_IDS.get(package["code"])),
        } for package in public_package_catalog()],
    }


@app.get("/api/subscriptions/current")
async def current_subscription(request: Request):
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    subscription = TENANT_STORE.subscription_status(
        organization_id=context.organization_id,
        membership_id=context.membership_id,
    )
    return {
        "subscription": subscription,
        "access_active": bool(
            subscription and subscription.get("status") in ACTIVE_SUBSCRIPTION_STATUSES
        ),
    }


async def _verify_stripe_checkout_line_item(
    checkout_session_id: str,
    package_code: str,
    currency: str,
    expected_amount: int,
) -> None:
    """Fail closed unless Stripe confirms the exact server-owned package price."""
    expected_price_id = STRIPE_SUBSCRIPTION_PRICE_IDS.get(package_code) or ""
    if not expected_price_id:
        raise HTTPException(status_code=503, detail="preço Stripe não configurado")
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(
            f"https://api.stripe.com/v1/checkout/sessions/"
            f"{quote(checkout_session_id, safe='')}/line_items",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
            params={"limit": 10},
        )
    payload = response.json()
    items = payload.get("data") if isinstance(payload, dict) else None
    if response.status_code >= 400 or not isinstance(items, list) or len(items) != 1:
        raise HTTPException(status_code=409, detail="itens do pagamento não confirmados")
    item = items[0] if isinstance(items[0], dict) else {}
    price = item.get("price") if isinstance(item.get("price"), dict) else {}
    if (
        str(price.get("id") or "") != expected_price_id
        or int(item.get("quantity") or 0) != 1
        or str(item.get("currency") or "").lower() != currency
        or int(item.get("amount_total") or 0) != int(expected_amount)
    ):
        raise HTTPException(status_code=409, detail="item Stripe diverge do pacote FROID")


@app.post("/api/subscriptions/checkout")
async def create_subscription_checkout(request: Request):
    _v1_commerce_retired_guard()
    user = _require_current_user(request)
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(status_code=403, detail="papel sem permissão para contratar plano")
    if await asyncio.to_thread(_organization_uses_psique_v2, context.organization_id):
        # Carteira V2 recusa credito V1: o cliente pagaria sem receber. Vale mesmo
        # com o interruptor de aposentadoria desligado (revisao 06/10/2026).
        raise HTTPException(
            status_code=409,
            detail="esta organização compra créditos pelo Psique V2, em Administrativo",
        )
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Stripe não configurado")
    body = await request.json()
    auto_replenish = body.get("auto_replenish_consent") is True
    package_code = str(body.get("package_code") or "").strip().lower()
    package = SESSION_PACKAGES.get(package_code)
    if not package:
        raise HTTPException(status_code=400, detail="pacote de assinatura inválido")
    plan_code = str(package["plan_code"])
    currency = _normalize_stripe_currency(body.get("currency"))
    commercial_price = package_price(package, currency)
    if not currency or not commercial_price:
        raise HTTPException(status_code=400, detail="moeda de cobrança inválida")
    order_summary_accepted = body.get("order_summary_accepted") is True
    email = _normalize_email(user.get("email") or "")
    profile = PROFESSIONAL_PROFILES.get(email) or {}
    legal_jurisdiction = _normalize_legal_jurisdiction(
        profile.get("legal_jurisdiction")
        or (profile.get("profile_fields") or {}).get("country")
        or "BR"
    )
    legal_acceptance_required = _legal_acceptance_required(legal_jurisdiction)
    if legal_acceptance_required:
        if not order_summary_accepted:
            raise HTTPException(status_code=428, detail="confirme o resumo da contratação")
        current_documents = public_legal_catalog()["documents"]
        current_acceptances = profile.get("legal_acceptances") or {}
        account_type = str(profile.get("account_type") or "individual")
        for key in required_document_keys(account_type):
            accepted = current_acceptances.get(key) or {}
            if (
                accepted.get("version") != current_documents[key]["version"]
                or accepted.get("sha256") != current_documents[key]["sha256"]
            ):
                raise HTTPException(status_code=428, detail=f"renove o aceite jurídico: {key}")
    order_snapshot = _commercial_order_snapshot(
        package_code, package, currency, commercial_price, auto_replenish
    )
    order_sha256 = _commercial_order_sha256(order_snapshot)
    price_id = STRIPE_SUBSCRIPTION_PRICE_IDS.get(package_code) or ""
    if not price_id:
        raise HTTPException(status_code=503, detail="preço Stripe do plano não configurado")
    async with httpx.AsyncClient(timeout=20.0) as client:
        price_response = await client.get(
            f"https://api.stripe.com/v1/prices/{quote(price_id, safe='')}",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
            params={"expand[]": "currency_options"},
        )
    price_data = price_response.json()
    recurring = price_data.get("recurring") if isinstance(price_data, dict) else None
    currency_options = (
        price_data.get("currency_options")
        if isinstance(price_data.get("currency_options"), dict) else {}
    )
    stripe_amount = (
        price_data.get("unit_amount")
        if price_data.get("currency") == currency
        else (currency_options.get(currency) or {}).get("unit_amount")
    )
    if (
        price_response.status_code >= 400
        or not price_data.get("active")
        or int(stripe_amount or 0) != int(commercial_price["total_amount_minor"])
        or recurring is not None
    ):
        raise HTTPException(status_code=409, detail="preço Stripe diverge do catálogo FROID")
    base_url = _public_app_base_url(body.get("base_url") or "")
    checkout_context = str(body.get("checkout_context") or "settings").strip().lower()
    return_path = "access/register" if checkout_context == "onboarding" else "settings"
    form = {
        "mode": "payment",
        "success_url": f"{base_url}/#/{return_path}?subscription=success&session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base_url}/#/{return_path}?subscription=cancelled",
        "client_reference_id": context.organization_id,
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "currency": currency,
        "metadata[organization_id]": context.organization_id,
        "metadata[plan_code]": plan_code,
        "metadata[package_code]": package_code,
        "metadata[currency]": currency,
        "metadata[auto_replenish]": "true" if auto_replenish else "false",
        "metadata[legal_terms_version]": LEGAL_DOCUMENT_VERSION,
        "metadata[legal_jurisdiction]": legal_jurisdiction,
        "metadata[legal_acceptance_required]": (
            "true" if legal_acceptance_required else "false"
        ),
        "metadata[order_sha256]": order_sha256,
        "payment_intent_data[metadata][organization_id]": context.organization_id,
        "payment_intent_data[metadata][plan_code]": plan_code,
        "payment_intent_data[metadata][package_code]": package_code,
        "payment_intent_data[metadata][currency]": currency,
        "payment_intent_data[metadata][auto_replenish]": (
            "true" if auto_replenish else "false"
        ),
        "payment_intent_data[metadata][legal_terms_version]": LEGAL_DOCUMENT_VERSION,
        "payment_intent_data[metadata][legal_jurisdiction]": legal_jurisdiction,
        "payment_intent_data[metadata][legal_acceptance_required]": (
            "true" if legal_acceptance_required else "false"
        ),
        "payment_intent_data[metadata][order_sha256]": order_sha256,
    }
    if auto_replenish:
        form["metadata[auto_replenish_terms_version]"] = AUTO_REPLENISH_TERMS_VERSION
        form["customer_creation"] = "always"
        form["payment_intent_data[setup_future_usage]"] = "off_session"
        form["payment_intent_data[metadata][auto_replenish_terms_version]"] = (
            AUTO_REPLENISH_TERMS_VERSION
        )
        form["custom_text[submit][message]"] = (
            "Ao concluir, você autoriza o FROID a salvar o método de pagamento "
            "e recomprar este pacote, na mesma moeda e pelo valor informado, "
            "quando o saldo de sessões chegar a zero."
        )
    if email:
        form["customer_email"] = email
    if order_summary_accepted:
        _record_legal_documents(
            request=request,
            subject_reference=email,
            subject_kind=_legal_subject_kind(
                str(profile.get("account_type") or "individual")
            ),
            organization_id=context.organization_id,
            acceptances={
                "order_summary": {
                    "version": LEGAL_DOCUMENT_VERSION,
                    "sha256": order_sha256,
                    "accepted_at": _utc_now_iso(),
                }
            },
            context="stripe_checkout_requested",
            commercial_snapshot=order_snapshot,
        )
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
            data=form,
        )
    data = response.json()
    if response.status_code >= 400:
        detail = data.get("error", {}).get("message") if isinstance(data, dict) else None
        raise HTTPException(status_code=502, detail=detail or "Falha ao criar assinatura Stripe")
    return {
        "status": "ok", "checkout_session_id": data.get("id"),
        "checkout_url": data.get("url"), "plan": SUBSCRIPTION_PLANS[plan_code],
        "package": package,
    }


@app.post("/api/subscriptions/confirm-checkout")
async def confirm_subscription_checkout(request: Request):
    """Reconcile a paid Stripe return without depending on webhook timing."""
    _v1_commerce_retired_guard()
    user = _require_current_user(request)
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(status_code=403, detail="papel sem permissão para confirmar plano")
    if not STRIPE_SECRET_KEY or not TENANT_STORE.enabled:
        raise HTTPException(status_code=503, detail="confirmação de pagamento indisponível")
    body = await request.json()
    checkout_session_id = str(body.get("checkout_session_id") or "").strip()
    if not checkout_session_id.startswith("cs_"):
        raise HTTPException(status_code=400, detail="sessão de pagamento inválida")

    async with httpx.AsyncClient(timeout=20.0) as client:
        session_response = await client.get(
            f"https://api.stripe.com/v1/checkout/sessions/{quote(checkout_session_id, safe='')}",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
        )
    stripe_session = session_response.json()
    if session_response.status_code >= 400 or not isinstance(stripe_session, dict):
        detail = (
            stripe_session.get("error", {}).get("message")
            if isinstance(stripe_session, dict) else None
        )
        raise HTTPException(status_code=502, detail=detail or "Falha ao consultar pagamento")

    metadata = (
        stripe_session.get("metadata")
        if isinstance(stripe_session.get("metadata"), dict) else {}
    )
    organization_id = str(metadata.get("organization_id") or "").strip()
    if (
        organization_id != context.organization_id
        or str(stripe_session.get("client_reference_id") or "") != context.organization_id
    ):
        raise HTTPException(status_code=403, detail="pagamento não pertence à organização ativa")
    if stripe_session.get("payment_status") != "paid":
        raise HTTPException(status_code=409, detail="pagamento ainda não confirmado pelo Stripe")

    package_code = str(metadata.get("package_code") or "").strip().lower()
    package = SESSION_PACKAGES.get(package_code)
    currency = _normalize_stripe_currency(metadata.get("currency"))
    commercial_price = package_price(package or {}, currency)
    auto_replenish = metadata.get("auto_replenish") == "true"
    if (
        not package or not commercial_price
        or metadata.get("plan_code") != package["plan_code"]
        or (
            auto_replenish
            and metadata.get("auto_replenish_terms_version")
            != AUTO_REPLENISH_TERMS_VERSION
        )
    ):
        raise HTTPException(status_code=422, detail="pacote Stripe não reconhecido")
    _validate_checkout_legal_metadata(
        metadata,
        package_code=package_code,
        package=package,
        currency=currency,
        commercial_price=commercial_price,
        auto_replenish=auto_replenish,
    )
    if (
        stripe_session.get("mode") != "payment"
        or stripe_session.get("status") != "complete"
        or str(stripe_session.get("currency") or "").lower() != currency
        or int(stripe_session.get("amount_total") or 0)
        != int(commercial_price["total_amount_minor"])
    ):
        raise HTTPException(status_code=409, detail="total do checkout não confirmado")
    await _verify_stripe_checkout_line_item(
        checkout_session_id,
        package_code,
        currency,
        int(commercial_price["total_amount_minor"]),
    )

    payment_intent_id = str(stripe_session.get("payment_intent") or "")
    if not payment_intent_id:
        raise HTTPException(status_code=409, detail="pagamento sem identificação financeira")
    async with httpx.AsyncClient(timeout=20.0) as client:
        pi_response = await client.get(
            f"https://api.stripe.com/v1/payment_intents/{quote(payment_intent_id, safe='')}",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
        )
    payment_intent = pi_response.json()
    payment_metadata = (
        payment_intent.get("metadata")
        if isinstance(payment_intent.get("metadata"), dict) else {}
    )
    paid_amount = int(
        payment_intent.get("amount_received")
        or payment_intent.get("amount") or 0
    )
    if (
        pi_response.status_code >= 400
        or payment_intent.get("status") != "succeeded"
        or payment_intent.get("currency") != currency
        or paid_amount != int(commercial_price["total_amount_minor"])
        or bool(payment_intent.get("livemode")) != bool(stripe_session.get("livemode"))
        or payment_metadata.get("organization_id") != organization_id
        or payment_metadata.get("plan_code") != package["plan_code"]
        or payment_metadata.get("package_code") != package_code
        or payment_metadata.get("currency") != currency
        or payment_metadata.get("legal_jurisdiction")
        != metadata.get("legal_jurisdiction")
        or payment_metadata.get("legal_acceptance_required")
        != metadata.get("legal_acceptance_required")
    ):
        raise HTTPException(status_code=409, detail="pagamento inicial não confirmado")
    _validate_checkout_legal_metadata(
        payment_metadata,
        package_code=package_code,
        package=package,
        currency=currency,
        commercial_price=commercial_price,
        auto_replenish=auto_replenish,
    )
    stripe_customer_id = str(
        stripe_session.get("customer") or payment_intent.get("customer") or ""
    )
    stripe_payment_method_id = str(payment_intent.get("payment_method") or "")
    if auto_replenish and (not stripe_customer_id or not stripe_payment_method_id):
        raise HTTPException(status_code=409, detail="método sem suporte a recarga")

    result = TENANT_STORE.apply_checkout_purchase(
        event_id=f"checkout:{checkout_session_id}",
        event_type="checkout.session.confirmed",
        payload_sha256=hashlib.sha256(
            json.dumps(stripe_session, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        organization_id=organization_id,
        plan_code=str(package["plan_code"]),
        package_code=package_code,
        session_credits=int(package["sessions"]),
        amount_cents=int(commercial_price["total_amount_minor"]),
        currency=currency,
        stripe_customer_id=stripe_customer_id,
        stripe_payment_method_id=stripe_payment_method_id,
        terms_version=str(metadata.get("auto_replenish_terms_version") or ""),
        auto_replenish=auto_replenish,
    )
    refreshed_user = _attach_tenant_contexts(dict(user))
    return {
        "status": "active",
        **result,
        "access_status": _effective_professional_access_status(refreshed_user),
    }


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request):
    _v1_commerce_retired_guard()
    payload = await request.body()
    try:
        event = verify_stripe_event(
            payload,
            request.headers.get("stripe-signature", ""),
            STRIPE_WEBHOOK_SECRET,
        )
    except StripeSignatureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    event_type = str(event.get("type") or "")
    if event_type not in {
        "checkout.session.completed", "payment_intent.succeeded",
        "payment_intent.payment_failed",
    }:
        return {"received": True, "handled": False}
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    stripe_object = data.get("object") if isinstance(data.get("object"), dict) else {}
    metadata = stripe_object.get("metadata") if isinstance(stripe_object.get("metadata"), dict) else {}
    if not TENANT_STORE.enabled:
        raise HTTPException(status_code=503, detail="persistência de assinaturas indisponível")

    if event_type == "checkout.session.completed":
        if stripe_object.get("payment_status") != "paid":
            return {"received": True, "handled": True, "applied": False}
        organization_id = str(metadata.get("organization_id") or "").strip()
        package_code = str(metadata.get("package_code") or "").strip().lower()
        package = SESSION_PACKAGES.get(package_code)
        currency = _normalize_stripe_currency(metadata.get("currency"))
        commercial_price = package_price(package or {}, currency)
        auto_replenish = metadata.get("auto_replenish") == "true"
        try:
            uuid.UUID(organization_id)
        except (ValueError, AttributeError) as exc:
            raise HTTPException(status_code=422, detail="checkout sem organização válida") from exc
        if (
            not package or not commercial_price
            or metadata.get("plan_code") != package["plan_code"]
            or (
                auto_replenish
                and metadata.get("auto_replenish_terms_version")
                != AUTO_REPLENISH_TERMS_VERSION
            )
        ):
            raise HTTPException(status_code=422, detail="pacote Stripe não reconhecido")
        _validate_checkout_legal_metadata(
            metadata,
            package_code=package_code,
            package=package,
            currency=currency,
            commercial_price=commercial_price,
            auto_replenish=auto_replenish,
        )
        if (
            stripe_object.get("mode") != "payment"
            or stripe_object.get("status") != "complete"
            or str(stripe_object.get("currency") or "").lower() != currency
            or int(stripe_object.get("amount_total") or 0)
            != int(commercial_price["total_amount_minor"])
        ):
            raise HTTPException(status_code=409, detail="total do checkout não confirmado")
        checkout_session_id = str(stripe_object.get("id") or "")
        await _verify_stripe_checkout_line_item(
            checkout_session_id,
            package_code,
            currency,
            int(commercial_price["total_amount_minor"]),
        )
        payment_intent_id = str(stripe_object.get("payment_intent") or "")
        async with httpx.AsyncClient(timeout=20.0) as client:
            pi_response = await client.get(
                f"https://api.stripe.com/v1/payment_intents/{quote(payment_intent_id, safe='')}",
                headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
            )
        payment_intent = pi_response.json()
        payment_metadata = (
            payment_intent.get("metadata")
            if isinstance(payment_intent.get("metadata"), dict) else {}
        )
        paid_amount = int(
            payment_intent.get("amount_received")
            or payment_intent.get("amount") or 0
        )
        if (
            pi_response.status_code >= 400
            or payment_intent.get("status") != "succeeded"
            or payment_intent.get("currency") != currency
            or paid_amount != int(commercial_price["total_amount_minor"])
            or bool(payment_intent.get("livemode")) != bool(stripe_object.get("livemode"))
            or payment_metadata.get("organization_id") != organization_id
            or payment_metadata.get("plan_code") != package["plan_code"]
            or payment_metadata.get("package_code") != package_code
            or payment_metadata.get("currency") != currency
            or payment_metadata.get("legal_jurisdiction")
            != metadata.get("legal_jurisdiction")
            or payment_metadata.get("legal_acceptance_required")
            != metadata.get("legal_acceptance_required")
        ):
            raise HTTPException(status_code=409, detail="pagamento inicial não confirmado")
        _validate_checkout_legal_metadata(
            payment_metadata,
            package_code=package_code,
            package=package,
            currency=currency,
            commercial_price=commercial_price,
            auto_replenish=auto_replenish,
        )
        stripe_customer_id = str(
            stripe_object.get("customer") or payment_intent.get("customer") or ""
        )
        stripe_payment_method_id = str(payment_intent.get("payment_method") or "")
        if auto_replenish and (not stripe_customer_id or not stripe_payment_method_id):
            raise HTTPException(status_code=409, detail="método sem suporte a recarga")
        result = TENANT_STORE.apply_checkout_purchase(
            event_id=f"checkout:{checkout_session_id}", event_type=event_type,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            organization_id=organization_id, plan_code=str(package["plan_code"]),
            package_code=package_code, session_credits=int(package["sessions"]),
            amount_cents=int(commercial_price["total_amount_minor"]),
            currency=currency, stripe_customer_id=stripe_customer_id,
            stripe_payment_method_id=stripe_payment_method_id,
            terms_version=str(metadata.get("auto_replenish_terms_version") or ""),
            auto_replenish=auto_replenish,
        )
        return {"received": True, "handled": True, **result}

    recharge_id = str(metadata.get("recharge_id") or "")
    if metadata.get("froid_auto_recharge") != "true" or not recharge_id:
        return {"received": True, "handled": False}
    if event_type == "payment_intent.succeeded":
        result = TENANT_STORE.complete_auto_recharge(
            recharge_id=recharge_id,
            stripe_payment_intent_id=str(stripe_object.get("id") or ""),
            event_id=str(event.get("id") or ""), event_type=event_type,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            paid_amount_cents=int(
                stripe_object.get("amount_received")
                or stripe_object.get("amount") or 0
            ),
            paid_currency=str(stripe_object.get("currency") or "").lower(),
        )
        return {"received": True, "handled": True, **result}
    error = stripe_object.get("last_payment_error") if isinstance(stripe_object.get("last_payment_error"), dict) else {}
    TENANT_STORE.fail_auto_recharge(
        recharge_id=recharge_id, status="failed",
        failure_code=str(error.get("code") or "payment_failed"),
        stripe_payment_intent_id=str(stripe_object.get("id") or ""),
        event_id=str(event.get("id") or ""), event_type=event_type,
        payload_sha256=hashlib.sha256(payload).hexdigest(),
    )
    return {"received": True, "handled": True, "applied": False}


async def _run_automatic_recharge(organization_id: str) -> None:
    if FROID_V1_COMMERCE_RETIRED:
        LOGGER.warning("Recarga automatica V1 ignorada (comercio V1 aposentado): %s", organization_id)
        return
    recharge = None
    try:
        recharge = await asyncio.to_thread(
            TENANT_STORE.prepare_auto_recharge, organization_id=organization_id
        )
        if not recharge:
            return
        form = {
            "amount": str(recharge["amount_cents"]),
            "currency": recharge["currency"],
            "customer": recharge["stripe_customer_id"],
            "payment_method": recharge["stripe_payment_method_id"],
            "off_session": "true", "confirm": "true",
            "metadata[froid_auto_recharge]": "true",
            "metadata[recharge_id]": recharge["recharge_id"],
            "metadata[organization_id]": organization_id,
            "metadata[package_code]": recharge["package_code"],
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                "https://api.stripe.com/v1/payment_intents",
                headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}",
                         "Idempotency-Key": recharge["idempotency_key"]},
                data=form,
            )
        payment_intent = response.json()
        payment_intent_id = str(payment_intent.get("id") or "")
        if response.status_code < 400 and payment_intent.get("status") == "succeeded":
            await asyncio.to_thread(
                TENANT_STORE.complete_auto_recharge,
                recharge_id=recharge["recharge_id"],
                stripe_payment_intent_id=payment_intent_id,
                event_id=f"direct:{payment_intent_id}",
                event_type="payment_intent.succeeded.direct",
                payload_sha256=hashlib.sha256(response.content).hexdigest(),
                paid_amount_cents=int(
                    payment_intent.get("amount_received")
                    or payment_intent.get("amount") or 0
                ),
                paid_currency=str(payment_intent.get("currency") or "").lower(),
            )
            return
        error = payment_intent.get("error") if isinstance(payment_intent.get("error"), dict) else {}
        intent = error.get("payment_intent") if isinstance(error.get("payment_intent"), dict) else payment_intent
        requires_action = intent.get("status") in {"requires_action", "requires_confirmation"}
        await asyncio.to_thread(
            TENANT_STORE.fail_auto_recharge,
            recharge_id=recharge["recharge_id"],
            status="action_required" if requires_action else "failed",
            failure_code=str(error.get("code") or intent.get("status") or "payment_failed"),
            stripe_payment_intent_id=str(intent.get("id") or payment_intent_id),
        )
    except Exception as exc:
        LOGGER.exception("Automatic package recharge failed")
        if recharge:
            try:
                await asyncio.to_thread(
                    TENANT_STORE.fail_auto_recharge,
                    recharge_id=recharge["recharge_id"],
                    status="failed",
                    failure_code=f"transport_error:{type(exc).__name__}",
                )
            except Exception:
                LOGGER.exception("Unable to release failed automatic recharge")


@app.post("/api/subscriptions/recharge/retry")
async def retry_automatic_recharge(request: Request):
    _v1_commerce_retired_guard()
    context = _tenant_context_from_request(request)
    if context is None:
        raise HTTPException(status_code=409, detail="contexto organizacional ausente")
    if not ({"owner", "administrator"} & set(context.roles)):
        raise HTTPException(status_code=403, detail="papel sem permissão para recarga")
    await _run_automatic_recharge(context.organization_id)
    return {"status": "processed"}


@app.post("/api/billing/checkout")
async def create_billing_checkout(request: Request):
    _v1_commerce_retired_guard()
    if FROID_SUBSCRIPTIONS_REQUIRED:
        raise HTTPException(status_code=410, detail="checkout legado desativado")
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")

    body = await request.json()
    plan_id = str(body.get("plan_id") or "").strip()
    plan = FROID_ACCESS_PLANS.get(plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="plano FROID inválido")

    base_url = _public_app_base_url(body.get("base_url") or "")
    purchase_type = str(body.get("purchase_type") or "onboarding").strip().lower()
    return_path = "/settings" if purchase_type == "add_sessions" else "/dashboard"
    cancel_path = "/settings" if purchase_type == "add_sessions" else "/access/register"
    success_url = f"{base_url}/#{return_path}?checkout=success&plan={quote(plan_id)}&stripe_session_id={{CHECKOUT_SESSION_ID}}"
    cancel_url = f"{base_url}/#{cancel_path}?checkout=cancelled&plan={quote(plan_id)}"
    email = _normalize_email(user.get("email") or body.get("email") or "")
    contracted_sessions = max(
        1,
        min(10000, _local_int(body.get("contracted_sessions") or plan.get("session_credits") or 1)),
    )
    bonus_sessions = (contracted_sessions // 100) * 10
    total_sessions = contracted_sessions + bonus_sessions
    plan_currency = (
        _normalize_stripe_currency(body.get("currency"))
        or _normalize_stripe_currency(plan.get("currency"))
        or _normalize_stripe_currency(STRIPE_CURRENCY)
        or "usd"
    )
    unit_amount_cents = _plan_amount_for_currency(plan, plan_currency)
    package_total_cents = max(0, unit_amount_cents * contracted_sessions)
    checkout_description = (
        f"{plan['description']} "
        f"Sessoes contratadas: {contracted_sessions}. "
        f"Bonus: {bonus_sessions}. "
        f"Total liberado: {total_sessions}. "
        f"Valor por sessao: {_format_brl(unit_amount_cents, plan_currency)}."
    )

    def apply_local_credits() -> None:
        _apply_session_credit_purchase(
            email=email,
            plan_id=plan_id,
            purchase_type=purchase_type,
            contracted_sessions=contracted_sessions,
            bonus_sessions=bonus_sessions,
            total_sessions=total_sessions,
            unit_amount_cents=unit_amount_cents,
            package_total_cents=package_total_cents,
            status="paid_local" if package_total_cents <= 0 else "local_applied",
        )

    if not STRIPE_SECRET_KEY:
        if not FROID_ALLOW_LOCAL_BILLING_FALLBACK:
            raise HTTPException(
                status_code=503,
                detail="checkout indisponível: Stripe não configurado",
            )
        apply_local_credits()
        return {
            "status": "stripe_not_configured",
            "mode": "local_fallback",
            "checkout_url": success_url,
            "message": "STRIPE_SECRET_KEY nao configurada; usando redirecionamento local para testes.",
            "plan": {
                **plan,
                "amount_brl": _format_brl(package_total_cents, plan_currency),
                "contracted_sessions": contracted_sessions,
                "bonus_sessions": bonus_sessions,
                "total_sessions": total_sessions,
                "session_unit_amount_brl": _format_brl(unit_amount_cents, plan_currency),
            },
        }

    if package_total_cents <= 0:
        if not FROID_ALLOW_LOCAL_BILLING_FALLBACK:
            raise HTTPException(
                status_code=409,
                detail="plano sem cobrança disponível apenas em ambiente autorizado",
            )
        apply_local_credits()
        return {
            "status": "free_access",
            "mode": "local_success",
            "checkout_url": success_url,
            "message": "Plano gratuito liberado sem checkout Stripe.",
            "plan": {
                **plan,
                "amount_brl": _format_brl(package_total_cents, plan_currency),
                "contracted_sessions": contracted_sessions,
                "bonus_sessions": bonus_sessions,
                "total_sessions": total_sessions,
                "session_unit_amount_brl": _format_brl(unit_amount_cents, plan_currency),
            },
        }

    stripe_currency = plan_currency

    form = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": email or uuid.uuid4().hex,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": stripe_currency,
        "line_items[0][price_data][unit_amount]": str(package_total_cents),
        "line_items[0][price_data][product_data][name]": f"{plan['name']} - {total_sessions} sessoes",
        "line_items[0][price_data][product_data][description]": checkout_description,
        "metadata[plan_id]": plan_id,
        "metadata[purchase_type]": purchase_type,
        "metadata[session_credits]": str(total_sessions),
        "metadata[contracted_sessions]": str(contracted_sessions),
        "metadata[bonus_sessions]": str(bonus_sessions),
        "metadata[unit_amount_cents]": str(unit_amount_cents),
        "metadata[package_total_cents]": str(package_total_cents),
        "metadata[currency]": plan_currency,
        "metadata[professional_email]": email,
    }
    if email:
        form["customer_email"] = email

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                "https://api.stripe.com/v1/checkout/sessions",
                headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
                data=form,
            )
        data = response.json()
        if response.status_code >= 400:
            detail = data.get("error", {}).get("message") if isinstance(data, dict) else None
            raise HTTPException(
                status_code=502,
                detail=detail or "Falha ao criar checkout Stripe",
            )
        return {
            "status": "ok",
            "checkout_session_id": data.get("id"),
            "checkout_url": data.get("url"),
            "plan": {
                **plan,
                "amount_brl": _format_brl(package_total_cents, plan_currency),
                "contracted_sessions": contracted_sessions,
                "bonus_sessions": bonus_sessions,
                "total_sessions": total_sessions,
                "session_unit_amount_brl": _format_brl(unit_amount_cents, plan_currency),
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Erro Stripe: {exc}")


@app.post("/api/billing/confirm-checkout")
async def confirm_billing_checkout(request: Request):
    _v1_commerce_retired_guard()
    if FROID_SUBSCRIPTIONS_REQUIRED or not FROID_ALLOW_LOCAL_BILLING_FALLBACK:
        raise HTTPException(status_code=410, detail="confirmação legada desativada")
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=409, detail="Stripe não configurado")

    body = await request.json()
    checkout_session_id = str(body.get("checkout_session_id") or "").strip()
    if not checkout_session_id:
        raise HTTPException(status_code=400, detail="checkout_session_id obrigatório")

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(
            f"https://api.stripe.com/v1/checkout/sessions/{quote(checkout_session_id, safe='')}",
            headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
        )
    data = response.json()
    if response.status_code >= 400:
        detail = data.get("error", {}).get("message") if isinstance(data, dict) else None
        raise HTTPException(status_code=502, detail=detail or "Falha ao confirmar checkout Stripe")

    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    email = _normalize_email(metadata.get("professional_email") or data.get("customer_email") or "")
    current_email = _normalize_email(user.get("email") or "")
    if email != current_email:
        raise HTTPException(status_code=403, detail="checkout não pertence ao profissional autenticado")
    if data.get("payment_status") != "paid":
        raise HTTPException(status_code=409, detail="pagamento Stripe ainda não confirmado")

    plan_id = str(metadata.get("plan_id") or "")
    if plan_id not in FROID_ACCESS_PLANS:
        raise HTTPException(status_code=409, detail="plano Stripe não reconhecido")
    if max(0, _local_int(metadata.get("session_credits"))) <= 0:
        raise HTTPException(status_code=409, detail="checkout Stripe sem créditos válidos")

    credit_total = max(0, _local_int(metadata.get("session_credits")))
    context = _tenant_context_from_request(request)
    wallet_result = None
    if _shared_credit_mode_for(context.organization_id if context else "") == "enforce":
        if context is None:
            raise HTTPException(status_code=403, detail="contexto organizacional ausente")
        try:
            wallet_result = TENANT_STORE.apply_credit_event(
                organization_id=context.organization_id,
                membership_id=context.membership_id,
                actor_user_id=context.user_id,
                delta=credit_total,
                event_type="purchase",
                idempotency_key=f"stripe:{checkout_session_id}",
                metadata={"source": "stripe_checkout", "plan_id": metadata.get("plan_id")},
            )
        except Exception:
            LOGGER.exception("Shared wallet purchase failed")
            raise HTTPException(status_code=503, detail="falha ao creditar carteira organizacional")

    profile = _apply_session_credit_purchase(
        email=email,
        plan_id=str(metadata.get("plan_id") or ""),
        purchase_type=str(metadata.get("purchase_type") or body.get("purchase_type") or "add_sessions"),
        contracted_sessions=_local_int(metadata.get("contracted_sessions")),
        bonus_sessions=_local_int(metadata.get("bonus_sessions")),
        total_sessions=_local_int(metadata.get("session_credits")),
        unit_amount_cents=_local_int(metadata.get("unit_amount_cents")),
        package_total_cents=_local_int(metadata.get("package_total_cents")),
        status="paid",
        checkout_session_id=checkout_session_id,
    )
    if wallet_result and isinstance(profile, dict):
        profile["remaining_sessions"] = max(0, _local_int(wallet_result.get("balance")))
        PROFESSIONAL_PROFILES[email] = profile
        _save_identity_state()
    return {
        "status": "ok",
        "profile": profile,
        "access_status": _professional_access_status(email),
        "shared_wallet": wallet_result,
    }


@app.post("/api/froid-explica/query", response_model=FroidExplicaResponse)
async def froid_explica_query(payload: FroidExplicaQuery, request: Request):
    _require_professional_feature_access(request)
    # Comparacao com a carteira: injeta resumos autorizados (RLS aplicado) so
    # quando a pergunta e comparativa, minimizando exposicao de dados — e so
    # para os motores sem ferramentas. Com o Claude ativo, as ferramentas da
    # fase 4 entregam a carteira sob demanda, e o resumo fixo so repetia o
    # mesmo conteudo no prompt (revisao 20/10/2026, item 22). O custo: se o
    # Claude cair e a pergunta for ao Gemini/OpenAI, ela vai sem carteira.
    if not ANTHROPIC_API_KEY and _is_comparative_question(payload.query_text):
        current_patient_id = str(
            payload.patient_id
            or (payload.context or {}).get("patient_id")
            or ""
        )
        portfolio = await asyncio.to_thread(_build_portfolio_summary, request, current_patient_id)
        if portfolio:
            payload.context = {**(payload.context or {}), "portfolio_summary": portfolio}
    intent = _classify_froid_explica_intent(payload.query_text)
    if intent == "analytics":
        result = await _query_froid_analytics(payload)
    else:
        result = await _query_froid_knowledge(payload, request)
    result.result_text = _sanitize_reference_sections(result.result_text)
    result.citations = _scientific_citations(result.citations)
    # Qual motor respondeu, por pergunta. O painel apaga a assinatura do motor
    # antes de mostrar a resposta, entao este e o unico registro que sobra.
    LOGGER.info(
        "FROID Explica: intent=%s motor=%s sessao=%s",
        result.intent,
        result.engine_used,
        payload.session_id or "(sem sessao)",
    )
    return result


@app.post("/api/copilot/query", response_model=FroidExplicaResponse)
async def copilot_query_alias(payload: FroidExplicaQuery, request: Request):
    return await froid_explica_query(payload, request)


def _accessible_session_reports(
    request: Request, *, reveal_transcripts: bool = False
) -> tuple[list[dict], Any]:
    """Fonte unica de verdade para o RLS de relatorios: devolve os relatorios
    brutos que o solicitante pode ver e o contexto tenant, aplicando exatamente
    a mesma autorizacao (posse, organizacao e, em planos multiprofissionais, a
    decisao tenant que respeita os acessos definidos pelo administrador)."""
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    owner_email = _normalize_email(user.get("email") or "")
    context = _authorize_tenant_request(
        request, "organization.read", resource_type="session_report"
    )
    effective_mode = _tenant_authorization_mode_for(
        context.organization_id if context else ""
    )
    assigned_report_ids = (
        TENANT_STORE.accessible_legacy_report_ids(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
        if effective_mode == "enforce" and context
        else set()
    )
    # Politica definida pelo gestor da clinica. Falha de leitura devolve
    # 'restricted', entao um problema de infraestrutura nunca amplia acesso.
    clinic_wide_reports = bool(
        effective_mode == "enforce"
        and context
        and TENANT_STORE.report_visibility(
            organization_id=context.organization_id,
            membership_id=context.membership_id,
        )
        == "clinic_wide"
    )
    try:
        stored = _load_session_reports(
            reveal_transcripts=reveal_transcripts, strict=True
        )
    except SessionReportStoreUnavailable as erro:
        # 503, e nao uma lista vazia. Uma listagem vazia e uma AFIRMACAO —
        # "voce nao tem relatorio nenhum" — e o painel a exibe como tal. Falha
        # de leitura nao autoriza essa afirmacao.
        raise HTTPException(
            status_code=503,
            detail="acervo de relatorios temporariamente indisponivel",
        ) from erro
    reports = [
        report
        for report in stored.values()
        if isinstance(report, dict)
        and _report_within_context(report, owner_email, context)
        and (
            (
                effective_mode != "enforce"
                and _can_access_report(report, owner_email)
            )
            or (
                effective_mode == "enforce"
                and decide(
                    context,
                    "reports.read",
                    resource_organization_id=_report_organization_id(report),
                    assigned=str(
                        report.get("sessionId") or report.get("session_id") or ""
                    ) in assigned_report_ids,
                    owns_resource=_can_access_report(report, owner_email),
                    clinic_wide_reports=clinic_wide_reports,
                ).allowed
            )
        )
    ]
    if stored and not reports:
        # O acervo tem conteudo e esta pessoa nao ve nada. Pode ser legitimo
        # (conta nova numa clinica alheia), mas foi tambem exatamente a cara
        # do defeito que esta funcao passou meses produzindo. Sem esta linha,
        # a unica testemunha do sumico era o profissional olhando a tela.
        LOGGER.warning(
            "Listagem de relatorios vazia com acervo de %d: solicitante=%s "
            "organizacao=%s modo=%s",
            len(stored),
            owner_email or "(sem e-mail)",
            (context.organization_id if context else "(sem contexto)"),
            effective_mode,
        )
    return reports, context


@app.get("/api/session-reports")
async def list_session_reports(request: Request):
    # Preserva o comportamento original: a lista decripta transcricoes (True).
    accessible, context = _accessible_session_reports(request, reveal_transcripts=True)
    reports = [
        _report_for_api(_enrich_report_patient(report))
        for report in accessible
    ]
    reports.sort(
        key=lambda report: str(report.get("createdAt") or report.get("created_at") or ""),
        reverse=True,
    )
    _record_tenant_success(
        context,
        "report.list",
        "session_report",
        metadata={"result_count": len(reports)},
    )
    return {"reports": reports}


@app.post("/api/session-reports")
async def save_session_report(request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    owner_email = _normalize_email(user.get("email") or "")
    report = await request.json()
    report.pop("transcript_encrypted", None)
    report.pop("transcript_storage_locked", None)
    report.pop("transcript_storage_error", None)
    session_id = str(report.get("sessionId") or report.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="sessionId obrigatório")
    transcript = str(report.get("transcript") or "")
    if not transcript.strip():
        # Sessão sem nenhuma fala transcrita. A regra continua: sem
        # transcrição não se arquiva EM SILÊNCIO. Mas a recusa pura deixava o
        # profissional num laço sem saída no fim do atendimento (23/11/2026:
        # o serviço de transcrição falhou a sessão inteira, e cada "Encerrar"
        # devolvia o mesmo 422). A saída é declarar a ausência: o painel só
        # manda `transcriptUnavailable` depois de o profissional confirmar, com
        # o motivo apurado na sessão, e o relatório fica marcado — nunca uma
        # transcrição vazia que se passe por sessão sem fala.
        motivo = str(report.get("transcriptUnavailableReason") or "").strip()
        if report.get("transcriptUnavailable") is not True or not motivo:
            raise HTTPException(
                status_code=422,
                detail="transcrição integral obrigatória para arquivar a sessão",
            )
        report["transcript"] = ""
        report["transcriptUnavailable"] = True
        report["transcriptUnavailableReason"] = motivo[:500]
        LOGGER.warning(
            "Sessao %s arquivada sem transcricao, por confirmacao do profissional: %s",
            session_id,
            motivo[:200],
        )
    else:
        # Com transcrição, a marca de ausência não pode viajar junto.
        report.pop("transcriptUnavailable", None)
        report.pop("transcriptUnavailableReason", None)
    if len(transcript) > 2_000_000:
        raise HTTPException(status_code=413, detail="transcrição excede o limite seguro")
    context = _authorize_tenant_request(
        request,
        "reports.write",
        resource_type="session_report",
        resource_id=session_id,
    )
    # A pergunta que FALTAVA aqui: esta sessão foi criada por quem está
    # mandando? Sem ela, o recorte por organização era a única guarda — e num
    # atendimento real de 20/09/2026 ele devolveria 409 no fim da consulta, com
    # o relatório pronto e a organização ativa do login divergindo da que
    # carimbou a sessão. Tentar de novo daria o mesmo 409: não havia saída.
    #
    # A correção é ACRESCENTAR, e não remover. Quem criou, grava; quem não
    # criou continua exatamente sob a regra de antes, e ninguém passa a
    # alcançar o que não alcançava.
    #
    # Do lado da LEITURA esta regra já existe desde a correção de
    # `_report_within_context`: "a autoria vence a organização corrente [...], o
    # prontuário é de quem o escreveu, e trocar de organização não transfere a
    # autoria de nada". A gravação tinha ficado para trás.
    #
    # Sessão sem dono registrado (anterior a este controle) cai no recorte, como
    # antes: `SESSION_OWNERS.get` devolve "" e "" nunca é um e-mail.
    e_o_autor_da_sessao = (
        _normalize_email(SESSION_OWNERS.get(session_id) or "") == owner_email
        and bool(owner_email)
    )
    if not e_o_autor_da_sessao and not _session_matches_context(session_id, context):
        raise HTTPException(status_code=409, detail="sessão pertence a outra organização")
    report["professionalEmail"] = owner_email
    if context:
        report["organizationId"] = context.organization_id
    report["professional"] = {
        **(report.get("professional") if isinstance(report.get("professional"), dict) else {}),
        "email": owner_email,
        "name": user.get("name") or owner_email,
    }
    report = _enrich_report_patient(report)
    report = _attach_metrics_analysis(report)
    reports = _load_session_reports()
    is_new_report = session_id not in reports
    if not is_new_report:
        existing_report = reports[session_id]
        if (
            context
            and _report_organization_id(existing_report) != context.organization_id
        ):
            raise HTTPException(status_code=403, detail="relatório pertence a outra organização")
        _authorize_tenant_request(
            request,
            "reports.update",
            resource_type="session_report",
            resource_id=session_id,
            resource_organization_id=_report_organization_id(existing_report),
            owns_resource=_can_access_report(existing_report, owner_email),
        )
    if context and not SESSION_ORGANIZATIONS.get(session_id):
        SESSION_ORGANIZATIONS[session_id] = context.organization_id
        _save_identity_state()
    # Relatorio cuja cobranca V2 falhou antes e cobrado de novo nesta gravacao
    # (a cobranca e idempotente por session_id; a que falhou nao gravou nada).
    cobranca_pendente = (
        not is_new_report
        and str((reports.get(session_id) or {}).get("credit_charge") or "") == "falhou"
    )
    if cobranca_pendente:
        report["credit_charge"] = "falhou"
    reports[session_id] = report
    _save_session_reports(reports)
    try:
        access_status = (
            _consume_session_credit(context, owner_email, session_id)
            if is_new_report or cobranca_pendente
            else _professional_access_status(owner_email)
        )
        estado_cobranca = str((access_status or {}).get("credit_charge") or "")
        if estado_cobranca and report.get("credit_charge") != estado_cobranca:
            report["credit_charge"] = estado_cobranca
            reports[session_id] = report
            _save_session_reports(reports)
    except HTTPException:
        # O registro clinico NUNCA e descartado por falha de cobranca ou de
        # infraestrutura. Antes, um 402/503 aqui apagava o relatorio de uma
        # sessao ja realizada; agora ele permanece salvo e a falha e sinalizada
        # para acerto posterior. A idempotencia por session_id garante que uma
        # nova tentativa do cliente nao cobre a sessao duas vezes.
        LOGGER.exception(
            "Falha ao consumir crédito da sessão %s; relatório clínico preservado.",
            session_id,
        )
        raise
    _record_tenant_success(
        context,
        "report.create" if is_new_report else "report.update",
        "session_report",
        session_id,
    )
    # Fora do laco de eventos. A gravacao abre o DuckDB, confere o esquema e
    # grava dezenas de linhas — meio segundo em que, sincrona, nenhum tique de
    # sessao AO VIVO de outro profissional era atendido (um worker so). A
    # funcao engole toda excecao e registra quarentena; esperar por ela
    # preserva a garantia de que a quarentena existe antes da resposta.
    await asyncio.to_thread(_append_anonymous_datamart_row, report)
    return {
        "status": "ok",
        "session_id": session_id,
        "metrics_analysis": report.get("metricsAnalysis"),
        "metrics_analysis_error": report.get("metricsAnalysisError"),
        "access_status": access_status,
    }


@app.post("/api/session-reports/{session_id}/clinical-notes", status_code=201)
async def add_session_clinical_note(
    session_id: str, payload: ClinicalNoteCreate, request: Request
):
    user = _require_current_user(request)
    owner_email = _normalize_email(user.get("email") or "")
    reports = _load_session_reports()
    report = reports.get(session_id)
    if not isinstance(report, dict):
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    context = _authorize_tenant_request(
        request,
        "reports.update",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(report),
        owns_resource=_can_access_report(report, owner_email),
    )
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Observação vazia")
    note = {
        "id": str(uuid.uuid4()),
        "text": text,
        "timestamp": int(time.time() * 1000),
        "professional_email": owner_email,
    }
    notes = list(report.get("clinicalNotes") or [])
    notes.append(note)
    report["clinicalNotes"] = notes[-500:]
    reports[session_id] = report
    _save_session_reports(reports)
    _record_tenant_success(
        context,
        "report.clinical_note.create",
        "session_report",
        session_id,
        metadata={"clinical_note_id": note["id"]},
    )
    return {"status": "created", "note": note}


@app.put("/api/session-reports/{session_id}/patient-release")
async def set_session_report_patient_release(session_id: str, request: Request):
    """Libera ou retém, para o paciente, o relatório de UMA sessão.

    Nada chega ao paciente sem este ato. O profissional compõe o documento
    marcando os blocos que entram e libera; enquanto não liberar, a sessão não
    aparece na área dele. Revogar é o mesmo endpoint com released=false — e o
    relatório some da área na hora, porque o portão é lido a cada requisição e
    não gravado numa cópia.

    O documento do PROFISSIONAL não passa por aqui: ele sai sempre completo.
    Este endpoint só descreve o que o paciente recebe.
    """
    user = _require_current_user(request)
    owner_email = _normalize_email(user.get("email") or "")
    reports = _load_session_reports()
    report = reports.get(session_id)
    if not isinstance(report, dict):
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    context = _authorize_tenant_request(
        request,
        "reports.update",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(report),
        owns_resource=_can_access_report(report, owner_email),
    )

    body = await request.json()
    released = bool(body.get("released"))
    items = _normalize_patient_report_items(body.get("items"))
    if released and not items:
        raise HTTPException(
            status_code=400,
            detail="Selecione ao menos um item para compor o relatório do paciente",
        )

    now = datetime.now(timezone.utc).isoformat()
    # O texto redigido vive no estado da tela do profissional e não era gravado
    # em lugar nenhum. Sem congelá-lo aqui, a cópia que o paciente baixa no
    # portal sairia com a seção "Anotações do seu profissional" em branco — o
    # portal não tem, e não deve ter, acesso à área de trabalho do profissional.
    # Congelado no ato da liberação, e não lido depois: o paciente recebe o
    # texto que foi liberado, não uma versão que mudou desde então.
    report["patientRelease"] = {
        "released": released,
        "items": items,
        "releasedAt": now if released else "",
        "releasedBy": owner_email if released else "",
        "notes": _safe_str(body.get("descriptiveText"), 20000) if released else "",
    }
    reports[session_id] = report
    _save_session_reports(reports)
    _record_tenant_success(
        context,
        "report.patient_release.update" if released else "report.patient_release.revoke",
        "session_report",
        session_id,
        metadata={"released": released, "items": items},
    )
    return {"status": "ok", "patientRelease": report["patientRelease"]}


@app.get("/api/patients/{patient_id}/results-access")
async def get_patient_results_access(patient_id: str, request: Request):
    """Estado atual da permissão, para a ficha do paciente desenhar a chave.

    Existe separado do PUT porque a ficha precisa saber o estado ANTES de o
    profissional mexer em nada — uma chave que nasce sempre no mesmo lugar,
    independente do que está gravado, mente sobre o que está valendo.
    """
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    owner_email = _normalize_email(user.get("email") or "")
    patient = PATIENTS.get(patient_id)
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Paciente não encontrado")
    if not _professional_linked_to_patient(owner_email, patient_id):
        raise HTTPException(status_code=403, detail="Paciente não vinculado a este profissional")
    return {
        "patient_id": patient_id,
        "portal_results_enabled": _patient_results_enabled(patient),
        # Quem nunca teve o campo definido conta como habilitado, por
        # compatibilidade. A ficha diz isso em vez de deixar parecer escolha.
        "explicit": patient.get("portal_results_enabled") is not None,
    }


@app.put("/api/patients/{patient_id}/results-access")
async def set_patient_results_access(patient_id: str, request: Request):
    """Liga ou desliga o acesso do paciente aos próprios resultados.

    Mesma decisão tomada no convite, disponível depois na ficha — porque a
    escolha muda com o caso clínico, e obrigar o profissional a acertar no ato
    do convite transformaria uma decisão reversível em definitiva.

    DESLIGAR NÃO FECHA O PORTAL. O paciente continua entrando, vendo os próprios
    dados cadastrais e exercendo os direitos de titular; o que ele deixa de ver
    são sessões e relatórios. Fechar o portal inteiro removeria o canal pelo qual
    a LGPD é atendida, e isso não é escolha de produto.
    """
    user = _require_current_user(request)
    _require_professional_feature_access(request)
    owner_email = _normalize_email(user.get("email") or "")

    patient = PATIENTS.get(patient_id)
    if not isinstance(patient, dict):
        raise HTTPException(status_code=404, detail="Paciente não encontrado")

    if not _professional_linked_to_patient(owner_email, patient_id):
        raise HTTPException(status_code=403, detail="Paciente não vinculado a este profissional")

    body = await request.json()
    enabled = bool(body.get("enabled"))
    patient["portal_results_enabled"] = enabled
    patient["updated_at"] = datetime.now(timezone.utc).isoformat()
    PATIENTS[patient_id] = patient
    # _persist_state() nao existe e nunca existiu: a chamada entrou assim e o
    # endpoint respondia 500 depois de ja ter mudado PATIENTS em memoria. O
    # profissional via erro, a liberacao valia ate o proximo restart, e o
    # paciente do outro lado nao entendia por que o acesso ia e voltava.
    _save_identity_state()
    return {"status": "ok", "patient_id": patient_id, "portal_results_enabled": enabled}


@app.get("/api/session-reports/{session_id}/patient-release")
async def get_session_report_patient_release(session_id: str, request: Request):
    """Estado de liberação da sessão, e o catálogo de itens que a tela desenha.

    O catálogo vem do servidor de propósito: é a mesma tupla que filtra o
    documento, então a tela não pode oferecer um item que o filtro desconhece.
    """
    user = _require_current_user(request)
    owner_email = _normalize_email(user.get("email") or "")
    reports = _load_session_reports()
    report = reports.get(session_id)
    if not isinstance(report, dict):
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    _authorize_tenant_request(
        request,
        "reports.read",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(report),
        owns_resource=_can_access_report(report, owner_email),
    )
    patient = _patient_record_for_report(report)
    return {
        "patientRelease": _report_patient_release(report),
        "catalog": [{"key": key, "label": label} for key, label in PATIENT_REPORT_ITEMS],
        "patientResultsEnabled": _patient_results_enabled(patient),
        "patientId": str((patient or {}).get("id") or ""),
    }


@app.get("/api/session-reports/{session_id}/metrics")
async def get_session_report_metrics(session_id: str, request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    report = _load_session_reports().get(session_id)
    if not report:
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    request_context = _tenant_context_from_request(request)
    if not _report_within_context(
        report, _normalize_email(user.get("email") or ""), request_context
    ):
        raise HTTPException(status_code=403, detail="relatório pertence a outra organização")
    assigned_report_ids = (
        TENANT_STORE.accessible_legacy_report_ids(
            organization_id=request_context.organization_id,
            membership_id=request_context.membership_id,
        )
        if request_context else set()
    )
    context = _authorize_tenant_request(
        request,
        "reports.read",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(report),
        assigned=session_id in assigned_report_ids,
        owns_resource=_can_access_report(report, user.get("email") or ""),
        context_override=request_context,
    )
    if not _can_access_report(report, user.get("email") or ""):
        if _tenant_authorization_mode_for(_report_organization_id(report)) != "enforce":
            raise HTTPException(status_code=403, detail="Relatório pertence a outro profissional")
    report = _enrich_report_patient(report)
    if not report.get("metricsAnalysis"):
        report = _attach_metrics_analysis(report)
    if report.get("metricsAnalysisError") and not report.get("metricsAnalysis"):
        raise HTTPException(status_code=500, detail=report["metricsAnalysisError"])
    _record_tenant_success(context, "report.metrics.read", "session_report", session_id)
    return report.get("metricsAnalysis")


@app.get("/api/session-reports/{session_id}")
async def get_session_report(session_id: str, request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    report = _load_session_reports().get(session_id)
    if not report:
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    request_context = _tenant_context_from_request(request)
    if not _report_within_context(
        report, _normalize_email(user.get("email") or ""), request_context
    ):
        raise HTTPException(status_code=403, detail="relatório pertence a outra organização")
    assigned_report_ids = (
        TENANT_STORE.accessible_legacy_report_ids(
            organization_id=request_context.organization_id,
            membership_id=request_context.membership_id,
        )
        if request_context else set()
    )
    context = _authorize_tenant_request(
        request,
        "reports.read",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(report),
        assigned=session_id in assigned_report_ids,
        owns_resource=_can_access_report(report, user.get("email") or ""),
        context_override=request_context,
    )
    if not _can_access_report(report, user.get("email") or ""):
        if _tenant_authorization_mode_for(_report_organization_id(report)) != "enforce":
            raise HTTPException(status_code=403, detail="Relatório pertence a outro profissional")
    report = _enrich_report_patient(report)
    if not report.get("metricsAnalysis"):
        report = _attach_metrics_analysis(report)
    _record_tenant_success(context, "report.read", "session_report", session_id)
    return _report_for_api(report)


@app.delete("/api/session-reports/{session_id}")
async def delete_session_report(session_id: str, request: Request):
    user = _current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="não autenticado")
    reports = _load_session_reports()
    if session_id not in reports:
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    request_context = _tenant_context_from_request(request)
    if not _report_within_context(
        reports[session_id], _normalize_email(user.get("email") or ""), request_context
    ):
        raise HTTPException(status_code=403, detail="relatório pertence a outra organização")
    context = _authorize_tenant_request(
        request,
        "reports.delete",
        resource_type="session_report",
        resource_id=session_id,
        resource_organization_id=_report_organization_id(reports[session_id]),
        owns_resource=_can_access_report(reports[session_id], user.get("email") or ""),
        context_override=request_context,
    )
    if not _can_access_report(reports[session_id], user.get("email") or ""):
        if _tenant_authorization_mode_for(
            _report_organization_id(reports[session_id])
        ) != "enforce":
            raise HTTPException(status_code=403, detail="Relatório pertence a outro profissional")
    del reports[session_id]
    _save_session_reports(reports)
    if context:
        try:
            TENANT_STORE.mark_mirrored_report_deleted(
                organization_id=context.organization_id,
                session_id=session_id,
            )
        except Exception:
            LOGGER.exception("Unable to delete mirrored session report")
    _record_tenant_success(context, "report.delete", "session_report", session_id)
    return {
        "status": "deleted",
        "session_id": session_id,
        "note": "Relatorio identificado removido. Registros anonimizados agregados nao contem PII.",
    }


@app.post("/api/insights")
async def insights_proxy(request: Request):
    _require_professional_feature_access(request)
    try:
        body = await request.json()
        raw_messages = body.get("messages") if isinstance(body, dict) else []
        if not isinstance(raw_messages, list):
            raise HTTPException(status_code=400, detail="mensagens inválidas")
        messages = []
        total_chars = 0
        for item in raw_messages[-20:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "user").strip().lower()
            if role not in {"system", "user", "assistant"}:
                continue
            content = str(item.get("content") or "")[:12_000]
            total_chars += len(content)
            if total_chars > 50_000:
                raise HTTPException(status_code=413, detail="contexto de insights muito extenso")
            messages.append({"role": role, "content": content})
        if not OPENAI_API_KEY:
            fallback = messages[-1]["content"] if messages else "Sem resposta."
            return {"choices": [{"message": {"content": f"[FROID-IA local] {fallback}"}}]}
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
                json={"model": OPENAI_MODEL, "messages": messages, "temperature": 0.4, "max_tokens": 700}
            )
            if r.status_code >= 400:
                raise RuntimeError(f"OpenAI insights status {r.status_code}")
            return r.json()
    except HTTPException:
        raise
    except Exception:
        LOGGER.exception("FROID insights request failed")
        raise HTTPException(status_code=502, detail="Falha ao processar insights")

@app.get("/api/knowledge")
async def knowledge_base(request: Request, q: str = ""):
    _require_professional_feature_access(request)
    results = []
    qlower = q.lower()
    for k, v in KNOWLEDGE_BASE.items():
        if qlower in k or qlower in v.lower() or not q:
            results.append({"source": k, "content": v})
    return {"query": q, "results": results}

@app.post("/api/transcribe")
async def transcribe_audio(request: Request):
    """Endpoint de transcrição vocal com fallback local para uso clínico e testes."""
    _require_professional_feature_access(request)
    body = await request.json()
    fallback_text = body.get("fallback_text") or body.get("text") or ""
    audio_bytes = _decode_audio_bytes(body)
    if audio_bytes and len(audio_bytes) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="segmento de áudio excede 25 MB")
    filename = _audio_filename(body)
    spoken_language = normalize_session_locale(body.get("spoken_language"))
    prompt = transcription_prompt(
        spoken_language,
        body.get("previous_context"),
    )
    started_at = time.perf_counter()
    try:
        transcript, error = await _transcribe_with_openai(
            audio_bytes,
            fallback_text,
            filename,
            prompt,
            spoken_language,
        )
    except Exception:
        LOGGER.exception("FROID transcription provider failure")
        transcript, error = fallback_text, "serviço de transcrição indisponível"
    latency_ms = round((time.perf_counter() - started_at) * 1000, 2)
    provider = (
        f"openai-{OPENAI_TRANSCRIBE_MODEL}"
        if OPENAI_API_KEY and audio_bytes and not error
        else "local-fallback"
    )
    status = "ok" if transcript and not error else "empty" if not error else "error"
    AUDIT_LOGGER.info(
        json.dumps(
            {
                "event": "froid.transcription",
                "session_id": str(body.get("session_id") or ""),
                "status": status,
                "provider": provider,
                "spoken_language": spoken_language,
                "audio_bytes": len(audio_bytes or b""),
                "latency_ms": latency_ms,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    return {
        "status": status,
        "text": transcript or fallback_text,
        "provider": provider,
        "model": OPENAI_TRANSCRIBE_MODEL,
        "spoken_language": spoken_language,
        "filename": filename,
        "latency_ms": latency_ms,
        "audio_bytes": len(audio_bytes or b""),
        "error": error,
    }

@app.post("/api/session-summary")
async def session_summary(request: Request):
    _require_professional_feature_access(request)
    body = await request.json()
    transcript = str(body.get("transcript") or "").strip()
    start_minute = int(body.get("start_minute") or 0)
    end_minute = int(body.get("end_minute") or start_minute + 10)
    spoken_language = normalize_session_locale(body.get("spoken_language"))
    analysis_language = normalize_session_locale(
        body.get("analysis_language"), spoken_language
    )
    output_locale = normalize_session_locale(
        body.get("report_locale"), analysis_language
    )
    output_language = session_language(output_locale)

    if not transcript:
        return {
            "status": "empty",
            "theme": output_language.no_speech_theme,
            "summary": output_language.no_speech_summary,
            "start_minute": start_minute,
            "end_minute": end_minute,
            "model": OPENAI_MODEL,
            "spoken_language": spoken_language,
            "analysis_language": analysis_language,
            "report_locale": output_locale,
            "summary_locale": output_locale,
        }

    fallback = {
        "status": "fallback",
        "theme": output_language.pending_theme,
        "summary": _limit_words(transcript, 80),
        "start_minute": start_minute,
        "end_minute": end_minute,
        "model": OPENAI_MODEL,
        "spoken_language": spoken_language,
        "analysis_language": analysis_language,
        "report_locale": output_locale,
        "summary_locale": spoken_language,
    }

    if not OPENAI_API_KEY:
        return fallback

    prompt = summary_prompt(transcript, start_minute, end_minute, output_locale)

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": OPENAI_MODEL,
                    "messages": [
                        {
                            "role": "system",
                            "content": summary_system_prompt(output_locale),
                        },
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.2,
                    "max_tokens": 520,
                    "response_format": {"type": "json_object"},
                },
            )
        response.raise_for_status()
        data = response.json()
        content = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        parsed = _parse_json_object(content)
        theme = _limit_words(str(parsed.get("theme") or fallback["theme"]).strip(), 6)
        summary_text = str(parsed.get("summary") or fallback["summary"]).strip()
        return {
            "status": "ok",
            "theme": theme,
            "summary": _limit_words(summary_text, 80),
            "start_minute": start_minute,
            "end_minute": end_minute,
            "model": OPENAI_MODEL,
            "spoken_language": spoken_language,
            "analysis_language": analysis_language,
            "report_locale": output_locale,
            "summary_locale": output_locale,
        }
    except Exception:
        return fallback


# --- Psique V2 Fase 2B: cobrança Stripe TEST, desligada por padrão. ---------
# Ligar exige decisão explícita do operador via Compose; com a flag desligada,
# nenhuma rota V2 de cobrança existe e o fluxo público permanece V1.
FROID_PSIQUE_V2_BILLING_ENABLED = (
    os.getenv("FROID_PSIQUE_V2_BILLING_ENABLED", "false").strip().lower() == "true"
)

if FROID_PSIQUE_V2_BILLING_ENABLED:
    from psique_api import build_psique_v2_billing_router
    from psique_billing import BillingError, PsiqueBilling, StripeTestClient
    from psique_license import PsiqueLicense
    from psique_rbac import PsiqueRbac
    from psique_scheduling import PsiqueScheduling
    from psique_credits import CreditError, PsiqueCredits
    from psique_identity import EvidenceError, TrialKeyring
    import psique_pricing as _psique_pricing

    _psique_billing_instance: Optional["PsiqueBilling"] = None

    def _psique_billing_provider() -> "PsiqueBilling":
        global _psique_billing_instance
        if _psique_billing_instance is None:
            # Modo por decisão explícita do operador (Fase 6): "live" exige
            # a credencial e o segredo de webhook LIVE; qualquer outra coisa
            # permanece TEST. A chave ainda precisa conferir com a intenção
            # (StripeTestClient recusa prefixo do modo oposto).
            modo_live = (os.getenv("FROID_PSIQUE_STRIPE_MODE", "test")
                         .strip().lower() == "live")
            if modo_live:
                key = os.getenv("FROID_PSIQUE_STRIPE_LIVE_SECRET_KEY", "").strip()
                webhook_secret = os.getenv("FROID_PSIQUE_STRIPE_LIVE_WEBHOOK_SECRET", "").strip()
            else:
                key = os.getenv("FROID_PSIQUE_STRIPE_TEST_SECRET_KEY", "").strip()
                webhook_secret = os.getenv("FROID_PSIQUE_STRIPE_TEST_WEBHOOK_SECRET", "").strip()
            runtime_dsn = os.getenv("FROID_RUNTIME_DATABASE_URL", "").strip()
            if not key or not webhook_secret or not runtime_dsn:
                # Falha fechada e nomeada: flag ligada sem credencial do modo,
                # segredo de webhook ou DSN restrito não atende em silêncio.
                raise BillingError("PSIQUE_V2_BILLING_CONFIG_REQUIRED")
            client = StripeTestClient(key, live=modo_live)
            account_id = client.account()["id"]
            catalog = _psique_pricing.load_config()
            base = os.getenv("FROID_PUBLIC_URL", "http://localhost:5173").rstrip("/")
            import psycopg as _psycopg

            _psique_billing_instance = PsiqueBilling(
                lambda: _psycopg.connect(runtime_dsn, autocommit=True, connect_timeout=10),
                stripe_client=client,
                webhook_secret=webhook_secret,
                account_id=account_id,
                pricing_version=catalog["version"],
                success_url=base + "/app/#/psique/compra/confirmacao?session_id={CHECKOUT_SESSION_ID}",
                cancel_url=base + "/app/#/psique/compra/cancelada",
            )
        return _psique_billing_instance

    _psique_license_instance: Optional["PsiqueLicense"] = None

    def _psique_license_provider() -> "PsiqueLicense":
        global _psique_license_instance
        if _psique_license_instance is None:
            billing = _psique_billing_provider()
            def _email_de_faturamento(_contexto) -> str:
                # Fonte definida pelo proprietario em 01/10/2026:
                # froid@froid.com.br via FROID_PSIQUE_BILLING_EMAIL no
                # ambiente. Vazio = criacao de assinatura falha fechada.
                return os.getenv("FROID_PSIQUE_BILLING_EMAIL", "").strip()

            _psique_license_instance = PsiqueLicense(
                billing._connect,  # noqa: SLF001 -- mesma familia de servicos V2
                stripe_client=billing._stripe,  # noqa: SLF001
                account_id=billing._account_id,  # noqa: SLF001
                billing_email_resolver=_email_de_faturamento,
            )
        return _psique_license_instance

    _psique_rbac_instance: Optional["PsiqueRbac"] = None

    def _psique_rbac_provider() -> "PsiqueRbac":
        global _psique_rbac_instance
        if _psique_rbac_instance is None:
            _psique_rbac_instance = PsiqueRbac(_psique_billing_provider()._connect)  # noqa: SLF001 -- mesma familia
        return _psique_rbac_instance

    _psique_scheduling_instance: Optional["PsiqueScheduling"] = None

    def _psique_scheduling_provider() -> "PsiqueScheduling":
        global _psique_scheduling_instance
        if _psique_scheduling_instance is None:
            _psique_scheduling_instance = PsiqueScheduling(
                _psique_billing_provider()._connect)  # noqa: SLF001 -- mesma familia
        return _psique_scheduling_instance

    _psique_wallet_instance: Optional["PsiqueCredits"] = None

    def _psique_pricing_payload(currency: str = "brl") -> dict:
        # Multimoeda: a moeda ja chega resolvida pela rota (idioma da pagina
        # publica ou mercado do cadastro); a tabela e derivada do JSON BRL.
        return _psique_pricing.public_catalog(_psique_pricing.load_config(currency=currency))

    def _psique_moeda_do_profissional(request: Request) -> Optional[str]:
        """Multimoeda (07/10/2026): a moeda do painel e a do MERCADO escolhido
        no cadastro (legal_jurisdiction, normalizada para BR/US/ES/FR), a
        mesma que decide os documentos juridicos — nunca o idioma do
        navegador. Sem sessao ou sem perfil, None (a rota cai em BRL)."""
        user = _current_user_from_request(request)
        if not user:
            return None
        email = _normalize_email(user.get("email") or "")
        profile = PROFESSIONAL_PROFILES.get(email) or {}
        if not profile:
            return None
        jurisdiction = _normalize_legal_jurisdiction(
            profile.get("legal_jurisdiction")
            or (profile.get("profile_fields") or {}).get("country")
            or "BR"
        )
        return _psique_pricing.currency_for_jurisdiction(jurisdiction)

    def _psique_wallet_provider() -> "PsiqueCredits":
        global _psique_wallet_instance
        if _psique_wallet_instance is None:
            def _sem_provedor(*_args, **_kwargs):
                # A rota de carteira so le saldo; concessao de Trial e fonte
                # tem provedores proprios na ativacao e falham fechado aqui.
                raise EvidenceError("PROVIDER_NOT_WIRED_FOR_WALLET_ROUTE")

            _psique_wallet_instance = PsiqueCredits(
                _psique_billing_provider()._connect,  # noqa: SLF001 -- mesma familia
                identity_loader=_sem_provedor, material_loader=_sem_provedor,
                keyring=TrialKeyring({"wallet-route": b"0" * 32}, "wallet-route"),
            )
        return _psique_wallet_instance

    _psique_session_charger_instance: Optional["PsiqueCredits"] = None

    def _psique_session_charger() -> "PsiqueCredits":
        """Servico dedicado a cobrar a sessao atendida (Fase 7.2).

        Usa SO o DSN restrito de runtime — nao constroi o provedor de
        faturamento nem fala com o Stripe, para que uma indisponibilidade de
        pagamento jamais afete o registro clinico. A fabrica de conexao e
        preguicosa (so conecta na cobranca); os loaders de identidade/material
        nunca sao chamados pela cobranca de sessao e falham fechado se o forem.
        """
        global _psique_session_charger_instance
        if _psique_session_charger_instance is None:
            runtime_dsn = os.getenv("FROID_RUNTIME_DATABASE_URL", "").strip()
            if not runtime_dsn:
                raise CreditError("PSIQUE_V2_RUNTIME_DSN_REQUIRED")
            import psycopg as _psycopg

            def _loader_nao_usado(*_args, **_kwargs):
                raise EvidenceError("LOADER_NOT_USED_BY_SESSION_CHARGE")

            _psique_session_charger_instance = PsiqueCredits(
                lambda: _psycopg.connect(runtime_dsn, autocommit=True, connect_timeout=10),
                identity_loader=_loader_nao_usado, material_loader=_loader_nao_usado,
                keyring=TrialKeyring({"session-charge": b"0" * 32}, "session-charge"),
            )
        return _psique_session_charger_instance

    def _psique_v2_billing_context(request: Request):
        context = _tenant_context_from_request(request)
        if context is None:
            raise HTTPException(status_code=401, detail="AUTHENTICATION_REQUIRED")
        return context

    app.include_router(
        build_psique_v2_billing_router(
            _psique_billing_provider, _psique_v2_billing_context,
            license_provider=_psique_license_provider,
            rbac_provider=_psique_rbac_provider,
            scheduling_provider=_psique_scheduling_provider,
            pricing_provider=_psique_pricing_payload,
            wallet_provider=_psique_wallet_provider,
            currency_resolver=_psique_moeda_do_profissional,
        )
    )
