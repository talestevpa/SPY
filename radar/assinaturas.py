"""Venda do Spy: empresas assinantes, teste grátis, cobrança mensal pelo Asaas e nota fiscal de serviço (NFS-e).

Regras de acesso (por CNPJ da empresa):
- cortesia: libera sempre (clientes criados antes da cobrança, parceiros);
- bloqueada: não libera (bloqueio manual do dono do Spy);
- pago até uma data futura: libera;
- teste grátis dentro do prazo: libera;
- pagamento atrasado: libera por alguns dias de tolerância e depois bloqueia.
"""
import calendar
import json
import time
import logging
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from . import config
from .db import Banco

log = logging.getLogger("radar.assinaturas")

ESQUEMA = """
CREATE TABLE IF NOT EXISTS assinantes (
    cnpj             TEXT PRIMARY KEY,
    razao_social     TEXT,
    email            TEXT,
    telefone         TEXT,
    responsavel      TEXT,
    status           TEXT NOT NULL DEFAULT 'teste',   -- teste, ativa, cancelada, bloqueada, cortesia
    teste_ate        TEXT,
    pago_ate         TEXT,
    valor            REAL,                             -- preço próprio (vazio = preço do plano)
    asaas_cliente    TEXT,
    asaas_assinatura TEXT,
    observacoes      TEXT,
    origem           TEXT NOT NULL DEFAULT 'site',      -- site, admin, migracao
    criado_em        TEXT NOT NULL DEFAULT (datetime('now')),
    atualizado_em    TEXT,
    cancelado_em     TEXT
);
CREATE TABLE IF NOT EXISTS pagamentos (
    id           TEXT PRIMARY KEY,                     -- id do Asaas (ou manual-...)
    cnpj         TEXT NOT NULL,
    assinatura   TEXT,
    valor        REAL NOT NULL DEFAULT 0,
    valor_liquido REAL,
    vencimento   TEXT,
    pago_em      TEXT,
    status       TEXT NOT NULL,                        -- PENDING, RECEIVED, CONFIRMED, OVERDUE, REFUNDED...
    forma        TEXT,                                 -- PIX, BOLETO, CREDIT_CARD, UNDEFINED, MANUAL
    link         TEXT,
    descricao    TEXT,
    nota_id      TEXT,
    nota_status  TEXT,
    nota_numero  TEXT,
    nota_pdf     TEXT,
    nota_erro    TEXT,
    criado_em    TEXT NOT NULL DEFAULT (datetime('now')),
    atualizado_em TEXT
);
CREATE INDEX IF NOT EXISTS ix_pag_cnpj ON pagamentos(cnpj, vencimento);
CREATE TABLE IF NOT EXISTS assinatura_eventos (
    id     INTEGER PRIMARY KEY,
    cnpj   TEXT NOT NULL,
    tipo   TEXT NOT NULL,
    texto  TEXT,
    quando TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_aev_cnpj ON assinatura_eventos(cnpj, id);
CREATE TABLE IF NOT EXISTS sessoes (                  -- um registro por aparelho conectado
    sid         TEXT PRIMARY KEY,
    usuario_id  INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    aparelho    TEXT,
    ip          TEXT,
    criada_em   TEXT NOT NULL DEFAULT (datetime('now')),
    ultimo_uso  TEXT NOT NULL DEFAULT (datetime('now')),
    encerrada   INTEGER NOT NULL DEFAULT 0,
    motivo      TEXT
);
CREATE INDEX IF NOT EXISTS ix_ses_usuario ON sessoes(usuario_id, encerrada);
CREATE TABLE IF NOT EXISTS checkouts (                -- página do Asaas onde o cliente cadastra o cartão (o Spy não vê o número)
    id         TEXT PRIMARY KEY,
    cnpj       TEXT NOT NULL,
    ciclo      TEXT NOT NULL,
    faixa      TEXT NOT NULL,
    valor      REAL NOT NULL,
    primeiro   TEXT NOT NULL,                         -- data da 1ª cobrança
    status     TEXT NOT NULL DEFAULT 'aberto',        -- aberto, feito, repetido, fechado
    assinatura TEXT,
    criado_em  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_chk_cnpj ON checkouts(cnpj);
CREATE TABLE IF NOT EXISTS cadastros_pendentes (      -- cadastro do site esperando o código do e-mail
    id         TEXT PRIMARY KEY,
    email      TEXT NOT NULL,
    dados      TEXT NOT NULL,
    codigo     TEXT NOT NULL,
    tentativas INTEGER NOT NULL DEFAULT 0,
    envios     INTEGER NOT NULL DEFAULT 1,
    enviado_em REAL NOT NULL,
    vence_em   REAL NOT NULL
);
"""

PAGOS = ("RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH", "DUNNING_RECEIVED")
NOMES_STATUS_PAG = {"PENDING": "Aguardando pagamento", "RECEIVED": "Pago", "CONFIRMED": "Pago (compensando)",
                    "RECEIVED_IN_CASH": "Pago por fora", "OVERDUE": "Vencido", "REFUNDED": "Estornado",
                    "REFUND_REQUESTED": "Estorno pedido", "CHARGEBACK_REQUESTED": "Contestado no cartão",
                    "CHARGEBACK_DISPUTE": "Contestado no cartão", "DUNNING_REQUESTED": "Em negativação",
                    "DUNNING_RECEIVED": "Pago (negativação)", "AWAITING_RISK_ANALYSIS": "Em análise", "DELETED": "Cancelado"}
FORMAS = {"PIX": "Pix", "BOLETO": "Boleto", "CREDIT_CARD": "Cartão", "DEBIT_CARD": "Débito", "UNDEFINED": "Pix ou cartão",
          "MANUAL": "Registrado à mão", "TRANSFER": "Transferência", "DEPOSIT": "Depósito"}

# configurações da venda (ficam no banco, mudadas pela tela de Administração)
PADRAO = {"valor": 0.0, "valor_anual": 0.0, "dias_teste": 2, "exige_cartao": True, "valida_email": True, "tolerancia": 3, "max_usuarios": 5, "ambiente": "producao",
          "aparelhos": 1, "faixas": "",
          "descricao": "Assinatura do Spy — inteligência em licitações", "nfse_ligada": False,
          "nfse_servico_codigo": "", "nfse_servico_nome": "", "nfse_iss": 0.0, "nfse_texto": ""}


class ErroCobranca(Exception):
    """Falha ao falar com o Asaas, com mensagem pronta para mostrar."""


# ---------------------------------------------------------------- banco e configurações

