"""Coleta só do que mudou e ritmo das consultas ao PNCP (servidor falso)."""
import io
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from radar import config, itens, pncp, ritmo
from radar.db import Banco
from radar.tarefas import Agendador
from test_radar import item_pncp

HOJE = pncp._agora_br()


def mudou(seq, minutos, **k):
    x = item_pncp(seq, k.pop("objeto", f"Compra {seq}"), 10, **k)
    x["dataAtualizacaoGlobal"] = (HOJE - timedelta(minutes=minutos)).strftime("%Y-%m-%dT%H:%M:%S")
    return x


class TesteMudancas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.b = Banco(os.path.join(self.dir.name, "t.db"))
        self.lista, self.pedidos, self.quebra = [], [], set()
        p = mock.patch.object(pncp, "_get_json", self.servidor)
        p.start(); self.addCleanup(p.stop)

    def tearDown(self):
        self.dir.cleanup()

    def servidor(self, url, tentativas=4):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        tipo, pag = url.split("?")[0].rsplit("/", 1)[1], int(q["pagina"])
        if q["codigoModalidadeContratacao"] != "6":
            return None
        self.pedidos.append((tipo, pag))
        if pag in self.quebra:
            raise RuntimeError("fora do ar")
        n = 2
        return {"data": self.lista[(pag - 1) * n:pag * n], "totalPaginas": (len(self.lista) + n - 1) // n}

    def tem(self):
        with self.b.conexao() as c:
            return {int(r[0].split("-")[2][:6]) for r in c.execute("SELECT id FROM licitacoes")}

    def test_le_so_o_que_mudou(self):
        self.lista = [mudou(i, 600 - i * 10) for i in range(1, 21)]           # antigas: 590 a 400 min atrás
        r = pncp.atualizar(self.b)
        self.assertEqual((r["tipo"], len(self.tem())), ("completa", 20))
        self.assertFalse(pncp.precisa_completa(self.b, HOJE + timedelta(hours=10)))
        self.assertTrue(pncp.precisa_completa(self.b, HOJE + timedelta(hours=31)))
        self.lista += [mudou(21, 5), mudou(22, 4), mudou(23, 3)]
        self.pedidos.clear()
        r = pncp.atualizar(self.b)
        self.assertEqual((r["tipo"], r["novas"]), ("mudanças", 3))
        self.assertLessEqual(len(self.pedidos), 4)                            # de 12 páginas, leu 4
        self.assertEqual(self.tem(), set(range(1, 24)))

    def test_fora_de_ordem_le_tudo(self):
        pncp._marcar(self.b, "pncp:completa", HOJE); pncp._marcar(self.b, "pncp:ate:6", HOJE)
        self.lista = [mudou(1, 500), mudou(2, 500), mudou(3, 1), mudou(4, 500), mudou(5, 400), mudou(6, 300), mudou(7, 2), mudou(8, 600)]
        pncp.coletar_mudancas(self.b)
        self.assertEqual(self.tem(), set(range(1, 9)))

    def test_falha_nao_perde_mudanca(self):
        ontem = HOJE - timedelta(hours=20)
        pncp._marcar(self.b, "pncp:completa", HOJE); pncp._marcar(self.b, "pncp:ate:6", ontem)
        self.lista = [mudou(i, 700 - i) for i in range(1, 9)]
        self.quebra = {3}
        self.assertIn("1 consulta", pncp.coletar_mudancas(self.b)["erro"])
        self.assertEqual(pncp._marca(self.b, "pncp:ate:6"), ontem.replace(microsecond=0))
        self.quebra = set()
        pncp.coletar_mudancas(self.b)
        self.assertEqual(self.tem(), set(range(1, 9)))

    def test_encerrada_so_se_ja_estava(self):
        pncp.salvar(self.b, [pncp.converter(mudou(1, 900, dias=1))])
        pncp._marcar(self.b, "pncp:completa", HOJE)
        novo = mudou(1, 3, dias=-1); novo["situacaoCompraNome"] = "Revogada"
        self.lista = [novo, mudou(2, 2, dias=-3), mudou(3, 1)]
        with mock.patch.object(pncp, "avisar_alteracoes") as av:
            pncp.coletar_mudancas(self.b)
        av.assert_not_called()                                                # já abriu: quem avisa é o acompanhamento
        self.assertEqual(self.tem(), {1, 3})
        with self.b.conexao() as c:
            self.assertEqual(c.execute("SELECT situacao FROM licitacoes WHERE id LIKE '%-000001/%'").fetchone()[0], "Revogada")

    def test_sem_resultado_da_a_vez(self):
        pncp.salvar(self.b, [pncp.converter(item_pncp(i, f"Obra {i}", 5, dias=-3)) for i in range(1, 7)])
        vistas = []
        busca = lambda url, **k: vistas.append(url.split("/compras/")[1]) or []
        for _ in range(4):
            itens.enriquecer_resultados(self.b, limite=2, pausa=0, buscar=busca)
        self.assertEqual((len(vistas), len(set(vistas))), (6, 6))

    def test_agendador(self):
        self.lista = [mudou(1, 5)]
        ag = Agendador(self.b)
        with mock.patch("radar.tarefas.fontes.rodar", return_value={}) as f:
            self.assertEqual(ag.coletar_agora()["tipo"], "completa")
            n = f.call_count
            self.assertEqual(ag.coletar_agora()["tipo"], "mudanças")
            self.assertEqual(f.call_count, n)                                 # as outras fontes seguem a cada 3 horas
        with mock.patch("radar.tarefas.itens.enriquecer_itens", return_value={"itens_baixados": 2}), \
                mock.patch("radar.tarefas.recursos.enriquecer", side_effect=lambda *a, **k: {"verificadas": 3 if ritmo.da(config.PNCP_API) else 0}), \
                mock.patch("radar.tarefas.itens.enriquecer_resultados", side_effect=RuntimeError):
            self.assertEqual(ag.completar_dados(), 5)


class TesteRitmo(unittest.TestCase):
    def test_aprende_a_velocidade(self):
        """Contra um PNCP que aceita 15 pedidos por minuto, quase não há recusas."""
        t = [0.0]
        r = ritmo.Ritmo("teste", relogio=lambda: t[0])
        aceitos, recusas = [], 0
        while t[0] < 3 * 3600:
            t[0] += r.reservar()
            if len([x for x in aceitos[-20:] if x > t[0] - 60]) >= 15:
                recusas += 1
                r.recusado()
            else:
                aceitos.append(t[0]); r.deu_certo()
        self.assertLess(recusas, 8)
        self.assertGreater(len(aceitos), 3 * 60 * 10)                          # usa a maior parte do que é permitido

    def test_so_as_tarefas_de_fundo_esperam(self):
        url = config.PNCP_CONSULTA + "/v1/x"
        self.assertIsNone(ritmo.da(url))
        with ritmo.com_calma():
            self.assertIs(ritmo.da(url), ritmo.CONSULTA)
            self.assertIs(ritmo.da(config.PNCP_API + "/v1/y"), ritmo.DETALHES)
            self.assertIsNone(ritmo.da("https://api.queridodiario.ok.org.br/x"))

    def test_429_respeita_o_prazo_pedido(self):
        novo, dorme = ritmo.Ritmo("t"), []
        erro = urllib.error.HTTPError("u", 429, "Too Many", {"Retry-After": "90"}, io.BytesIO())
        ok = mock.MagicMock(); ok.__enter__.return_value = mock.Mock(status=200, read=lambda: b'{"ok":1}')
        with mock.patch.object(ritmo, "CONSULTA", novo), mock.patch("radar.pncp.urllib.request.urlopen", side_effect=[erro, ok]), \
                mock.patch("radar.pncp.time.sleep", dorme.append), ritmo.com_calma():
            self.assertEqual(pncp._get_json(config.PNCP_CONSULTA + "/v1/x"), {"ok": 1})
        self.assertEqual(len(dorme), 2)
        self.assertGreater(dorme[1], 85)
        self.assertGreater(novo.intervalo, 3)


if __name__ == "__main__":
    unittest.main()
