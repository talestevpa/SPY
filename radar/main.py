"""API do Radar — pesquisa de licitações em todo o Brasil.

Documentação interativa: abra /docs no navegador.
"""
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Annotated

import csv
import io
import json
import re

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import base64
import hmac
import urllib.parse
import zipfile

from . import acompanhamento, agenda, assinaturas, chat, consorcio, protecao, auth, avisos, busca, cadastro, carteira, certidoes, config, contratos, copia, declaracoes, fornecedores, habilitacao, ia, passadas, itens, pncp, recursos, resumo, segmentos, sugestoes, vendas, vigia, whatsapp
from .db import Banco
from .tarefas import AGORA_BR, Agendador, limpar_salvos

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("radar")

estado: dict = {}


def _segredo() -> str:
    if config.SEGREDO:
        return config.SEGREDO
    arq = os.path.join(os.path.dirname(config.DB_PATH) or ".", ".segredo")
    if os.path.exists(arq):
        return open(arq).read().strip()
    s = secrets.token_urlsafe(48)
    try:   # cria só se ainda não existe (com 2 processos, os dois precisam usar o mesmo segredo)
        fd = os.open(arq, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        time.sleep(0.2)
        return open(arq).read().strip()
    with os.fdopen(fd, "w") as f:
        f.write(s)
    return s


def _sou_o_agendador() -> bool:
    """Com vários processos do servidor (workers), só um roda as tarefas de fundo (coletas, avisos, backup)."""
    import fcntl
    caminho = os.path.join(os.path.dirname(config.DB_PATH) or ".", ".agendador.lock")
    f = open(caminho, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    estado["trava_agendador"] = f   # fica aberto enquanto o processo viver
    return True


def _recarregar_chaves_sempre(banco: Banco):
    """Cada processo relê as chaves salvas pelo site (IA, certidões) a cada 30 s: uma troca feita num processo vale em todos."""
    while True:
        time.sleep(30)
        try:
            carregar_chaves(banco)
        except Exception as e:
            log.warning("Recarregar chaves falhou: %s", e)


@asynccontextmanager
async def ciclo_de_vida(app: FastAPI):
    os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
    banco = Banco(config.DB_PATH)
    gerada = auth.garantir_admin(banco, config.ADMIN_USUARIO, config.ADMIN_SENHA)
    if gerada:
        log.warning("Administrador criado. Usuário: %s  Senha: %s", config.ADMIN_USUARIO, gerada)
    estado["banco"] = banco
    carregar_chaves(banco)
    estado["segredo"] = _segredo()
    threading.Thread(target=_recarregar_chaves_sempre, args=(banco,), daemon=True, name="spy-chaves").start()
    estado["agendador"] = None
    if _sou_o_agendador():
        estado["agendador"] = Agendador(banco)
        estado["agendador"].iniciar()
    yield
    if estado["agendador"]:
        estado["agendador"].parar.set()


app = FastAPI(
    title="Spy — API",
    version="1.0.0",
    description="Pesquisa de licitações de todo o Brasil (fonte: PNCP), listas salvas e envio por WhatsApp.",
    lifespan=ciclo_de_vida,
)
# o site é servido pelo próprio Spy: só ele (e as origens listadas em SITE_ORIGENS) pode chamar a API pelo navegador
_ORIGENS = [o for o in config.SITE_ORIGENS if o != "*"] or ([config.SITE_URL] if config.SITE_URL else ["*"])
app.add_middleware(
    CORSMiddleware,
    allow_origins=_ORIGENS,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LimiteDePedidos:
    """Segura robôs que disparam pedidos demais (o uso normal fica muito abaixo do limite) e põe cabeçalhos de segurança.
    Middleware ASGI puro: bem mais leve que o @app.middleware("http"), que custava em todo pedido."""

    _CAB = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"strict-origin-when-cross-origin"),
            (b"x-frame-options", b"DENY")]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path", "").startswith("/asaas/webhook"):
            return await self.app(scope, receive, send)
        ip, acesso = None, b""
        for k, v in scope.get("headers") or []:
            if k == b"x-forwarded-for":
                ip = v.decode("latin-1").split(",")[-1].strip()
            elif k == b"authorization":
                acesso = v[-24:]
        if ip is None:
            cli = scope.get("client")
            ip = cli[0] if cli else "?"
        espera = protecao.pedido(ip, acesso.decode("latin-1"))
        if espera:
            corpo = json.dumps({"detail": "Muitos acessos seguidos. Espere um pouco e tente de novo."}).encode()
            await send({"type": "http.response.start", "status": 429,
                        "headers": [(b"content-type", b"application/json"), (b"retry-after", str(espera).encode()),
                                    (b"content-length", str(len(corpo)).encode())]})
            return await send({"type": "http.response.body", "body": corpo})

        async def enviar(msg):
            if msg["type"] == "http.response.start":
                tem = {k.lower() for k, _ in msg.get("headers", [])}
                msg["headers"] = list(msg.get("headers", [])) + [(k, v) for k, v in self._CAB if k not in tem]
            await send(msg)
        return await self.app(scope, receive, enviar)


app.add_middleware(LimiteDePedidos)


def banco() -> Banco:
    return estado["banco"]


# ---------------------------------------------------------------- login

bearer = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------- ambiente da empresa (um por CNPJ)
# Carteira, contatos, documentação, certidões, dados da empresa e contratos ficam no "ambiente" da empresa:
# guardados no nome de quem cuida da conta e vistos por toda a equipe do mesmo CNPJ.
# Login, notificações, alertas de busca, sugestões e agenda continuam de cada pessoa.
TABELAS_DA_EMPRESA = ("salvos", "contatos", "documentos", "empresa", "cnpjs", "carteira_arquivos", "checklists", "boletins")


def _dono_do_ambiente(uid: int, cnpj: str | None, admin: bool = False) -> int:
    with banco().conexao() as con:
        return auth.dono_do_ambiente(con, uid, cnpj, admin)


def _amb(u: dict) -> int:
    """Dono dos dados da empresa de quem está usando (o próprio usuário, se não tem empresa)."""
    if u.get("amb"):
        return u["amb"]
    with banco().conexao() as con:
        r = con.execute("SELECT id, cnpj, admin FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    return _dono_do_ambiente(r["id"], r["cnpj"], bool(r["admin"])) if r else u["uid"]


def _passar_ambiente(con, de: int, para: int):
    """Muda o dono dos dados da empresa (ex.: troca de responsável). O que já existir no destino fica."""
    for t in TABELAS_DA_EMPRESA:
        con.execute(f"UPDATE OR IGNORE {t} SET usuario_id=? WHERE usuario_id=?", (para, de))


# com a assinatura vencida, a empresa ainda entra para ver a assinatura e pagar
LIVRES_SEM_ASSINATURA = ("/auth/", "/assinatura", "/modulos", "/conta/meus-dados", "/conta/privacidade")


def usuario_atual(request: Request, cred: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> dict:
    dados = auth.ler_token(cred.credentials, estado["segredo"]) if cred else None
    if not dados:
        raise HTTPException(401, "Faça login para continuar")
    with banco().conexao() as con:
        r = con.execute("SELECT id, admin, modulos, ativo, cnpj, gestor FROM usuarios WHERE id=?", (dados["uid"],)).fetchone()
        a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (r["cnpj"],)).fetchone() if r and r["cnpj"] and not r["admin"] else None
    if not r or not r["ativo"]:
        raise HTTPException(401, "Seu acesso foi bloqueado. Fale com o administrador.")
    sid = dados.get("sid")
    if sid:
        with banco().conexao() as con:
            ses = con.execute("SELECT encerrada, motivo, ultimo_uso < datetime('now','-5 minutes') AS velho FROM sessoes WHERE sid=?",
                              (sid,)).fetchone()
        if not ses or ses["encerrada"]:
            raise HTTPException(401, "Sua conta foi aberta em outro aparelho, por isso saiu daqui. Entre de novo para usar neste."
                                if ses and ses["motivo"] == "outro_aparelho" else "Sua sessão terminou. Entre de novo.")
        if ses["velho"]:
            with banco().escrita() as con:
                con.execute("UPDATE sessoes SET ultimo_uso=datetime('now') WHERE sid=?", (sid,))
    elif not r["admin"]:
        raise HTTPException(401, "Por segurança, entre de novo no Spy.")   # login antigo, de antes do controle de aparelhos
    dados["adm"] = bool(r["admin"])  # vale o que está no banco, não o que estava no token
    with banco().conexao() as con:
        dados["_mods"] = _mods(con, r)
    dados["gestor"] = bool(r["gestor"])
    dados["cnpj"] = r["cnpj"]
    dados["amb"] = _dono_do_ambiente(r["id"], r["cnpj"], bool(r["admin"]))
    # usuário master: pode abrir o ambiente de qualquer empresa (CNPJ) para ver e ajudar
    hdr = getattr(request, "headers", None)
    ver = re.sub(r"\D", "", (hdr.get("x-spy-empresa") or "") if hdr else "")
    if ver and r["admin"]:
        with banco().conexao() as con:
            dono = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 ORDER BY gestor DESC, id LIMIT 1", (ver,)).fetchone()
        caminho = getattr(getattr(request, "url", None), "path", "") or ""
        if not dono and not caminho.startswith("/auth/"):   # entrar e sair funcionam sempre: o master nunca fica preso para fora
            raise HTTPException(404, "Empresa sem usuários no Spy")
        if dono:
            dados["amb"] = _dono_do_ambiente(dono[0], ver)
            dados["ver_cnpj"] = ver
            dados["cnpj"] = ver   # equipe e assinatura também são as da empresa aberta, não as do master
    if a:
        s = assinaturas.situacao(dict(a), _hoje(), int(assinaturas.ajustes(banco())["tolerancia"]))
        caminho = getattr(getattr(request, "url", None), "path", "") or ""
        if not s["libera"] and not caminho.startswith(LIVRES_SEM_ASSINATURA):
            raise HTTPException(402, s["mensagem"] or "Assinatura do Spy vencida")
    return dados


NOMES_MODULOS = {m[0]: m[1] for m in auth.MODULOS}


def _mods(con, row) -> list[str]:
    """Módulos que a pessoa pode usar: os da empresa (CNPJ) e, dentro deles, os do usuário. Master tem tudo."""
    return auth.mods_do_usuario(con, row) if row else []


def _emp(u: dict) -> str:
    """Chave da empresa (CNPJ) de quem está usando — ou da empresa que o master abriu."""
    return u.get("ver_cnpj") or _chave_empresa(u["uid"])


def _exige(u: dict, modulo: str):
    """Barra quem não tem o módulo liberado."""
    mods = u.get("_mods")
    if mods is None:
        with banco().conexao() as con:
            r = con.execute("SELECT id, admin, modulos, ativo, cnpj FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
            if not r or not r["ativo"]:
                raise HTTPException(401, "Seu acesso foi bloqueado. Fale com o administrador.")
            mods = _mods(con, r)
    if modulo not in mods:
        raise HTTPException(403, f"Seu acesso não inclui o módulo {NOMES_MODULOS.get(modulo, modulo)}. "
                                 "Peça a quem cuida da conta da sua empresa.")


def _exige_algum(u: dict, *modulos: str):
    """Libera quem tem pelo menos um dos módulos (a Documentação da empresa junta certidões e declarações)."""
    for m in modulos[:-1]:
        try:
            return _exige(u, m)
        except HTTPException as e:
            if e.status_code == 401:
                raise
    return _exige(u, modulos[-1])


def somente_admin(u: Annotated[dict, Depends(usuario_atual)]) -> dict:
    if not u.get("adm"):
        raise HTTPException(403, "Apenas o administrador pode fazer isso")
    return u


Usuario = Annotated[dict, Depends(usuario_atual)]
Admin = Annotated[dict, Depends(somente_admin)]


class Login(BaseModel):
    usuario: str = Field(description="e-mail (ou o usuário antigo do administrador)")
    senha: str
    lembrar: bool = False  # mantém conectado por 30 dias (renovados a cada vez que abre)
    codigo: str | None = None  # código do aplicativo autenticador (verificação em duas etapas)


class TrocaSenha(BaseModel):
    senha_atual: str
    nova_senha: str = Field(min_length=8)


@app.get("/saude", tags=["sistema"])
def saude():
    return {"ok": True}


@app.get("/saude/coletas", tags=["sistema"])
def saude_das_coletas():
    """Para um monitor externo (ex.: UptimeRobot): responde 503 quando uma fonte de licitações parou."""
    ok = not any(s["parada"] for s in vigia.situacao(banco()))
    return JSONResponse({"ok": ok}, status_code=200 if ok else 503)


# ---------------------------------------------------------------- sessões: uso simultâneo por aparelho

def _aparelho(request) -> str:
    ua = ""
    try:
        ua = request.headers.get("user-agent", "") if request is not None else ""
    except Exception:
        pass
    so = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua else
          "Windows" if "Windows" in ua else "Mac" if "Mac OS" in ua else "Linux" if "Linux" in ua else "Aparelho")
    nav = ("Edge" if "Edg/" in ua else "Chrome" if "Chrome" in ua else "Firefox" if "Firefox" in ua else
           "Safari" if "Safari" in ua else "")
    return f"{so} · {nav}" if nav else so


def _nova_sessao(uid: int, admin: bool, horas: int, request=None) -> str:
    """Abre a sessão deste aparelho. Passando do limite de aparelhos ao mesmo tempo, o mais antigo sai."""
    sid = secrets.token_urlsafe(18)
    ip = protecao.ip_de(request) if request is not None else None
    limite = 0 if admin else int(assinaturas.ajustes(banco()).get("aparelhos") or 0)
    with banco().escrita() as con:
        con.execute("INSERT INTO sessoes (sid, usuario_id, aparelho, ip) VALUES (?, ?, ?, ?)", (sid, uid, _aparelho(request), ip))
        if limite:
            ativas = [r[0] for r in con.execute("SELECT sid FROM sessoes WHERE usuario_id=? AND encerrada=0 "
                                                "ORDER BY ultimo_uso DESC, criada_em DESC", (uid,))]
            sobram = [x for x in ativas if x != sid][:max(0, limite - 1)]
            fora = [x for x in ativas if x != sid and x not in sobram]
            for x in fora:
                con.execute("UPDATE sessoes SET encerrada=1, motivo='outro_aparelho' WHERE sid=?", (x,))
    return auth.criar_token(uid, admin, estado["segredo"], horas, sid)


@app.post("/auth/login", tags=["login"])
def login(dados: Login, request: Request = None):
    ip = protecao.ip_de(request)
    try:
        protecao.antes_do_login(ip, dados.usuario)
    except protecao.Excesso as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.espera)})
    u = auth.autenticar(banco(), dados.usuario, dados.senha)
    if not u:
        protecao.login_falhou(ip, dados.usuario)
        raise HTTPException(401, "E-mail ou senha incorretos")
    if not u.get("ativo", 1):
        raise HTTPException(403, "Seu acesso está bloqueado. Fale com o administrador.")
    with banco().conexao() as con:
        t = con.execute("SELECT totp_segredo, totp_ativo FROM usuarios WHERE id=?", (u["id"],)).fetchone()
    if t and t["totp_ativo"]:
        if not (dados.codigo or "").strip():
            raise HTTPException(401, "codigo_2fa")
        if not auth.conferir_2fa(t["totp_segredo"], dados.codigo):
            protecao.login_falhou(ip, dados.usuario)
            raise HTTPException(401, "Código inválido. Confira o código de 6 dígitos no aplicativo autenticador.")
    protecao.login_ok(dados.usuario)
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET ultimo_acesso=datetime('now') WHERE id=?", (u["id"],))
    horas = 24 * 30 if dados.lembrar else config.TOKEN_HORAS
    token = _nova_sessao(u["id"], bool(u["admin"]), horas, request)
    return {"token": token, "usuario": u.get("nome") or u.get("email") or u["usuario"], "admin": bool(u["admin"]),
            "expira_em_horas": horas, "trocar_senha": bool(u.get("trocar_senha"))}


CAMPOS_PESSOA = "id, usuario, nome, email, cpf, cnpj, admin, criado_em, modulos, ativo, ultimo_acesso, trocar_senha, cargo, totp_ativo, gestor"


def _pessoa(r) -> dict:
    d = dict(r)
    d["admin"] = bool(d.get("admin"))
    d["cpf_fmt"] = cadastro.fmt_cpf(d.get("cpf"))
    d["cnpj_fmt"] = cadastro.fmt_cnpj(d.get("cnpj"))
    d["cadastro_completo"] = all(d.get(k) for k in ("nome", "email", "cpf", "cnpj"))
    d["modulos"] = auth.modulos_de(r)
    d["todos_modulos"] = d.get("admin") or not dict(r).get("modulos")
    d["ativo"] = bool(d.get("ativo", 1))
    d["trocar_senha"] = bool(d.get("trocar_senha"))
    d["dois_fatores"] = bool(d.pop("totp_ativo", 0))
    d["gestor"] = bool(d.get("gestor"))
    return d


@app.get("/modulos", tags=["login"])
def lista_modulos(u: Usuario):
    return [{"chave": k, "nome": n, "descricao": dsc} for k, n, dsc in auth.MODULOS]


