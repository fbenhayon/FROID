"""O piso repetido em PROSA, que o teste de espelhos nao alcanca.

`test_nr1_espelhos_do_portao` procura copias escritas como CODIGO —
`PISO_CAMPANHA = 50`. Encontrou tres e as amarrou. Nao encontrou, e nao tinha
como encontrar, as copias escritas em portugues nas paginas comerciais:

    "anonimato (50 respostas na campanha, 10 por recorte)"
    "o de anonimato exige 50 respostas"
    "a partir de <strong>50 respostas concluidas</strong>"

Descoberto em 25/08/2026, montando a proposta do primeiro cliente. A migration
027 baixou MIN_COHORT_TOTAL de 50 para 15 no dia 24/08; `empresas.html` e
`proposta-nr1.html` continuaram afirmando 50 para o publico. O commit anterior
tinha ate um teste declarando "todo espelho conhecido esta coberto por este
arquivo" — e estava, para a definicao de espelho que ele usava.

**Por que isto e pior do que uma copia de codigo divergente.** Copia de codigo
errada produz numero errado na tela, e alguem estranha. Prosa errada vira
argumento de venda: a frase "abaixo de ~210 trabalhadores a campanha nao produz
resultado liberavel" fechava a porta para toda a faixa de 15 a 210 — empresas
que hoje entram por censo. O documento nao mostra defeito nenhum; ele so
descreve um produto pior do que o que existe, e a venda que ele perde nao
aparece em lugar nenhum.

**O recorte deste teste.** Nao proibe o numero 50 nas paginas — o diagnostico
usa "uma empresa de 3.000 pessoas com 50 respostas" como exemplo aritmetico
legitimo, e proibir o algarismo transformaria o teste em ruido. O que ele
verifica sao as FORMAS DE AFIRMACAO do piso: quando a pagina diz que o piso e
N, N tem de ser MIN_COHORT_TOTAL.
"""

import re
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

REPO = SERVER_DIR.parent
SITE = REPO / "froid-site-dev"
# O painel tambem faz prosa comercial, e a varredura nao chegava ate ele.
#
# `ProductChoice.tsx` — a tela que a empresa ve ANTES de se cadastrar — afirmou
# "anonimato (50 respostas)" por semanas depois de a migration 027 baixar o
# piso para 15. Escapou duas vezes ao mesmo tempo: por escopo (a varredura so
# lia froid-site) e por forma (o padrao exigia "na campanha", e a frase do
# painel nao tinha essas duas palavras).
#
# Corrigir so a ocorrencia deixaria a proxima copia entrar pelo mesmo buraco.
PAINEL = REPO / "froid-dashboard" / "src"

from nr1_compliance import MIN_COHORT_CUT, MIN_COHORT_TOTAL  # noqa: E402

# Cada padrao captura o numero que a frase AFIRMA ser o piso da campanha.
# Escritos contra as frases reais que estavam erradas, para que o teste falhe
# se elas voltarem — e nao contra uma ideia geral de como alguem escreveria.
AFIRMACOES_DO_PISO_DE_CAMPANHA = (
    r"anonimato\s*\(\s*(\d+)\s*respostas\s+na\s+campanha",
    # Sem as palavras "na campanha": a forma que escapou no painel. Abrir o
    # parentese logo depois de "anonimato" com um numero de respostas ja e
    # afirmar o piso — nao ha leitura em que isso seja exemplo aritmetico.
    r"anonimato\s*\(\s*(\d+)\s*respostas",
    r"anonimato\s+exige\s+(\d+)\s+respostas",
    r"a\s+partir\s+de\s+<strong>\s*(\d+)\s+respostas\s+conclu",
    r"piso\s+de\s+(\d+)\s+respostas",
    r"(\d+)\s+respostas\s+por\s+campanha",
)

AFIRMACOES_DO_PISO_DE_RECORTE = (
    r"(\d+)\s+por\s+recorte",
    r"recorte\s+por\s+unidade\s+exige\s+no\s+m[ií]nimo\s*<strong>\s*(\d+)",
)


