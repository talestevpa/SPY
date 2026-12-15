"""Venda do Spy: cadastro com teste grátis, bloqueio, cobrança pelo Asaas (simulado), equipe e nota fiscal."""
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import assinaturas, auth, config
from radar.db import Banco

CNPJ = "11222333000181"
CPF = "52998224725"
HOJE = date(2026, 12, 15)


class AsaasFalso:
    """Imita a API do Asaas: guarda as chamadas e responde como ela."""
    def __init__(self):
        self.chamadas = []
        self.pagamentos = []

    def __call__(self, req, timeout=30):
        corpo = json.loads(req.data) if req.data else None
        caminho = req.full_url.split("/v3", 1)[1]
        self.chamadas.append((req.get_method(), caminho, corpo))
        if caminho == "/customers":
            r = {"id": "cus_1"}
        elif caminho == "/subscriptions" and req.get_method() == "POST":
            self.pagamentos.append({"id": "pay_1", "customer": "cus_1", "subscription": "sub_1", "value": corpo["value"],
                                    "dueDate": corpo["nextDueDate"], "status": "PENDING", "billingType": "UNDEFINED",
                                    "invoiceUrl": "https://asaas.com/i/pay_1", "externalReference": corpo["externalReference"]})
            r = {"id": "sub_1"}
        elif caminho.startswith("/subscriptions/sub_1/payments") or caminho.startswith("/payments?"):
            r = {"data": self.pagamentos}
        elif caminho == "/payments":
            r = {"id": "pay_av", "value": corpo["value"], "dueDate": corpo["dueDate"], "status": "PENDING",
                 "invoiceUrl": "https://asaas.com/i/pay_av", "externalReference": corpo["externalReference"]}
        elif caminho == "/invoices":
            r = {"id": "inv_1", "status": "SCHEDULED"}
        elif req.get_method() == "DELETE":
            r = {"deleted": True}
        else:
            r = {}
        return io.BytesIO(json.dumps(r).encode())


