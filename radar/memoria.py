"""Memória curta do servidor: guarda por alguns segundos respostas iguais para todo mundo (nunca dados de uma empresa).

Quando entram ou mudam licitações, o que foi guardado neste processo é descartado na hora; no outro processo
do servidor vale o prazo (segundos). Vários pedidos iguais ao mesmo tempo fazem a conta uma vez só.
"""
import threading
import time
from collections import OrderedDict

_trava = threading.Lock()
_itens: OrderedDict = OrderedDict()      # chave -> (vence, versão, valor)
_fazendo: dict = {}
_versao = 0
MAXIMO = 300


def mudou():
    """Chamar quando as licitações mudarem de verdade."""
    global _versao
    with _trava:
        _versao += 1
        _itens.clear()


def lembrar(chave, segundos: float, fazer):
    """Valor guardado, ou o resultado de fazer(). O valor é compartilhado: quem recebe não pode alterá-lo."""
    def achar():
        g = _itens.get(chave)
        if g and g[0] > time.monotonic():
            _itens.move_to_end(chave)
            return g
    with _trava:
        g = achar()
        if g:
            return g[2]
        vez = _fazendo.setdefault(chave, [threading.Lock(), 0])
        vez[1] += 1
    try:
        with vez[0]:
            with _trava:
                g = achar()
                if g:
                    return g[2]
                antes = _versao
            valor = fazer()
            with _trava:
                if antes == _versao:     # mudou no meio da conta: usa agora, mas não guarda
                    _itens[chave] = (time.monotonic() + segundos, antes, valor)
                    while len(_itens) > MAXIMO:
                        _itens.popitem(last=False)
            return valor
    finally:
        with _trava:
            vez[1] -= 1
            if not vez[1]:
                _fazendo.pop(chave, None)