@app.post("/auth/renovar", tags=["login"])
def renovar_sessao(u: Usuario):
    """Quem marcou "Lembrar meu login" ganha mais 30 dias toda vez que abre o Spy (só sai se tocar em Sair)."""
    with banco().conexao() as con:
        r = con.execute("SELECT id, admin, ativo FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if not r or not r["ativo"]:
        raise HTTPException(401, "Seu acesso foi bloqueado. Fale com o administrador.")
    return {"token": auth.criar_token(r["id"], bool(r["admin"]), estado["segredo"], 24 * 30, u.get("sid"))}


@app.post("/auth/sair", tags=["login"])
def sair_deste_aparelho(u: Usuario):
    with banco().escrita() as con:
        con.execute("UPDATE sessoes SET encerrada=1, motivo='saiu' WHERE sid=?", (u.get("sid") or "",))
    return {"ok": True}


@app.get("/auth/aparelhos", tags=["login"])
def meus_aparelhos(u: Usuario):
    """Aparelhos conectados na conta agora."""
    lim = 0 if u.get("adm") else int(assinaturas.ajustes(banco()).get("aparelhos") or 0)
    with banco().conexao() as con:
        l = [dict(r) for r in con.execute("SELECT sid, aparelho, criada_em, ultimo_uso FROM sessoes WHERE usuario_id=? AND encerrada=0 "
                                          "ORDER BY ultimo_uso DESC", (u["uid"],))]
    for x in l:
        x["este"] = x.pop("sid") == u.get("sid")
    return {"aparelhos": l, "limite": lim}


@app.post("/auth/aparelhos/sair-outros", tags=["login"])
def sair_dos_outros(u: Usuario):
    with banco().escrita() as con:
        n = con.execute("UPDATE sessoes SET encerrada=1, motivo='saiu' WHERE usuario_id=? AND encerrada=0 AND sid<>?",
                        (u["uid"], u.get("sid") or "")).rowcount
    return {"encerradas": n}


@app.get("/auth/eu", tags=["login"])
def eu(u: Usuario):
    with banco().conexao() as con:
        r = con.execute(f"SELECT {CAMPOS_PESSOA} FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if not r:
        raise HTTPException(401, "Usuário não existe mais")
    d = _pessoa(r)
    with banco().conexao() as con:
        d["modulos"] = _mods(con, r)      # o que a empresa libera e, dentro disso, o do usuário
    d["todos_modulos"] = len(d["modulos"]) == len(auth.CHAVES_MODULOS)
    d["master"] = bool(d.get("admin"))
    if u.get("ver_cnpj"):                 # master dentro do ambiente de uma empresa
        with banco().conexao() as con:
            a = con.execute("SELECT razao_social, nome_fantasia FROM assinantes WHERE cnpj=?", (u["ver_cnpj"],)).fetchone()
        d["vendo_empresa"] = {"cnpj": u["ver_cnpj"], "cnpj_fmt": cadastro.fmt_cnpj(u["ver_cnpj"]),
                              "nome": (a and (a["nome_fantasia"] or a["razao_social"])) or cadastro.fmt_cnpj(u["ver_cnpj"])}
    d["usuario"] = d.get("nome") or d.get("email") or d["usuario"]
    d["assinatura"] = None
    d["empresa_nome"] = None
    if d.get("cnpj") and not d["admin"]:
        with banco().conexao() as con:
            a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (d["cnpj"],)).fetchone()
            e = con.execute("SELECT dados FROM empresa WHERE usuario_id=?", (_dono_do_ambiente(d["id"], d["cnpj"]),)).fetchone()
        ed = json.loads(e["dados"] or "{}") if e else {}
        d["empresa_nome"] = (a and (a["nome_fantasia"] or a["razao_social"])) or ed.get("nome_fantasia") or ed.get("razao_social") \
            or cadastro.fmt_cnpj(d["cnpj"])
        if a:
            d["assinatura"] = assinaturas.situacao(dict(a), _hoje(), int(assinaturas.ajustes(banco())["tolerancia"]))
    return d


@app.post("/auth/senha", tags=["login"])
def trocar_senha(dados: TrocaSenha, u: Usuario):
    with banco().conexao() as con:
        r = con.execute("SELECT senha_hash FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if not r or not auth.conferir_senha(dados.senha_atual, r["senha_hash"]):
        raise HTTPException(400, "Senha atual incorreta")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET senha_hash=?, trocar_senha=0 WHERE id=?", (auth.hash_senha(dados.nova_senha), u["uid"]))
    return {"ok": True}


# ---------------------------------------------------------------- licitações


@app.get("/licitacoes", tags=["licitações"])
def pesquisar(
    u: Usuario,
    q: Annotated[str | None, Query(description='Palavras do objeto. Use "-palavra" para excluir e aspas para frase exata')] = None,
    valor_min: float | None = None,
    valor_max: float | None = None,
    esfera: Annotated[list[str], Query(description="federal, estadual, municipal, distrital")] = [],
    uf: Annotated[list[str], Query(description="Siglas: SP, RJ...")] = [],
    municipio: str | None = None,
    municipio_ibge: str | None = None,
    modalidade: Annotated[list[int], Query(description="Códigos do PNCP (6 = pregão eletrônico...)")] = [],
    srp: Annotated[bool | None, Query(description="true = só registro de preços; false = sem registro de preços")] = None,
    financiamento: Annotated[list[str], Query(description="BID, BIRD, CAF, BNDES, NDB, FONPLATA, AFD, KfW ou 'qualquer'")] = [],
    financiamento_tipo: Annotated[str | None, Query(description="internacional ou nacional")] = None,
    abertura_de: Annotated[str | None, Query(description="Data da sessão a partir de (AAAA-MM-DD)")] = None,
    abertura_ate: Annotated[str | None, Query(description="Data da sessão até (AAAA-MM-DD)")] = None,
    publicado_de: str | None = None,
    orgao: Annotated[str | None, Query(description="Nome ou CNPJ do órgão")] = None,
    fonte: Annotated[list[str], Query(description="pncp, comprasgov, diario, petrobras")] = [],
    estatal: Annotated[bool | None, Query(description="true = só empresas estatais; false = sem estatais")] = None,
    origem: Annotated[list[str], Query(description="proprio, federal, estadual, emprestimo, nao_identificada")] = [],
    segmento: Annotated[list[str], Query(description="obras, saude, alimentacao, ti, limpeza, veiculos…")] = [],
    somente_abertas: bool = True,
    ordem: Annotated[str, Query(description="sessao, -sessao, valor, -valor, publicacao, relevancia")] = "sessao",
    pagina: Annotated[int, Query(ge=1)] = 1,
    por_pagina: Annotated[int, Query(ge=1, le=100)] = 20,
):
    _exige(u, "licitacoes")
    f = busca.Filtros(
        q=q, valor_min=valor_min, valor_max=valor_max, esfera=esfera, uf=uf, municipio=municipio,
        municipio_ibge=municipio_ibge, modalidade=modalidade, srp=srp, financiamento=financiamento,
        financiamento_tipo=financiamento_tipo, abertura_de=abertura_de, abertura_ate=abertura_ate,
        publicado_de=publicado_de, orgao=orgao, fonte=fonte, estatal=estatal, origem=origem, segmento=segmento, somente_abertas=somente_abertas, ordem=ordem,
        pagina=pagina, por_pagina=por_pagina,
    )
    resultado = busca.pesquisar(banco(), f)
    with banco().conexao() as con:
        salvos = {r[0] for r in con.execute("SELECT licitacao_id FROM salvos WHERE usuario_id=?", (_amb(u),))}
    casam = itens.itens_que_casam(banco(), [x["id"] for x in resultado["itens"]], q) if q else {}
    for item in resultado["itens"]:
        item["salvo"] = item["id"] in salvos
        if item["id"] in casam:
            item["itens_encontrados"] = casam[item["id"]]
    return resultado


@app.get("/precos", tags=["licitações"])
def historico_de_precos(u: Usuario, q: str, uf: str | None = None, meses: int = 24):
    """Quanto o governo já pagou por itens parecidos (resultados homologados no PNCP)."""
    _exige(u, "licitacoes")
    if len((q or "").strip()) < 3:
        raise HTTPException(422, "Escreva pelo menos 3 letras do item")
    return itens.precos(banco(), q, uf, max(1, min(meses, 60)))


@app.get("/concorrentes", tags=["licitações"])
def quem_vence(u: Usuario, q: str | None = None, segmento: str | None = None, uf: str | None = None, meses: int = 24):
    """Fornecedores que mais vencem, por item, segmento e estado."""
    _exige(u, "licitacoes")
    return itens.concorrentes(banco(), q, segmento, uf, max(1, min(meses, 60)))


# ---------------------------------------------------------------- acompanhamento e licitações passadas


@app.get("/acompanhamento", tags=["licitações"])
def ver_acompanhamento(id: str, u: Usuario):
    """Movimentações de uma licitação acompanhada (situação, documentos novos, remarcação, resultado)."""
    _exige(u, "licitacoes")
    return acompanhamento.historico(banco(), id)


@app.post("/acompanhamento/verificar", tags=["licitações"])
def verificar_agora(id: str, u: Usuario):
    """Confere agora no PNCP (sem esperar a próxima rodada automática)."""
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        if not con.execute("SELECT 1 FROM salvos WHERE usuario_id=? AND licitacao_id=?", (_amb(u), id)).fetchone():
            raise HTTPException(404, "Essa licitação não está na sua carteira")
    try:
        novos = acompanhamento.verificar(banco(), id)
    except (KeyError, ValueError):
        raise HTTPException(422, "Só dá para acompanhar licitações publicadas no PNCP")
    except Exception as e:
        log.info("Verificação falhou: %s", e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")
    return {"novidades": len(novos), **acompanhamento.historico(banco(), id)}


@app.get("/passadas", tags=["licitações"])
def licitacoes_passadas(u: Usuario, q: str, uf: str | None = None, esfera: str | None = None, pagina: int = 1,
                        ano_de: int | None = None, ano_ate: int | None = None, modalidade: str | None = None,
                        por: str = "objeto"):
    """Licitações já encerradas no Brasil todo (busca do PNCP)."""
    _exige(u, "licitacoes")
    if len((q or "").strip()) < 3:
        raise HTTPException(422, "Escreva pelo menos 3 letras")
    try:
        if por in ("ganhador", "contrato"):
            r = passadas.ganhador(q.strip(), uf, esfera, max(1, min(pagina, 50)), ano_de=ano_de, ano_ate=ano_ate,
                                  por_objeto=por == "contrato")
            ids = ["pncp:" + i["id"] for i in r["itens"]]
            if ids:
                with banco().conexao() as con:
                    ja = {x[0] for x in con.execute(
                        f"SELECT chave_externa FROM contratos WHERE empresa=? AND chave_externa IN ({','.join('?' * len(ids))})",
                        [_chave_empresa(_amb(u)), *ids])}
                for i in r["itens"]:
                    i["importado"] = "pncp:" + i["id"] in ja
            return r
        r = passadas.pesquisar(q.strip(), uf, esfera, max(1, min(pagina, 50)), ano_de=ano_de, ano_ate=ano_ate,
                               modalidade=modalidade)
    except Exception as e:
        log.info("Busca de passadas falhou: %s", e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")
    with banco().conexao() as con:
        salvos = {x[0] for x in con.execute("SELECT licitacao_id FROM salvos WHERE usuario_id=?", (_amb(u),))}
    for i in r["itens"]:
        i["salvo"] = i["id"] in salvos
    return r


@app.post("/passadas/importar-contrato", tags=["contratos"], status_code=201)
def importar_contrato_pncp(dados: dict, u: Usuario):
    """Traz um contrato achado em Licitações passadas para o módulo Contratos."""
    _exige(u, "contratos")
    controle = str(dados.get("id") or "").strip()
    empresa = _emp(u)
    with banco().conexao() as con:
        r = con.execute("SELECT id FROM contratos WHERE empresa=? AND chave_externa=?", (empresa, "pncp:" + controle)).fetchone()
    if r:
        return {"id": r["id"], "ja_existia": True}
    try:
        c = passadas.dados_contrato(controle, dados)
    except ValueError as e:
        raise HTTPException(422, str(e))
    chave = c.pop("chave_externa")
    lic = c.pop("licitacao_id", None)
    c = _limpar_contrato("contratos", {**c, "status": "ativo", "avisar_dias": 90, "licitacao_id": lic})
    cols = ["empresa", "usuario_id", "origem", "chave_externa", *c]
    with banco().escrita() as con:
        cid = con.execute(f"INSERT INTO contratos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                          [empresa, u["uid"], "pncp", chave, *c.values()]).lastrowid
    return {"id": cid, "ja_existia": False}


@app.post("/passadas/apagar-contratos", tags=["contratos"])
def apagar_contratos_pncp(dados: dict, u: Usuario):
    """Tira do módulo Contratos, de uma vez, os contratos do PNCP selecionados em Licitações passadas."""
    _exige(u, "contratos")
    ids = [str(i).strip() for i in (dados.get("ids") or []) if str(i).strip()][:200]
    if not ids:
        return {"apagados": 0}
    empresa = _emp(u)
    chaves = ["pncp:" + i for i in ids]
    with banco().escrita() as con:
        cids = [r[0] for r in con.execute(
            f"SELECT id FROM contratos WHERE empresa=? AND chave_externa IN ({','.join('?' * len(chaves))})",
            [empresa, *chaves])]
        arqs = []
        for cid in cids:
            arqs += _arquivos_do_contrato(con, cid)
            con.execute("DELETE FROM contratos WHERE id=?", (cid,))
    for a in arqs:
        _apagar(a)
    return {"apagados": len(cids)}


@app.get("/passadas/resultado", tags=["licitações"])
def resultado_passada(id: str, u: Usuario):
    """Itens, situação e vencedores de uma licitação encerrada."""
    _exige(u, "licitacoes")
    try:
        return passadas.resultado(banco(), id)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        log.info("Resultado da passada falhou: %s", e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")


class Acompanhar(BaseModel):
    id: str


@app.post("/passadas/acompanhar", tags=["licitações"])
def acompanhar_passada(dados: Acompanhar, u: Usuario):
    """Traz uma licitação que já passou para a carteira, com acompanhamento ligado."""
    _exige(u, "licitacoes")
    try:
        passadas.importar(banco(), dados.id)
    except (ValueError, LookupError) as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        log.info("Importar passada falhou: %s", e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")
    with banco().escrita() as con:
        con.execute("INSERT INTO salvos (usuario_id, licitacao_id, etapa, acompanhar, atualizado_em) VALUES (?, ?, 'analisando', 1, "
                    "datetime('now')) ON CONFLICT(usuario_id, licitacao_id) DO UPDATE SET acompanhar=1", (_amb(u), dados.id))
    try:
        acompanhamento.verificar(banco(), dados.id, avisar=False)
    except Exception as e:
        log.info("Primeira foto da passada falhou: %s", e)
    return {"ok": True}


@app.get("/fornecedores", tags=["licitações"])
def buscar_fornecedores(u: Usuario, q: str):
    """Fornecedores pelo nome (os que o Spy já conhece) ou começo do CNPJ."""
    _exige(u, "licitacoes")
    if len((q or "").strip()) < 3:
        raise HTTPException(422, "Escreva pelo menos 3 letras do nome")
    return fornecedores.buscar_nomes(banco(), q)


@app.get("/fornecedores/{cnpj}", tags=["licitações"])
def raio_x_fornecedor(cnpj: str, u: Usuario, meses: int = 24, atualizar: bool = False):
    """Licitações que o fornecedor venceu e atas de registro de preço dele (Compras.gov.br / PNCP)."""
    _exige(u, "licitacoes")
    try:
        return fornecedores.raio_x(banco(), cnpj, meses, atualizar)
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    except fornecedores.Falha as e:
        raise HTTPException(502, str(e))


@app.get("/perfil", tags=["licitações"])
def ver_perfil(u: Usuario):
    """Perfil de interesse usado nas sugestões (palavras, segmentos, estados e faixa de valor)."""
    _exige(u, "licitacoes")
    return {"perfil": sugestoes.ler(banco(), u["uid"]),
            "segmentos": [{"chave": k, "nome": n} for k, n in segmentos.NOMES.items()]}


@app.put("/perfil", tags=["licitações"])
def salvar_perfil(dados: dict, u: Usuario):
    _exige(u, "licitacoes")
    return {"perfil": sugestoes.gravar(banco(), u["uid"], dados)}


@app.get("/sugestoes", tags=["licitações"])
def licitacoes_sugeridas(u: Usuario, limite: int = 30):
    """Licitações abertas compatíveis com o perfil, com nota de 0 a 100 e os motivos."""
    _exige(u, "licitacoes")
    r = sugestoes.sugerir(banco(), u["uid"], agenda.agora_br().replace(tzinfo=None), max(1, min(limite, 100)))
    with banco().conexao() as con:
        salvos = {x[0] for x in con.execute("SELECT licitacao_id FROM salvos WHERE usuario_id=?", (_amb(u),))}
    for x in r["itens"]:
        x["salvo"] = x["id"] in salvos
    return r


QD_ORDEM = {"relevancia": "relevance", "recentes": "descending_date", "antigas": "ascending_date"}


@app.get("/publicacoes", tags=["licitações"])
def pesquisar_publicacoes(u: Usuario, q: str = "", dias: int = 30, ordem: str = "relevancia", pagina: int = 1):
    """Pesquisa no texto completo dos diários oficiais municipais (Querido Diário), em tempo real."""
    _exige(u, "licitacoes")
    termo = " ".join((q or "").split())[:200]
    if len(termo) < 3:
        raise HTTPException(422, "Escreva pelo menos 3 letras para pesquisar nos diários oficiais")
    dias = max(1, min(int(dias or 30), 3650))
    pagina = max(1, min(int(pagina or 1), 50))
    hoje = date.today()
    qs = {"querystring": termo, "published_since": (hoje - timedelta(days=dias)).isoformat(), "published_until": hoje.isoformat(),
          "excerpt_size": 420, "number_of_excerpts": 3, "pre_tags": "\u27e6", "post_tags": "\u27e7",
          "size": 20, "offset": (pagina - 1) * 20, "sort_by": QD_ORDEM.get(ordem, "relevance")}
    from .fontes import QD
    try:
        dados = pncp._get_json(f"{QD}/gazettes?" + urllib.parse.urlencode(qs), tentativas=2) or {}
    except Exception as e:
        log.info("Querido Diário indisponível: %s", e)
        raise HTTPException(502, "Os diários oficiais não responderam agora. Tente de novo em instantes.")
    itens = []
    for g in dados.get("gazettes") or []:
        trechos = [" ".join(str(t).split()) for t in (g.get("excerpts") or []) if str(t).strip()]
        itens.append({"cidade": g.get("territory_name"), "uf": g.get("state_code"), "data": g.get("date"),
                      "url": g.get("url"), "edicao": g.get("edition"), "extra": bool(g.get("is_extra_edition")),
                      "trechos": trechos[:3]})
    total = int(dados.get("total_gazettes") or 0)
    return {"total": total, "pagina": pagina, "paginas": max(1, -(-min(total, 1000) // 20)), "itens": itens}


@app.get("/licitacoes/opcoes", tags=["licitações"])
def opcoes_de_filtro(u: Usuario):
    """Listas para montar os filtros do site (UFs, modalidades, financiadores...)."""
    _exige(u, "licitacoes")
    pncp_agora = vigia.situacao(banco())[0]
    return {**busca.opcoes(banco()), "atualizado_em": pncp_agora["ultima_ok"], "atualizacao_atrasada": pncp_agora["parada"]}


COLUNAS_CSV = [
    ("objeto", "Objeto"), ("orgao_nome", "Órgão"), ("municipio", "Município"), ("uf", "UF"), ("esfera", "Esfera"),
    ("modalidade", "Modalidade"), ("valor_estimado", "Valor estimado (R$)"), ("data_abertura", "Propostas desde"),
    ("data_sessao", "Abertura"), ("srp", "Registro de preços"), ("financiamento", "Financiamento"),
    ("fonte", "Fonte"), ("link_pncp", "Link PNCP"), ("link_origem", "Link da fonte"), ("id", "Código"),
]


def _csv(itens: list[dict], extras: list[tuple[str, str]] | None = None, nome: str = "licitacoes") -> Response:
    cols = COLUNAS_CSV + (extras or [])
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([c[1] for c in cols])
    for x in itens:
        linha = []
        for k, _ in cols:
            v = x.get(k)
            if isinstance(v, bool):
                v = "Sim" if v else "Não"
            elif isinstance(v, list):
                v = ", ".join(v)
            elif isinstance(v, float):
                v = f"{v:.2f}".replace(".", ",")
            elif k in ("data_sessao", "data_abertura") and v:
                v = f"{v[8:10]}/{v[5:7]}/{v[:4]} {v[11:16]}".strip()
            linha.append("" if v is None else v)
        w.writerow(linha)
    corpo = "\ufeff" + buf.getvalue()  # BOM: o Excel abre com acentos certos
    return Response(corpo, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{nome}.csv"'})


def _filtros_da_url(request: Request) -> dict:
    d: dict = {}
    for k, v in request.query_params.multi_items():
        if k in ("esfera", "uf", "modalidade", "financiamento", "fonte"):
            d.setdefault(k, []).append(v)
        else:
            d[k] = v
    return d


@app.get("/licitacoes/exportar", tags=["licitações"])
def exportar(request: Request, u: Usuario):
    """Planilha (CSV para Excel) com os mesmos filtros da busca, até 5.000 linhas."""
    _exige(u, "licitacoes")
    f = busca.filtros_de_dict(_filtros_da_url(request))
    f.por_pagina, itens = 100, []
    for pag in range(1, 51):
        f.pagina = pag
        r = busca.pesquisar(banco(), f)
        itens += r["itens"]
        if pag >= r["paginas"]:
            break
    return _csv(itens, nome="spy-licitacoes")


def _licitacao(lic_id: str) -> dict:
    lic = busca.obter(banco(), lic_id)
    if not lic:
        raise HTTPException(404, "Licitação não encontrada")
    return lic


# Os IDs do PNCP têm barra (ex.: 12345678000190-1-000045/2026), por isso ":path".
# As rotas mais específicas precisam vir antes da genérica.


@app.get("/licitacoes/{lic_id:path}/edital", tags=["licitações"])
def edital(lic_id: str, u: Usuario):
    """Arquivos do edital (edital, termo de referência, anexos) com link de download."""
    _exige(u, "licitacoes")
    lic = _licitacao(lic_id)
    if lic.get("fonte") and lic["fonte"] != "pncp":
        nomes = {"comprasgov": "Abrir no Compras.gov.br", "diario": "Abrir o diário oficial", "petrobras": "Abrir na Petronect"}
        arquivos = [{"titulo": nomes.get(lic["fonte"], "Abrir na fonte"), "tipo": None, "url": lic.get("link_origem")}] if lic.get("link_origem") else []
        return {"licitacao_id": lic_id, "pagina_pncp": None, "sistema_origem": lic.get("link_origem"), "arquivos": arquivos}
    try:
        arquivos = pncp.arquivos_edital(lic)
    except Exception as e:
        log.warning("Falha ao buscar arquivos no PNCP: %s", e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")
    return {"licitacao_id": lic_id, "pagina_pncp": lic.get("link_pncp"),
            "sistema_origem": lic.get("link_origem"), "arquivos": arquivos}


class Envio(BaseModel):
    contato_ids: list[int] = []
    numeros: list[str] = Field(default=[], description="Números avulsos, ex.: +5511999998888")


@app.post("/licitacoes/{lic_id:path}/enviar", tags=["whatsapp"])
def enviar_whatsapp(lic_id: str, dados: Envio, u: Usuario):
    """Envia a licitação por WhatsApp. Sem a API da Meta configurada, devolve links wa.me para um clique."""
    _exige(u, "contatos")
    lic = _licitacao(lic_id)
    destinos: list[tuple[int | None, str, str]] = []
    if dados.contato_ids:
        with banco().conexao() as con:
            ph = ",".join("?" * len(dados.contato_ids))
            for r in con.execute(
                f"SELECT id, nome, whatsapp FROM contatos WHERE usuario_id=? AND id IN ({ph})",
                [_amb(u), *dados.contato_ids],
            ):
                destinos.append((r["id"], r["nome"], r["whatsapp"]))
    for n in dados.numeros:
        try:
            destinos.append((None, n, whatsapp.normalizar_numero(n)))
        except whatsapp.NumeroInvalido as e:
            raise HTTPException(422, f"{n}: {e}")
    if not destinos:
        raise HTTPException(422, "Escolha pelo menos um contato ou número")

    resultados = []
    for cid, nome, numero in destinos:
        res = whatsapp.enviar(numero, lic)
        resultados.append({"contato_id": cid, "nome": nome, "whatsapp": numero, **res})
    with banco().escrita() as con:
        con.executemany(
            "INSERT INTO envios (contato_id, licitacao_id, status, detalhe) VALUES (?, ?, ?, ?)",
            [(r["contato_id"], lic_id, r["status"], r.get("detalhe") or r.get("id")) for r in resultados],
        )
    return {"modo": "cloud_api" if whatsapp.cloud_api_configurada() else "links", "resultados": resultados}


# ---------------------------------------------------------------- salvos


class NovoSalvo(BaseModel):
    licitacao_id: str
    nota: str | None = None
    etapa: str | None = None


class AtualizaSalvo(BaseModel):
    etapa: str | None = None
    nota: str | None = None
    responsavel: str | None = None
    acompanhar: bool | None = None


def _salvos(uid: int) -> list[dict]:
    with banco().conexao() as con:
        linhas = con.execute(
            "SELECT l.*, s.nota, s.salvo_em, s.etapa, s.responsavel, s.atualizado_em AS etapa_em, s.acompanhar, "
            "(SELECT COUNT(*) FROM acompanhamento_eventos e WHERE e.licitacao_id=s.licitacao_id AND e.tipo<>'inicio') AS n_mov, "
            "(SELECT e.titulo FROM acompanhamento_eventos e WHERE e.licitacao_id=s.licitacao_id AND e.tipo<>'inicio' ORDER BY e.id DESC LIMIT 1) AS ultima_mov, "
            "(SELECT e.quando FROM acompanhamento_eventos e WHERE e.licitacao_id=s.licitacao_id AND e.tipo<>'inicio' ORDER BY e.id DESC LIMIT 1) AS ultima_mov_em, "
            "ck.total AS check_total, json_array_length(ck.marcados) AS check_feitos, "
            "(SELECT COUNT(*) FROM carteira_arquivos a WHERE a.usuario_id=s.usuario_id AND a.licitacao_id=s.licitacao_id) AS n_arquivos, "
            f"(l.data_sessao IS NOT NULL AND l.data_sessao < {AGORA_BR}) AS vencida "
            "FROM salvos s JOIN licitacoes l ON l.id = s.licitacao_id "
            "LEFT JOIN checklists ck ON ck.usuario_id = s.usuario_id AND ck.licitacao_id = s.licitacao_id "
            "WHERE s.usuario_id=? ORDER BY l.data_sessao IS NULL, l.data_sessao",
            (uid,),
        ).fetchall()
        res = {}
        ids = [r["id"] for r in linhas]
        if ids:
            for lid, nome, valor, n in con.execute(
                    f"SELECT licitacao_id, fornecedor_nome, SUM(valor_unitario*COALESCE(quantidade,1)) v, 0 FROM resultados "
                    f"WHERE licitacao_id IN ({','.join('?' * len(ids))}) GROUP BY licitacao_id, COALESCE(fornecedor_cnpj, fornecedor_nome) "
                    f"ORDER BY v DESC", ids):
                if lid in res:
                    res[lid]["outros"] += 1
                else:
                    res[lid] = {"fornecedor": nome, "valor": round(valor or 0, 2), "outros": 0}
    conversa = chat.contagem(banco(), _chave_empresa(uid), [r["id"] for r in linhas])
    saida = []
    for r in linhas:
        x = busca.formatar(dict(r))
        if x["id"] in res:
            x["resultado"] = res[x["id"]]
        x["n_chat"] = conversa.get(x["id"], 0)
        saida.append(x)
    return saida


@app.get("/salvos/exportar", tags=["salvos"])
def exportar_salvos(u: Usuario):
    _exige(u, "licitacoes")
    itens = _salvos(_amb(u))
    for x in itens:
        x["etapa"] = agenda.NOMES_ETAPAS.get(x.get("etapa"), x.get("etapa"))
    return _csv(itens, [("etapa", "Etapa"), ("responsavel", "Responsável"), ("nota", "Anotações")], "spy-funil")


@app.get("/salvos", tags=["salvos"])
def listar_salvos(u: Usuario):
    """Licitações da carteira (as vencidas ficam até o usuário apagar)."""
    _exige(u, "licitacoes")
    return _salvos(_amb(u))


@app.post("/salvos", tags=["salvos"], status_code=201)
def salvar(dados: NovoSalvo, u: Usuario):
    _exige(u, "licitacoes")
    lic = _licitacao(dados.licitacao_id)
    with banco().conexao() as con:
        ja_passou = lic.get("data_sessao") and con.execute(
            f"SELECT ? < {AGORA_BR}", (lic["data_sessao"],)).fetchone()[0]
    if ja_passou:
        raise HTTPException(409, "Essa licitação já aconteceu")
    etapa = dados.etapa if dados.etapa in agenda.ETAPAS else "analisando"
    with banco().escrita() as con:
        con.execute(
            "INSERT INTO salvos (usuario_id, licitacao_id, nota, etapa, atualizado_em) VALUES (?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(usuario_id, licitacao_id) DO UPDATE SET nota=COALESCE(excluded.nota, nota)",
            (_amb(u), dados.licitacao_id, dados.nota, etapa),
        )
    return {"ok": True}


@app.put("/salvos/{lic_id:path}", tags=["salvos"])
def atualizar_salvo(lic_id: str, dados: AtualizaSalvo, u: Usuario):
    """Muda a etapa no funil, a anotação ou o responsável."""
    _exige(u, "licitacoes")
    if dados.etapa is not None and dados.etapa not in agenda.ETAPAS:
        raise HTTPException(422, "Etapa inválida")
    campos, valores = [], []
    for k in ("etapa", "nota", "responsavel"):
        v = getattr(dados, k)
        if v is not None:
            campos.append(f"{k}=?")
            valores.append(v.strip()[:2000] if k != "etapa" else v)
    if dados.acompanhar is not None:
        campos.append("acompanhar=?")
        valores.append(int(dados.acompanhar))
    if not campos:
        return {"ok": True}
    with banco().escrita() as con:
        n = con.execute(f"UPDATE salvos SET {', '.join(campos)}, atualizado_em=datetime('now') "
                        "WHERE usuario_id=? AND licitacao_id=?", [*valores, _amb(u), lic_id]).rowcount
    if not n:
        raise HTTPException(404, "Essa licitação não está nas suas salvas")
    return {"ok": True}


class Remover(BaseModel):
    ids: list[str]


def _apagar_da_carteira(uid: int, ids: list[str]) -> int:
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with banco().conexao() as con:
        caminhos = [r[0] for r in con.execute(
            f"SELECT caminho FROM carteira_arquivos WHERE usuario_id=? AND licitacao_id IN ({ph})", [uid, *ids])]
    with banco().escrita() as con:
        n = con.execute(f"DELETE FROM salvos WHERE usuario_id=? AND licitacao_id IN ({ph})", [uid, *ids]).rowcount
        con.execute(f"DELETE FROM checklists WHERE usuario_id=? AND licitacao_id IN ({ph})", [uid, *ids])
        con.execute(f"DELETE FROM carteira_arquivos WHERE usuario_id=? AND licitacao_id IN ({ph})", [uid, *ids])
    for c in caminhos:
        _apagar(c)
    return n


@app.post("/salvos/remover", tags=["salvos"])
def remover_varias(dados: Remover, u: Usuario):
    """Apaga da carteira várias licitações de uma vez, com os arquivos e o checklist."""
    _exige(u, "licitacoes")
    return {"ok": True, "removidas": _apagar_da_carteira(_amb(u), [str(x) for x in dados.ids][:1000])}


class MudarEtapa(BaseModel):
    ids: list[str]
    etapa: str


@app.post("/salvos/etapa", tags=["salvos"])
def mudar_etapa_varias(dados: MudarEtapa, u: Usuario):
    """Move várias licitações da carteira para a mesma etapa (ex.: todas para "Desisti")."""
    _exige(u, "licitacoes")
    if dados.etapa not in agenda.ETAPAS:
        raise HTTPException(422, "Etapa inválida")
    ids = [str(x) for x in dados.ids][:1000]
    if not ids:
        return {"ok": True, "alteradas": 0}
    ph = ",".join("?" * len(ids))
    with banco().escrita() as con:
        n = con.execute(f"UPDATE salvos SET etapa=?, atualizado_em=datetime('now') WHERE usuario_id=? AND licitacao_id IN ({ph})",
                        [dados.etapa, _amb(u), *ids]).rowcount
    return {"ok": True, "alteradas": n}


# ---------------------------------------------------------------- carteira: boletim e arquivos


@app.get("/carteira/boletim", tags=["salvos"])
def boletim_da_semana(u: Usuario, semana: str | None = None):
    """Aberturas da semana (segunda a domingo) na carteira."""
    _exige(u, "licitacoes")
    try:
        d = date.fromisoformat(semana) if semana else agenda.agora_br().date()
    except ValueError:
        raise HTTPException(422, "Data inválida")
    b = carteira.boletim(banco(), _amb(u), carteira.segunda(d))
    with banco().conexao() as con:
        r = con.execute("SELECT whatsapp FROM usuarios WHERE id=?", (_amb(u),)).fetchone()
    return {**b, "texto": carteira.texto(b), "semanal": carteira.semanal(banco(), _amb(u)),
            "tem_whatsapp": bool(r and r["whatsapp"]), "whatsapp_automatico": whatsapp.cloud_api_configurada()}


@app.get("/carteira/boletins", tags=["salvos"])
def boletins_anteriores(u: Usuario):
    _exige(u, "licitacoes")
    return carteira.historico(banco(), _amb(u))


class Semanal(BaseModel):
    ligado: bool


@app.put("/carteira/boletim/semanal", tags=["salvos"])
def boletim_semanal(dados: Semanal, u: Usuario):
    """Liga ou desliga o envio do boletim toda segunda-feira."""
    _exige(u, "licitacoes")
    return {"ok": True, "semanal": carteira.semanal(banco(), _amb(u), dados.ligado)}


@app.post("/carteira/boletim/enviar", tags=["salvos"])
def enviar_boletim(u: Usuario, semana: str | None = None):
    """Monta o boletim da semana e manda agora no WhatsApp (e no app e e-mail)."""
    _exige(u, "licitacoes")
    try:
        d = date.fromisoformat(semana) if semana else agenda.agora_br().date()
    except ValueError:
        raise HTTPException(422, "Data inválida")
    return carteira.enviar(banco(), _amb(u), carteira.segunda(d))


@app.post("/carteira/boletim/registrar", tags=["salvos"])
def registrar_boletim(u: Usuario):
    """Registra agora o boletim desta semana (e manda o aviso)."""
    _exige(u, "licitacoes")
    return carteira.registrar(banco(), _amb(u), carteira.segunda(agenda.agora_br().date()))


class ArquivoCarteira(BaseModel):
    nome: str
    conteudo: str
    pasta: str = "Outros"


class MudarArquivo(BaseModel):
    nome: str | None = None
    pasta: str | None = None


def _pasta(p: str | None) -> str:
    p = " ".join((p or "").split())[:40]
    return p or "Outros"


@app.get("/carteira/arquivos/{aid}", tags=["salvos"])
def baixar_arquivo_carteira(aid: int, u: Usuario):
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM carteira_arquivos WHERE id=? AND usuario_id=?", (aid, _amb(u))).fetchone()
    if not r or not os.path.exists(r["caminho"]):
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(r["caminho"], filename=r["nome"])


@app.put("/carteira/arquivos/{aid}", tags=["salvos"])
def mudar_arquivo_carteira(aid: int, dados: MudarArquivo, u: Usuario):
    _exige(u, "licitacoes")
    with banco().escrita() as con:
        r = con.execute("SELECT * FROM carteira_arquivos WHERE id=? AND usuario_id=?", (aid, _amb(u))).fetchone()
        if not r:
            raise HTTPException(404, "Arquivo não encontrado")
        nome = re.sub(r"[^\w.\- ()]", "_", dados.nome.strip())[:120] if (dados.nome or "").strip() else r["nome"]
        if os.path.splitext(nome)[1].lower() != os.path.splitext(r["nome"])[1].lower():
            nome += os.path.splitext(r["nome"])[1]
        con.execute("UPDATE carteira_arquivos SET nome=?, pasta=? WHERE id=?",
                    (nome, _pasta(dados.pasta) if dados.pasta is not None else r["pasta"], aid))
    return {"ok": True}


@app.delete("/carteira/arquivos/{aid}", tags=["salvos"])
def apagar_arquivo_carteira(aid: int, u: Usuario):
    _exige(u, "licitacoes")
    with banco().escrita() as con:
        r = con.execute("SELECT caminho FROM carteira_arquivos WHERE id=? AND usuario_id=?", (aid, _amb(u))).fetchone()
        if not r:
            raise HTTPException(404, "Arquivo não encontrado")
        con.execute("DELETE FROM carteira_arquivos WHERE id=?", (aid,))
    _apagar(r["caminho"])
    return {"ok": True}


@app.get("/carteira/{lic_id:path}/arquivos", tags=["salvos"])
def arquivos_da_licitacao(lic_id: str, u: Usuario):
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        lista = [dict(r) for r in con.execute(
            "SELECT id, pasta, nome, tamanho, criado_em FROM carteira_arquivos WHERE usuario_id=? AND licitacao_id=? ORDER BY pasta, nome",
            (_amb(u), lic_id))]
    return {"pastas": carteira.PASTAS, "arquivos": lista}


@app.post("/carteira/{lic_id:path}/arquivos", tags=["salvos"], status_code=201)
def enviar_arquivo_carteira(lic_id: str, arq: ArquivoCarteira, u: Usuario):
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        if not con.execute("SELECT 1 FROM salvos WHERE usuario_id=? AND licitacao_id=?", (_amb(u), lic_id)).fetchone():
            raise HTTPException(404, "Essa licitação não está na sua carteira")
    caminho, nome = _guardar(f"carteira/{u['uid']}", "lic", Arquivo(nome=arq.nome, conteudo=arq.conteudo), TIPOS_DRIVE, 25)
    with banco().escrita() as con:
        aid = con.execute("INSERT INTO carteira_arquivos (usuario_id, licitacao_id, pasta, nome, caminho, tamanho) VALUES (?, ?, ?, ?, ?, ?)",
                          (_amb(u), lic_id, _pasta(arq.pasta), nome, caminho, os.path.getsize(caminho))).lastrowid
    return {"id": aid, "nome": nome, "pasta": _pasta(arq.pasta)}


@app.delete("/salvos/{lic_id:path}", tags=["salvos"])
def remover_salvo(lic_id: str, u: Usuario):
    _exige(u, "licitacoes")
    _apagar_da_carteira(_amb(u), [lic_id])
    return {"ok": True}


# ---------------------------------------------------------------- contatos


class NovoContato(BaseModel):
    nome: str = Field(min_length=1, max_length=120)
    whatsapp: str = Field(description="Com DDI para outros países: +351 912 345 678. Sem DDI = Brasil.")


@app.get("/contatos", tags=["whatsapp"])
def listar_contatos(u: Usuario):
    _exige(u, "contatos")
    with banco().conexao() as con:
        return [dict(r) for r in con.execute(
            "SELECT id, nome, whatsapp, criado_em FROM contatos WHERE usuario_id=? ORDER BY nome", (_amb(u),))]


@app.post("/contatos", tags=["whatsapp"], status_code=201)
def criar_contato(dados: NovoContato, u: Usuario):
    _exige(u, "contatos")
    try:
        numero = whatsapp.normalizar_numero(dados.whatsapp)
    except whatsapp.NumeroInvalido as e:
        raise HTTPException(422, str(e))
    with banco().escrita() as con:
        if con.execute("SELECT 1 FROM contatos WHERE usuario_id=? AND whatsapp=?", (_amb(u), numero)).fetchone():
            raise HTTPException(409, "Esse número já está cadastrado")
        cid = con.execute(
            "INSERT INTO contatos (usuario_id, nome, whatsapp) VALUES (?, ?, ?)",
            (_amb(u), dados.nome.strip(), numero),
        ).lastrowid
    return {"id": cid, "nome": dados.nome.strip(), "whatsapp": numero}


@app.delete("/contatos/{contato_id}", tags=["whatsapp"])
def remover_contato(contato_id: int, u: Usuario):
    _exige(u, "contatos")
    with banco().escrita() as con:
        n = con.execute("DELETE FROM contatos WHERE id=? AND usuario_id=?", (contato_id, _amb(u))).rowcount
    if not n:
        raise HTTPException(404, "Contato não encontrado")
    return {"ok": True}


# ---------------------------------------------------------------- administração


class DadosPessoa(BaseModel):
    nome: str = Field(min_length=3, max_length=120)
    email: str
    cpf: str
    cnpj: str = Field(description="CNPJ da empresa")
    admin: bool = False
    cargo: str | None = None
    modulos: list[str] | None = Field(default=None, description="módulos liberados; vazio/None = todos")
    ativo: bool = True


class NovoUsuario(DadosPessoa):
    senha: str = Field(min_length=8)


def _validar_pessoa(d, uid_atual: int | None = None) -> dict:
    try:
        v = {"nome": " ".join(d.nome.split()), "email": cadastro.email(d.email), "cpf": cadastro.cpf(d.cpf),
             "cnpj": cadastro.cnpj(d.cnpj)}
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    if len(v["nome"]) < 3:
        raise HTTPException(422, "Escreva o nome completo")
    with banco().conexao() as con:
        r = con.execute("SELECT id FROM usuarios WHERE (email=? OR usuario=?) AND id<>?",
                        (v["email"], v["email"], uid_atual or 0)).fetchone()
    if r:
        raise HTTPException(409, "Já existe um usuário com esse e-mail")
    return v


def _preencher_empresa(uid: int, cnpj: str):
    """Se a tela Empresa ainda está vazia, busca razão social e endereço pelo CNPJ (em segundo plano)."""
    def tarefa():
        dados, _ = _empresa(uid)
        if dados.get("razao_social"):
            return
        try:
            achado = cadastro.consultar_cnpj(cnpj)
        except Exception as e:
            log.info("CNPJ %s não consultado: %s", cnpj, e)
            achado = {"cnpj": cadastro.fmt_cnpj(cnpj)}
        novos = {**{k: v for k, v in achado.items() if k in declaracoes.CAMPOS_EMPRESA}, **{k: v for k, v in dados.items() if v}}
        with banco().escrita() as con:
            con.execute("INSERT INTO empresa (usuario_id, dados) VALUES (?, ?) ON CONFLICT(usuario_id) DO UPDATE SET "
                        "dados=excluded.dados, atualizado_em=datetime('now')", (uid, json.dumps(novos, ensure_ascii=False)))
    threading.Thread(target=tarefa, daemon=True).start()


@app.post("/admin/coletar", tags=["administração"], status_code=202)
def coletar_agora(adm: Admin):
    """Dispara uma coleta no PNCP agora (roda em segundo plano)."""
    ag: Agendador = estado["agendador"]
    if ag is None:   # este processo não roda as tarefas de fundo: deixa o pedido para o que roda
        with banco().escrita() as con:
            con.execute("INSERT INTO controle (chave, valor) VALUES ('pedir:coleta', datetime('now')) "
                        "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor")
        return {"ok": True, "mensagem": "Coleta pedida. Começa em até 1 minuto; veja o andamento em /admin/coletas"}
    if ag.coletando.locked():
        return {"ok": False, "mensagem": "Já existe uma coleta em andamento"}
    threading.Thread(target=ag.coletar_agora, daemon=True).start()
    return {"ok": True, "mensagem": "Coleta iniciada. Veja o andamento em /admin/coletas"}


@app.get("/admin/coletas", tags=["administração"])
def historico_coletas(adm: Admin):
    with banco().conexao() as con:
        return [dict(r) for r in con.execute("SELECT * FROM coletas ORDER BY id DESC LIMIT 30")]


@app.get("/admin/coletas/situacao", tags=["administração"])
def situacao_das_fontes(adm: Admin):
    return vigia.situacao(banco())


@app.get("/admin/usuarios", tags=["administração"])
def listar_usuarios(adm: Admin):
    with banco().conexao() as con:
        return [_pessoa(r) for r in con.execute(f"SELECT {CAMPOS_PESSOA} FROM usuarios ORDER BY id")]


@app.get("/admin/empresas", tags=["administração"])
def empresas_e_usuarios(adm: Admin):
    """Visão do master: primeiro as empresas (CNPJ), depois os usuários de cada uma."""
    aj = assinaturas.ajustes(banco())
    hoje = _hoje()
    with banco().conexao() as con:
        pessoas = [r for r in con.execute(f"SELECT {CAMPOS_PESSOA} FROM usuarios ORDER BY gestor DESC, nome, id")]
        assin = {r["cnpj"]: dict(r) for r in con.execute("SELECT * FROM assinantes")}
        grupos: dict = {}
        master, sem = [], []
        for r in pessoas:
            p = _pessoa(r)
            p["modulos"] = _mods(con, r)
            p["todos_modulos"] = len(p["modulos"]) == len(auth.CHAVES_MODULOS)
            if p["admin"]:
                master.append(p)
            elif p.get("cnpj"):
                grupos.setdefault(p["cnpj"], []).append(p)
            else:
                sem.append(p)
    empresas = []
    for cnpj in sorted(set(grupos) | set(assin), key=lambda c: ((assin.get(c) or {}).get("nome_fantasia") or
                                                                 (assin.get(c) or {}).get("razao_social") or c).lower()):
        a = assin.get(cnpj)
        us = grupos.get(cnpj, [])
        empresas.append({
            "cnpj": cnpj, "cnpj_fmt": cadastro.fmt_cnpj(cnpj),
            "nome": (a and (a.get("nome_fantasia") or a.get("razao_social"))) or cadastro.fmt_cnpj(cnpj),
            "situacao": assinaturas.situacao(a, hoje, int(aj["tolerancia"])) if a else None,
            "plano": assinaturas.faixa_da(a, aj)["nome"] if a else None,
            "max_usuarios": assinaturas.limite_usuarios(a, aj) if a else None,
            "modulos": auth.modulos_efetivos({"modulos": None}, a.get("modulos") if a else None),
            "todos_modulos": not (a and a.get("modulos")),
            "usuarios": us, "ativos": sum(1 for x in us if x["ativo"])})
    return {"master": master, "empresas": empresas, "sem_empresa": sem,
            "modulos": [{"chave": k, "nome": n, "descricao": d} for k, n, d in auth.MODULOS]}


class ModulosEmpresa(BaseModel):
    modulos: list[str] | None = None   # None = todos


@app.put("/admin/empresas/{cnpj}/modulos", tags=["administração"])
def modulos_da_empresa(cnpj: str, dados: ModulosEmpresa, adm: Admin):
    """O que a empresa (CNPJ) pode usar. Cada usuário dela só usa o que estiver aqui (e o que o gestor liberar para ele)."""
    c = re.sub(r"\D", "", cnpj)
    if dados.modulos is not None and not [m for m in dados.modulos if m in auth.CHAVES_MODULOS]:
        raise HTTPException(422, "Deixe pelo menos um módulo liberado (ou bloqueie a empresa em Vendas)")
    with banco().escrita() as con:
        if not con.execute("SELECT 1 FROM assinantes WHERE cnpj=?", (c,)).fetchone():
            if not con.execute("SELECT 1 FROM usuarios WHERE cnpj=?", (c,)).fetchone():
                raise HTTPException(404, "Empresa não encontrada")
            con.execute("INSERT INTO assinantes (cnpj, status, origem) VALUES (?, 'cortesia', 'admin')", (c,))
        con.execute("UPDATE assinantes SET modulos=?, atualizado_em=datetime('now') WHERE cnpj=?", (auth.limpar_modulos(dados.modulos), c))
        assinaturas.evento(con, c, "plano", "Módulos da empresa alterados pelo Spy")
    return {"ok": True}


@app.post("/admin/usuarios", tags=["administração"], status_code=201)
def criar_usuario(dados: NovoUsuario, adm: Admin):
    """Cria um acesso. O login é o e-mail."""
    v = _validar_pessoa(dados)
    with banco().escrita() as con:
        uid = con.execute(
            "INSERT INTO usuarios (usuario, senha_hash, admin, nome, email, cpf, cnpj, cargo, modulos, ativo, trocar_senha) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (v["email"], auth.hash_senha(dados.senha), int(dados.admin), v["nome"], v["email"], v["cpf"], v["cnpj"],
             (dados.cargo or "").strip()[:80] or None, auth.limpar_modulos(dados.modulos), int(dados.ativo)),
        ).lastrowid
        if not dados.admin and not con.execute("SELECT 1 FROM usuarios WHERE cnpj=? AND gestor=1 AND admin=0 AND id<>?",
                                                (v["cnpj"], uid)).fetchone():
            con.execute("UPDATE usuarios SET gestor=1 WHERE id=?", (uid,))   # primeiro da empresa cuida da conta
        if not dados.admin:   # empresa nova criada pelo administrador entra como cortesia (sem cobrança)
            con.execute("INSERT OR IGNORE INTO assinantes (cnpj, status, origem, responsavel, email) VALUES (?, 'cortesia', 'admin', ?, ?)",
                        (v["cnpj"], v["nome"], v["email"]))
    _preencher_empresa(uid, v["cnpj"])
    return {"id": uid, "usuario": v["email"], **v, "admin": dados.admin}


@app.put("/admin/usuarios/{uid}", tags=["administração"])
def editar_usuario(uid: int, dados: DadosPessoa, adm: Admin):
    v = _validar_pessoa(dados, uid)
    if uid == adm["uid"] and (not dados.admin or not dados.ativo):
        raise HTTPException(400, "Você não pode tirar o seu próprio acesso de administrador nem se bloquear")
    with banco().escrita() as con:
        r = con.execute("SELECT usuario, email, cnpj, gestor, admin FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not r:
            raise HTTPException(404, "Usuário não encontrado")
        saiu = not r["admin"] and r["cnpj"] and (r["cnpj"] != v["cnpj"] or dados.admin)
        if saiu and r["gestor"]:   # os dados ficam com a empresa antiga, não vão junto com a pessoa
            outro = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 AND id<>? ORDER BY ativo DESC, id LIMIT 1",
                                (r["cnpj"], uid)).fetchone()
            if outro:
                _passar_ambiente(con, uid, outro[0])
                con.execute("UPDATE usuarios SET gestor=1 WHERE id=?", (outro[0],))
        if saiu or (r["admin"] and not dados.admin):
            tem = con.execute("SELECT 1 FROM usuarios WHERE cnpj=? AND admin=0 AND gestor=1 AND id<>?", (v["cnpj"], uid)).fetchone()
            con.execute("UPDATE usuarios SET gestor=? WHERE id=?", (int(not dados.admin and not tem), uid))
        login = v["email"] if (not r["email"] or r["usuario"] == r["email"] or "@" in r["usuario"]) else r["usuario"]
        con.execute("UPDATE usuarios SET nome=?, email=?, cpf=?, cnpj=?, admin=?, usuario=?, cargo=?, modulos=?, ativo=? WHERE id=?",
                    (v["nome"], v["email"], v["cpf"], v["cnpj"], int(dados.admin), login, (dados.cargo or "").strip()[:80] or None,
                     auth.limpar_modulos(dados.modulos), int(dados.ativo), uid))
    _preencher_empresa(uid, v["cnpj"])
    return {"ok": True}


class NovaSenha(BaseModel):
    nova_senha: str = Field(min_length=8)


@app.put("/admin/usuarios/{uid}/senha", tags=["administração"])
def redefinir_senha(uid: int, dados: NovaSenha, adm: Admin):
    with banco().escrita() as con:
        n = con.execute("UPDATE usuarios SET senha_hash=?, trocar_senha=1 WHERE id=?", (auth.hash_senha(dados.nova_senha), uid)).rowcount
    if not n:
        raise HTTPException(404, "Usuário não encontrado")
    return {"ok": True}


class Situacao(BaseModel):
    ativo: bool


@app.put("/admin/usuarios/{uid}/situacao", tags=["administração"])
def bloquear_usuario(uid: int, dados: Situacao, adm: Admin):
    """Bloqueia (ativo=false) ou libera de novo o acesso, sem apagar nada."""
    if uid == adm["uid"]:
        raise HTTPException(400, "Você não pode bloquear a si mesmo")
    with banco().escrita() as con:
        n = con.execute("UPDATE usuarios SET ativo=? WHERE id=?", (int(dados.ativo), uid)).rowcount
    if not n:
        raise HTTPException(404, "Usuário não encontrado")
    return {"ok": True}


@app.delete("/admin/usuarios/{uid}", tags=["administração"])
def remover_usuario(uid: int, adm: Admin):
    if uid == adm["uid"]:
        raise HTTPException(400, "Você não pode remover a si mesmo")
    with banco().escrita() as con:
        r = con.execute("SELECT cnpj, gestor FROM usuarios WHERE id=?", (uid,)).fetchone()
        if r and r["gestor"] and r["cnpj"]:   # não deixa a empresa perder os dados junto com o responsável
            outro = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 AND id<>? ORDER BY ativo DESC, id LIMIT 1",
                                (r["cnpj"], uid)).fetchone()
            if outro:
                _passar_ambiente(con, uid, outro[0])
                con.execute("UPDATE usuarios SET gestor=1 WHERE id=?", (outro[0],))
        n = con.execute("DELETE FROM usuarios WHERE id=?", (uid,)).rowcount
    if not n:
        raise HTTPException(404, "Usuário não encontrado")
    return {"ok": True}


# ---------------------------------------------------------------- venda do Spy: cadastro, assinatura, equipe e cobranças

VERSAO_TERMOS = "2026-12-25"   # data dos termos e da política em vigor: mude junto com os textos
_CADASTROS: dict = {}   # ip -> horários dos últimos cadastros (freio contra robôs)


def _freio_cadastro(ip: str):
    agora = time.time()
    lista = [t for t in _CADASTROS.get(ip, []) if agora - t < 3600]
    if len(lista) >= 5:
        raise HTTPException(429, "Muitos cadastros feitos daqui. Tente de novo mais tarde.")
    lista.append(agora)
    _CADASTROS[ip] = lista


class CadastroEmpresa(BaseModel):
    nome: str = Field(min_length=3, max_length=120)
    email: str
    cpf: str
    cnpj: str
    telefone: str = ""
    senha: str = Field(min_length=8)
    aceite: bool = False


def _completar_assinante(cnpj: str, uid: int | None):
    """Busca a razão social na Receita em segundo plano."""
    def tarefa():
        try:
            achado = cadastro.consultar_cnpj(cnpj)
        except Exception as e:
            log.info("CNPJ %s não consultado: %s", cnpj, e)
            return
        if achado.get("razao_social"):
            with banco().escrita() as con:
                con.execute("UPDATE assinantes SET razao_social=coalesce(razao_social, ?), nome_fantasia=coalesce(nome_fantasia, ?), "
                            "cidade=coalesce(cidade, ?), uf=coalesce(uf, ?) WHERE cnpj=?",
                            (achado["razao_social"], achado.get("nome_fantasia"), achado.get("cidade"), achado.get("uf"), cnpj))
    threading.Thread(target=tarefa, daemon=True).start()
    if uid:
        _preencher_empresa(uid, cnpj)


def _criar_empresa(v: dict, senha: str, telefone: str, origem: str, status: str = "teste",
                   dias_teste: int | None = None, trocar_senha: bool = False, receita: dict | None = None,
                   senha_hash: str | None = None) -> int:
    aj = assinaturas.ajustes(banco())
    cartao = origem == "site" and status == "teste" and assinaturas.cadastro_pede_cartao(aj)   # o teste só começa com o cartão
    with banco().conexao() as con:
        if con.execute("SELECT 1 FROM assinantes WHERE cnpj=?", (v["cnpj"],)).fetchone() or (
                origem == "site" and con.execute("SELECT 1 FROM usuarios WHERE cnpj=? UNION SELECT 1 FROM contratos WHERE empresa=?",
                                                 (v["cnpj"], v["cnpj"])).fetchone()):
            raise HTTPException(409, "Essa empresa já tem conta no Spy. Peça acesso a quem cuida da conta dela.")
    teste = assinaturas.teste_ate(_hoje(), aj["dias_teste"] if dias_teste is None else dias_teste)
    with banco().escrita() as con:
        uid = con.execute(
            "INSERT INTO usuarios (usuario, senha_hash, admin, nome, email, cpf, cnpj, whatsapp, gestor, ativo, trocar_senha) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, 1, 1, ?)",
            (v["email"], senha_hash or auth.hash_senha(senha), v["nome"], v["email"], v["cpf"], v["cnpj"], telefone or None, int(trocar_senha))).lastrowid
        rf = receita or {}
        con.execute("INSERT INTO assinantes (cnpj, email, telefone, responsavel, status, teste_ate, origem, razao_social, nome_fantasia, "
                    "cidade, uf, exige_cartao) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (v["cnpj"], v["email"], telefone or None, v["nome"], status, teste if status == "teste" and not cartao else None, origem,
                     rf.get("razao_social"), rf.get("nome_fantasia"), rf.get("cidade"), rf.get("uf"), int(cartao)))
        if rf:   # já deixa a tela Empresa preenchida com os dados da Receita
            dados_emp = {k: x for k, x in rf.items() if k in declaracoes.CAMPOS_EMPRESA}
            con.execute("INSERT OR IGNORE INTO empresa (usuario_id, dados) VALUES (?, ?)", (uid, json.dumps(dados_emp, ensure_ascii=False)))
        assinaturas.evento(con, v["cnpj"], "cadastro", ("Cadastro pelo site" if origem == "site" else "Cadastrada pelo administrador")
                           + ("; esperando o cartão para começar o teste" if cartao else f"; teste grátis até {teste[8:10]}/{teste[5:7]}/{teste[:4]}" if status == "teste" else f"; situação {status}"))
    _completar_assinante(v["cnpj"], uid)
    return uid


def _telefone(t: str) -> str:
    d = re.sub(r"\D", "", t or "")
    if d and not 10 <= len(d) <= 13:
        raise HTTPException(422, "Telefone inválido. Use DDD + número.")
    return d


@app.get("/publico/plano", tags=["venda"])
def plano_publico():
    """Preço e dias de teste (para a página de entrada)."""
    aj = assinaturas.ajustes(banco())
    return {"valor": aj["valor"], "valor_anual": aj["valor_anual"], "dias_teste": aj["dias_teste"],
            "max_usuarios": aj["max_usuarios"], "planos": assinaturas.planos(aj), "cadastro_aberto": True,
            "pede_cartao": assinaturas.cadastro_pede_cartao(aj)}


_CNPJS_CONSULTADOS: dict = {}   # cnpj -> dados da Receita (do passo 1 do cadastro)
_CONSULTAS: dict = {}


@app.get("/publico/cnpj/{cnpj}", tags=["venda"])
def consultar_cnpj_cadastro(cnpj: str, request: Request):
    """Passo 1 do cadastro: confere o CNPJ, se a empresa já tem conta e busca os dados na Receita."""
    try:
        c = cadastro.cnpj(cnpj)
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    ip = getattr(getattr(request, "client", None), "host", "") or "?"
    agora = time.time()
    lista = [t for t in _CONSULTAS.get(ip, []) if agora - t < 3600]
    if len(lista) >= 40:
        raise HTTPException(429, "Muitas consultas daqui. Tente de novo mais tarde.")
    _CONSULTAS[ip] = lista + [agora]
    with banco().conexao() as con:
        if con.execute("SELECT 1 FROM assinantes WHERE cnpj=?", (c,)).fetchone():
            return {"cnpj": c, "ja_tem_conta": True}
    try:
        d = _CNPJS_CONSULTADOS.get(c) or cadastro.consultar_cnpj(c)
    except Exception as e:
        log.info("CNPJ %s não consultado no cadastro: %s", c, e)
        return {"cnpj": c, "ja_tem_conta": False, "encontrado": False}
    _CNPJS_CONSULTADOS[c] = d
    if len(_CNPJS_CONSULTADOS) > 500:
        _CNPJS_CONSULTADOS.pop(next(iter(_CNPJS_CONSULTADOS)))
    sit = (d.get("situacao") or "").upper()
    return {"cnpj": c, "ja_tem_conta": False, "encontrado": True, "razao_social": d.get("razao_social"),
            "nome_fantasia": d.get("nome_fantasia"), "cidade": d.get("cidade"), "uf": d.get("uf"), "porte": d.get("porte"),
            "situacao": d.get("situacao"), "ativa": not sit or sit == "ATIVA"}


@app.post("/cadastro/empresa", tags=["venda"], status_code=201)
def cadastrar_empresa(dados: CadastroEmpresa, request: Request):
    """Cadastro pelo site: cria a empresa com teste grátis e já entra."""
    if not dados.aceite:
        raise HTTPException(422, "Para criar a conta, aceite os termos de uso e a política de privacidade.")
    _freio_cadastro(protecao.ip_de(request))   # IP verdadeiro (atrás do Caddy, o "client" seria o próprio Caddy)
    v = _validar_pessoa(dados)
    tel = _telefone(dados.telefone)
    rf = _CNPJS_CONSULTADOS.get(v["cnpj"]) or {}
    if rf.get("situacao") and rf["situacao"].upper() != "ATIVA":
        raise HTTPException(422, f"A Receita mostra este CNPJ como {rf['situacao'].lower()}. Só empresas ativas podem criar conta.")
    if assinaturas.ajustes(banco())["valida_email"] and avisos.email_configurado():
        with banco().conexao() as con:   # avisa logo, sem gastar um código
            if con.execute("SELECT 1 FROM assinantes WHERE cnpj=? UNION SELECT 1 FROM usuarios WHERE cnpj=?", (v["cnpj"], v["cnpj"])).fetchone():
                raise HTTPException(409, "Essa empresa já tem conta no Spy. Peça acesso a quem cuida da conta dela.")
        pid = secrets.token_urlsafe(24)
        guardado = {"v": v, "tel": tel, "rf": rf, "senha": auth.hash_senha(dados.senha)}
        with banco().escrita() as con:
            con.execute("DELETE FROM cadastros_pendentes WHERE vence_em < ? OR email=?", (time.time(), v["email"]))
            con.execute("INSERT INTO cadastros_pendentes (id, email, dados, codigo, enviado_em, vence_em) VALUES (?, ?, ?, '', 0, ?)",
                        (pid, v["email"], json.dumps(guardado, ensure_ascii=False), time.time() + 1800))
        _mandar_codigo(pid, v["email"])
        return {"confirmar": pid, "email": v["email"]}
    return _entrar_na_empresa_nova(v, tel, rf, request, senha=dados.senha)


def _entrar_na_empresa_nova(v: dict, tel: str, rf: dict, request, senha: str = "", senha_hash: str | None = None) -> dict:
    uid = _criar_empresa(v, senha, tel, "site", receita=rf, senha_hash=senha_hash)
    with banco().escrita() as con:
        con.execute("INSERT INTO aceites (usuario_id, cnpj, versao, ip) VALUES (?, ?, ?, ?)", (uid, v["cnpj"], VERSAO_TERMOS, protecao.ip_de(request)))
    token = _nova_sessao(uid, False, 24 * 30, request)
    return {"token": token, "usuario": v["nome"], "admin": False, "expira_em_horas": 24 * 30,
            "falta_cartao": assinaturas.cadastro_pede_cartao(assinaturas.ajustes(banco()))}


def _codigo_hash(pid: str, codigo: str) -> str:
    return hmac.new(estado["segredo"].encode(), f"{pid}:{codigo}".encode(), "sha256").hexdigest()


def _mandar_codigo(pid: str, email: str):
    codigo = f"{secrets.randbelow(10**6):06d}"
    with banco().escrita() as con:
        con.execute("UPDATE cadastros_pendentes SET codigo=?, tentativas=0, enviado_em=? WHERE id=?", (_codigo_hash(pid, codigo), time.time(), pid))
    if not avisos.enviar_email(email, f"{codigo} é o seu código do Spy",
                               f"Seu código para criar a conta no Spy é {codigo}.\n\nEle vale por 30 minutos. "
                               "Se você não pediu, ignore este e-mail: nenhuma conta será criada."):
        raise HTTPException(502, "Não foi possível enviar o código para esse e-mail. Confira o endereço e tente de novo.")


class CodigoCadastro(BaseModel):
    confirmar: str
    codigo: str = ""


def _pendente(pid: str):
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM cadastros_pendentes WHERE id=? AND vence_em > ?", (pid, time.time())).fetchone()
    if not r:
        raise HTTPException(410, "Esse código venceu. Faça o cadastro de novo.")
    return r


@app.post("/cadastro/confirmar", tags=["venda"], status_code=201)
def confirmar_cadastro(dados: CodigoCadastro, request: Request):
    """Confere o código do e-mail e só então cria a conta da empresa."""
    r = _pendente(dados.confirmar)
    with banco().escrita() as con:   # conta a tentativa antes de conferir
        ok = con.execute("UPDATE cadastros_pendentes SET tentativas=tentativas+1 WHERE id=? AND tentativas < 5", (r["id"],)).rowcount
    if not ok:
        raise HTTPException(429, "Muitas tentativas. Peça um código novo.")
    if not hmac.compare_digest(_codigo_hash(r["id"], re.sub(r"\D", "", dados.codigo)), r["codigo"]):
        raise HTTPException(422, "Código incorreto. Confira os 6 números do e-mail.")
    g = json.loads(r["dados"])
    with banco().conexao() as con:
        if con.execute("SELECT 1 FROM usuarios WHERE email=? OR usuario=?", (r["email"], r["email"])).fetchone():
            raise HTTPException(409, "Já existe um usuário com esse e-mail")
    saida = _entrar_na_empresa_nova(g["v"], g["tel"], g["rf"], request, senha_hash=g["senha"])
    with banco().escrita() as con:
        con.execute("DELETE FROM cadastros_pendentes WHERE id=?", (r["id"],))
    return saida


@app.post("/cadastro/reenviar", tags=["venda"])
def reenviar_codigo(dados: CodigoCadastro):
    r = _pendente(dados.confirmar)
    if time.time() - r["enviado_em"] < 60:
        raise HTTPException(429, "Espere 1 minuto para pedir outro código.")
    with banco().escrita() as con:
        ok = con.execute("UPDATE cadastros_pendentes SET envios=envios+1 WHERE id=? AND envios < 4", (r["id"],)).rowcount
    if not ok:
        raise HTTPException(429, "Muitos códigos pedidos. Confira a caixa de spam ou faça o cadastro de novo mais tarde.")
    _mandar_codigo(r["id"], r["email"])
    return {"ok": True}


def _gestor(u: dict) -> str:
    """CNPJ da empresa de quem cuida da conta (o administrador do Spy também pode)."""
    if not u.get("cnpj"):
        raise HTTPException(400, "Seu cadastro não tem CNPJ de empresa")
    if not (u.get("gestor") or u.get("adm")):
        raise HTTPException(403, "Só quem cuida da conta da empresa pode fazer isso")
    return u["cnpj"]


@app.get("/assinatura", tags=["venda"])
def minha_assinatura(u: Usuario):
    if not u.get("cnpj"):
        return {"situacao": assinaturas.situacao(None, _hoje()), "empresa": None, "pagamentos": [], "gestor": bool(u.get("gestor"))}
    r = assinaturas.resumo(banco(), u["cnpj"], _hoje())
    r["gestor"] = bool(u.get("gestor") or u.get("adm"))
    if r["empresa"]:
        r["empresa"] = {k: r["empresa"].get(k) for k in ("cnpj", "razao_social", "email", "telefone", "status", "teste_ate", "pago_ate")}
    return r


class EscolhaPlano(BaseModel):
    ciclo: str = "mensal"   # mensal ou anual
    faixa: str | None = None   # plano por quantidade de usuários
    forma: str | None = None   # PIX ou CREDIT_CARD (sem boleto)


@app.post("/assinatura/assinar", tags=["venda"])
def assinar(u: Usuario, dados: EscolhaPlano | None = None):
    """Liga a cobrança (mensal ou anual; Pix ou cartão de crédito) e devolve o link para pagar."""
    cnpj = _gestor(u)
    try:
        return assinaturas.assinar(banco(), cnpj, _hoje(), ciclo=(dados.ciclo if dados else None), faixa=(dados.faixa if dados else None),
                                   forma=(getattr(dados, "forma", None) if dados else None))
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))


@app.post("/assinatura/cancelar", tags=["venda"])
def cancelar_assinatura(u: Usuario):
    cnpj = _gestor(u)
    try:
        assinaturas.cancelar(banco(), cnpj)
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))
    return assinaturas.resumo(banco(), cnpj, _hoje())


@app.post("/assinatura/atualizar", tags=["venda"])
def atualizar_pagamentos(u: Usuario):
    """Confere no Asaas se o pagamento já caiu (sem esperar o aviso automático)."""
    cnpj = _gestor(u)
    try:
        assinaturas.sincronizar(banco(), cnpj, _hoje())
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))
    return assinaturas.resumo(banco(), cnpj, _hoje())


# equipe: quem cuida da conta cria os acessos da própria empresa

class NovoMembro(BaseModel):
    nome: str = Field(min_length=3, max_length=120)
    email: str
    cpf: str
    senha: str = Field(min_length=8)
    cargo: str | None = None
    modulos: list[str] | None = None   # None = tudo o que a empresa tem


@app.get("/equipe", tags=["venda"])
def minha_equipe(u: Usuario):
    cnpj = _gestor(u)
    aj = assinaturas.ajustes(banco())
    with banco().conexao() as con:
        a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        gente = []
        for r in con.execute("SELECT id, nome, email, cargo, gestor, ativo, ultimo_acesso, modulos, admin, cnpj FROM usuarios "
                             "WHERE cnpj=? AND admin=0 ORDER BY gestor DESC, id", (cnpj,)).fetchall():
            g = dict(r)
            g["modulos"] = _mods(con, r)
            g.pop("admin", None); g.pop("cnpj", None)
            gente.append(g)
    emp = auth.modulos_efetivos({"modulos": None}, a["modulos"] if a else None)
    return {"usuarios": gente, "max_usuarios": assinaturas.limite_usuarios(dict(a) if a else None, aj),
            "modulos_empresa": emp, "modulos": [{"chave": k, "nome": n, "descricao": d} for k, n, d in auth.MODULOS if k in emp]}


class ModulosMembro(BaseModel):
    modulos: list[str]


@app.put("/equipe/{uid}/modulos", tags=["venda"])
def modulos_membro(uid: int, dados: ModulosMembro, u: Usuario):
    """Quem cuida da conta escolhe o que cada pessoa da equipe usa, dentro do que a empresa tem liberado."""
    cnpj = _gestor(u)
    _membro(uid, cnpj, u["uid"])
    escolha = [m for m in auth.CHAVES_MODULOS if m in (dados.modulos or [])]
    if not escolha:
        raise HTTPException(422, "Deixe pelo menos um módulo liberado (ou bloqueie o acesso da pessoa)")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET modulos=? WHERE id=?", (auth.limpar_modulos(escolha), uid))
        assinaturas.evento(con, cnpj, "equipe", "Módulos de um usuário alterados")
    return {"ok": True}


@app.post("/equipe", tags=["venda"], status_code=201)
def novo_membro(dados: NovoMembro, u: Usuario):
    cnpj = _gestor(u)
    aj = assinaturas.ajustes(banco())
    with banco().conexao() as con:
        n = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1", (cnpj,)).fetchone()[0]
        a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    lim = assinaturas.limite_usuarios(dict(a) if a else None, aj)
    if n >= lim:
        raise HTTPException(422, f"O seu plano permite até {lim} usuário{'s' if lim > 1 else ''} ativo{'s' if lim > 1 else ''}. "
                                 "Troque de plano em Assinatura ou bloqueie alguém da equipe.")
    v = _validar_pessoa(DadosPessoa(nome=dados.nome, email=dados.email, cpf=dados.cpf, cnpj=cnpj))
    with banco().escrita() as con:
        uid = con.execute(
            "INSERT INTO usuarios (usuario, senha_hash, admin, nome, email, cpf, cnpj, cargo, ativo, trocar_senha, gestor, modulos) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, 1, 1, 0, ?)",
            (v["email"], auth.hash_senha(dados.senha), v["nome"], v["email"], v["cpf"], cnpj,
             (dados.cargo or "").strip()[:80] or None, auth.limpar_modulos(getattr(dados, "modulos", None)))).lastrowid
        assinaturas.evento(con, cnpj, "equipe", f"Acesso criado para {v['nome']}")
    return {"id": uid}


def _membro(uid: int, cnpj: str, eu_id: int):
    if uid == eu_id:
        raise HTTPException(400, "Você não pode mudar o seu próprio acesso por aqui")
    with banco().conexao() as con:
        r = con.execute("SELECT id, nome FROM usuarios WHERE id=? AND cnpj=? AND admin=0", (uid, cnpj)).fetchone()
    if not r:
        raise HTTPException(404, "Pessoa não encontrada na sua empresa")
    return r


@app.put("/equipe/{uid}/situacao", tags=["venda"])
def situacao_membro(uid: int, dados: Situacao, u: Usuario):
    cnpj = _gestor(u)
    _membro(uid, cnpj, u["uid"])
    if dados.ativo:
        with banco().conexao() as con:
            n = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1", (cnpj,)).fetchone()[0]
            a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        lim = assinaturas.limite_usuarios(dict(a) if a else None, assinaturas.ajustes(banco()))
        if n >= lim:
            raise HTTPException(422, f"O seu plano permite até {lim} usuários ativos. Troque de plano em Assinatura.")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET ativo=? WHERE id=?", (int(dados.ativo), uid))
    return {"ok": True}


@app.put("/equipe/{uid}/senha", tags=["venda"])
def senha_membro(uid: int, dados: NovaSenha, u: Usuario):
    cnpj = _gestor(u)
    _membro(uid, cnpj, u["uid"])
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET senha_hash=?, trocar_senha=1 WHERE id=?", (auth.hash_senha(dados.nova_senha), uid))
    return {"ok": True}


@app.put("/equipe/{uid}/responsavel", tags=["venda"])
def passar_responsavel(uid: int, u: Usuario):
    """Passa a conta da empresa (assinatura, equipe e dados) para outra pessoa da equipe."""
    cnpj = _gestor(u)
    r = _membro(uid, cnpj, u["uid"])
    dono = _amb(u)
    with banco().escrita() as con:
        _passar_ambiente(con, dono, uid)
        con.execute("UPDATE usuarios SET gestor=0 WHERE cnpj=? AND admin=0", (cnpj,))
        con.execute("UPDATE usuarios SET gestor=1, ativo=1 WHERE id=?", (uid,))
        assinaturas.evento(con, cnpj, "equipe", f"Conta da empresa passada para {r['nome']}")
    return {"ok": True}


@app.delete("/equipe/{uid}", tags=["venda"])
def remover_membro(uid: int, u: Usuario):
    cnpj = _gestor(u)
    r = _membro(uid, cnpj, u["uid"])
    with banco().escrita() as con:
        con.execute("DELETE FROM usuarios WHERE id=?", (uid,))
        assinaturas.evento(con, cnpj, "equipe", f"Acesso removido: {r['nome']}")
    return {"ok": True}


# chat interno da empresa: canal geral e um canal por licitação (mensagens de até 140 caracteres)

def _canal(canal: str) -> str:
    c = (canal or "").strip()
    if c == "geral":
        return c
    if not re.fullmatch(r"[\w./-]{5,80}", c):
        raise HTTPException(422, "Canal inválido")
    return c


@app.get("/chat/canais", tags=["chat"])
def canais_do_chat(u: Usuario, ocultos: bool = False):
    emp = _emp(u)
    return {"canais": chat.canais(banco(), emp, u["uid"], ocultos=ocultos), "limite": chat.LIMITE,
            "n_ocultos": 0 if ocultos else len(chat.canais(banco(), emp, u["uid"], ocultos=True)),
            "pode_apagar": bool(u.get("gestor") or u.get("adm"))}


@app.get("/chat/nao-lidas", tags=["chat"])
def chat_nao_lidas(u: Usuario):
    return {"nao_lidas": chat.nao_lidas(banco(), _emp(u), u["uid"])}


@app.get("/chat/mensagens", tags=["chat"])
def mensagens_do_chat(u: Usuario, canal: str = "geral", depois: int = 0, antes: int = 0):
    c, emp = _canal(canal), _emp(u)
    l = chat.mensagens(banco(), emp, c, u["uid"], depois=max(0, depois), antes=max(0, antes))
    chat.marcar_lido(banco(), emp, c, u["uid"])
    titulo, aconteceu = "Geral da equipe", False
    if c != "geral":
        with banco().conexao() as con:
            r = con.execute(f"SELECT objeto, orgao_nome, (data_sessao IS NOT NULL AND data_sessao < {AGORA_BR}) AS passou "
                            "FROM licitacoes WHERE id=?", (c,)).fetchone()
        titulo = r["objeto"] if r else "Licitação " + c
        aconteceu = bool(r and r["passou"])
    return {"canal": c, "titulo": titulo, "mensagens": l, "limite": chat.LIMITE, "aconteceu": aconteceu}


class ApagarCanais(BaseModel):
    canais: list[str]


@app.post("/chat/canais/ocultar", tags=["chat"])
def ocultar_canais(dados: ApagarCanais, u: Usuario):
    """Esconde canais só da sua lista (voltam se chegar mensagem nova)."""
    return {"ocultos": chat.ocultar_canais(banco(), _emp(u), [_canal(c) for c in dados.canais], u["uid"])}


@app.post("/chat/canais/mostrar", tags=["chat"])
def mostrar_canais(dados: ApagarCanais, u: Usuario):
    return {"mostrados": chat.mostrar_canais(banco(), _emp(u), [_canal(c) for c in dados.canais], u["uid"])}


@app.post("/chat/canais/apagar", tags=["chat"])
def apagar_canais(dados: ApagarCanais, u: Usuario):
    """Apaga a conversa inteira dos canais para toda a equipe. Só quem cuida da conta."""
    if not (u.get("gestor") or u.get("adm")):
        raise HTTPException(403, "Só o gestor da conta apaga conversas. Você pode ocultar da sua lista.")
    return {"apagados": chat.apagar_canais(banco(), _emp(u), [_canal(c) for c in dados.canais])}


class MensagemChat(BaseModel):
    canal: str = "geral"
    texto: str


@app.post("/chat/mensagens", tags=["chat"], status_code=201)
def enviar_mensagem(dados: MensagemChat, u: Usuario):
    c, emp = _canal(dados.canal), _emp(u)
    if c != "geral":
        with banco().conexao() as con:
            existe = con.execute("SELECT 1 FROM licitacoes WHERE id=?", (c,)).fetchone() or \
                con.execute("SELECT 1 FROM chat_mensagens WHERE empresa=? AND canal=? LIMIT 1", (emp, c)).fetchone()
        if not existe:
            raise HTTPException(404, "Licitação não encontrada")
    with banco().conexao() as con:
        r = con.execute("SELECT nome, email, usuario FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    autor = (r["nome"] or r["email"] or r["usuario"]) if r else "?"
    try:
        return chat.enviar(banco(), emp, c, u["uid"], autor, dados.texto)
    except chat.Invalida as e:
        raise HTTPException(422, str(e))


class ApagarMensagens(BaseModel):
    ids: list[int]


@app.post("/chat/mensagens/apagar", tags=["chat"])
def apagar_mensagens(dados: ApagarMensagens, u: Usuario):
    ok = chat.apagar_varias(banco(), _emp(u), dados.ids, u["uid"], bool(u.get("gestor") or u.get("adm")))
    return {"ok": True, "apagadas": ok}


@app.delete("/chat/mensagens/{mid}", tags=["chat"])
def apagar_mensagem(mid: int, u: Usuario):
    if not chat.apagar(banco(), _emp(u), mid, u["uid"], bool(u.get("gestor") or u.get("adm"))):
        raise HTTPException(404, "Mensagem não encontrada ou de outra pessoa")
    return {"ok": True}


# aviso automático do Asaas (Asaas › Integrações › Webhooks, com o token de autenticação mostrado no Spy)

@app.post("/asaas/webhook", tags=["venda"], include_in_schema=False)
def aviso_asaas(dados: dict, asaas_access_token: Annotated[str | None, Header()] = None):
    certo = assinaturas.ajustes(banco()).get("webhook_token") or ""
    if not certo or not secrets.compare_digest(str(asaas_access_token or ""), certo):
        raise HTTPException(401, "Token do aviso inválido")
    try:
        return assinaturas.webhook(banco(), dados, _hoje())
    except Exception:
        log.exception("Aviso do Asaas falhou")
        raise HTTPException(500, "Falha ao processar o aviso")


# painel de vendas do dono do Spy

@app.get("/admin/vendas", tags=["venda"])
def painel_vendas(adm: Admin):
    p = assinaturas.painel(banco(), _hoje())
    aj = assinaturas.ajustes(banco())
    p["ajustes"] = {k: aj[k] for k in assinaturas.PADRAO}
    p["faixas"] = assinaturas.planos(aj)["faixas"]
    p["faixas_configuradas"] = bool(aj.get("faixas"))
    p["webhook_url"] = (config.SITE_URL or "https://spylicita.com.br") + "/asaas/webhook"
    p["webhook_token"] = aj.get("webhook_token")
    p["asaas_ligado"] = assinaturas.configurado()
    p["nota_pronta"] = assinaturas.nota_configurada(aj)
    p["email_ligado"] = avisos.email_configurado()
    p["pede_cartao"] = assinaturas.cadastro_pede_cartao(aj)
    return p


@app.put("/admin/vendas/ajustes", tags=["venda"])
def ajustes_vendas(dados: dict, adm: Admin):
    try:
        return assinaturas.salvar_ajustes(banco(), dados)
    except assinaturas.ErroCobranca as e:
        raise HTTPException(422, str(e))


@app.post("/admin/vendas/testar", tags=["venda"])
def testar_asaas(adm: Admin):
    """Confere se a chave do Asaas funciona (lê o saldo da conta)."""
    try:
        r = assinaturas.chamar(assinaturas.ajustes(banco()), "GET", "/finance/balance")
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))
    with banco().conexao() as con:
        eu = con.execute("SELECT email FROM usuarios WHERE id=?", (adm["uid"],)).fetchone()
    webhook, erro = None, None
    try:
        webhook = assinaturas.ligar_avisos(banco(), (config.SITE_URL or "https://spylicita.com.br") + "/asaas/webhook",
                                           (eu and eu["email"]) or config.SMTP_USUARIO)
    except assinaturas.ErroCobranca as e:
        erro = str(e)
    return {"ok": True, "saldo": r.get("balance"), "webhook": webhook, "webhook_erro": erro}


@app.post("/admin/email/testar", tags=["administração"])
def testar_email(adm: Admin):
    """Manda um e-mail de teste para o administrador."""
    if not avisos.email_configurado():
        raise HTTPException(422, "Preencha o servidor, o e-mail e a senha primeiro.")
    with banco().conexao() as con:
        eu = con.execute("SELECT email FROM usuarios WHERE id=?", (adm["uid"],)).fetchone()
    if not (eu and eu["email"]):
        raise HTTPException(422, "Cadastre o seu e-mail em Minha conta para receber o teste.")
    if not avisos.enviar_email(eu["email"], "Teste do e-mail do Spy", "Se você recebeu esta mensagem, o e-mail do Spy está funcionando."):
        raise HTTPException(502, "O e-mail não saiu. Confira o servidor, o endereço e a senha da caixa.")
    return {"ok": True, "email": eu["email"]}


class NovaEmpresa(BaseModel):
    nome: str = Field(min_length=3, max_length=120, description="responsável")
    email: str
    cpf: str
    cnpj: str
    telefone: str = ""
    senha: str = Field(min_length=8, description="senha provisória (a pessoa troca no 1º acesso)")
    status: str = "teste"          # teste, cortesia
    dias_teste: int | None = None


@app.post("/admin/vendas/empresas", tags=["venda"], status_code=201)
def cadastrar_empresa_admin(dados: NovaEmpresa, adm: Admin):
    if dados.status not in ("teste", "cortesia"):
        raise HTTPException(422, "Situação inicial deve ser teste ou cortesia")
    v = _validar_pessoa(dados)
    uid = _criar_empresa(v, dados.senha, _telefone(dados.telefone), "admin", dados.status, dados.dias_teste, trocar_senha=True)
    return {"id": uid, "cnpj": v["cnpj"]}


def _cnpj_cliente(cnpj: str) -> str:
    c = re.sub(r"\D", "", cnpj or "")
    with banco().conexao() as con:
        if not con.execute("SELECT 1 FROM assinantes WHERE cnpj=?", (c,)).fetchone():
            raise HTTPException(404, "Empresa não encontrada")
    return c


@app.get("/admin/vendas/empresas/{cnpj}", tags=["venda"])
def detalhe_cliente(cnpj: str, adm: Admin):
    return assinaturas.detalhe(banco(), _cnpj_cliente(cnpj), _hoje())


class EdicaoCliente(BaseModel):
    razao_social: str | None = None
    email: str | None = None
    telefone: str | None = None
    status: str | None = None          # teste, ativa, cortesia, bloqueada, cancelada
    teste_ate: str | None = None
    pago_ate: str | None = None
    valor: float | None = None         # 0 = preço do plano
    observacoes: str | None = None
    faixa: str | None = None           # plano por quantidade de usuários


@app.put("/admin/vendas/empresas/{cnpj}", tags=["venda"])
def editar_cliente(cnpj: str, dados: EdicaoCliente, adm: Admin):
    c = _cnpj_cliente(cnpj)
    campos, valores, log_txt = [], [], []
    if dados.status is not None:
        if dados.status not in ("teste", "ativa", "cortesia", "bloqueada", "cancelada"):
            raise HTTPException(422, "Situação inválida")
        campos.append("status=?"); valores.append(dados.status); log_txt.append(f"situação: {dados.status}")
    for k in ("teste_ate", "pago_ate"):
        v = getattr(dados, k)
        if v is not None:
            if v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                raise HTTPException(422, "Use datas no formato AAAA-MM-DD")
            campos.append(f"{k}=?"); valores.append(v or None); log_txt.append(f"{k.replace('_', ' ')}: {v or 'vazio'}")
    if dados.valor is not None:
        if dados.valor < 0:
            raise HTTPException(422, "Valor inválido")
        campos.append("valor=?"); valores.append(dados.valor or None); log_txt.append(f"preço próprio: {dados.valor or 'do plano'}")
    if dados.email is not None:
        e = cadastro.email(dados.email) if dados.email.strip() else None
        campos.append("email=?"); valores.append(e)
    for k in ("razao_social", "observacoes"):
        v = getattr(dados, k)
        if v is not None:
            campos.append(f"{k}=?"); valores.append(v.strip()[:2000] or None)
    if dados.telefone is not None:
        campos.append("telefone=?"); valores.append(_telefone(dados.telefone) or None)
    if dados.faixa:
        fs = {f["id"]: f for f in assinaturas.faixas(assinaturas.ajustes(banco()))}
        if dados.faixa not in fs:
            raise HTTPException(422, "Plano não encontrado")
        with banco().conexao() as con:
            atual = dict(con.execute("SELECT faixa, ciclo, asaas_assinatura, status FROM assinantes WHERE cnpj=?", (c,)).fetchone())
        if atual["faixa"] != dados.faixa:
            if atual["asaas_assinatura"] and atual["status"] != "cancelada":   # assinatura ativa: muda o valor no Asaas também
                try:
                    assinaturas.assinar(banco(), c, _hoje(), ciclo=atual["ciclo"], faixa=dados.faixa)
                except assinaturas.ErroCobranca as e:
                    raise HTTPException(422, str(e))
            else:
                campos.append("faixa=?"); valores.append(dados.faixa); log_txt.append(f"plano: {fs[dados.faixa]['nome']}")
    if campos:
        with banco().escrita() as con:
            con.execute(f"UPDATE assinantes SET {', '.join(campos)}, atualizado_em=datetime('now') WHERE cnpj=?", [*valores, c])
            if log_txt:
                assinaturas.evento(con, c, "ajuste", "Alterado pelo administrador: " + "; ".join(log_txt))
    return assinaturas.detalhe(banco(), c, _hoje())


class Avulsa(BaseModel):
    valor: float
    vencimento: str
    descricao: str = ""
    meses: int = 0   # meses de acesso que a cobrança libera quando for paga (0 = só cobra)


@app.post("/admin/vendas/empresas/{cnpj}/cobranca", tags=["venda"])
def cobranca_avulsa(cnpj: str, dados: Avulsa, adm: Admin):
    c = _cnpj_cliente(cnpj)
    try:
        venc = date.fromisoformat(dados.vencimento)
    except ValueError:
        raise HTTPException(422, "Vencimento inválido")
    try:
        return assinaturas.cobranca_avulsa(banco(), c, dados.valor, venc, dados.descricao, meses=max(0, min(dados.meses, 36)))
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))


