"""Cadastro com CPF/CNPJ, certidões automáticas e módulo de contratos."""
import base64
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

from radar import auth, cadastro, certidoes, config, contratos
from radar.db import Banco

CNPJ = "11222333000181"   # CNPJ de exemplo com dígitos válidos
CPF = "52998224725"


class TesteCadastro(unittest.TestCase):
    def test_validacao(self):
        self.assertTrue(cadastro.cnpj_valido("11.222.333/0001-81"))
        self.assertFalse(cadastro.cnpj_valido("11.222.333/0001-82"))
        self.assertFalse(cadastro.cnpj_valido("00000000000000"))
        self.assertTrue(cadastro.cpf_valido("529.982.247-25"))
        self.assertFalse(cadastro.cpf_valido("529.982.247-24"))
        self.assertEqual(cadastro.fmt_cnpj(CNPJ), "11.222.333/0001-81")
        self.assertEqual(cadastro.email(" Ana@Empresa.COM "), "ana@empresa.com")
        with self.assertRaises(cadastro.Invalido):
            cadastro.email("ana@")

    def test_brasilapi(self):
        d = cadastro.converter_cnpj({"razao_social": "EXEMPLO LTDA", "cnpj": CNPJ, "descricao_tipo_de_logradouro": "RUA",
                                     "logradouro": "DAS FLORES", "numero": "10", "bairro": "CENTRO", "municipio": "SOBRAL",
                                     "uf": "ce", "cep": "62010000", "ddd_telefone_1": "8836110000", "porte": "MICRO EMPRESA"})
        self.assertEqual((d["endereco"], d["cidade"], d["uf"], d["cep"], d["telefone"], d["porte"]),
                         ("RUA DAS FLORES, 10, CENTRO", "Sobral", "CE", "62010-000", "(88) 3611-0000", "ME"))


