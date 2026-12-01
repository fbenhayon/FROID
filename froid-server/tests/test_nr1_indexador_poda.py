"""O indexador do Explica NR-1 nao deixa versao superada no indice.

O caso, 01/12/2026: um --reset em producao derrubou o acervo de 661 para 600
trechos, e toda a diferenca estava nos contratos (95 -> 33). Os 33 batiam com
as secoes vigentes. Os outros 62 nao vinham de documento vigente nenhum e, o
mais provavel, eram versoes superadas acumuladas por reindexacoes sem --reset:
o id do trecho muda com a fonte, e o upsert so acrescenta.
"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
for caminho in (str(SERVER), str(SERVER / "tools")):
    if caminho not in sys.path:
        sys.path.insert(0, caminho)

import indexar_nr1_explica as indexador  # noqa: E402


class ColecaoFalsa:
    def __init__(self, ids):
        self.ids = list(ids)
        self.chamadas_delete = 0

    def get(self, include=None):
        return {"ids": list(self.ids)}

    def delete(self, ids):
        self.chamadas_delete += 1
        self.ids = [i for i in self.ids if i not in set(ids)]


class PodaDeOrfaos(unittest.TestCase):
    def test_apaga_o_que_nenhuma_fonte_atual_produz(self):
        colecao = ColecaoFalsa(["contrato-v13", "contrato-v14", "nota-velha", "nota"])
        removidos = indexador.podar_orfaos(colecao, ["contrato-v14", "nota"])
        self.assertEqual(removidos, 2)
        self.assertEqual(sorted(colecao.ids), ["contrato-v14", "nota"])

    def test_nao_apaga_nada_quando_o_indice_ja_esta_em_dia(self):
        colecao = ColecaoFalsa(["a", "b"])
        self.assertEqual(indexador.podar_orfaos(colecao, ["a", "b"]), 0)
        self.assertEqual(colecao.chamadas_delete, 0)

    def test_apaga_em_lotes(self):
        colecao = ColecaoFalsa([f"velho-{n}" for n in range(1200)] + ["atual"])
        removidos = indexador.podar_orfaos(colecao, ["atual"], lote=500)
        self.assertEqual(removidos, 1200)
        self.assertEqual(colecao.chamadas_delete, 3)
        self.assertEqual(colecao.ids, ["atual"])


class PodaDepoisDaGravacao(unittest.TestCase):
    """Podar antes do upsert deixaria o acervo vazio se a gravacao falhasse."""

    def test_main_poda_so_depois_do_upsert(self):
        fonte = (SERVER / "tools" / "indexar_nr1_explica.py").read_text(encoding="utf-8")
        main = next(
            no
            for no in ast.walk(ast.parse(fonte))
            if isinstance(no, ast.FunctionDef) and no.name == "main"
        )
        linhas = {"upsert": [], "podar_orfaos": []}
        for no in ast.walk(main):
            if isinstance(no, ast.Call):
                alvo = no.func
                nome = alvo.attr if isinstance(alvo, ast.Attribute) else getattr(alvo, "id", "")
                if nome in linhas:
                    linhas[nome].append(no.lineno)
        self.assertEqual(len(linhas["podar_orfaos"]), 1, "main precisa podar uma vez")
        self.assertTrue(linhas["upsert"], "main sem upsert")
        self.assertGreater(min(linhas["podar_orfaos"]), max(linhas["upsert"]))


if __name__ == "__main__":
    unittest.main()
