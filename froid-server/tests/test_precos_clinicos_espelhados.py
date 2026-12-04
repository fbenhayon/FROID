"""O preco publicado do FROID Psique confere com o que o servidor cobra.

SAO DOIS PRODUTOS, COM PRECOS QUE NAO SE MISTURAM
-------------------------------------------------
`test_precos_nr1_espelhados` guarda o FROID Psicossocial (NR-1): base por
estabelecimento mais faixas por trabalhador, vendido a empresa. Este arquivo
guarda o outro: FROID Psique, pacotes de sessao vendidos ao profissional.

Os dois nunca compartilham numero, e a separacao nao e por convencao — e por
construcao. A varredura do NR-1 so olha valores seguidos de "por trabalhador";
esta so olha pacotes de sessao. A pagina generica `precos.html` foi removida:
Psique e NR-1 agora vivem em paginas especificas, que podem se apontar por
link sem copiar valores uma da outra.

A FONTE AQUI E O SERVIDOR, NAO UMA TABELA DECLARADA
---------------------------------------------------
No NR-1 a fonte tinha de ser declarada no teste, porque preco de NR-1 nao existe
em codigo — vive so em paginas e documentos. Aqui existe: `SESSION_PACKAGES` em
`subscriptions.py` e o que de fato vira cobranca. Entao o teste compara o site
CONTRA o servidor, e nao contra uma copia minha do servidor.

O QUE ESTE TESTE ACHOU EM 05/09/2026
------------------------------------
O site anuncia FROID MASTER com 200 sessoes por R$ 4.888,00. O servidor tem
`master_25`: 25 sessoes por R$ 20,00. Nao existe pacote de 200 em
`subscriptions.py`, nem variavel `STRIPE_PRICE_*` correspondente no
docker-compose.

Nao houve cobranca errada: o botao do MASTER e "Falar com a equipe", nao um
checkout. O risco e o dia em que alguem ligar o checkout do MASTER — ele cai no
unico pacote `master` que existe e cobra R$ 20,00 por 25 sessoes no lugar de
R$ 4.888,00 por 200. Um duzentos e quarenta e quatro avos do preco, em silencio.

O dono confirmou em 05/09/2026 que 200 sessoes por R$ 4.888,00 e a oferta real,
e que vai cadastrar o pacote no Stripe. Ate la a lacuna fica DECLARADA abaixo,
com data e motivo, em vez de deixar a bateria vermelha ou — pior — o teste
passar fingindo que nao ha nada a fazer. Quando o pacote entrar em
`SESSION_PACKAGES`, apague a entrada de PENDENTES e o teste fecha sozinho.
"""

import importlib.util
import re
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
REPO = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def _catalogo_do_servidor() -> dict:
    """Le `SESSION_PACKAGES` sem importar o modulo inteiro."""
    origem = (SERVER_DIR / "subscriptions.py").read_text(encoding="utf-8")
    import ast

    arvore = ast.parse(origem)
    for no in arvore.body:
        alvo = None
        if isinstance(no, ast.AnnAssign) and isinstance(no.target, ast.Name):
            alvo = no.target.id
        elif isinstance(no, ast.Assign) and isinstance(no.targets[0], ast.Name):
            alvo = no.targets[0].id
        if alvo == "SESSION_PACKAGES":
            return ast.literal_eval(no.value)
    raise AssertionError("nao achei SESSION_PACKAGES em subscriptions.py")


CATALOGO = _catalogo_do_servidor()

# Pacote anunciado no site que AINDA nao existe no servidor. Cada entrada e uma
# divida com data e dono, nao uma permissao permanente.
PENDENTES = {
    # (sessoes, total em centavos): motivo
    (200, 488800): "MASTER 200 sessoes — oferta real confirmada em 05/09/2026; "
                   "aguarda cadastro no Stripe e entrada em SESSION_PACKAGES",
}

PACOTE = re.compile(
    r'<span class="qtd">(\d+)\s*(?:sess[^<]*|créditos de atendimento)</span>\s*'
    r'<span class="valor">R\$\s*([\d.,]+)',
    re.IGNORECASE,
)


def _centavos(texto: str) -> int:
    return int(round(float(texto.replace(".", "").replace(",", ".")) * 100))


def _pacotes_publicados():
    pagina = (REPO / "froid-site-dev" / "psique" / "precos-psique.html").read_text(encoding="utf-8")
    return [(int(s), _centavos(v)) for s, v in PACOTE.findall(pagina)]