@app.post("/admin/vendas/empresas/{cnpj}/assinar", tags=["venda"])
def assinar_pelo_admin(cnpj: str, adm: Admin, dados: EscolhaPlano | None = None):
    """Liga a cobrança da empresa (mensal ou anual) e devolve o link para mandar ao cliente."""
    try:
        return assinaturas.assinar(banco(), _cnpj_cliente(cnpj), _hoje(), ciclo=(dados.ciclo if dados else None),
                                   faixa=(dados.faixa if dados else None), forma=(getattr(dados, "forma", None) if dados else None))
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))


@app.post("/admin/vendas/empresas/{cnpj}/cancelar", tags=["venda"])
def cancelar_pelo_admin(cnpj: str, adm: Admin):
    c = _cnpj_cliente(cnpj)
    try:
        assinaturas.cancelar(banco(), c)
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))
    return assinaturas.detalhe(banco(), c, _hoje())


@app.post("/admin/vendas/empresas/{cnpj}/sincronizar", tags=["venda"])
def sincronizar_cliente(cnpj: str, adm: Admin):
    c = _cnpj_cliente(cnpj)
    try:
        assinaturas.sincronizar(banco(), c, _hoje())
    except assinaturas.ErroCobranca as e:
        raise HTTPException(502, str(e))
    return assinaturas.detalhe(banco(), c, _hoje())


