"""Leitura de Governança: quem pode contratar e quanto custa, numa fonte só.

Regra 2.7: o número tem uma fonte. Os limites (estabelecimentos, pessoas na
mesma função) vivem em leitura_governanca.py; o percentual do adicional, em
pricing_nr1.py (decisão do dono, 27/11/2026: 30% para quem optar pela
avaliação horizontal; 01/12/2026: escalonado pelo número de grupos, mais uma
implantação). Proposta, modelo do canal e kit são cópias, e este
arquivo as confere. O site, desde 30/11/2026, diz só que existe um adicional,
sem o percentual — e o glob alcança a próxima página que mencionar o adicional
sem ninguém precisar lembrar.
"""

import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import leitura_governanca  # noqa: E402
import pricing_nr1  # noqa: E402
import proposta_nr1  # noqa: E402

SITE = REPO / "froid-site-dev"
NOMES = ("Leitura de Governança", "Governance Reading", "Lectura de Gobernanza",
         "Lecture de Gouvernance")
PERCENTUAIS = {p for _de, p in pricing_nr1.ESCALONAMENTO_LEITURA_GOVERNANCA}


def paginas_que_citam_o_adicional():
    for pagina in sorted(SITE.rglob("*.html")):
        texto = pagina.read_text(encoding="utf-8")
        if any(nome in texto for nome in NOMES):
            yield pagina, texto


class OSiteCopiaAsFontes(unittest.TestCase):
    def test_a_secao_existe_nos_quatro_idiomas(self):
        for idioma in ("", "en/", "es/", "fr/"):
            with self.subTest(idioma=idioma or "pt"):
                texto = (SITE / f"{idioma}nr1/apresentacao-nr1.html").read_text(encoding="utf-8")
                self.assertIn('id="leitura-de-governanca"', texto)
                self.assertIn('id="adicional-leitura-de-governanca"', texto)

    def test_o_site_diz_que_ha_adicional_e_nao_publica_o_percentual(self):
        """Decisão do dono, 30/11/2026: o site diz somente que existe um
        adicional para quem optar por essa avaliação. O percentual fica na
        proposta personalizada (pricing_nr1), que é onde o valor é calculado."""
        avisos = ("valor adicional", "additional fee", "montant supplémentaire")
        paginas = list(paginas_que_citam_o_adicional())
        self.assertGreaterEqual(len(paginas), 5)
        for pagina, texto in paginas:
            with self.subTest(pagina=str(pagina.relative_to(SITE))):
                self.assertEqual(re.findall(r"\d+\s?%", texto), [])
                self.assertTrue(any(aviso in texto for aviso in avisos))

    def test_os_limites_sao_os_do_modulo(self):
        for pagina, texto in paginas_que_citam_o_adicional():
            if 'id="leitura-de-governanca"' not in texto and "precos-nr1" not in pagina.name:
                continue
            with self.subTest(pagina=str(pagina.relative_to(SITE))):
                self.assertIn(str(leitura_governanca.ESTABELECIMENTOS_MINIMOS), texto)
                self.assertIn(str(leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS), texto)

    def test_o_modelo_de_proposta_do_canal_copia_as_fontes(self):
        modelo = (REPO / "docs" / "comercial" / "modelo-proposta-cliente-final.md").read_text(
            encoding="utf-8")
        trecho = modelo[modelo.index("Leitura de Governança"):]
        trecho = trecho[: trecho.index("## 7.")]
        self.assertEqual({int(n) for n in re.findall(r"(\d+)%", trecho)}, PERCENTUAIS)
        corrido = re.sub(r"\s+", " ", trecho)
        self.assertIn(f"{leitura_governanca.ESTABELECIMENTOS_MINIMOS} ou mais estabelecimentos", corrido)
        self.assertIn(f"ao menos {leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS} pessoas", corrido)

    def test_o_site_nao_promete_resolucao_reduzida_que_nao_existe(self):
        """A leitura só em nível de risco para a liderança foi aprovada em
        26/11/2026 e ainda não foi construída: o inventário mostra a média de
        todo grupo, inclusive dos gerentes. Prometê-la seria rótulo que não
        entrega. Quando existir, este teste vira o contrário."""
        for pagina, texto in paginas_que_citam_o_adicional():
            with self.subTest(pagina=str(pagina.relative_to(SITE))):
                for promessa in ("sem média", "no average", "sin promedio", "sans moyenne"):
                    self.assertNotIn(promessa, texto)

    def test_nada_promete_o_nivel_de_decisao_que_ainda_nao_existe(self):
        """O campo "corporativa, regional ou local" no plano de ação foi
        aprovado e não foi construído. Nem o site nem a proposta o prometem."""
        promessas = ("corporativa, regional ou local", "corporate, regional or local",
                     "corporativa, regional o local", "corporative, régionale ou locale",
                     "nível de decisão")
        textos = [(str(p.relative_to(SITE)), t) for p, t in paginas_que_citam_o_adicional()]
        textos.append(("proposta_nr1.py",
                       (SERVER_DIR / "proposta_nr1.py").read_text(encoding="utf-8")))
        for nome, texto in textos:
            with self.subTest(pagina=nome):
                for promessa in promessas:
                    self.assertNotIn(promessa, texto)

    def test_o_site_explica_como_funciona(self):
        for idioma, marca in (("", "COMO FUNCIONA NA PRÁTICA"), ("en/", "HOW IT WORKS IN PRACTICE"),
                              ("es/", "CÓMO FUNCIONA EN LA PRÁCTICA"),
                              ("fr/", "COMMENT CELA FONCTIONNE EN PRATIQUE")):
            with self.subTest(idioma=idioma or "pt"):
                texto = (SITE / f"{idioma}nr1/apresentacao-nr1.html").read_text(encoding="utf-8")
                secao = texto[texto.index('id="leitura-de-governanca"'):]
                secao = secao[: secao.index("</section>")]
                self.assertIn(marca, secao)
                self.assertEqual(secao.count("<li>"), 4)

    def test_o_site_nao_apresenta_o_adicional_como_obrigatorio(self):
        frases = {
            "": "Não é necessária para cumprir a NR-1",
            "en/": "It is not required to comply with NR-1",
            "es/": "No es necesaria para cumplir la NR-1",
            "fr/": "Elle n’est pas nécessaire pour respecter la NR-1",
        }
        for idioma, frase in frases.items():
            with self.subTest(idioma=idioma or "pt"):
                texto = (SITE / f"{idioma}nr1/apresentacao-nr1.html").read_text(encoding="utf-8")
                self.assertIn(frase, texto)


