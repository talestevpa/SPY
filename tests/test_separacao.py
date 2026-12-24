"""Cada conta no seu lugar: nada passa de uma empresa para outra e a equipe vê o que é da própria empresa."""
import importlib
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

from radar import acompanhamento, agenda, auth, avisos, habilitacao, pncp, resumo
from radar.db import Banco
from test_radar import item_pncp

A, B, C = "11222333000181", "11444777000161", "19131243000197"
LIC = "12345678000190-1-000001/2026"
CPF = "52998224725"


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteSeparacao(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado.update(banco=self.b, segredo="s")
        with self.b.escrita() as con:
            # Ana cuida da empresa A; Beto é da equipe; Duda só tem agenda. Caio é da empresa B.
            for i, nome, cnpj, gestor, mods in ((11, "Ana", A, 1, None), (12, "Beto", A, 0, None), (13, "Caio", B, 1, None),
                                                (14, "Duda", A, 0, '["agenda"]')):
                con.execute("INSERT INTO usuarios (id, usuario, email, nome, cpf, senha_hash, cnpj, gestor, modulos, ativo) "
                            "VALUES (?,?,?,?,?,'x',?,?,?,1)", (i, nome.lower() + "@x.com", nome.lower() + "@x.com", nome + " Silva", CPF, cnpj, gestor, mods))
            for c in (A, B):
                con.execute("INSERT INTO assinantes (cnpj, status) VALUES (?, 'cortesia')", (c,))
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 1000, dias=2))])
        self.ana, self.beto, self.caio, self.duda = ({"uid": i, "adm": False} for i in (11, 12, 13, 14))
        self.adm = {"uid": 1, "adm": True}
        self.m.salvar(self.m.NovoSalvo(licitacao_id=LIC), self.ana)
        p = mock.patch.object(self.m, "_preencher_empresa")
        p.start(); self.addCleanup(p.stop)

    def tearDown(self):
        self.dir.cleanup()

    def conta(self, u, nome, cnpj):
        return self.m.atualizar_conta(self.m.Conta(nome=nome, email=None, cpf=CPF, cnpj=cnpj), u)

    def test_ninguem_entra_em_outra_empresa_trocando_o_cnpj(self):
        m = self.m
        for alvo in (B, C, ""):
            with self.assertRaises(m.HTTPException) as e:
                m.atualizar_conta(m.Conta(email="beto@x.com", cnpj=alvo), self.beto)
            self.assertEqual(e.exception.status_code, 403)
        m.atualizar_conta(m.Conta(email="beto@x.com", nome="Beto Souza", cnpj="11.222.333/0001-81"), self.beto)   # o mesmo: pode salvar
        with self.b.escrita() as con:
            con.execute("INSERT INTO usuarios (id, usuario, email, senha_hash, ativo) VALUES (20, 'n@x.com', 'n@x.com', 'x', 1)")
        novo = {"uid": 20, "adm": False}
        with self.assertRaises(m.HTTPException) as e:
            m.atualizar_conta(m.Conta(email="n@x.com", cnpj=A), novo)
        self.assertEqual(e.exception.status_code, 409)
        m.atualizar_conta(m.Conta(email="n@x.com", cnpj=C), novo)       # empresa que ninguém usa: pode
        # nem pelo cadastro do site, usando o CNPJ de quem ainda não tem assinatura
        with self.assertRaises(m.HTTPException):
            m._criar_empresa({"cnpj": C, "email": "z@x.com", "nome": "Zé Zé", "cpf": CPF}, "segredo123", "", "site")

    def test_avisos_vao_para_a_equipe_certa(self):
        with self.b.conexao() as con:
            self.assertEqual(auth.equipe_do_ambiente(con, 11, "licitacoes"), [11, 12])
            self.assertEqual(auth.equipe_do_ambiente(con, 12, "licitacoes"), [])     # não é o dono dos dados
            self.assertEqual(auth.equipe_do_ambiente(con, 13, "licitacoes"), [13])
        self.assertEqual([s["id"] for s in acompanhamento._seguidores(self.b, LIC)], [11, 12])
        hoje = date(2026, 12, 24)
        with self.b.escrita() as con:
            con.execute("INSERT INTO documentos (usuario_id, nome, validade, avisar_dias) VALUES (11, 'CND', ?, 15)",
                        ((hoje + timedelta(days=3)).isoformat(),))
        quem = []
        with mock.patch("radar.agenda.avisos.avisar", side_effect=lambda b, uid, *a, **k: quem.append(uid)):
            agenda.processar_documentos(self.b, hoje)
        self.assertEqual(quem, [11, 12])
        with self.b.escrita() as con:                                               # empresa sem o módulo: ninguém recebe
            con.execute("UPDATE assinantes SET modulos='[\"agenda\"]' WHERE cnpj=?", (A,))
        self.assertEqual(acompanhamento._seguidores(self.b, LIC), [])

    def test_resumo_da_equipe(self):
        self.assertIn("Merenda", resumo.montar(self.b, 11)["texto"])
        self.assertIn("Merenda", resumo.montar(self.b, 12)["texto"])
        self.assertIsNone(resumo.montar(self.b, 13))
        self.assertIsNone(resumo.montar(self.b, 14))

    def test_lembrete_usa_contatos_da_empresa(self):
        with self.b.escrita() as con:
            ca = con.execute("INSERT INTO contatos (usuario_id, nome, whatsapp) VALUES (11, 'Zeca', '5585999990001')").lastrowid
            cb = con.execute("INSERT INTO contatos (usuario_id, nome, whatsapp) VALUES (13, 'Outro', '5585999990002')").lastrowid
        r = avisos.avisar(self.b, 12, "t", "x", [ca, cb], avisar_eu=False)
        self.assertEqual([x["nome"] for x in r["whatsapp"]], ["Zeca"])

    def test_uma_lista_de_cnpjs_por_empresa(self):
        habilitacao.verificar_todos(self.b, consultar=lambda c: {"situacao": "ATIVA"}, pausa=0)
        with self.b.conexao() as con:
            self.assertEqual([tuple(r) for r in con.execute("SELECT usuario_id, cnpj FROM cnpjs ORDER BY usuario_id")], [(11, A), (13, B)])

    def test_mudar_pessoa_de_empresa_nao_leva_os_dados(self):
        m = self.m
        m.editar_usuario(11, m.DadosPessoa(nome="Ana Silva", email="ana@x.com", cpf=CPF, cnpj=B), self.adm)
        self.assertEqual([x["id"] for x in m._salvos(m._amb(self.beto))], [LIC])
        self.assertEqual(m._amb(self.beto), 12)
        self.assertEqual(m._amb(self.ana), 13)
        self.assertEqual(m._salvos(m._amb(self.ana)), [])
        with self.b.conexao() as con:
            self.assertEqual([r[0] for r in con.execute("SELECT id FROM usuarios WHERE gestor=1 AND id>1 ORDER BY id")], [12, 13])

    def test_master_dentro_da_empresa(self):
        m = self.m
        agenda.criar_evento(self.b, 1, "Do master", agenda._fmt(agenda.agora_br() + timedelta(days=1)))
        req = type("R", (), {"url": type("U", (), {"path": "/x"})(), "client": None, "headers": {"x-spy-empresa": A}})()
        cred = type("C", (), {"credentials": auth.criar_token(1, True, "s", 1)})()
        u = m.usuario_atual(req, cred)
        self.assertEqual({x["id"] for x in m.minha_equipe(u)["usuarios"]}, {11, 12, 14})
        self.assertEqual(m.painel(u)["agenda"], [])

    def test_master_nao_fica_preso_em_empresa_sem_usuarios(self):
        m = self.m
        cred = type("C", (), {"credentials": auth.criar_token(1, True, "s", 1)})()
        req = lambda p: type("R", (), {"url": type("U", (), {"path": p})(), "client": None, "headers": {"x-spy-empresa": C}})()
        u = m.usuario_atual(req("/auth/eu"), cred)
        self.assertNotIn("ver_cnpj", u)
        self.assertNotIn("vendo_empresa", m.eu(u))
        with self.assertRaises(m.HTTPException):
            m.usuario_atual(req("/salvos"), cred)


if __name__ == "__main__":
    unittest.main()
