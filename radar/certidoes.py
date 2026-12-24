"""Certidões emitidas automaticamente pelo CNPJ da empresa.

Os sites oficiais (Receita, Caixa, TST) têm verificação anti-robô; por isso a emissão automática usa um provedor
contratado que tem acesso autorizado a essas fontes (Infosimples). Sem o token, o Spy continua com as certidões manuais.
"""
import json
import logging
import os
import re
import secrets
import urllib.parse
import urllib.request
from datetime import date, timedelta

from . import auth, avisos, config
from .db import Banco

log = logging.getLogger("radar.certidoes")

API = "https://api.infosimples.com/api/v2/consultas/"

# tipo -> (serviço no provedor, nome do documento, validade usual em dias, parâmetros extras)
TIPOS = {
    "federal": ("receita-federal/pgfn", "CND Federal (Receita/PGFN)", 180, {"preferencia_emissao": "2via"}),
    "fgts": ("caixa/regularidade", "Certificado de Regularidade do FGTS (CRF)", 30, {}),
    "trabalhista": ("tribunal/tst/cndt", "CNDT – Débitos Trabalhistas", 180, {}),
}
ORDEM = ["federal", "fgts", "trabalhista"]


class Falha(RuntimeError):
    pass


def configurado() -> bool:
    return bool(config.CERTIDOES_TOKEN)


def _datas(texto: str) -> list[date]:
    achadas = []
    for d, m, a in re.findall(r"(\d{2})/(\d{2})/(\d{4})", texto or ""):
        try:
            achadas.append(date(int(a), int(m), int(d)))
        except ValueError:
            pass
    for a, m, d in re.findall(r"(\d{4})-(\d{2})-(\d{2})", texto or ""):
        try:
            achadas.append(date(int(a), int(m), int(d)))
        except ValueError:
            pass
    return achadas


def ler_resultado(tipo: str, dados: dict, hoje: date | None = None) -> dict:
    """Validade, situação e código a partir da resposta do provedor (os nomes variam por certidão)."""
    hoje = hoje or date.today()
    validade = None
    for k, v in dados.items():
        if "validade" in k.lower() and isinstance(v, (str, int)):
            ds = [d for d in _datas(str(v)) if d >= hoje - timedelta(days=1)]
            if ds:
                validade = max(ds)
                break
    if not validade:
        validade = hoje + timedelta(days=TIPOS[tipo][2])
    texto = " ".join(str(v) for k, v in dados.items() if isinstance(v, str) and k in (
        "situacao", "tipo", "descricao", "mensagem", "certidao", "status", "conclusao")).lower()
    negativa = dados.get("conseguiu_emitir_certidao_negativa")
    if negativa is None:
        negativa = bool(re.search(r"negativa|regular|nada consta|n[aã]o consta", texto)) and \
            not re.search(r"irregular|positiva(?! com efeito)|consta(m)? d[eé]bito", texto)
    codigo = next((str(dados[k]) for k in ("certidao_codigo", "codigo_controle", "numero_certidao", "certificacao",
                                           "numero", "codigo") if dados.get(k)), None)
    return {"validade": validade.isoformat(), "negativa": bool(negativa), "codigo": codigo,
            "situacao": "regular" if negativa else "pendente"}


