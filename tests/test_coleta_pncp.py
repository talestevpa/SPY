"""Coleta do PNCP resistente a falhas (servidor falso)."""
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from radar import config, pncp
from radar.db import Banco
from test_radar import item_pncp

PEDIDOS = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        mod = q.get("codigoModalidadeContratacao", [None])[0]
        pag = int(q["pagina"][0])
        PEDIDOS.append((mod, pag))
        if mod == "6" and pag == 2:
            self.send_response(500); self.end_headers(); return
        if mod == "6":
            corpo = {"data": [item_pncp(pag * 100 + i, f"Pregão {pag}-{i}", 1000) for i in range(3)], "totalPaginas": 3}
        elif mod == "8":
            ruim = {"numeroControlePNCP": "x-ruim", "orgaoEntidade": "isto não é um objeto"}
            corpo = {"data": [item_pncp(900, "Dispensa ok", 10, modalidade=8), ruim], "totalPaginas": 1}
        else:
            self.send_response(204); self.end_headers(); return
        b = json.dumps(corpo).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)


class TesteColeta(unittest.TestCase):
    def test_coleta_pula_pagina_com_erro(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        antigo, dormir = config.PNCP_CONSULTA, pncp.time.sleep
        config.PNCP_CONSULTA = f"http://127.0.0.1:{srv.server_port}"
        pncp.time.sleep = lambda s: None
        try:
            with tempfile.TemporaryDirectory() as d:
                b = Banco(os.path.join(d, "t.db"))
                r = pncp.coletar(b)
                with b.conexao() as c:
                    n = c.execute("SELECT COUNT(*) FROM licitacoes").fetchone()[0]
                    col = dict(c.execute("SELECT * FROM coletas").fetchone())
        finally:
            config.PNCP_CONSULTA, pncp.time.sleep = antigo, dormir
            srv.shutdown()
        self.assertEqual(n, 3 + 3 + 1)            # páginas 1 e 3 do pregão + a dispensa boa
        self.assertIn(("6", 3), PEDIDOS)          # continuou depois da página com erro
        self.assertIn("1 página", r["erro"])
        self.assertEqual(col["fonte"], "pncp")
        self.assertIsNotNone(col["fim"])


if __name__ == "__main__":
    unittest.main()
