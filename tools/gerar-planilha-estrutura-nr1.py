"""Gera a planilha-modelo que o cliente do FROID NR-1 preenche.

Pedido do dono, 01/12/2026: uma planilha que mostre ao cliente como montar a
estrutura (estabelecimentos, setores, grupos por função) e a lista de
convites, com as regras de agrupamento escritas onde ele preenche. Revista no
mesmo dia: grupos por função valem para a liderança E para a linha de frente,
com o piso de anonimato de qualquer setor, e prestadores/comissionados entram
no grupo da sua atividade (NR-1 1.5.8.1 e 1.5.8.1.2).

Regras que este gerador não negocia (skill-froid-master 2.7, 1.1):

  * Nenhum limite é escrito à mão. Piso do recorte e da campanha, margem,
    confiança e limiar de censo vêm de nr1_compliance; o mínimo de
    estabelecimentos para "atravessar", de leitura_governanca. A planilha os
    guarda em células nomeadas da aba "Leia primeiro", e toda fórmula aponta
    para essas células.
  * A aba de convites NÃO vai para o FROID. Ela tem matrícula ou código do
    contrato, e o FROID só recebe esse dado pelo painel, que guarda o
    pseudônimo e nunca o par.
  * O painel não recebe arquivo: o cliente copia a coluna "Colar no FROID".
    A planilha diz isso, em vez de sugerir um anexo que não existe.

Uso:  python tools/gerar-planilha-estrutura-nr1.py SAIDA.xlsx
"""

from __future__ import annotations

import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.workbook.protection import WorkbookProtection
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "froid-server"))

import leitura_governanca  # noqa: E402
import nr1_compliance  # noqa: E402

LINHAS = 300          # linhas preparadas em cada aba de preenchimento
INICIO = 6            # primeira linha de dados
GRUPOS = 60           # grupos por função que a lista da aba 3 comporta
ABA_SETORES = "2 Setores"
ABA_GRUPOS = "3 Grupos por função"
ABA_CONVITES = "4 Convites"

FONTE = "Arial"
AZUL_NOITE = "0B1F44"
AMARELO = PatternFill("solid", fgColor="FFF7CC")
CINZA = PatternFill("solid", fgColor="EEF2F7")
CABECALHO = PatternFill("solid", fgColor=AZUL_NOITE)
VERMELHO_CLARO = PatternFill("solid", fgColor="FDE2E2")
VERDE_CLARO = PatternFill("solid", fgColor="DCFCE7")
# Pedido do dono, 04/12/2026: "travar as fórmulas para impedir quaisquer
# alterações". Toda aba fica protegida; só as células amarelas (preenchimento)
# são destravadas. A senha impede a alteração por descuido — proteção de
# planilha do Excel não é cofre, e a planilha não guarda segredo nenhum.
SENHA_DA_PROTECAO = "FROID-NR1"
DESTRAVADA = Protection(locked=False)
LINHA = Side(style="thin", color="CBD5E1")
BORDA = Border(left=LINHA, right=LINHA, top=LINHA, bottom=LINHA)


def f(**kw) -> Font:
    return Font(name=FONTE, **kw)


def ref(aba: str, faixa: str) -> str:
    return f"'{aba}'!{faixa}"


def exigidas(celula: str) -> str:
    """Respostas para publicar: nr1_compliance.required_sample, em fórmula.

    Amostra para proporção com correção de população finita (p = 0,5); acima
    do limiar de censo, todos. As constantes são as células nomeadas.
    """
    n0 = "(ConfiancaZ^2*0.25/MargemErro^2)"
    corrigido = f"({n0}/(1+({n0}-1)/{celula}))"
    return (f"IF({corrigido}>LimiarCenso*{celula},{celula},"
            f"MIN({celula},ROUNDUP(ROUND({corrigido},9),0)))")


