"""Carteira: boletim da semana, arquivos e apagar vencidas."""
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

from radar import carteira, pncp
from radar.db import Banco
from test_radar import item_pncp


class TesteCarteira(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        hoje = date.today()
        self.seg = carteira.segunda(hoje)
        dias = [(self.seg - hoje).days + 1, (self.seg - hoje).days + 3, (self.seg - hoje).days + 10]
        pncp.salvar(self.b, [pncp.converter(item_pncp(i + 1, f"Objeto {i}", 1000 * (i + 1), dias=d)) for i, d in enumerate(dias)])
        with self.b.escrita() as con:
            con.execute("INSERT INTO usuarios (usuario, senha_hash, admin) VALUES ('a','x',1)")
            con.execute("INSERT INTO salvos (usuario_id, licitacao_id) SELECT 1, id FROM licitacoes")
            lid = con.execute("SELECT id FROM licitacoes WHERE objeto='Objeto 0'").fetchone()[0]
            con.execute("INSERT INTO checklists (usuario_id, licitacao_id, marcados, total) VALUES (1, ?, '[\"a\"]', 3)", (lid,))
            con.execute("INSERT INTO carteira_arquivos (usuario_id, licitacao_id, nome, caminho) VALUES (1, ?, 'e.pdf', '/x')", (lid,))

    def tearDown(self):
        self.dir.cleanup()

    def test_boletim(self):
        b = carteira.boletim(self.b, 1, self.seg)
        self.assertEqual((b["total"], b["valor"], len(b["dias"])), (2, 3000, 2))
        self.assertEqual((b["habilitacao_pendente"], b["sem_arquivos"]), (2, 1))
        self.assertEqual(b["dias"][0]["dia"], "Terça")
        self.assertEqual(b["dias"][0]["itens"][0]["ck_feitos"], 1)

    def test_registrar_e_semanal(self):
        with mock.patch("radar.avisos.avisar") as av:
            carteira.registrar(self.b, 1, self.seg)
            carteira.registrar(self.b, 1, self.seg)                 # mesma semana: substitui
            self.assertIn("Objeto 0", av.call_args.args[3])
            self.assertEqual(carteira.processar_semanal(self.b, self.seg + timedelta(days=1)), 0)  # só na segunda
            self.assertEqual(carteira.processar_semanal(self.b, self.seg), 1)
        h = carteira.historico(self.b, 1)
        self.assertEqual((len(h), h[0]["total"]), (1, 2))


if __name__ == "__main__":
    unittest.main()
