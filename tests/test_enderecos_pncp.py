"""Endereços do PNCP em mudança: tenta /api/pncp e /api/consulta, lembra o que funcionou e separa "não publicado" de falha."""
import io
import os
import tempfile
import unittest
import urllib.error

from radar import config, itens, pncp, recursos
from radar.db import Banco
from test_radar import item_pncp


def erro(url, codigo):
    return urllib.error.HTTPError(url, codigo, "x", {}, io.BytesIO(b""))


class TesteEnderecos(unittest.TestCase):
    def setUp(self):
        pncp._BASE_PREFERIDA.clear()
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.dir.cleanup()
        pncp._BASE_PREFERIDA.clear()

    def test_usa_o_outro_endereco_quando_o_primeiro_nao_existe(self):
        chamadas = []

        def buscar(url, tentativas=4):
            chamadas.append(url)
            if url.startswith(config.PNCP_API):
                raise erro(url, 404)
            return [{"numeroItem": 1, "descricao": "Cadeira"}]
        r = pncp.get_compra("12345678000190", 2026, "000055", "/itens?pagina=1", buscar=buscar)
        self.assertEqual(r[0]["descricao"], "Cadeira")
        self.assertIn("/compras/2026/55/itens", chamadas[-1], "sequencial sem zeros à esquerda")
        self.assertTrue(chamadas[-1].startswith(config.PNCP_CONSULTA))
        chamadas.clear()
        pncp.get_compra("12345678000190", 2026, 56, "/itens?pagina=1", buscar=buscar)
        self.assertEqual(len(chamadas), 1, "da segunda vez já vai direto no endereço que funcionou")

    def test_nao_publicado_nos_dois_enderecos(self):
        def buscar(url, tentativas=4):
            raise erro(url, 404)
        with self.assertRaises(pncp.SemDados):
            pncp.get_compra("12345678000190", 2026, 1, "/itens", buscar=buscar)

    def test_falha_do_servidor_nao_vira_sem_dados(self):
        def buscar(url, tentativas=4):
            raise erro(url, 403)
        with self.assertRaises(urllib.error.HTTPError):
            pncp.get_compra("12345678000190", 2026, 1, "/itens", buscar=buscar)

    def test_buscar_sem_parametro_de_tentativas(self):
        r = pncp.get_compra("1", 2026, 1, "/itens/3", buscar=lambda url: {"descricao": "ok"})
        self.assertEqual(r["descricao"], "ok")

    def test_itens_nao_publicados_nao_param_a_fila(self):
        pncp.salvar(self.b, [pncp.converter(item_pncp(i, f"Objeto {i}", 1000 * i, dias=5)) for i in range(1, 16)])

        def buscar(url, tentativas=4):
            if "/compras/2026/15/" in url and url.startswith(config.PNCP_CONSULTA):
                return [{"numeroItem": 1, "descricao": "Item publicado"}]
            raise erro(url, 404)
        r = itens.enriquecer_itens(self.b, pausa=0, buscar=buscar)
        self.assertEqual(r["sem_itens"], 14)
        self.assertEqual(r["itens_baixados"], 1, "continua depois de 10 licitações sem itens publicados")
        self.assertEqual(r["erros"], 0)

    def test_fonte_orcamentaria_nao_publicada(self):
        orig = pncp._get_json
        pncp._get_json = lambda url, tentativas=4: (_ for _ in ()).throw(erro(url, 404))
        try:
            self.assertEqual(recursos.consultar_pncp({"orgao_cnpj": "1", "ano": 2026, "sequencial": 3}), [])
        finally:
            pncp._get_json = orig

    def test_mensagem_de_erro_diz_a_fonte_certa(self):
        self.assertEqual(pncp._nome_fonte("https://api.queridodiario.ok.org.br/gazettes"), "Querido Diário")
        self.assertEqual(pncp._nome_fonte("https://pncp.gov.br/api/consulta/v1/x"), "PNCP")
        self.assertEqual(pncp._nome_fonte("https://dadosabertos.compras.gov.br/x"), "Compras.gov.br")

    def test_diarios_fora_da_coleta_automatica(self):
        if "FONTES" not in os.environ:
            self.assertNotIn("diarios", config.FONTES)


if __name__ == "__main__":
    unittest.main()
