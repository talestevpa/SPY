"""Testes do núcleo (rodam sem internet):  python -m unittest discover tests"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta

from radar import auth, busca, pncp, whatsapp
from radar.db import Banco
from radar.tarefas import limpar_salvos


def _dt(dias: int) -> str:
    return (datetime.now() - timedelta(hours=3) + timedelta(days=dias)).strftime("%Y-%m-%dT%H:%M:%S")


def item_pncp(seq, objeto, valor, esfera="M", uf="SP", municipio="Campinas", srp=False,
              modalidade=6, dias=10, info=None, amparo=None):
    return {
        "numeroControlePNCP": f"12345678000190-1-{seq:06d}/2026",
        "objetoCompra": objeto, "informacaoComplementar": info, "valorTotalEstimado": valor,
        "modalidadeId": modalidade, "modalidadeNome": pncp.MODALIDADES[modalidade], "srp": srp,
        "orgaoEntidade": {"cnpj": "12345678000190", "razaoSocial": "Prefeitura Teste", "esferaId": esfera},
        "unidadeOrgao": {"ufSigla": uf, "municipioNome": municipio, "codigoIbge": "3509502", "nomeUnidade": "Sec."},
        "anoCompra": 2026, "sequencialCompra": seq,
        "dataPublicacaoPncp": _dt(-2), "dataAberturaProposta": _dt(dias - 5),
        "dataEncerramentoProposta": _dt(dias), "situacaoCompraNome": "Divulgada no PNCP",
        "amparoLegal": {"nome": amparo or "Lei 14.133/2021, Art. 28, I"},
    }


class TesteRadar(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.banco = Banco(os.path.join(self.dir.name, "t.db"))
        itens = [
            item_pncp(1, "Aquisição de merenda escolar para a rede municipal", 250_000, srp=True),
            item_pncp(2, "Pavimentação asfáltica com recursos do BID", 12_000_000, esfera="E", uf="RJ",
                      municipio="Rio de Janeiro", modalidade=4),
            item_pncp(3, "Material de limpeza e higiene", 40_000, uf="MG", municipio="Belo Horizonte"),
            item_pncp(4, "Obras de saneamento", 8_000_000, esfera="F", uf="DF", municipio="Brasília",
                      modalidade=4, info="Financiamento do Banco Mundial e contrapartida BNDES"),
            item_pncp(5, "Merenda com carne bovina", 90_000, dias=-2),  # já passou
            item_pncp(6, "Consultoria ambiental", 500_000, esfera="E", uf="PA", municipio="Belém",
                      amparo="Lei 14.133/2021, Art. 1º, § 3º"),
            item_pncp(7, "Gêneros alimentícios merenda escolar", 70_000, dias=40, srp=True),
        ]
        pncp.salvar(self.banco, [pncp.converter(i) for i in itens])

    def tearDown(self):
        self.dir.cleanup()

    def ids(self, **kw):
        r = busca.pesquisar(self.banco, busca.Filtros(**kw))
        return sorted(int(i["id"].split("-")[-1].split("/")[0]) for i in r["itens"])

    # ---------- busca
    def test_texto_sem_acento_e_prefixo(self):
        self.assertEqual(self.ids(q="merenda"), [1, 7])
        self.assertEqual(self.ids(q="pavimentacao"), [2])          # sem acento acha com acento
        self.assertEqual(self.ids(q="higien"), [3])                 # prefixo
        self.assertEqual(self.ids(q='"merenda escolar"'), [1, 7])   # frase
        self.assertEqual(self.ids(q="merenda -generos"), [1])       # exclusão

    def test_encerradas_ficam_de_fora(self):
        self.assertNotIn(5, self.ids())
        self.assertIn(5, self.ids(somente_abertas=False))

    def test_valor(self):
        self.assertEqual(self.ids(valor_min=100_000, valor_max=1_000_000), [1, 6])

    def test_esfera_uf_municipio(self):
        self.assertEqual(self.ids(esfera=["estadual"]), [2, 6])
        self.assertEqual(self.ids(uf=["sp", "MG"]), [1, 3, 7])
        self.assertEqual(self.ids(municipio="belo"), [3])

    def test_registro_de_precos_e_modalidade(self):
        self.assertEqual(self.ids(srp=True), [1, 7])
        self.assertEqual(self.ids(modalidade=[4]), [2, 4])

    def test_financiamento(self):
        self.assertEqual(self.ids(financiamento=["BID"]), [2])
        self.assertEqual(self.ids(financiamento=["bird"]), [4])
        self.assertEqual(self.ids(financiamento=["BNDES", "BID"]), [2, 4])
        self.assertEqual(self.ids(financiamento=["qualquer"]), [2, 4, 6])
        self.assertEqual(self.ids(financiamento=["nenhum"]), [1, 3, 7])
        self.assertEqual(self.ids(financiamento_tipo="internacional"), [2, 4, 6])

    def test_periodo_de_abertura(self):
        de = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        self.assertEqual(self.ids(abertura_de=de), [7])
        ate = (datetime.now() + timedelta(days=20)).strftime("%Y-%m-%d")
        self.assertNotIn(7, self.ids(abertura_ate=ate))

    def test_ordem_e_paginas(self):
        r = busca.pesquisar(self.banco, busca.Filtros(ordem="-valor", por_pagina=2))
        self.assertEqual(r["total"], 6)
        self.assertEqual(r["paginas"], 3)
        self.assertEqual(r["itens"][0]["valor_estimado"], 12_000_000)
        r = busca.pesquisar(self.banco, busca.Filtros(q="merenda", ordem="relevancia"))
        self.assertEqual(r["total"], 2)

    def test_texto_malicioso_nao_quebra(self):
        for q in ['"', "AND OR NOT", "*", "a' OR 1=1 --", "-", "(((", "NEAR("]:
            busca.pesquisar(self.banco, busca.Filtros(q=q))

    def test_atualizacao_nao_duplica(self):
        n, a = pncp.salvar(self.banco, [pncp.converter(item_pncp(1, "Merenda escolar (retificada)", 260_000))])
        self.assertEqual((n, a), (0, 1))
        self.assertEqual(self.ids(q="retificada"), [1])

    def test_opcoes(self):
        o = busca.opcoes(self.banco)
        self.assertEqual(o["total_licitacoes"], 7)
        self.assertIn("RJ", o["ufs"])

    # ---------- salvos
    def test_salvos_somem_quando_acontece(self):
        auth.garantir_admin(self.banco, "admin", "senha-forte-1")
        with self.banco.escrita() as con:
            for s in (1, 5):
                con.execute("INSERT INTO salvos (usuario_id, licitacao_id) VALUES (1, ?)",
                            (f"12345678000190-1-{s:06d}/2026",))
        self.assertEqual(limpar_salvos(self.banco), 1)
        with self.banco.conexao() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM salvos").fetchone()[0], 1)

    # ---------- financiamento
    def test_detectar_financiamento(self):
        d = pncp.detectar_financiamento
        self.assertEqual(d("Obra financiada pelo Banco Interamericano de Desenvolvimento"), ("BID", "internacional"))
        self.assertEqual(d("recursos do BNDES"), ("BNDES", "nacional"))
        self.assertEqual(d("Corporação Andina de Fomento"), ("CAF", "internacional"))
        self.assertEqual(d("café da manhã"), (None, None))        # "caf" minúsculo não conta
        self.assertEqual(d("apostila sobre bid"), (None, None))
        self.assertEqual(d("programa com KfW"), ("KfW", "internacional"))

    # ---------- login
    def test_login(self):
        gerada = auth.garantir_admin(self.banco, "admin", "")
        self.assertTrue(gerada)
        self.assertIsNone(auth.garantir_admin(self.banco, "admin", "outra"))
        self.assertIsNotNone(auth.autenticar(self.banco, "admin", gerada))
        self.assertIsNone(auth.autenticar(self.banco, "admin", "errada"))
        self.assertIsNone(auth.autenticar(self.banco, "ninguem", "x"))
        t = auth.criar_token(1, True, "s3gredo", 1)
        self.assertEqual(auth.ler_token(t, "s3gredo")["uid"], 1)
        self.assertIsNone(auth.ler_token(t, "outro"))
        self.assertIsNone(auth.ler_token(t[:-2] + "xx", "s3gredo"))
        self.assertIsNone(auth.ler_token(auth.criar_token(1, True, "s", -1), "s"))

    # ---------- whatsapp
    def test_numeros(self):
        n = whatsapp.normalizar_numero
        self.assertEqual(n("(11) 99999-8888"), "+5511999998888")
        self.assertEqual(n("011 99999-8888"), "+5511999998888")
        self.assertEqual(n("+1 415 555 0100"), "+14155550100")
        self.assertEqual(n("00351 912 345 678"), "+351912345678")
        self.assertEqual(n("5521988887777"), "+5521988887777")
        for ruim in ("123", "abc", "+0 11 9999", "4155550100999"):
            with self.assertRaises(whatsapp.NumeroInvalido):
                n(ruim)

    def test_mensagem_e_link(self):
        lic = busca.obter(self.banco, "12345678000190-1-000002/2026")
        msg = whatsapp.mensagem(lic)
        self.assertIn("R$ 12.000.000,00", msg)
        self.assertIn("BID", msg)
        self.assertIn("pncp.gov.br/app/editais/12345678000190/2026/2", msg)
        link = whatsapp.enviar("+5511999998888", lic)
        self.assertEqual(link["status"], "link")
        self.assertTrue(link["link"].startswith("https://wa.me/5511999998888?text="))


if __name__ == "__main__":
    unittest.main()