class OSitePublicaOQueOServidorCobra(unittest.TestCase):
    def test_a_varredura_encontra_os_pacotes(self):
        """Invertido em 01/10/2026: zero preco embutido E o estado correto.

        Na Etapa 0 da Fase 6 a pagina publica virou V2 e passou a consultar os
        precos ao vivo pela API — nenhum pacote pode mais estar cravado no
        HTML (test_psique_phase5 guarda a proibicao pelo lado V2). A varredura
        V1 deste arquivo perdeu o objeto; agora ela VETA a volta de qualquer
        preco de pacote embutido na pagina.
        """
        self.assertEqual([], _pacotes_publicados(),
                         "precos-psique.html voltou a ter preco de pacote embutido")

    def test_todo_pacote_publicado_existe_no_servidor_com_o_mesmo_preco(self):
        do_servidor = {
            (int(p["sessions"]), int(p["prices"]["brl"]["total_amount_minor"]))
            for p in CATALOGO.values()
        }
        divergentes = []
        for sessoes, total in _pacotes_publicados():
            if (sessoes, total) in do_servidor:
                continue
            if (sessoes, total) in PENDENTES:
                continue
            divergentes.append(
                "site anuncia %d sessoes por R$ %s e o servidor nao tem esse pacote"
                % (sessoes, ("%.2f" % (total / 100)).replace(".", ","))
            )
        self.assertEqual(
            [],
            divergentes,
            "preco publicado sem cobranca correspondente:\n  " + "\n  ".join(divergentes),
        )

    def test_cada_pendencia_ainda_e_uma_pendencia(self):
        """Quando o pacote entrar no servidor, esta entrada tem de sair daqui.

        Sem isto, a excecao viraria permanente: o pacote passaria a existir e o
        teste continuaria aceitando qualquer preco para ele, que e como uma
        ressalva temporaria vira um buraco definitivo.
        """
        do_servidor = {
            (int(p["sessions"]), int(p["prices"]["brl"]["total_amount_minor"]))
            for p in CATALOGO.values()
        }
        resolvidas = [p for p in PENDENTES if p in do_servidor]
        self.assertEqual(
            [],
            resolvidas,
            "pacote ja existe no servidor — remova de PENDENTES: %s" % (resolvidas,),
        )

    def test_o_plano_master_do_servidor_nao_e_a_oferta_publicada(self):
        """A lapide do defeito, agora fechada por remocao.

        `master_25` (25 sessoes por R$ 20,00) era pacote de homologacao e
        VAZOU para a tela publica de cadastro; o proprietario ordenou a
        remocao em 01/10/2026. Este teste agora veta o retorno de qualquer
        pacote `master` que nao seja a oferta real anunciada (200 sessoes
        por R$ 4.888,00). Enquanto ela nao for cadastrada no Stripe, o
        catalogo nao pode ter pacote `master` nenhum.
        """
        masters = {k: v for k, v in CATALOGO.items() if v.get("plan_code") == "master"}
        for codigo, pacote in masters.items():
            self.assertEqual(
                (200, 488800),
                (int(pacote["sessions"]), int(pacote["prices"]["brl"]["total_amount_minor"])),
                "pacote master %r nao e a oferta real de 200 sessoes por "
                "R$ 4.888,00 — o master_25 de R$ 20,00 foi removido em "
                "01/10/2026 e nao pode voltar" % (codigo,),
            )

    def test_os_dois_produtos_nao_compartilham_tabela(self):
        """Psique e NR-1 apontam um para o outro por LINK, sem copiar valor.

        Copiar seria criar o quinto espelho de um preco que ja tem quatro, e
        entre produtos diferentes — a divergencia mais dificil de perceber.
        """
        psique = (REPO / "froid-site-dev" / "psique" / "precos-psique.html").read_text(encoding="utf-8")
        nr1 = (REPO / "froid-site-dev" / "nr1" / "precos-nr1.html").read_text(encoding="utf-8")
        # Desde 09/11/2026 (commit 9e99f4d2, determinacao do dono) as paginas
        # do Psique nao tem link de corpo para outras paginas: ficam header e
        # rodape. O caminho para o NR-1 sai de la, para a Apresentacao, que e
        # onde os precos do NR-1 estao desde 23/11/2026. Exigir
        # "precos-nr1.html" aqui falhava desde entao.
        self.assertIn('href="../nr1/apresentacao-nr1.html"', psique, "Psique nao aponta para o NR-1")
        self.assertIn("precos-psique.html", nr1, "NR-1 nao aponta para precos Psique")
        self.assertNotIn("por trabalhador", psique)
        self.assertNotIn("Faixa 1", psique)
        self.assertNotIn('id="pv2-ofertas"', nr1)


if __name__ == "__main__":
    unittest.main()
