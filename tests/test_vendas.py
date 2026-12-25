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
        # cancelou durante o teste: o teste vai até o fim
        c = s({"status": "cancelada", "teste_ate": "2026-12-20"}, HOJE)
        self.assertEqual((c["status"], c["libera"]), ("cancelada", True))
        self.assertFalse(s({"status": "cancelada", "teste_ate": "2026-12-14"}, HOJE)["libera"])
        # cancelou com o ano pago: vale até o fim do ano
        self.assertTrue(s({"status": "cancelada", "ciclo": "anual", "pago_ate": "2027-11-30"}, HOJE)["libera"])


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
        assinaturas.salvar_ajustes(self.b, {"exige_cartao": False, "dias_teste": 7})   # as regras do cartão têm testes próprios
        self.m._CNPJS_CONSULTADOS.clear()

    def tearDown(self):
        for p in self.ps:
            p.stop()
        config.ASAAS_API_KEY = ""
        self.dir.cleanup()

    def cred(self, uid):
        return type("C", (), {"credentials": self.m._nova_sessao(uid, False, 1)})()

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
        self.assertEqual((sub["value"], sub["cycle"], sub["billingType"], sub["nextDueDate"]), (149.9, "MONTHLY", "PIX", "2026-12-23"))
        # sem boleto: só Pix ou cartão; trocar para cartão atualiza a assinatura e as cobranças em aberto
        with self.assertRaises(m.HTTPException):
            m.assinar(u, m.EscolhaPlano(ciclo="mensal", forma="BOLETO"))
        m.assinar(u, m.EscolhaPlano(ciclo="mensal", forma="CREDIT_CARD"))
        self.assertIn(("PUT", "/subscriptions/sub_1", {"billingType": "CREDIT_CARD", "updatePendingPayments": True}), self.asaas.chamadas)
        self.assertEqual(assinaturas.resumo(self.b, CNPJ, HOJE)["forma"], "CREDIT_CARD")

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


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteAmbienteEPlanoAnual(TesteVenda):
    """Cada CNPJ tem o seu ambiente: a equipe vê os mesmos dados; outra empresa não vê nada."""
    test_fluxo_completo = test_clientes_antigos_e_admin = test_sem_chave_do_asaas = None

    def entrar(self, email):
        uid = auth.autenticar(self.b, email, "segredo123")["id"]
        return self.m.usuario_atual(self.req("/x"), self.cred(uid))

    def test_ambiente_por_cnpj(self):
        m = self.m
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, senha="segredo123", aceite=True), self.req("/"))
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Outra Dona", email="o@b.com", cpf="39053344705", cnpj="11444777000161",
                                              senha="segredo123", aceite=True), self.req("/"))
        dona = self.entrar("maria@emp.com")
        m.novo_membro(m.NovoMembro(nome="Ana Lima", email="ana@emp.com", cpf="11144477735", senha="segredo123"), dona)
        with self.b.escrita() as con:
            con.execute("UPDATE usuarios SET trocar_senha=0")
        ana, outra = self.entrar("ana@emp.com"), self.entrar("o@b.com")
        self.assertEqual(ana["amb"], dona["uid"])
        m.criar_contato(m.NovoContato(nome="Fornecedor", whatsapp="88999990000"), ana)
        self.assertEqual(len(m.listar_contatos(dona)), 1)     # a equipe compartilha
        self.assertEqual(len(m.listar_contatos(outra)), 0)    # outra empresa não vê
        # passar a conta para a Ana leva os dados junto
        m.passar_responsavel(ana["uid"], dona)
        ana, dona = self.entrar("ana@emp.com"), self.entrar("maria@emp.com")
        self.assertTrue(ana["gestor"])
        self.assertEqual(dona["amb"], ana["uid"])
        self.assertEqual(len(m.listar_contatos(dona)), 1)
        # o administrador remove a responsável: a conta passa para a outra pessoa, sem perder dados
        m.remover_usuario(ana["uid"], self.adm)
        dona = self.entrar("maria@emp.com")
        self.assertTrue(dona["gestor"])
        self.assertEqual(len(m.listar_contatos(dona)), 1)

    def test_plano_anual(self):
        m = self.m
        m.ajustes_vendas({"valor": 150, "valor_anual": 1500}, self.adm)
        self.assertEqual(m.plano_publico()["planos"]["desconto_anual"], 17)
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, senha="segredo123", aceite=True), self.req("/"))
        u = self.entrar("maria@emp.com")
        r = m.assinar(u, m.EscolhaPlano(ciclo="anual"))
        sub = [c for c in self.asaas.chamadas if c[1] == "/subscriptions"][-1][2]
        self.assertEqual((r["ciclo"], sub["cycle"], sub["value"]), ("anual", "YEARLY", 1500.0))
        tok = assinaturas.ajustes(self.b)["webhook_token"]
        pag = dict(self.asaas.pagamentos[-1], status="RECEIVED", paymentDate=sub["nextDueDate"])
        m.aviso_asaas({"event": "PAYMENT_RECEIVED", "payment": pag}, tok)
        a = m.minha_assinatura(u)
        self.assertEqual((a["empresa"]["pago_ate"], a["ciclo"]), ("2027-12-22", "anual"))   # 12 meses depois do fim do teste
        self.assertIn("anual", a["situacao"]["mensagem"])
        self.assertEqual(m.painel_vendas(self.adm)["receita_mensal"], 125.0)
        # cobrança avulsa só libera acesso se marcar os meses
        m.cobranca_avulsa(CNPJ, m.Avulsa(valor=300, vencimento="2026-12-30", descricao="Implantação"), self.adm)
        m.aviso_asaas({"event": "PAYMENT_RECEIVED", "payment": {"id": "pay_av", "value": 300, "dueDate": "2026-12-30", "status": "RECEIVED",
                                                                 "externalReference": CNPJ}}, tok)
        self.assertEqual(m.minha_assinatura(u)["empresa"]["pago_ate"], "2027-12-22")

    def test_cnpj_no_cadastro(self):
        m = self.m
        with mock.patch.object(m.cadastro, "consultar_cnpj", return_value={"razao_social": "EXEMPLO LTDA", "nome_fantasia": "EXEMPLO",
                                                                             "cidade": "Sobral", "uf": "CE", "situacao": "ATIVA"}):
            r = m.consultar_cnpj_cadastro("11.222.333/0001-81", self.req("/"))
        self.assertEqual((r["razao_social"], r["ativa"], r["ja_tem_conta"]), ("EXEMPLO LTDA", True, False))
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, senha="segredo123", aceite=True), self.req("/"))
        self.assertTrue(m.consultar_cnpj_cadastro(CNPJ, self.req("/"))["ja_tem_conta"])
        u = self.entrar("maria@emp.com")
        self.assertEqual(m.eu(u)["empresa_nome"], "EXEMPLO")
        self.assertEqual(m.ver_empresa(u)["dados"]["razao_social"], "EXEMPLO LTDA")
        with mock.patch.object(m.cadastro, "consultar_cnpj", return_value={"razao_social": "VELHA LTDA", "situacao": "BAIXADA"}):
            self.assertFalse(m.consultar_cnpj_cadastro("11444777000161", self.req("/"))["ativa"])
        with self.assertRaises(m.HTTPException):
            m.cadastrar_empresa(m.CadastroEmpresa(nome="Beto Reis", email="b@b.com", cpf="39053344705", cnpj="11444777000161",
                                                  senha="segredo123", aceite=True), self.req("/"))


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteAparelhosPlanosChat(TesteVenda):
    test_fluxo_completo = test_clientes_antigos_e_admin = test_sem_chave_do_asaas = None

    def setUp(self):
        super().setUp()
        m = self.m
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Maria Souza", email="maria@emp.com", cpf=CPF, cnpj=CNPJ, senha="segredo123", aceite=True), self.req("/"))
        self.uid = auth.autenticar(self.b, "maria@emp.com", "segredo123")["id"]

    def test_um_aparelho_por_vez(self):
        m = self.m
        t1 = m._nova_sessao(self.uid, False, 1)
        c1 = type("C", (), {"credentials": t1})()
        m.usuario_atual(self.req("/x"), c1)
        t2 = m._nova_sessao(self.uid, False, 1)          # entrou em outro aparelho
        with self.assertRaises(m.HTTPException) as e:
            m.usuario_atual(self.req("/x"), c1)
        self.assertIn("outro aparelho", e.exception.detail)
        u2 = m.usuario_atual(self.req("/x"), type("C", (), {"credentials": t2})())
        self.assertEqual(len(m.meus_aparelhos(u2)["aparelhos"]), 1)
        m.ajustes_vendas({"aparelhos": 2}, self.adm)       # o dono do Spy libera 2 aparelhos
        t3 = m._nova_sessao(self.uid, False, 1)
        m.usuario_atual(self.req("/x"), type("C", (), {"credentials": t2})())
        m.usuario_atual(self.req("/x"), type("C", (), {"credentials": t3})())
        # login antigo (sem sessão) de cliente não vale mais
        with self.assertRaises(m.HTTPException):
            m.usuario_atual(self.req("/x"), type("C", (), {"credentials": auth.criar_token(self.uid, False, "s", 1)})())
        m.sair_deste_aparelho(u2)
        with self.assertRaises(m.HTTPException):
            m.usuario_atual(self.req("/x"), type("C", (), {"credentials": t2})())

    def test_planos_por_usuarios(self):
        m = self.m
        with self.assertRaises(m.HTTPException):
            m.ajustes_vendas({"faixas": [{"nome": "Solo", "usuarios": 1, "mensal": 0}]}, self.adm)
        m.ajustes_vendas({"faixas": [{"nome": "Solo", "usuarios": 1, "mensal": 99, "anual": 990},
                                     {"nome": "Equipe", "usuarios": 3, "mensal": "199,90", "anual": 1990},
                                     {"nome": "Empresa", "usuarios": 10, "mensal": 399, "anual": 3990}]}, self.adm)
        pl = m.plano_publico()["planos"]["faixas"]
        self.assertEqual([(f["nome"], f["usuarios"], f["mensal"], f["desconto_anual"]) for f in pl],
                         [("Solo", 1, 99.0, 17), ("Equipe", 3, 199.9, 17), ("Empresa", 10, 399.0, 17)])
        u = self.m.usuario_atual(self.req("/x"), self.cred(self.uid))
        self.assertEqual(m.minha_equipe(u)["max_usuarios"], 10)           # no teste vale o maior plano
        m.novo_membro(m.NovoMembro(nome="Ana Lima", email="ana@emp.com", cpf="11144477735", senha="segredo123"), u)
        with self.assertRaises(m.HTTPException) as e:                     # 2 usuários não cabem no Solo
            m.assinar(u, m.EscolhaPlano(ciclo="mensal", faixa="u1"))
        self.assertIn("2 usuários", e.exception.detail)
        r = m.assinar(u, m.EscolhaPlano(ciclo="anual", faixa="u3"))
        sub = [c for c in self.asaas.chamadas if c[1] == "/subscriptions"][-1][2]
        self.assertEqual((r["faixa"], sub["value"], sub["cycle"]), ("u3", 1990.0, "YEARLY"))
        self.assertEqual(m.minha_equipe(u)["max_usuarios"], 3)
        m.novo_membro(m.NovoMembro(nome="Beto Reis", email="beto@emp.com", cpf="39053344705", senha="segredo123"), u)
        with self.assertRaises(m.HTTPException):                          # passou do plano Equipe
            m.novo_membro(m.NovoMembro(nome="Caio Dias", email="caio@emp.com", cpf="86288366757", senha="segredo123"), u)
        # muda para o plano maior no mesmo ciclo: só atualiza o valor no Asaas
        m.assinar(u, m.EscolhaPlano(ciclo="anual", faixa="u10"))
        self.assertIn(("PUT", "/subscriptions/sub_1", {"value": 3990.0, "updatePendingPayments": True}), self.asaas.chamadas)

    def test_acessos_por_empresa_e_usuario(self):
        m = self.m
        u = m.usuario_atual(self.req("/x"), self.cred(self.uid))
        m.novo_membro(m.NovoMembro(nome="Ana Lima", email="ana@emp.com", cpf="11144477735", senha="segredo123"), u)
        ana_id = auth.autenticar(self.b, "ana@emp.com", "segredo123")["id"]
        ana = lambda: m.usuario_atual(self.req("/x"), self.cred(ana_id))
        # 1º nível: a empresa (CNPJ) só tem licitações e agenda
        m.modulos_da_empresa(CNPJ, m.ModulosEmpresa(modulos=["licitacoes", "agenda"]), self.adm)
        self.assertEqual(sorted(ana()["_mods"]), ["agenda", "licitacoes"])
        with self.assertRaises(m.HTTPException):
            m._exige(ana(), "contratos")
        eq = m.minha_equipe(u)
        self.assertEqual(sorted(eq["modulos_empresa"]), ["agenda", "licitacoes"])
        # 2º nível: o gestor tira a agenda da Ana; ela fica só com licitações
        m.modulos_membro(ana_id, m.ModulosMembro(modulos=["licitacoes"]), u)
        self.assertEqual(ana()["_mods"], ["licitacoes"])
        # o master vê empresas e, dentro delas, os usuários
        r = m.empresas_e_usuarios(self.adm)
        emp = [e for e in r["empresas"] if e["cnpj"] == CNPJ][0]
        self.assertEqual(sorted(x["email"] for x in emp["usuarios"]), ["ana@emp.com", "maria@emp.com"])
        self.assertTrue(r["master"] and all(x["admin"] for x in r["master"]))
        # o master entra no ambiente da empresa e vê os dados dela
        with self.b.escrita() as con:
            con.execute("INSERT INTO licitacoes (id, objeto, fonte, data_sessao) VALUES ('9-1-1/2099', 'Obra', 'pncp', '2099-01-01 10:00:00')")
        m.salvar(m.NovoSalvo(licitacao_id="9-1-1/2099"), u)
        req = type("R", (), {"url": type("U", (), {"path": "/salvos"})(), "client": None, "headers": {"x-spy-empresa": CNPJ}})()
        master = m.usuario_atual(req, type("C", (), {"credentials": m._nova_sessao(1, True, 1)})())
        self.assertEqual(master["ver_cnpj"], CNPJ)
        self.assertEqual([x["id"] for x in m._salvos(m._amb(master))], ["9-1-1/2099"])
        # quem não é master não consegue abrir outra empresa
        req2 = type("R", (), {"url": type("U", (), {"path": "/salvos"})(), "client": None, "headers": {"x-spy-empresa": "11444777000161"}})()
        self.assertNotIn("ver_cnpj", m.usuario_atual(req2, self.cred(ana_id)))

    def test_consorcio(self):
        m = self.m
        u = m.usuario_atual(self.req("/x"), self.cred(self.uid))
        with self.b.escrita() as con:
            con.execute("INSERT INTO licitacoes (id, objeto, informacao, fonte) VALUES ('1-1-1/2026', 'Obra', "
                        "'É vedada a participação de empresas reunidas em consórcio.', 'pncp')")
            con.execute("INSERT INTO licitacoes (id, objeto, fonte) VALUES ('2-1-1/2026', 'Manutenção predial', 'pncp')")
        self.assertEqual(m.busca.obter(self.b, "1-1-1/2026")["consorcio"], "vedado")      # direto do aviso
        self.assertIsNone(m.busca.obter(self.b, "2-1-1/2026").get("consorcio"))
        antes = m.ia.obter_material
        def material(texto, falhas=()):
            mat = m.ia.Material("aviso")
            mat.partes.append(("edital.pdf", texto + " " + "x " * 2000))
            mat.falhas = list(falhas)
            return lambda lic: mat
        try:
            m.ia.obter_material = material("7.3. Será permitida a participação de empresas reunidas em consórcio, limitado a 3 empresas.")
            r = m.consultar_consorcio("2-1-1/2026", u)
            # edital que se contradiz ou que só cita consórcio sem regra clara: nunca afirma, manda conferir
            with self.b.escrita() as con:
                con.execute("INSERT INTO licitacoes (id, objeto, fonte) VALUES ('3-1-1/2026', 'Obra', 'pncp'), ('4-1-1/2026', 'Obra', 'pncp'), "
                            "('5-1-1/2026', 'Obra', 'pncp')")
            m.ia.obter_material = material("4.1 É vedada a participação de empresas em consórcio. ... 9.2 Será permitida a participação "
                                           "de empresas reunidas em consórcio.")
            self.assertEqual(m.consultar_consorcio("3-1-1/2026", u)["consorcio"], "conferir")
            m.ia.obter_material = material("No caso de consórcio, a empresa líder apresentará os documentos.")
            self.assertEqual(m.consultar_consorcio("4-1-1/2026", u)["consorcio"], "conferir")
            # sem a palavra consórcio, mas com um arquivo que não abriu: não afirma que o edital não fala
            m.ia.obter_material = material("Objeto: manutenção predial.", falhas=["anexo.zip"])
            self.assertEqual(m.consultar_consorcio("5-1-1/2026", u)["consorcio"], "conferir")
        finally:
            m.ia.obter_material = antes
        self.assertEqual((r["consorcio"], r["fonte"]), ("permitido", "edital"))
        self.assertEqual(m.busca.obter(self.b, "2-1-1/2026")["consorcio"], "permitido")   # gravado para os próximos

    def test_chat(self):
        m = self.m
        u = m.usuario_atual(self.req("/x"), self.cred(self.uid))
        m.novo_membro(m.NovoMembro(nome="Ana Lima", email="ana@emp.com", cpf="11144477735", senha="segredo123"), u)
        ana = m.usuario_atual(self.req("/x"), self.cred(auth.autenticar(self.b, "ana@emp.com", "segredo123")["id"]))
        with self.assertRaises(m.HTTPException):
            m.enviar_mensagem(m.MensagemChat(texto="x" * 141), u)          # passou de 140 caracteres
        m.enviar_mensagem(m.MensagemChat(texto="Bom dia, equipe!"), u)
        self.assertEqual(m.chat_nao_lidas(ana)["nao_lidas"], 1)
        r = m.mensagens_do_chat(ana)
        self.assertEqual((r["mensagens"][0]["autor"], r["mensagens"][0]["minha"]), ("Maria Souza", False))
        self.assertEqual(m.chat_nao_lidas(ana)["nao_lidas"], 0)
        with self.assertRaises(m.HTTPException):
            m.enviar_mensagem(m.MensagemChat(canal="99999999000199-1-000001/2026", texto="oi"), u)   # licitação que não existe
        with self.b.escrita() as con:
            con.execute("INSERT INTO licitacoes (id, objeto) VALUES ('08348971000139-1-000010/2026', 'Merenda escolar')")
        m.enviar_mensagem(m.MensagemChat(canal="08348971000139-1-000010/2026", texto="Vamos participar?"), ana)
        canais = m.canais_do_chat(u)["canais"]
        self.assertEqual([(c["canal"], c["nao_lidas"]) for c in canais], [("geral", 0), ("08348971000139-1-000010/2026", 1)])
        self.assertEqual(canais[1]["titulo"], "Merenda escolar")
        # outra empresa não vê nada
        m.cadastrar_empresa(m.CadastroEmpresa(nome="Outra Dona", email="o@b.com", cpf="39053344705", cnpj="11444777000161",
                                              senha="segredo123", aceite=True), self.req("/"))
        outra = m.usuario_atual(self.req("/x"), self.cred(auth.autenticar(self.b, "o@b.com", "segredo123")["id"]))
        self.assertEqual(m.mensagens_do_chat(outra)["mensagens"], [])
        # apagar: a própria pessoa (ou quem cuida da conta)
        mid = m.mensagens_do_chat(u)["mensagens"][0]["id"]
        with self.assertRaises(m.HTTPException):
            m.apagar_mensagem(mid, ana)
        m.apagar_mensagem(mid, u)
        self.assertTrue(m.mensagens_do_chat(u)["mensagens"][0]["apagada"])
        # apagar várias de uma vez: quem não é gestor só apaga as próprias; outra empresa não apaga nada
        a1 = m.enviar_mensagem(m.MensagemChat(texto="um"), ana)["id"]
        a2 = m.enviar_mensagem(m.MensagemChat(texto="dois"), ana)["id"]
        g1 = m.enviar_mensagem(m.MensagemChat(texto="do gestor"), u)["id"]
        self.assertEqual(m.apagar_mensagens(m.ApagarMensagens(ids=[a1, a2, g1]), outra)["apagadas"], [])
        self.assertEqual(m.apagar_mensagens(m.ApagarMensagens(ids=[a1, g1]), ana)["apagadas"], [a1])
        self.assertEqual(sorted(m.apagar_mensagens(m.ApagarMensagens(ids=[a2, g1]), u)["apagadas"]), [a2, g1])
        self.assertTrue(all(x["apagada"] for x in m.mensagens_do_chat(u)["mensagens"]))
        # licitação que já aconteceu sai da lista do chat (fica só na Carteira) e não conta como não lida
        lic = "08348971000139-1-000010/2026"
        with self.b.escrita() as con:
            con.execute("UPDATE licitacoes SET data_sessao='2020-01-01 10:00:00' WHERE id=?", (lic,))
        self.assertEqual([c["canal"] for c in m.canais_do_chat(u)["canais"]], ["geral"])
        self.assertTrue(m.mensagens_do_chat(u, canal=lic)["aconteceu"])
        with self.b.escrita() as con:
            con.execute("UPDATE licitacoes SET data_sessao='2099-01-01 10:00:00' WHERE id=?", (lic,))
        self.assertEqual([c["canal"] for c in m.canais_do_chat(u)["canais"]], ["geral", lic])
        # ocultar: só some da lista de quem ocultou; volta com mensagem nova; quem não é gestor não apaga
        with self.assertRaises(m.HTTPException):
            m.apagar_canais(m.ApagarCanais(canais=[lic]), ana)
        self.assertEqual(m.ocultar_canais(m.ApagarCanais(canais=[lic, "geral"]), ana)["ocultos"], [lic, "geral"])
        self.assertEqual([c["canal"] for c in m.canais_do_chat(ana)["canais"]], [])
        r = m.canais_do_chat(ana)
        self.assertEqual(r["n_ocultos"], 2)
        self.assertEqual(sorted(c["canal"] for c in m.canais_do_chat(ana, ocultos=True)["canais"]), sorted(["geral", lic]))
        m.mostrar_canais(m.ApagarCanais(canais=["geral"]), ana)
        self.assertEqual([c["canal"] for c in m.canais_do_chat(ana)["canais"]], ["geral"])
        self.assertEqual([c["canal"] for c in m.canais_do_chat(u)["canais"]], ["geral", lic])
        m.enviar_mensagem(m.MensagemChat(canal=lic, texto="Novidade"), u)
        self.assertEqual([c["canal"] for c in m.canais_do_chat(ana)["canais"]], ["geral", lic])
        # gestor apaga a conversa para todos
        self.assertEqual(m.apagar_canais(m.ApagarCanais(canais=[lic]), u)["apagados"], [lic])
        self.assertEqual([c["canal"] for c in m.canais_do_chat(ana)["canais"]], ["geral"])
        self.assertEqual(m.mensagens_do_chat(u, canal=lic)["mensagens"], [])


