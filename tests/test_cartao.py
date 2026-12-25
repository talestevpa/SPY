"""Cadastro com código no e-mail, teste de 2 dias e cartão cobrado no fim (Asaas simulado)."""
import importlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.parse
from datetime import date, timedelta
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import assinaturas, auth, avisos, config
from radar.db import Banco

CNPJ, CPF, HOJE = "11222333000181", "52998224725", date(2026, 12, 25)


class Asaas:
    def __init__(self):
        self.chamadas, self.vivas, self.n, self.avisos = [], {}, 0, []

    def __call__(self, req, timeout=30):
        corpo = json.loads(req.data) if req.data else None
        c, m = req.full_url.split("/v3", 1)[1], req.get_method()
        self.chamadas.append((m, c, corpo))
        r = {}
        if c == "/customers":
            r = {"id": "cus_1"}
        elif c == "/checkouts":
            self.n += 1
            r = {"id": f"chk_{self.n}"}
        elif c == "/subscriptions" and m == "POST":
            self.vivas["sub_pix"] = "PIX"
            r = {"id": "sub_pix"}
        elif c.startswith("/subscriptions?"):
            r = {"data": [{"id": k, "billingType": v, "status": "ACTIVE"} for k, v in self.vivas.items()]}
        elif c.endswith("/payments?limit=20"):
            r = {"data": [{"id": "pay_pix", "subscription": "sub_pix", "value": 100, "dueDate": "2026-12-25", "status": "PENDING",
                           "billingType": "PIX", "invoiceUrl": "https://asaas.com/i/pix"}]}
        elif m == "DELETE":
            self.vivas.pop(c.rsplit("/", 1)[1], None)
        elif c.startswith("/webhooks"):
            if m == "GET":
                r = {"data": self.avisos}
            elif m == "POST":
                self.avisos.append({**corpo, "id": "wh_1"})
        elif c.startswith("/finance"):
            r = {"balance": 10}
        return io.BytesIO(json.dumps(r).encode())


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteCartao(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        m.estado.update(banco=self.b, segredo="s")
        self.asaas, self.emails, self.hoje = Asaas(), [], HOJE
        self.adm = {"uid": 1, "adm": True}
        for p in (mock.patch.object(m, "_preencher_empresa"), mock.patch.object(m, "_completar_assinante"),
                  mock.patch.object(m, "_hoje", lambda: self.hoje), mock.patch("urllib.request.urlopen", self.asaas),
                  mock.patch.object(config, "ASAAS_API_KEY", "chave"), mock.patch.object(config, "SMTP_HOST", "smtp.x"),
                  mock.patch.object(config, "SMTP_USUARIO", "spy@x.com"),
                  mock.patch.object(avisos, "enviar_email", lambda d, a, t: self.emails.append((d, a, t)) or True)):
            p.start(); self.addCleanup(p.stop)
        m._CADASTROS.clear(); m._CNPJS_CONSULTADOS.clear()
        m.ajustes_vendas({"faixas": [{"nome": "Equipe", "usuarios": 3, "mensal": 100, "anual": 1000}]}, self.adm)
        self.tok = assinaturas.ajustes(self.b)["webhook_token"]

    def tearDown(self):
        self.dir.cleanup()

    def req(self, c="/x"):
        return type("R", (), {"url": type("U", (), {"path": c})(), "client": None})()

    def cadastra(self, email="maria@emp.com", cnpj=CNPJ):
        m = self.m
        return m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email=email, cpf=CPF, cnpj=cnpj, senha="segredo123", aceite=True), self.req("/"))

    def codigo(self):
        return re.match(r"\d{6}", self.emails[-1][1]).group(0)

    def dona(self, caminho="/assinatura"):
        uid = auth.autenticar(self.b, "maria@emp.com", "segredo123")["id"]
        return self.m.usuario_atual(self.req(caminho), type("C", (), {"credentials": self.m._nova_sessao(uid, False, 1)})())

    def conta(self):
        r = self.cadastra()
        return self.m.confirmar_cadastro(self.m.CodigoCadastro(confirmar=r["confirmar"], codigo=self.codigo()), self.req("/"))

    def aviso(self, ev, **k):
        return self.m.aviso_asaas({"event": ev, **k}, self.tok)

    def situacao(self):
        return self.m.minha_assinatura(self.dona())["situacao"]["status"]

    def pago(self):
        return {"id": "pay_1", "customer": "cus_1", "subscription": "sub_c", "value": 100, "dueDate": "2026-12-27", "billingType": "CREDIT_CARD"}

    def comeca_teste(self):
        self.conta()
        r = self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.asaas.vivas["sub_c"] = "CREDIT_CARD"
        self.aviso("SUBSCRIPTION_CREATED", subscription={"id": "sub_c", "customer": "cus_1", "billingType": "CREDIT_CARD", "checkoutSession": "chk_1"})
        return r

    def test_email_precisa_ser_confirmado(self):
        m = self.m
        r = self.cadastra()
        self.assertNotIn("token", r)
        with self.b.conexao() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM usuarios WHERE admin=0").fetchone()[0], 0)      # nada criado ainda
            g = con.execute("SELECT * FROM cadastros_pendentes").fetchone()
        self.assertNotIn("segredo123", g["dados"]); self.assertNotIn(self.codigo(), g["codigo"])
        errado = "000000" if self.codigo() != "000000" else "111111"
        for _ in range(5):
            with self.assertRaises(m.HTTPException) as e:
                m.confirmar_cadastro(m.CodigoCadastro(confirmar=r["confirmar"], codigo=errado), self.req("/"))
            self.assertEqual(e.exception.status_code, 422)
        with self.assertRaises(m.HTTPException) as e:                          # nem o certo passa depois de 5 erros
            m.confirmar_cadastro(m.CodigoCadastro(confirmar=r["confirmar"], codigo=self.codigo()), self.req("/"))
        self.assertEqual(e.exception.status_code, 429)
        with self.assertRaises(m.HTTPException):                               # outro código só depois de 1 minuto
            m.reenviar_codigo(m.CodigoCadastro(confirmar=r["confirmar"]))
        with self.b.escrita() as con:
            con.execute("UPDATE cadastros_pendentes SET enviado_em=enviado_em-61")
        m.reenviar_codigo(m.CodigoCadastro(confirmar=r["confirmar"]))
        self.assertTrue(m.confirmar_cadastro(m.CodigoCadastro(confirmar=r["confirmar"], codigo=self.codigo()), self.req("/"))["falta_cartao"])
        with self.assertRaises(m.HTTPException) as e:                          # o mesmo código não vale duas vezes
            m.confirmar_cadastro(m.CodigoCadastro(confirmar=r["confirmar"], codigo=self.codigo()), self.req("/"))
        self.assertEqual(e.exception.status_code, 410)

    def test_codigo_vence(self):
        r = self.cadastra()
        with self.b.escrita() as con:
            con.execute("UPDATE cadastros_pendentes SET vence_em=1")
        with self.assertRaises(self.m.HTTPException) as e:
            self.m.confirmar_cadastro(self.m.CodigoCadastro(confirmar=r["confirmar"], codigo=self.codigo()), self.req("/"))
        self.assertEqual(e.exception.status_code, 410)

    def test_cartao_teste_e_cobranca(self):
        self.conta()
        self.assertEqual(self.situacao(), "falta_cartao")
        with self.assertRaises(self.m.HTTPException) as e:                     # sem cartão não usa
            self.dona("/licitacoes")
        self.assertEqual(e.exception.status_code, 402)
        self.assertEqual(self.m.minha_assinatura(self.dona())["primeira_cobranca"], "2026-12-27")
        r = self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.assertEqual(r["link"], "https://asaas.com/checkoutSession/show?id=chk_1")
        ck = [c for c in self.asaas.chamadas if c[1] == "/checkouts"][0][2]
        self.assertEqual((ck["subscription"], ck["items"][0]["value"], ck["billingTypes"]),
                         ({"cycle": "MONTHLY", "nextDueDate": "2026-12-27 12:00:00"}, 100.0, ["CREDIT_CARD"]))
        self.assertEqual(self.situacao(), "falta_cartao")                       # abrir a página não basta
        self.aviso("CHECKOUT_PAID", checkout={"id": "chk_1"})
        self.aviso("SUBSCRIPTION_CREATED", subscription={"id": "sub_c", "customer": "cus_1", "billingType": "CREDIT_CARD"})   # sem o id do checkout
        self.aviso("PAYMENT_CREATED", payment={**self.pago(), "status": "PENDING", "checkoutSession": "chk_1"})
        self.aviso("CHECKOUT_PAID", checkout={"id": "chk_1"})
        self.assertEqual(self.situacao(), "teste")
        self.dona("/licitacoes")
        with self.b.conexao() as con:
            a = con.execute("SELECT * FROM assinantes").fetchone()
        self.assertEqual((a["asaas_assinatura"], a["teste_ate"], a["pago_ate"]), ("sub_c", "2026-12-27", None))
        self.assertEqual(len([x for x in self.emails if "começou" in x[1]]), 1)
        # véspera: um lembrete só
        self.assertEqual([assinaturas.avisar_cobrancas(self.b, HOJE + timedelta(days=d)) for d in (0, 1, 1)], [0, 1, 0])
        self.assertIn("R$ 100,00", self.emails[-1][2])
        # fim do teste: cobrou
        self.hoje = HOJE + timedelta(days=2)
        self.aviso("PAYMENT_CONFIRMED", payment={**self.pago(), "status": "CONFIRMED"})
        self.assertEqual(self.situacao(), "ativa")
        with self.b.conexao() as con:
            self.assertEqual(con.execute("SELECT pago_ate FROM assinantes").fetchone()[0], "2027-01-27")

    def test_cancelar_no_teste_nao_cobra(self):
        self.comeca_teste()
        self.m.cancelar_assinatura(self.dona())
        self.assertEqual(self.asaas.vivas, {})
        self.assertEqual(self.situacao(), "cancelada")
        self.dona("/licitacoes")                                                # usa até o fim do teste
        self.assertEqual(assinaturas.avisar_cobrancas(self.b, HOJE + timedelta(days=1)), 0)
        self.hoje = HOJE + timedelta(days=3)
        self.assertEqual(self.situacao(), "encerrada")
        self.assertEqual(self.m.minha_assinatura(self.dona())["primeira_cobranca"], "2026-12-28")    # não ganha outro teste

    def test_cancelar_antes_do_aviso_da_assinatura(self):
        """O Asaas confirma o cartão mas o aviso com o número da assinatura atrasa: não pode sobrar cobrança."""
        self.conta()
        self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.aviso("CHECKOUT_PAID", checkout={"id": "chk_1"})
        with self.assertRaises(self.m.HTTPException) as e:                      # ainda nem existe no Asaas: não finge que cancelou
            self.m.cancelar_assinatura(self.dona())
        self.assertEqual(self.situacao(), "teste")
        self.asaas.vivas["sub_c"] = "CREDIT_CARD"
        self.m.cancelar_assinatura(self.dona())
        self.assertEqual(self.asaas.vivas, {})
        self.asaas.vivas["sub_z"] = "CREDIT_CARD"                               # chega atrasada depois do cancelamento
        self.aviso("SUBSCRIPTION_CREATED", subscription={"id": "sub_z", "customer": "cus_1", "billingType": "CREDIT_CARD", "checkoutSession": "chk_1"})
        self.assertEqual((self.asaas.vivas, self.situacao()), ({}, "cancelada"))

    def test_cadastrou_duas_vezes(self):
        self.conta()
        for _ in range(2):
            self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        for k, sub in (("chk_1", "sub_a"), ("chk_2", "sub_b")):
            self.asaas.vivas[sub] = "CREDIT_CARD"
            self.aviso("SUBSCRIPTION_CREATED", subscription={"id": sub, "customer": "cus_1", "billingType": "CREDIT_CARD", "checkoutSession": k})
        self.assertEqual(list(self.asaas.vivas), ["sub_a"])

    def test_aviso_nao_chegou(self):
        self.conta()
        self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.assertEqual(self.m.atualizar_pagamentos(self.dona())["situacao"]["status"], "falta_cartao")
        self.asaas.vivas["sub_c"] = "CREDIT_CARD"
        self.assertEqual(self.m.atualizar_pagamentos(self.dona())["situacao"]["status"], "teste")

    def test_pix_sem_teste_e_troca_para_cartao(self):
        self.conta()
        self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="PIX"))
        self.aviso("SUBSCRIPTION_CREATED", subscription={"id": "sub_pix", "customer": "cus_1", "billingType": "PIX"})
        sub = [c for c in self.asaas.chamadas if c[1] == "/subscriptions"][0][2]
        self.assertEqual(sub["nextDueDate"], "2026-12-25")
        self.assertEqual(self.situacao(), "falta_cartao")                       # só libera quando pagar
        self.m.assinar(self.dona(), self.m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.asaas.vivas["sub_c"] = "CREDIT_CARD"
        self.aviso("SUBSCRIPTION_CREATED", subscription={"id": "sub_c", "customer": "cus_1", "billingType": "CREDIT_CARD", "checkoutSession": "chk_1"})
        self.assertEqual((list(self.asaas.vivas), self.situacao()), (["sub_c"], "teste"))

    def test_sem_asaas_ou_email_nao_trava_o_cadastro(self):
        with mock.patch.object(config, "ASAAS_API_KEY", ""), mock.patch.object(config, "SMTP_HOST", ""):
            r = self.cadastra()
        self.assertTrue(r["token"]); self.assertFalse(r["falta_cartao"])
        a = self.m.minha_assinatura(self.dona())
        self.assertEqual((a["situacao"]["status"], a["empresa"]["teste_ate"]), ("teste", "2026-12-27"))

    def test_liga_os_avisos_sozinho(self):
        for esperado in ("criado", "conferido"):
            self.assertEqual(self.m.testar_asaas(self.adm)["webhook"], esperado)
        self.assertIn("CHECKOUT_PAID", self.asaas.avisos[0]["events"])
        self.assertEqual(len(self.asaas.avisos), 1)

    def test_prazo_antigo_vira_2_dias(self):
        with self.b.escrita() as con:
            con.execute("DELETE FROM controle WHERE chave='mig:teste2'")
            con.execute("INSERT INTO controle (chave, valor) VALUES ('cob:dias_teste', '15') ON CONFLICT(chave) DO UPDATE SET valor='15'")
        cam = self.b.caminho
        assinaturas._AJ_CACHE.clear()
        self.assertEqual(assinaturas.ajustes(Banco(cam))["dias_teste"], 2)


if __name__ == "__main__":
    unittest.main()