class APropostaCopiaAsFontes(unittest.TestCase):
    LEAD = dict(empresa="Rede Exemplo S.A.", cnpj="00000000000191", nome="Responsável",
                cargo="RH", email="rh@exemplo.com.br", trabalhadores=600)

    def retrato(self, estabelecimentos):
        return proposta_nr1.montar_retrato(
            lead=dict(self.LEAD, estabelecimentos=estabelecimentos), lead_id="ab",
            tabela=pricing_nr1.TABELA_VIGENTE, procedencia="modulo",
            emitida_em=datetime(2026, 11, 27, tzinfo=timezone.utc),
        )

    def test_o_bloco_so_aparece_a_partir_do_limite(self):
        limite = leitura_governanca.ESTABELECIMENTOS_MINIMOS
        self.assertIsNone(self.retrato(limite - 1)["leitura_governanca"])
        self.assertNotIn("Adicional opcional", proposta_nr1.renderizar(self.retrato(limite - 1)))
        self.assertIn("Adicional opcional", proposta_nr1.renderizar(self.retrato(limite)))

    def test_o_valor_e_o_do_motor_de_preco(self):
        r = self.retrato(40)
        calculo = pricing_nr1.simular(600, 40, pricing_nr1.TABELA_VIGENTE)
        mensal = calculo["monthlyTotalCents"]
        faixas = r["leitura_governanca"]["faixas"]
        self.assertEqual(
            [(f["de"], f["percentual"]) for f in faixas],
            list(pricing_nr1.ESCALONAMENTO_LEITURA_GOVERNANCA),
        )
        for faixa in faixas:
            with self.subTest(faixa=faixa["de"]):
                adicional = pricing_nr1.adicional_leitura_governanca(mensal, faixa["de"])
                self.assertEqual(faixa["mensal"], pricing_nr1.formatar_brl(adicional))
                self.assertEqual(faixa["total_com_adicional"], pricing_nr1.formatar_brl(mensal + adicional))
                self.assertEqual(faixa["implantacao"], pricing_nr1.formatar_brl(
                    pricing_nr1.implantacao_leitura_governanca(mensal + adicional)))
        pagina = proposta_nr1.renderizar(r)
        self.assertIn("na entrega do primeiro relatório", pagina)
        for faixa in faixas:
            self.assertIn(faixa["implantacao"], pagina)

    def test_retrato_de_percentual_unico_continua_dizendo_o_que_propos(self):
        """Proposta emitida antes do escalonamento (27/11 a 01/12/2026)."""
        r = self.retrato(40)
        r["leitura_governanca"] = {"percentual": 30, "mensal": "R$ 1,00",
                                   "total_com_adicional": "R$ 2,00"}
        pagina = proposta_nr1.renderizar(r)
        self.assertIn("30% sobre", pagina)
        self.assertNotIn("Implantação", pagina)

    def test_retrato_antigo_nao_ganha_o_bloco(self):
        """A proposta já enviada continua dizendo o que foi proposto."""
        r = self.retrato(40)
        r.pop("leitura_governanca")
        self.assertNotIn("Adicional opcional", proposta_nr1.renderizar(r))

    def test_nenhum_percentual_escrito_no_texto_da_proposta(self):
        # Percentual de preço ("30% sobre ..."); o "100%" de largura no CSS
        # não é preço.
        fonte = (SERVER_DIR / "proposta_nr1.py").read_text(encoding="utf-8")
        self.assertNotRegex(fonte, r"\b\d+\s?%\s+sobre")


