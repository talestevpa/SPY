"""Testes das fontes extras (sem internet: um servidor falso imita cada site)."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.parse
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from radar import busca, fontes, pncp
from radar.db import Banco
from radar.estatais import eh_estatal

D = lambda n: (date.today() + timedelta(days=n))
BR = lambda n: D(n).strftime("%d/%m/%Y")

PETRO_HTML = f"""<html><body><table>
<tr><th>OBJETO</th><th>Prazo</th><th>OPORTUNIDADE</th></tr>
<tr><td>Aquisição de Carbonato de Sódio por Contrato Global - Lote 01</td><td>{BR(9)}</td><td>7004696610</td></tr>
<tr><td>Furfural Bulk por contrato global</td><td>{BR(4)}</td><td>7004700101</td></tr>
</table><table>
<tr><th>OBJETO</th><th>ESCOPO</th><th>OPORTUNIDADE</th></tr>
<tr><td>EPCs para conclusão do Off-site do projeto GASLUB</td><td>UFN-III</td><td>7004324744</td></tr>
<tr><td>Republicação</td><td>x</td><td>7004696610</td></tr>
</table></body></html>"""

QD_JSON = {"total_gazettes": 1, "gazettes": [{
    "territory_id": "2927408", "territory_name": "Santo Amaro", "state_code": "BA", "date": D(-1).isoformat(),
    "url": "https://diario.exemplo/2026.pdf", "excerpts": [
        f"AVISO DE LICITAÇÃO PREGÃO ELETRÔNICO Nº 012/2026. Objeto: aquisição de gêneros alimentícios para a merenda "
        f"escolar. Valor estimado R$ 152.300,50. Abertura da sessão: dia {BR(12)} às 09h00, no portal BLL.",
        "Decreto nº 45 nomeia secretário de obras.",
        f"AVISO DE LICITAÇÃO TOMADA DE PREÇOS 03/2026 objeto: reforma da praça central, com recursos do BNDES. "
        f"Sessão em {D(15).day} de {['janeiro','fevereiro','março','abril','maio','junho','julho','agosto','setembro','outubro','novembro','dezembro'][D(15).month-1]} de {D(15).year}.",
    ]}]}

COMPRAS_JSON = {"resultado": [
    {"id_compra": "19500605900012026", "uasg": 195006, "modalidade": 5, "nome_modalidade": "PREGÃO",
     "numero_aviso": 900012026, "objeto": "Registro de preços para aquisição de bombas d'água",
     "valor_estimado_total": 880000.0, "data_publicacao": D(-3).isoformat(), "data_abertura_proposta": D(10).isoformat() + "T10:00:00",
     "situacao_aviso": "Publicado", "codigo_municipio_uasg": 5300108, "informacoes_gerais": "Lei 13.303"},
    {"id_compra": "antiga", "uasg": 195006, "modalidade": 5, "nome_modalidade": "PREGÃO", "numero_aviso": 900022026,
     "objeto": "Já aconteceu", "data_abertura_proposta": D(-5).isoformat()},
], "totalPaginas": 1}
UASG_JSON = {"resultado": [{"nomeUasg": "CODEVASF - SEDE", "siglaUf": "DF", "nomeMunicipioIbge": "Brasília"}]}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/petro":
            corpo, tipo = PETRO_HTML.encode(), "text/html; charset=utf-8"
        elif u.path == "/gazettes":
            off = int(q.get("offset", ["0"])[0])
            corpo, tipo = json.dumps(QD_JSON if off == 0 else {"total_gazettes": 1, "gazettes": []}).encode(), "application/json"
        elif u.path.endswith("1_consultarLicitacao"):
            corpo, tipo = json.dumps(COMPRAS_JSON).encode(), "application/json"
        elif u.path.endswith("1_consultarUasg"):
            corpo, tipo = json.dumps(UASG_JSON).encode(), "application/json"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Type", tipo); self.end_headers(); self.wfile.write(corpo)


class TesteFontes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.srv.server_port}"
        fontes.PETRO_PAGINAS = [base + "/petro"]
        fontes.QD = base
        fontes.COMPRAS = base
        fontes.time.sleep = lambda s: None

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.banco = Banco(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.dir.cleanup()

    def todas(self):
        return busca.pesquisar(self.banco, busca.Filtros(somente_abertas=False, por_pagina=100))["itens"]

    def test_petrobras(self):
        r = fontes.rodar(self.banco, "petrobras")
        self.assertIsNone(r["erro"])
        self.assertEqual(r["novas"], 3)
        itens = {i["id"]: i for i in self.todas()}
        a = itens["pb:7004696610"]
        self.assertIn("Carbonato", a["objeto"])
        self.assertEqual(a["data_sessao"][:10], D(9).isoformat())
        self.assertTrue(a["estatal"])
        self.assertEqual(itens["pb:7004324744"]["informacao"], "Escopo: UFN-III")
        self.assertIsNone(itens["pb:7004324744"]["data_sessao"])

    def test_diarios(self):
        r = fontes.rodar(self.banco, "diarios")
        self.assertIsNone(r["erro"], r)
        itens = sorted(self.todas(), key=lambda x: x["objeto"])
        self.assertEqual(len(itens), 2)  # o decreto é ignorado
        merenda = [i for i in itens if "merenda" in i["objeto"]][0]
        self.assertEqual(merenda["valor_estimado"], 152300.50)
        self.assertEqual(merenda["data_sessao"], D(12).isoformat() + " 09:00:00")
        self.assertEqual(merenda["modalidade_id"], 6)
        self.assertEqual((merenda["uf"], merenda["municipio"], merenda["esfera"]), ("BA", "Santo Amaro", "municipal"))
        praca = [i for i in itens if "praça" in i["objeto"]][0]
        self.assertEqual(praca["data_sessao"][:10], D(15).isoformat())
        self.assertEqual(praca["financiamento"], ["BNDES"])
        self.assertEqual(praca["modalidade"], "Tomada de Preços")
        # rodar de novo não duplica
        self.assertEqual(fontes.rodar(self.banco, "diarios")["novas"], 0)

    def test_comprasgov(self):
        r = fontes.rodar(self.banco, "comprasgov")
        self.assertIsNone(r["erro"], r)
        itens = self.todas()
        self.assertEqual(len(itens), 1)  # a que já aconteceu fica de fora
        x = itens[0]
        self.assertEqual(x["orgao_nome"], "CODEVASF - SEDE")
        self.assertEqual(x["uf"], "DF")
        self.assertTrue(x["srp"])
        self.assertTrue(x["estatal"])
        self.assertEqual(x["link_origem"], "https://www.gov.br/compras/edital/195006-5-90001-2026")

    def test_filtros_fonte_estatal(self):
        for f in ("petrobras", "diarios", "comprasgov"):
            fontes.rodar(self.banco, f)
        ids = lambda **kw: {i["fonte"] for i in busca.pesquisar(self.banco, busca.Filtros(somente_abertas=False, por_pagina=100, **kw))["itens"]}
        self.assertEqual(ids(fonte=["petrobras"]), {"petrobras"})
        self.assertEqual(ids(estatal=True), {"petrobras", "comprasgov"})
        self.assertEqual(ids(estatal=False), {"diario"})
        o = busca.opcoes(self.banco)
        self.assertEqual(o["por_fonte"], {"petrobras": 3, "diario": 2, "comprasgov": 1})
        self.assertEqual(set(o["coletas_por_fonte"]), {"petrobras", "diarios", "comprasgov"})

    def test_fonte_fora_do_ar_nao_quebra(self):
        fontes.PETRO_PAGINAS, antigo = ["http://127.0.0.1:1/nada"], fontes.PETRO_PAGINAS
        try:
            r = fontes.rodar(self.banco, "petrobras")
            self.assertIsNotNone(r["erro"])
        finally:
            fontes.PETRO_PAGINAS = antigo

    def test_migracao_banco_antigo(self):
        caminho = os.path.join(self.dir.name, "antigo.db")
        con = sqlite3.connect(caminho)
        con.executescript("""
            CREATE TABLE licitacoes (id TEXT PRIMARY KEY, objeto TEXT NOT NULL, informacao TEXT, valor_estimado REAL,
              modalidade_id INTEGER, modalidade TEXT, srp INTEGER NOT NULL DEFAULT 0, esfera TEXT, orgao_cnpj TEXT,
              orgao_nome TEXT, unidade_nome TEXT, uf TEXT, municipio TEXT, municipio_ibge TEXT, ano INTEGER,
              sequencial INTEGER, data_publicacao TEXT, data_abertura TEXT, data_sessao TEXT, situacao TEXT,
              amparo_legal TEXT, financiamento TEXT, financiamento_tipo TEXT, link_origem TEXT, link_pncp TEXT,
              atualizado_em TEXT NOT NULL DEFAULT (datetime('now')));
            CREATE TABLE coletas (id INTEGER PRIMARY KEY, inicio TEXT NOT NULL DEFAULT (datetime('now')), fim TEXT,
              novas INTEGER DEFAULT 0, atualizadas INTEGER DEFAULT 0, erro TEXT);
            INSERT INTO licitacoes (id, objeto, orgao_nome) VALUES ('a', 'Obra', 'COMPANHIA DE SANEAMENTO DO PARANA');
            INSERT INTO licitacoes (id, objeto, orgao_nome) VALUES ('b', 'Merenda', 'MUNICIPIO DE CAMPINAS');
            INSERT INTO coletas (fim) VALUES (datetime('now'));
        """)
        con.commit(); con.close()
        b = Banco(caminho)
        with b.conexao() as c:
            rows = {r["id"]: (r["fonte"], r["estatal"]) for r in c.execute("SELECT id, fonte, estatal FROM licitacoes")}
            self.assertEqual(c.execute("SELECT fonte FROM coletas").fetchone()[0], "pncp")
        self.assertEqual(rows, {"a": ("pncp", 1), "b": ("pncp", 0)})
        # busca por texto continua funcionando no banco migrado (índice reconstruído)
        b2 = Banco(caminho)  # abrir de novo não quebra
        r = busca.pesquisar(b2, busca.Filtros(q="merenda", somente_abertas=False))
        self.assertEqual([i["id"] for i in r["itens"]], ["b"])

    def test_estatais(self):
        self.assertTrue(eh_estatal("PETROLEO BRASILEIRO S A PETROBRAS"))
        self.assertTrue(eh_estatal("Empresa Brasileira de Correios e Telégrafos"))
        self.assertFalse(eh_estatal("SERVICO SOCIAL DO COMERCIO - SESC"))
        self.assertFalse(eh_estatal("MUNICIPIO DE SAO PAULO"))

    def test_datas_texto(self):
        f = fontes._data_abertura
        self.assertEqual(f("Abertura: 05/01/2027 às 14h30"), "2027-01-05 14:30:00")
        self.assertEqual(f("sessão pública no dia 7 de março de 2027"), "2027-03-07 00:00:00")
        self.assertIsNone(f("Publicado em 05/01/2027"))
        self.assertIsNone(f("Abertura 01/01/2020", "2026-12-01"))


if __name__ == "__main__":
    unittest.main()