def titulo(ws, texto: str, subtitulo: str) -> None:
    ws["A1"] = texto
    ws["A1"].font = f(bold=True, size=14, color=AZUL_NOITE)
    ws["A2"] = subtitulo
    ws["A2"].font = f(size=10, color="475569")
    ws["A3"] = ("Células amarelas: preencha.  Células cinza: calculadas e travadas.  "
                "Linhas em itálico cinza: exemplo — apague o conteúdo (tecla Delete) antes de usar.")
    ws["A3"].font = f(size=9, italic=True, color="64748B")


def cabecalho(ws, colunas: list[tuple[str, int, str]]) -> None:
    for i, (nome, largura, nota) in enumerate(colunas, start=1):
        ws.column_dimensions[get_column_letter(i)].width = largura
        if not nome:
            continue
        c = ws.cell(row=INICIO - 1, column=i, value=nome)
        c.font = f(bold=True, color="FFFFFF", size=10)
        c.fill = CABECALHO
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = BORDA
        if nota:
            c.comment = Comment(nota, "FROID")
    ws.row_dimensions[INICIO - 1].height = 34
    ws.freeze_panes = ws.cell(row=INICIO, column=1)


def preparar(ws, colunas_entrada: str, colunas_calculo: str, linhas: int = LINHAS) -> None:
    for linha in range(INICIO, INICIO + linhas):
        for col in colunas_entrada + colunas_calculo:
            c = ws[f"{col}{linha}"]
            c.border = BORDA
            c.font = f(size=10)
            c.fill = AMARELO if col in colunas_entrada else CINZA
            if col in colunas_entrada:
                c.protection = DESTRAVADA


def exemplo(ws, linha: int, valores: dict) -> None:
    for col, valor in valores.items():
        c = ws[f"{col}{linha}"]
        c.value = valor
        c.font = f(size=10, italic=True, color="64748B")