class PagamentoManual(BaseModel):
    valor: float
    meses: int = 1
    descricao: str = ""


@app.post("/admin/vendas/empresas/{cnpj}/pagamento-manual", tags=["venda"])
def pagamento_manual(cnpj: str, dados: PagamentoManual, adm: Admin):
    """Pagamento recebido por fora do Asaas (Pix direto, dinheiro): libera os meses pagos."""
    c = _cnpj_cliente(cnpj)
    if dados.valor < 0 or not 1 <= dados.meses <= 24:
        raise HTTPException(422, "Valor ou quantidade de meses inválidos")
    hoje = _hoje()
    with banco().escrita() as con:
        ate = assinaturas.aplicar_pagamento(con, c, None, hoje, dados.meses)
        con.execute("INSERT INTO pagamentos (id, cnpj, valor, vencimento, pago_em, status, forma, descricao) "
                    "VALUES (?, ?, ?, ?, ?, 'RECEIVED_IN_CASH', 'MANUAL', ?)",
                    (f"manual-{secrets.token_hex(6)}", c, dados.valor, hoje.isoformat(), hoje.isoformat(),
                     dados.descricao or f"{dados.meses} mês(es) pago(s) por fora"))
        assinaturas.evento(con, c, "pago", f"Pagamento de R$ {dados.valor:.2f} registrado à mão; acesso até {ate.strftime('%d/%m/%Y')}")
    return assinaturas.detalhe(banco(), c, hoje)