class TesteConferenciaEdital(unittest.TestCase):
    """Acervo e consórcio: nada aparece como certo sem o trecho do edital que prova."""

    def test_trecho_e_quantidade(self):
        from radar import ia
        edital = ("10.3.1. Comprovação de aptidão para execução de serviço de manutenção predial preventiva e corretiva em\n"
                  "área mínima de 2.000 m² (dois mil metros quadrados), por meio de atestado. 4.2. É vedada a participação de "
                  "empresas reunidas em consórcio.")
        alvo = ia._norm(edital)
        self.assertTrue(ia.confere_trecho("execução de serviço de manutenção predial preventiva e corretiva em área mínima de 2.000 m²", alvo))
        self.assertFalse(ia.confere_trecho("execução de serviço de manutenção predial em área mínima de 5.000 m² de edificações públicas", alvo))
        self.assertTrue(ia.confere_quantidade("2.000 m²", "área mínima de 2.000 m² (dois mil metros quadrados)"))
        self.assertFalse(ia.confere_quantidade("3.000 m²", "área mínima de 2.000 m² (dois mil metros quadrados)"))

    def test_verificar_descarta_o_que_nao_bate(self):
        from radar import ia
        mat = ia.Material("aviso")
        mat.partes.append(("edital.pdf", ("10.3.1. Atestado de capacidade técnica de manutenção predial preventiva e corretiva em área "
                                          "mínima de 2.000 m². 4.2. É vedada a participação de empresas reunidas em consórcio. ") + "y " * 2000))
        resposta = {"consorcio": {"situacao": "vedado", "item": "4.2", "trecho_literal": "É vedada a participação de empresas reunidas em consórcio."},
                    "atestados_empresa": [
                        {"servico": "Manutenção predial", "quantidade_minima": "2.000 m²", "parcela_relevante": True, "item": "10.3.1",
                         "trecho_literal": "Atestado de capacidade técnica de manutenção predial preventiva e corretiva em área mínima de 2.000 m²"},
                        {"servico": "Climatização", "quantidade_minima": "50 TR", "item": "10.3.2",
                         "trecho_literal": "Atestado de manutenção de sistemas de climatização com capacidade mínima de 50 TR"}],
                    "acervo_profissional": []}
        antes = ia._chamar
        ia._chamar = lambda conteudo: json.dumps(resposta)
        try:
            v = ia.verificar(mat)
        finally:
            ia._chamar = antes
        self.assertEqual((v["consorcio"]["situacao"], v["consorcio"]["conferido"]), ("vedado", True))
        self.assertEqual([x["conferido"] for x in v["atestados_empresa"]], [True, False])   # o 2º não está no edital

    def test_ia_e_texto_discordam(self):
        from radar import ia
        mat = ia.Material("aviso")
        mat.partes.append(("edital.pdf", "4.2. É vedada a participação de empresas reunidas em consórcio. " + "y " * 2000))
        antes = ia._chamar
        ia._chamar = lambda c: json.dumps({"consorcio": {"situacao": "permitido", "trecho_literal": "inventado pela IA, não está no edital, empresas em consórcio"}})
        try:
            v = ia.verificar(mat)
        finally:
            ia._chamar = antes
        self.assertEqual(v["consorcio"]["situacao"], "vedado")        # vale o texto; o trecho inventado foi descartado


class TesteProtecao(unittest.TestCase):
    def test_login_trava_depois_de_muitas_senhas_erradas(self):
        from radar import protecao
        protecao.zerar("lconta:ana@x.com"); protecao.zerar("lip:1.2.3.4")
        for _ in range(protecao.LOGIN_FALHAS_CONTA[0]):
            protecao.antes_do_login("1.2.3.4", "ana@x.com")
            protecao.login_falhou("1.2.3.4", "ana@x.com")
        with self.assertRaises(protecao.Excesso):
            protecao.antes_do_login("1.2.3.4", "Ana@X.com")        # mesma conta, mesmo se mudar maiúsculas
        protecao.antes_do_login("5.6.7.8", "beto@x.com")            # outra conta e outro endereço seguem livres

    def test_ip_real_atras_do_caddy(self):
        from radar import protecao
        class R:
            headers = {"x-forwarded-for": "200.1.2.3"}
            client = type("C", (), {"host": "172.18.0.3"})()
        self.assertEqual(protecao.ip_de(R()), "200.1.2.3")
