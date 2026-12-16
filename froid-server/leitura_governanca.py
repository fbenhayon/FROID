"""Leitura de Governança: quem pode contratar, numa fonte só.

Leitura de Governança é o nome comercial (adotado pelo dono em 26/11/2026) da
avaliação NR-1 por FUNÇÃO: um grupo de exposição similar que atravessa os
estabelecimentos — a liderança ("Gerentes de loja" das 40 lojas) ou uma
atividade de linha de frente ("Venda de serviços" dos 4 escritórios) —, com o
resultado lançado no inventário de cada estabelecimento coberto (migration 059).

POR QUE ESTES DOIS NÚMEROS (revistos em 01/12/2026)
---------------------------------------------------
Até 01/12/2026 eram 20 estabelecimentos e 40 pessoas. O dono pediu o menor
nível que ainda preserve a identidade dos participantes, porque a regra deixava
de fora clientes reais: uma financeira com 4 escritórios e 900 pessoas, das
quais 700 comissionadas, não podia cadastrar um grupo por atividade.

* PESSOAS_NA_FUNCAO_MINIMAS = nr1_compliance.MIN_COHORT_CUT (10). É o piso de
  anonimato que o banco aplica a QUALQUER recorte, setor ou grupo. Um grupo
  por função não tem risco de identificação maior que um setor do mesmo
  tamanho: cada pessoa responde num único grupo (a partição continua), e a
  linha lançada em cada estabelecimento copia o nível do grupo, sem recalcular
  por endereço. Os 40 de antes não protegiam ninguém além disso; eram uma
  expectativa comercial — abaixo de 98 pessoas a regra de representatividade
  exige que TODOS respondam, e a tela agora diz isso (`respostas_exigidas`)
  em vez de esconder o grupo.

* ESTABELECIMENTOS_MINIMOS = 2. É a definição de "atravessar": um grupo de um
  endereço só é um setor comum. Os 20 de antes vinham do caso das redes de
  lojas (20 lojas × gerente e subgerente = 40 líderes) e caíram com os 40.

O que NÃO existe aqui: mínimo de trabalhadores totais. O efetivo total não diz
se um grupo atravessa endereços com gente suficiente; o cadastro diz.

Toda cópia destes números (site em quatro idiomas, proposta, kit, planilha) é
conferida contra este módulo em tests/test_leitura_governanca_espelhos.py.
"""

from __future__ import annotations

import nr1_compliance

NOME = "Leitura de Governança"
ESTABELECIMENTOS_MINIMOS = 2
PESSOAS_NA_FUNCAO_MINIMAS = nr1_compliance.MIN_COHORT_CUT


def situacao_do_grupo(nome: str, estabelecimentos: int, pessoas: int) -> dict:
    """O que um grupo de exposição pode fazer, dito pela regra, e não pela tela.

    * sem estabelecimento: o resultado sairia do inventário sem dizer onde está
      o risco (NR-1 1.5.3.1.1.1). Não pode receber convite.
    * um estabelecimento só: grupo homogêneo de exposição comum, lido com o
      piso de recorte de sempre. Não é Leitura de Governança.
    * vários estabelecimentos: grupo que atravessa endereços. Abaixo do piso de
      anonimato não é lido separadamente.

    `respostas_exigidas` é a regra de representatividade aplicada ao grupo
    (nr1_compliance.required_sample): abaixo de 98 pessoas, todas.
    """
    estabelecimentos = int(estabelecimentos or 0)
    pessoas = int(pessoas or 0)
    exigidas = nr1_compliance.required_sample(pessoas) if pessoas > 0 else None
    base = {"respostas_exigidas": exigidas, "censo": bool(exigidas) and exigidas == pessoas}
    if estabelecimentos == 0:
        return {
            **base, "atravessa": False, "lida_separadamente": False, "convidavel": False,
            "motivo": (
                f"“{nome}” ainda não tem estabelecimentos cadastrados: informe onde "
                "o grupo existe e quantas pessoas ele tem em cada endereço."
            ),
        }
    if estabelecimentos == 1:
        return {**base, "atravessa": False, "lida_separadamente": True, "convidavel": True, "motivo": ""}
    if pessoas < PESSOAS_NA_FUNCAO_MINIMAS:
        return {
            **base, "atravessa": True, "lida_separadamente": False, "convidavel": False,
            "motivo": (
                f"“{nome}” reúne {pessoas} pessoa(s) em {estabelecimentos} "
                f"estabelecimentos; abaixo de {PESSOAS_NA_FUNCAO_MINIMAS}, o piso de "
                "anonimato, o grupo não é lido separadamente. Una-o a outro grupo "
                "ou convide essas pessoas pelo setor da equipe de cada estabelecimento."
            ),
        }
    return {**base, "atravessa": True, "lida_separadamente": True, "convidavel": True, "motivo": ""}


def pode_oferecer(estabelecimentos: int | None) -> bool:
    """A proposta pode apresentar a Leitura de Governança a esta empresa?

    Só o número de estabelecimentos é conhecido no pedido do kit: com dois ou
    mais, algum grupo pode atravessar endereços. As pessoas de cada grupo se
    confirmam no cadastro, e a proposta diz isso.
    """
    try:
        return int(estabelecimentos or 0) >= ESTABELECIMENTOS_MINIMOS
    except (TypeError, ValueError):
        return False