@app.post("/admin/vendas/pagamentos/{pid}/nota", tags=["venda"])
def emitir_nota(pid: str, adm: Admin):
    try:
        return assinaturas.emitir_nota(banco(), pid)
    except assinaturas.ErroCobranca as e:
        raise HTTPException(422, str(e))


@app.get("/admin/vendas/periodo", tags=["venda"])
def vendas_por_periodo(adm: Admin, periodo: str = "dia"):
    """Vendas por dia (30 dias), semana (12 semanas) ou mês (12 meses)."""
    try:
        return vendas.relatorio(banco(), _hoje(), periodo)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/admin/vendas/periodo/exportar", tags=["venda"])
def exportar_vendas(adm: Admin, periodo: str = "dia"):
    r = vendas_por_periodo(adm, periodo)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Início", "Período", "Recebido (R$)", "Pagamentos", "Valor médio (R$)", "Cadastros", "Cartões cadastrados",
                "Novos pagantes", "Cancelamentos", "Estornos"])
    for x in r["linhas"]:
        w.writerow([x["inicio"], x["rotulo"], f"{x['recebido']:.2f}".replace(".", ","), x["pagamentos"], f"{x['ticket']:.2f}".replace(".", ","),
                    x["cadastros"], x["testes"], x["novos"], x["cancelamentos"], x["estornos"]])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="vendas-spy-{periodo}.csv"'})


@app.get("/admin/vendas/exportar", tags=["venda"])
def exportar_clientes(adm: Admin):
    p = assinaturas.painel(banco(), _hoje())
    linhas = [{"cnpj": cadastro.fmt_cnpj(e["cnpj"]), "empresa": e.get("razao_social") or "", "responsavel": e.get("dono_nome") or e.get("responsavel") or "",
               "email": e.get("email") or "", "telefone": e.get("telefone") or "", "situacao": e["situacao"]["rotulo"],
               "teste_ate": e.get("teste_ate") or "", "pago_ate": e.get("pago_ate") or "", "valor": e["valor_efetivo"],
               "usuarios": e["usuarios"], "cadastro": (e.get("criado_em") or "")[:10]} for e in p["empresas"]]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["CNPJ", "Empresa", "Responsável", "E-mail", "Telefone", "Situação", "Teste até", "Pago até", "Valor mensal",
                "Usuários", "Cadastro"])
    for x in linhas:
        w.writerow([*list(x.values())[:8], f"{x['valor']:.2f}".replace(".", ","), x["usuarios"], x["cadastro"]])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="clientes-spy.csv"'})


# ---------------------------------------------------------------- minha conta


class Conta(BaseModel):
    email: str | None = None
    whatsapp: str | None = None
    nome: str | None = None
    cpf: str | None = None
    cnpj: str | None = None


@app.get("/conta", tags=["conta"])
def minha_conta(u: Usuario):
    with banco().conexao() as con:
        r = con.execute(f"SELECT {CAMPOS_PESSOA}, whatsapp FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    with banco().conexao() as con:
        extra = con.execute("SELECT totp_ativo, COALESCE(resumo_diario,1) resumo_diario FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    return {**_pessoa(r), "dois_fatores": bool(extra["totp_ativo"]), "resumo_diario": bool(extra["resumo_diario"]),
            "whatsapp_automatico": whatsapp.cloud_api_configurada(),
            "email_configurado": avisos.email_configurado(), "ia_configurada": ia.configurada()}


@app.put("/conta", tags=["conta"])
def atualizar_conta(dados: Conta, u: Usuario):
    email = (dados.email or "").strip() or None
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "E-mail inválido")
    numero = None
    if (dados.whatsapp or "").strip():
        try:
            numero = whatsapp.normalizar_numero(dados.whatsapp)
        except whatsapp.NumeroInvalido as e:
            raise HTTPException(422, str(e))
    with banco().conexao() as con:
        atual = dict(con.execute("SELECT usuario, nome, email, cpf, cnpj FROM usuarios WHERE id=?", (u["uid"],)).fetchone())
    novo = {"nome": atual["nome"], "cpf": atual["cpf"], "cnpj": atual["cnpj"]}
    try:
        if email:
            email = cadastro.email(email)
        elif atual["email"]:
            raise HTTPException(422, "O e-mail é o seu login: não pode ficar em branco")
        if dados.nome is not None:
            novo["nome"] = " ".join(dados.nome.split()) or None
        if dados.cpf is not None:
            novo["cpf"] = cadastro.cpf(dados.cpf) if cadastro.digitos(dados.cpf) else None
        if dados.cnpj is not None:
            novo["cnpj"] = cadastro.cnpj(dados.cnpj) if cadastro.digitos(dados.cnpj) else None
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    if novo["cnpj"] != atual["cnpj"] and not u.get("adm"):
        # o CNPJ define de qual empresa são os dados que a pessoa vê: ninguém troca o próprio
        if atual["cnpj"]:
            raise HTTPException(403, "O CNPJ da empresa não pode ser trocado por aqui. Fale com o administrador do Spy.")
        with banco().conexao() as con:
            if con.execute("SELECT 1 FROM usuarios WHERE cnpj=? AND id<>? UNION SELECT 1 FROM assinantes WHERE cnpj=? "
                           "UNION SELECT 1 FROM contratos WHERE empresa=?", (novo["cnpj"], u["uid"], novo["cnpj"], novo["cnpj"])).fetchone():
                raise HTTPException(409, "Essa empresa já está no Spy. Peça acesso a quem cuida da conta dela.")
    if email:
        with banco().conexao() as con:
            if con.execute("SELECT 1 FROM usuarios WHERE (email=? OR usuario=?) AND id<>?", (email, email, u["uid"])).fetchone():
                raise HTTPException(409, "Esse e-mail já é usado por outro usuário")
    login = email if email and (not atual["email"] or atual["usuario"] == atual["email"] or "@" in atual["usuario"]) \
        else atual["usuario"]
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET email=?, whatsapp=?, nome=?, cpf=?, cnpj=?, usuario=? WHERE id=?",
                    (email, numero, novo["nome"], novo["cpf"], novo["cnpj"], login, u["uid"]))
    if novo["cnpj"] and novo["cnpj"] != atual["cnpj"]:
        _preencher_empresa(u["uid"], novo["cnpj"])
    return {"ok": True, "email": email, "whatsapp": numero, **novo}


class Preferencias(BaseModel):
    resumo_diario: bool


@app.put("/conta/preferencias", tags=["conta"])
def preferencias(dados: Preferencias, u: Usuario):
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET resumo_diario=? WHERE id=?", (1 if dados.resumo_diario else 0, u["uid"]))
    return {"ok": True, "resumo_diario": dados.resumo_diario}


@app.get("/conta/resumo", tags=["conta"])
def previa_do_resumo(u: Usuario):
    """Como fica o resumo diário de hoje (sem enviar)."""
    r = resumo.montar(banco(), u["uid"])
    return r or {"titulo": "Resumo do Spy", "texto": "Hoje não há novidades para você. Configure seu perfil em “Para você” para receber sugestões.",
                 "contagem": {}}


@app.post("/conta/resumo/enviar", tags=["conta"])
def enviar_resumo_agora(u: Usuario):
    r = resumo.montar(banco(), u["uid"])
    if not r:
        raise HTTPException(404, "Hoje não há novidades para mandar")
    return avisos.avisar(banco(), u["uid"], r["titulo"], r["texto"])


class Codigo2FA(BaseModel):
    codigo: str


