"""O formulário do kit recusa domínio que não recebe e-mail, e só esse.

Origem, 02/12/2026: um pedido do kit chegou com ".com.be" no lugar de ".com.br";
o site disse "enviamos" e o e-mail não tinha para onde ir. Cada teste afirma uma
garantia; o DNS é falso, para o teste não depender de rede.
"""

import ast
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import email_dominio as ed  # noqa: E402

DNS = {
    ("empresa.com.br", "MX"): ["mx.a.provedor.com.br."],
    ("so-site.com.br", "MX"): ed.SemResposta,
    ("so-site.com.br", "A"): ["192.0.2.10"],
    ("nulo.com.br", "MX"): ["."],
    ("vazio.com.br", "MX"): ed.SemResposta,
    ("vazio.com.br", "A"): ed.SemResposta,
    ("vazio.com.br", "AAAA"): ed.SemResposta,
    ("dns-fora.com.br", "MX"): ed.Indisponivel,
}


def falso(dominio, tipo):
    resposta = DNS.get((dominio, tipo), ed.Inexistente)
    if isinstance(resposta, type) and issubclass(resposta, Exception):
        raise resposta(dominio)
    return resposta


class QuemRecebeEQuemNao(unittest.TestCase):
    def test_mx_recebe(self):
        self.assertIs(ed.dominio_recebe("empresa.com.br", falso), True)

    def test_sem_mx_mas_com_endereco_recebe(self):
        """RFC 5321 §5.1: sem MX, o A/AAAA é o servidor de e-mail implícito."""
        self.assertIs(ed.dominio_recebe("so-site.com.br", falso), True)

    def test_mx_nulo_nao_recebe(self):
        """RFC 7505: o próprio domínio declara que não recebe."""
        self.assertIs(ed.dominio_recebe("nulo.com.br", falso), False)

    def test_inexistente_e_sem_registro_nao_recebem(self):
        self.assertIs(ed.dominio_recebe("empresa.com.be", falso), False)
        self.assertIs(ed.dominio_recebe("vazio.com.br", falso), False)

    def test_dns_fora_do_ar_nao_recusa_ninguem(self):
        self.assertIsNone(ed.dominio_recebe("dns-fora.com.br", falso))
        self.assertIsNone(ed.verificar("a@dns-fora.com.br", falso).recebe)


class ACorrecaoProvavel(unittest.TestCase):
    def test_o_caso_de_origem_sugere_com_br(self):
        v = ed.verificar("fulano@empresa.com.be", falso)
        self.assertIs(v.recebe, False)
        self.assertEqual(v.sugestao, "fulano@empresa.com.br")
        texto = ed.mensagem(v)
        self.assertIn("empresa.com.be", texto)
        self.assertIn("fulano@empresa.com.br", texto)

    def test_so_sugere_dominio_que_recebe(self):
        v = ed.verificar("fulano@outra.com.be", falso)
        self.assertIs(v.recebe, False)
        self.assertEqual(v.sugestao, "")
        self.assertIn("Confira o endereço", ed.mensagem(v))

    def test_dominio_bom_passa_sem_sugestao(self):
        v = ed.verificar("Fulano@Empresa.com.br", falso)
        self.assertIs(v.recebe, True)
        self.assertEqual(v.sugestao, "")


class OEndpointEOSiteUsamAChecagem(unittest.TestCase):
    MAIN = (SERVER_DIR / "main.py").read_text(encoding="utf-8")

    def _funcao(self, nome):
        for no in ast.walk(ast.parse(self.MAIN)):
            if isinstance(no, ast.AsyncFunctionDef) and no.name == nome:
                return ast.get_source_segment(self.MAIN, no)
        raise AssertionError(nome)

    def test_recusa_antes_de_gravar_e_sem_derrubar_por_dns(self):
        corpo = self._funcao("register_nr1_lead")
        self.assertLess(corpo.index("email_dominio.verificar"),
                        corpo.index("register_marketing_lead"))
        self.assertIn("verificacao.recebe is False", corpo)
        self.assertIn("status_code=422", corpo)
        self.assertIn("froid.lead_email_domain_unverified", corpo)

    def test_a_dependencia_esta_no_requirements(self):
        self.assertIn("dnspython==", (SERVER_DIR / "requirements.txt").read_text())

    def test_o_site_trata_o_422_nos_quatro_idiomas(self):
        js = (REPO / "froid-site-dev" / "site-assets" / "kit-nr1.js").read_text(encoding="utf-8")
        self.assertIn("codigo === 422", js)
        self.assertIn("d.msgDominio", js)
        self.assertIn("d.msgSugestao", js)
        for idioma in ("", "en/", "es/", "fr/"):
            pagina = (REPO / "froid-site-dev" / f"{idioma}nr1" / "apresentacao-nr1.html").read_text(encoding="utf-8")
            janela = pagina[pagina.index('<dialog id="dialogo-kit-nr1"'):]
            janela = janela[: janela.index(">")]
            with self.subTest(idioma=idioma or "pt"):
                self.assertIn('data-msg-dominio="', janela)
                self.assertIn("{dominio}", janela)
                self.assertIn("{sugestao}", janela)


if __name__ == "__main__":
    unittest.main()
