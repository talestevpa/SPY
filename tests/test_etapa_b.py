"""Itens, resultados, preços, concorrentes, busca nos itens e aviso de alteração."""
import os
import tempfile
import unittest
from unittest import mock

from radar import busca, itens, pncp
from radar.db import Banco
from test_radar import item_pncp

ITENS = [{"numeroItem": 1, "descricao": "Pneu 275/80 R22.5 radial", "quantidade": 40, "unidadeMedida": "UN",
          "valorUnitarioEstimado": 2600, "valorTotal": 104000, "materialOuServico": "M", "temResultado": True},
         {"numeroItem": 2, "descricao": "Câmara de ar aro 22", "quantidade": 40, "unidadeMedida": "UN",
          "valorUnitarioEstimado": 300, "valorTotal": 12000, "materialOuServicoNome": "Material", "temResultado": False}]
RES = [{"sequencialResultado": 1, "quantidadeHomologada": 40, "valorUnitarioHomologado": 2350.5, "percentualDesconto": 9.6,
        "niFornecedor": "11.222.333/0001-81", "nomeRazaoSocialFornecedor": "PNEUS BRASIL LTDA", "porteFornecedorNome": "ME/EPP",
        "dataResultado": "2026-11-20T10:00:00"},
       {"sequencialResultado": 2, "valorUnitarioHomologado": 1, "dataCancelamento": "2026-11-21"}]


def falso(url, tentativas=4):
    if url.endswith("/resultados"):
        return RES if "/itens/1/" in url else []
    if "/itens?" in url:
        return ITENS
    return None


class TesteItens(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Material automotivo diverso", 120000, dias=10)),
                             pncp.converter(item_pncp(2, "Pneus para ônibus escolares", 90000, dias=-5))])
        with self.b.escrita() as con:
            con.execute("INSERT INTO usuarios (usuario, senha_hash, admin) VALUES ('a','x',1)")
            con.execute("INSERT INTO salvos (usuario_id, licitacao_id) SELECT 1, id FROM licitacoes WHERE objeto LIKE 'Pneus%'")

    def tearDown(self):
        self.dir.cleanup()

    def lic(self, frag):
        with self.b.conexao() as con:
            return dict(con.execute("SELECT * FROM licitacoes WHERE objeto LIKE ?", (frag + "%",)).fetchone())

    def test_itens_e_busca_nos_itens(self):
        r = itens.enriquecer_itens(self.b, pausa=0, buscar=falso)
        self.assertEqual(r["itens_baixados"], 1)                       # só a aberta
        self.assertEqual(itens.enriquecer_itens(self.b, pausa=0, buscar=falso)["itens_baixados"], 0)
        achou = busca.pesquisar(self.b, busca.Filtros(q="275/80"))
        self.assertEqual([x["objeto"] for x in achou["itens"]], ["Material automotivo diverso"])
        casam = itens.itens_que_casam(self.b, [achou["itens"][0]["id"]], "radial")
        self.assertIn("Pneu 275/80", list(casam.values())[0][0])
        lista = itens.itens_de(self.b, self.lic("Material"), buscar=lambda *a, **k: self.fail("não devia baixar de novo"))
        self.assertEqual((len(lista), lista[1]["tipo"], lista[0]["unidade"]), (2, "Material", "UN"))

    def test_resultados_precos_concorrentes(self):
        with mock.patch("radar.avisos.notificar") as av:
            r = itens.enriquecer_resultados(self.b, pausa=0, buscar=falso)
        self.assertEqual((r["licitacoes"], r["com_resultado"]), (1, 1))
        self.assertIn("PNEUS BRASIL", av.call_args.args[3])             # quem tem no funil foi avisado
        p = itens.precos(self.b, "pneu 275")
        self.assertEqual((p["total"], p["estatistica"]["mediana"], p["estatistica"]["unidade"]), (1, 2350.5, "un"))
        self.assertEqual(p["itens"][0]["fornecedor_cnpj"], "11222333000181")
        c = itens.concorrentes(self.b, q="pneu")
        self.assertEqual((c["fornecedores"][0]["nome"], c["fornecedores"][0]["licitacoes"]), ("PNEUS BRASIL LTDA", 1))
        self.assertEqual(itens.concorrentes(self.b, segmento="veiculos")["fornecedores"][0]["valor"], 94020.0)
        self.assertEqual(itens.concorrentes(self.b, uf="RJ")["fornecedores"], [])

    def test_aviso_de_alteracao(self):
        base = item_pncp(2, "Pneus para ônibus escolares", 90000, dias=-5)
        base["dataAtualizacao"] = "2026-12-01T10:00:00"
        pncp.salvar(self.b, [pncp.converter(base)])
        base2 = dict(base, dataAtualizacao="2026-12-10T09:00:00", dataEncerramentoProposta="2026-12-30T09:00:00")
        with mock.patch("radar.avisos.notificar") as av:
            pncp.salvar(self.b, [pncp.converter(base2)])
        self.assertEqual(av.call_count, 1)
        self.assertIn("abertura mudou", av.call_args.args[3])
        with mock.patch("radar.avisos.notificar") as av:
            pncp.salvar(self.b, [pncp.converter(base2)])                # sem mudança nova
        self.assertEqual(av.call_count, 0)


if __name__ == "__main__":
    unittest.main()