def leia_primeiro(wb: Workbook) -> None:
    ws = wb.active
    ws.title = "Leia primeiro"
    ws.column_dimensions["A"].width = 4
    ws.column_dimensions["B"].width = 96
    ws.column_dimensions["C"].width = 10
    ws["B1"] = "FROID NR-1 — Planilha de estrutura e convites"
    ws["B1"].font = f(bold=True, size=16, color=AZUL_NOITE)
    ws["B2"] = ("Modelo para a empresa preencher antes da primeira campanha: estabelecimentos, "
                "setores, grupos por função e a lista de convites.")
    ws["B2"].font = f(size=10, color="475569")

    blocos = [
        ("COMO USAR, EM QUATRO PASSOS", [
            "1. Aba “1 Estabelecimentos”: um endereço por linha, com o efetivo.",
            "2. Aba “2 Setores”: os setores de cada estabelecimento, com o efetivo de cada um.",
            "3. Aba “3 Grupos por função” (opcional, Leitura de Governança): grupos que atravessam "
            "os estabelecimentos — a liderança ou uma atividade de linha de frente — e quantas "
            "pessoas cada um tem em cada endereço.",
            "4. Aba “4 Convites”: a matrícula (ou o código do contrato) de cada pessoa e o grupo "
            "dela — um setor ou um grupo por função.",
            "As abas estão protegidas: só as células amarelas aceitam digitação; fórmulas, "
            "conferências e regras ficam travadas. Cada aba já traz linhas suficientes.",
        ]),
        ("COMO LEVAR AO FROID — o painel não recebe arquivo; você copia uma coluna", [
            "• Abas 1 e 2: digite no Cadastro do FROID (etapas Estabelecimentos e Setores) ou "
            "envie estas duas abas por e-mail a froid@froid.com.br.",
            "• Aba 3: copie a coluna “Colar no FROID” e cole em Cadastro → Grupos por função → "
            "“Ou cole uma lista da planilha”.",
            "• Aba 4: copie a coluna “Colar no FROID” e cole em Campanha → 3. Emitir os convites. "
            "ESTA ABA NÃO DEVE SER ENVIADA AO FROID: ela fica na empresa.",
        ]),
        ("REGRAS DE AGRUPAMENTO", [
            "• Cada pessoa entra em UM único grupo: o setor da sua equipe OU um grupo por função — "
            "nunca os dois. Quem está num grupo por função não é contado no efetivo do setor.",
            "• Setor ou grupo com menos pessoas que o piso de anonimato (célula C37) não tem "
            "resultado próprio. Agrupe setores de trabalho parecido, ou leia a mesma atividade "
            "atravessando os estabelecimentos (aba 3).",
            "• Grupo pequeno só publica com alta participação: a coluna “Respostas exigidas” mostra "
            "quantas respostas cada um precisa. Abaixo de cerca de cem pessoas, todas precisam "
            "responder.",
            "• O nome de cada setor e de cada grupo precisa ser ÚNICO na empresa. O FROID associa a "
            "pessoa ao grupo pelo nome: dois setores “Caixa” em lojas diferentes se confundem. "
            "Prefira “Loja Centro — Caixa”.",
            "• Grupos por função: use a atividade ou o nível hierárquico, não a área. “Diretoria "
            "Jurídica” costuma ser uma pessoa só, e um grupo que é uma pessoa não protege ninguém.",
            "• Diretoria e gerência regional costumam ser poucas pessoas. Se não alcançam o piso, "
            "una-as (“Liderança executiva e regional”) ou registre a avaliação delas pela AEP — "
            "observação da atividade e diálogo com os trabalhadores.",
            "• A Leitura de Governança é oferecida a empresas com o número de estabelecimentos da "
            "célula C38 ou mais, e é um serviço adicional. A avaliação por estabelecimento e setor "
            "atende à NR-1 sozinha.",
        ]),
        ("PRESTADORES, COMISSIONADOS E MEI (NR-1, subitem 1.5.8)", [
            "• O PGR da contratante inclui as medidas de prevenção para as contratadas que atuam em "
            "suas dependências ou em local previamente convencionado em contrato (1.5.8.1).",
            "• Quando o serviço é prestado só pelo titular ou sócios — o MEI, a empresa de uma "
            "pessoa só —, a contratante estende a eles as suas medidas de prevenção (1.5.8.1.2).",
            "• Na prática: o prestador entra no grupo da sua atividade, como qualquer pessoa. Na "
            "aba 4, use o código do contrato no lugar da matrícula. Nas abas 2 e 3, a coluna "
            "“Dos quais prestadores” registra quantos são, para a documentação do PGR.",
        ]),
        ("PROTEÇÃO DOS DADOS", [
            "• Nunca escreva nome, CPF, e-mail, telefone ou dado de saúde. Só matrícula ou código "
            "do contrato.",
            "• O FROID guarda um pseudônimo e o resumo criptográfico do link — nunca o par entre os "
            "dois — e a empresa nunca recebe resposta individual.",
        ]),
    ]
    linha = 4
    for cab, itens in blocos:
        ws.cell(row=linha, column=2, value=cab).font = f(bold=True, size=11, color=AZUL_NOITE)
        linha += 1
        for item in itens:
            c = ws.cell(row=linha, column=2, value=item)
            c.font = f(size=10)
            c.alignment = Alignment(wrap_text=True, vertical="top")
            linha += 1
        linha += 1
    assert linha <= 36, "os blocos invadiram a tabela de limites"

    linha = 36
    ws.cell(row=linha, column=2, value="REGRAS APLICADAS PELO FROID (não edite)").font = f(
        bold=True, size=11, color=AZUL_NOITE)
    limites = [
        ("PisoRecorte", "Piso de anonimato: respostas mínimas para um setor ou grupo ter resultado próprio",
         nr1_compliance.MIN_COHORT_CUT, "0"),
        ("MinimoEstab", "Estabelecimentos para um grupo por função atravessar endereços (Leitura de Governança)",
         leitura_governanca.ESTABELECIMENTOS_MINIMOS, "0"),
        ("PisoCampanha", "Respostas mínimas para a campanha inteira ter qualquer resultado",
         nr1_compliance.MIN_COHORT_TOTAL, "0"),
        ("MargemErro", "Margem de erro da regra de representatividade",
         nr1_compliance.MARGIN_OF_ERROR, "0%"),
        ("ConfiancaZ", "Coeficiente de confiança (1,96 = 95%)",
         nr1_compliance.CONFIDENCE_Z, "0.00"),
        ("LimiarCenso", "Acima desta fração do grupo, a amostra vira censo (todos respondem)",
         nr1_compliance.CENSUS_THRESHOLD, "0%"),
    ]
    for i, (nome, rotulo, valor, formato) in enumerate(limites, start=37):
        ws.cell(row=i, column=2, value=rotulo).font = f(size=10)
        c = ws.cell(row=i, column=3, value=valor)
        c.font = f(size=10, bold=True)
        c.fill = CINZA
        c.border = BORDA
        c.number_format = formato
        c.alignment = Alignment(horizontal="center")
        wb.defined_names[nome] = DefinedName(nome, attr_text=f"'Leia primeiro'!$C${i}")
    ws.cell(row=37 + len(limites), column=2, value=(
        "Valores lidos do sistema FROID quando esta planilha foi gerada. Se o FROID mudar uma "
        "regra, uma planilha nova é publicada.")).font = f(size=9, italic=True, color="64748B")
    ws.sheet_view.showGridLines = False