def preparar(con):
    con.executescript(ESQUEMA)
    ucols = {r[1] for r in con.execute("PRAGMA table_info(usuarios)")}
    if "gestor" not in ucols:   # dono da conta da empresa (pode montar a equipe e pagar)
        con.execute("ALTER TABLE usuarios ADD COLUMN gestor INTEGER NOT NULL DEFAULT 0")
    if not con.execute("SELECT 1 FROM controle WHERE chave='mig:assinantes'").fetchone():
        # empresas que já usavam o Spy antes da cobrança ficam como cortesia (nada muda para elas)
        for (cnpj,) in con.execute("SELECT DISTINCT cnpj FROM usuarios WHERE cnpj IS NOT NULL AND cnpj<>'' AND admin=0").fetchall():
            con.execute("INSERT OR IGNORE INTO assinantes (cnpj, status, origem) VALUES (?, 'cortesia', 'migracao')", (cnpj,))
            primeiro = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 ORDER BY id LIMIT 1", (cnpj,)).fetchone()
            if primeiro:
                con.execute("UPDATE usuarios SET gestor=1 WHERE id=?", (primeiro[0],))
        con.execute("INSERT INTO controle (chave, valor) VALUES ('mig:assinantes', datetime('now'))")
    acols = {r[1] for r in con.execute("PRAGMA table_info(assinantes)")}
    for col, tipo in (("ciclo", "TEXT NOT NULL DEFAULT 'mensal'"), ("nome_fantasia", "TEXT"), ("cidade", "TEXT"), ("uf", "TEXT"),
                      ("faixa", "TEXT"), ("forma_pagto", "TEXT NOT NULL DEFAULT 'PIX'"),
                      ("exige_cartao", "INTEGER NOT NULL DEFAULT 0"), ("cartao_em", "TEXT"), ("aviso_cobranca", "TEXT"),
                      ("modulos", "TEXT")):   # módulos liberados para a empresa (NULL = todos)
        if col not in acols:
            con.execute(f"ALTER TABLE assinantes ADD COLUMN {col} {tipo}")
    if "meses" not in {r[1] for r in con.execute("PRAGMA table_info(pagamentos)")}:
        con.execute("ALTER TABLE pagamentos ADD COLUMN meses INTEGER")   # meses de acesso que o pagamento libera
    if not con.execute("SELECT 1 FROM controle WHERE chave='mig:ambientes'").fetchone():
        # um ambiente por CNPJ: os dados da equipe passam para quem cuida da conta da empresa
        for cnpj, dono in con.execute("SELECT cnpj, min(id) FROM usuarios WHERE gestor=1 AND admin=0 AND cnpj IS NOT NULL GROUP BY cnpj").fetchall():
            for (uid,) in con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 AND id<>?", (cnpj, dono)).fetchall():
                for t in ("salvos", "contatos", "documentos", "empresa", "cnpjs", "carteira_arquivos", "checklists", "boletins"):
                    con.execute(f"UPDATE OR IGNORE {t} SET usuario_id=? WHERE usuario_id=?", (dono, uid))
        con.execute("INSERT INTO controle (chave, valor) VALUES ('mig:ambientes', datetime('now'))")
    if not con.execute("SELECT 1 FROM controle WHERE chave='mig:teste2'").fetchone():   # teste grátis passou a ser de 2 dias
        con.execute("DELETE FROM controle WHERE chave='cob:dias_teste'")
        con.execute("INSERT INTO controle (chave, valor) VALUES ('mig:teste2', datetime('now'))")
    if not con.execute("SELECT 1 FROM controle WHERE chave='cob:webhook_token'").fetchone():
        con.execute("INSERT INTO controle (chave, valor) VALUES ('cob:webhook_token', ?)", (secrets.token_urlsafe(36),))


_AJ_CACHE: dict = {}


def ajustes(banco: Banco) -> dict:
    """Ajustes da venda (lidos a cada pedido; guardados por 15 s para não ir ao banco toda hora)."""
    c = _AJ_CACHE.get(banco.caminho)
    if c and time.monotonic() - c[0] < 15:
        return dict(c[1])
    a = _ler_ajustes(banco)
    _AJ_CACHE[banco.caminho] = (time.monotonic(), a)
    return dict(a)


def _ler_ajustes(banco: Banco) -> dict:
    a = dict(PADRAO)
    with banco.conexao() as con:
        for r in con.execute("SELECT chave, valor FROM controle WHERE chave LIKE 'cob:%'"):
            k = r[0][4:]
            if k in PADRAO:
                v = r[1]
                p = PADRAO[k]
                try:
                    a[k] = (v in ("1", "true", "True")) if isinstance(p, bool) else type(p)(v) if v not in (None, "") else p
                except (TypeError, ValueError):
                    a[k] = p
            elif k == "webhook_token":
                a["webhook_token"] = r[1]
    return a


def salvar_ajustes(banco: Banco, novos: dict) -> dict:
    _AJ_CACHE.pop(banco.caminho, None)
    atual = ajustes(banco)
    with banco.escrita() as con:
        for k, v in novos.items():
            if k not in PADRAO or v is None:
                continue
            if k == "faixas":
                v = limpar_faixas(v) if v not in ("", []) else ""
                con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                            ("cob:faixas", v))
                continue
            p = PADRAO[k]
            if isinstance(p, bool):
                v = "1" if v in (True, 1, "1", "true", "sim") else "0"
            elif isinstance(p, (int, float)):
                try:
                    v = float(str(v).replace(",", "."))
                except ValueError:
                    raise ErroCobranca(f"Valor inválido em {k}")
                if v < 0:
                    raise ErroCobranca("Use números positivos")
                v = str(int(v)) if isinstance(p, int) else str(round(v, 2))
            else:
                v = str(v).strip()[:500]
                if k == "ambiente" and v not in ("producao", "sandbox"):
                    raise ErroCobranca("Ambiente deve ser producao ou sandbox")
            con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                        ("cob:" + k, v))
    _AJ_CACHE.pop(banco.caminho, None)
    atual.update(ajustes(banco))
    return atual


def evento(con, cnpj: str, tipo: str, texto: str = ""):
    con.execute("INSERT INTO assinatura_eventos (cnpj, tipo, texto) VALUES (?, ?, ?)", (cnpj, tipo, texto[:500]))


# ---------------------------------------------------------------- datas e situação

