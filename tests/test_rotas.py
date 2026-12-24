"""Chama as rotas da API diretamente (com um FastAPI 'de mentira' se o real não estiver instalado)."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import agenda, auth, avisos, config, pncp
from radar.db import Banco
from test_radar import item_pncp


@unittest.skipIf(REAL, "rodando com FastAPI de verdade: use os testes de navegador")
class TesteRotas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.m.estado["segredo"] = "segredo-de-teste"
        self.u = {"uid": 1, "adm": True}
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 250000, dias=5)),
                             pncp.converter(item_pncp(2, "Obra BID", 9e6, dias=20))])
        self.lic = "12345678000190-1-000001/2026"

    def tearDown(self):
        self.dir.cleanup()

    def H(self):
        return self.m.HTTPException

    def test_conta(self):
        m = self.m
        r = m.atualizar_conta(m.Conta(email="eu@empresa.com", whatsapp="(85) 99999-1111"), self.u)
        self.assertEqual(r["whatsapp"], "+5585999991111")
        with self.assertRaises(self.H()):
            m.atualizar_conta(m.Conta(email="ruim", whatsapp=None), self.u)
        c = m.minha_conta(self.u)
        self.assertEqual(c["email"], "eu@empresa.com")
        self.assertFalse(c["whatsapp_automatico"])

    def test_renovar_sessao(self):
        m = self.m
        t = m.renovar_sessao(self.u)["token"]
        d = auth.ler_token(t, m.estado["segredo"])
        self.assertEqual(d["uid"], 1)
        self.assertGreater(d["exp"] - datetime.now().timestamp(), 29 * 86400)

    def test_agenda_ics(self):
        m = self.m
        m.salvar(m.NovoSalvo(licitacao_id=self.lic, nota=None, etapa=None), self.u)
        with mock.patch.object(config, "SITE_URL", "https://spylicita.com.br"):
            l = m.assinatura_agenda(self.u, None)
            self.assertTrue(l["webcal"].startswith("webcal://spylicita.com.br/agenda.ics?t="))
            self.assertIn("calendar.google.com", l["google"])
            self.assertEqual(m.assinatura_agenda(self.u, None)["url"], l["url"])   # o mesmo link sempre
            token = l["url"].split("t=")[1]
            ics = m.agenda_ics(token).body
            ics = ics.decode() if isinstance(ics, bytes) else ics
            self.assertIn("BEGIN:VCALENDAR", ics)
            self.assertIn("Abertura: Merenda escolar", ics)
            novo = m.nova_assinatura_agenda(self.u, None)
            self.assertNotEqual(novo["url"], l["url"])
            with self.assertRaises(self.H()):
                m.agenda_ics(token)                                           # o antigo para de funcionar

    def test_agenda_de_cada_conta(self):
        """Cada pessoa tem link, nome e eventos próprios; aberturas são da empresa e não passam para outra."""
        m = self.m
        A, B = "11222333000181", "11444777000161"
        with self.b.escrita() as con:
            for i, nome, cnpj, gestor, mods in ((11, "Ana", A, 1, None), (12, "Beto", A, 0, None), (13, "Caio", B, 1, None),
                                                (14, "Duda", A, 0, '["agenda"]')):
                con.execute("INSERT INTO usuarios (id, usuario, nome, senha_hash, cnpj, gestor, modulos, ativo) VALUES (?,?,?,'x',?,?,?,1)",
                            (i, nome.lower() + "@x.com", nome, cnpj, gestor, mods))
        us = {i: {"uid": i, "adm": False} for i in (11, 12, 13, 14)}
        m.salvar(m.NovoSalvo(licitacao_id=self.lic, nota=None, etapa=None), us[11])
        for i, t in ((11, "Reuniao da Ana"), (12, "Reuniao do Beto"), (13, "Reuniao do Caio")):
            agenda.criar_evento(self.b, i, t, agenda._fmt(agenda.agora_br() + m.timedelta(days=2)))
        ics = {}
        for i, u in us.items():
            corpo = m.agenda_ics(m.assinatura_agenda(u, None)["url"].split("t=")[1]).body
            ics[i] = (corpo.decode() if isinstance(corpo, bytes) else corpo).replace("\r\n ", "")
        eventos = {i: {n for n in ("Ana", "Beto", "Caio") if f"SUMMARY:Reuniao d{'a' if n == 'Ana' else 'o'} {n}" in x} for i, x in ics.items()}
        self.assertEqual(eventos, {11: {"Ana"}, 12: {"Beto"}, 13: {"Caio"}, 14: set()})
        self.assertEqual([i for i, x in ics.items() if "Abertura: Merenda" in x], [11, 12])   # Duda não tem o módulo
        self.assertEqual(len({x.split("X-WR-CALNAME:")[1].split("\r\n")[0] for x in ics.values()}), 4)
        self.assertIn("Abertura", str([x["tipo"].title() for x in m.ver_agenda(us[12])["itens"]]))
        # master vendo a empresa A: só o que é da empresa, sem eventos pessoais e sem ligar o calendário errado
        vendo = {**self.u, "ver_cnpj": A, "amb": 11}
        agenda.criar_evento(self.b, 1, "Do master", agenda._fmt(agenda.agora_br() + m.timedelta(days=2)))
        self.assertEqual({x["tipo"] for x in m.ver_agenda(vendo)["itens"]}, {"abertura"})
        with self.assertRaises(self.H()):
            m.assinatura_agenda(vendo, None)

    def test_etapa_em_lote(self):
        m = self.m
        outro = "12345678000190-1-000002/2026"
        for i in (self.lic, outro):
            m.salvar(m.NovoSalvo(licitacao_id=i, nota=None, etapa=None), self.u)
        r = m.mudar_etapa_varias(m.MudarEtapa(ids=[self.lic, outro, "nao-existe"], etapa="desistiu"), self.u)
        self.assertEqual(r["alteradas"], 2)
        self.assertEqual({s["etapa"] for s in m.listar_salvos(self.u)}, {"desistiu"})
        with self.assertRaises(self.H()):
            m.mudar_etapa_varias(m.MudarEtapa(ids=[self.lic], etapa="vencida"), self.u)
        self.assertEqual(m.remover_varias(m.Remover(ids=[self.lic, outro]), self.u)["removidas"], 2)

    def test_funil(self):
        m = self.m
        m.salvar(m.NovoSalvo(licitacao_id=self.lic, nota=None, etapa=None), self.u)
        m.atualizar_salvo(self.lic, m.AtualizaSalvo(etapa="proposta", nota="Enviar até sexta", responsavel="Ana"), self.u)
        s = m.listar_salvos(self.u)[0]
        self.assertEqual((s["etapa"], s["nota"], s["responsavel"]), ("proposta", "Enviar até sexta", "Ana"))
        with self.assertRaises(self.H()):
            m.atualizar_salvo(self.lic, m.AtualizaSalvo(etapa="xyz"), self.u)
        csv = m.exportar_salvos(self.u).body
        self.assertTrue(csv.startswith("﻿"))
        self.assertIn("Proposta enviada", csv)
        self.assertIn("Merenda escolar", csv)

    def test_exportar_busca(self):
        m = self.m
        r = m.exportar(m.Request([("q", "obra")]), self.u)
        linhas = r.body.strip().splitlines()
        self.assertEqual(len(linhas), 2)
        self.assertIn("9000000,00", linhas[1])

    def test_buscas_alerta(self):
        m = self.m
        bid = m.criar_busca(m.NovaBusca(nome="Merenda", filtros={"q": "merenda"}, alerta=False), self.u)["id"]
        m.atualizar_busca(bid, m.AtualizaBusca(alerta=True), self.u)
        b = m.listar_buscas(self.u)[0]
        self.assertTrue(b["alerta"])
        self.assertEqual(b["filtros"], {"q": "merenda"})
        m.remover_busca(bid, self.u)
        self.assertEqual(m.listar_buscas(self.u), [])

    def test_eventos_e_agenda(self):
        m = self.m
        amanha = (agenda.agora_br() + timedelta(days=1)).strftime("%Y-%m-%d")
        e = m.criar_evento(m.NovoEvento(titulo="Reunião", inicio=amanha + " 14:30", descricao="Sala 2",
                                        lembretes=[60, 1440, 60], contato_ids=[], avisar_eu=True), self.u)
        self.assertEqual(e["inicio"], amanha + " 14:30:00")
        self.assertEqual(e["lembretes"], [1440, 60])
        with self.assertRaises(self.H()):
            m.criar_evento(m.NovoEvento(titulo="x", inicio="amanhã", lembretes=[]), self.u)
        ev2 = m.evento_da_licitacao(self.lic, m.EventoDaLicitacao(lembretes=[1440], contato_ids=[]), self.u)
        self.assertTrue(ev2["titulo"].startswith("Abertura: Merenda"))
        m.salvar(m.NovoSalvo(licitacao_id=self.lic), self.u)
        m.criar_documento(m.Documento(nome="CND Federal", validade=amanha, avisar_dias=15), self.u)
        tipos = {i["tipo"] for i in m.ver_agenda(self.u, None, None)["itens"]}
        self.assertEqual(tipos, {"evento", "abertura", "documento"})
        m.atualizar_evento(e["id"], m.NovoEvento(titulo="Reunião nova", inicio=amanha, lembretes=[30], contato_ids=[]), self.u)
        self.assertEqual(m._evento(e["id"], 1)["inicio"], amanha + " 09:00:00")
        m.remover_evento(e["id"], self.u)
        with self.assertRaises(self.H()):
            m._evento(e["id"], 1)

    def test_documentos(self):
        m = self.m
        m.criar_documento(m.Documento(nome="FGTS", validade="2030-01-10", observacao=None, avisar_dias=10), self.u)
        d = m.listar_documentos(self.u)[0]
        self.assertGreater(d["dias_restantes"], 1000)
        with self.assertRaises(self.H()):
            m.criar_documento(m.Documento(nome="x", validade="10/01/2030"), self.u)

    def test_notificacoes(self):
        m = self.m
        avisos.notificar(self.b, 1, "Oi", "texto")
        avisos.notificar(self.b, 1, "Oi 2", "texto")
        r = m.listar_notificacoes(self.u)
        self.assertEqual(r["nao_lidas"], 2)
        m.marcar_lidas(m.Lidas(ids=[r["itens"][0]["id"]]), self.u)
        self.assertEqual(m.listar_notificacoes(self.u)["nao_lidas"], 1)
        m.marcar_lidas(m.Lidas(ids=[]), self.u)
        self.assertEqual(m.listar_notificacoes(self.u)["nao_lidas"], 0)

    def test_backup(self):
        r = self.m.baixar_backup({"uid": 1, "adm": True})
        self.assertTrue(os.path.exists(r.path))


if __name__ == "__main__":
    unittest.main()
