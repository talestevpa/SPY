"""Vigia da coleta, cópia completa (com restauração de verdade), vendas por período, privacidade e separação entre empresas."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import assinaturas, auth, config, copia, pncp, vendas, vigia
from radar.db import Banco
from test_radar import item_pncp

A, B = "11222333000181", "11444777000161"
CPF = "52998224725"
LIC = "12345678000190-1-000001/2026"
HOJE = date(2026, 12, 25)   # sexta-feira
PDF = {"nome": "a.pdf", "conteudo": "JVBERi0="}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        for k, v in (("ARQUIVOS", os.path.join(self.dir.name, "arq")), ("COLETA_AUTOMATICA", True), ("FONTES", ["comprasgov"])):
            p = mock.patch.object(config, k, v); p.start(); self.addCleanup(p.stop)

    def sql(self, q, *a):
        with self.b.escrita() as con:
            return [tuple(r) for r in con.execute(q, a).fetchall()]


class TesteVigia(Base):
    def leitura(self, fonte, inicio, fim, novas=0, erro=None):
        self.sql("INSERT INTO coletas (fonte, inicio, fim, novas, erro) VALUES (?,?,?,?,?)", fonte, inicio, fim, novas, erro)

    def test_avisa_uma_vez_e_avisa_a_volta(self):
        t = datetime(2026, 12, 25, 12)
        self.leitura("pncp", "2026-12-25 11:00:00", "2026-12-25 11:10:00")
        self.assertEqual(vigia.rodar(self.b, t), [])
        # tentativas que só falham não contam como atualização
        self.leitura("pncp", "2026-12-25 16:00:00", "2026-12-25 16:01:00", 0, "fora do ar")
        self.assertEqual(vigia.situacao(self.b, t)[0]["ultima_ok"], "2026-12-25 11:10:00")
        self.assertEqual(vigia.rodar(self.b, t + timedelta(hours=6)), ["parou:pncp"])
        self.assertEqual(vigia.rodar(self.b, t + timedelta(hours=7)), [])
        self.assertEqual(vigia.rodar(self.b, t + timedelta(hours=31)), ["parou:pncp"])
        self.leitura("pncp", "2026-12-26 20:00:00", "2026-12-26 20:05:00", 5, "1 página falhou")
        self.assertEqual(vigia.rodar(self.b, datetime(2026, 12, 26, 20, 6)), ["voltou:pncp"])
        self.assertEqual(len(self.sql("SELECT 1 FROM notificacoes WHERE usuario_id=1")), 3)

    def test_leitura_longa_andando_nao_e_parada(self):
        self.leitura("pncp", "2026-12-25 01:00:00", "2026-12-25 01:10:00")
        self.leitura("pncp", "2026-12-25 05:00:00", None, 900)
        self.assertFalse(vigia.situacao(self.b, datetime(2026, 12, 25, 10))[0]["parada"])
        self.assertTrue(vigia.situacao(self.b, datetime(2026, 12, 25, 18))[0]["parada"])


class TesteCopia(Base):
    def setUp(self):
        super().setUp()
        self.sql("INSERT INTO usuarios (id, usuario, nome, senha_hash, cnpj) VALUES (11,'ana@x.com','Ana','x',?)", A)
        self.sql("INSERT INTO assinantes (cnpj, status) VALUES (?, 'ativa')", A)
        pncp.salvar(self.b, [pncp.converter(item_pncp(i, f"Merenda escolar {i}", 1000, dias=2)) for i in (1, 2)])
        self.sql("INSERT INTO salvos (usuario_id, licitacao_id) VALUES (11, ?)", LIC)
        self.sql("INSERT INTO controle VALUES ('cfg:ASAAS_API_KEY','segredo-do-asaas')")
        os.makedirs(os.path.join(config.ARQUIVOS, "certidoes"))
        with open(os.path.join(config.ARQUIVOS, "certidoes", "cnd.pdf"), "wb") as f:
            f.write(b"%PDF certidao")

    def test_copia_e_restaura(self):
        zipf, n = copia.montar(self.b)
        self.assertEqual((n["usuarios"], n["arquivos"]), (2, 1))
        novo = os.path.join(self.dir.name, "novo")
        with mock.patch.object(config, "DB_PATH", os.path.join(novo, "radar.db")), mock.patch.object(config, "ARQUIVOS", os.path.join(novo, "arquivos")):
            copia.restaurar(zipf)
            with self.assertRaises(copia.ErroCopia):
                copia.restaurar(zipf)                      # não passa por cima do banco sem pedir
            b = Banco(config.DB_PATH)
            with b.conexao() as con:
                self.assertEqual([r[0] for r in con.execute("SELECT id FROM licitacoes")], [LIC])   # só a que está na carteira
                self.assertEqual(con.execute("SELECT count(*) FROM licitacoes_fts WHERE licitacoes_fts MATCH 'merenda'").fetchone()[0], 1)
                self.assertFalse(con.execute("SELECT 1 FROM controle WHERE chave LIKE 'cfg:%'").fetchone())
            pncp.salvar(b, [pncp.converter(item_pncp(1, "Merenda mudou", 5, dias=2)), pncp.converter(item_pncp(2, "Pneus", 5, dias=2))])
            with open(os.path.join(novo, "arquivos", "certidoes", "cnd.pdf"), "rb") as f:
                self.assertEqual(f.read(), b"%PDF certidao")
            copia.restaurar(zipf, trocar=True)
            self.assertTrue(any(".antes-" in x for x in os.listdir(novo)))

    def test_assinatura_s3_confere_com_o_exemplo_da_amazon(self):
        cab = copia.assinar("GET", "examplebucket.s3.amazonaws.com", "/test.txt", "us-east-1", "AKIAIOSFODNN7EXAMPLE",
                            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                            datetime(2013, 5, 24), {"range": "bytes=0-9"})
        self.assertTrue(cab["authorization"].endswith("f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))
        self.assertEqual(copia._regiao("s3.us-west-004.backblazeb2.com"), "us-west-004")
        self.assertEqual(copia._regiao("abc.r2.cloudflarestorage.com"), "auto")

    def test_falha_no_envio_avisa_o_dono(self):
        with mock.patch.multiple(config, COPIA_ENDERECO="s3.x.com", COPIA_BALDE="b", COPIA_CHAVE="c", COPIA_SEGREDO="s"):
            with mock.patch.object(copia, "_pedir", return_value=(403, "<Code>AccessDenied</Code>", {})):
                r = copia.rodar(self.b)
            self.assertIn("AccessDenied", r["erro"])
            self.assertIsNone(r["fora_em"])
            self.assertEqual(len(self.sql("SELECT 1 FROM notificacoes WHERE usuario_id=1")), 1)
            chegou = {}
            def s3(met, nome, arq=None):
                if arq:
                    chegou[nome] = os.path.getsize(arq)
                return 200, "", {"content-length": str(chegou.get(nome, 0))}
            with mock.patch.object(copia, "_pedir", side_effect=s3):
                r = copia.rodar(self.b)
            self.assertEqual((r["erro"], bool(r["fora_em"]), len(chegou)), (None, True, 1))


class TesteVendasPeriodo(Base):
    def pago(self, i, cnpj, valor, dia, status="RECEIVED"):
        self.sql("INSERT INTO pagamentos (id, cnpj, valor, vencimento, pago_em, status) VALUES (?,?,?,?,?,?)", i, cnpj, valor, dia, dia, status)

    def test_dia_semana_mes(self):
        self.pago("1", A, 100, "2026-11-10"); self.pago("2", A, 100, "2026-12-21"); self.pago("3", B, 250.5, "2026-12-25")
        self.pago("4", B, 999, "2026-12-25", "PENDING"); self.pago("5", A, 70, "2026-12-18"); self.pago("6", A, 5, "2026-12-19")
        # 01:30 UTC do dia 25 ainda é dia 24 em Brasília
        self.sql("INSERT INTO assinantes (cnpj, criado_em) VALUES (?, '2026-12-25 01:30:00')", B)
        self.sql("INSERT INTO assinantes (cnpj, origem, criado_em) VALUES (?, 'migracao', '2026-12-25 12:00:00')", A)
        for _ in range(2):   # aviso repetido do Asaas conta uma vez
            self.sql("INSERT INTO assinatura_eventos (cnpj, tipo, quando) VALUES (?, 'cancelou', '2026-12-25 12:00:00')", A)
        d = vendas.relatorio(self.b, HOJE, "dia")
        self.assertEqual(len(d["linhas"]), 30)
        self.assertEqual((d["atual"]["recebido"], d["atual"]["pagamentos"], d["atual"]["novos"], d["atual"]["cancelamentos"]), (250.5, 1, 1, 1))
        self.assertEqual((d["atual"]["cadastros"], d["linhas"][-2]["cadastros"], d["total"]["cadastros"]), (0, 1, 1))
        s = vendas.relatorio(self.b, HOJE, "semana")
        self.assertEqual((s["linhas"][-1]["inicio"], s["linhas"][-1]["rotulo"]), ("2026-12-21", "21/12 a 27/12"))
        self.assertEqual((s["atual"]["recebido"], s["atual"]["ticket"]), (350.5, 175.25))
        self.assertEqual((s["anterior"]["recebido"], s["linhas"][-2]["recebido"]), (70, 75))   # sábado (19) fica fora do mesmo trecho
        m = vendas.relatorio(self.b, HOJE, "mes")
        self.assertEqual([x["rotulo"] for x in m["linhas"]][::11], ["jan/26", "dez/26"])
        self.assertEqual((m["linhas"][-2]["recebido"], m["linhas"][-2]["novos"], m["atual"]["recebido"], m["total"]["recebido"]), (100, 1, 425.5, 525.5))
        with self.assertRaises(ValueError):
            vendas.relatorio(self.b, HOJE, "ano")
        self.assertEqual(vendas.relatorio(self.b, date(2027, 3, 31), "mes")["anterior"]["recebido"], 0)


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteRotas(Base):
    def setUp(self):
        super().setUp()
        self.m = m = importlib.import_module("radar.main")
        m.estado.update(banco=self.b, segredo="s")
        for i, n, c in ((11, "ana", A), (13, "caio", B)):
            self.sql("INSERT INTO usuarios (id, usuario, email, nome, senha_hash, cnpj, gestor) VALUES (?,?,?,?,'x',?,1)", i, n + "@x.com", n + "@x.com", n, c)
            self.sql("INSERT INTO assinantes (cnpj, status) VALUES (?, 'cortesia')", c)
        self.ana, self.caio = ({"uid": i, "adm": False, "gestor": True, "cnpj": c, "_mods": list(auth.CHAVES_MODULOS)} for i, c in ((11, A), (13, B)))
        self.adm = {"uid": 1, "adm": True}
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 1000, dias=2))])

    def negado(self, f, *a):
        with self.assertRaises(self.m.HTTPException, msg=getattr(f, "__name__", "")) as e:
            f(*a)
        self.assertIn(e.exception.status_code, (403, 404), f.__name__)

    def test_outra_empresa_nao_ve_nem_mexe_em_nada(self):
        """A Ana (empresa A) cria um de cada; o Caio (empresa B) tenta ver, mudar e apagar pelo número."""
        m, ana, caio = self.m, self.ana, self.caio
        m.salvar(m.NovoSalvo(licitacao_id=LIC), ana)
        arq = m.enviar_arquivo_carteira(LIC, m.ArquivoCarteira(**PDF), ana)["id"]
        con = m.criar_contrato({"objeto": "Merenda", "numero": "1"}, ana)["id"]
        reg = m.criar_parte(con, "registros", {"tipo": "documento", "titulo": "Ata", "arquivo": PDF}, ana)["id"]
        doc = m.criar_documento(m.Documento(nome="CND", validade="2027-01-10"), ana)["id"]
        m.anexar_arquivo(doc, m.Arquivo(**PDF), ana)
        ctt = m.criar_contato(m.NovoContato(nome="Zeca", whatsapp="85999990001"), ana)["id"]
        evt = m.criar_evento(m.NovoEvento(titulo="Reunião", inicio="2027-01-10 10:00"), ana)["id"]
        bus = m.criar_busca(m.NovaBusca(nome="Merenda", filtros={"q": "merenda"}), ana)["id"]
        msg = m.enviar_mensagem(m.MensagemChat(texto="segredo da A"), ana)["id"]
        for f, a in ((m.baixar_arquivo_carteira, (arq,)), (m.mudar_arquivo_carteira, (arq, m.MudarArquivo(nome="x"))), (m.apagar_arquivo_carteira, (arq,)),
                     (m.ver_contrato, (con,)), (m.editar_contrato, (con, {"objeto": "x"})), (m.remover_contrato, (con,)),
                     (m.criar_parte, (con, "registros", {"tipo": "documento", "titulo": "x"})), (m.editar_parte, (con, "registros", reg, {"titulo": "x"})),
                     (m.baixar_parte, (con, "registros", reg)), (m.remover_parte, (con, "registros", reg)),
                     (m.atualizar_documento, (doc, m.Documento(nome="x", validade="2027-01-10"))), (m.baixar_arquivo, (doc,)),
                     (m.anexar_arquivo, (doc, m.Arquivo(**PDF))),
                     (m.atualizar_evento, (evt, m.NovoEvento(titulo="x", inicio="2027-01-10 10:00"))),
                     (m.atualizar_busca, (bus, m.AtualizaBusca(nome="x"))), (m.apagar_mensagem, (msg,)),
                     (m.situacao_membro, (11, m.Situacao(ativo=False))), (m.senha_membro, (11, m.NovaSenha(nova_senha="outrasenha1"))),
                     (m.remover_membro, (11,)), (m.passar_responsavel, (11,))):
            self.negado(f, *a, caio)
        for f, x in ((m.remover_documento, doc), (m.remover_contato, ctt), (m.remover_evento, evt), (m.remover_busca, bus)):
            try:
                f(x, caio)       # pode responder "ok" sem fazer nada; o que vale é o dado continuar lá
            except m.HTTPException:
                pass
        for t, i in (("carteira_arquivos", arq), ("contratos", con), ("contrato_registros", reg), ("documentos", doc), ("contatos", ctt),
                     ("eventos", evt), ("buscas", bus), ("chat_mensagens", msg), ("usuarios", 11)):
            self.assertTrue(self.sql(f"SELECT 1 FROM {t} WHERE id=?", i), t)
        for f in (m.listar_salvos, m.listar_documentos, m.listar_contatos, m.listar_buscas, m.listar_notificacoes, m.listar_contratos,
                  m.mensagens_do_chat, m.arquivos_da_licitacao, m.minha_equipe, m.ver_agenda):
            r = json.dumps(f(LIC, caio) if f is m.arquivos_da_licitacao else f(caio), ensure_ascii=False, default=str)
            for vazou in ("CND", "Zeca", "segredo da A", "a.pdf", "ana@x.com", "Reunião", "Merenda"):
                self.assertNotIn(vazou, r, f.__name__)

    def test_telas_do_dono_so_para_o_dono(self):
        """Toda rota /admin pede o administrador (o parâmetro Admin); nenhuma pode escapar."""
        import inspect
        rotas = [(p, f) for _, p, f in self.m.app.rotas if p.startswith("/admin")]
        self.assertGreater(len(rotas), 30)
        for p, f in rotas:
            self.assertIn("adm", inspect.signature(f).parameters, p)
        self.negado(self.m.somente_admin, self.ana)

    def test_rotas_novas(self):
        m = self.m
        m.vendas_por_periodo(self.adm, "semana")
        self.assertIn("Novos pagantes", m.exportar_vendas(self.adm, "mes").body)
        self.assertEqual(m.saude_das_coletas().status_code, 200)
        self.sql("INSERT INTO coletas (inicio, fim) VALUES ('2020-01-01 10:00:00','2020-01-01 10:10:00')")
        self.assertEqual(m.saude_das_coletas().status_code, 503)
        o = m.opcoes_de_filtro(self.ana)
        self.assertEqual((o["atualizado_em"], o["atualizacao_atrasada"]), ("2020-01-01 10:10:00", True))

    def test_privacidade(self):
        m = self.m
        d = json.loads(m.baixar_meus_dados(self.ana).body)
        self.assertEqual([x["email"] for x in d["cadastro"]], ["ana@x.com"])
        self.assertNotIn("senha_hash", json.dumps(d))
        m.pedir_privacidade(m.PedidoPrivacidade(tipo="exclusao", texto="saí da empresa"), self.ana)
        with self.assertRaises(m.HTTPException):
            m.pedir_privacidade(m.PedidoPrivacidade(tipo="exclusao", texto=""), self.ana)
        p = m.pedidos_de_privacidade(self.adm)
        self.assertEqual((len(p), p[0]["atendido_em"]), (1, None))
        m.pedido_atendido(p[0]["id"], self.adm)
        self.negado(m.pedido_atendido, p[0]["id"], self.adm)

    def test_aceite_dos_termos_fica_registrado(self):
        m = self.m
        req = type("R", (), {"headers": {"x-forwarded-for": "200.1.2.3", "user-agent": "x"}, "client": None})()
        with mock.patch.object(m, "_completar_assinante"):
            m._entrar_na_empresa_nova({"nome": "Zé Zé", "email": "z@x.com", "cpf": CPF, "cnpj": "19131243000197"}, "", {}, req, senha="segredo123")
        self.assertEqual(self.sql("SELECT cnpj, versao, ip FROM aceites"), [("19131243000197", m.VERSAO_TERMOS, "200.1.2.3")])


if __name__ == "__main__":
    unittest.main()
