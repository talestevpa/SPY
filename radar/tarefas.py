"""Tarefas automáticas: coleta no PNCP e limpeza das licitações salvas que já aconteceram."""
import logging
import threading

from . import acompanhamento, agenda, config, fontes, itens, pncp, recursos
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
        self.thread_avisos = threading.Thread(target=self._loop_avisos, daemon=True, name="radar-avisos")
        self.thread_acomp = threading.Thread(target=self._loop_acompanhar, daemon=True, name="radar-acompanhamento")

    def iniciar(self):
        # coletas que ficaram pela metade quando o Spy foi reiniciado
        with self.banco.escrita() as con:
            con.execute("UPDATE coletas SET fim=datetime('now'), erro=COALESCE(erro, 'Interrompida porque o Spy foi reiniciado') WHERE fim IS NULL")
        self.thread.start()
        self.thread_avisos.start()
        self.thread_acomp.start()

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
            except Exception:
                log.exception("Falha nos avisos")
            self.parar.wait(60)

    def _loop_acompanhar(self):
        """A cada 5 minutos confere as licitações acompanhadas que não são vistas há meia hora."""
        self.parar.wait(90)
        while not self.parar.is_set():
            try:
                r = acompanhamento.rodar(self.banco)
                if r["verificadas"]:
                    log.info("Acompanhamento: %s", r)
            except Exception:
                log.exception("Falha no acompanhamento")
            self.parar.wait(300)

    def coletar_agora(self) -> dict | None:
        if not self.coletando.acquire(blocking=False):
            return None  # já tem uma coleta rodando
        try:
            res = pncp.coletar(self.banco)
            res["outras_fontes"] = [fontes.rodar(self.banco, f) for f in config.FONTES if f in fontes.COLETORES]
            try:
                res["origem_recursos"] = recursos.enriquecer(self.banco)
            except Exception:
                log.exception("Falha ao consultar fontes orçamentárias")
            for nome, tarefa in (("itens", itens.enriquecer_itens), ("resultados", itens.enriquecer_resultados)):
                try:
                    res[nome] = tarefa(self.banco)
                except Exception:
                    log.exception("Falha ao buscar %s no PNCP", nome)
            res["antigas_removidas"] = limpar_antigas(self.banco)
            return res
        finally:
            self.coletando.release()

    def _loop(self):
        while not self.parar.is_set():
            try:
                if config.COLETA_AUTOMATICA:
                    log.info("Coleta iniciada: %s", self.coletar_agora())
            except Exception:
                log.exception("Falha na tarefa automática")
            # coleta no intervalo configurado (as vencidas ficam na carteira até o usuário apagar)
            espera = config.COLETA_INTERVALO_HORAS * 3600
            while espera > 0 and not self.parar.wait(min(900, espera)):
                espera -= 900