def estabelecimentos(wb: Workbook) -> None:
    ws = wb.create_sheet("1 Estabelecimentos")
    titulo(ws, "1 · Estabelecimentos", "Um endereço por linha. O efetivo é o número de pessoas que trabalham ali, "
           "inclusive prestadores que atuam no local.")
    cabecalho(ws, [
        ("Estabelecimento (nome único)", 32, "Nome usado internamente. Não repita nomes."),
        ("Código interno", 14, "Opcional. Também serve para colar listas."),
        ("CNPJ", 20, "Quando for filial com CNPJ próprio."),
        ("Endereço", 40, "Logradouro, número, cidade, UF e CEP."),
        ("Efetivo", 10, "Pessoas que trabalham no estabelecimento."),
        ("Pessoas nos setores", 12, "Soma da aba 2 para este estabelecimento."),
        ("Pessoas nos grupos por função", 13, "Soma da aba 3 para este estabelecimento."),
        ("Conferência", 46, "Setores + grupos por função devem fechar com o efetivo."),
    ])
    preparar(ws, "ABCDE", "FGH")
    for r in range(INICIO, INICIO + LINHAS):
        ws[f"F{r}"] = f"=IF(A{r}=\"\",\"\",SUMIF({ref(ABA_SETORES, '$A:$A')},A{r},{ref(ABA_SETORES, '$C:$C')}))"
        ws[f"G{r}"] = f"=IF(A{r}=\"\",\"\",SUMIF({ref(ABA_GRUPOS, '$A:$A')},A{r},{ref(ABA_GRUPOS, '$C:$C')}))"
        ws[f"H{r}"] = (
            f"=IF(A{r}=\"\",\"\",IF(COUNTIF($A:$A,A{r})>1,\"Nome repetido: torne-o único\","
            f"IF(E{r}=\"\",\"Informe o efetivo\","
            f"IF(F{r}+G{r}=E{r},\"OK\",IF(F{r}+G{r}>E{r},"
            f"\"Setores + grupos passam do efetivo (\"&(F{r}+G{r})&\")\","
            f"\"Faltam \"&(E{r}-F{r}-G{r})&\" pessoa(s) em setores ou grupos\")))))"
        )
    exemplo(ws, INICIO, {"A": "Escritório Centro", "B": "ESC01", "C": "00.000.000/0002-72",
                         "D": "Av. Exemplo, 100 — São Paulo/SP", "E": 230})
    exemplo(ws, INICIO + 1, {"A": "Escritório Sul", "B": "ESC02", "C": "",
                             "D": "Rua Exemplo, 200 — Curitiba/PR", "E": 210})


