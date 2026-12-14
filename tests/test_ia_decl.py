"""IA (com respostas simuladas), declarações em Word e arquivos das certidões."""
import base64
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

try:
    import fastapi
    REAL = "stubs" not in (getattr(fastapi, "__file__", "") or "")
except ImportError:
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "stubs"))
    REAL = False

import docx

from radar import auth, config, declaracoes, ia, pncp
from radar.db import Banco
from test_radar import item_pncp

EMP = {"razao_social": "Construtora Exemplo Ltda", "cnpj": "12.345.678/0001-90", "endereco": "Rua A, 10",
       "cidade": "Sobral", "uf": "CE", "representante_nome": "Maria Souza", "representante_cpf": "111.222.333-44",
       "porte": "ME"}


def docx_bytes(texto):
    d = docx.Document()
    for linha in texto.split("\n"):
        d.add_paragraph(linha)
    b = io.BytesIO(); d.save(b); return b.getvalue()


RESPOSTA = {"resumo": "Compra de merenda.", "numero": "90012/2026", "modalidade": "Pregão Eletrônico",
            "declaracoes_exigidas": ["menor", "habilitacao", "inventada"], "pontos_de_atencao": ["Prazo curto"]}


class TesteIA(unittest.TestCase):
    def test_texto_docx_e_zip(self):
        d = docx_bytes("EDITAL DE PREGÃO\nObjeto: merenda")
        t, pdf = ia.texto_arquivo(d)
        self.assertIn("Objeto: merenda", t)
        self.assertIsNone(pdf)
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w") as zz:
            zz.writestr("anexo_planilha.docx", docx_bytes("planilha"))
            zz.writestr("EDITAL_90012.docx", docx_bytes("Habilitação: certidão FGTS"))
            zz.writestr("leia.txt", "x")
        t, _ = ia.texto_arquivo(z.getvalue())
        self.assertLess(t.index("EDITAL_90012"), t.index("anexo_planilha"))  # o edital vem primeiro
        with self.assertRaises(ia.FalhaIA):
            ia.texto_arquivo(b"isto nao e um arquivo")

    def test_ler_json(self):
        d = ia.ler_json("```json\n" + json.dumps(RESPOSTA) + "\n```")
        self.assertEqual(d["declaracoes_exigidas"], ["menor", "habilitacao"])  # chave inventada é descartada
        with self.assertRaises(ia.FalhaIA):
            ia.ler_json("não sei")

    def test_sem_chave(self):
        with mock.patch.object(config, "ANTHROPIC_API_KEY", ""):
            with self.assertRaises(ia.SemChave):
                ia.analisar({"objeto": "x", "fonte": "diario"})

    def test_analisar_edital_do_pncp(self):
        lic = pncp.converter(item_pncp(1, "Merenda", 1000))
        enviado = {}

        class Resp:
            def __init__(s, b): s.b = b
            def read(s, *a): return s.b
            def __enter__(s): return s
            def __exit__(s, *a): pass

        def falso_urlopen(req, timeout=0):
            url = req.full_url if hasattr(req, "full_url") else req
            if "anthropic" in url:
                enviado["corpo"] = json.loads(req.data)
                enviado["chave"] = req.headers.get("X-api-key")
                return Resp(json.dumps({"content": [{"type": "text", "text": json.dumps(RESPOSTA)}]}).encode())
            return Resp(docx_bytes("EDITAL DE PREGÃO ELETRÔNICO\n" + "Cláusula geral do edital. " * 20 + "\nHabilitação fiscal: CND, FGTS, CNDT"))

        with mock.patch.object(config, "ANTHROPIC_API_KEY", "chave-teste"), \
             mock.patch("radar.pncp.arquivos_edital", return_value=[{"titulo": "Edital", "url": "https://pncp/edital.docx"}]), \
             mock.patch("urllib.request.urlopen", falso_urlopen):
            analise, fonte = ia.analisar(lic)
        self.assertEqual(analise["numero"], "90012/2026")
        self.assertEqual(fonte, "Edital: Edital")
        self.assertEqual(enviado["chave"], "chave-teste")
        self.assertIn("CND, FGTS, CNDT", enviado["corpo"]["messages"][0]["content"][-1]["text"])


class TesteDeclaracoes(unittest.TestCase):
    def test_gerar(self):
        lic = pncp.converter(item_pncp(7, "Merenda", 1000))
        b = declaracoes.gerar(EMP, ["me_epp", "menor", "nao-existe"], lic, {"numero": "90012/2026", "modalidade": "Pregão Eletrônico"})
        d = docx.Document(io.BytesIO(b))
        texto = "\n".join(p.text for p in d.paragraphs)
        self.assertLess(texto.index("NÃO EMPREGO DE MENOR"), texto.index("MICROEMPRESA"))  # ordem padrão
        self.assertIn("Pregão Eletrônico nº 90012/2026", texto)
        self.assertIn("se enquadra como microempresa", texto)
        self.assertIn("Maria Souza", texto)
        cab = "\n".join(c.text for t in d.sections[0].header.tables for r in t.rows for c in r.cells)
        self.assertIn("CONSTRUTORA EXEMPLO LTDA", cab)
        with self.assertRaises(ValueError):
            declaracoes.gerar(EMP, [], None)

    def test_faltando(self):
        self.assertEqual(declaracoes.faltando({}), ["razão social", "CNPJ", "endereço", "cidade", "UF",
                                                    "nome do representante", "CPF do representante"])
        self.assertEqual(declaracoes.faltando(EMP), [])