class TesteSituacao(unittest.TestCase):
    def test_regras(self):
        s = assinaturas.situacao
        self.assertTrue(s({"status": "teste", "teste_ate": "2026-12-20"}, HOJE)["libera"])
        self.assertEqual(s({"status": "teste", "teste_ate": "2026-12-20"}, HOJE)["dias"], 5)
        self.assertEqual(s({"status": "teste", "teste_ate": "2026-12-14"}, HOJE)["status"], "teste_acabou")
        self.assertFalse(s({"status": "teste", "teste_ate": "2026-12-14"}, HOJE)["libera"])
        self.assertEqual(s({"status": "ativa", "pago_ate": "2026-12-14"}, HOJE)["status"], "atrasada")
        self.assertFalse(s({"status": "ativa", "pago_ate": "2026-12-10"}, HOJE)["libera"])
        self.assertTrue(s({"status": "cortesia"}, HOJE)["libera"])
        self.assertFalse(s({"status": "bloqueada", "pago_ate": "2027-01-01"}, HOJE)["libera"])
        self.assertTrue(s({"status": "cancelada", "pago_ate": "2026-12-31"}, HOJE)["libera"])
        self.assertFalse(s({"status": "cancelada", "pago_ate": "2026-12-14"}, HOJE)["libera"])
        self.assertEqual(assinaturas.mais_um_mes(date(2027, 1, 31)), date(2027, 2, 28))


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteVenda(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.m.estado["segredo"] = "s"
        config.ARQUIVOS = os.path.join(self.dir.name, "arq")
        config.ASAAS_API_KEY = "chave"
        self.adm = {"uid": 1, "adm": True}
        self.asaas = AsaasFalso()
        self.ps = [mock.patch.object(self.m, "_preencher_empresa"), mock.patch.object(self.m, "_completar_assinante"),
                   mock.patch.object(self.m, "_hoje", return_value=HOJE),
                   mock.patch("urllib.request.urlopen", self.asaas)]
        for p in self.ps:
            p.start()
        self.m._CADASTROS.clear()

    def tearDown(self):
        for p in self.ps:
            p.stop()
        config.ASAAS_API_KEY = ""
        self.dir.cleanup()

    def cred(self, uid):
        return type("C", (), {"credentials": auth.criar_token(uid, False, "s", 1)})()

    def req(self, caminho):
        return type("R", (), {"url": type("U", (), {"path": caminho})(), "client": None})()

    def test_fluxo_completo(self):
        m = self.m
        m.ajustes_vendas({"valor": "149,90", "dias_teste": 7}, self.adm)
        with self.assertRaises(m.HTTPException):
            m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, senha="segredo123"),
                                self.req("/"))   # sem aceitar os termos
        r = m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, telefone="(88) 99999-0000",
                                                  senha="segredo123", aceite=True), self.req("/"))
        self.assertTrue(r["token"])
        with self.assertRaises(m.HTTPException) as e:   # mesma empresa de novo
            m.cadastrar_empresa(m.CadastroEmpresa(nome="Outra Pessoa", email="o@emp.com", cpf="11144477735", cnpj=CNPJ,
                                                  senha="segredo123", aceite=True), self.req("/"))
        self.assertEqual(e.exception.status_code, 409)
        uid = auth.autenticar(self.b, "maria@emp.com", "segredo123")["id"]
        u = m.usuario_atual(self.req("/licitacoes"), self.cred(uid))
        self.assertTrue(u["gestor"])
        a = m.minha_assinatura(u)
        self.assertEqual((a["situacao"]["status"], a["situacao"]["dias"], a["valor"]), ("teste", 7, 149.9))

        # teste acabou: bloqueia tudo, menos a tela de assinatura
        with mock.patch.object(m, "_hoje", return_value=HOJE + timedelta(days=8)):
            with self.assertRaises(m.HTTPException) as e:
                m.usuario_atual(self.req("/licitacoes"), self.cred(uid))
            self.assertEqual(e.exception.status_code, 402)
            u = m.usuario_atual(self.req("/assinatura/assinar"), self.cred(uid))
            r = m.assinar(u)
        self.assertEqual((r["assinatura"], r["link"]), ("sub_1", "https://asaas.com/i/pay_1"))
        sub = [c for c in self.asaas.chamadas if c[1] == "/subscriptions"][0][2]
        self.assertEqual((sub["value"], sub["cycle"], sub["billingType"], sub["nextDueDate"]), (149.9, "MONTHLY", "UNDEFINED", "2026-12-23"))

        # aviso do Asaas: pagamento recebido libera um mês
        with self.assertRaises(m.HTTPException):
            m.aviso_asaas({"event": "PAYMENT_RECEIVED"}, "errado")
        tok = assinaturas.ajustes(self.b)["webhook_token"]
        pag = dict(self.asaas.pagamentos[0], status="RECEIVED", paymentDate="2026-12-23")
        m.aviso_asaas({"event": "PAYMENT_RECEIVED", "payment": pag}, tok)
        m.aviso_asaas({"event": "PAYMENT_RECEIVED", "payment": pag}, tok)   # aviso repetido não soma de novo
        with mock.patch.object(m, "_hoje", return_value=HOJE + timedelta(days=9)):
            a = m.minha_assinatura(m.usuario_atual(self.req("/licitacoes"), self.cred(uid)))
        self.assertEqual((a["situacao"]["status"], a["empresa"]["pago_ate"]), ("ativa", "2027-01-23"))
        self.assertTrue(a["pagamentos"][0]["pago"])

        # painel do dono do Spy
        p = m.painel_vendas(self.adm)
        self.assertEqual((p["contagem"]["total"], p["contagem"]["ativa"], p["receita_mensal"]), (1, 1, 149.9))

        # nota fiscal: desligada até configurar; depois sai sozinha no próximo pagamento
        with self.assertRaises(m.HTTPException):
            m.emitir_nota("pay_1", self.adm)
        m.ajustes_vendas({"nfse_ligada": True, "nfse_servico_codigo": "01.07", "nfse_iss": 2}, self.adm)
        self.assertEqual(m.emitir_nota("pay_1", self.adm)["id"], "inv_1")
        inv = [c for c in self.asaas.chamadas if c[1] == "/invoices"][0][2]
        self.assertEqual((inv["payment"], inv["taxes"]["iss"]), ("pay_1", 2.0))
        m.aviso_asaas({"event": "INVOICE_AUTHORIZED", "invoice": {"id": "inv_1", "payment": "pay_1", "status": "AUTHORIZED",
                                                                     "number": "123", "pdfUrl": "https://nota.pdf"}}, tok)
        d = m.detalhe_cliente(CNPJ, self.adm)
        self.assertEqual((d["pagamentos"][0]["nota_numero"], d["pagamentos"][0]["nota_pdf"]), ("123", "https://nota.pdf"))

        # equipe: o dono cria acessos até o limite do plano
        m.ajustes_vendas({"max_usuarios": 2}, self.adm)
        m.novo_membro(m.NovoMembro(nome="Ana Lima", email="ana@emp.com", cpf="11144477735", senha="segredo123"), u)
        with self.assertRaises(m.HTTPException):
            m.novo_membro(m.NovoMembro(nome="Beto Reis", email="beto@emp.com", cpf="39053344705", senha="segredo123"), u)
        ana = auth.autenticar(self.b, "ana@emp.com", "segredo123")
        self.assertEqual(ana["cnpj"], CNPJ)
        ua = m.usuario_atual(self.req("/licitacoes"), self.cred(ana["id"]))
        with self.assertRaises(m.HTTPException):
            m.minha_equipe(ua)   # só quem cuida da conta
        m.remover_membro(ana["id"], u)

        # administrador: bloqueio, preço próprio, cobrança avulsa, pagamento por fora, cancelamento
        m.editar_cliente(CNPJ, m.EdicaoCliente(status="bloqueada"), self.adm)
        with self.assertRaises(m.HTTPException):
            m.usuario_atual(self.req("/licitacoes"), self.cred(uid))
        m.editar_cliente(CNPJ, m.EdicaoCliente(status="ativa", valor=99), self.adm)
        self.assertEqual(m.cobranca_avulsa(CNPJ, m.Avulsa(valor=50, vencimento="2026-12-30"), self.adm)["link"], "https://asaas.com/i/pay_av")
        d = m.pagamento_manual(CNPJ, m.PagamentoManual(valor=99, meses=2), self.adm)
        self.assertEqual(d["empresa"]["pago_ate"], "2027-03-23")
        d = m.cancelar_pelo_admin(CNPJ, self.adm)
        self.assertEqual(d["situacao"]["status"], "cancelada")
        self.assertIn(("DELETE", "/subscriptions/sub_1", None), self.asaas.chamadas)
        self.assertIsNotNone(m.exportar_clientes(self.adm))

    def test_clientes_antigos_e_admin(self):
        m = self.m
        # empresa criada pelo administrador fica como cortesia e não é bloqueada
        r = m.criar_usuario(m.NovoUsuario(nome="Carlos Dias", email="c@x.com", cpf=CPF, cnpj=CNPJ, senha="segredo123"), self.adm)
        u = m.usuario_atual(self.req("/licitacoes"), self.cred(r["id"]))
        self.assertEqual(m.minha_assinatura(u)["situacao"]["status"], "cortesia")
        # cadastro de empresa pelo painel, com senha provisória
        m.cadastrar_empresa_admin(m.NovaEmpresa(nome="Dora Melo", email="d@y.com", cpf="11144477735", cnpj="11444777000161",
                                                senha="provisoria1", dias_teste=14), self.adm)
        d = m.detalhe_cliente("11.444.777/0001-61", self.adm)
        self.assertEqual((d["empresa"]["teste_ate"], d["usuarios_lista"][0]["gestor"]), ("2026-12-29", 1))
        self.assertTrue(auth.autenticar(self.b, "d@y.com", "provisoria1")["trocar_senha"])

    def test_sem_chave_do_asaas(self):
        m = self.m
        config.ASAAS_API_KEY = ""
        m.ajustes_vendas({"valor": 100}, self.adm)
        m.cadastrar_empresa_admin(m.NovaEmpresa(nome="Dora Melo", email="d@y.com", cpf="11144477735", cnpj=CNPJ,
                                                senha="provisoria1"), self.adm)
        with self.assertRaises(m.HTTPException) as e:
            m.assinar_pelo_admin(CNPJ, self.adm)
        self.assertIn("chave do Asaas", e.exception.detail)


if __name__ == "__main__":
    unittest.main()