def setores(wb: Workbook) -> None:
    ws = wb.create_sheet(ABA_SETORES)
    titulo(ws, "2 · Setores", "Um setor por linha. Quem estiver num grupo por função (aba 3) NÃO entra aqui.")
    cabecalho(ws, [
        ("Estabelecimento", 24, "Exatamente o nome usado na aba 1."),
        ("Setor (nome único na empresa)", 32, "Ex.: “Escritório Centro — Administrativo”. Dois setores com o mesmo nome se confundem."),
        ("Efetivo", 9, "Pessoas do setor, sem as que estão num grupo por função."),
        ("Dos quais prestadores", 11, "Opcional: quantos são prestadores, comissionados ou MEI (NR-1 1.5.8.1.2)."),
        ("Atividade e jornada", 34, "Uma frase sobre o trabalho e o regime de turnos."),
        ("Resultado próprio?", 30, "Compara o efetivo com o piso de anonimato."),
        ("Respostas exigidas", 11, "Quantas respostas o setor precisa para publicar."),
        ("Convidados (aba 4)", 11, "Matrículas da aba 4 que apontam este setor."),
        ("Conferência", 36, ""),
    ])
    preparar(ws, "ABCDE", "FGHI")
    for r in range(INICIO, INICIO + LINHAS):
        ws[f"F{r}"] = (f"=IF(B{r}=\"\",\"\",IF(C{r}>=PisoRecorte,\"Sim\","
                       f"\"Não — abaixo do piso: agrupe com outro setor\"))")
        ws[f"G{r}"] = f"=IF(OR(B{r}=\"\",N(C{r})<=0),\"\",{exigidas(f'C{r}')})"
        ws[f"H{r}"] = f"=IF(B{r}=\"\",\"\",COUNTIF({ref(ABA_CONVITES, '$B:$B')},B{r}))"
        ws[f"I{r}"] = (
            f"=IF(B{r}=\"\",\"\",IF(COUNTIF($B:$B,B{r})+COUNTIF({ref(ABA_GRUPOS, '$H:$H')},B{r})>1,"
            f"\"Nome repetido: torne-o único\","
            f"IF(COUNTIF('1 Estabelecimentos'!$A:$A,A{r})=0,\"Estabelecimento não está na aba 1\","
            f"IF(N(D{r})>N(C{r}),\"Mais prestadores que o efetivo\","
            f"IF(H{r}>C{r},\"Mais convidados que o efetivo\",\"OK\")))))"
        )
    exemplo(ws, INICIO, {"A": "Escritório Centro", "B": "Escritório Centro — Administrativo",
                         "C": 25, "D": 0, "E": "Retaguarda, horário comercial"})
    exemplo(ws, INICIO + 1, {"A": "Escritório Sul", "B": "Escritório Sul — Administrativo",
                             "C": 20, "D": 0, "E": "Retaguarda, horário comercial"})


