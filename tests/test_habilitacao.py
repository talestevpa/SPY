"""Documentação da empresa: lista de habilitação, CNPJs conferidos na Receita e pasta ZIP."""
import importlib
import io
import os
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

from radar import auth, config, habilitacao
from radar.db import Banco

CNPJ = "11.222.333/0001-81"
EMP = {"razao_social": "Exemplo Ltda", "cnpj": CNPJ, "endereco": "Rua A, 10", "cidade": "Sobral", "uf": "CE",
       "representante_nome": "Maria Souza", "representante_cpf": "529.982.247-25", "porte": "ME"}


def receita(situacao="ATIVA", endereco="Rua A, 10"):
    return lambda n: {"razao_social": "EXEMPLO LTDA", "cnpj": n, "endereco": endereco, "cidade": "Sobral", "uf": "CE",
                      "situacao": situacao, "porte": "ME"}


class TesteClassificar(unittest.TestCase):
    def test_nomes(self):
        c = habilitacao.classificar
        self.assertEqual(c("CND Federal (Receita/PGFN)"), "federal")
        self.assertEqual(c("Certificado de Regularidade do FGTS (CRF)"), "fgts")
        self.assertEqual(c("Certidão Negativa Estadual"), "estadual")
        self.assertEqual(c("Inscrição estadual"), "inscricao_contribuinte")
        self.assertEqual(c("Certidão de Falência e Recuperação Judicial"), "falencia")
        self.assertEqual(c("Balanço Patrimonial 2025"), "balanco")
        self.assertEqual(c("Atestado de Capacidade Técnica - Prefeitura X"), "atestados")
        self.assertEqual(c("Contrato Social consolidado"), "contrato_social")
        self.assertEqual(c("Cartão CNPJ"), "cartao_cnpj")
        self.assertIsNone(c("Foto da fachada"))


@unittest.skipIf(REAL, "rodando com FastAPI de verdade")
class TesteHabilitacao(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.arq = mock.patch.object(config, "ARQUIVOS", os.path.join(self.dir.name, "arq"))
        self.arq.start()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.u = {"uid": 1, "adm": True}

    def tearDown(self):
        self.arq.stop()
        self.dir.cleanup()

    def doc(self, nome, validade=None, chave=None, arquivo=True):
        m = self.m
        did = m.criar_documento(m.Documento(nome=nome, validade=validade, chave=chave), self.u)["id"]
        if arquivo:
            m.anexar_arquivo(did, m.Arquivo(nome="x.pdf", conteudo="JVBERi0xLjQ="), self.u)
        return did

    def test_lista_e_pasta(self):
        m = self.m
        with mock.patch("radar.cadastro.consultar_cnpj", side_effect=receita()):
            m.salvar_empresa(dict(EMP), self.u)
            s0 = m.ver_habilitacao(self.u)
            self.assertFalse(s0["pronto"])
            self.doc("Contrato social consolidado")                 # sem validade
            self.doc("CND Federal", "2027-05-01")
            self.doc("FGTS", "2026-01-01")                          # vencido
            self.doc("Foto da fachada", None, None, arquivo=True)  # vai para "Outros"
            habilitacao.verificar_todos(self.b, pausa=0)
            s = m.ver_habilitacao(self.u)
        itens = {i["chave"]: i for g in s["grupos"] for i in g["itens"]}
        self.assertEqual(itens["contrato_social"]["estado"], "ok")
        self.assertTrue(itens["contrato_social"]["documento"]["sem_validade"])
        self.assertEqual(itens["fgts"]["estado"], "vencido")
        self.assertEqual(itens["cartao_cnpj"]["estado"], "ok_auto")   # situação ativa conferida na Receita
        self.assertEqual(itens["declaracoes"]["estado"], "ok_auto")
        self.assertEqual(itens["falencia"]["estado"], "falta")
        self.assertEqual(itens["alvara"]["estado"], "opcional")
        self.assertGreater(s["prontos"], s0["prontos"])
        self.assertEqual(len(s["outros_documentos"]), 1)
        lista = m.listar_documentos(self.u)
        self.assertIsNone([d for d in lista if d["sem_validade"]][0]["dias_restantes"])

        z = zipfile.ZipFile(io.BytesIO(m.pasta_habilitacao(self.u).body))
        nomes = z.namelist()
        self.assertTrue(any(n.startswith("1 - Habilitacao juridica/Contrato social") or "Contrato social" in n for n in nomes))
        self.assertTrue(any(n.endswith("Declaracoes de habilitacao.docx") for n in nomes))
        self.assertFalse(any("FGTS" in n for n in nomes))           # vencido fica de fora
        self.assertTrue(any(n.startswith("6 - Outros documentos/") for n in nomes))
        leia = z.read("LEIA-ME.txt").decode("utf-8-sig")
        self.assertIn("Certificado de Regularidade do FGTS", leia)
        self.assertIn("vencido", leia)

    def test_cnpjs_e_avisos(self):
        m = self.m
        with mock.patch("radar.cadastro.consultar_cnpj", side_effect=receita()):
            m.salvar_empresa(dict(EMP), self.u)
            lista = m.listar_cnpjs(self.u)
            self.assertEqual((len(lista), lista[0]["principal"], lista[0]["apelido"]), (1, 1, "Matriz"))
            m.adicionar_cnpj(m.NovoCnpj(cnpj="11.222.333/0002-62", apelido=None), self.u)
            lista = m.listar_cnpjs(self.u)
            self.assertEqual(lista[1]["apelido"], "Filial 0002")
            self.assertTrue(lista[1]["ativa"])
            with self.assertRaises(m.HTTPException):
                m.adicionar_cnpj(m.NovoCnpj(cnpj="123"), self.u)
            with self.assertRaises(m.HTTPException):
                m.remover_cnpj(lista[0]["id"], self.u)               # principal não sai
            habilitacao.verificar_cnpj(self.b, lista[0]["id"], avisar=False)
        avisados = []
        with mock.patch("radar.habilitacao.avisos.avisar", side_effect=lambda b, uid, t, x: avisados.append(t)):
            habilitacao.verificar_cnpj(self.b, lista[0]["id"], receita(endereco="Av. Nova, 5"))
            habilitacao.verificar_cnpj(self.b, lista[0]["id"], receita("BAIXADA", "Av. Nova, 5"))
        self.assertIn("Mudou o cadastro", avisados[0])
        self.assertIn("baixada", avisados[1])
        c = m.listar_cnpjs(self.u)[0]
        self.assertEqual(c["mudancas"][-1]["campos"], ["endereço"])
        s = m.ver_habilitacao(self.u)
        cart = [i for g in s["grupos"] for i in g["itens"] if i["chave"] == "cartao_cnpj"][0]
        self.assertEqual(cart["estado"], "pendencia")

    def test_documentos_antigos_ganham_item(self):
        with self.b.escrita() as con:
            con.execute("INSERT INTO documentos (usuario_id, nome, validade) VALUES (1, 'Certidão de Falência', '2030-01-01')")
        s = habilitacao.situacao(self.b, 1, [], date(2026, 12, 14))
        fal = [i for g in s["grupos"] for i in g["itens"] if i["chave"] == "falencia"][0]
        self.assertEqual(fal["estado"], "ok")


if __name__ == "__main__":
    unittest.main()
