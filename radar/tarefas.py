"""Tarefas automáticas: coleta no PNCP e limpeza das licitações salvas que já aconteceram."""
import logging
import threading
import time

from . import acompanhamento, agenda, config, copia, fontes, itens, pncp, recursos, ritmo, vigia
from .db import Banco

log = logging.getLogger("radar.tarefas")

# Horários do PNCP estão em horário de Brasília
AGORA_BR = "datetime('now', '-3 hours')"


def limpar_salvos(banco: Banco) -> int:
    """Remove das listas as licitações cuja sessão já aconteceu."""
    with banco.escrita() as con:
        cur = con.execute(
            # só as que ficaram em "Analisando": as que entraram no funil continuam lá
            f"DELETE FROM salvos WHERE etapa = 'analisando' AND licitacao_id IN ("
            f"  SELECT id FROM licitacoes WHERE data_sessao IS NOT NULL AND data_sessao < {AGORA_BR})"
        )
        return cur.rowcount


def limpar_antigas(banco: Banco, dias: int = 180) -> int:
    """Apaga do banco licitações encerradas há mais de `dias` dias (mantém o banco leve)."""
    with banco.escrita() as con:
        cur = con.execute(
            f"DELETE FROM licitacoes WHERE ((data_sessao IS NOT NULL "
            f"AND data_sessao < datetime('now', '-3 hours', '-{int(dias)} days')) "
            # avisos sem data (diários oficiais) saem 180 dias depois de publicados
            f"OR (data_sessao IS NULL AND fonte != 'pncp' AND data_publicacao < datetime('now', '-180 days'))"
            # nunca apaga o que está no funil de alguém
            f") AND id NOT IN (SELECT licitacao_id FROM salvos)"
        )
        # itens de licitações que saíram do Spy (os resultados ficam, para o histórico de preços)
        con.execute("DELETE FROM itens WHERE licitacao_id NOT IN (SELECT id FROM licitacoes)")
        return cur.rowcount


class Agendador:
    def __init__(self, banco: Banco):
        self.banco = banco
        self.parar = threading.Event()
        self.coletando = threading.Lock()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="radar-agendador")
        self.thread_completar = threading.Thread(target=self._loop_completar, daemon=True, name="radar-completar")
        self.outras_em = float("-inf")   # última vez que leu as outras fontes
        self.vigiar_em = time.monotonic() + 300   # dá tempo da primeira leitura depois de reiniciar
        self.thread_avisos = threading.Thread(target=self._loop_avisos, daemon=True, name="radar-avisos")
        self.thread_acomp = threading.Thread(target=self._loop_acompanhar, daemon=True, name="radar-acompanhamento")

    def iniciar(self):
        # coletas que ficaram pela metade quando o Spy foi reiniciado
        with self.banco.escrita() as con:
            con.execute("UPDATE coletas SET fim=datetime('now'), erro=COALESCE(erro, 'Interrompida porque o Spy foi reiniciado') WHERE fim IS NULL")
        self.thread.start()
        self.thread_avisos.start()
        self.thread_acomp.start()
        self.thread_completar.start()

    def _vigiar(self):
        """A cada 10 minutos confere se as fontes estão atualizando; de madrugada manda a cópia de segurança para fora."""
        if time.monotonic() >= self.vigiar_em:
            self.vigiar_em = time.monotonic() + 600
            feitos = vigia.rodar(self.banco)
            if feitos:
                log.warning("Vigia da coleta: %s", feitos)
        agora = agenda.agora_br()
        if agora.hour >= 4 and not agenda.ja_rodou_hoje(self.banco, "copia", agora.date().isoformat()):
            agenda.marcar_rodou(self.banco, "copia", agora.date().isoformat())
            threading.Thread(target=copia.rodar, args=(self.banco,), daemon=True, name="spy-copia").start()   # pode demorar

    def _loop_avisos(self):
        """A cada minuto: lembretes da agenda; uma vez por dia: alertas, documentos e backup."""
        while not self.parar.is_set():
            try:
                with self.banco.escrita() as con:   # coleta pedida por outro processo do servidor
                    pedido = con.execute("SELECT valor FROM controle WHERE chave='pedir:coleta'").fetchone()
                    if pedido:
                        con.execute("DELETE FROM controle WHERE chave='pedir:coleta'")
                if pedido and not self.coletando.locked():
                    threading.Thread(target=self.coletar_agora, daemon=True).start()
                agenda.processar_lembretes(self.banco)
                feito = agenda.tarefas_diarias(self.banco)
                if feito:
                    log.info("Tarefas diárias: %s", feito)
                self._vigiar()
            except Exception:
                log.exception("Falha nos avisos")
            self.parar.wait(60)

    def _loop_acompanhar(self):
        """A cada 5 minutos confere as licitações acompanhadas que não são vistas há meia hora."""
        self.parar.wait(90)
        while not self.parar.is_set():
            try:
                with ritmo.com_calma():
                    r = acompanhamento.rodar(self.banco)
                if r["verificadas"]:
                    log.info("Acompanhamento: %s", r)
            except Exception:
                log.exception("Falha no acompanhamento")
            self.parar.wait(300)

    def coletar_agora(self) -> dict | None:
        """Licitações novas e mudadas (PNCP) e, a cada COLETA_INTERVALO_HORAS, as outras fontes."""
        if not self.coletando.acquire(blocking=False):
            return None  # já tem uma coleta rodando
        try:
            res = pncp.atualizar(self.banco)
            if time.monotonic() - self.outras_em >= config.COLETA_INTERVALO_HORAS * 3600 - 300:
                self.outras_em = time.monotonic()
                res["outras_fontes"] = [fontes.rodar(self.banco, f) for f in config.FONTES if f in fontes.COLETORES]
                res["antigas_removidas"] = limpar_antigas(self.banco)
            return res
        finally:
            self.coletando.release()

    def _loop(self):
        while not self.parar.is_set():
            try:
                if config.COLETA_AUTOMATICA:
                    log.info("Coleta terminada: %s", self.coletar_agora())
            except Exception:
                log.exception("Falha na tarefa automática")
            self.parar.wait(config.COLETA_MUDANCAS_MIN * 60)

    def completar_dados(self) -> int:
        """Itens, resultados e origem dos recursos, em lotes pequenos. Devolve quantas consultas de licitação fez."""
        feitos = 0
        for nome, tarefa, limite, chave in (("itens", itens.enriquecer_itens, 60, "itens_baixados"),
                                            ("origem dos recursos", recursos.enriquecer, 60, "verificadas"),
                                            ("resultados", itens.enriquecer_resultados, 20, "licitacoes")):
            while self.coletando.locked() and not self.parar.wait(5):   # licitação nova tem preferência
                pass
            if self.parar.is_set():
                break
            try:
                with ritmo.com_calma():
                    r = tarefa(self.banco, limite=limite, pausa=0)
                feitos += r.get(chave) or 0
            except Exception:
                log.exception("Falha ao buscar %s no PNCP", nome)
        return feitos

    def _loop_completar(self):
        self.parar.wait(60)
        rodadas = total = 0
        while not self.parar.is_set():
            if not config.COLETA_AUTOMATICA:
                self.parar.wait(300)
                continue
            n = self.completar_dados()
            rodadas, total = rodadas + 1, total + n
            if rodadas % 10 == 0:
                log.info("Itens, origens e resultados: %s licitações conferidas nas últimas 10 rodadas", total)
                total = 0
            # sem nada pendente (ou com o PNCP fora do ar) espera mais; resultados ainda não publicados não são reconsultados sem parar
            self.parar.wait(30 if n >= 60 else 900)
