"""Verificação em duas etapas, resumo diário e checklist de habilitação."""
import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

from radar import auth, pncp, resumo, sugestoes
from radar.db import Banco
from test_radar import item_pncp


class TesteTOTP(unittest.TestCase):
    def test_vetor_rfc6238(self):
        k = base64.b32encode(b"12345678901234567890").decode()
        self.assertTrue(auth.conferir_2fa(k, "287082", 59))
        self.assertTrue(auth.conferir_2fa(k, "287 082", 59 + 30))     # 30 s de folga
        self.assertFalse(auth.conferir_2fa(k, "287082", 59 + 120))
        self.assertFalse(auth.conferir_2fa(k, "", 59))
        self.assertFalse(auth.conferir_2fa(None, "287082", 59))
        self.assertIn("issuer=Spy", auth.uri_2fa(auth.novo_segredo_2fa(), "a@b.com"))


class TesteResumo(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Aquisição de merenda escolar", 300000, dias=10)),
                             pncp.converter(item_pncp(2, "Pavimentação de vias", 900000, dias=2)),
                             pncp.converter(item_pncp(3, "Serviço de limpeza", 50000, dias=20))])
        with self.b.escrita() as con:
            con.execute("INSERT INTO usuarios (usuario, senha_hash, admin) VALUES ('a','x',1)")
            con.execute("INSERT INTO usuarios (usuario, senha_hash, admin, resumo_diario) VALUES ('b','x',1,0)")
            con.execute("INSERT INTO salvos (usuario_id, licitacao_id, etapa) SELECT 1, id, 'participar' FROM licitacoes WHERE objeto LIKE 'Pav%'")
            con.execute("INSERT INTO documentos (usuario_id, nome, validade) VALUES (1, 'CND Federal', date('now','+3 days'))")
        sugestoes.gravar(self.b, 1, {"palavras": ["merenda"], "segmentos": [], "ufs": []})

    def tearDown(self):
        self.dir.cleanup()

    def test_montar(self):
        r = resumo.montar(self.b, 1)
        self.assertEqual(r["contagem"], {"novas": 1, "aberturas": 1, "certidoes": 1})
        self.assertIn("merenda", r["texto"])
        self.assertIn("Pavimentação", r["texto"])
        self.assertIn("CND Federal", r["texto"])

    def test_nada_a_dizer_e_desligado(self):
        self.assertIsNone(resumo.montar(self.b, 2))
        with mock.patch("radar.avisos.avisar") as av:
            self.assertEqual(resumo.processar(self.b), 1)               # o usuário 2 desligou
        self.assertEqual(av.call_args.args[1], 1)

    def test_novas_so_das_ultimas_horas(self):
        with self.b.escrita() as con:
            con.execute("UPDATE licitacoes SET inserido_em=datetime('now','-3 days')")
        r = resumo.montar(self.b, 1)
        self.assertEqual(r["contagem"]["novas"], 0)


if __name__ == "__main__":
    unittest.main()