def grupos(wb: Workbook) -> None:
    ws = wb.create_sheet(ABA_GRUPOS)
    titulo(ws, "3 · Grupos por função (opcional — Leitura de Governança)",
           "À direita, a lista de grupos; à esquerda, onde cada um existe e quantas pessoas tem em cada endereço.")
    cabecalho(ws, [
        ("Estabelecimento", 24, "Exatamente o nome usado na aba 1."),
        ("Grupo", 28, "Escolha da lista de grupos (coluna H)."),
        ("Pessoas", 9, "Quantas pessoas do grupo trabalham neste estabelecimento."),
        ("Dos quais prestadores", 11, "Opcional: quantos são prestadores, comissionados ou MEI (NR-1 1.5.8.1.2)."),
        ("Colar no FROID", 44, "Copie esta coluna e cole em Cadastro → Grupos por função → “Ou cole uma lista”."),
        ("", 3, ""),
        ("", 3, ""),
        ("Grupos da empresa (nome único)", 30, "Um por linha: a liderança (por nível) ou uma atividade de linha de frente."),
        ("Pessoas", 9, "Soma da coluna C para o grupo."),
        ("Estabelecimentos", 13, "Em quantos endereços o grupo existe."),
        ("Respostas exigidas", 11, "Quantas respostas o grupo precisa para publicar."),
        ("Convidados (aba 4)", 11, "Matrículas da aba 4 neste grupo."),
        ("Situação", 52, "O que o FROID fará com este grupo."),
    ])
    preparar(ws, "ABCD", "E")
    for r in range(INICIO, INICIO + LINHAS):
        ws[f"E{r}"] = f"=IF(OR(A{r}=\"\",B{r}=\"\",C{r}=\"\"),\"\",A{r}&\";\"&B{r}&\";\"&C{r})"
    preparar(ws, "H", "IJKLM", linhas=GRUPOS)
    for r in range(INICIO, INICIO + GRUPOS):
        ws[f"I{r}"] = f"=IF(H{r}=\"\",\"\",SUMIF($B:$B,H{r},$C:$C))"
        ws[f"J{r}"] = f"=IF(H{r}=\"\",\"\",COUNTIFS($B:$B,H{r},$C:$C,\">0\"))"
        ws[f"K{r}"] = f"=IF(OR(H{r}=\"\",N(I{r})<=0),\"\",{exigidas(f'I{r}')})"
        ws[f"L{r}"] = f"=IF(H{r}=\"\",\"\",COUNTIF({ref(ABA_CONVITES, '$B:$B')},H{r}))"
        ws[f"M{r}"] = (
            f"=IF(H{r}=\"\",\"\",IF(J{r}=0,\"Sem estabelecimento: informe onde o grupo existe\","
            f"IF(I{r}<PisoRecorte,\"Abaixo do piso de anonimato: una a outro grupo\","
            f"IF(J{r}<MinimoEstab,\"Grupo de um estabelecimento só: lido como um setor\","
            f"\"Lido separadamente\"))))"
        )
        ws[f"M{r}"].alignment = Alignment(wrap_text=True)
    validacao = DataValidation(type="list", formula1=f"=$H${INICIO}:$H${INICIO + GRUPOS - 1}", allow_blank=True)
    validacao.error = "Escolha um grupo da lista da coluna H."
    ws.add_data_validation(validacao)
    validacao.add(f"B{INICIO}:B{INICIO + LINHAS - 1}")
    estab = DataValidation(type="list", formula1=f"='1 Estabelecimentos'!$A${INICIO}:$A${INICIO + LINHAS - 1}",
                           allow_blank=True)
    ws.add_data_validation(estab)
    estab.add(f"A{INICIO}:A{INICIO + LINHAS - 1}")
    exemplos = [
        ("Escritório Centro", "Venda de serviços", 120, 120),
        ("Escritório Sul", "Venda de serviços", 110, 110),
        ("Escritório Centro", "Atendimento ao cliente", 70, 40),
        ("Escritório Sul", "Atendimento ao cliente", 65, 35),
        ("Escritório Centro", "Liderança e supervisão", 15, 0),
        ("Escritório Sul", "Liderança e supervisão", 15, 0),
    ]
    for i, (e_, g_, p_, pr_) in enumerate(exemplos):
        exemplo(ws, INICIO + i, {"A": e_, "B": g_, "C": p_, "D": pr_})
    for i, nome in enumerate(["Venda de serviços", "Atendimento ao cliente", "Liderança e supervisão"]):
        exemplo(ws, INICIO + i, {"H": nome})
    ws.conditional_formatting.add(
        f"M{INICIO}:M{INICIO + GRUPOS - 1}",
        FormulaRule(formula=[f'M{INICIO}="Lido separadamente"'], fill=VERDE_CLARO))
    ws.conditional_formatting.add(
        f"M{INICIO}:M{INICIO + GRUPOS - 1}",
        FormulaRule(formula=[f'AND(M{INICIO}<>"",M{INICIO}<>"Lido separadamente",'
                             f'LEFT(M{INICIO},5)<>"Grupo")'], fill=VERMELHO_CLARO))


