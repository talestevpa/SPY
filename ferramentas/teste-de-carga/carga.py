"""Teste de carga do Spy: N empresas usando ao mesmo tempo, cada uma com um usuário logado navegando de verdade.

Cada usuário virtual: entra (login com senha), e a cada 2–6 s faz algo que as pessoas fazem no Spy
(Início, busca, carteira, chat, contratos, documentos, agenda). Mede tempo de resposta e erros de cada tela.
Uso: python3 carga.py [empresas] [segundos] [porta]
"""
import asyncio
import os
import json
import random
import statistics
import sys
import time
import urllib.parse
from collections import defaultdict

N = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
DUR = int(sys.argv[2]) if len(sys.argv) > 2 else 90
PORTA = int(sys.argv[3]) if len(sys.argv) > 3 else 8090
RAMPA = float(sys.argv[4]) if len(sys.argv) > 4 else 30.0   # segundos para todos entrarem
HOST = "127.0.0.1"
contas = [l.split(";") for l in open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dados", "contas.txt")).read().split("\n") if l]
# uma pessoa de cada empresa (empresas diferentes)
por_emp = {}
for email, cnpj in contas:
    por_emp.setdefault(cnpj, []).append(email)
usuarios = [random.choice(v) for v in list(por_emp.values())[:N]]

TERMOS = ["manutenção predial", "merenda", "pavimentação", "limpeza", "medicamentos", "informática", "veículos", "combustível",
          "vigilância", "uniformes", "ar-condicionado", "pneus", "mobiliário", "software", "\"material de construção\""]
UFS = ["", "", "&uf=PA", "&uf=SP", "&uf=MG&uf=RJ"]
ACOES = [  # (peso, nome, caminho)
    (10, "Início (painel)", lambda: "/painel"),
    (25, "Busca de licitações", lambda: "/licitacoes?q=" + urllib.parse.quote(random.choice(TERMOS)) + random.choice(UFS)
     + random.choice(["", "&ordem=valor", "&ordem=-valor"]) + "&pagina=" + str(random.choice([1, 1, 1, 2]))),
    (15, "Carteira", lambda: "/salvos"),
    (15, "Chat: não lidas", lambda: "/chat/nao-lidas"),
    (10, "Chat: mensagens", lambda: "/chat/mensagens?canal=geral"),
    (8, "Contratos", lambda: "/contratos"),
    (7, "Documentação", lambda: "/documentos"),
    (5, "Agenda", lambda: "/agenda"),
    (5, "Perfil (auth/eu)", lambda: "/auth/eu"),
    (4, "Chat: enviar (escrita)", None),
    (2, "Etapa na carteira (escrita)", None),
]
PESOS = [a[0] for a in ACOES]

lat = defaultdict(list)
lat_fixo = defaultdict(list)   # só depois que todos já entraram (uso normal, sem logins acontecendo)
inicio_g = 0.0
erros = defaultdict(int)
codigos = defaultdict(int)
fim_em = 0.0


class Conexao:
    def __init__(self, ip):
        self.r = self.w = None
        self.ip = ip

    async def abrir(self):
        self.r, self.w = await asyncio.open_connection(HOST, PORTA)

    async def pedir(self, metodo, caminho, corpo=None, token=None):
        for tentativa in range(2):
            try:
                if self.w is None:
                    await self.abrir()
                dados = json.dumps(corpo).encode() if corpo is not None else b""
                h = [f"{metodo} {caminho} HTTP/1.1", f"Host: spy.local", "Connection: keep-alive",
                     f"X-Forwarded-For: {self.ip}", "User-Agent: Mozilla/5.0 (Windows NT 10.0) Chrome/130 carga"]
                if token:
                    h.append(f"Authorization: Bearer {token}")
                if corpo is not None:
                    h += ["Content-Type: application/json", f"Content-Length: {len(dados)}"]
                self.w.write(("\r\n".join(h) + "\r\n\r\n").encode() + dados)
                await self.w.drain()
                linha = await self.r.readline()
                if not linha:
                    raise ConnectionError("fechada")
                status = int(linha.split()[1])
                tam, chunked, fechar = 0, False, False
                while True:
                    l = await self.r.readline()
                    if l in (b"\r\n", b""):
                        break
                    k, _, v = l.decode().partition(":")
                    k = k.strip().lower()
                    if k == "content-length":
                        tam = int(v)
                    elif k == "transfer-encoding" and "chunked" in v:
                        chunked = True
                    elif k == "connection" and "close" in v.lower():
                        fechar = True
                if chunked:
                    corpo_r = b""
                    while True:
                        n = int((await self.r.readline()).strip(), 16)
                        if n == 0:
                            await self.r.readline()
                            break
                        corpo_r += await self.r.readexactly(n)
                        await self.r.readline()
                else:
                    corpo_r = await self.r.readexactly(tam) if tam else b""
                if fechar:
                    self.w.close()
                    self.w = None
                return status, corpo_r
            except (ConnectionError, asyncio.IncompleteReadError, OSError, ValueError, IndexError):
                if self.w:
                    try:
                        self.w.close()
                    except Exception:
                        pass
                self.w = None
                if tentativa:
                    raise
        raise ConnectionError("falhou")


async def usuario(i, email):
    await asyncio.sleep(random.uniform(0, RAMPA))
    c = Conexao(f"10.{i // 250}.{i % 250}.{random.randint(2, 250)}")
    t0 = time.perf_counter()
    try:
        st, b = await c.pedir("POST", "/auth/login", {"usuario": email, "senha": "segredo123", "lembrar": True})
    except Exception:
        erros["Login"] += 1
        return
    lat["Login"].append(time.perf_counter() - t0)
    codigos[("Login", st)] += 1
    if st != 200:
        erros["Login"] += 1
        return
    token = json.loads(b)["token"]
    while time.perf_counter() < fim_em:
        await asyncio.sleep(random.uniform(2, 6))
        if time.perf_counter() >= fim_em:
            break
        _, nome, cam = random.choices(ACOES, PESOS)[0]
        t0 = time.perf_counter()
        try:
            if nome.startswith("Chat: enviar"):
                st, _ = await c.pedir("POST", "/chat/mensagens", {"canal": "geral", "texto": "Teste de carga " + str(random.randint(1, 9999))}, token=token)
            elif nome.startswith("Etapa"):
                if not getattr(c, "salvos", None):
                    s2, b2 = await c.pedir("GET", "/salvos", token=token)
                    c.salvos = [x["id"] for x in json.loads(b2)] if s2 == 200 else []
                lid = random.choice(c.salvos) if c.salvos else None
                if not lid:
                    continue
                st, _ = await c.pedir("PUT", "/salvos/" + lid, {"etapa": random.choice(["analisando", "participar", "proposta"])}, token=token)
            else:
                st, _ = await c.pedir("GET", cam(), token=token)
        except Exception:
            erros[nome] += 1
            continue
        lat[nome].append(time.perf_counter() - t0)
        if t0 - inicio_g > RAMPA + 5:
            lat_fixo[nome].append(time.perf_counter() - t0)
        codigos[(nome, st)] += 1
        if st >= 400:
            erros[nome] += 1


def pct(l, p):
    l = sorted(l)
    return l[min(len(l) - 1, int(len(l) * p))] if l else 0


async def main():
    global fim_em, inicio_g
    inicio = inicio_g = time.perf_counter()
    fim_em = inicio + RAMPA + DUR
    await asyncio.gather(*(usuario(i, e) for i, e in enumerate(usuarios)))
    total = time.perf_counter() - inicio
    pedidos = sum(len(v) for v in lat.values())
    print(f"\n{len(usuarios)} empresas simultâneas · {DUR}s de uso depois de {RAMPA:.0f}s de entrada · {pedidos} pedidos "
          f"({pedidos / total:.0f}/s em média) · erros {sum(erros.values())}")
    print(f"{'tela':24} {'pedidos':>8} {'média':>8} {'p50':>8} {'p95':>8} {'p99':>8} {'máx':>8} {'erros':>6}")
    for nome in ["Login"] + [a[1] for a in ACOES]:
        l = lat.get(nome, [])
        if not l and not erros.get(nome):
            continue
        ms = lambda x: f"{x * 1000:7.0f}ms"
        print(f"{nome:24} {len(l):8d} {ms(statistics.mean(l)) if l else '-':>8} {ms(pct(l, .5)):>8} {ms(pct(l, .95)):>8} "
              f"{ms(pct(l, .99)):>8} {ms(max(l)) if l else '-':>8} {erros.get(nome, 0):6d}")
    print("\nUso normal (depois que todas as empresas já tinham entrado):")
    tudo = [x for v in lat_fixo.values() for x in v]
    if tudo:
        print(f"{'todas as telas':24} {len(tudo):8d} {statistics.mean(tudo)*1000:7.0f}ms {pct(tudo,.5)*1000:7.0f}ms {pct(tudo,.95)*1000:7.0f}ms {pct(tudo,.99)*1000:7.0f}ms {max(tudo)*1000:7.0f}ms")
    for nome in [a[1] for a in ACOES]:
        l = lat_fixo.get(nome, [])
        if l:
            print(f"{nome:24} {len(l):8d} {statistics.mean(l)*1000:7.0f}ms {pct(l,.5)*1000:7.0f}ms {pct(l,.95)*1000:7.0f}ms {pct(l,.99)*1000:7.0f}ms {max(l)*1000:7.0f}ms")
    ruins = {k: v for k, v in codigos.items() if k[1] >= 400}
    if ruins:
        print("respostas com erro:", dict(ruins))


asyncio.run(main())
