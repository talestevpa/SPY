"""Raio-X de fornecedor: licitações vencidas e atas de registro de preço (respostas do governo simuladas)."""
import os
import sys
import tempfile
import unittest
from datetime import date

try:
    import fastapi  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))

from radar import fornecedores, itens
from radar.db import Banco

CNPJ = "11222333000181"


def falso(chamadas):
    def buscar(url):
        chamadas.append(url)
        if "3_consultarResultadoItensContratacoes" in url:
            if "pagina=1" not in url or "2026" not in url:
                return {"resultado": []}
            return {"resultado": [
                {"numeroControlePNCPCompra": "99888777000166-1-000010/2026", "numeroItemPncp": 1, "sequencialResultado": 1,
                 "niFornecedor": CNPJ, "nomeRazaoSocialFornecedor": "EXEMPLO PNEUS LTDA", "quantidadeHomologada": 10,
                 "valorUnitarioHomologado": 500.0, "valorTotalHomologado": 5000.0, "porteFornecedorNome": "ME",
                 "unidadeOrgaoUfSigla": "CE", "dataResultadoPncp": "2026-10-01T10:00:00", "aplicacaoBeneficioMeepp": True},
                {"numeroControlePNCPCompra": "99888777000166-1-000010/2026", "numeroItemPncp": 2, "sequencialResultado": 1,
                 "niFornecedor": CNPJ, "nomeRazaoSocialFornecedor": "EXEMPLO PNEUS LTDA", "quantidadeHomologada": 4,
                 "valorUnitarioHomologado": 250.0, "valorTotalHomologado": 1000.0, "dataResultadoPncp": "2026-10-01"},
                {"numeroControlePNCPCompra": "11111111000191-1-000002/2026", "numeroItemPncp": 3, "sequencialResultado": 1,
                 "niFornecedor": CNPJ, "valorUnitarioHomologado": 1.0, "dataCancelamentoPncp": "2026-10-02"}]}
        if "2_consultarARPItem" in url:
            if "2026" not in url or "pagina=1" not in url:
                return {"resultado": []}
            return {"resultado": [
                {"numeroControlePncpAta": "A1", "numeroAtaRegistroPreco": "15/2026", "nomeUnidadeGerenciadora": "PREFEITURA X",
                 "dataVigenciaInicial": "2026-03-01", "dataVigenciaFinal": "2027-03-01", "numeroItem": "1",
                 "descricaoItem": "Pneu 275/80 R22.5", "quantidadeHomologadaVencedor": 100, "valorUnitario": 1800, "valorTotal": 180000,
                 "nomeRazaoSocialFornecedor": "EXEMPLO PNEUS LTDA", "numeroControlePncpCompra": "22333444000155-1-000005/2026"},
                {"numeroControlePncpAta": "A2", "numeroAtaRegistroPreco": "02/2026", "nomeUnidadeGerenciadora": "SEC SAUDE",
                 "dataVigenciaInicial": "2026-01-01", "dataVigenciaFinal": "2026-06-30", "numeroItem": "1",
                 "descricaoItem": "Câmara de ar", "valorUnitario": 90, "quantidadeHomologadaVencedor": 10}]}
        if url.endswith("/compras/2026/10"):
            return {"objetoCompra": "Aquisição de pneus", "orgaoEntidade": {"razaoSocial": "MUNICIPIO DE SOBRAL"},
                    "unidadeOrgao": {"municipioNome": "Sobral", "ufSigla": "CE"}, "srp": True, "modalidadeNome": "Pregão - Eletrônico"}
        if "/compras/2026/10/itens/" in url:
            return {"descricao": "Pneu aro " + url[-1], "unidadeMedida": "UN"}
        raise AssertionError(url)
    return buscar


class TesteFornecedores(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.dir.cleanup()

    def test_raio_x(self):
        ch = []
        r = fornecedores.raio_x(self.b, "11.222.333/0001-81", 24, buscar=falso(ch), hoje=date(2026, 12, 14))
        self.assertEqual(r["nome"], "EXEMPLO PNEUS LTDA")
        self.assertEqual(r["resumo"]["licitacoes"], 1)                  # o cancelado não conta
        g = r["licitacoes"][0]
        self.assertEqual((g["orgao"], g["municipio"], g["valor"], g["n_itens"]), ("MUNICIPIO DE SOBRAL", "Sobral", 6000.0, 2))
        self.assertEqual(g["itens"][0]["descricao"], "Pneu aro 1")
        self.assertIn("pncp.gov.br/app/editais/99888777000166/2026/10", g["link"])
        self.assertEqual([a["vigente"] for a in r["atas"]], [True, False])
        self.assertEqual(r["resumo"]["atas_vigentes"], 1)
        self.assertEqual(r["resumo"]["valor_atas_vigentes"], 180000)
        # cache: a segunda consulta não chama o governo
        n = len(ch)
        fornecedores.raio_x(self.b, CNPJ, 24, buscar=falso(ch), hoje=date(2026, 12, 14))
        self.assertEqual(len(ch), n)
        # o que aprendeu vira histórico de preços e a busca por nome passa a achar
        self.assertEqual(itens.precos(self.b, "pneu")["total"], 2)
        achados = fornecedores.buscar_nomes(self.b, "exemplo pneus")
        self.assertEqual(achados[0]["cnpj"], CNPJ)
        self.assertEqual(fornecedores.buscar_nomes(self.b, "11222333")[0]["cnpj"], CNPJ)

    def test_cnpj_invalido_e_falha(self):
        from radar import cadastro
        with self.assertRaises(cadastro.Invalido):
            fornecedores.raio_x(self.b, "123", buscar=falso([]))

        def quebrado(url):
            raise RuntimeError("fora do ar")
        with self.assertRaises(fornecedores.Falha):
            fornecedores.raio_x(self.b, CNPJ, buscar=quebrado, hoje=date(2026, 12, 14))

    def test_janelas(self):
        j = fornecedores._janelas(24, date(2026, 12, 14))
        self.assertTrue(all((f - i).days <= 365 for i, f in j))
        self.assertLessEqual(j[-1][0], date(2024, 12, 25))


if __name__ == "__main__":
    unittest.main()
