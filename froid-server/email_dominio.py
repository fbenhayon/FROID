"""O domínio do e-mail recebe mensagens? Checagem do formulário do kit NR-1.

Origem, 02/12/2026: um CEO pediu o kit e digitou o domínio terminando em
".com.be" em vez de ".com.br". O site disse "enviamos", o e-mail não tinha para
onde ir, e o pedido só foi achado porque o dono perguntou. O formulário agora
consulta o DNS antes de gravar e, quando o domínio não recebe e-mail, pede a
correção na hora — sugerindo a mais provável quando ela recebe.

Regras (RFC 5321 §5.1 e RFC 7505):
- registro MX com servidor: recebe;
- MX nulo (".") declarado pelo próprio domínio: NÃO recebe;
- sem MX, mas com A/AAAA: recebe (MX implícito);
- domínio inexistente (NXDOMAIN) ou sem MX/A/AAAA: NÃO recebe.

Falha da consulta (tempo esgotado, resolvedor fora do ar) não recusa ninguém:
o resultado é "não verificado", e quem chama registra no log. Recusar um
cliente porque o NOSSO DNS falhou seria pior que o erro que isto previne.

A consulta é injetável (`consultar`) para os testes não dependerem de rede.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Optional

# Medido em produção, 02/12/2026: a consulta típica leva menos de 0,5 s, mas o
# primeiro acesso a um domínio pode passar de 3 s (foi o caso do próprio
# domínio de origem, na Locaweb). Por isso 4 s e UMA nova tentativa só quando
# o tempo esgota — no pior caso, cerca de 8 s de espera no formulário.
TEMPO_LIMITE_SEGUNDOS = 4.0
TENTATIVAS = 2

# Erros de digitação comuns no fim do domínio -> o que provavelmente se quis.
# Só viram sugestão se o domínio corrigido de fato receber e-mail.
TERMINACOES_TROCADAS: tuple[tuple[str, str], ...] = (
    (".com.be", ".com.br"), (".com.bt", ".com.br"), (".com.rb", ".com.br"),
    (".com.vr", ".com.br"), (".com.nr", ".com.br"), (".com.b", ".com.br"),
    (".con.br", ".com.br"), (".cpm.br", ".com.br"), (".comb.br", ".com.br"),
    (".combr", ".com.br"), (".com.bre", ".com.br"),
    (".con", ".com"), (".cpm", ".com"), (".comm", ".com"), (".coom", ".com"),
)


class Inexistente(Exception):
    """O domínio não existe (NXDOMAIN)."""


class SemResposta(Exception):
    """O domínio existe, mas não tem registro deste tipo."""


class Indisponivel(Exception):
    """A consulta não pôde ser feita agora."""


@dataclass(frozen=True)
class Verificacao:
    dominio: str
    recebe: Optional[bool]  # None = não foi possível verificar
    sugestao: str = ""  # e-mail corrigido, quando houver um que recebe


def checagem_ligada() -> bool:
    """FROID_CHECAGEM_DOMINIO_EMAIL=0 desliga (testes com domínios fictícios)."""
    return os.getenv("FROID_CHECAGEM_DOMINIO_EMAIL", "1").strip() not in ("0", "false", "off")


def _consultar_dns(dominio: str, tipo: str) -> list[str]:
    try:
        import dns.exception
        import dns.resolver
    except ImportError as erro:  # ambiente sem dnspython: não recusa ninguém
        raise Indisponivel("dnspython ausente") from erro

    resolvedor = dns.resolver.Resolver()
    resolvedor.lifetime = TEMPO_LIMITE_SEGUNDOS
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            resposta = resolvedor.resolve(dominio, tipo)
            break
        except dns.resolver.NXDOMAIN as erro:
            raise Inexistente(dominio) from erro
        except dns.resolver.NoAnswer as erro:
            raise SemResposta(dominio) from erro
        except dns.exception.Timeout as erro:
            if tentativa == TENTATIVAS:
                raise Indisponivel(str(erro)) from erro
        except dns.exception.DNSException as erro:
            raise Indisponivel(str(erro)) from erro
    if tipo == "MX":
        return [r.exchange.to_text() for r in resposta]
    return [r.to_text() for r in resposta]


def dominio_recebe(
    dominio: str, consultar: Callable[[str, str], list[str]] = _consultar_dns,
) -> Optional[bool]:
    dominio = dominio.strip().rstrip(".").lower()
    if not dominio or "." not in dominio:
        return False
    try:
        servidores = consultar(dominio, "MX")
    except Inexistente:
        return False
    except SemResposta:
        servidores = None
    except Indisponivel:
        return None
    if servidores is not None:
        # MX nulo (RFC 7505): o domínio declara que não recebe e-mail.
        return any(s.strip().rstrip(".") for s in servidores)
    for tipo in ("A", "AAAA"):
        try:
            if consultar(dominio, tipo):
                return True
        except Inexistente:
            return False
        except SemResposta:
            continue
        except Indisponivel:
            return None
    return False


def verificar(
    email: str, consultar: Callable[[str, str], list[str]] = _consultar_dns,
) -> Verificacao:
    local, _, dominio = email.strip().rpartition("@")
    dominio = dominio.strip().rstrip(".").lower()
    if consultar is _consultar_dns and not checagem_ligada():
        return Verificacao(dominio=dominio, recebe=None)
    recebe = dominio_recebe(dominio, consultar)
    sugestao = ""
    if recebe is False:
        for errada, certa in TERMINACOES_TROCADAS:
            if dominio.endswith(errada):
                candidato = dominio[: -len(errada)] + certa
                if dominio_recebe(candidato, consultar):
                    sugestao = f"{local}@{candidato}"
                break
    return Verificacao(dominio=dominio, recebe=recebe, sugestao=sugestao)


def mensagem(verificacao: Verificacao, consequencia: str = "o kit não chegaria") -> str:
    """O texto em pt-BR que a tela mostra quando o domínio não recebe.

    `consequencia` diz o que se perde naquele formulário ("o convite não
    chegaria", "não conseguiríamos responder").
    """
    texto = f"O domínio “{verificacao.dominio}” não recebe e-mail, e {consequencia}."
    if verificacao.sugestao:
        return f"{texto} Você quis dizer {verificacao.sugestao}? Corrija o e-mail e envie de novo."
    return f"{texto} Confira o endereço e envie de novo."