class TesteCalculos(unittest.TestCase):
    def test_numeros_e_datas(self):
        self.assertEqual(contratos.numero_br("R$ 1.234,56"), 1234.56)
        self.assertEqual(contratos.numero_br("1234.5"), 1234.5)
        self.assertEqual(contratos.numero_br("1.000.000"), 1000000)
        self.assertEqual(contratos.data_iso("05/03/2027"), "2027-03-05")
        with self.assertRaises(contratos.Erro):
            contratos.data_iso("31/02/2027")

    def test_resumo(self):
        hoje = date(2026, 12, 13)
        c = {"valor_inicial": 100000, "vigencia_fim": "2027-01-10", "status": "ativo", "avisar_dias": 60}
        ad = [{"valor": 25000, "nova_vigencia_fim": "2027-06-30"}]
        fin = [{"tipo": "empenho", "valor": 50000}, {"tipo": "nota_fiscal", "valor": 30000, "vencimento": "2026-12-01", "situacao": "pendente"},
               {"tipo": "nota_fiscal", "valor": 10000, "situacao": "paga"}, {"tipo": "pagamento", "valor": 10000}]
        reg = [{"tipo": "notificacao", "situacao": "pendente", "prazo_resposta": "2026-12-15"}, {"tipo": "email"}]
        it = [{"quantidade": 10, "valor_unitario": 100, "qtd_executada": 4}]
        r = contratos.resumo(c, it, ad, fin, reg, hoje)
        self.assertEqual((r["vigencia_atual"], r["situacao"], r["valor_atual"]), ("2027-06-30", "vigente", 125000))
        self.assertEqual((r["faturado"], r["recebido"], r["a_receber"], r["saldo"]), (40000, 10000, 30000, 85000))
        self.assertEqual((r["nfs_vencidas"], r["notificacoes_pendentes"], r["proximo_prazo"]), (1, 1, "2026-12-15"))
        self.assertEqual((r["planilha_total"], r["planilha_executado"]), (1000, 400))
        self.assertEqual(contratos.resumo(c, [], [], [], [], hoje)["situacao"], "a_expirar")
        self.assertEqual(contratos.resumo(c, [], [], [], [], hoje, 10)["situacao"], "vigente")
        self.assertEqual(contratos.resumo({**c, "vigencia_fim": "2026-12-01"}, [], [], [], [], hoje)["situacao"], "vencido")
        self.assertEqual(contratos.resumo({**c, "status": "encerrado"}, [], [], [], [], hoje)["situacao"], "encerrado")

    def test_planilha_colada(self):
        t = "Item\tDescrição\tUnid\tQtd\tValor unit\n1\tCimento CP II 50kg\tsc\t1.000\t32,90\n2\tAreia média\tm³\t50\t120\n\nBrita;m3;20;95,5"
        it = contratos.ler_planilha(t)
        self.assertEqual(len(it), 3)
        self.assertEqual((it[0]["numero"], it[0]["descricao"], it[0]["unidade"], it[0]["quantidade"], it[0]["valor_unitario"]),
                         ("1", "Cimento CP II 50kg", "sc", 1000, 32.9))
        self.assertEqual((it[2]["descricao"], it[2]["quantidade"], it[2]["valor_unitario"]), ("Brita", 20, 95.5))

    def test_certidao_resposta(self):
        r = certidoes.ler_resultado("federal", {"validade": "Válida até 10/06/2027", "conseguiu_emitir_certidao_negativa": True,
                                                "certidao_codigo": "ABCD.1234"}, date(2026, 12, 13))
        self.assertEqual((r["validade"], r["negativa"], r["codigo"]), ("2027-06-10", True, "ABCD.1234"))
        r = certidoes.ler_resultado("fgts", {"validade_inicio_data": "01/12/2026", "validade_fim_data": "30/12/2026",
                                             "situacao": "REGULAR"}, date(2026, 12, 13))
        self.assertEqual((r["validade"], r["negativa"]), ("2026-12-30", True))
        r = certidoes.ler_resultado("trabalhista", {"situacao": "Consta débito"}, date(2026, 12, 13))
        self.assertEqual((r["validade"], r["negativa"]), ("2027-06-11", False))


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteRotasContratos(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.m.estado["segredo"] = "s"
        config.ARQUIVOS = os.path.join(self.dir.name, "arq")
        self.adm = {"uid": 1, "adm": True}
        self.p = mock.patch.object(self.m, "_preencher_empresa")
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.dir.cleanup()

    def novo(self, email, cnpj=CNPJ, cpf=CPF):
        m = self.m
        return m.criar_usuario(m.NovoUsuario(nome="Maria Souza", email=email, cpf=cpf, cnpj=cnpj, senha="segredo123"), self.adm)

    def test_usuario_por_email(self):
        m = self.m
        r = self.novo("Maria@Empresa.com")
        self.assertEqual(r["usuario"], "maria@empresa.com")
        self.assertTrue(auth.autenticar(self.b, "MARIA@empresa.com ", "segredo123"))
        self.assertTrue(auth.autenticar(self.b, "admin", "senha12345"))  # o admin antigo continua entrando
        with self.assertRaises(m.HTTPException):
            self.novo("maria@empresa.com")  # e-mail repetido
        with self.assertRaises(m.HTTPException):
            self.novo("outra@empresa.com", cnpj="11222333000182")
        with self.assertRaises(m.HTTPException):
            self.novo("outra@empresa.com", cpf="11111111111")
        lista = m.listar_usuarios(self.adm)
        self.assertEqual(lista[1]["cnpj_fmt"], "11.222.333/0001-81")
        self.assertFalse(lista[0]["cadastro_completo"])
        # o admin completa o cadastro e passa a entrar pelo e-mail
        m.atualizar_conta(m.Conta(nome="Tales", email="tales@spy.com", cpf=CPF, cnpj=CNPJ), self.adm)
        self.assertTrue(auth.autenticar(self.b, "tales@spy.com", "senha12345"))
        self.assertTrue(m.eu(self.adm)["cadastro_completo"])
        m.editar_usuario(r["id"], m.DadosPessoa(nome="Maria S.", email="maria2@empresa.com", cpf=CPF, cnpj=CNPJ), self.adm)
        self.assertTrue(auth.autenticar(self.b, "maria2@empresa.com", "segredo123"))

    def test_importar_e_apagar_em_lote(self):
        m = self.m
        m.atualizar_conta(m.Conta(nome="Tales", email="tales@spy.com", cpf=CPF, cnpj=CNPJ), self.adm)
        ids = ["08348971000139-2-000093/2024", "08348971000139-2-000094/2024"]
        with mock.patch.object(m.passadas, "_buscar", side_effect=RuntimeError("off")):
            for i in ids:
                self.assertFalse(m.importar_contrato_pncp({"id": i, "objeto": "Coleta", "valor": 10}, self.adm)["ja_existia"])
            self.assertTrue(m.importar_contrato_pncp({"id": ids[0]}, self.adm)["ja_existia"])
        self.assertEqual(m.listar_contratos(self.adm)["contagem"]["todos"], 2)
        self.assertEqual(m.apagar_contratos_pncp({"ids": [ids[0], "nao-existe"]}, self.adm)["apagados"], 1)
        self.assertEqual(m.apagar_contratos_pncp({"ids": []}, self.adm)["apagados"], 0)
        self.assertEqual(m.listar_contratos(self.adm)["contagem"]["todos"], 1)

    def test_contratos_completo(self):
        m = self.m
        m.atualizar_conta(m.Conta(nome="Tales", email="tales@spy.com", cpf=CPF, cnpj=CNPJ), self.adm)
        hoje = m._hoje()
        cid = m.criar_contrato({"numero": "12/2026", "orgao": "Prefeitura de Sobral", "objeto": "Reforma de escolas",
                                "valor_inicial": "1.200.000,00", "vigencia_inicio": hoje.isoformat(),
                                "vigencia_fim": (hoje + timedelta(days=40)).strftime("%d/%m/%Y")}, self.adm)["id"]
        m.criar_contrato({"objeto": "Antigo", "vigencia_fim": (hoje - timedelta(days=5)).isoformat()}, self.adm)
        m.criar_contrato({"objeto": "Longo", "vigencia_fim": (hoje + timedelta(days=400)).isoformat()}, self.adm)
        l = m.listar_contratos(self.adm)
        self.assertEqual((l["contagem"]["a_expirar"], l["contagem"]["vencido"], l["contagem"]["vigente"], l["contagem"]["todos"]), (1, 1, 1, 3))
        self.assertEqual(len(m.listar_contratos(self.adm, situacao="a_expirar")["itens"]), 1)
        self.assertEqual(m.listar_contratos(self.adm, dias=30)["contagem"]["a_expirar"], 0)
        self.assertEqual(len(m.listar_contratos(self.adm, q="escola")["itens"]), 1)
        # outro usuário da mesma empresa vê; de outra empresa não vê
        mesma = self.novo("ana@empresa.com")["id"]
        outra = self.novo("joao@outra.com", cnpj="11444777000161")["id"]
        self.assertEqual(m.listar_contratos({"uid": mesma})["contagem"]["todos"], 3)
        self.assertEqual(m.listar_contratos({"uid": outra})["contagem"]["todos"], 0)
        with self.assertRaises(m.HTTPException):
            m.ver_contrato(cid, {"uid": outra})
        # partes do contrato
        pdf = {"nome": "aditivo.pdf", "conteudo": base64.b64encode(b"%PDF-1.4 teste").decode()}
        m.criar_parte(cid, "aditivos", {"numero": "1º", "tipo": "prazo_valor", "valor": "300.000,00",
                                        "nova_vigencia_fim": (hoje + timedelta(days=365)).isoformat(), "arquivo": pdf}, self.adm)
        m.colar_planilha(cid, m.Colagem(texto="Cimento\tsc\t100\t30\nAreia\tm3\t10\t100"), self.adm)
        fid = m.criar_parte(cid, "financeiro", {"tipo": "nota_fiscal", "numero": "55", "valor": "500000",
                                                "vencimento": (hoje - timedelta(days=2)).isoformat()}, self.adm)["id"]
        m.criar_parte(cid, "financeiro", {"tipo": "pagamento", "valor": 200000}, self.adm)
        rid = m.criar_parte(cid, "registros", {"tipo": "notificacao", "titulo": "Notificação de atraso",
                                               "prazo_resposta": (hoje + timedelta(days=1)).isoformat()}, self.adm)["id"]
        m.criar_parte(cid, "registros", {"tipo": "email", "titulo": "Pedido de reequilíbrio", "de_para": "fiscal@sobral.ce.gov.br"}, self.adm)
        with self.assertRaises(m.HTTPException):
            m.criar_parte(cid, "registros", {"tipo": "xyz", "titulo": "a"}, self.adm)
        with self.assertRaises(m.HTTPException):
            m.criar_parte(cid, "foo", {}, self.adm)
        d = m.ver_contrato(cid, self.adm)
        r = d["resumo"]
        self.assertEqual((r["situacao"], r["valor_atual"], r["n_aditivos"]), ("vigente", 1500000, 1))
        self.assertEqual((r["faturado"], r["recebido"], r["a_receber"], r["saldo"]), (500000, 200000, 300000, 1000000))
        self.assertEqual((r["planilha_total"], r["nfs_vencidas"], r["notificacoes_pendentes"]), (4000, 1, 1))
        self.assertTrue(d["aditivos"][0]["tem_arquivo"])
        resp = m.baixar_parte(cid, "aditivos", d["aditivos"][0]["id"], self.adm)
        self.assertTrue(os.path.exists(resp.path))
        m.editar_parte(cid, "financeiro", fid, {"situacao": "paga"}, self.adm)
        m.editar_parte(cid, "registros", rid, {"situacao": "respondida"}, self.adm)
        m.editar_contrato(cid, {"gestor_email": "gestor@sobral.ce.gov.br", "status": "suspenso"}, self.adm)
        r = m.ver_contrato(cid, self.adm)["resumo"]
        self.assertEqual((r["nfs_vencidas"], r["notificacoes_pendentes"]), (0, 0))
        csv = m.exportar_contratos(self.adm).body
        self.assertIn("Reforma de escolas", csv.decode() if isinstance(csv, bytes) else csv)
        m.remover_contrato(cid, self.adm)
        self.assertFalse(os.path.exists(resp.path))
        self.assertEqual(m.listar_contratos(self.adm)["contagem"]["todos"], 2)

    def test_avisos_contrato(self):
        m = self.m
        hoje = date(2026, 12, 13)
        cid = m.criar_contrato({"numero": "7/2026", "objeto": "Limpeza", "vigencia_fim": "2027-01-10"}, self.adm)["id"]
        m.criar_parte(cid, "registros", {"tipo": "notificacao", "titulo": "Advertência", "prazo_resposta": "2026-12-14"}, self.adm)
        with mock.patch("radar.avisos.avisar") as av:
            self.assertEqual(contratos.processar_avisos(self.b, hoje), 2)
            self.assertEqual(contratos.processar_avisos(self.b, hoje), 0)       # não repete
            self.assertEqual(contratos.processar_avisos(self.b, hoje + timedelta(days=1)), 1)   # notificação vence hoje
            self.assertEqual(contratos.processar_avisos(self.b, date(2026, 12, 27)), 1)  # entrou na faixa de 15 dias
        self.assertIn("Contrato 7/2026", av.call_args_list[0].args[2])

    def test_importar_comprasgov(self):
        def buscar(url):
            if "1_consultarContratos" in url and "dataVigenciaInicialMin=2026" in url:
                return {"resultado": [{"numeroContrato": "00045/2026", "nomeUnidadeGestora": "UFC", "objeto": "Vigilância",
                                       "valorGlobal": 480000.0, "dataVigenciaInicial": "2026-03-01", "dataVigenciaFinal": "2027-02-28",
                                       "numeroControlePncpContrato": "x-1", "codigoUnidadeGestora": 153045},
                                      {"objeto": "Excluído", "contratoExcluido": True}], "totalPaginas": 1}
            if "2_consultarContratosItem" in url and "dataVigenciaInicialMin=2026" in url:
                return {"resultado": [{"numeroControlePncpContrato": "x-1", "numeroItem": 1, "descricaoIitem": "Posto 12x36",
                                       "quantidadeItem": 4, "valorUnitarioItem": 10000}]}
            return {"resultado": []}
        r = contratos.importar_comprasgov(self.b, CNPJ, CNPJ, 1, buscar=buscar)
        self.assertEqual((r["novos"], r["itens"]), (1, 1))
        r = contratos.importar_comprasgov(self.b, CNPJ, CNPJ, 1, buscar=buscar)
        self.assertEqual((r["novos"], r["itens"]), (0, 0))
        l = contratos.listar(self.b, CNPJ, date(2026, 12, 13))
        self.assertEqual((l["itens"][0]["orgao"], l["itens"][0]["valor_atual"], l["itens"][0]["n_itens"]), ("UFC", 480000, 1))

    def test_certidoes_auto(self):
        m = self.m
        m.atualizar_conta(m.Conta(nome="Tales", email="tales@spy.com", cpf=CPF, cnpj=CNPJ), self.adm)
        with self.assertRaises(m.HTTPException):
            m.emitir_certidao("federal", self.adm)  # sem token
        config.CERTIDOES_TOKEN = "tk"
        try:
            resp = {"code": 200, "data": [{"validade": "10/06/2027", "conseguiu_emitir_certidao_negativa": True}],
                    "site_receipts": ["https://x/rec.pdf"]}
            with mock.patch("radar.certidoes._post", return_value=resp) as post, \
                    mock.patch("radar.certidoes._baixar", return_value=(b"%PDF-1.4", ".pdf")):
                r = m.emitir_certidao("todas", self.adm)
                self.assertEqual(len(r["emitidas"]), 3)
                self.assertEqual(post.call_args_list[0].args[1]["cnpj"], CNPJ)
                m.emitir_certidao("federal", self.adm)   # renova o mesmo documento
                docs = m.listar_documentos(self.adm)
                self.assertEqual(len(docs), 3)
                self.assertTrue(all(d["tem_arquivo"] for d in docs))
                s = m.certidoes_automaticas(self.adm)
                self.assertEqual(s["itens"][0]["documento"]["validade"], "2027-06-10")
                # renovação diária: nada vence nos próximos dias, não emite de novo
                n = post.call_count
                self.assertEqual(certidoes.renovar(self.b, date(2026, 12, 13))["emitidas"], 0)
                self.assertEqual(post.call_count, n)
                self.assertEqual(certidoes.renovar(self.b, date(2027, 6, 8))["emitidas"], 3)
        finally:
            config.CERTIDOES_TOKEN = ""

    def test_modulos_e_bloqueio(self):
        m = self.m
        uid = m.criar_usuario(m.NovoUsuario(nome="Ana Lima", email="ana@empresa.com", cpf=CPF, cnpj=CNPJ, senha="segredo123",
                                            modulos=["contratos", "agenda"]), self.adm)["id"]
        u = {"uid": uid}
        eu = m.eu(u)
        self.assertEqual((eu["modulos"], eu["trocar_senha"]), (["contratos", "agenda"], True))
        m.listar_contratos(u)                       # liberado
        with self.assertRaises(m.HTTPException) as e:
            m.listar_documentos(u)                  # não liberado
        self.assertEqual(e.exception.status_code, 403)
        with self.assertRaises(m.HTTPException):
            m.pesquisar(u)
        # login informa que precisa trocar a senha; trocar limpa o aviso
        r = m.login(m.Login(usuario="ana@empresa.com", senha="segredo123"))
        self.assertTrue(r["trocar_senha"])
        m.trocar_senha(m.TrocaSenha(senha_atual="segredo123", nova_senha="novaSenha99"), u)
        self.assertFalse(m.eu(u)["trocar_senha"])
        # todos os módulos marcados = None no banco (módulos futuros já entram liberados)
        m.editar_usuario(uid, m.DadosPessoa(nome="Ana Lima", email="ana@empresa.com", cpf=CPF, cnpj=CNPJ,
                                            modulos=[k for k, _, _ in auth.MODULOS]), self.adm)
        self.assertTrue(m.eu(u)["todos_modulos"])
        # bloqueio
        m.bloquear_usuario(uid, m.Situacao(ativo=False), self.adm)
        with self.assertRaises(m.HTTPException) as e:
            m.login(m.Login(usuario="ana@empresa.com", senha="novaSenha99"))
        self.assertEqual(e.exception.status_code, 403)
        self.m.estado["segredo"] = "s"
        tok = auth.criar_token(uid, False, "s", 1)
        cred = type("C", (), {"credentials": tok})()
        with self.assertRaises(m.HTTPException):
            m.usuario_atual(None, cred)                   # token antigo deixa de valer
        with self.assertRaises(m.HTTPException):
            m.bloquear_usuario(1, m.Situacao(ativo=False), self.adm)
        m.bloquear_usuario(uid, m.Situacao(ativo=True), self.adm)
        self.assertEqual(m.usuario_atual(None, cred)["uid"], uid)
        # quem não tem o módulo não recebe aviso de contrato
        m.editar_usuario(uid, m.DadosPessoa(nome="Ana Lima", email="ana@empresa.com", cpf=CPF, cnpj=CNPJ, modulos=["agenda"]), self.adm)
        with self.b.conexao() as con:
            self.assertNotIn(uid, contratos._usuarios_da_empresa(con, CNPJ))

    def test_publicacoes(self):
        m = self.m
        resp = {"total_gazettes": 41, "gazettes": [{"territory_name": "Sobral", "state_code": "CE", "date": "2026-12-10",
                                                    "url": "https://x/d.pdf", "edition": "1234", "is_extra_edition": False,
                                                    "excerpts": ["AVISO DE  LICITAÇÃO \u27e6merenda\u27e7 escolar"]}]}
        with mock.patch("radar.pncp._get_json", return_value=resp) as g:
            r = m.pesquisar_publicacoes(self.adm, q="merenda", dias=90, ordem="recentes")
        self.assertEqual((r["total"], r["paginas"], r["itens"][0]["cidade"]), (41, 3, "Sobral"))
        self.assertEqual(r["itens"][0]["trechos"][0], "AVISO DE LICITAÇÃO \u27e6merenda\u27e7 escolar")
        self.assertIn("sort_by=descending_date", g.call_args.args[0])
        with self.assertRaises(m.HTTPException):
            m.pesquisar_publicacoes(self.adm, q="ab")

    def test_painel(self):
        m = self.m
        hoje = m._hoje()
        m.criar_contrato({"objeto": "Limpeza", "vigencia_fim": (hoje + timedelta(days=10)).isoformat()}, self.adm)
        m.criar_documento(m.Documento(nome="CND", validade=(hoje + timedelta(days=3)).isoformat()), self.adm)
        p = m.painel(self.adm)
        self.assertEqual(p["contratos"]["contagem"]["a_expirar"], 1)
        self.assertEqual(len(p["contratos"]["atencao"]), 1)
        self.assertEqual((p["certidoes"]["a_vencer"], len(p["certidoes"]["atencao"])), (1, 1))
        self.assertIn("funil", p["licitacoes"])
        uid = m.criar_usuario(m.NovoUsuario(nome="Bia Reis", email="bia@empresa.com", cpf=CPF, cnpj=CNPJ, senha="segredo123",
                                            modulos=["agenda"]), self.adm)["id"]
        p2 = m.painel({"uid": uid})
        self.assertNotIn("contratos", p2)
        self.assertNotIn("licitacoes", p2)
        self.assertIn("agenda", p2)

    def test_chaves_pelo_site(self):
        m = self.m
        with self.assertRaises(m.HTTPException):
            m.salvar_chave(m.Chave(nome="ANTHROPIC_API_KEY", valor="errada"), self.adm)
        m.salvar_chave(m.Chave(nome="ANTHROPIC_API_KEY", valor="sk-ant-api03-abcdefghijkl"), self.adm)
        self.assertEqual(m.ver_chaves(self.adm)["ANTHROPIC_API_KEY"], "sk-ant…ijkl")
        config.ANTHROPIC_API_KEY = ""
        m.carregar_chaves(self.b)
        self.assertEqual(config.ANTHROPIC_API_KEY, "sk-ant-api03-abcdefghijkl")
        m.salvar_chave(m.Chave(nome="ANTHROPIC_API_KEY", valor=""), self.adm)
        self.assertEqual(config.ANTHROPIC_API_KEY, "")


if __name__ == "__main__":
    unittest.main()