class OPrecoEArredondadoComoAFatura(unittest.TestCase):
    def test_metade_arredonda_para_cima_em_inteiros(self):
        # 2105 centavos x 30% = 631,5 centavos: a fatura cobra 632.
        self.assertEqual(pricing_nr1.adicional_leitura_governanca(2105), 632)
        self.assertEqual(pricing_nr1.adicional_leitura_governanca(2102), 631)
        self.assertEqual(pricing_nr1.adicional_leitura_governanca(0), 0)
        # 2105 x 50% = 1052,5: 1053.
        self.assertEqual(pricing_nr1.adicional_leitura_governanca(2105, 7), 1053)

    def test_o_percentual_sobe_com_o_numero_de_grupos(self):
        """Decisão do dono, 01/12/2026: 1–3 grupos 30%, 4–6 40%, 7+ 50%."""
        esperado = {1: 30, 3: 30, 4: 40, 6: 40, 7: 50, 40: 50}
        for grupos, percentual in esperado.items():
            with self.subTest(grupos=grupos):
                self.assertEqual(pricing_nr1.percentual_leitura_governanca(grupos), percentual)
        with self.assertRaises(ValueError):
            pricing_nr1.percentual_leitura_governanca(0)
        self.assertEqual(
            [(f["de"], f["ate"]) for f in pricing_nr1.faixas_leitura_governanca()],
            [(1, 3), (4, 6), (7, None)],
        )

    def test_a_financeira_do_caso_de_origem(self):
        """900 pessoas, 4 escritórios: os números apresentados ao dono em 01/12/2026."""
        mensal = pricing_nr1.simular(900, 4)["monthlyTotalCents"]
        self.assertEqual(mensal, 1556180)
        adicional = pricing_nr1.adicional_leitura_governanca(mensal, 5)
        self.assertEqual(mensal + adicional, 2178652)
        self.assertEqual(pricing_nr1.implantacao_leitura_governanca(mensal + adicional), 2178652)

    def test_o_adicional_nao_mexe_na_digital_da_tabela(self):
        # A tabela é cópia do motor em TypeScript; o adicional fica fora dela.
        self.assertNotIn("adicional", str(pricing_nr1.canonical_pricing_payload(
            pricing_nr1.TABELA_VIGENTE)).lower())


