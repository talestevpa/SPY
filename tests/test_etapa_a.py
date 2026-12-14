"""Segmentos, perfil com sugestões, financeiro geral, reajuste e contrato lido pela IA."""
import base64
import importlib
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import auth, busca, config, contratos, ia, pncp, segmentos, sugestoes
from radar.db import Banco
from test_radar import item_pncp


class TesteSegmentos(unittest.TestCase):
    def test_classificar(self):
        self.assertEqual(segmentos.classificar("Reforma e ampliação da Escola Municipal"), ",obras,")
        self.assertEqual(segmentos.classificar("Aquisição de medicamentos para a farmácia básica"), ",saude,")
        self.assertEqual(segmentos.classificar("Gêneros alimentícios para a merenda escolar"), ",alimentacao,educacao,")
        self.assertIn("veiculos", segmentos.classificar("Fornecimento de combustível (gasolina e diesel)"))
        self.assertIsNone(segmentos.classificar("Contratação diversa"))

    def test_reajuste(self):
        c = {"vigencia_inicio": "2026-03-10", "status": "ativo"}
        self.assertEqual(contratos.proximo_reajuste(c, date(2026, 12, 14)), "2027-03-10")
        self.assertEqual(contratos.proximo_reajuste({**c, "data_base": "2025-12-01"}, date(2026, 12, 14)), "2027-12-01")
        self.assertIsNone(contratos.proximo_reajuste({**c, "status": "encerrado"}, date(2026, 12, 14)))


class TesteBanco(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        itens = [item_pncp(1, "Aquisição de pneus para a frota municipal", 80000, dias=10),
                 item_pncp(2, "Reforma da escola municipal", 900000, dias=10),
                 item_pncp(3, "Pneus e câmaras para máquinas pesadas", 3000000, dias=10),
                 item_pncp(4, "Serviços de limpeza predial", 50000, dias=10),
                 item_pncp(5, "Pneus usados para recapagem", 20000, dias=10)]
        pncp.salvar(self.b, [pncp.converter(i) for i in itens])
        with self.b.escrita() as con:
            con.execute("INSERT INTO usuarios (usuario, senha_hash, admin) VALUES ('a','x',1)")

    def tearDown(self):
        self.dir.cleanup()

    def test_segmento_na_busca(self):
        r = busca.pesquisar(self.b, busca.Filtros(somente_abertas=False, segmento=["obras"]))
        self.assertEqual([x["objeto"] for x in r["itens"]], ["Reforma da escola municipal"])
        self.assertIn("obras", r["itens"][0]["segmentos"])
        op = busca.opcoes(self.b)
        self.assertTrue(any(s["chave"] == "veiculos" and s["total"] >= 2 for s in op["segmentos"]))

    def test_sugestoes(self):
        agora = datetime.now()
        self.assertFalse(sugestoes.sugerir(self.b, 1, agora)["configurado"])
        sugestoes.gravar(self.b, 1, {"palavras": "pneus, câmara de ar", "excluir": "usados", "segmentos": ["veiculos"],
                                     "ufs": ["SP", "XX"], "valor_min": "10.000", "valor_max": "500000"})
        p = sugestoes.ler(self.b, 1)
        self.assertEqual((p["ufs"], p["valor_min"], p["palavras"]), (["SP"], 10000.0, ["pneus", "câmara de ar"]))
        r = sugestoes.sugerir(self.b, 1, agora)
        objs = [x["objeto"] for x in r["itens"]]
        self.assertNotIn("Pneus usados para recapagem", objs)            # palavra excluída
        self.assertEqual(objs[0], "Aquisição de pneus para a frota municipal")  # valor na faixa
        self.assertGreater(r["itens"][0]["nota"], r["itens"][1]["nota"])
        self.assertTrue(r["itens"][0]["motivos"])

    def test_financeiro_geral(self):
        hoje = date(2026, 12, 14)
        with self.b.escrita() as con:
            cid = con.execute("INSERT INTO contratos (empresa, objeto, orgao) VALUES ('E', 'Obra', 'Prefeitura X')").lastrowid
            con.executemany("INSERT INTO contrato_financeiro (contrato_id, tipo, data, valor, vencimento, situacao) VALUES (?,?,?,?,?,?)",
                            [(cid, "nota_fiscal", "2026-11-05", 1000, "2026-12-05", "pendente"),
                             (cid, "nota_fiscal", "2026-10-05", 500, "2026-11-05", "paga"),
                             (cid, "pagamento", "2026-11-10", 500, None, None)])
        f = contratos.financeiro_geral(self.b, "E", hoje)
        self.assertEqual((f["meses"][10]["faturado"], f["meses"][10]["recebido"], f["meses"][9]["faturado"]), (1000, 500, 500))
        self.assertEqual((f["orgaos"][0]["a_receber"], len(f["atrasadas"]), f["atrasadas"][0]["dias"]), (1000, 1, 9))

    def test_ia_contrato(self):
        resposta = '```json\n{"numero":"12/2026","orgao":"Prefeitura","objeto":"Obra","valor_inicial":1500.5,"vigencia_fim":"2027-06-30","gestor_email":null,' \
                   '"itens":[{"descricao":"Cimento","quantidade":10,"valor_unitario":30}]}\n```'
        with mock.patch("radar.ia.texto_arquivo", return_value=("texto do contrato " * 50, None)), \
                mock.patch("radar.ia._chamar", return_value=resposta):
            r = ia.ler_contrato(b"x", "c.pdf")
        self.assertEqual((r["dados"]["numero"], r["dados"]["valor_inicial"], len(r["itens"])), ("12/2026", 1500.5, 1))
        self.assertNotIn("gestor_email", r["dados"])


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteRotas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.adm = {"uid": 1, "adm": True}
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Aquisição de pneus", 80000, dias=10))])

    def tearDown(self):
        self.dir.cleanup()

    def test_rotas(self):
        m = self.m
        self.assertEqual(len(m.ver_perfil(self.adm)["segmentos"]), len(segmentos.NOMES))
        m.salvar_perfil({"palavras": ["pneus"]}, self.adm)
        self.assertEqual(m.licitacoes_sugeridas(self.adm)["itens"][0]["objeto"], "Aquisição de pneus")
        self.assertTrue(m.painel(self.adm)["licitacoes"]["sugestoes"]["configurado"])
        self.assertEqual(m.financeiro_dos_contratos(self.adm)["meses"], [])
        config.ANTHROPIC_API_KEY = ""
        with self.assertRaises(m.HTTPException) as e:
            m.ler_contrato_pdf({"arquivo": {"nome": "c.pdf", "conteudo": base64.b64encode(b"%PDF").decode()}}, self.adm)
        self.assertEqual(e.exception.status_code, 503)
        cid = m.criar_contrato({"objeto": "Obra", "data_base": "2026-01-10", "indice_reajuste": "IPCA"}, self.adm)["id"]
        self.assertEqual(m.ver_contrato(cid, self.adm)["data_base"], "2026-01-10")


if __name__ == "__main__":
    unittest.main()
