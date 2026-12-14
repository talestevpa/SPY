"""Lembretes, alertas, documentos e backup (sem internet)."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from radar import agenda, auth, avisos, busca, config, pncp
from radar.db import Banco
from test_radar import item_pncp

T0 = datetime(2026, 12, 20, 10, 0, 0)


class TesteAgenda(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        with self.b.escrita() as c:
            c.execute("UPDATE usuarios SET whatsapp='+5585999990000', email='eu@x.com' WHERE id=1")
            c.execute("INSERT INTO contatos (usuario_id, nome, whatsapp) VALUES (1, 'Maria', '+351912345678')")

    def tearDown(self):
        self.dir.cleanup()

    def notifs(self):
        with self.b.conexao() as c:
            return [dict(r) for r in c.execute("SELECT * FROM notificacoes ORDER BY id")]

    def test_lembretes_na_hora_certa(self):
        eid = agenda.criar_evento(self.b, 1, "Sessão pregão", "2026-12-21 10:00", lembretes=[1440, 60], contato_ids=[1])
        self.assertEqual(agenda.processar_lembretes(self.b, T0 - timedelta(minutes=1)), 0)  # ainda não
        self.assertEqual(agenda.processar_lembretes(self.b, T0), 1)                         # 1 dia antes
        self.assertEqual(agenda.processar_lembretes(self.b, T0 + timedelta(minutes=5)), 0)   # não repete
        self.assertEqual(agenda.processar_lembretes(self.b, T0 + timedelta(hours=23)), 1)    # 1 hora antes
        n = self.notifs()
        # sem WhatsApp oficial: uma notificação com link para mim e outra para enviar à Maria
        self.assertEqual(len(n), 4)
        self.assertTrue(n[0]["titulo"].startswith("Lembrete: Sessão pregão"))
        self.assertIn("em 1 dia", n[0]["texto"])
        self.assertTrue(n[0]["link"].startswith("https://wa.me/5585999990000?text="))
        self.assertTrue(n[1]["link"].startswith("https://wa.me/351912345678?text="))
        self.assertIn("em 1 hora", n[2]["texto"])

    def test_lembrete_atrasado_nao_e_enviado(self):
        agenda.criar_evento(self.b, 1, "Antigo", "2026-12-20 08:00", lembretes=[60])
        self.assertEqual(agenda.processar_lembretes(self.b, T0), 0)  # evento já passou há 2h
        self.assertEqual(self.notifs(), [])

    def test_evento_criado_em_cima_da_hora_avisa_ja(self):
        agenda.criar_evento(self.b, 1, "Urgente", "2026-12-20 10:30", lembretes=[1440, 60])
        self.assertEqual(agenda.processar_lembretes(self.b, T0), 1)  # só o mais próximo faz sentido
        self.assertEqual(len([n for n in self.notifs() if "Urgente" in n["titulo"]]), 1)

    def test_whatsapp_oficial(self):
        with mock.patch.object(config, "WHATSAPP_TOKEN", "t"), mock.patch.object(config, "WHATSAPP_PHONE_ID", "1"), \
             mock.patch("radar.whatsapp._postar", return_value={"status": "enviado", "id": "x"}) as post:
            r = avisos.avisar(self.b, 1, "Teste", "Olá", [1])
        self.assertEqual(post.call_count, 2)
        self.assertEqual({x["status"] for x in r["whatsapp"]}, {"enviado"})
        self.assertIsNone(self.notifs()[0]["link"])  # já foi sozinho, sem link para tocar

    def test_email(self):
        with mock.patch.object(config, "SMTP_HOST", "smtp.x"), mock.patch.object(config, "SMTP_REMETENTE", "spy@x.com"), \
             mock.patch("smtplib.SMTP") as smtp:
            r = avisos.avisar(self.b, 1, "Teste", "Olá")
        self.assertTrue(r["email"])
        enviado = smtp.return_value.__enter__.return_value.send_message.call_args[0][0]
        self.assertEqual(enviado["To"], "eu@x.com")
        self.assertIn("Teste", enviado["Subject"])

    def test_alertas_so_novidades(self):
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar antiga", 1000))])
        with self.b.escrita() as c:
            c.execute("UPDATE licitacoes SET inserido_em=datetime('now','-2 days')")
            c.execute("INSERT INTO buscas (usuario_id, nome, filtros, alerta, criado_em) VALUES "
                      "(1, 'Merenda', ?, 1, datetime('now','-1 day'))", (json.dumps({"q": "merenda"}),))
            c.execute("INSERT INTO buscas (usuario_id, nome, filtros, alerta) VALUES (1, 'Sem alerta', ?, 0)",
                      (json.dumps({"q": "merenda"}),))
        self.assertEqual(agenda.processar_alertas(self.b), 0)  # a antiga não conta
        pncp.salvar(self.b, [pncp.converter(item_pncp(2, "Merenda escolar nova", 50000)),
                             pncp.converter(item_pncp(3, "Pneus", 10))])
        self.assertEqual(agenda.processar_alertas(self.b), 1)
        n = self.notifs()[-1]
        self.assertIn("1 licitação(ões) nova(s) em “Merenda”", n["titulo"])
        self.assertIn("Merenda escolar nova", n["texto"])
        self.assertNotIn("Pneus", n["texto"])
        self.assertEqual(agenda.processar_alertas(self.b), 0)  # já avisou

    def test_documentos_vencendo(self):
        with self.b.escrita() as c:
            c.execute("INSERT INTO documentos (usuario_id, nome, validade, avisar_dias) VALUES (1, 'CND Federal', '2026-12-27', 15)")
            c.execute("INSERT INTO documentos (usuario_id, nome, validade, avisar_dias) VALUES (1, 'Alvará', '2027-06-01', 15)")
        hoje = date(2026, 12, 20)
        self.assertEqual(agenda.processar_documentos(self.b, hoje), 1)
        self.assertEqual(agenda.processar_documentos(self.b, hoje), 0)  # uma vez por dia
        self.assertIn("CND Federal vence em 7 dias", self.notifs()[0]["titulo"])
        self.assertEqual(agenda.processar_documentos(self.b, date(2026, 12, 22)), 0)  # 5 dias: não é marco
        self.assertEqual(agenda.processar_documentos(self.b, date(2026, 12, 24)), 1)  # 3 dias
        self.assertEqual(agenda.processar_documentos(self.b, date(2026, 12, 27)), 1)  # vence hoje
        self.assertIn("vence hoje", self.notifs()[-1]["titulo"])

    def test_tarefas_diarias_e_backup(self):
        with mock.patch.object(config, "BACKUPS_MANTER", 2):
            f = agenda.tarefas_diarias(self.b, datetime(2026, 12, 20, 8, 0))
            self.assertIn("backup", f)
            self.assertIn("alertas", f)
            self.assertEqual(agenda.tarefas_diarias(self.b, datetime(2026, 12, 20, 9, 0)), {})  # já rodou hoje
            pasta = os.path.join(self.dir.name, "backups")
            for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
                open(os.path.join(pasta, f"spy-{d}.db"), "w").close()
            agenda.fazer_backup(self.b)
            self.assertEqual(len(os.listdir(pasta)), 2)

    def test_funil_protege_licitacao(self):
        from radar import tarefas
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Passou", 10, dias=-200)),
                             pncp.converter(item_pncp(2, "Passou tambem", 10, dias=-200))])
        with self.b.escrita() as c:
            c.execute("INSERT INTO salvos (usuario_id, licitacao_id, etapa) VALUES (1, '12345678000190-1-000001/2026', 'ganhou')")
            c.execute("INSERT INTO salvos (usuario_id, licitacao_id) VALUES (1, '12345678000190-1-000002/2026')")
        self.assertEqual(tarefas.limpar_salvos(self.b), 1)     # só a que estava em "Analisando"
        self.assertEqual(tarefas.limpar_antigas(self.b), 1)    # a do funil continua no banco
        with self.b.conexao() as c:
            self.assertEqual(c.execute("SELECT etapa FROM salvos").fetchall()[0][0], "ganhou")


if __name__ == "__main__":
    unittest.main()