def _post(servico: str, campos: dict) -> dict:
    corpo = urllib.parse.urlencode({"token": config.CERTIDOES_TOKEN, "timeout": 300, **campos}).encode()
    req = urllib.request.Request(API + servico, data=corpo, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Spy/1.0"})
    with urllib.request.urlopen(req, timeout=330) as r:
        return json.loads(r.read())


def _baixar(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "Spy/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        tipo = (r.headers.get("Content-Type") or "").lower()
        dados = r.read()
    ext = ".pdf" if ("pdf" in tipo or dados[:4] == b"%PDF") else ".html" if "html" in tipo else \
        (os.path.splitext(urllib.parse.urlparse(url).path)[1].lower() or ".html")
    return dados, ext


def emitir(banco: Banco, usuario_id: int, tipo: str, cnpj: str) -> dict:
    """Emite (ou pega a 2ª via válida), guarda o arquivo e atualiza o documento na lista de certidões."""
    if tipo not in TIPOS:
        raise Falha("Certidão desconhecida")
    if not configurado():
        raise Falha("Emissão automática não configurada")
    servico, nome, _, extras = TIPOS[tipo]
    resp = _post(servico, {"cnpj": cnpj, **extras})
    if resp.get("code") != 200 or not resp.get("data"):
        raise Falha(resp.get("code_message") or f"O provedor respondeu código {resp.get('code')}")
    info = ler_resultado(tipo, resp["data"][0])
    arquivo = arquivo_nome = None
    for url in resp.get("site_receipts") or []:
        try:
            conteudo, ext = _baixar(url)
            pasta = os.path.join(config.ARQUIVOS, "certidoes")
            os.makedirs(pasta, exist_ok=True)
            arquivo = os.path.join(pasta, f"u{usuario_id}-auto-{tipo}-{secrets.token_hex(4)}{ext}")
            with open(arquivo, "wb") as f:
                f.write(conteudo)
            arquivo_nome = f"{nome.split(' (')[0].replace('–', '-')} {info['validade']}{ext}"
            break
        except Exception as e:
            log.warning("Comprovante da certidão %s não baixado: %s", tipo, e)
    with banco.escrita() as con:
        r = con.execute("SELECT id, arquivo FROM documentos WHERE usuario_id=? AND auto_tipo=?", (usuario_id, tipo)).fetchone()
        obs = "Emitida automaticamente" + ("" if info["negativa"] else " · ATENÇÃO: não saiu negativa, confira as pendências")
        if r:
            con.execute("UPDATE documentos SET validade=?, situacao=?, codigo=?, emitida_em=datetime('now'), observacao=?, "
                        "ultimo_aviso=NULL, arquivo=COALESCE(?, arquivo), arquivo_nome=COALESCE(?, arquivo_nome) WHERE id=?",
                        (info["validade"], info["situacao"], info["codigo"], obs, arquivo, arquivo_nome, r["id"]))
            antigo = r["arquivo"] if arquivo else None
            did = r["id"]
        else:
            did = con.execute("INSERT INTO documentos (usuario_id, nome, validade, observacao, avisar_dias, auto_tipo, situacao, "
                              "codigo, emitida_em, arquivo, arquivo_nome, chave) VALUES (?, ?, ?, ?, 7, ?, ?, ?, datetime('now'), ?, ?, ?)",
                              (usuario_id, nome, info["validade"], obs, tipo, info["situacao"], info["codigo"], arquivo,
                               arquivo_nome, tipo)).lastrowid
            antigo = None
    if antigo and antigo != arquivo and os.path.exists(antigo):
        os.remove(antigo)
    return {"id": did, "tipo": tipo, "nome": nome, **info, "arquivo": bool(arquivo)}


def situacao(banco: Banco, usuario_id: int) -> list[dict]:
    with banco.conexao() as con:
        docs = {r["auto_tipo"]: dict(r) for r in con.execute(
            "SELECT id, auto_tipo, validade, situacao, emitida_em, arquivo_nome FROM documentos "
            "WHERE usuario_id=? AND auto_tipo IS NOT NULL", (usuario_id,))}
    return [{"tipo": t, "nome": TIPOS[t][1], "documento": docs.get(t)} for t in ORDEM]


def renovar(banco: Banco, hoje: date | None = None) -> dict:
    """Roda uma vez por dia: emite o que falta e renova o que vai vencer em poucos dias."""
    if not configurado():
        return {"configurado": False}
    hoje = hoje or date.today()
    limite = (hoje + timedelta(days=config.CERTIDOES_RENOVAR_DIAS)).isoformat()
    with banco.conexao() as con:
        usuarios = [dict(r) for r in con.execute(
            "SELECT id, cnpj FROM usuarios WHERE certidoes_auto=1 AND ativo=1 AND cnpj IS NOT NULL AND cnpj<>'' "
            "AND (admin=1 OR modulos IS NULL OR modulos LIKE '%\"certidoes\"%')")]
    emitidas, falhas = 0, 0
    for u in usuarios:
        atuais = {d["tipo"]: d["documento"] for d in situacao(banco, u["id"])}
        for tipo in ORDEM:
            doc = atuais.get(tipo)
            if doc and doc["validade"] > limite:
                continue
            try:
                r = emitir(banco, u["id"], tipo, u["cnpj"])
                emitidas += 1
                if not r["negativa"]:
                    with banco.conexao() as con:
                        equipe = auth.equipe_do_ambiente(con, u["id"], "certidoes")
                    for uid in equipe:
                        avisos.avisar(banco, uid, f"Certidão com pendência: {r['nome']}",
                                      "A emissão automática não saiu negativa. Abra a certidão no Spy e confira as pendências.")
            except Exception as e:
                falhas += 1
                log.warning("Certidão %s do usuário %s não emitida: %s", tipo, u["id"], e)
    return {"configurado": True, "emitidas": emitidas, "falhas": falhas}