def _paginas():
    """Tudo que fala com o publico: o site e as telas do painel.

    O glob cobre a proxima copia sem ninguem precisar lembrar — que e a unica
    forma de espelho de numero que funciona nesta casa.
    """
    arquivos = list(SITE.rglob("*.html"))
    for extensao in ("*.tsx", "*.ts", "*.html"):
        arquivos.extend(
            caminho
            for caminho in PAINEL.rglob(extensao)
            # Teste que cita o numero errado de proposito, para provar que a
            # varredura o pega, nao pode ser acusado por ela.
            if ".test." not in caminho.name
        )
    return sorted(arquivos)


def _texto_visivel(caminho) -> str:
    """O que chega ao leitor, sem o que o autor anotou para o proximo dev.

    A primeira execucao da varredura ampliada acusou `Nr1CompanyOnboarding.tsx`
    por uma linha de COMENTARIO que conta a historia do numero: "havia um
    PISO_UNIDADE = 75 aqui, herdado de quando o unico portao era o de anonimato
    (50 respostas)". E registro de incidente, e e a parte que impede o defeito
    de voltar — proibi-la seria proibir a memoria.

    Falso positivo custa mais caro que o defeito, porque ensina a ignorar o
    verificador. O que se confere e a prosa que a pessoa le.
    """
    texto = caminho.read_text(encoding="utf-8", errors="ignore")
    if caminho.suffix == ".html":
        return re.sub(r"<!--.*?-->", " ", texto, flags=re.S)
    linhas = []
    em_bloco = False
    for linha in texto.split("\n"):
        nua = linha.strip()
        if em_bloco:
            if "*/" in nua:
                em_bloco = False
            continue
        if nua.startswith("//") or nua.startswith("*"):
            continue
        if nua.startswith("{/*") or nua.startswith("/*"):
            if "*/" not in nua:
                em_bloco = True
            continue
        linhas.append(linha)
    return "\n".join(linhas)


class OPisoAfirmadoEmProsa(unittest.TestCase):
    """Quando a pagina publica DIZ qual e o piso, ela tem de dizer o certo."""

    def test_nenhuma_pagina_afirma_piso_de_campanha_errado(self):
        divergentes = []
        for pagina in _paginas():
            texto = _texto_visivel(pagina)
            for padrao in AFIRMACOES_DO_PISO_DE_CAMPANHA:
                for achado in re.finditer(padrao, texto, re.IGNORECASE):
                    valor = int(achado.group(1))
                    if valor != MIN_COHORT_TOTAL:
                        divergentes.append(
                            f"{pagina.name}: afirma piso de campanha = {valor} "
                            f"(vale {MIN_COHORT_TOTAL}) em {achado.group(0)!r}"
                        )
        self.assertEqual(divergentes, [], "\n".join(divergentes))

    def test_nenhuma_pagina_afirma_piso_de_recorte_errado(self):
        divergentes = []
        for pagina in _paginas():
            texto = _texto_visivel(pagina)
            for padrao in AFIRMACOES_DO_PISO_DE_RECORTE:
                for achado in re.finditer(padrao, texto, re.IGNORECASE):
                    valor = int(achado.group(1))
                    if valor != MIN_COHORT_CUT:
                        divergentes.append(
                            f"{pagina.name}: afirma piso de recorte = {valor} "
                            f"(vale {MIN_COHORT_CUT}) em {achado.group(0)!r}"
                        )
        self.assertEqual(divergentes, [], "\n".join(divergentes))

    def test_a_varredura_realmente_pega_o_defeito_que_a_motivou(self):
        """Verificador que nao acusa nada nunca e verificador que funciona."""
        defeito = (
            "<p>Sao dois pisos e ambos valem sempre: "
            "anonimato (50 respostas na campanha, 10 por recorte).</p>"
        )
        achou = False
        for padrao in AFIRMACOES_DO_PISO_DE_CAMPANHA:
            encontrado = re.search(padrao, defeito, re.IGNORECASE)
            if encontrado and int(encontrado.group(1)) != MIN_COHORT_TOTAL:
                achou = True
        self.assertTrue(achou, "a varredura deixaria passar a frase que estava no ar")

    def test_a_varredura_nao_acusa_exemplo_aritmetico_legitimo(self):
        """Falso positivo custa mais caro que o defeito: ensina a ignorar."""
        # Frase real de diagnostico-nr1.html. Usa "50 respostas" para ilustrar
        # que anonimato preservado nao e o mesmo que representatividade — nao
        # afirma piso nenhum, e proibi-la seria proibir a explicacao.
        legitima = (
            "uma empresa de 3.000 pessoas com 50 respostas preserva o "
            "anonimato perfeitamente e mesmo assim produziria um inventario "
            "sobre 1,7% do quadro"
        )
        for padrao in AFIRMACOES_DO_PISO_DE_CAMPANHA:
            self.assertIsNone(
                re.search(padrao, legitima, re.IGNORECASE),
                f"padrao {padrao!r} acusou frase legitima",
            )