def convites(wb: Workbook) -> None:
    ws = wb.create_sheet(ABA_CONVITES)
    titulo(ws, "4 · Convites — FICA NA EMPRESA, NÃO ENVIE AO FROID",
           "Uma pessoa por linha: a matrícula (ou o código do contrato, para prestadores) e o grupo dela. "
           "Nunca nomes.")
    cabecalho(ws, [
        ("Matrícula ou código do contrato", 18, "Como na folha ou no contrato. Nada além disso."),
        ("Grupo (setor ou grupo por função)", 36, "Escolha da lista: setores da aba 2 e grupos da aba 3."),
        ("Colar no FROID", 40, "Copie esta coluna e cole em Campanha → 3. Emitir os convites."),
        ("Conferência", 40, ""),
    ])
    preparar(ws, "AB", "CD")
    for r in range(INICIO, INICIO + LINHAS):
        ws[f"C{r}"] = f"=IF(OR(A{r}=\"\",B{r}=\"\"),\"\",A{r}&\";\"&B{r})"
        ws[f"D{r}"] = (
            f"=IF(A{r}=\"\",\"\",IF(COUNTIF($A:$A,A{r})>1,\"Repetido: cada pessoa num grupo só\","
            f"IF(B{r}=\"\",\"Sem grupo: a pessoa conta para a campanha, mas não forma recorte\","
            f"IF(COUNTIF({ref(ABA_SETORES, '$B:$B')},B{r})+COUNTIF({ref(ABA_GRUPOS, '$H:$H')},B{r})=0,"
            f"\"Grupo não cadastrado nas abas 2 ou 3\",\"OK\"))))"
        )
    validacao = DataValidation(type="list", formula1=f"=Listas!$A$1:$A${LINHAS + GRUPOS}", allow_blank=True)
    validacao.error = "Escolha um setor da aba 2 ou um grupo da aba 3."
    ws.add_data_validation(validacao)
    validacao.add(f"B{INICIO}:B{INICIO + LINHAS - 1}")
    exemplo(ws, INICIO, {"A": "10432", "B": "Escritório Centro — Administrativo"})
    exemplo(ws, INICIO + 1, {"A": "CTR-0871", "B": "Venda de serviços"})
    exemplo(ws, INICIO + 2, {"A": "10433", "B": "Atendimento ao cliente"})

    listas = wb.create_sheet("Listas")
    for i in range(LINHAS):
        listas[f"A{i + 1}"] = f"=IF({ref(ABA_SETORES, f'B{INICIO + i}')}=\"\",\"\",{ref(ABA_SETORES, f'B{INICIO + i}')})"
    for i in range(GRUPOS):
        listas[f"A{LINHAS + i + 1}"] = (
            f"=IF({ref(ABA_GRUPOS, f'H{INICIO + i}')}=\"\",\"\",{ref(ABA_GRUPOS, f'H{INICIO + i}')})")
    listas.sheet_state = "hidden"


def proteger(ws) -> None:
    """Trava a aba: só as células destravadas em preparar() aceitam digitação.

    Ficam liberados selecionar (para copiar "Colar no FROID") e ajustar largura
    de coluna e altura de linha. Inserir ou excluir linhas e colunas fica
    travado: deslocaria as fórmulas. As linhas já preparadas bastam (LINHAS).
    """
    ws.protection.sheet = True
    ws.protection.password = SENHA_DA_PROTECAO
    ws.protection.selectLockedCells = False
    ws.protection.selectUnlockedCells = False
    ws.protection.formatColumns = False
    ws.protection.formatRows = False


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    saida = Path(sys.argv[1])
    wb = Workbook()
    leia_primeiro(wb)
    estabelecimentos(wb)
    setores(wb)
    grupos(wb)
    convites(wb)
    # Impressa, cada aba cabe na largura da folha: o RH costuma imprimir para
    # conferir, e uma coluna cortada esconde justamente a conferência.
    for ws in wb.worksheets:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        proteger(ws)
    # Estrutura travada: sem apagar, renomear, mover ou reexibir abas (a aba
    # "Listas", oculta, alimenta as listas suspensas da aba 4).
    wb.security = WorkbookProtection(workbookPassword=SENHA_DA_PROTECAO, lockStructure=True)
    wb.save(saida)
    print(f"Planilha gerada: {saida}")


if __name__ == "__main__":
    main()
