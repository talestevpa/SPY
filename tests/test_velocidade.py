"""O que deixa o Spy rápido não pode mudar as respostas nem misturar empresas."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from radar import busca, consorcio, memoria, pncp, protecao
from radar.db import Banco
from test_radar import item_pncp


class TesteVelocidade(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.cam = os.path.join(self.dir.name, "t.db")
        self.b = Banco(self.cam)

    def tearDown(self):
        self.dir.cleanup()

    def por(self, q):
        return busca.pesquisar(self.b, busca.Filtros(q=q))["total"]

    def test_busca_guardada_se_renova(self):
        pncp.salvar(self.b, [pncp.converter(item_pncp(i, f"Merenda escolar {i}", i * 10, dias=i)) for i in range(1, 8)])
        p1 = busca.pesquisar(self.b, busca.Filtros(q="merenda", por_pagina=3))
        p3 = busca.pesquisar(self.b, busca.Filtros(q="merenda", por_pagina=3, pagina=3))
        self.assertEqual((p1["total"], p1["paginas"], len(p1["itens"]), len(p3["itens"])), (7, 3, 3, 1))
        self.assertNotIn("_rid", p1["itens"][0])
        p1["itens"][0]["salvo"] = True                                  # marca de uma empresa não vaza para outra
        self.assertNotIn("salvo", busca.pesquisar(self.b, busca.Filtros(q="merenda", por_pagina=3))["itens"][0])
        pncp.salvar(self.b, [pncp.converter(item_pncp(9, "Merenda nova", 5, dias=1))])
        self.assertEqual(self.por("merenda"), 8)

    def test_coleta_igual_nao_regrava(self):
        reg = lambda o: [pncp.converter(item_pncp(1, o, 10, dias=2))]
        a, b = reg("Compra de merenda"), reg("Compra de pneus")
        b[0]["data_sessao"] = a[0]["data_sessao"]
        pncp.salvar(self.b, [dict(a[0])])
        v = memoria._versao
        self.assertEqual(pncp.salvar(self.b, [dict(a[0])]), (0, 1))
        self.assertEqual(memoria._versao, v)
        pncp.salvar(self.b, [dict(b[0])])                               # mudou o texto: a busca acompanha
        self.assertEqual((self.por("merenda"), self.por("pneus")), (0, 1))

    def test_banco_antigo_ganha_o_gatilho_novo(self):
        with self.b.escrita() as con:
            novo = con.execute("SELECT sql FROM sqlite_master WHERE name='lic_au'").fetchone()[0]
            con.execute("DROP TRIGGER lic_au")
            con.execute(novo.split("WHEN")[0] + "BEGIN" + novo.split("BEGIN")[1])
        b2 = Banco(self.cam)
        with b2.conexao() as con:
            self.assertIn("WHEN", con.execute("SELECT sql FROM sqlite_master WHERE name='lic_au'").fetchone()[0])
        self.test_coleta_igual_nao_regrava()

    def test_escritorio_na_mesma_internet(self):
        ip = "203.0.113.7"
        for k in range(20):                                             # 20 pessoas, 100 pedidos cada
            self.assertFalse(any(protecao.pedido(ip, f"login-{k}") for _ in range(100)))
        self.assertTrue(any(protecao.pedido(ip, "login-x") for _ in range(901)))
        self.assertTrue(any(protecao.pedido("203.0.113.8") for _ in range(901)))

    def test_consorcio_continua_igual(self):
        for t in ("Vedada a participação de CONSÓRCIOS", "é vedada a participação de empresas em consorcio."):
            self.assertEqual(consorcio.analisar_texto(t)["situacao"], consorcio.VEDADO)
        self.assertEqual(consorcio.analisar_texto("Compra de papel")["situacao"], consorcio.NAO_INFORMADO)


if __name__ == "__main__":
    unittest.main()
