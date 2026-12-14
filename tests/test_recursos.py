"""Origem dos recursos: texto, PNCP e IA."""
import os
import tempfile
import unittest
from unittest import mock

from radar import busca, pncp, recursos
from radar.db import Banco
from test_radar import item_pncp


class TesteTexto(unittest.TestCase):
    def c(self, *t):
        o, d = recursos.classificar_texto(*t)
        return sorted(o), d

    def test_padroes(self):
        self.assertEqual(self.c("Aquisição de merenda com recursos do FNDE/PNAE"), (["federal"], ["FNDE"]))
        self.assertEqual(self.c("Pavimentação com recursos do BID"), (["emprestimo"], []))
        self.assertEqual(self.c("Obra com recursos próprios do município"), (["proprio"], []))
        self.assertEqual(self.c("Reforma de UBS – Emenda Parlamentar nº 123"), (["federal"], ["Emenda parlamentar"]))
        self.assertEqual(self.c("Recursos oriundos do Convênio nº 900/2025 e contrapartida própria"),
                         (["federal", "proprio"], ["Convênio/repasse"]))
        self.assertEqual(self.c("Contratação de convênio médico para servidores"), ([], []))  # não é repasse
        self.assertEqual(self.c("Operação de crédito FINISA – Caixa"), (["emprestimo"], []))
        self.assertEqual(self.c("Material escolar"), ([], []))
        self.assertEqual(self.c("Transporte escolar FUNDEB"), ([], ["FUNDEB"]))


class TestePNCP(unittest.TestCase):
    def test_classificar_por_esfera(self):
        f = lambda nomes, esfera: sorted(recursos.classificar_fontes_pncp([{"nome": n} for n in nomes], esfera)[0])
        self.assertEqual(f(["Recursos Municipais"], "municipal"), ["proprio"])
        self.assertEqual(f(["Recursos Federais"], "municipal"), ["federal"])
        self.assertEqual(f(["Recursos Estaduais", "Recursos Municipais"], "municipal"), ["estadual", "proprio"])
        self.assertEqual(f(["Recursos Federais"], "federal"), ["proprio"])
        self.assertEqual(f(["Recursos de Entidades Internacionais"], "estadual"), ["emprestimo"])
        self.assertEqual(f(["Operação de Crédito"], "municipal"), ["emprestimo"])

    def test_ler_formatos(self):
        recursos._dominio.clear()
        recursos._dominio.update({3: {"nome": "Federal", "descricao": "Recursos da União"}})
        self.assertEqual(recursos.ler_fontes([{"fonteOrcamentariaId": 3}])[0]["nome"], "Federal")
        self.assertEqual(recursos.ler_fontes([{"fonteOrcamentaria": {"id": 9, "nome": "Municipal"}}])[0]["nome"], "Municipal")
        self.assertEqual(recursos.ler_fontes({"nome": "Estadual"})[0]["nome"], "Estadual")
        self.assertEqual(recursos.ler_fontes([]), [])
        self.assertEqual(recursos.ler_fontes(None), [])


class TesteBanco(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 1000)),
                             pncp.converter(item_pncp(2, "Pavimentação com recursos do BID", 1000)),
                             pncp.converter(item_pncp(3, "Reforma com recursos próprios", 1000))])

    def tearDown(self):
        self.dir.cleanup()

    def ids(self, **kw):
        r = busca.pesquisar(self.b, busca.Filtros(somente_abertas=False, **kw))
        return sorted(int(i["id"].split("-")[-1].split("/")[0]) for i in r["itens"])

    def test_texto_na_coleta_e_filtro(self):
        self.assertEqual(self.ids(origem=["emprestimo"]), [2])
        self.assertEqual(self.ids(origem=["proprio"]), [3])
        self.assertEqual(self.ids(origem=["nao_identificada"]), [1])
        self.assertEqual(self.ids(origem=["proprio", "emprestimo"]), [2, 3])

    def test_pncp_confirma_e_coleta_nao_apaga(self):
        lic = busca.obter(self.b, "12345678000190-1-000001/2026")
        with mock.patch("radar.pncp._get_json", return_value=[{"nome": "Recursos Federais"}, {"nome": "Recursos Municipais"}]):
            r = recursos.verificar(self.b, lic)
        self.assertEqual(r["origens"], ["federal", "proprio"])
        # nova coleta do mesmo item (texto sem fonte) não apaga o que o PNCP confirmou
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 1000))])
        x = busca.obter(self.b, "12345678000190-1-000001/2026")
        self.assertEqual((x["origens"], x["origem_fonte"]), (["proprio", "federal"], "pncp"))
        with self.b.conexao() as c:
            self.assertEqual(c.execute("SELECT origem_verificada FROM licitacoes WHERE id LIKE '%000001/2026'").fetchone()[0], 1)

    def test_enriquecer_e_ia(self):
        with mock.patch("radar.pncp._get_json", return_value=[]), mock.patch("radar.recursos.time.sleep"):
            r = recursos.enriquecer(self.b)
        self.assertEqual(r["verificadas"], 3)
        self.assertEqual(recursos.enriquecer(self.b)["verificadas"], 0)  # não consulta de novo
        lic = busca.obter(self.b, "12345678000190-1-000001/2026")
        recursos.da_analise(self.b, lic, {"fonte_recursos": {"origens": ["federal", "xyz"], "programa": "PNAE/FNDE"}})
        x = busca.obter(self.b, "12345678000190-1-000001/2026")
        self.assertEqual((x["origens"], x["origem_fonte"], x["origem_detalhe"]), (["federal"], "ia", "PNAE/FNDE"))

    def test_rotulo(self):
        self.assertEqual(recursos.rotulo("proprio,federal"), "Recursos próprios + Transferência federal")
        self.assertEqual(recursos.rotulo(None), "Não identificada")


if __name__ == "__main__":
    unittest.main()