class APromessaDePorteNaoPodeFecharPorta(unittest.TestCase):
    """'~210 trabalhadores' e projecao de adesao, nao limite de porte.

    Ate 04/12/2026 os dois testes daqui liam so nr1/proposta-nr1.html e
    exigiam a frase "a partir de 15 trabalhadores". A reestruturacao do NR-1
    (commit db412c96) tirou essa frase, e a proposta virou redirecionamento
    para a Cadeia de Comando (63683abb). Agora a regra varre todas as paginas
    do NR-1 em pt-BR, e cada frase e conferida onde quer que esteja.
    """

    def setUp(self):
        self.paginas = sorted((SITE / "nr1").glob("*.html"))
        self.assertTrue(self.paginas, "nenhuma pagina do NR-1 encontrada")

    def test_nenhuma_pagina_afirma_que_abaixo_de_210_nao_ha_resultado(self):
        # A frase original dizia "Abaixo de aproximadamente 210 trabalhadores
        # (...) a campanha nao produz resultado liberavel". Falso desde a
        # migration 027: de 15 a 210 a campanha publica, em censo ou com
        # adesao proporcionalmente maior. A frase custava a faixa inteira.
        for pagina in self.paginas:
            with self.subTest(pagina=pagina.name):
                self.assertNotRegex(
                    pagina.read_text(encoding="utf-8"),
                    r"Abaixo de (aproximadamente )?210 trabalhadores[^<]*n[aã]o produz resultado",
                )

    def test_o_limite_do_censo_publicado_e_o_do_codigo(self):
        """"Abaixo de N pessoas na unidade, a amostra necessaria vira censo."

        N e espelho de required_sample (CENSUS_THRESHOLD, Z e margem): e o
        menor efetivo em que a amostra deixa de ser o quadro inteiro.
        """
        from nr1_compliance import required_sample

        n = next(p for p in range(1, 10_000) if required_sample(p) < p)
        achados = 0
        for pagina in self.paginas:
            texto = pagina.read_text(encoding="utf-8")
            for m in re.finditer(r"Abaixo de (\d+) pessoas na unidade, a amostra necess[aá]ria vira censo", texto):
                achados += 1
                with self.subTest(pagina=pagina.name):
                    self.assertEqual(int(m.group(1)), n)
        self.assertGreater(achados, 0, "a frase do censo sumiu; reveja este teste")

    def test_quem_vende_a_faixa_pequena_diz_o_preco_dela(self):
        # Vender "agora atende empresa pequena" sem dizer que, nessa faixa,
        # uma unica recusa suspende o inventario gera cliente insatisfeito no
        # fim da coleta. A promessa so pode aparecer com a ressalva.
        for pagina in self.paginas:
            texto = pagina.read_text(encoding="utf-8")
            if re.search(r"a partir de \d+ trabalhadores", texto):
                with self.subTest(pagina=pagina.name):
                    self.assertRegex(texto, r"uma [uú]nica recusa suspende o invent[aá]rio")


if __name__ == "__main__":
    unittest.main()