@unittest.skipIf(REAL, "FastAPI real instalado")
class TesteRotasNovas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = importlib.import_module("radar.main")
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        auth.garantir_admin(self.b, "admin", "senha12345")
        self.m.estado["banco"] = self.b
        self.u = {"uid": 1, "adm": True}
        self.p = mock.patch.object(config, "ARQUIVOS", os.path.join(self.dir.name, "arquivos"))
        self.p.start()
        pncp.salvar(self.b, [pncp.converter(item_pncp(1, "Merenda escolar", 250000))])
        self.lic = "12345678000190-1-000001/2026"

    def tearDown(self):
        self.p.stop()
        self.dir.cleanup()

    def b64(self, dados):
        return base64.b64encode(dados).decode()

    def test_empresa_logo_e_declaracoes(self):
        m = self.m
        with self.assertRaises(m.HTTPException):  # sem dados da empresa
            m.gerar_declaracoes(m.PedidoDeclaracoes(chaves=["menor"], licitacao_id=self.lic), self.u)
        r = m.salvar_empresa(dict(EMP, uf="ce", porte="me", campo_estranho="x"), self.u)
        self.assertEqual(r["faltando"], [])
        e = m.ver_empresa(self.u)
        self.assertEqual((e["dados"]["uf"], e["dados"]["porte"]), ("CE", "ME"))
        self.assertNotIn("campo_estranho", e["dados"])
        png = open(os.path.join(os.path.dirname(__file__), "..", "radar", "static", "icones", "icone-192.png"), "rb").read()
        m.enviar_logo(m.Arquivo(nome="logo.png", conteudo="data:image/png;base64," + self.b64(png)), self.u)
        self.assertTrue(m.ver_empresa(self.u)["tem_logo"])
        with self.assertRaises(m.HTTPException):
            m.enviar_logo(m.Arquivo(nome="virus.exe", conteudo=self.b64(b"x")), self.u)
        resp = m.gerar_declaracoes(m.PedidoDeclaracoes(chaves=["menor", "habilitacao"], licitacao_id=self.lic), self.u)
        d = docx.Document(io.BytesIO(resp.body))
        self.assertIn("NÃO EMPREGO DE MENOR", "\n".join(p.text for p in d.paragraphs))
        self.assertEqual(len(m.modelos_declaracoes(self.u)), len(declaracoes.ORDEM))

    def test_analise_rota(self):
        m = self.m
        with mock.patch.object(config, "ANTHROPIC_API_KEY", ""):
            with self.assertRaises(m.HTTPException) as c:
                m.analisar_edital(self.lic, m.PedidoAnalise(refazer=False), self.u)
            self.assertEqual(c.exception.status_code, 503)
        with mock.patch("radar.ia.analisar", return_value=(ia.ler_json(json.dumps(RESPOSTA)), "Edital")) as an:
            a = m.analisar_edital(self.lic, m.PedidoAnalise(refazer=False), self.u)
            m.analisar_edital(self.lic, m.PedidoAnalise(refazer=False), self.u)  # vem do cache
            self.assertEqual(an.call_count, 1)
        self.assertEqual(a["analise"]["numero"], "90012/2026")
        self.assertEqual(m.ver_analise(self.lic, self.u)["fonte"], "Edital")

    def test_certidoes_arquivo_e_zip(self):
        m = self.m
        did = m.criar_documento(m.Documento(nome="CND Federal", validade="2030-01-01", avisar_dias=15), self.u)["id"]
        venc = m.criar_documento(m.Documento(nome="FGTS", validade="2020-01-01", avisar_dias=15), self.u)["id"]
        with self.assertRaises(m.HTTPException):
            m.baixar_todos(self.u, True)  # nada anexado ainda
        m.anexar_arquivo(did, m.Arquivo(nome="cnd.pdf", conteudo=self.b64(b"%PDF-1.4 teste")), self.u)
        m.anexar_arquivo(venc, m.Arquivo(nome="fgts.pdf", conteudo=self.b64(b"%PDF-1.4 velho")), self.u)
        self.assertTrue(m.listar_documentos(self.u)[0]["tem_arquivo"])
        self.assertEqual(open(m.baixar_arquivo(did, self.u).path, "rb").read(), b"%PDF-1.4 teste")
        z = zipfile.ZipFile(io.BytesIO(m.baixar_todos(self.u, True).body))
        self.assertEqual(z.namelist(), ["CND Federal (val 01-01-2030).pdf"])  # a vencida fica de fora
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(m.baixar_todos(self.u, False).body)).namelist()), 2)
        caminho = m.baixar_arquivo(did, self.u).path
        m.remover_documento(did, self.u)
        self.assertFalse(os.path.exists(caminho))  # o arquivo some junto


if __name__ == "__main__":
    unittest.main()