class OKitCopiaAsFontes(unittest.TestCase):
    def test_o_kit_le_os_limites_e_o_percentual_dos_modulos(self):
        gerador = (REPO / "tools" / "gerar-kit-demonstracao-nr1.py").read_text(encoding="utf-8")
        pagina = gerador[gerador.index("def documento_governanca("):gerador.index("def encerramento(")]
        self.assertIn("leitura_governanca.ESTABELECIMENTOS_MINIMOS", pagina)
        self.assertIn("leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS", pagina)
        # Decisão do dono, 30/11/2026: como no site, o kit diz só que há um
        # adicional; o percentual vem na proposta.
        self.assertNotIn("ESCALONAMENTO_LEITURA_GOVERNANCA", pagina)
        self.assertNotRegex(pagina, r"\d+\s?%")
        self.assertIn("Há um valor adicional", pagina)
        self.assertIn("documento_governanca(p)", gerador)

    def test_a_capa_nao_soma_estabelecimento_como_participante(self):
        gerador = (REPO / "tools" / "gerar-kit-demonstracao-nr1.py").read_text(encoding="utf-8")
        capa = gerador[gerador.index("def capa("):gerador.index("def sumario(")]
        self.assertIn('u["unit_type"] != "site"', capa)
        self.assertNotIn("três grupos", capa)


class QuemPodeContratar(unittest.TestCase):
    def test_limite_de_estabelecimentos(self):
        limite = leitura_governanca.ESTABELECIMENTOS_MINIMOS
        self.assertFalse(leitura_governanca.pode_oferecer(limite - 1))
        self.assertTrue(leitura_governanca.pode_oferecer(limite))
        self.assertFalse(leitura_governanca.pode_oferecer(None))
        self.assertFalse(leitura_governanca.pode_oferecer("x"))

    def test_o_minimo_e_o_piso_de_anonimato_e_atravessar_e_dois_enderecos(self):
        """Revisão de 01/12/2026: o menor nível que preserva a identidade é o
        mesmo piso de qualquer recorte, lido da mesma fonte que o banco aplica;
        os 20 estabelecimentos e 40 pessoas de antes deixavam clientes de fora
        sem proteger ninguém a mais."""
        import nr1_compliance

        self.assertEqual(leitura_governanca.PESSOAS_NA_FUNCAO_MINIMAS, nr1_compliance.MIN_COHORT_CUT)
        self.assertEqual(leitura_governanca.ESTABELECIMENTOS_MINIMOS, 2)

    def test_grupo_pequeno_mostra_quantas_respostas_precisa(self):
        import nr1_compliance

        sit = leitura_governanca.situacao_do_grupo("Venda", 4, 50)
        self.assertTrue(sit["convidavel"])
        self.assertEqual(sit["respostas_exigidas"], nr1_compliance.required_sample(50))
        self.assertTrue(sit["censo"])
        grande = leitura_governanca.situacao_do_grupo("Venda", 4, 350)
        self.assertFalse(grande["censo"])


class ASecaoDaNr1NoSiteCitaALetraDaNorma(unittest.TestCase):
    """Seção "Empregados, terceirizados e prestadores" (01/12/2026): o texto de
    cada subitem citado em português é o literal da Portaria MTE 1.419/2024."""

    def test_existe_nos_quatro_idiomas(self):
        for idioma in ("", "en/", "es/", "fr/"):
            with self.subTest(idioma=idioma or "pt"):
                texto = (SITE / f"{idioma}nr1/apresentacao-nr1.html").read_text(encoding="utf-8")
                self.assertIn('id="prestadores-e-terceirizados"', texto)
                for subitem in ("1.5.8.1", "1.5.8.1.1", "1.5.8.1.2", "1.5.8.2", "1.5.8.3", "1.5.8.4"):
                    self.assertIn(f"<th>{subitem}</th>", texto)

    def test_citacoes_em_portugues_sao_literais(self):
        norma = re.sub(r"\s+", " ", (REPO / "docs" / "normas" / "primarias" /
                       "NR1-cap-1.5-texto-integral-portaria-1419-2024.md").read_text(encoding="utf-8"))
        site = (SITE / "nr1" / "apresentacao-nr1.html").read_text(encoding="utf-8")
        citacoes = re.findall(r"<tr><th>(1\.5\.8[.0-9]*)</th><td>“([^”]+)”", site)
        self.assertEqual(len(citacoes), 6)
        for subitem, texto in citacoes:
            with self.subTest(subitem=subitem):
                self.assertIn(texto, norma)

    def test_outros_idiomas_avisam_que_e_traducao_livre(self):
        for idioma, aviso in (("en/", "free translation"), ("es/", "traducción libre"),
                              ("fr/", "traduction libre")):
            with self.subTest(idioma=idioma):
                texto = (SITE / f"{idioma}nr1/apresentacao-nr1.html").read_text(encoding="utf-8")
                self.assertIn(aviso, texto)


if __name__ == "__main__":
    unittest.main()
