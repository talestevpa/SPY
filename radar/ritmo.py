"""Ritmo das consultas automáticas ao PNCP.

O PNCP recusa (erro 429) quem pergunta rápido demais, sem publicar qual é o limite. As tarefas de fundo pedem a vez
aqui: começam devagar, aceleram aos poucos enquanto dá certo e, quando o PNCP recusa, param todas juntas e voltam
mais devagar. Quem está na tela esperando uma resposta não entra nesta fila.
"""
import logging
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("radar.pncp")
_local = threading.local()


class Ritmo:
    MINIMO, MAXIMO, PARADA = 1.0, 12.0, 60.0

    def __init__(self, nome: str, intervalo: float = 3.0, relogio=time.monotonic):
        self.nome, self.intervalo, self.relogio = nome, intervalo, relogio
        self.trava = threading.Lock()
        self.proximo = 0.0        # quando sai o próximo pedido
        self.certos = 0
        self.piso = self.MINIMO   # não passa de novo da velocidade que já foi recusada
        self.piso_ate = 0.0

    def reservar(self) -> float:
        """Marca a vez e devolve quantos segundos esperar até ela."""
        with self.trava:
            agora = self.relogio()
            vez = max(agora, self.proximo)
            self.proximo = vez + self.intervalo
            return vez - agora

    def deu_certo(self):
        with self.trava:
            self.certos += 1
            if self.certos >= 40:
                self.certos = 0
                piso = self.piso if self.relogio() < self.piso_ate else self.MINIMO
                self.intervalo = max(piso, self.intervalo * 0.9)

    def recusado(self, espera: float | None = None) -> float:
        with self.trava:
            agora = self.relogio()
            parada = min(max(espera or self.PARADA, 5.0), 600.0)
            if self.proximo - agora < parada / 2:   # várias recusas juntas contam como uma
                self.piso = min(self.MAXIMO, self.intervalo * 1.15)
                self.piso_ate = agora + 6 * 3600
                self.intervalo = min(self.MAXIMO, self.intervalo * 1.4)
            self.certos = 0
            self.proximo = max(self.proximo, agora + parada)
            log.info("PNCP pediu para ir mais devagar (%s): pausa de %.0f s e um pedido a cada %.1f s", self.nome, parada, self.intervalo)
            return parada


CONSULTA = Ritmo("consulta")
DETALHES = Ritmo("itens e documentos", 1.5)


@contextmanager
def com_calma():
    """Dentro deste bloco (e só nesta linha de execução) as consultas ao PNCP seguem o ritmo."""
    antes = getattr(_local, "calma", False)
    _local.calma = True
    try:
        yield
    finally:
        _local.calma = antes


def da(url: str) -> Ritmo | None:
    from . import config
    if not getattr(_local, "calma", False):
        return None
    if url.startswith(config.PNCP_CONSULTA):
        return CONSULTA
    return DETALHES if url.startswith(config.PNCP_API) else None