def _d(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def mais_um_mes(d: date, meses: int = 1) -> date:
    m = d.month - 1 + meses
    ano, mes = d.year + m // 12, m % 12 + 1
    return date(ano, mes, min(d.day, calendar.monthrange(ano, mes)[1]))


def situacao(a: dict | None, hoje: date, tolerancia: int = 3) -> dict:
    """Se a empresa pode usar o Spy agora, e o que mostrar para ela."""
    if not a:
        return {"status": "sem_conta", "libera": True, "rotulo": "Sem assinatura", "mensagem": ""}
    st = a.get("status") or "teste"
    pago, teste = _d(a.get("pago_ate")), _d(a.get("teste_ate"))
    if st == "cortesia":
        return {"status": "cortesia", "libera": True, "rotulo": "Cortesia", "mensagem": "Acesso liberado sem cobrança."}
    if st == "bloqueada":
        return {"status": "bloqueada", "libera": False, "rotulo": "Bloqueada",
                "mensagem": "O acesso da sua empresa está suspenso. Fale com o Spy."}
    falta_cartao = bool(a.get("exige_cartao")) and not a.get("cartao_em") and not pago
    if falta_cartao and st != "cancelada":
        return {"status": "falta_cartao", "libera": False, "rotulo": "Falta o cartão",
                "mensagem": "Escolha o plano e cadastre o cartão para começar o teste grátis. Hoje não é cobrado nada."}
    if pago and pago >= hoje:
        dias = (pago - hoje).days
        if st == "cancelada":
            return {"status": "cancelada", "libera": True, "rotulo": "Cancelada", "dias": dias,
                    "mensagem": f"Assinatura cancelada. O acesso continua até {pago.strftime('%d/%m/%Y')}."}
        anual = a.get("ciclo") == "anual"
        return {"status": "ativa", "libera": True, "rotulo": "Ativa" + (" · anual" if anual else ""), "dias": dias,
                "mensagem": f"Assinatura {'anual' if anual else 'mensal'} em dia até {pago.strftime('%d/%m/%Y')}."}
    if teste and teste >= hoje and not pago:
        dias = (teste - hoje).days
        if st == "cancelada":   # cancelou no teste: o teste vai até o fim, mas não vira cobrança
            return {"status": "cancelada", "libera": True, "rotulo": "Cancelada", "dias": dias,
                    "mensagem": f"Assinatura cancelada. O teste grátis continua até {teste.strftime('%d/%m/%Y')}."}
        if a.get("cartao_em"):
            return {"status": "teste", "libera": True, "rotulo": "Teste grátis", "dias": dias,
                    "mensagem": f"Teste grátis até {teste.strftime('%d/%m/%Y')}. Nesse dia o plano é cobrado no cartão cadastrado. "
                                + (f"Para não ser cobrado, cancele até {(teste - timedelta(days=1)).strftime('%d/%m/%Y')}." if dias else "")}
        return {"status": "teste", "libera": True, "rotulo": "Teste grátis", "dias": dias,
                "mensagem": ("Seu teste grátis acaba hoje." if dias == 0 else
                             f"Seu teste grátis acaba em {dias} dia{'s' if dias > 1 else ''} ({teste.strftime('%d/%m/%Y')}).")}
    if pago and st != "cancelada" and (hoje - pago).days <= tolerancia:
        return {"status": "atrasada", "libera": True, "rotulo": "Pagamento atrasado", "dias": tolerancia - (hoje - pago).days,
                "mensagem": "A mensalidade venceu. Pague para não perder o acesso."}
    if st == "cancelada":
        return {"status": "encerrada", "libera": False, "rotulo": "Encerrada",
                "mensagem": "A assinatura da sua empresa foi encerrada. Assine de novo para voltar a usar o Spy."}
    if not pago and a.get("cartao_em"):
        if teste and (hoje - teste).days <= 1:   # o Asaas pode levar algumas horas para confirmar
            return {"status": "atrasada", "libera": True, "rotulo": "Confirmando o pagamento", "dias": 0,
                    "mensagem": "Estamos confirmando o pagamento no seu cartão."}
        return {"status": "teste_acabou", "libera": False, "rotulo": "Cartão não aprovado",
                "mensagem": "O pagamento no cartão não foi confirmado. Pague pelo botão abaixo ou fale com o Spy."}
    if not pago:
        return {"status": "teste_acabou", "libera": False, "rotulo": "Teste acabou",
                "mensagem": "Seu teste grátis acabou. Assine para continuar usando o Spy."}
    return {"status": "vencida", "libera": False, "rotulo": "Vencida",
            "mensagem": "A mensalidade está vencida. Pague para liberar o acesso de novo."}


CICLOS = {"mensal": ("MONTHLY", 1), "anual": ("YEARLY", 12)}
# formas aceitas na assinatura do Spy: só Pix e cartão (sem boleto)
FORMAS_ASSINATURA = {"PIX": "Pix", "CREDIT_CARD": "Cartão de crédito"}


def forma_valida(forma: str | None, padrao: str = "PIX") -> str:
    f = (forma or "").strip().upper()
    f = {"CARTAO": "CREDIT_CARD", "CARTÃO": "CREDIT_CARD", "CREDITO": "CREDIT_CARD", "CARD": "CREDIT_CARD"}.get(f, f)
    if not f:
        return padrao if padrao in FORMAS_ASSINATURA else "PIX"
    if f not in FORMAS_ASSINATURA:
        raise ErroCobranca("Forma de pagamento inválida: escolha Pix ou cartão de crédito")
    return f


def faixas(aj: dict) -> list[dict]:
    """Planos por quantidade de usuários. Sem faixas configuradas, vale o plano único (preço e limite gerais)."""
    try:
        lista = json.loads(aj.get("faixas") or "[]")
    except (TypeError, ValueError):
        lista = []
    lista = [f for f in lista if isinstance(f, dict) and f.get("id") and int(f.get("usuarios") or 0) > 0]
    if not lista:
        return [{"id": "unico", "nome": "Plano Spy", "usuarios": int(aj.get("max_usuarios") or 5),
                 "mensal": float(aj.get("valor") or 0), "anual": float(aj.get("valor_anual") or 0)}]
    return sorted(lista, key=lambda f: int(f["usuarios"]))


def limpar_faixas(lista) -> str:
    if not isinstance(lista, list) or not 1 <= len(lista) <= 8:
        raise ErroCobranca("Cadastre de 1 a 8 planos")
    saida, vistos = [], set()
    for i, f in enumerate(lista):
        nome = " ".join(str(f.get("nome") or "").split())[:40]
        try:
            usu = int(f.get("usuarios"))
            m = round(float(str(f.get("mensal") or 0).replace(",", ".")), 2)
            an = round(float(str(f.get("anual") or 0).replace(",", ".")), 2)
        except (TypeError, ValueError):
            raise ErroCobranca(f"Confira os números do plano {i + 1}")
        if not nome or not 1 <= usu <= 1000 or m <= 0 or an < 0:
            raise ErroCobranca(f"Plano {i + 1}: informe nome, usuários (1 a 1000) e preço mensal")
        if usu in vistos:
            raise ErroCobranca("Dois planos com a mesma quantidade de usuários")
        vistos.add(usu)
        fid = re.sub(r"[^a-z0-9]", "", str(f.get("id") or "").lower())[:20] or f"u{usu}"
        saida.append({"id": fid, "nome": nome, "usuarios": usu, "mensal": m, "anual": an})
    return json.dumps(sorted(saida, key=lambda f: f["usuarios"]), ensure_ascii=False)


def faixa_da(a: dict | None, aj: dict) -> dict:
    fs = faixas(aj)
    fid = (a or {}).get("faixa")
    return next((f for f in fs if f["id"] == fid), fs[0])


def limite_usuarios(a: dict | None, aj: dict) -> int:
    """No teste grátis e na cortesia vale o maior plano; depois, o plano contratado."""
    fs = faixas(aj)
    a = a or {}
    if a.get("status") == "cortesia" or (a.get("status") == "teste" and not a.get("pago_ate") and not a.get("faixa")):
        return max(f["usuarios"] for f in fs)
    return faixa_da(a, aj)["usuarios"]


def valor_da(a: dict, aj: dict, ciclo: str | None = None, faixa: str | None = None) -> float:
    """Preço do plano (faixa de usuários) no ciclo. O preço próprio do cliente vale para o mensal."""
    f = faixa_da({**(a or {}), **({"faixa": faixa} if faixa else {})}, aj)
    if (ciclo or (a or {}).get("ciclo") or "mensal") == "anual":
        return float(f.get("anual") or 0)
    return float((a or {}).get("valor") or f.get("mensal") or 0)


def mensal_equivalente(a: dict, aj: dict) -> float:
    v = valor_da(a, aj)
    return v / 12 if a.get("ciclo") == "anual" else v


def _desconto(m: float, an: float) -> int:
    return round((1 - an / (m * 12)) * 100) if m and an and an < m * 12 else 0


def planos(aj: dict, a: dict | None = None) -> dict:
    f = faixa_da(a, aj)
    m = valor_da(a or {}, aj, "mensal")
    an = float(f.get("anual") or 0)
    lista = [{**x, "anual_por_mes": round(x["anual"] / 12, 2) if x["anual"] else 0, "desconto_anual": _desconto(x["mensal"], x["anual"])}
             for x in faixas(aj)]
    return {"mensal": m, "anual": an, "anual_por_mes": round(an / 12, 2) if an else 0, "desconto_anual": _desconto(m, an),
            "faixa": f["id"], "faixas": lista, "tem_anual": any(x["anual"] for x in lista)}


def meses_do_pagamento(con, p: dict) -> int:
    """Quantos meses de acesso um pagamento libera: o que foi marcado na cobrança, ou o ciclo da assinatura."""
    r = con.execute("SELECT meses FROM pagamentos WHERE id=?", (p.get("id"),)).fetchone()
    if r and r[0] is not None:
        return int(r[0])
    if p.get("subscription"):
        a = con.execute("SELECT ciclo FROM assinantes WHERE asaas_assinatura=?", (p["subscription"],)).fetchone()
        return 12 if a and a[0] == "anual" else 1
    return 1


def aplicar_pagamento(con, cnpj: str, vencimento: str | None, hoje: date, meses: int = 1):
    """Pagamento confirmado: libera um mês a partir do vencimento (ou de hoje, se pagou depois de bloqueado)."""
    a = con.execute("SELECT pago_ate, teste_ate, status FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if not a:
        return None
    base = _d(vencimento) or hoje
    atual = _d(a["pago_ate"])
    if atual and atual >= base:   # pagou adiantado: soma um mês ao que já tinha
        base = atual
    if meses <= 0:
        return _d(a["pago_ate"])
    novo = mais_um_mes(base, meses)
    status = a["status"] if a["status"] in ("cortesia", "bloqueada", "cancelada") else "ativa"
    con.execute("UPDATE assinantes SET pago_ate=?, status=?, atualizado_em=datetime('now') WHERE cnpj=?",
                (novo.isoformat(), status, cnpj))
    return novo


# ---------------------------------------------------------------- Asaas

def _base(aj: dict) -> str:
    return "https://api-sandbox.asaas.com/v3" if aj.get("ambiente") == "sandbox" else "https://api.asaas.com/v3"


def configurado() -> bool:
    return bool(getattr(config, "ASAAS_API_KEY", ""))


def chamar(aj: dict, metodo: str, caminho: str, corpo: dict | None = None, abrir=None):
    """Chamada à API do Asaas. `abrir` permite simular nos testes."""
    chave = getattr(config, "ASAAS_API_KEY", "")
    if not chave:
        raise ErroCobranca("A cobrança ainda não foi ligada. Cole a chave do Asaas em Administração › Vendas.")
    req = urllib.request.Request(_base(aj) + caminho, method=metodo,
                                 data=json.dumps(corpo).encode() if corpo is not None else None,
                                 headers={"access_token": chave, "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "Spy/1.0"})
    try:
        with (abrir or urllib.request.urlopen)(req, timeout=30) as r:
            t = r.read()
            return json.loads(t) if t else {}
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read() or b"{}")
            msg = "; ".join(x.get("description", "") for x in j.get("errors") or []) or str(e)
        except Exception:
            msg = str(e)
        if e.code == 401:
            msg = "Chave do Asaas recusada. Confira se colou a chave certa (produção ou sandbox)."
        raise ErroCobranca(f"Asaas: {msg}")
    except ErroCobranca:
        raise
    except Exception as e:
        raise ErroCobranca(f"O Asaas não respondeu agora ({e}). Tente de novo em instantes.")


def garantir_cliente(con, aj: dict, a: dict, abrir=None) -> str:
    if a.get("asaas_cliente"):
        return a["asaas_cliente"]
    c = chamar(aj, "POST", "/customers", {"name": a.get("razao_social") or a.get("responsavel") or a["cnpj"],
                                          "cpfCnpj": a["cnpj"], "email": a.get("email") or None,
                                          "mobilePhone": a.get("telefone") or None, "externalReference": a["cnpj"],
                                          "notificationDisabled": False}, abrir)
    con.execute("UPDATE assinantes SET asaas_cliente=? WHERE cnpj=?", (c["id"], a["cnpj"]))
    a["asaas_cliente"] = c["id"]
    return c["id"]


def guardar_pagamento(con, p: dict, cnpj: str | None = None) -> str | None:
    """Grava (ou atualiza) uma cobrança vinda do Asaas. Devolve o CNPJ dela."""
    if not p or not p.get("id"):
        return None
    cnpj = cnpj or p.get("externalReference")
    if not cnpj and p.get("customer"):
        r = con.execute("SELECT cnpj FROM assinantes WHERE asaas_cliente=?", (p["customer"],)).fetchone()
        cnpj = r[0] if r else None
    if not cnpj and p.get("subscription"):
        r = con.execute("SELECT cnpj FROM assinantes WHERE asaas_assinatura=?", (p["subscription"],)).fetchone()
        cnpj = r[0] if r else None
    if not cnpj:
        return None
    pago = p.get("paymentDate") or p.get("clientPaymentDate") or p.get("confirmedDate")
    con.execute(
        "INSERT INTO pagamentos (id, cnpj, assinatura, valor, valor_liquido, vencimento, pago_em, status, forma, link, descricao) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET valor=excluded.valor, "
        "valor_liquido=excluded.valor_liquido, vencimento=excluded.vencimento, pago_em=excluded.pago_em, status=excluded.status, "
        "forma=excluded.forma, link=coalesce(excluded.link, pagamentos.link), atualizado_em=datetime('now')",
        (p["id"], cnpj, p.get("subscription"), float(p.get("value") or 0), p.get("netValue"), p.get("dueDate"), pago,
         p.get("status") or "PENDING", p.get("billingType"), p.get("invoiceUrl") or p.get("bankSlipUrl"), p.get("description")))
    return cnpj


def assinar(banco: Banco, cnpj: str, hoje: date, abrir=None, ciclo: str | None = None, faixa: str | None = None,
            forma: str | None = None) -> dict:
    """Cria (ou reaproveita) a assinatura no Asaas, mensal ou anual, paga por Pix ou cartão, e devolve o link da próxima cobrança.

    Ciclo fechado: o que já foi pago vale até o fim (mês ou ano). Troca de mensal para anual (ou o contrário)
    começa depois do período pago; cancelar não corta o acesso antes do fim do ciclo."""
    aj = ajustes(banco)
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if not r:
        raise ErroCobranca("Empresa não encontrada")
    a = dict(r)
    forma = forma_valida(forma, a.get("forma_pagto") or "PIX")
    ciclo = ciclo or a.get("ciclo") or "mensal"
    if ciclo not in CICLOS:
        raise ErroCobranca("Plano inválido: escolha mensal ou anual")
    fs = {f["id"]: f for f in faixas(aj)}
    faixa = faixa or (a.get("faixa") if a.get("faixa") in fs else None)
    if not faixa:   # sem escolha: o menor plano que cabe a equipe atual
        with banco.conexao() as con:
            n = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1", (cnpj,)).fetchone()[0]
        faixa = next((f["id"] for f in fs.values() if f["usuarios"] >= n), list(fs)[-1])
    if faixa not in fs:
        raise ErroCobranca("Plano não encontrado")
    with banco.conexao() as con:
        n = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1", (cnpj,)).fetchone()[0]
    if n > fs[faixa]["usuarios"]:
        raise ErroCobranca(f"Sua empresa tem {n} usuários ativos e o plano {fs[faixa]['nome']} permite {fs[faixa]['usuarios']}. "
                           "Escolha um plano maior ou bloqueie acessos em Equipe.")
    valor = valor_da({**a, "faixa": faixa}, aj, ciclo)
    if valor <= 0:
        raise ErroCobranca("O plano anual ainda não está à venda." if ciclo == "anual" else
                           "O preço do Spy ainda não foi definido. Fale com o Spy.")
    if a.get("exige_cartao") and forma == "CREDIT_CARD" and (not a.get("cartao_em") or a.get("status") == "cancelada"):
        return criar_checkout(banco, a, aj, hoje, ciclo, fs[faixa], valor, abrir)
    ativa = bool(a.get("asaas_assinatura") and a.get("status") != "cancelada")
    if ativa and (a.get("ciclo") or "mensal") == ciclo and a.get("faixa") != faixa:
        # mesma periodicidade, outra faixa: só muda o valor da assinatura (e das cobranças em aberto)
        chamar(aj, "PUT", f"/subscriptions/{a['asaas_assinatura']}", {"value": valor, "updatePendingPayments": True}, abrir)
        with banco.escrita() as con:
            antes = fs.get(a.get("faixa") or "", {}).get("nome") or "anterior"
            con.execute("UPDATE assinantes SET faixa=?, atualizado_em=datetime('now') WHERE cnpj=?", (faixa, cnpj))
            evento(con, cnpj, "plano", f"Plano trocado de {antes} para {fs[faixa]['nome']} (R$ {valor:.2f})")
        a["faixa"] = faixa
    if ativa and (a.get("forma_pagto") or "PIX") != forma and (a.get("ciclo") or "mensal") == ciclo:
        # só troca a forma de pagamento da assinatura (e das cobranças em aberto)
        chamar(aj, "PUT", f"/subscriptions/{a['asaas_assinatura']}", {"billingType": forma, "updatePendingPayments": True}, abrir)
        with banco.escrita() as con:
            con.execute("UPDATE assinantes SET forma_pagto=?, atualizado_em=datetime('now') WHERE cnpj=?", (forma, cnpj))
            evento(con, cnpj, "plano", f"Forma de pagamento trocada para {FORMAS_ASSINATURA[forma]}")
        a["forma_pagto"] = forma
    trocar = bool(ativa and (a.get("ciclo") or "mensal") != ciclo)
    if trocar:   # troca de plano: encerra a assinatura antiga (o que já foi pago continua valendo)
        try:
            chamar(aj, "DELETE", f"/subscriptions/{a['asaas_assinatura']}", None, abrir)
        except ErroCobranca as e:
            if "não encontrad" not in str(e).lower():
                raise
        with banco.escrita() as con:
            con.execute("DELETE FROM pagamentos WHERE cnpj=? AND status IN ('PENDING','OVERDUE') AND assinatura=?",
                        (cnpj, a["asaas_assinatura"]))
            evento(con, cnpj, "plano", f"Plano trocado de {a.get('ciclo') or 'mensal'} para {ciclo}")
        a["asaas_assinatura"] = None
    with banco.escrita() as con:
        garantir_cliente(con, aj, a, abrir)
        if a.get("asaas_assinatura") and a.get("status") != "cancelada":
            sub_id = a["asaas_assinatura"]
        else:
            teste = _d(a.get("teste_ate"))
            pago = _d(a.get("pago_ate"))
            primeiro = max(hoje, teste) if teste and not pago else (max(hoje, pago) if pago else hoje)
            s = chamar(aj, "POST", "/subscriptions", {
                "customer": a["asaas_cliente"], "billingType": forma, "value": valor, "cycle": CICLOS[ciclo][0],
                "nextDueDate": primeiro.isoformat(), "description": f"{aj['descricao']} ({'plano anual' if ciclo == 'anual' else 'plano mensal'})",
                "externalReference": cnpj}, abrir)
            sub_id = s["id"]
            st = "teste" if a["status"] == "teste" else ("ativa" if a.get("pago_ate") else a["status"])
            if st == "cancelada":
                st = "ativa" if a.get("pago_ate") else "teste"
            con.execute("UPDATE assinantes SET asaas_assinatura=?, status=?, ciclo=?, faixa=?, forma_pagto=?, cancelado_em=NULL, "
                        "atualizado_em=datetime('now') WHERE cnpj=?", (sub_id, st, ciclo, faixa, forma, cnpj))
            evento(con, cnpj, "assinou", f"Assinatura {ciclo} do plano {fs[faixa]['nome']} no {FORMAS_ASSINATURA[forma]} criada no Asaas "
                                         f"(R$ {valor:.2f}, 1º vencimento {primeiro.strftime('%d/%m/%Y')})")
    link = proxima_cobranca(banco, cnpj, sub_id, abrir)
    return {"assinatura": sub_id, "link": link, "ciclo": ciclo, "faixa": faixa}


def proxima_cobranca(banco: Banco, cnpj: str, sub_id: str, abrir=None) -> str | None:
    aj = ajustes(banco)
    r = chamar(aj, "GET", f"/subscriptions/{sub_id}/payments?limit=20", None, abrir)
    pend = None
    with banco.escrita() as con:
        for p in r.get("data") or []:
            guardar_pagamento(con, p, cnpj)
            if p.get("status") in ("PENDING", "OVERDUE") and (not pend or (p.get("dueDate") or "") < (pend.get("dueDate") or "")):
                pend = p
    return pend.get("invoiceUrl") if pend else None


def primeira_cobranca(a: dict, aj: dict, hoje: date) -> date:
    """Quando o cartão cadastrado agora será cobrado: no fim do teste (um só por empresa) ou do período já pago."""
    pago, teste = _d(a.get("pago_ate")), _d(a.get("teste_ate"))
    if pago:
        return max(hoje, pago)
    return max(hoje, teste) if teste else hoje + timedelta(days=int(aj["dias_teste"]))


def _pagina_checkout(aj: dict, cid: str) -> str:
    base = "https://sandbox.asaas.com" if aj.get("ambiente") == "sandbox" else "https://asaas.com"
    return f"{base}/checkoutSession/show?id={cid}"


def criar_checkout(banco: Banco, a: dict, aj: dict, hoje: date, ciclo: str, faixa: dict, valor: float, abrir=None) -> dict:
    """Página segura do Asaas para cadastrar o cartão. A 1ª cobrança fica marcada para o fim do teste grátis."""
    primeiro = primeira_cobranca(a, aj, hoje)
    site = config.SITE_URL or "https://spylicita.com.br"
    with banco.escrita() as con:
        cliente = garantir_cliente(con, aj, a, abrir)
    r = chamar(aj, "POST", "/checkouts", {
        "billingTypes": ["CREDIT_CARD"], "chargeTypes": ["RECURRENT"], "minutesToExpire": 60, "externalReference": a["cnpj"],
        "customer": cliente,
        "callback": {"successUrl": f"{site}/?cartao=ok", "cancelUrl": f"{site}/?cartao=nao", "expiredUrl": f"{site}/?cartao=nao"},
        "items": [{"name": f"Spy {faixa['nome']}"[:30], "quantity": 1, "value": valor,
                   "description": f"{aj['descricao']} ({'plano anual' if ciclo == 'anual' else 'plano mensal'})"[:150]}],
        "subscription": {"cycle": CICLOS[ciclo][0], "nextDueDate": f"{primeiro.isoformat()} 12:00:00"}}, abrir)
    with banco.escrita() as con:
        con.execute("INSERT INTO checkouts (id, cnpj, ciclo, faixa, valor, primeiro) VALUES (?, ?, ?, ?, ?, ?)",
                    (r["id"], a["cnpj"], ciclo, faixa["id"], valor, primeiro.isoformat()))
    return {"assinatura": None, "link": r.get("link") or _pagina_checkout(aj, r["id"]), "ciclo": ciclo, "faixa": faixa["id"],
            "checkout": True, "primeira_cobranca": primeiro.isoformat()}


def _apagar_assinatura(aj: dict, sub: str, abrir=None):
    try:
        chamar(aj, "DELETE", f"/subscriptions/{sub}", None, abrir)
    except ErroCobranca as e:
        if "não encontrad" not in str(e).lower():
            raise


def _assinaturas_vivas(aj: dict, cliente: str, abrir=None) -> list[dict]:
    r = chamar(aj, "GET", f"/subscriptions?customer={urllib.parse.quote(cliente)}&status=ACTIVE&limit=20", None, abrir)
    return [s for s in r.get("data") or [] if s.get("id") and not s.get("deleted") and s.get("status", "ACTIVE") == "ACTIVE"]


def concluir_checkout(banco: Banco, cid: str, sub: str | None, abrir=None) -> bool:
    """O cartão foi cadastrado: começa o teste. Pode ser chamada mais de uma vez (o Asaas repete e desordena os avisos)."""
    aj = ajustes(banco)
    apagar = None
    novo = False
    with banco.escrita() as con:
        ck = con.execute("SELECT * FROM checkouts WHERE id=?", (cid,)).fetchone()
        a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (ck["cnpj"],)).fetchone() if ck else None
        if not a:
            return False
        cnpj, atual = a["cnpj"], a["asaas_assinatura"]
        if ck["status"] == "feito":
            if not sub or sub in (ck["assinatura"], atual):
                return False
            if a["status"] == "cancelada" or ck["assinatura"]:   # cancelou antes de o aviso da assinatura chegar
                apagar = sub
            else:
                con.execute("UPDATE checkouts SET assinatura=? WHERE id=?", (sub, cid))
                con.execute("UPDATE assinantes SET asaas_assinatura=? WHERE cnpj=?", (sub, cnpj))
        elif ck["status"] == "repetido" or (a["cartao_em"] and a["status"] != "cancelada"):   # cadastrou duas vezes: vale a 1ª
            con.execute("UPDATE checkouts SET status='repetido' WHERE id=?", (cid,))
            apagar = sub if sub != atual else None
        else:
            novo = True
            apagar = atual if atual and atual != sub and a["status"] != "cancelada" else None   # ex.: tinha começado no Pix
            st = a["status"] if a["status"] in ("bloqueada", "cortesia") else ("ativa" if a["pago_ate"] else "teste")
            con.execute("UPDATE checkouts SET status='feito', assinatura=? WHERE id=?", (sub, cid))
            con.execute("UPDATE assinantes SET cartao_em=datetime('now'), status=?, ciclo=?, faixa=?, forma_pagto='CREDIT_CARD', "
                        "asaas_assinatura=?, teste_ate=CASE WHEN pago_ate IS NULL THEN ? ELSE teste_ate END, cancelado_em=NULL, "
                        "aviso_cobranca=NULL, atualizado_em=datetime('now') WHERE cnpj=?",
                        (st, ck["ciclo"], ck["faixa"], sub, ck["primeiro"], cnpj))
            if apagar:
                con.execute("DELETE FROM pagamentos WHERE cnpj=? AND status IN ('PENDING','OVERDUE') AND assinatura=?", (cnpj, apagar))
            evento(con, cnpj, "cartao", f"Cartão cadastrado no Asaas; 1ª cobrança de R$ {ck['valor']:.2f} em {_br(ck['primeiro'])}")
    if apagar:
        _apagar_assinatura(aj, apagar, abrir)
    if novo and not a["pago_ate"]:
        _avisar_gestor(banco, cnpj, "Seu teste grátis do Spy começou",
                       f"O cartão foi cadastrado no Asaas e nada foi cobrado hoje. Em {_br(ck['primeiro'])} o plano "
                       f"{'anual' if ck['ciclo'] == 'anual' else 'mensal'} de {_reais(ck['valor'])} será cobrado nesse cartão e se renova até você cancelar. "
                       "Para não ser cobrado, cancele antes dessa data no Spy, em Assinatura e equipe.")
    return novo


def _br(iso: str) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}"


def _reais(v: float) -> str:
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _avisar_gestor(banco: Banco, cnpj: str, titulo: str, texto: str):
    from . import avisos
    with banco.conexao() as con:
        g = con.execute("SELECT id FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1 ORDER BY gestor DESC, id LIMIT 1", (cnpj,)).fetchone()
    if not g:
        return
    try:
        avisos.avisar(banco, g[0], titulo, texto)
    except Exception:
        log.exception("Aviso de assinatura falhou")


def avisar_cobrancas(banco: Banco, hoje: date) -> int:
    """Na véspera da 1ª cobrança no cartão, lembra quem cuida da conta."""
    amanha = (hoje + timedelta(days=1)).isoformat()
    aj = ajustes(banco)
    with banco.escrita() as con:
        con.execute("DELETE FROM cadastros_pendentes WHERE vence_em < ?", (time.time(),))   # cadastro abandonado não fica guardado
    with banco.conexao() as con:
        lista = [dict(r) for r in con.execute(
            "SELECT * FROM assinantes WHERE cartao_em IS NOT NULL AND status='teste' AND pago_ate IS NULL AND teste_ate=? "
            "AND aviso_cobranca IS NULL", (amanha,))]
    for a in lista:
        with banco.escrita() as con:
            con.execute("UPDATE assinantes SET aviso_cobranca=? WHERE cnpj=?", (hoje.isoformat(), a["cnpj"]))
        _avisar_gestor(banco, a["cnpj"], "Seu teste grátis do Spy acaba amanhã",
                       f"Amanhã, {_br(amanha)}, o plano de {_reais(valor_da(a, aj))} será cobrado no cartão cadastrado. "
                       "Se não quiser continuar, cancele hoje no Spy, em Assinatura e equipe, e nada será cobrado.")
    return len(lista)


def conferir_cartao(banco: Banco, cnpj: str, abrir=None):
    """Confere no Asaas se o cartão já foi cadastrado (para o caso de o aviso automático atrasar)."""
    with banco.conexao() as con:
        a = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        ck = con.execute("SELECT id, status, assinatura FROM checkouts WHERE cnpj=? AND status IN ('aberto','feito') ORDER BY rowid DESC LIMIT 1", (cnpj,)).fetchone()
    if not a or not ck or not a["asaas_cliente"] or (ck["status"] == "feito" and ck["assinatura"]):
        return
    vivas = [s for s in _assinaturas_vivas(ajustes(banco), a["asaas_cliente"], abrir)
             if s.get("billingType") == "CREDIT_CARD" and s["id"] != a["asaas_assinatura"]]
    if vivas:
        concluir_checkout(banco, ck["id"], vivas[0]["id"], abrir)


def _aviso_de_checkout(banco: Banco, ev: str, corpo: dict, abrir=None):
    """Liga o cartão cadastrado à empresa. O id do checkout vem em `checkout.id` ou em `checkoutSession`."""
    if ev.startswith("CHECKOUT_"):
        cid = (corpo.get("checkout") or {}).get("id")
        if ev == "CHECKOUT_PAID" and cid:
            concluir_checkout(banco, cid, None, abrir)
        elif ev in ("CHECKOUT_CANCELED", "CHECKOUT_EXPIRED") and cid:
            with banco.escrita() as con:
                con.execute("UPDATE checkouts SET status='fechado' WHERE id=? AND status='aberto'", (cid,))
        return
    o = corpo.get("subscription") if ev.startswith("SUBSCRIPTION_") else corpo.get("payment")
    if not isinstance(o, dict):
        return
    sub = o.get("id") if ev.startswith("SUBSCRIPTION_") else o.get("subscription")
    if ev in ("SUBSCRIPTION_DELETED", "SUBSCRIPTION_INACTIVATED"):
        with banco.escrita() as con:
            r = con.execute("SELECT cnpj FROM assinantes WHERE asaas_assinatura=? AND exige_cartao=1 AND status IN ('teste','ativa')", (sub,)).fetchone()
            if r:
                con.execute("UPDATE assinantes SET status='cancelada', cancelado_em=datetime('now') WHERE cnpj=?", (r[0],))
                evento(con, r[0], "cancelou", "Assinatura encerrada no Asaas")
        return
    if not sub or o.get("deleted"):
        return
    with banco.conexao() as con:
        ck = con.execute("SELECT id FROM checkouts WHERE id=?", (o.get("checkoutSession") or "",)).fetchone()
        if not ck and ev == "SUBSCRIPTION_CREATED" and o.get("billingType") == "CREDIT_CARD" and o.get("customer"):
            # alguns avisos vêm sem o id do checkout: usa o cliente (um por CNPJ) e o último checkout dele
            ck = con.execute("SELECT k.id FROM checkouts k JOIN assinantes a ON a.cnpj=k.cnpj WHERE a.asaas_cliente=? "
                             "AND k.status IN ('aberto','feito') ORDER BY k.rowid DESC LIMIT 1", (o["customer"],)).fetchone()
    if ck:
        concluir_checkout(banco, ck[0], sub, abrir)


def cancelar(banco: Banco, cnpj: str, abrir=None):
    aj = ajustes(banco)
    with banco.conexao() as con:
        a = con.execute("SELECT asaas_assinatura, cartao_em, asaas_cliente FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    subs = [a[0]] if a and a[0] else []
    if a and a["cartao_em"] and a["asaas_cliente"]:   # com cartão guardado, confere no Asaas: não pode sobrar nenhuma cobrança marcada
        subs += [s["id"] for s in _assinaturas_vivas(aj, a["asaas_cliente"], abrir) if s["id"] not in subs]
        if not subs:
            raise ErroCobranca("O Asaas ainda está registrando o seu cartão. Tente cancelar de novo em um minuto.")
    for sub in subs:
        _apagar_assinatura(aj, sub, abrir)
    with banco.escrita() as con:
        con.execute("UPDATE assinantes SET status='cancelada', cancelado_em=datetime('now'), atualizado_em=datetime('now') "
                    "WHERE cnpj=?", (cnpj,))
        con.execute("DELETE FROM pagamentos WHERE cnpj=? AND status='PENDING' AND assinatura IS NOT NULL", (cnpj,))
        evento(con, cnpj, "cancelou", "Assinatura cancelada: não renova; o acesso segue até o fim do ciclo já pago")


def cobranca_avulsa(banco: Banco, cnpj: str, valor: float, vencimento: date, descricao: str, abrir=None, meses: int = 0) -> dict:
    aj = ajustes(banco)
    if valor <= 0:
        raise ErroCobranca("Informe um valor maior que zero")
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if not r:
        raise ErroCobranca("Empresa não encontrada")
    a = dict(r)
    with banco.escrita() as con:
        garantir_cliente(con, aj, a, abrir)
        p = chamar(aj, "POST", "/payments", {"customer": a["asaas_cliente"], "billingType": forma_valida(a.get("forma_pagto")),
                                             "value": round(valor, 2),
                                             "dueDate": vencimento.isoformat(), "description": descricao or aj["descricao"],
                                             "externalReference": cnpj}, abrir)
        guardar_pagamento(con, p, cnpj)
        con.execute("UPDATE pagamentos SET meses=? WHERE id=?", (max(0, int(meses or 0)), p["id"]))
        evento(con, cnpj, "cobranca", f"Cobrança avulsa de R$ {valor:.2f} para {vencimento.strftime('%d/%m/%Y')}"
               + (f", libera {meses} mês(es) de acesso quando paga" if meses else ""))
    return {"id": p["id"], "link": p.get("invoiceUrl")}


EVENTOS_ASAAS = ["PAYMENT_CREATED", "PAYMENT_UPDATED", "PAYMENT_CONFIRMED", "PAYMENT_RECEIVED", "PAYMENT_OVERDUE", "PAYMENT_DELETED",
                 "PAYMENT_REFUNDED", "PAYMENT_CHARGEBACK_REQUESTED", "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED",
                 "INVOICE_CREATED", "INVOICE_UPDATED", "INVOICE_SYNCHRONIZED", "INVOICE_AUTHORIZED", "INVOICE_CANCELED", "INVOICE_ERROR",
                 "SUBSCRIPTION_CREATED", "SUBSCRIPTION_UPDATED", "SUBSCRIPTION_INACTIVATED", "SUBSCRIPTION_DELETED",
                 "CHECKOUT_CREATED", "CHECKOUT_PAID", "CHECKOUT_CANCELED", "CHECKOUT_EXPIRED"]


def ligar_avisos(banco: Banco, url: str, email: str, abrir=None) -> str:
    """Cria (ou conserta) no Asaas o aviso automático que o Spy precisa, com todos os eventos."""
    aj = ajustes(banco)
    corpo = {"name": "Spy", "url": url, "email": email, "enabled": True, "interrupted": False, "apiVersion": 3,
             "authToken": aj["webhook_token"], "sendType": "SEQUENTIALLY", "events": EVENTOS_ASAAS}
    ja = next((w for w in chamar(aj, "GET", "/webhooks?limit=100", None, abrir).get("data") or [] if w.get("url") == url), None)
    if ja:
        chamar(aj, "PUT", f"/webhooks/{ja['id']}", corpo, abrir)
        return "conferido"
    chamar(aj, "POST", "/webhooks", corpo, abrir)
    return "criado"


def sincronizar(banco: Banco, cnpj: str, hoje: date, abrir=None) -> int:
    """Puxa as cobranças do Asaas (para o caso de algum aviso do Asaas não ter chegado)."""
    aj = ajustes(banco)
    conferir_cartao(banco, cnpj, abrir)
    with banco.conexao() as con:
        a = con.execute("SELECT asaas_cliente FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        ja = {r[0] for r in con.execute(f"SELECT id FROM pagamentos WHERE cnpj=? AND status IN ({','.join('?' * len(PAGOS))})",
                                        (cnpj, *PAGOS))}
    if not a or not a[0]:
        return 0
    r = chamar(aj, "GET", f"/payments?customer={urllib.parse.quote(a[0])}&limit=50", None, abrir)
    n = 0
    novos_pagos = []
    with banco.escrita() as con:
        for p in r.get("data") or []:
            guardar_pagamento(con, p, cnpj)
            n += 1
            if p.get("status") in PAGOS and p["id"] not in ja:
                novos_pagos.append(p)
        for p in sorted(novos_pagos, key=lambda x: x.get("dueDate") or ""):
            aplicar_pagamento(con, cnpj, p.get("dueDate"), hoje, meses_do_pagamento(con, p))
            evento(con, cnpj, "pago", f"Pagamento de R$ {float(p.get('value') or 0):.2f} confirmado (sincronização)")
    for p in novos_pagos:
        emitir_nota_se_ligada(banco, p["id"], abrir)
    return n


def webhook(banco: Banco, corpo: dict, hoje: date, abrir=None) -> dict:
    """Avisos que o Asaas manda: pagamento confirmado/recebido/vencido/estornado e nota fiscal emitida."""
    ev = (corpo or {}).get("event") or ""
    if ev.startswith("INVOICE_"):
        nota = corpo.get("invoice") or {}
        with banco.escrita() as con:
            con.execute("UPDATE pagamentos SET nota_id=?, nota_status=?, nota_numero=coalesce(?, nota_numero), "
                        "nota_pdf=coalesce(?, nota_pdf), nota_erro=? WHERE id=? OR nota_id=?",
                        (nota.get("id"), nota.get("status"), nota.get("number"), nota.get("pdfUrl"),
                         nota.get("statusDescription") if nota.get("status") == "ERROR" else None,
                         nota.get("payment"), nota.get("id")))
        return {"ok": True}
    _aviso_de_checkout(banco, ev, corpo or {}, abrir)
    if ev.startswith(("CHECKOUT_", "SUBSCRIPTION_")):
        return {"ok": True}
    p = corpo.get("payment")
    if not p:
        return {"ok": True, "ignorado": ev}
    with banco.conexao() as con:
        antes = con.execute("SELECT status FROM pagamentos WHERE id=?", (p.get("id"),)).fetchone()
    with banco.escrita() as con:
        cnpj = guardar_pagamento(con, p)
        if not cnpj:
            return {"ok": True, "ignorado": "cliente desconhecido"}
        if ev == "PAYMENT_DELETED":
            con.execute("UPDATE pagamentos SET status='DELETED' WHERE id=?", (p["id"],))
        novo_pago = p.get("status") in PAGOS and not (antes and antes[0] in PAGOS)
        if novo_pago:
            ate = aplicar_pagamento(con, cnpj, p.get("dueDate"), hoje, meses_do_pagamento(con, p))
            evento(con, cnpj, "pago", f"Pagamento de R$ {float(p.get('value') or 0):.2f} recebido"
                   + (f"; acesso liberado até {ate.strftime('%d/%m/%Y')}" if ate else ""))
        elif ev == "PAYMENT_OVERDUE":
            evento(con, cnpj, "vencido", f"Mensalidade de {p.get('dueDate')} venceu sem pagamento")
        elif ev in ("PAYMENT_REFUNDED", "PAYMENT_CHARGEBACK_REQUESTED"):
            evento(con, cnpj, "estorno", f"Pagamento {p['id']} estornado/contestado — confira o acesso da empresa")
    if novo_pago:
        emitir_nota_se_ligada(banco, p["id"], abrir)
    return {"ok": True, "cnpj": cnpj}


# ---------------------------------------------------------------- nota fiscal de serviço (NFS-e) pelo Asaas

def nota_configurada(aj: dict) -> bool:
    return bool(aj.get("nfse_ligada") and (aj.get("nfse_servico_codigo") or aj.get("nfse_servico_nome")))


def emitir_nota(banco: Banco, pagamento_id: str, abrir=None) -> dict:
    aj = ajustes(banco)
    if not nota_configurada(aj):
        raise ErroCobranca("A nota fiscal ainda não foi configurada (precisa de CNPJ com inscrição municipal no Asaas).")
    with banco.conexao() as con:
        p = con.execute("SELECT * FROM pagamentos WHERE id=?", (pagamento_id,)).fetchone()
        c = con.execute("SELECT ciclo FROM assinantes WHERE cnpj=?", (p["cnpj"],)).fetchone() if p else None
    anual = bool(c and c[0] == "anual")
    if not p:
        raise ErroCobranca("Pagamento não encontrado")
    p = dict(p)
    if p.get("nota_id") and p.get("nota_status") not in ("ERROR", "CANCELED"):
        return {"id": p["nota_id"], "status": p["nota_status"], "ja_existia": True}
    if p["id"].startswith("manual-"):
        raise ErroCobranca("Pagamento registrado à mão: emita a nota direto no Asaas ou na prefeitura.")
    iss = float(aj.get("nfse_iss") or 0)
    corpo = {"payment": p["id"], "serviceDescription": aj.get("nfse_texto") or aj["descricao"],
             "observations": f"Assinatura {'anual' if anual else 'mensal'} do Spy.", "value": p["valor"], "deductions": 0,
             "effectiveDate": date.today().isoformat(),
             "municipalServiceCode": aj.get("nfse_servico_codigo") or None,
             "municipalServiceName": aj.get("nfse_servico_nome") or aj["descricao"],
             "taxes": {"retainIss": False, "iss": iss, "cofins": 0, "csll": 0, "inss": 0, "ir": 0, "pis": 0}}
    try:
        n = chamar(aj, "POST", "/invoices", corpo, abrir)
    except ErroCobranca as e:
        with banco.escrita() as con:
            con.execute("UPDATE pagamentos SET nota_status='ERROR', nota_erro=? WHERE id=?", (str(e)[:300], p["id"]))
        raise
    with banco.escrita() as con:
        con.execute("UPDATE pagamentos SET nota_id=?, nota_status=?, nota_erro=NULL WHERE id=?",
                    (n.get("id"), n.get("status") or "SCHEDULED", p["id"]))
        evento(con, p["cnpj"], "nota", f"Nota fiscal pedida para o pagamento de R$ {p['valor']:.2f}")
    return {"id": n.get("id"), "status": n.get("status")}


def emitir_nota_se_ligada(banco: Banco, pagamento_id: str, abrir=None):
    try:
        if nota_configurada(ajustes(banco)):
            emitir_nota(banco, pagamento_id, abrir)
    except ErroCobranca as e:
        log.warning("Nota fiscal do pagamento %s não emitida: %s", pagamento_id, e)


# ---------------------------------------------------------------- resumos para as telas

def pagamento_tela(p: dict) -> dict:
    d = dict(p)
    d["pago"] = d["status"] in PAGOS
    d["status_nome"] = NOMES_STATUS_PAG.get(d["status"], d["status"])
    d["forma_nome"] = FORMAS.get(d.get("forma") or "", d.get("forma") or "")
    return d


def cadastro_pede_cartao(aj: dict) -> bool:
    """O cartão no cadastro só dá para pedir com o Asaas ligado e preço definido."""
    return bool(aj.get("exige_cartao")) and configurado() and any(f["mensal"] > 0 for f in faixas(aj))


def resumo(banco: Banco, cnpj: str, hoje: date) -> dict:
    aj = ajustes(banco)
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        pags = [pagamento_tela(x) for x in con.execute(
            "SELECT * FROM pagamentos WHERE cnpj=? AND status<>'DELETED' ORDER BY coalesce(vencimento, criado_em) DESC LIMIT 36",
            (cnpj,))]
        usuarios = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0", (cnpj,)).fetchone()[0]
        ativos = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0 AND ativo=1", (cnpj,)).fetchone()[0]
    a = dict(r) if r else None
    s = situacao(a, hoje, int(aj["tolerancia"]))
    pend = [p for p in pags if p["status"] in ("PENDING", "OVERDUE")]
    pend.sort(key=lambda p: p.get("vencimento") or "")
    return {"situacao": s, "empresa": a, "valor": valor_da(a or {}, aj), "dias_teste": int(aj["dias_teste"]),
            "ciclo": (a or {}).get("ciclo") or "mensal", "planos": planos(aj, a),
            "forma": "CREDIT_CARD" if s["status"] == "falta_cartao" else (a or {}).get("forma_pagto") or "PIX",
            "primeira_cobranca": primeira_cobranca(a, aj, hoje).isoformat() if a and a.get("exige_cartao") else None,
            "pede_checkout": bool(a and a.get("exige_cartao") and (not a.get("cartao_em") or a.get("status") == "cancelada")), "formas": FORMAS_ASSINATURA,
            "pagamentos": pags, "pendente": pend[0] if pend else None, "usuarios": usuarios, "usuarios_ativos": ativos,
            "max_usuarios": limite_usuarios(a, aj), "faixa_nome": faixa_da(a, aj)["nome"], "cobranca_ligada": configurado(),
            "tem_assinatura": bool(a and (a.get("asaas_assinatura") or a.get("cartao_em")) and a.get("status") != "cancelada")}


def painel(banco: Banco, hoje: date) -> dict:
    """Lista de clientes e números da venda para o dono do Spy."""
    aj = ajustes(banco)
    tol = int(aj["tolerancia"])
    inicio_mes = hoje.replace(day=1).isoformat()
    with banco.conexao() as con:
        empresas = [dict(r) for r in con.execute("SELECT * FROM assinantes ORDER BY criado_em DESC")]
        usuarios = {r[0]: r[1] for r in con.execute("SELECT cnpj, count(*) FROM usuarios WHERE admin=0 GROUP BY cnpj")}
        donos = {r[0]: dict(r) for r in con.execute(
            "SELECT cnpj, nome, email, ultimo_acesso FROM usuarios WHERE admin=0 AND gestor=1 ORDER BY id DESC")}
        acesso = {r[0]: r[1] for r in con.execute("SELECT cnpj, max(ultimo_acesso) FROM usuarios WHERE admin=0 GROUP BY cnpj")}
        recebido_mes = con.execute(
            f"SELECT coalesce(sum(valor),0) FROM pagamentos WHERE status IN ({','.join('?' * len(PAGOS))}) AND pago_em>=?",
            (*PAGOS, inicio_mes)).fetchone()[0]
        a_receber = con.execute("SELECT coalesce(sum(valor),0) FROM pagamentos WHERE status IN ('PENDING','OVERDUE')").fetchone()[0]
    cont = {"total": len(empresas), "teste": 0, "ativa": 0, "atrasada": 0, "bloqueadas": 0, "cortesia": 0, "canceladas": 0, "anuais": 0}
    mensal = 0.0
    lista = []
    for e in empresas:
        s = situacao(e, hoje, tol)
        st = s["status"]
        if st == "teste":
            cont["teste"] += 1
        elif st == "ativa":
            cont["ativa"] += 1
            mensal += mensal_equivalente(e, aj)
            cont["anuais"] += e.get("ciclo") == "anual"
        elif st == "atrasada":
            cont["atrasada"] += 1
            mensal += mensal_equivalente(e, aj)
        elif st == "cortesia":
            cont["cortesia"] += 1
        elif st in ("cancelada", "encerrada"):
            cont["canceladas"] += 1
        if not s["libera"]:
            cont["bloqueadas"] += 1
        dono = donos.get(e["cnpj"]) or {}
        lista.append({**e, "situacao": s, "usuarios": usuarios.get(e["cnpj"], 0), "valor_efetivo": valor_da(e, aj),
                      "faixa_nome": faixa_da(e, aj)["nome"], "limite": limite_usuarios(e, aj),
                      "dono_nome": dono.get("nome"), "dono_email": dono.get("email"), "ultimo_acesso": acesso.get(e["cnpj"])})
    return {"contagem": cont, "receita_mensal": round(mensal, 2), "recebido_mes": round(recebido_mes, 2),
            "a_receber": round(a_receber, 2), "empresas": lista}


def detalhe(banco: Banco, cnpj: str, hoje: date) -> dict:
    d = resumo(banco, cnpj, hoje)
    with banco.conexao() as con:
        d["usuarios_lista"] = [dict(r) for r in con.execute(
            "SELECT id, nome, email, gestor, ativo, ultimo_acesso FROM usuarios WHERE cnpj=? AND admin=0 ORDER BY gestor DESC, id",
            (cnpj,))]
        d["eventos"] = [dict(r) for r in con.execute(
            "SELECT tipo, texto, quando FROM assinatura_eventos WHERE cnpj=? ORDER BY id DESC LIMIT 40", (cnpj,))]
    return d


def agora_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def teste_ate(hoje: date, dias: int) -> str:
    return (hoje + timedelta(days=max(0, int(dias)))).isoformat()
