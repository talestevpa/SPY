"""Acompanhamento de licitações (PNCP simulado) e licitações passadas."""
import importlib
import os
import sys
import tempfile
import unittest
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import acompanhamento, auth, passadas, pncp
from radar.db import Banco
from test_radar import item_pncp

LIC = "12345678000190-1-000001/2026"


class PncpFalso:
    def __init__(self):
        self.situacao = "Divulgada no PNCP"
        self.sessao = "2026-12-20T09:00:00"
        self.arquivos = [{"sequencialDocumento": 1, "titulo": "Edital", "tipoDocumentoNome": "Edital", "url": "http://x/1"}]
        self.resultado = []

    def __call__(self, url):
        if url.endswith("/arquivos"):
            return self.arquivos
        if "/itens?" in url:
            return [{"numeroItem": 1, "descricao": "Pneu 275/80", "situacaoCompraItemNome": "Em andamento" if not self.resultado else "Homologado",
                     "temResultado": bool(self.resultado)}]
        if url.endswith("/itens/1/resultados"):
            return self.resultado
        if "/compras/2026/1" in url:
            if "/api/consulta/" not in url:   # o PNCP desativou o endereço antigo do detalhe
                raise AssertionError("endereço antigo do PNCP: " + url)
            return {"situacaoCompraNome": self.situacao, "dataEncerramentoProposta": self.sessao,
                    "valorTotalHomologado": 900.0 if self.resultado else None}
        if "api/search" in url:
            return {"total": 1, "items": [{"numero_controle_pncp": LIC, "title": "Pregão 1/2026", "description": "Pneus",
                                           "orgao_nome": "PREFEITURA X", "orgao_cnpj": "12345678000190", "ano": "2026",
                                           "numero_sequencial": "1", "uf": "CE", "municipio_nome": "Sobral",
                                           "valor_total_homologado": 900.0, "tem_resultado": True, "situacao_nome": "Divulgada no PNCP"}]}
        raise AssertionError(url)


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteAcompanhamento(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.u = {"uid": 1, "adm": True}
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Pneus", 1000, dias=5))])
        with self.b.escrita() as con:
            con.execute("UPDATE usuarios SET cnpj='11222333000181' WHERE id=1")
        self.m.salvar(self.m.NovoSalvo(licitacao_id=LIC), self.u)

    def tearDown(self):
        self.dir.cleanup()

    def test_movimentacoes_e_avisos(self):
        f = PncpFalso()
        avisados = []
        with mock.patch("radar.acompanhamento.avisos.avisar", side_effect=lambda b, uid, t, x, **k: avisados.append(t)):
            self.assertEqual(acompanhamento.verificar(self.b, LIC, f), [])          # 1ª vez: só guarda a foto
            self.assertEqual(acompanhamento.pendentes(self.b), [])                    # conferida agora
            f.sessao = "2026-12-22T10:00:00"
            f.arquivos.append({"sequencialDocumento": 2, "titulo": "Esclarecimento 1", "tipoDocumentoNome": "Esclarecimento"})
            f.situacao = "Suspensa"
            ev = acompanhamento.verificar(self.b, LIC, f)
            self.assertEqual({e["tipo"] for e in ev}, {"situacao", "data", "documento"})
            f.situacao = "Divulgada no PNCP"
            f.resultado = [{"niFornecedor": "11.222.333/0001-81", "nomeRazaoSocialFornecedor": "MINHA EMPRESA",
                            "valorUnitarioHomologado": 900, "quantidadeHomologada": 1}]
            ev = acompanhamento.verificar(self.b, LIC, f)
            self.assertIn("resultado", {e["tipo"] for e in ev})
        self.assertTrue(any("Suspensa" in t for t in avisados))
        self.assertTrue(any("Sua empresa venceu o item 1" in t for t in avisados))
        s = self.m.listar_salvos(self.u)[0]
        self.assertTrue(s["acompanhar"])
        self.assertGreaterEqual(s["n_mov"], 5)
        self.assertTrue(s["data_sessao"].startswith("2026-12-22 10:00"))     # a data nova vale na carteira
        h = self.m.ver_acompanhamento(LIC, self.u)
        self.assertEqual(h["eventos"][-1]["titulo"], "Acompanhamento ligado")
        # desligar
        self.m.atualizar_salvo(LIC, self.m.AtualizaSalvo(acompanhar=False), self.u)
        with self.b.escrita() as con:
            con.execute("UPDATE acompanhamento SET verificado_em=datetime('now','-2 hours')")
        self.assertEqual(acompanhamento.pendentes(self.b), [])

    def test_passadas(self):
        f = PncpFalso()
        r = passadas.pesquisar("pneus", "CE", buscar=f)
        self.assertEqual((r["itens"][0]["id"], r["itens"][0]["valor_homologado"]), (LIC, 900.0))
        self.assertIn("pncp.gov.br/app/editais/12345678000190/2026/1", r["itens"][0]["link"])
        self.assertEqual(passadas.pesquisar("pneus", "SP", buscar=f)["itens"], [])
        f.resultado = [{"niFornecedor": "99888777000166", "nomeRazaoSocialFornecedor": "OUTRA", "valorUnitarioHomologado": 10}]
        res = passadas.resultado(self.b, LIC, f)
        self.assertEqual(res["itens"][0]["vencedor"], "OUTRA")
        with self.assertRaises(ValueError):
            passadas.resultado(self.b, "x", f)

    def test_importar_contrato_endpoint(self):
        dados = {"id": "08348971000139-2-000182/2024", "objeto": "Obra X", "valor": 1234.5, "orgao": "MUNICIPIO",
                 "fornecedor": "EMKO", "fornecedor_cnpj": "24233779000153", "vigencia_fim": "2027-01-01"}
        with mock.patch.object(passadas, "_buscar", side_effect=RuntimeError("off")):
            r = self.m.importar_contrato_pncp(dados, self.u)
            self.assertFalse(r["ja_existia"])
            self.assertTrue(self.m.importar_contrato_pncp(dados, self.u)["ja_existia"])
        c = self.m.ver_contrato(r["id"], self.u)
        txt = str(c)
        self.assertIn("Obra X", txt)
        self.assertIn("EMKO", txt)

    def test_passadas_periodo(self):
        self.assertEqual(passadas.anos_periodo(None, None, 2026), [])
        self.assertEqual(passadas.anos_periodo(2024, 2026, 2026), [2024, 2025, 2026])
        self.assertEqual(passadas.anos_periodo(2026, 2019, 2026), list(range(2021, 2027)))
        urls = []
        def f(url):
            urls.append(url)
            return {"total": 2, "items": [{"numero_controle_pncp": "1", "ano": 2023}, {"numero_controle_pncp": "2", "ano": 2025}]}
        r = passadas.pesquisar("pneus", ano_de=2024, ano_ate=2025, modalidade="pregao", buscar=f)
        self.assertIn("anos=2024%7C2025", urls[0])
        self.assertIn("modalidades=6%7C7", urls[0])
        self.assertEqual([i["id"] for i in r["itens"]], ["2"])

    def test_passadas_ganhador(self):
        urls = []
        itens = [{"numero_controle_pncp": "1", "fornecedor_nome": "EMKO CONSTRUTORA EIRELI", "fornecedor_ni": "24233779000153",
                  "orgao_cnpj": "08348971000139", "ano": 2024, "numero_sequencial": "93", "valor_global": 10.0},
                 {"numero_controle_pncp": "2", "fornecedor_nome": "ADHEMAR EMKE", "fornecedor_ni": "12193003815"}]
        def f(url):
            urls.append(url)
            return {"total": 2, "items": itens}
        r = passadas.ganhador("Emko", buscar=f)
        self.assertIn("tipos_documento=contrato", urls[0])
        self.assertEqual([i["id"] for i in r["itens"]], ["1"])
        self.assertEqual(r["itens"][0]["link"], "https://pncp.gov.br/app/contratos/08348971000139/2024/93")
        r = passadas.ganhador("Emko", buscar=f, por_objeto=True)
        self.assertEqual(len(r["itens"]), 2)
        r = passadas.ganhador("24.233.779/0001-53", buscar=f)
        self.assertIn("q=24233779000153", urls[2])
        self.assertEqual(len(r["itens"]), 1)


class TestImportarContrato(unittest.TestCase):
    def test_dados_contrato(self):
        pncp_c = {"numeroContratoEmpenho": "46/2024", "objetoContrato": "Obra", "valorGlobal": 5000.5,
                  "dataAssinatura": "2024-11-11", "dataVigenciaInicio": "2024-11-12", "dataVigenciaFim": "2025-11-11",
                  "orgaoEntidade": {"cnpj": "08348971000139", "razaoSocial": "MUNICIPIO DE MOSSORO"},
                  "nomeRazaoSocialFornecedor": "EMKO", "niFornecedor": "24233779000153",
                  "numeroControlePncpCompra": "08348971000139-1-000010/2024"}
        urls = []
        def f(u):
            urls.append(u)
            return pncp_c
        c = passadas.dados_contrato("08348971000139-2-000182/2024", buscar=f)
        self.assertTrue(urls[0].endswith("/orgaos/08348971000139/contratos/2024/182"))
        self.assertEqual((c["numero"], c["valor_inicial"], c["vigencia_fim"]), ("46/2024", 5000.5, "2025-11-11"))
        self.assertEqual(c["chave_externa"], "pncp:08348971000139-2-000182/2024")
        def falha(u):
            raise RuntimeError("fora do ar")
        c = passadas.dados_contrato("08348971000139-2-000182/2024", {"objeto": "Da tela", "valor": 10}, buscar=falha)
        self.assertEqual((c["objeto"], c["valor_inicial"]), ("Da tela", 10.0))
        with self.assertRaises(ValueError):
            passadas.dados_contrato("x", buscar=f)


if __name__ == "__main__":
    unittest.main()
