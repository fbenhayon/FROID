"""Os espelhos do Portao A nao podem divergir da fonte.

A decisao de liberar resultado e do SQL (froid_nr1_required_sample, migration
025). Mas tres superficies repetem a mesma aritmetica porque precisam avisar
ANTES de existir campanha ou de haver requisicao ao servidor:

  - nr1_compliance.required_sample      — para a API explicar a supressao
  - froid-site/diagnostico-nr1.html     — a calculadora publica de porte
                                          (saiu do site; ver a lapide abaixo)
  - froid-dashboard .../nr1-representatividade.ts — o cadastro da empresa

Espelho que diverge e pior que espelho ausente: o diagnostico publico prometia
resultado a partir de ~75 trabalhadores, numero de quando o unico portao era o
de anonimato. Com o portao de representatividade no ar, a mesma empresa de 150
pessoas recebia "liberado" da pagina e painel vazio do banco — exatamente o
contrario do que a pagina existe para fazer.
"""

import re
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

REPO = SERVER_DIR.parent
DIAGNOSTICO = REPO / "froid-site-dev" / "diagnostico-nr1.html"
ESPELHO_TS = REPO / "froid-dashboard" / "src" / "lib" / "nr1-representatividade.ts"

from nr1_compliance import (  # noqa: E402
    CENSUS_THRESHOLD,
    CONFIDENCE_Z,
    MARGIN_OF_ERROR,
    MIN_COHORT_CUT,
    MIN_COHORT_TOTAL,
)


def _numero(texto: str, padrao: str) -> float:
    achado = re.search(padrao, texto)
    if not achado:
        raise AssertionError(f"nao encontrei {padrao!r}")
    return float(achado.group(1))


class ACalculadoraPublicaSaiuDoSite(unittest.TestCase):
    """Lapide: froid-site-dev/diagnostico-nr1.html e as tres traducoes.

    A calculadora publica de porte era o espelho dos cinco numeros no site, e
    duas classes deste arquivo conferiam cada copia (portugues e os tres
    idiomas). A pagina saiu do site na reorganizacao do NR-1 (commit 63683abb,
    Apresentacao como primeira pagina); as classes ficaram lendo um arquivo
    que nao existia mais e falhavam desde entao. Retiradas em 04/12/2026.

    O que continua valendo, agora sobre TODAS as paginas do site:
      - nenhuma copia do piso (PISO_CAMPANHA = numero) volta ao site sem entrar
        na lista coberta abaixo (NenhumEspelhoFicouDeFora);
      - nenhum porte fixo ("75 trabalhadores") volta a ser prometido: o numero
        depende do efetivo desde a migration 025.
    """

    def test_a_calculadora_nao_voltou_sem_teste(self):
        self.assertFalse(
            DIAGNOSTICO.exists(),
            "diagnostico-nr1.html voltou: restaure as classes que conferem os "
            "cinco numeros (git log deste arquivo) antes de publica-la",
        )

    def test_nenhuma_pagina_promete_porte_fixo(self):
        paginas = sorted((REPO / "froid-site-dev").rglob("*.html"))
        self.assertTrue(paginas, "o glob do site nao achou pagina nenhuma")
        for pagina in paginas:
            html = pagina.read_text(encoding="utf-8", errors="ignore")
            with self.subTest(pagina=str(pagina.relative_to(REPO))):
                self.assertNotRegex(
                    html,
                    r"(?<![0-9])7[05]\s*(trabalhadores|pessoas|workers|employees|"
                    r"trabajadores|personas|travailleurs|personnes)",
                )


class EspelhoDoPainel(unittest.TestCase):
    """froid-dashboard/src/lib/nr1-representatividade.ts espelha os mesmos."""

    @classmethod
    def setUpClass(cls):
        cls.ts = ESPELHO_TS.read_text(encoding="utf-8")

    def test_os_cinco_numeros_conferem(self):
        self.assertEqual(
            _numero(self.ts, r"PISO_CAMPANHA = ([0-9.]+);"), MIN_COHORT_TOTAL
        )
        self.assertEqual(
            _numero(self.ts, r"PISO_RECORTE = ([0-9.]+);"), MIN_COHORT_CUT
        )
        self.assertEqual(_numero(self.ts, r"AMOSTRA_Z = ([0-9.]+);"), CONFIDENCE_Z)
        self.assertEqual(
            _numero(self.ts, r"AMOSTRA_MARGEM = ([0-9.]+);"), MARGIN_OF_ERROR
        )
        self.assertEqual(
            _numero(self.ts, r"AMOSTRA_CORTE_CENSO = ([0-9.]+);"), CENSUS_THRESHOLD
        )

    def test_efetivo_nao_declarado_devolve_nulo(self):
        """Zero seria o atalho para desligar o portao, aqui como no SQL."""
        self.assertIn("return null", self.ts)
        self.assertRegex(self.ts, r"populacao\s*<=\s*0.*\n?.*return null")


class NenhumEspelhoFicouDeFora(unittest.TestCase):
    """O quarto espelho existia e este arquivo nao olhava para ele.

    tools/simulador_nr1.py carregava a propria copia do piso de campanha e
    sobreviveu a migration 027 sem quebrar teste nenhum — ou seja, teria posto
    o numero antigo numa planilha de PROPOSTA COMERCIAL, que e o pior lugar
    possivel para um numero desatualizado sair.

    A correcao foi fazer o simulador importar de nr1_compliance. Este teste
    guarda os dois lados: que ele importa, e que ninguem reintroduza uma copia.
    """

    def test_o_simulador_importa_os_pisos_em_vez_de_copia_los(self):
        fonte = (SERVER_DIR / "tools" / "simulador_nr1.py").read_text(encoding="utf-8")
        self.assertIn(
            "from nr1_compliance import MIN_COHORT_CUT, MIN_COHORT_TOTAL", fonte
        )
        self.assertIn("PISO_CAMPANHA = MIN_COHORT_TOTAL", fonte)
        self.assertIn("PISO_RECORTE = MIN_COHORT_CUT", fonte)
        self.assertNotRegex(fonte, r"PISO_CAMPANHA\s*=\s*\d")
        self.assertNotRegex(fonte, r"PISO_RECORTE\s*=\s*\d")

    def test_todo_espelho_conhecido_esta_coberto_por_este_arquivo(self):
        """Lista explicita, para a proxima copia ser uma decisao e nao um acaso.

        Quem criar um quinto espelho e nao o acrescentar aqui esta escolhendo
        deixa-lo divergir. O teste nao impede — nada impede — mas faz a escolha
        aparecer em vez de acontecer sozinha.
        """
        cobertos = {
            ESPELHO_TS,
            SERVER_DIR / "tools" / "simulador_nr1.py",
        }
        for caminho in cobertos:
            with self.subTest(espelho=caminho.name):
                self.assertTrue(caminho.exists(), f"{caminho} sumiu")

        suspeitos = set()
        for raiz, padrao in (
            (REPO / "froid-site-dev", "*.html"),
            (REPO / "froid-dashboard" / "src", "*.ts"),
            (SERVER_DIR / "tools", "*.py"),
        ):
            for arquivo in raiz.rglob(padrao):
                texto = arquivo.read_text(encoding="utf-8", errors="ignore")
                if re.search(r"PISO_CAMPANHA\s*=\s*\d", texto):
                    suspeitos.add(arquivo)
        self.assertEqual(
            suspeitos - cobertos,
            set(),
            "espelho do piso fora da lista coberta: "
            f"{[str(p) for p in suspeitos - cobertos]}",
        )


if __name__ == "__main__":
    unittest.main()