@app.post("/conta/2fa/iniciar", tags=["conta"])
def iniciar_2fa(u: Usuario):
    """Gera a chave para o aplicativo autenticador. Só passa a valer depois de confirmar um código."""
    with banco().conexao() as con:
        r = con.execute("SELECT email, usuario, totp_ativo FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if r["totp_ativo"]:
        raise HTTPException(409, "A verificação em duas etapas já está ligada")
    segredo = auth.novo_segredo_2fa()
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET totp_segredo=? WHERE id=?", (segredo, u["uid"]))
    uri = auth.uri_2fa(segredo, r["email"] or r["usuario"])
    return {"segredo": segredo, "uri": uri, "qr_svg": auth.qr_svg(uri)}


@app.post("/conta/2fa/ativar", tags=["conta"])
def ativar_2fa(dados: Codigo2FA, u: Usuario):
    with banco().conexao() as con:
        r = con.execute("SELECT totp_segredo FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if not auth.conferir_2fa(r["totp_segredo"], dados.codigo):
        raise HTTPException(400, "Código inválido. Confira se a hora do celular está certa e tente o código novo.")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET totp_ativo=1 WHERE id=?", (u["uid"],))
    return {"ok": True}


@app.post("/conta/2fa/desativar", tags=["conta"])
def desativar_2fa(dados: Codigo2FA, u: Usuario):
    with banco().conexao() as con:
        r = con.execute("SELECT totp_segredo, totp_ativo FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    if r["totp_ativo"] and not auth.conferir_2fa(r["totp_segredo"], dados.codigo):
        raise HTTPException(400, "Código inválido")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET totp_ativo=0, totp_segredo=NULL WHERE id=?", (u["uid"],))
    return {"ok": True}


@app.post("/admin/usuarios/{uid}/desligar-2fa", tags=["administração"])
def admin_desligar_2fa(uid: int, adm: Admin):
    """Para quem perdeu o celular: o administrador desliga a verificação em duas etapas."""
    with banco().escrita() as con:
        n = con.execute("UPDATE usuarios SET totp_ativo=0, totp_segredo=NULL WHERE id=?", (uid,)).rowcount
    if not n:
        raise HTTPException(404, "Usuário não encontrado")
    return {"ok": True}


# ---------------------------------------------------------------- checklist de habilitação


class Checklist(BaseModel):
    marcados: list[str] = []
    total: int = 0


@app.get("/licitacoes/{lic_id:path}/checklist", tags=["licitações"])
def ver_checklist(lic_id: str, u: Usuario):
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        r = con.execute("SELECT marcados, total FROM checklists WHERE usuario_id=? AND licitacao_id=?", (_amb(u), lic_id)).fetchone()
    return {"marcados": avisos.lista_json(r["marcados"], []) if r else [], "total": r["total"] if r else 0}


@app.put("/licitacoes/{lic_id:path}/checklist", tags=["licitações"])
def gravar_checklist(lic_id: str, dados: Checklist, u: Usuario):
    _exige(u, "licitacoes")
    marcados = [str(x)[:300] for x in dados.marcados][:200]
    with banco().escrita() as con:
        con.execute("INSERT INTO checklists (usuario_id, licitacao_id, marcados, total, atualizado_em) VALUES (?, ?, ?, ?, datetime('now')) "
                    "ON CONFLICT(usuario_id, licitacao_id) DO UPDATE SET marcados=excluded.marcados, total=excluded.total, "
                    "atualizado_em=excluded.atualizado_em", (_amb(u), lic_id, json.dumps(marcados, ensure_ascii=False), max(0, dados.total)))
    return {"ok": True, "feitos": len(marcados), "total": dados.total}


@app.post("/conta/testar-aviso", tags=["conta"])
def testar_aviso(u: Usuario):
    """Manda um aviso de teste para conferir WhatsApp e e-mail."""
    return avisos.avisar(banco(), u["uid"], "Teste do Spy", "Se você recebeu isto, os avisos estão funcionando.")


# ---------------------------------------------------------------- buscas salvas e alertas


class NovaBusca(BaseModel):
    nome: str = Field(min_length=1, max_length=80)
    filtros: dict = {}
    alerta: bool = False


class AtualizaBusca(BaseModel):
    nome: str | None = None
    alerta: bool | None = None
    filtros: dict | None = None


@app.get("/buscas", tags=["alertas"])
def listar_buscas(u: Usuario):
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        linhas = [dict(r) for r in con.execute("SELECT * FROM buscas WHERE usuario_id=? ORDER BY id", (u["uid"],))]
    for b in linhas:
        b["filtros"] = json.loads(b["filtros"] or "{}")
        b["alerta"] = bool(b["alerta"])
    return linhas


@app.post("/buscas", tags=["alertas"], status_code=201)
def criar_busca(dados: NovaBusca, u: Usuario):
    _exige(u, "licitacoes")
    with banco().escrita() as con:
        bid = con.execute("INSERT INTO buscas (usuario_id, nome, filtros, alerta) VALUES (?, ?, ?, ?)",
                          (u["uid"], dados.nome.strip(), json.dumps(dados.filtros), int(dados.alerta))).lastrowid
    return {"id": bid}


@app.put("/buscas/{bid}", tags=["alertas"])
def atualizar_busca(bid: int, dados: AtualizaBusca, u: Usuario):
    _exige(u, "licitacoes")
    campos, valores = [], []
    if dados.nome is not None:
        campos.append("nome=?"); valores.append(dados.nome.strip()[:80])
    if dados.alerta is not None:
        campos.append("alerta=?"); valores.append(int(dados.alerta))
        if dados.alerta:  # a partir de agora: não manda o que já existia
            campos.append("ultimo_envio=datetime('now')")
    if dados.filtros is not None:
        campos.append("filtros=?"); valores.append(json.dumps(dados.filtros))
    if campos:
        with banco().escrita() as con:
            n = con.execute(f"UPDATE buscas SET {', '.join(campos)} WHERE id=? AND usuario_id=?",
                            [*valores, bid, u["uid"]]).rowcount
        if not n:
            raise HTTPException(404, "Busca não encontrada")
    return {"ok": True}


@app.delete("/buscas/{bid}", tags=["alertas"])
def remover_busca(bid: int, u: Usuario):
    _exige(u, "licitacoes")
    with banco().escrita() as con:
        con.execute("DELETE FROM buscas WHERE id=? AND usuario_id=?", (bid, u["uid"]))
    return {"ok": True}


# ---------------------------------------------------------------- agenda e lembretes


class NovoEvento(BaseModel):
    titulo: str = Field(min_length=1, max_length=200)
    inicio: str = Field(description="AAAA-MM-DD HH:MM (horário de Brasília)")
    descricao: str | None = None
    lembretes: list[int] = [1440, 60]
    contato_ids: list[int] = []
    avisar_eu: bool = True
    licitacao_id: str | None = None


class EventoDaLicitacao(BaseModel):
    lembretes: list[int] = [1440, 60]
    contato_ids: list[int] = []


def _data_evento(v: str) -> str:
    v = (v or "").strip().replace("T", " ")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", v):
        v += ":00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        v += " 09:00:00"
    try:
        agenda._ler(v)
    except ValueError:
        raise HTTPException(422, "Data inválida. Use AAAA-MM-DD HH:MM")
    return v


def _evento(eid: int, uid: int) -> dict:
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM eventos WHERE id=? AND usuario_id=?", (eid, uid)).fetchone()
    if not r:
        raise HTTPException(404, "Evento não encontrado")
    e = dict(r)
    e["lembretes"] = avisos.lista_json(e["lembretes"])
    e["contato_ids"] = avisos.lista_json(e["contato_ids"])
    e["avisar_eu"] = bool(e["avisar_eu"])
    return e


def _so_na_minha_conta(u: dict):
    """Eventos e link do calendário são de cada pessoa: o master não mexe neles enquanto vê outra empresa."""
    if u.get("ver_cnpj"):
        raise HTTPException(409, "Você está vendo o ambiente de outra empresa. Volte para a sua conta para criar eventos "
                                 "ou ligar o Google Agenda.")


def _itens_agenda(uid: int | None, amb: int, mods: list[str], de: str, ate: str) -> list[dict]:
    """Eventos são da pessoa (uid; None = não mostra); aberturas e vencimentos são da empresa dela (amb),
    só dos módulos que ela pode ver."""
    itens = []
    with banco().conexao() as con:
        for r in con.execute("SELECT * FROM eventos WHERE usuario_id=? AND inicio >= ? AND inicio < date(?, '+1 day') "
                             "ORDER BY inicio", (uid, de, ate)):
            e = dict(r)
            itens.append({"tipo": "evento", "id": e["id"], "titulo": e["titulo"], "quando": e["inicio"],
                          "descricao": e["descricao"], "licitacao_id": e["licitacao_id"],
                          "lembretes": avisos.lista_json(e["lembretes"]), "contato_ids": avisos.lista_json(e["contato_ids"]),
                          "avisar_eu": bool(e["avisar_eu"])})
        for r in con.execute("SELECT l.id, l.objeto, l.data_sessao, l.orgao_nome, l.municipio, l.uf, l.link_pncp, l.link_origem, "
                             "s.etapa FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id WHERE s.usuario_id=? AND l.data_sessao >= ? "
                             "AND l.data_sessao < date(?, '+1 day')", (amb if "licitacoes" in mods else None, de, ate)):
            itens.append({"tipo": "abertura", "licitacao_id": r["id"], "titulo": r["objeto"], "quando": r["data_sessao"],
                          "descricao": r["orgao_nome"], "etapa": r["etapa"],
                          "local": " / ".join(x for x in (r["municipio"], r["uf"]) if x),
                          "link": r["link_pncp"] or (r["link_origem"] if (r["link_origem"] or "").startswith("http") else None)})
        for r in con.execute("SELECT * FROM documentos WHERE usuario_id=? AND validade >= ? AND validade <= ?",
                             (amb if "certidoes" in mods else None, de, ate)):
            itens.append({"tipo": "documento", "id": r["id"], "titulo": f"Vence: {r['nome']}",
                          "quando": r["validade"] + " 00:00:00", "descricao": r["observacao"]})
    itens.sort(key=lambda x: x["quando"])
    return itens


@app.get("/agenda", tags=["agenda"])
def ver_agenda(u: Usuario, de: str | None = None, ate: str | None = None):
    """Eventos, aberturas das licitações salvas e vencimento de documentos no período."""
    _exige(u, "agenda")
    hoje = agenda.agora_br().date()
    de = de or (hoje.replace(day=1)).isoformat()
    ate = ate or (hoje.replace(day=28) + timedelta(days=40)).isoformat()
    return {"de": de, "ate": ate, "itens": _itens_agenda(None if u.get("ver_cnpj") else u["uid"], _amb(u),
                                                         u.get("_mods", auth.CHAVES_MODULOS), de, ate)}


# ---------------------------------------------------------------- agenda no Google Agenda / calendário do celular


def _link_agenda(token: str, request: Request | None = None) -> dict:
    base = config.SITE_URL
    if not base and request is not None:
        base = str(request.base_url).rstrip("/")
    https = f"{base}/agenda.ics?t={token}"
    webcal = re.sub(r"^https?://", "webcal://", https)
    google = "https://calendar.google.com/calendar/r?cid=" + urllib.parse.quote(webcal, safe="")
    return {"url": https, "webcal": webcal,
            "google": google, "google_outra": "https://accounts.google.com/AccountChooser?continue=" + urllib.parse.quote(google, safe="")}


def _nome_agenda(uid: int) -> str:
    """Nome do calendário, diferente para cada pessoa e empresa (senão todos aparecem iguais no Google Agenda)."""
    with banco().conexao() as con:
        r = con.execute("SELECT u.nome, u.usuario, a.nome_fantasia, a.razao_social FROM usuarios u "
                        "LEFT JOIN assinantes a ON a.cnpj=u.cnpj AND u.admin=0 WHERE u.id=?", (uid,)).fetchone()
    if not r:
        return "Spy"
    empresa = r["nome_fantasia"] or r["razao_social"]
    return f"Spy – {r['nome'] or r['usuario']}" + (f" ({empresa})" if empresa else "")


@app.get("/agenda/assinatura", tags=["agenda"])
def assinatura_agenda(u: Usuario, request: Request):
    """Link secreto para assinar a agenda do Spy no Google Agenda, no iPhone ou no Outlook (atualiza sozinho)."""
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    with banco().conexao() as con:
        r = con.execute("SELECT agenda_token FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
    token = r["agenda_token"] if r else None
    if not token:
        token = secrets.token_urlsafe(24)
        with banco().escrita() as con:
            con.execute("UPDATE usuarios SET agenda_token=? WHERE id=?", (token, u["uid"]))
    return {**_link_agenda(token, request), "nome": _nome_agenda(u["uid"])}


@app.post("/agenda/assinatura/nova", tags=["agenda"])
def nova_assinatura_agenda(u: Usuario, request: Request):
    """Troca o link (o antigo para de funcionar). Use se ele foi compartilhado com quem não devia."""
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    token = secrets.token_urlsafe(24)
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET agenda_token=? WHERE id=?", (token, u["uid"]))
    return {**_link_agenda(token, request), "nome": _nome_agenda(u["uid"])}


def _ics_txt(t) -> str:
    t = str(t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")
    return t


def _ics_dobrar(linha: str) -> str:
    """Linhas do iCalendar têm no máximo 75 bytes; o resto continua na linha seguinte começando com espaço."""
    out, atual = [], b""
    for ch in linha:
        c = ch.encode()
        if len(atual) + len(c) > 74:
            out.append(atual.decode())
            atual = b" "
        atual += c
    out.append(atual.decode())
    return "\r\n".join(out)


def _utc(quando: str) -> str:
    """Horário de Brasília (UTC-3, sem horário de verão) para UTC no formato do iCalendar."""
    from datetime import datetime as _dt
    d = _dt.strptime(quando[:16], "%Y-%m-%d %H:%M") + timedelta(hours=3)
    return d.strftime("%Y%m%dT%H%M%SZ")


def gerar_ics(itens: list[dict], agora_utc: str, nome: str = "Spy – licitações", dono: int = 0) -> str:
    linhas = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Spy//Agenda//PT-BR", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
              "X-WR-CALNAME:" + _ics_txt(nome), "X-WR-TIMEZONE:America/Fortaleza", "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
              "X-PUBLISHED-TTL:PT1H"]
    for x in itens:
        quando = x.get("quando") or ""
        if len(quando) < 10:
            continue
        uid = {"evento": f"spy-evento-{x.get('id')}", "documento": f"spy-doc-{x.get('id')}"}.get(
            x["tipo"], "spy-abertura-" + re.sub(r"[^\w-]", "-", str(x.get("licitacao_id"))))
        titulo = {"abertura": "Abertura: ", "evento": ""}.get(x["tipo"], "") + (x.get("titulo") or "")
        desc = [x.get("descricao") or ""]
        if x["tipo"] == "abertura":
            desc = [x.get("descricao") or "", x.get("local") or "", x.get("link") or "", "Licitação da sua carteira no Spy"]
        ev = ["BEGIN:VEVENT", f"UID:{uid}-u{dono}@spylicita", f"DTSTAMP:{agora_utc}", "SUMMARY:" + _ics_txt(titulo[:250])]
        if x["tipo"] == "documento":
            dia = quando[:10].replace("-", "")
            from datetime import date as _d
            seg = (_d.fromisoformat(quando[:10]) + timedelta(days=1)).strftime("%Y%m%d")
            ev += [f"DTSTART;VALUE=DATE:{dia}", f"DTEND;VALUE=DATE:{seg}", "TRANSP:TRANSPARENT"]
            alarmes = [7 * 1440]
        else:
            ini = _utc(quando if len(quando) >= 16 else quando[:10] + " 09:00")
            from datetime import datetime as _dt
            fim = (_dt.strptime(ini, "%Y%m%dT%H%M%SZ") + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
            ev += [f"DTSTART:{ini}", f"DTEND:{fim}"]
            alarmes = x.get("lembretes") or ([1440, 60] if x["tipo"] == "abertura" else [])
        if x.get("local"):
            ev.append("LOCATION:" + _ics_txt(x["local"]))
        if x.get("link"):
            ev.append("URL:" + x["link"])
        texto = "\n".join(d for d in desc if d)
        if texto:
            ev.append("DESCRIPTION:" + _ics_txt(texto[:1500]))
        for m in sorted({int(m) for m in alarmes if int(m) >= 0}, reverse=True)[:3]:
            ev += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + _ics_txt(titulo[:120]), f"TRIGGER:-PT{m}M", "END:VALARM"]
        ev.append("END:VEVENT")
        linhas += ev
    linhas.append("END:VCALENDAR")
    return "\r\n".join(_ics_dobrar(l) for l in linhas) + "\r\n"


@app.get("/agenda.ics", include_in_schema=False)
def agenda_ics(t: str = ""):
    """O arquivo que o Google Agenda / iPhone buscam sozinhos. Sem login: o link secreto é a chave."""
    if len(t) < 20:
        raise HTTPException(404, "Agenda não encontrada")
    with banco().conexao() as con:
        r = con.execute("SELECT id, admin, modulos, ativo, cnpj FROM usuarios WHERE agenda_token=?", (t,)).fetchone()
        mods = _mods(con, r) if r else []
    if not r or not r["ativo"] or "agenda" not in mods:
        raise HTTPException(404, "Agenda não encontrada")
    hoje = agenda.agora_br().date()
    itens = _itens_agenda(r["id"], _dono_do_ambiente(r["id"], r["cnpj"], bool(r["admin"])), mods,
                          (hoje - timedelta(days=60)).isoformat(), (hoje + timedelta(days=400)).isoformat())
    from datetime import datetime as _dt, timezone as _tz
    corpo = gerar_ics(itens, _dt.now(_tz.utc).strftime("%Y%m%dT%H%M%SZ"), _nome_agenda(r["id"]), r["id"])
    return Response(corpo, media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="spy-agenda.ics"', "Cache-Control": "no-cache"})


@app.post("/eventos", tags=["agenda"], status_code=201)
def criar_evento(dados: NovoEvento, u: Usuario):
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    eid = agenda.criar_evento(banco(), u["uid"], dados.titulo, _data_evento(dados.inicio), dados.descricao or "",
                              dados.lembretes, dados.contato_ids, dados.licitacao_id, dados.avisar_eu)
    return _evento(eid, u["uid"])


@app.put("/eventos/{eid}", tags=["agenda"])
def atualizar_evento(eid: int, dados: NovoEvento, u: Usuario):
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    _evento(eid, u["uid"])
    inicio = _data_evento(dados.inicio)
    lembretes = sorted({int(m) for m in dados.lembretes if int(m) >= 0}, reverse=True)
    with banco().escrita() as con:
        con.execute("UPDATE eventos SET titulo=?, descricao=?, inicio=?, lembretes=?, contato_ids=?, avisar_eu=? "
                    "WHERE id=? AND usuario_id=?",
                    (dados.titulo.strip(), (dados.descricao or "").strip(), inicio, json.dumps(lembretes),
                     json.dumps(dados.contato_ids), int(dados.avisar_eu), eid, u["uid"]))
        con.execute("DELETE FROM lembretes_enviados WHERE evento_id=?", (eid,))  # data nova: lembretes de novo
    return _evento(eid, u["uid"])


@app.delete("/eventos/{eid}", tags=["agenda"])
def remover_evento(eid: int, u: Usuario):
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    with banco().escrita() as con:
        con.execute("DELETE FROM eventos WHERE id=? AND usuario_id=?", (eid, u["uid"]))
    return {"ok": True}


@app.post("/licitacoes/{lic_id:path}/evento", tags=["agenda"], status_code=201)
def evento_da_licitacao(lic_id: str, dados: EventoDaLicitacao, u: Usuario):
    """Cria na agenda a abertura da licitação, com lembretes no WhatsApp."""
    _exige(u, "agenda")
    _so_na_minha_conta(u)
    lic = _licitacao(lic_id)
    try:
        eid = agenda.evento_da_licitacao(banco(), u["uid"], lic, dados.lembretes, dados.contato_ids)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return _evento(eid, u["uid"])


# ---------------------------------------------------------------- documentos da empresa


class Documento(BaseModel):
    nome: str = Field(min_length=1, max_length=150)
    validade: str | None = Field(default=None, description="AAAA-MM-DD; vazio = não vence (contrato social, atestado…)")
    observacao: str | None = None
    avisar_dias: int = Field(default=15, ge=0, le=180)
    chave: str | None = Field(default=None, description="item da lista de habilitação (GET /habilitacao)")


def _chave_doc(dados: Documento) -> str:
    if dados.chave and dados.chave in habilitacao.POR_CHAVE:
        return dados.chave
    if dados.chave == "outros":
        return ""
    return habilitacao.classificar(dados.nome) or ""


def _validade(v: str | None) -> str:
    v = (v or "").strip()[:10]
    if not v:
        return habilitacao.SEM_VALIDADE
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise HTTPException(422, "Validade inválida. Use AAAA-MM-DD")
    return v


@app.get("/documentos", tags=["documentos"])
def listar_documentos(u: Usuario):
    _exige(u, "certidoes")
    hoje = agenda.agora_br().date()
    with banco().conexao() as con:
        docs = [dict(r) for r in con.execute("SELECT * FROM documentos WHERE usuario_id=? ORDER BY validade", (_amb(u),))]
    for d in docs:
        d["sem_validade"] = d["validade"] >= habilitacao.SEM_VALIDADE
        d["dias_restantes"] = None if d["sem_validade"] else (date.fromisoformat(d["validade"]) - hoje).days
        d["tem_arquivo"] = bool(d.pop("arquivo", None))
        d["grupo"] = (habilitacao.POR_CHAVE.get(d.get("chave") or "") or (None, None))[1]
    return docs


@app.post("/documentos", tags=["documentos"], status_code=201)
def criar_documento(dados: Documento, u: Usuario):
    _exige(u, "certidoes")
    with banco().escrita() as con:
        did = con.execute("INSERT INTO documentos (usuario_id, nome, validade, observacao, avisar_dias, chave) VALUES (?, ?, ?, ?, ?, ?)",
                          (_amb(u), dados.nome.strip(), _validade(dados.validade), (dados.observacao or "").strip() or None,
                           dados.avisar_dias, _chave_doc(dados))).lastrowid
    return {"id": did}


@app.put("/documentos/{did}", tags=["documentos"])
def atualizar_documento(did: int, dados: Documento, u: Usuario):
    _exige(u, "certidoes")
    with banco().escrita() as con:
        n = con.execute("UPDATE documentos SET nome=?, validade=?, observacao=?, avisar_dias=?, chave=?, ultimo_aviso=NULL "
                        "WHERE id=? AND usuario_id=?",
                        (dados.nome.strip(), _validade(dados.validade), (dados.observacao or "").strip() or None,
                         dados.avisar_dias, _chave_doc(dados), did, _amb(u))).rowcount
    if not n:
        raise HTTPException(404, "Documento não encontrado")
    return {"ok": True}


@app.delete("/documentos/{did}", tags=["documentos"])
def remover_documento(did: int, u: Usuario):
    _exige(u, "certidoes")
    with banco().escrita() as con:
        r = con.execute("SELECT arquivo FROM documentos WHERE id=? AND usuario_id=?", (did, _amb(u))).fetchone()
        con.execute("DELETE FROM documentos WHERE id=? AND usuario_id=?", (did, _amb(u)))
    if r:
        _apagar(r["arquivo"])
    return {"ok": True}


# ---------------------------------------------------------------- notificações do app


class Lidas(BaseModel):
    ids: list[int] = []


@app.get("/notificacoes", tags=["notificações"])
def listar_notificacoes(u: Usuario):
    with banco().conexao() as con:
        itens = [dict(r) for r in con.execute(
            "SELECT * FROM notificacoes WHERE usuario_id=? ORDER BY id DESC LIMIT 50", (u["uid"],))]
        nao_lidas = con.execute("SELECT COUNT(*) FROM notificacoes WHERE usuario_id=? AND lida=0", (u["uid"],)).fetchone()[0]
    for i in itens:
        i["lida"] = bool(i["lida"])
    return {"nao_lidas": nao_lidas, "itens": itens}


@app.post("/notificacoes/lidas", tags=["notificações"])
def marcar_lidas(dados: Lidas, u: Usuario):
    with banco().escrita() as con:
        if dados.ids:
            ph = ",".join("?" * len(dados.ids))
            con.execute(f"UPDATE notificacoes SET lida=1 WHERE usuario_id=? AND id IN ({ph})", [u["uid"], *dados.ids])
        else:
            con.execute("UPDATE notificacoes SET lida=1 WHERE usuario_id=?", (u["uid"],))
    return {"ok": True}


# ---------------------------------------------------------------- arquivos enviados


class Arquivo(BaseModel):
    nome: str
    conteudo: str = Field(description="arquivo em base64")


TIPOS_OK = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".doc", ".docx", ".zip", ".xml", ".txt"}
TIPOS_DRIVE = TIPOS_OK | {".xls", ".xlsx", ".ods", ".odt", ".csv", ".rar", ".7z", ".pptx", ".rtf", ".p7s"}


def _guardar(pasta: str, prefixo: str, arq: Arquivo, tipos=TIPOS_OK, max_mb: int = 15) -> tuple[str, str]:
    nome = os.path.basename(arq.nome or "arquivo").strip() or "arquivo"
    ext = os.path.splitext(nome)[1].lower()
    if ext not in tipos:
        raise HTTPException(422, "Tipo de arquivo não aceito")
    try:
        dados = base64.b64decode(arq.conteudo.split(",")[-1], validate=False)
    except Exception:
        raise HTTPException(422, "Arquivo inválido")
    if len(dados) > max_mb * 1024 * 1024:
        raise HTTPException(413, f"Arquivo maior que {max_mb} MB")
    destino_dir = os.path.join(config.ARQUIVOS, pasta)
    os.makedirs(destino_dir, exist_ok=True)
    limpo = re.sub(r"[^\w.\- ]", "_", nome)[:120]
    destino = os.path.join(destino_dir, f"{prefixo}-{secrets.token_hex(4)}{ext}")
    with open(destino, "wb") as f:
        f.write(dados)
    return destino, limpo


def _apagar(caminho: str | None):
    if caminho and os.path.exists(caminho) and os.path.abspath(caminho).startswith(os.path.abspath(config.ARQUIVOS)):
        os.remove(caminho)


# ---------------------------------------------------------------- empresa e papel timbrado


def _empresa(uid: int) -> tuple[dict, str | None]:
    with banco().conexao() as con:
        r = con.execute("SELECT dados, logo FROM empresa WHERE usuario_id=?", (uid,)).fetchone()
    if not r:
        return {}, None
    return json.loads(r["dados"] or "{}"), r["logo"]


@app.get("/empresa", tags=["empresa"])
def ver_empresa(u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    dados, logo = _empresa(_amb(u))
    return {"dados": dados, "tem_logo": bool(logo and os.path.exists(logo)), "faltando": declaracoes.faltando(dados)}


@app.put("/empresa", tags=["empresa"])
def salvar_empresa(dados: dict, u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    limpos = {k: str(dados.get(k) or "").strip()[:300] for k in declaracoes.CAMPOS_EMPRESA}
    limpos["uf"] = limpos["uf"].upper()[:2]
    limpos["porte"] = limpos["porte"].upper() if limpos["porte"].upper() in ("ME", "EPP", "DEMAIS") else ""
    with banco().escrita() as con:
        con.execute("INSERT INTO empresa (usuario_id, dados) VALUES (?, ?) ON CONFLICT(usuario_id) DO UPDATE SET "
                    "dados=excluded.dados, atualizado_em=datetime('now')", (_amb(u), json.dumps(limpos, ensure_ascii=False)))
    return {"ok": True, "faltando": declaracoes.faltando(limpos)}


@app.get("/empresa/cnpj/{numero}", tags=["empresa"])
def dados_do_cnpj(numero: str, u: Usuario):
    """Razão social, endereço e porte pelo CNPJ (dados abertos da Receita, via BrasilAPI)."""
    _exige_algum(u, "certidoes", "declaracoes")
    if not cadastro.cnpj_valido(numero):
        raise HTTPException(422, "CNPJ inválido")
    try:
        return cadastro.consultar_cnpj(numero)
    except Exception as e:
        log.info("Consulta de CNPJ falhou: %s", e)
        raise HTTPException(502, "Não consegui consultar o CNPJ agora. Tente de novo em instantes ou preencha à mão.")


@app.put("/empresa/logo", tags=["empresa"])
def enviar_logo(arq: Arquivo, u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    destino, _ = _guardar("logos", f"u{u['uid']}", arq, {".png", ".jpg", ".jpeg"}, 3)
    _, antiga = _empresa(_amb(u))
    with banco().escrita() as con:
        con.execute("INSERT INTO empresa (usuario_id, logo) VALUES (?, ?) ON CONFLICT(usuario_id) DO UPDATE SET logo=excluded.logo",
                    (_amb(u), destino))
    if antiga != destino:
        _apagar(antiga)
    return {"ok": True}


@app.get("/empresa/logo", tags=["empresa"])
def ver_logo(u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    _, logo = _empresa(_amb(u))
    if not (logo and os.path.exists(logo)):
        raise HTTPException(404, "Sem logo")
    return FileResponse(logo, media_type="image/png" if logo.endswith(".png") else "image/jpeg")


@app.delete("/empresa/logo", tags=["empresa"])
def remover_logo(u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    _, logo = _empresa(_amb(u))
    _apagar(logo)
    with banco().escrita() as con:
        con.execute("UPDATE empresa SET logo=NULL WHERE usuario_id=?", (_amb(u),))
    return {"ok": True}


# ---------------------------------------------------------------- análise com IA


def _analise_salva(lic_id: str) -> dict | None:
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM analises WHERE licitacao_id=?", (lic_id,)).fetchone()
    if not r:
        return None
    return {"analise": json.loads(r["dados"]), "modelo": r["modelo"], "fonte": r["fonte_texto"], "criado_em": r["criado_em"]}


class PedidoAnalise(BaseModel):
    refazer: bool = False


@app.get("/licitacoes/{lic_id:path}/analise", tags=["ia"])
def ver_analise(lic_id: str, u: Usuario):
    _exige(u, "ia")
    a = _analise_salva(lic_id)
    if not a:
        raise HTTPException(404, "Ainda não analisada")
    return a


@app.post("/licitacoes/{lic_id:path}/analise", tags=["ia"])
def analisar_edital(lic_id: str, dados: PedidoAnalise, u: Usuario):
    """Lê o edital e devolve um resumo com prazos, habilitação, declarações e pontos de atenção."""
    _exige(u, "ia")
    if not dados.refazer and (a := _analise_salva(lic_id)):
        return a
    lic = _licitacao(lic_id)
    try:
        analise, fonte = ia.analisar(lic)
    except ia.SemChave as e:
        raise HTTPException(503, str(e) + ". Peça ao administrador para colocar a chave ANTHROPIC_API_KEY no arquivo .env.")
    except ia.FalhaIA as e:
        raise HTTPException(502, str(e))
    with banco().escrita() as con:
        con.execute("INSERT OR REPLACE INTO analises (licitacao_id, dados, modelo, fonte_texto) VALUES (?, ?, ?, ?)",
                    (lic_id, json.dumps(analise, ensure_ascii=False), config.ANTHROPIC_MODELO, fonte))
    c = (analise.get("verificacao") or {}).get("consorcio") or {}
    if c.get("situacao"):
        _gravar_consorcio(lic_id, c["situacao"], c.get("trecho") or c.get("motivo"), "ia")
    try:
        recursos.da_analise(banco(), lic, analise)
    except Exception as e:  # a análise vale mesmo se a origem não puder ser gravada
        log.warning("Origem dos recursos da IA não gravada: %s", e)
    return _analise_salva(lic_id)


def _gravar_consorcio(lic_id: str, sit: str, trecho: str | None, fonte: str):
    with banco().escrita() as con:
        con.execute("UPDATE licitacoes SET consorcio=?, consorcio_trecho=?, consorcio_fonte=? WHERE id=?",
                    (sit, (trecho or "")[:600] or None, fonte, lic_id))


@app.post("/licitacoes/{lic_id:path}/consorcio", tags=["licitações"])
def consultar_consorcio(lic_id: str, u: Usuario):
    """Lê o edital (sem IA) e diz se a licitação aceita empresas reunidas em consórcio."""
    _exige(u, "licitacoes")
    lic = _licitacao(lic_id)
    if lic.get("consorcio") and lic.get("consorcio_fonte") != "aviso":
        return {"consorcio": lic["consorcio"], "trecho": lic.get("consorcio_trecho"), "fonte": lic.get("consorcio_fonte")}
    try:
        mat = ia.obter_material(lic)
    except Exception as e:
        log.info("Edital de %s indisponível para consórcio: %s", lic_id, e)
        raise HTTPException(502, "Não consegui abrir o edital agora. Tente de novo em instantes.")
    if not mat.leu_edital:
        return {"consorcio": None, "trecho": None, "fonte": None, "aviso": "O edital ainda não está disponível para leitura no PNCP"}
    if mat.escaneado:
        sit, trecho = consorcio.CONFERIR, "O edital é uma imagem escaneada: use Analisar com IA ou confira no PDF."
    else:
        r = consorcio.analisar_texto(mat.completo)
        sit, trecho = r["situacao"], r["trecho"]
        if sit == consorcio.NAO_INFORMADO and mat.falhas:      # não afirma "não diz" sem ter lido todos os arquivos
            sit, trecho = consorcio.CONFERIR, "Não consegui abrir: " + ", ".join(mat.falhas)
    _gravar_consorcio(lic_id, sit, trecho, "edital")
    return {"consorcio": sit, "trecho": trecho, "fonte": "edital"}


@app.get("/licitacoes/{lic_id:path}/itens", tags=["licitações"])
def itens_da_licitacao(lic_id: str, u: Usuario):
    """Itens da licitação (quantidade, unidade, valor estimado) e, se já saiu, quem venceu cada um."""
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM licitacoes WHERE id=?", (lic_id,)).fetchone()
    if not r:
        raise HTTPException(404, "Licitação não encontrada")
    try:
        lista = itens.itens_de(banco(), dict(r))
    except Exception as e:
        log.info("Itens de %s indisponíveis: %s", lic_id, e)
        raise HTTPException(502, "O PNCP não respondeu agora. Tente de novo em instantes.")
    with banco().conexao() as con:
        res = [dict(x) for x in con.execute("SELECT numero_item, fornecedor_nome, fornecedor_cnpj, valor_unitario, quantidade, desconto "
                                             "FROM resultados WHERE licitacao_id=? ORDER BY numero_item, sequencial", (lic_id,))]
    por_item: dict = {}
    for x in res:
        por_item.setdefault(x["numero_item"], []).append(x)
    for it in lista:
        it["resultados"] = por_item.get(it["numero"], [])
    return {"licitacao_id": lic_id, "itens": lista, "disponivel": r["fonte"] == "pncp"}


@app.get("/licitacoes/{lic_id:path}/recursos", tags=["licitações"])
def origem_dos_recursos(lic_id: str, u: Usuario):
    """De onde vem o dinheiro: consulta a fonte orçamentária no PNCP na hora, se ainda não foi consultada."""
    _exige(u, "licitacoes")
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM licitacoes WHERE id=?", (lic_id,)).fetchone()
    if not r:
        raise HTTPException(404, "Licitação não encontrada")
    lic = dict(r)
    if lic.get("fonte") == "pncp" and not lic.get("origem_verificada"):
        try:
            recursos.verificar(banco(), busca.formatar(dict(lic)))
        except Exception as e:
            log.info("PNCP sem fonte orçamentária agora: %s", e)
        with banco().conexao() as con:
            lic = dict(con.execute("SELECT * FROM licitacoes WHERE id=?", (lic_id,)).fetchone())
    return {**recursos.para_json(lic), "rotulo": recursos.rotulo(lic.get("origens"))}


# ---------------------------------------------------------------- declarações


class PedidoDeclaracoes(BaseModel):
    chaves: list[str]
    licitacao_id: str | None = None


@app.get("/declaracoes/modelos", tags=["empresa"])
def modelos_declaracoes(u: Usuario):
    _exige(u, "declaracoes")
    return declaracoes.catalogo()


@app.post("/declaracoes", tags=["empresa"])
def gerar_declaracoes(dados: PedidoDeclaracoes, u: Usuario):
    """Word (.docx) com as declarações escolhidas no papel timbrado da empresa."""
    _exige(u, "declaracoes")
    emp, logo = _empresa(_amb(u))
    if declaracoes.faltando(emp):
        raise HTTPException(422, "Complete os dados da empresa antes: " + ", ".join(declaracoes.faltando(emp)))
    lic = _licitacao(dados.licitacao_id) if dados.licitacao_id else None
    salva = _analise_salva(dados.licitacao_id) if dados.licitacao_id else None
    try:
        conteudo = declaracoes.gerar(emp, dados.chaves, lic, salva["analise"] if salva else None, logo,
                                     agenda.agora_br().date())
    except ValueError as e:
        raise HTTPException(422, str(e))
    return Response(conteudo, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": 'attachment; filename="declaracoes.docx"'})


# ---------------------------------------------------------------- arquivos das certidões


def _doc(did: int, uid: int) -> dict:
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM documentos WHERE id=? AND usuario_id=?", (did, uid)).fetchone()
    if not r:
        raise HTTPException(404, "Documento não encontrado")
    return dict(r)


@app.put("/documentos/{did}/arquivo", tags=["documentos"])
def anexar_arquivo(did: int, arq: Arquivo, u: Usuario):
    _exige(u, "certidoes")
    d = _doc(did, _amb(u))
    destino, nome = _guardar("certidoes", f"u{u['uid']}-d{did}", arq)
    with banco().escrita() as con:
        con.execute("UPDATE documentos SET arquivo=?, arquivo_nome=? WHERE id=?", (destino, nome, did))
    _apagar(d.get("arquivo"))
    return {"ok": True, "arquivo_nome": nome}


@app.get("/documentos/{did}/arquivo", tags=["documentos"])
def baixar_arquivo(did: int, u: Usuario):
    _exige(u, "certidoes")
    d = _doc(did, _amb(u))
    if not (d.get("arquivo") and os.path.exists(d["arquivo"])):
        raise HTTPException(404, "Nenhum arquivo anexado")
    return FileResponse(d["arquivo"], filename=d.get("arquivo_nome") or os.path.basename(d["arquivo"]))


@app.get("/documentos-zip", tags=["documentos"])
def baixar_todos(u: Usuario, somente_validos: bool = True):
    """Um ZIP com todas as certidões anexadas (para montar a habilitação)."""
    _exige(u, "certidoes")
    hoje = agenda.agora_br().date().isoformat()
    with banco().conexao() as con:
        docs = [dict(r) for r in con.execute("SELECT * FROM documentos WHERE usuario_id=? AND arquivo IS NOT NULL", (_amb(u),))]
    buf = io.BytesIO()
    usados = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for d in docs:
            if somente_validos and d["validade"] < hoje:
                continue
            if not os.path.exists(d["arquivo"]):
                continue
            ext = os.path.splitext(d["arquivo"])[1]
            nome = re.sub(r"[^\w\- ]", "", d["nome"])[:60].strip() or f"documento {d['id']}"
            nome = (f"{nome}{ext}" if d["validade"] >= habilitacao.SEM_VALIDADE else
                    f"{nome} (val {d['validade'][8:10]}-{d['validade'][5:7]}-{d['validade'][:4]}){ext}")
            while nome in usados:
                nome = "_" + nome
            usados.add(nome)
            z.write(d["arquivo"], nome)
    if not usados:
        raise HTTPException(404, "Nenhuma certidão válida com arquivo anexado")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="certidoes.zip"'})


# ---------------------------------------------------------------- certidões automáticas


def _cnpj_usuario(uid: int) -> str | None:
    with banco().conexao() as con:
        r = con.execute("SELECT cnpj FROM usuarios WHERE id=?", (uid,)).fetchone()
    return (r["cnpj"] if r else None) or None


@app.get("/certidoes/auto", tags=["documentos"])
def certidoes_automaticas(u: Usuario):
    _exige(u, "certidoes")
    with banco().conexao() as con:
        r = con.execute("SELECT cnpj, certidoes_auto FROM usuarios WHERE id=?", (_amb(u),)).fetchone()
    return {"configurado": certidoes.configurado(), "cnpj": cadastro.fmt_cnpj(r["cnpj"]) if r["cnpj"] else None,
            "ligado": bool(r["certidoes_auto"]), "renovar_dias": config.CERTIDOES_RENOVAR_DIAS,
            "itens": certidoes.situacao(banco(), _amb(u))}


class LigaCertidoes(BaseModel):
    ligado: bool


@app.put("/certidoes/auto", tags=["documentos"])
def ligar_certidoes(dados: LigaCertidoes, u: Usuario):
    _exige(u, "certidoes")
    with banco().escrita() as con:
        con.execute("UPDATE usuarios SET certidoes_auto=? WHERE id=?", (int(dados.ligado), _amb(u)))
    return {"ok": True}


@app.post("/certidoes/auto/{tipo}", tags=["documentos"])
def emitir_certidao(tipo: str, u: Usuario):
    """Emite agora (tipo = federal, fgts, trabalhista ou todas)."""
    _exige(u, "certidoes")
    cnpj = _cnpj_usuario(_amb(u))
    if not cnpj:
        raise HTTPException(422, "Cadastre o CNPJ da empresa em Minha conta para emitir as certidões")
    if not certidoes.configurado():
        raise HTTPException(503, "A emissão automática ainda não foi ligada pelo administrador")
    tipos = certidoes.ORDEM if tipo == "todas" else [tipo]
    if any(t not in certidoes.TIPOS for t in tipos):
        raise HTTPException(404, "Certidão desconhecida")
    feitas, erros = [], []
    for t in tipos:
        try:
            feitas.append(certidoes.emitir(banco(), _amb(u), t, cnpj))
        except Exception as e:
            log.warning("Certidão %s falhou: %s", t, e)
            erros.append({"tipo": t, "nome": certidoes.TIPOS[t][1], "erro": str(e)[:300]})
    if not feitas and erros:
        raise HTTPException(502, "Não foi possível emitir agora: " + erros[0]["erro"])
    return {"emitidas": feitas, "erros": erros}


# ---------------------------------------------------------------- documentação da empresa (habilitação)


@app.get("/habilitacao", tags=["documentos"])
def ver_habilitacao(u: Usuario):
    """Lista do que a lei pede para se habilitar, com o que já está pronto, vencendo, vencido ou faltando."""
    _exige_algum(u, "certidoes", "declaracoes")
    emp, _ = _empresa(_amb(u))
    s = habilitacao.situacao(banco(), _amb(u), declaracoes.faltando(emp), agenda.agora_br().date())
    s["catalogo"] = habilitacao.catalogo()
    return s


@app.get("/habilitacao/pasta", tags=["documentos"])
def pasta_habilitacao(u: Usuario, licitacao_id: str | None = None, somente_validos: bool = True):
    """ZIP pronto para a licitação: uma pasta por grupo da lei, as declarações em Word e um LEIA-ME do que falta."""
    _exige_algum(u, "certidoes", "declaracoes")
    emp, logo = _empresa(_amb(u))
    decl = None
    if not declaracoes.faltando(emp) and auth_tem(u, "declaracoes"):
        lic = salva = None
        if licitacao_id:
            try:
                lic = _licitacao(licitacao_id)
                salva = _analise_salva(licitacao_id)
            except HTTPException:
                lic = None
        ex = (salva or {}).get("analise", {}).get("declaracoes_exigidas") if salva else None
        chaves = [c for c in (ex or []) if c in declaracoes.MODELOS] or PADRAO_DECLARACOES
        try:
            decl = declaracoes.gerar(emp, chaves, lic, salva["analise"] if salva else None, logo, agenda.agora_br().date())
        except Exception as e:
            log.warning("Declarações da pasta falharam: %s", e)
    conteudo, info = habilitacao.montar_pasta(banco(), _amb(u), decl, emp, agenda.agora_br().date(), somente_validos)
    return Response(conteudo, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="pasta-de-habilitacao.zip"',
                             "X-Incluidos": str(info["incluidos"]), "X-Faltam": str(info["faltam"])})


PADRAO_DECLARACOES = ["habilitacao", "impedimento", "menor", "pcd", "proposta_custos", "independente", "trabalho_forcado"]


def auth_tem(u: dict, modulo: str) -> bool:
    try:
        _exige(u, modulo)
        return True
    except HTTPException:
        return False


class NovoCnpj(BaseModel):
    cnpj: str
    apelido: str | None = None


@app.get("/empresa/cnpjs", tags=["documentos"])
def listar_cnpjs(u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    return habilitacao.listar_cnpjs(banco(), _amb(u))


@app.post("/empresa/cnpjs", tags=["documentos"], status_code=201)
def adicionar_cnpj(dados: NovoCnpj, u: Usuario):
    """Matriz ou filial. O Spy confere a situação na Receita na hora e depois toda semana."""
    _exige_algum(u, "certidoes", "declaracoes")
    try:
        cid = habilitacao.adicionar_cnpj(banco(), _amb(u), dados.cnpj, dados.apelido)
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    try:
        habilitacao.verificar_cnpj(banco(), cid, avisar=False)
    except Exception as e:
        log.info("Primeira verificação do CNPJ falhou: %s", e)
    return {"id": cid}


def _cnpj_do_usuario(cid: int, uid: int) -> dict:
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM cnpjs WHERE id=? AND usuario_id=?", (cid, uid)).fetchone()
    if not r:
        raise HTTPException(404, "CNPJ não encontrado")
    return dict(r)


@app.post("/empresa/cnpjs/{cid}/verificar", tags=["documentos"])
def verificar_cnpj(cid: int, u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    _cnpj_do_usuario(cid, _amb(u))
    try:
        r = habilitacao.verificar_cnpj(banco(), cid, avisar=False)
    except Exception as e:
        log.info("Verificação do CNPJ falhou: %s", e)
        raise HTTPException(502, "A Receita não respondeu agora. Tente de novo em instantes.")
    return {"situacao": r["situacao"], "mudou": r["mudou"]}


@app.delete("/empresa/cnpjs/{cid}", tags=["documentos"])
def remover_cnpj(cid: int, u: Usuario):
    _exige_algum(u, "certidoes", "declaracoes")
    c = _cnpj_do_usuario(cid, _amb(u))
    if c["principal"]:
        raise HTTPException(422, "Este é o CNPJ principal da empresa. Troque-o na aba Empresa ou em Minha conta.")
    with banco().escrita() as con:
        con.execute("DELETE FROM cnpjs WHERE id=?", (cid,))
    return {"ok": True}


# ---------------------------------------------------------------- chaves coladas pelo site (administrador)


def _mascara(v: str) -> str:
    return (v[:6] + "…" + v[-4:]) if v and len(v) > 12 else ("••••" if v else "")


_CHAVES_DO_ENV = {n: getattr(config, n, "") for n in config.CHAVES_PELO_SITE}


def carregar_chaves(b: Banco):
    """Chaves salvas pelo site valem sobre as do .env; apagar no site volta para a do .env (se houver)."""
    with b.conexao() as con:
        salvas = {r["chave"][4:]: r["valor"] for r in con.execute("SELECT chave, valor FROM controle WHERE chave LIKE 'cfg:%'")}
    for nome in config.CHAVES_PELO_SITE:
        setattr(config, nome, salvas.get(nome) or _CHAVES_DO_ENV.get(nome, ""))


@app.get("/admin/chaves", tags=["administração"])
def ver_chaves(adm: Admin):
    return {n: _mascara(getattr(config, n, "")) for n in config.CHAVES_PELO_SITE}


class Chave(BaseModel):
    nome: str
    valor: str = ""


@app.put("/admin/chaves", tags=["administração"])
def salvar_chave(dados: Chave, adm: Admin):
    if dados.nome not in config.CHAVES_PELO_SITE:
        raise HTTPException(404, "Chave desconhecida")
    valor = dados.valor.strip()
    if dados.nome == "ANTHROPIC_API_KEY" and valor and not valor.startswith("sk-ant-"):
        raise HTTPException(422, "A chave da Anthropic começa com sk-ant-")
    with banco().escrita() as con:
        con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                    ("cfg:" + dados.nome, valor))
    setattr(config, dados.nome, valor)
    return {"ok": True, "valor": _mascara(valor)}


# ---------------------------------------------------------------- contratos


def _chave_empresa(uid: int) -> str:
    return _cnpj_usuario(uid) or f"u{uid}"


def _hoje() -> date:
    return agenda.agora_br().date()


def _contrato(cid: int, u: dict) -> dict:
    with banco().conexao() as con:
        r = con.execute("SELECT * FROM contratos WHERE id=? AND empresa=?", (cid, _emp(u))).fetchone()
    if not r:
        raise HTTPException(404, "Contrato não encontrado")
    return dict(r)


def _limpar_contrato(tipo: str, dados: dict, parcial: bool = False) -> dict:
    try:
        return contratos.limpar(tipo, dados, parcial)
    except contratos.Erro as e:
        raise HTTPException(422, str(e))


@app.get("/contratos", tags=["contratos"])
def listar_contratos(u: Usuario, situacao: str | None = None, dias: int | None = None, q: str | None = None):
    """situacao: vigente, a_expirar, vencido, encerrado ou todos. dias: janela de "a expirar" (padrão: o de cada contrato)."""
    _exige(u, "contratos")
    return contratos.listar(banco(), _emp(u), _hoje(), situacao, dias, q)


COLUNAS_CONTRATO = [("numero", "Número"), ("orgao", "Órgão"), ("objeto", "Objeto"), ("processo", "Processo"),
                    ("situacao_nome", "Situação"), ("vigencia_inicio", "Início"), ("vigencia_atual", "Vigência até"),
                    ("dias_restantes", "Dias restantes"), ("valor_inicial", "Valor inicial"), ("valor_atual", "Valor atual"),
                    ("n_aditivos", "Aditivos"), ("faturado", "Faturado"), ("recebido", "Recebido"), ("a_receber", "A receber"),
                    ("saldo", "Saldo do contrato"), ("gestor_nome", "Gestor"), ("gestor_email", "E-mail do gestor")]


@app.get("/contratos/exportar", tags=["contratos"])
def exportar_contratos(u: Usuario, situacao: str | None = None, dias: int | None = None, q: str | None = None):
    _exige(u, "contratos")
    itens = contratos.listar(banco(), _emp(u), _hoje(), situacao, dias, q)["itens"]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([c[1] for c in COLUNAS_CONTRATO])
    for x in itens:
        linha = []
        for k, _ in COLUNAS_CONTRATO:
            v = x.get(k)
            if isinstance(v, float):
                v = f"{v:.2f}".replace(".", ",")
            elif isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                v = f"{v[8:10]}/{v[5:7]}/{v[:4]}"
            linha.append("" if v is None else v)
        w.writerow(linha)
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="contratos.csv"'})


@app.get("/contratos/financeiro", tags=["contratos"])
def financeiro_dos_contratos(u: Usuario, ano: int | None = None):
    """Faturado e recebido por mês, a receber por órgão e notas fiscais atrasadas de todos os contratos."""
    _exige(u, "contratos")
    emp = _emp(u)
    f = contratos.financeiro_geral(banco(), emp, _hoje(), ano)
    t = contratos.listar(banco(), emp, _hoje())["totais"]   # contratos não encerrados
    f["totais"] = {**f.get("totais", {}), "carteira": t["valor_atual"], "saldo": t["saldo"]}
    return f


@app.post("/contratos/ler-pdf", tags=["contratos"])
def ler_contrato_pdf(dados: dict, u: Usuario):
    """A IA lê o PDF do contrato e devolve os campos para preencher o cadastro (nada é salvo aqui)."""
    _exige(u, "contratos")
    _exige(u, "ia")
    arq = dados.get("arquivo") or {}
    try:
        conteudo = base64.b64decode(arq.get("conteudo") or "", validate=False)
    except (ValueError, TypeError):
        raise HTTPException(422, "Arquivo inválido")
    if not conteudo:
        raise HTTPException(422, "Envie o PDF do contrato")
    if not ia.configurada():
        raise HTTPException(503, "A leitura por IA precisa da chave da IA (Administração › Integrações)")
    try:
        return ia.ler_contrato(conteudo, arq.get("nome") or "")
    except ia.FalhaIA as e:
        raise HTTPException(502, str(e))


@app.post("/contratos/importar", tags=["contratos"], status_code=202)
def importar_contratos(u: Usuario):
    """Busca no Compras.gov.br os contratos federais em que o CNPJ da empresa é o fornecedor (roda em segundo plano)."""
    _exige(u, "contratos")
    cnpj = (u.get("ver_cnpj") or _cnpj_usuario(u["uid"]))
    if not cnpj:
        raise HTTPException(422, "Cadastre o CNPJ da empresa em Minha conta para importar os contratos")
    uid = u["uid"]

    def tarefa():
        try:
            r = contratos.importar_comprasgov(banco(), cnpj, cnpj, uid)
            avisos.notificar(banco(), uid, "Importação de contratos concluída",
                             f"{r['novos']} contrato(s) novo(s), {r['atualizados']} completado(s) e {r['itens']} item(ns) de planilha.")
        except Exception as e:
            log.warning("Importação de contratos falhou: %s", e)
            avisos.notificar(banco(), uid, "Importação de contratos não terminou",
                             "O Compras.gov.br não respondeu agora. Tente de novo mais tarde.")
    threading.Thread(target=tarefa, daemon=True).start()
    return {"ok": True, "mensagem": "Buscando seus contratos no Compras.gov.br. Avisamos no sino quando terminar."}


@app.post("/contratos", tags=["contratos"], status_code=201)
def criar_contrato(dados: dict, u: Usuario):
    _exige(u, "contratos")
    lic_id = str(dados.get("licitacao_id") or "").strip()
    if lic_id:  # criar a partir de uma licitação ganha: já vem com órgão, objeto e valor
        try:
            lic = _licitacao(lic_id)
            dados = {"orgao": lic.get("orgao_nome"), "orgao_cnpj": lic.get("orgao_cnpj"), "objeto": lic.get("objeto"),
                     "modalidade": lic.get("modalidade"), "valor_inicial": lic.get("valor_estimado"),
                     **{k: v for k, v in dados.items() if v not in (None, "")}}
        except HTTPException:
            pass
    c = _limpar_contrato("contratos", dados)
    c.setdefault("status", "ativo")
    c["status"] = c["status"] or "ativo"
    if c.get("avisar_dias") is None:
        c["avisar_dias"] = 90
    cols = ["empresa", "usuario_id", *c]
    with banco().escrita() as con:
        cid = con.execute(f"INSERT INTO contratos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                          [_emp(u), u["uid"], *c.values()]).lastrowid
    return {"id": cid}


@app.get("/contratos/{cid}", tags=["contratos"])
def ver_contrato(cid: int, u: Usuario):
    _exige(u, "contratos")
    d = contratos.detalhe(banco(), _emp(u), cid, _hoje())
    if not d:
        raise HTTPException(404, "Contrato não encontrado")
    return d


@app.put("/contratos/{cid}", tags=["contratos"])
def editar_contrato(cid: int, dados: dict, u: Usuario):
    _exige(u, "contratos")
    _contrato(cid, u)
    c = _limpar_contrato("contratos", dados, parcial=True)
    if "objeto" in c and not c["objeto"]:
        raise HTTPException(422, "Descreva o objeto do contrato")
    if "status" in c and not c["status"]:
        c["status"] = "ativo"
    if c:
        with banco().escrita() as con:
            con.execute(f"UPDATE contratos SET {', '.join(k + '=?' for k in c)}, atualizado_em=datetime('now') WHERE id=?",
                        [*c.values(), cid])
    return {"ok": True}


def _arquivos_do_contrato(con, cid: int) -> list[str]:
    out = []
    for tab in ("contrato_aditivos", "contrato_registros", "contrato_financeiro"):
        out += [r[0] for r in con.execute(f"SELECT arquivo FROM {tab} WHERE contrato_id=? AND arquivo IS NOT NULL", (cid,))]
    return out


@app.delete("/contratos/{cid}", tags=["contratos"])
def remover_contrato(cid: int, u: Usuario):
    _exige(u, "contratos")
    _contrato(cid, u)
    with banco().escrita() as con:
        arqs = _arquivos_do_contrato(con, cid)
        con.execute("DELETE FROM contratos WHERE id=?", (cid,))
    for a in arqs:
        _apagar(a)
    return {"ok": True}


class Colagem(BaseModel):
    texto: str
    substituir: bool = False


@app.post("/contratos/{cid}/itens/colar", tags=["contratos"])
def colar_planilha(cid: int, dados: Colagem, u: Usuario):
    """Cole as linhas do Excel: [item] descrição, unidade, quantidade, valor unitário."""
    _exige(u, "contratos")
    _contrato(cid, u)
    itens = contratos.ler_planilha(dados.texto)
    if not itens:
        raise HTTPException(422, "Não reconheci nenhuma linha. Copie do Excel as colunas: descrição, unidade, quantidade e valor unitário.")
    with banco().escrita() as con:
        if dados.substituir:
            con.execute("DELETE FROM contrato_itens WHERE contrato_id=?", (cid,))
        con.executemany("INSERT INTO contrato_itens (contrato_id, numero, descricao, unidade, quantidade, valor_unitario) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(cid, i["numero"], i["descricao"], i["unidade"], i["quantidade"], i["valor_unitario"]) for i in itens])
    return {"ok": True, "itens": len(itens)}


class EmailContrato(BaseModel):
    para: str
    assunto: str = Field(min_length=1, max_length=200)
    texto: str = Field(min_length=1)


@app.post("/contratos/{cid}/email", tags=["contratos"])
def enviar_email_contrato(cid: int, dados: EmailContrato, u: Usuario):
    """Manda um e-mail pelo Spy (precisa do SMTP configurado) e guarda no histórico do contrato."""
    _exige(u, "contratos")
    _contrato(cid, u)
    try:
        para = cadastro.email(dados.para)
    except cadastro.Invalido as e:
        raise HTTPException(422, str(e))
    if not avisos.email_configurado():
        raise HTTPException(503, "O envio de e-mail não está configurado no servidor. Registre o e-mail manualmente.")
    if not avisos.enviar_email(para, dados.assunto, dados.texto):
        raise HTTPException(502, "O servidor de e-mail recusou o envio. Tente de novo.")
    with banco().escrita() as con:
        rid = con.execute("INSERT INTO contrato_registros (contrato_id, tipo, titulo, data, de_para, texto, usuario_id) "
                          "VALUES (?, 'email', ?, ?, ?, ?, ?)",
                          (cid, dados.assunto, _hoje().isoformat(), "Para: " + para, dados.texto, u["uid"])).lastrowid
    return {"ok": True, "id": rid}


TIPOS_CONTRATO = TIPOS_OK | {".xlsx", ".xls", ".csv", ".eml", ".msg", ".html", ".odt", ".ods"}


def _anexar(sub: str, cid: int, sid: int, arq: dict | None) -> tuple[str, str] | None:
    if not arq or not arq.get("conteudo"):
        return None
    if sub not in contratos.COM_ARQUIVO:
        raise HTTPException(422, "Esse registro não aceita arquivo")
    return _guardar(f"contratos/{cid}", f"{sub}-{sid}", Arquivo(nome=arq.get("nome") or "arquivo", conteudo=arq["conteudo"]),
                    tipos=TIPOS_CONTRATO, max_mb=25)


def _sub(sub: str) -> str:
    if sub not in contratos.TABELAS:
        raise HTTPException(404, "Parte do contrato desconhecida")
    return contratos.TABELAS[sub]


@app.post("/contratos/{cid}/{sub}", tags=["contratos"], status_code=201)
def criar_parte(cid: int, sub: str, dados: dict, u: Usuario):
    """sub: itens, aditivos, registros (e-mails, notificações, documentos) ou financeiro. Pode vir "arquivo": {nome, conteudo}."""
    _exige(u, "contratos")
    tab = _sub(sub)
    _contrato(cid, u)
    v = _limpar_contrato(sub, dados)
    if sub == "registros":
        v["usuario_id"] = u["uid"]
        if v.get("tipo") == "notificacao" and not v.get("situacao"):
            v["situacao"] = "pendente"
        v["data"] = v.get("data") or _hoje().isoformat()
    if sub == "financeiro" and v.get("tipo") == "nota_fiscal" and not v.get("situacao"):
        v["situacao"] = "pendente"
    cols = ["contrato_id", *v]
    with banco().escrita() as con:
        sid = con.execute(f"INSERT INTO {tab} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", [cid, *v.values()]).lastrowid
    try:
        guardado = _anexar(sub, cid, sid, dados.get("arquivo"))
    except HTTPException:
        with banco().escrita() as con:
            con.execute(f"DELETE FROM {tab} WHERE id=?", (sid,))
        raise
    if guardado:
        with banco().escrita() as con:
            con.execute(f"UPDATE {tab} SET arquivo=?, arquivo_nome=? WHERE id=?", (*guardado, sid))
    with banco().escrita() as con:
        con.execute("UPDATE contratos SET atualizado_em=datetime('now') WHERE id=?", (cid,))
    return {"id": sid}


def _parte(tab: str, cid: int, sid: int) -> dict:
    with banco().conexao() as con:
        r = con.execute(f"SELECT * FROM {tab} WHERE id=? AND contrato_id=?", (sid, cid)).fetchone()
    if not r:
        raise HTTPException(404, "Registro não encontrado")
    return dict(r)


@app.put("/contratos/{cid}/{sub}/{sid}", tags=["contratos"])
def editar_parte(cid: int, sub: str, sid: int, dados: dict, u: Usuario):
    _exige(u, "contratos")
    tab = _sub(sub)
    _contrato(cid, u)
    atual = _parte(tab, cid, sid)
    v = _limpar_contrato(sub, dados, parcial=True)
    for campo in contratos.OBRIGATORIOS[sub]:
        if campo in v and v[campo] in (None, ""):
            raise HTTPException(422, f"Preencha {campo}")
    guardado = _anexar(sub, cid, sid, dados.get("arquivo"))
    if guardado:
        v["arquivo"], v["arquivo_nome"] = guardado
    if v:
        with banco().escrita() as con:
            con.execute(f"UPDATE {tab} SET {', '.join(k + '=?' for k in v)} WHERE id=?", [*v.values(), sid])
    if guardado:
        _apagar(atual.get("arquivo"))
    return {"ok": True}


@app.delete("/contratos/{cid}/{sub}/{sid}", tags=["contratos"])
def remover_parte(cid: int, sub: str, sid: int, u: Usuario):
    _exige(u, "contratos")
    tab = _sub(sub)
    _contrato(cid, u)
    atual = _parte(tab, cid, sid)
    with banco().escrita() as con:
        con.execute(f"DELETE FROM {tab} WHERE id=?", (sid,))
    _apagar(atual.get("arquivo"))
    return {"ok": True}


@app.get("/contratos/{cid}/{sub}/{sid}/arquivo", tags=["contratos"])
def baixar_parte(cid: int, sub: str, sid: int, u: Usuario):
    _exige(u, "contratos")
    tab = _sub(sub)
    _contrato(cid, u)
    atual = _parte(tab, cid, sid)
    if not (atual.get("arquivo") and os.path.exists(atual["arquivo"])):
        raise HTTPException(404, "Nenhum arquivo anexado")
    return FileResponse(atual["arquivo"], filename=atual.get("arquivo_nome") or os.path.basename(atual["arquivo"]))


# ---------------------------------------------------------------- painel inicial


@app.get("/painel", tags=["painel"])
def painel(u: Usuario):
    """Resumo do dia: o que pede atenção em cada módulo liberado."""
    uid, mods = u["uid"], u.get("_mods")
    if mods is None:
        with banco().conexao() as con:
            mods = _mods(con, con.execute("SELECT admin, modulos, cnpj FROM usuarios WHERE id=?", (uid,)).fetchone())
    agora = agenda.agora_br()
    hoje = agora.date()
    agora_s = agora.strftime("%Y-%m-%d %H:%M:%S")
    out: dict = {"hoje": hoje.isoformat(), "modulos": mods}
    with banco().conexao() as con:
        r = con.execute("SELECT nome, usuario FROM usuarios WHERE id=?", (uid,)).fetchone()
        out["nome"] = (r["nome"] or r["usuario"]) if r else ""
        out["notificacoes"] = con.execute("SELECT COUNT(*) FROM notificacoes WHERE usuario_id=? AND lida=0", (uid,)).fetchone()[0]
        if "licitacoes" in mods:
            sete = (agora + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            out["licitacoes"] = {
                **busca.contagens(banco(), agora_s, sete),
                "funil": {e: 0 for e in agenda.ETAPAS},
                "alertas": con.execute("SELECT COUNT(*) FROM buscas WHERE usuario_id=? AND alerta=1", (uid,)).fetchone()[0],
            }
            for e, n in con.execute("SELECT etapa, COUNT(*) FROM salvos WHERE usuario_id=? GROUP BY etapa", (_amb(u),)):
                out["licitacoes"]["funil"][e or "analisando"] = n
            # minhas licitações (carteira da empresa): as que abrem hoje e as desta semana (segunda a domingo)
            seg = hoje - timedelta(days=hoje.weekday())
            dom = seg + timedelta(days=6)
            base = ("SELECT COUNT(*) FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id WHERE s.usuario_id=? "
                    "AND s.etapa NOT IN ('perdeu','desistiu') AND date(l.data_sessao) BETWEEN ? AND ?")
            out["licitacoes"]["minhas_hoje"] = con.execute(base, (_amb(u), hoje.isoformat(), hoje.isoformat())).fetchone()[0]
            out["licitacoes"]["minhas_semana"] = con.execute(base, (_amb(u), seg.isoformat(), dom.isoformat())).fetchone()[0]
            out["licitacoes"]["semana"] = [seg.isoformat(), dom.isoformat()]
            out["licitacoes"]["sugestoes"] = None
            out["licitacoes"]["proximas"] = [busca.formatar(dict(x)) for x in con.execute(
                "SELECT l.*, s.etapa FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id WHERE s.usuario_id=? "
                "AND s.etapa NOT IN ('perdeu','desistiu') AND l.data_sessao >= ? ORDER BY l.data_sessao LIMIT 5", (_amb(u), agora_s))]
        if "certidoes" in mods:
            docs = [dict(x) for x in con.execute("SELECT id, nome, validade, avisar_dias FROM documentos WHERE usuario_id=? ORDER BY validade", (_amb(u),))]
            for d in docs:
                d["dias"] = (date.fromisoformat(d["validade"]) - hoje).days
            out["certidoes"] = {"total": len(docs), "vencidas": sum(1 for d in docs if d["dias"] < 0),
                                "a_vencer": sum(1 for d in docs if 0 <= d["dias"] <= d["avisar_dias"]),
                                "atencao": [d for d in docs if d["dias"] <= d["avisar_dias"]][:5]}
        if "agenda" in mods:
            out["agenda"] = [dict(x) for x in con.execute(
                "SELECT id, titulo, inicio FROM eventos WHERE usuario_id=? AND inicio >= ? AND inicio < date(?, '+8 day') ORDER BY inicio LIMIT 5",
                (None if u.get("ver_cnpj") else uid, agora_s, hoje.isoformat()))]   # eventos são pessoais
    if "licitacoes" in mods:
        try:
            sg = sugestoes.sugerir(banco(), uid, agora.replace(tzinfo=None), 5)
            out["licitacoes"]["sugestoes"] = {"configurado": sg["configurado"], "total": sg.get("total", 0), "itens": sg["itens"]}
        except Exception as e:
            log.warning("Sugestões do painel falharam: %s", e)
    if "contratos" in mods:
        lc = contratos.listar(banco(), _emp(u), hoje)
        atencao = [c for c in lc["itens"] if c["situacao"] in ("a_expirar", "vencido") or c["notificacoes_pendentes"] or c["nfs_vencidas"]]
        out["contratos"] = {"contagem": lc["contagem"], "totais": lc["totais"],
                            "nfs_vencidas": sum(c["nfs_vencidas"] for c in lc["itens"]),
                            "notificacoes_pendentes": sum(c["notificacoes_pendentes"] for c in lc["itens"]),
                            "atencao": [{k: c.get(k) for k in ("id", "numero", "orgao", "objeto", "situacao", "situacao_nome", "dias_restantes",
                                                              "vigencia_atual", "notificacoes_pendentes", "proximo_prazo", "nfs_vencidas")}
                                        for c in atencao[:5]]}
    return out


# ---------------------------------------------------------------- backup


@app.post("/admin/backup", tags=["administração"])
def backup_agora(adm: Admin):
    caminho = agenda.fazer_backup(banco())
    return {"ok": True, "arquivo": os.path.basename(caminho)}


@app.get("/admin/backup", tags=["administração"])
def baixar_backup(adm: Admin):
    caminho = agenda.ultimo_backup(banco()) or agenda.fazer_backup(banco())
    return FileResponse(caminho, filename=os.path.basename(caminho), media_type="application/octet-stream")


@app.get("/admin/copia", tags=["administração"])
def situacao_da_copia(adm: Admin):
    return copia.situacao(banco())


@app.post("/admin/copia", tags=["administração"])
def copiar_agora(adm: Admin):
    """Faz, confere e manda para fora uma cópia completa agora."""
    return copia.rodar(banco(), novo=True)


@app.get("/admin/copia/baixar", tags=["administração"])
def baixar_copia_completa(adm: Admin):
    try:
        caminho, _ = copia.montar(banco(), novo=True)
    except copia.ErroCopia as e:
        raise HTTPException(500, str(e))
    return FileResponse(caminho, filename=f"spy-completa-{_hoje().isoformat()}.zip", media_type="application/zip")


# ---------------------------------------------------------------- privacidade (LGPD)

PEDIDOS_LGPD = {"exclusao": "Excluir meus dados", "correcao": "Corrigir meus dados", "informacao": "Saber como meus dados são usados"}


@app.get("/conta/meus-dados", tags=["conta"])
def baixar_meus_dados(u: Usuario):
    """Tudo o que o Spy guarda ligado à pessoa que está conectada, em um arquivo."""
    uid = u["uid"]
    with banco().conexao() as con:
        def tab(sql):
            return [dict(r) for r in con.execute(sql, (uid,))]
        d = {"cadastro": tab("SELECT nome, email, cpf, cnpj, whatsapp, cargo, criado_em, ultimo_acesso FROM usuarios WHERE id=?"),
             "aceite_dos_termos": tab("SELECT versao, ip, quando FROM aceites WHERE usuario_id=?"),
             "aparelhos": tab("SELECT aparelho, ip, criada_em, ultimo_uso FROM sessoes WHERE usuario_id=?"),
             "buscas_salvas": tab("SELECT nome, filtros, alerta, criado_em FROM buscas WHERE usuario_id=?"),
             "agenda": tab("SELECT titulo, descricao, inicio, criado_em FROM eventos WHERE usuario_id=?"),
             "avisos_recebidos": tab("SELECT titulo, texto, criada_em FROM notificacoes WHERE usuario_id=?"),
             "mensagens_no_chat": tab("SELECT canal, texto, criada_em FROM chat_mensagens WHERE usuario_id=? AND apagada=0"),
             "pedidos_de_privacidade": tab("SELECT tipo, texto, criado_em, atendido_em FROM pedidos_privacidade WHERE usuario_id=?")}
    return Response(json.dumps(d, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="meus-dados-spy.json"'})


class PedidoPrivacidade(BaseModel):
    tipo: str
    texto: str = Field(default="", max_length=1000)


@app.post("/conta/privacidade", tags=["conta"], status_code=201)
def pedir_privacidade(dados: PedidoPrivacidade, u: Usuario):
    if dados.tipo not in PEDIDOS_LGPD:
        raise HTTPException(422, "Escolha o tipo do pedido")
    with banco().escrita() as con:
        if con.execute("SELECT 1 FROM pedidos_privacidade WHERE usuario_id=? AND tipo=? AND atendido_em IS NULL", (u["uid"], dados.tipo)).fetchone():
            raise HTTPException(409, "Você já tem um pedido igual em andamento.")
        p = con.execute("SELECT nome, email, usuario FROM usuarios WHERE id=?", (u["uid"],)).fetchone()
        con.execute("INSERT INTO pedidos_privacidade (usuario_id, nome, email, tipo, texto) VALUES (?, ?, ?, ?, ?)",
                    (u["uid"], p["nome"], p["email"] or p["usuario"], dados.tipo, dados.texto.strip()))
    vigia.avisar_donos(banco(), "Pedido de privacidade (LGPD)",
                       f"{p['nome'] or p['usuario']} pediu: {PEDIDOS_LGPD[dados.tipo]}. Veja em Administração › Pedidos de privacidade.")
    return {"ok": True}


@app.get("/admin/privacidade", tags=["administração"])
def pedidos_de_privacidade(adm: Admin):
    with banco().conexao() as con:
        return [{**dict(r), "tipo_nome": PEDIDOS_LGPD.get(r["tipo"], r["tipo"])} for r in con.execute(
            "SELECT * FROM pedidos_privacidade ORDER BY atendido_em IS NOT NULL, id DESC LIMIT 50")]


@app.post("/admin/privacidade/{pid}/atendido", tags=["administração"])
def pedido_atendido(pid: int, adm: Admin):
    with banco().escrita() as con:
        if not con.execute("UPDATE pedidos_privacidade SET atendido_em=datetime('now') WHERE id=? AND atendido_em IS NULL", (pid,)).rowcount:
            raise HTTPException(404, "Pedido não encontrado")
    return {"ok": True}


# ---------------------------------------------------------------- site

SITE = os.path.join(os.path.dirname(__file__), "static", "index.html")


@app.post("/entrar/guardar", include_in_schema=False)
def guardar_senha_no_navegador():
    """Só existe para o navegador oferecer "guardar senha" depois do login (o login de verdade é feito em /auth/login).
    Não lê, não guarda e não registra nada do que chega."""
    return Response(status_code=204)


@app.get("/", include_in_schema=False)
def site(request: Request = None):
    """A página do Spy. O navegador confere se mudou; se não mudou, não baixa de novo (são 500 KB)."""
    st = os.stat(SITE)
    marca = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    cab = {"Cache-Control": "no-cache", "ETag": f'"{marca}"'}
    if request is not None and marca in (request.headers.get("if-none-match") or ""):
        return Response(status_code=304, headers=cab)
    return FileResponse(SITE, headers=cab)


ESTATICOS = os.path.join(os.path.dirname(__file__), "static")


@app.get("/termos", include_in_schema=False)
def termos_de_uso():
    return FileResponse(os.path.join(ESTATICOS, "termos.html"), media_type="text/html")


@app.get("/privacidade", include_in_schema=False)
def politica_de_privacidade():
    return FileResponse(os.path.join(ESTATICOS, "privacidade.html"), media_type="text/html")


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifesto():
    return FileResponse(os.path.join(ESTATICOS, "manifest.webmanifest"), media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(os.path.join(ESTATICOS, "sw.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/icones/{nome}", include_in_schema=False)
def icone(nome: str):
    if not re.fullmatch(r"[a-z0-9\-]+\.png", nome):
        raise HTTPException(404)
    caminho = os.path.join(ESTATICOS, "icones", nome)
    if not os.path.exists(caminho):
        raise HTTPException(404)
    return FileResponse(caminho, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


# A rota genérica de detalhe fica por último: o ID do PNCP tem barra e engoliria /analise, /edital etc.


@app.get("/licitacoes/{lic_id:path}", tags=["licitações"])
def detalhe(lic_id: str, u: Usuario):
    _exige(u, "licitacoes")
    lic = _licitacao(lic_id)
    with banco().conexao() as con:
        lic["salvo"] = bool(con.execute(
            "SELECT 1 FROM salvos WHERE usuario_id=? AND licitacao_id=?", (_amb(u), lic_id)).fetchone())
    return lic
