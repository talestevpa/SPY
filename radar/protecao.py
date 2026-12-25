"""Proteção contra abuso: limite de tentativas de login, de cadastros e de pedidos por endereço (IP).

Fica na memória do servidor (zera se o Spy reiniciar), sem depender de nada externo.
Não substitui um escudo de rede (Cloudflare) contra ataques grandes, mas segura robôs
que tentam adivinhar senhas ou derrubar o site com muitos pedidos.
"""
import threading
import time
from collections import defaultdict, deque

_trava = threading.Lock()
_eventos: dict[str, deque] = defaultdict(deque)

# (quantidade, janela em segundos)
PEDIDOS_POR_IP = (900, 300)        # 900 pedidos a cada 5 minutos por endereço (uso normal fica bem abaixo)
PEDIDOS_POR_REDE = (9000, 300)     # soma de todos os logins do mesmo endereço (escritório com muita gente)
LOGIN_FALHAS_IP = (15, 900)        # 15 senhas erradas em 15 minutos pelo mesmo endereço
LOGIN_FALHAS_CONTA = (6, 900)      # 6 senhas erradas em 15 minutos na mesma conta
CADASTROS_POR_IP = (5, 3600)       # 5 cadastros de empresa por hora pelo mesmo endereço


class Excesso(Exception):
    def __init__(self, espera: int, msg: str):
        super().__init__(msg)
        self.espera = espera


def ip_de(request) -> str:
    """Endereço real de quem acessa. O Caddy (na frente do Spy) põe o IP verdadeiro no X-Forwarded-For."""
    if request is None:
        return "?"
    xff = request.headers.get("x-forwarded-for") if hasattr(request, "headers") else None
    if xff:
        return xff.split(",")[-1].strip()
    return getattr(getattr(request, "client", None), "host", None) or "?"


def _limpar(fila: deque, janela: int, agora: float):
    while fila and fila[0] <= agora - janela:
        fila.popleft()


def contar(chave: str, limite: tuple[int, int], registrar: bool = True) -> int:
    """Devolve quantos segundos esperar (0 = liberado). Se registrar, conta este evento."""
    n, janela = limite
    agora = time.monotonic()
    with _trava:
        fila = _eventos[chave]
        _limpar(fila, janela, agora)
        if len(fila) >= n:
            return max(1, int(fila[0] + janela - agora) + 1)
        if registrar:
            fila.append(agora)
        if len(_eventos) > 200_000:          # não deixa a memória crescer sem fim
            for k in [k for k, f in list(_eventos.items()) if not f][:100_000]:
                _eventos.pop(k, None)
    return 0


def bloqueado(chave: str, limite: tuple[int, int]) -> int:
    return contar(chave, limite, registrar=False)


def zerar(chave: str):
    with _trava:
        _eventos.pop(chave, None)


def _minutos(s: int) -> str:
    m = max(1, round(s / 60))
    return f"{m} minuto" + ("s" if m > 1 else "")


def antes_do_login(ip: str, usuario: str):
    for chave, lim in ((f"lip:{ip}", LOGIN_FALHAS_IP), (f"lconta:{(usuario or '').strip().lower()}", LOGIN_FALHAS_CONTA)):
        espera = bloqueado(chave, lim)
        if espera:
            raise Excesso(espera, f"Muitas tentativas de senha. Por segurança, espere {_minutos(espera)} e tente de novo.")


def login_falhou(ip: str, usuario: str):
    contar(f"lip:{ip}", LOGIN_FALHAS_IP)
    contar(f"lconta:{(usuario or '').strip().lower()}", LOGIN_FALHAS_CONTA)


def login_ok(usuario: str):
    zerar(f"lconta:{(usuario or '').strip().lower()}")


def cadastro(ip: str):
    espera = contar(f"cad:{ip}", CADASTROS_POR_IP)
    if espera:
        raise Excesso(espera, f"Muitos cadastros seguidos deste endereço. Tente de novo em {_minutos(espera)}.")


def pedido(ip: str, acesso: str = "") -> int:
    """Quem está com login tem limite próprio: uma empresa inteira na mesma internet não divide os 900 pedidos."""
    if not acesso:
        return contar(f"req:{ip}", PEDIDOS_POR_IP)
    return contar(f"rede:{ip}", PEDIDOS_POR_REDE) or contar(f"req:{ip}:{acesso}", PEDIDOS_POR_IP)
