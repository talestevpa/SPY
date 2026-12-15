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
import logging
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
"""

PAGOS = ("RECEIVED", "CONFIRMED", "RECEIVED_IN_CASH", "DUNNING_RECEIVED")
NOMES_STATUS_PAG = {"PENDING": "Aguardando pagamento", "RECEIVED": "Pago", "CONFIRMED": "Pago (compensando)",
                    "RECEIVED_IN_CASH": "Pago por fora", "OVERDUE": "Vencido", "REFUNDED": "Estornado",
                    "REFUND_REQUESTED": "Estorno pedido", "CHARGEBACK_REQUESTED": "Contestado no cartão",
                    "CHARGEBACK_DISPUTE": "Contestado no cartão", "DUNNING_REQUESTED": "Em negativação",
                    "DUNNING_RECEIVED": "Pago (negativação)", "AWAITING_RISK_ANALYSIS": "Em análise", "DELETED": "Cancelado"}
FORMAS = {"PIX": "Pix", "BOLETO": "Boleto", "CREDIT_CARD": "Cartão", "DEBIT_CARD": "Débito", "UNDEFINED": "Pix, boleto ou cartão",
          "MANUAL": "Registrado à mão", "TRANSFER": "Transferência", "DEPOSIT": "Depósito"}

# configurações da venda (ficam no banco, mudadas pela tela de Administração)
PADRAO = {"valor": 0.0, "dias_teste": 7, "tolerancia": 3, "max_usuarios": 5, "ambiente": "producao",
          "descricao": "Assinatura mensal do Spy — inteligência em licitações", "nfse_ligada": False,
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
    if not con.execute("SELECT 1 FROM controle WHERE chave='cob:webhook_token'").fetchone():
        con.execute("INSERT INTO controle (chave, valor) VALUES ('cob:webhook_token', ?)", (secrets.token_urlsafe(36),))


def ajustes(banco: Banco) -> dict:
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
    atual = ajustes(banco)
    with banco.escrita() as con:
        for k, v in novos.items():
            if k not in PADRAO or v is None:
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
    if pago and pago >= hoje:
        dias = (pago - hoje).days
        if st == "cancelada":
            return {"status": "cancelada", "libera": True, "rotulo": "Cancelada", "dias": dias,
                    "mensagem": f"Assinatura cancelada. O acesso continua até {pago.strftime('%d/%m/%Y')}."}
        return {"status": "ativa", "libera": True, "rotulo": "Ativa", "dias": dias,
                "mensagem": f"Assinatura em dia até {pago.strftime('%d/%m/%Y')}."}
    if teste and teste >= hoje and not pago:
        dias = (teste - hoje).days
        return {"status": "teste", "libera": True, "rotulo": "Teste grátis", "dias": dias,
                "mensagem": ("Seu teste grátis acaba hoje." if dias == 0 else
                             f"Seu teste grátis acaba em {dias} dia{'s' if dias > 1 else ''} ({teste.strftime('%d/%m/%Y')}).")}
    if pago and st != "cancelada" and (hoje - pago).days <= tolerancia:
        return {"status": "atrasada", "libera": True, "rotulo": "Pagamento atrasado", "dias": tolerancia - (hoje - pago).days,
                "mensagem": "A mensalidade venceu. Pague para não perder o acesso."}
    if st == "cancelada":
        return {"status": "encerrada", "libera": False, "rotulo": "Encerrada",
                "mensagem": "A assinatura da sua empresa foi encerrada. Assine de novo para voltar a usar o Spy."}
    if not pago:
        return {"status": "teste_acabou", "libera": False, "rotulo": "Teste acabou",
                "mensagem": "Seu teste grátis acabou. Assine para continuar usando o Spy."}
    return {"status": "vencida", "libera": False, "rotulo": "Vencida",
            "mensagem": "A mensalidade está vencida. Pague para liberar o acesso de novo."}


def valor_da(a: dict, aj: dict) -> float:
    return float(a.get("valor") or aj.get("valor") or 0)


def aplicar_pagamento(con, cnpj: str, vencimento: str | None, hoje: date):
    """Pagamento confirmado: libera um mês a partir do vencimento (ou de hoje, se pagou depois de bloqueado)."""
    a = con.execute("SELECT pago_ate, teste_ate, status FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if not a:
        return None
    base = _d(vencimento) or hoje
    atual = _d(a["pago_ate"])
    if atual and atual >= base:   # pagou adiantado: soma um mês ao que já tinha
        base = atual
    novo = mais_um_mes(base)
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


def assinar(banco: Banco, cnpj: str, hoje: date, abrir=None) -> dict:
    """Cria (ou reaproveita) a assinatura mensal no Asaas e devolve o link da próxima cobrança."""
    aj = ajustes(banco)
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if not r:
        raise ErroCobranca("Empresa não encontrada")
    a = dict(r)
    valor = valor_da(a, aj)
    if valor <= 0:
        raise ErroCobranca("O preço do Spy ainda não foi definido. Fale com o Spy.")
    with banco.escrita() as con:
        garantir_cliente(con, aj, a, abrir)
        if a.get("asaas_assinatura") and a.get("status") != "cancelada":
            sub_id = a["asaas_assinatura"]
        else:
            teste = _d(a.get("teste_ate"))
            primeiro = max(hoje, teste) if teste and not a.get("pago_ate") else hoje
            s = chamar(aj, "POST", "/subscriptions", {
                "customer": a["asaas_cliente"], "billingType": "UNDEFINED", "value": valor, "cycle": "MONTHLY",
                "nextDueDate": primeiro.isoformat(), "description": aj["descricao"], "externalReference": cnpj}, abrir)
            sub_id = s["id"]
            st = "teste" if a["status"] == "teste" else ("ativa" if a.get("pago_ate") else a["status"])
            if st == "cancelada":
                st = "ativa" if a.get("pago_ate") else "teste"
            con.execute("UPDATE assinantes SET asaas_assinatura=?, status=?, cancelado_em=NULL, atualizado_em=datetime('now') "
                        "WHERE cnpj=?", (sub_id, st, cnpj))
            evento(con, cnpj, "assinou", f"Assinatura mensal criada no Asaas (R$ {valor:.2f}, 1º vencimento {primeiro.strftime('%d/%m/%Y')})")
    link = proxima_cobranca(banco, cnpj, sub_id, abrir)
    return {"assinatura": sub_id, "link": link}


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


def cancelar(banco: Banco, cnpj: str, abrir=None):
    aj = ajustes(banco)
    with banco.conexao() as con:
        a = con.execute("SELECT asaas_assinatura FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
    if a and a[0]:
        try:
            chamar(aj, "DELETE", f"/subscriptions/{a[0]}", None, abrir)
        except ErroCobranca as e:
            if "não encontrad" not in str(e).lower():
                raise
    with banco.escrita() as con:
        con.execute("UPDATE assinantes SET status='cancelada', cancelado_em=datetime('now'), atualizado_em=datetime('now') "
                    "WHERE cnpj=?", (cnpj,))
        con.execute("DELETE FROM pagamentos WHERE cnpj=? AND status='PENDING' AND assinatura IS NOT NULL", (cnpj,))
        evento(con, cnpj, "cancelou", "Assinatura cancelada")


def cobranca_avulsa(banco: Banco, cnpj: str, valor: float, vencimento: date, descricao: str, abrir=None) -> dict:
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
        p = chamar(aj, "POST", "/payments", {"customer": a["asaas_cliente"], "billingType": "UNDEFINED", "value": round(valor, 2),
                                             "dueDate": vencimento.isoformat(), "description": descricao or aj["descricao"],
                                             "externalReference": cnpj}, abrir)
        guardar_pagamento(con, p, cnpj)
        evento(con, cnpj, "cobranca", f"Cobrança avulsa de R$ {valor:.2f} para {vencimento.strftime('%d/%m/%Y')}")
    return {"id": p["id"], "link": p.get("invoiceUrl")}


def sincronizar(banco: Banco, cnpj: str, hoje: date, abrir=None) -> int:
    """Puxa as cobranças do Asaas (para o caso de algum aviso do Asaas não ter chegado)."""
    aj = ajustes(banco)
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
            aplicar_pagamento(con, cnpj, p.get("dueDate"), hoje)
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
            ate = aplicar_pagamento(con, cnpj, p.get("dueDate"), hoje)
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
    if not p:
        raise ErroCobranca("Pagamento não encontrado")
    p = dict(p)
    if p.get("nota_id") and p.get("nota_status") not in ("ERROR", "CANCELED"):
        return {"id": p["nota_id"], "status": p["nota_status"], "ja_existia": True}
    if p["id"].startswith("manual-"):
        raise ErroCobranca("Pagamento registrado à mão: emita a nota direto no Asaas ou na prefeitura.")
    iss = float(aj.get("nfse_iss") or 0)
    corpo = {"payment": p["id"], "serviceDescription": aj.get("nfse_texto") or aj["descricao"],
             "observations": "Assinatura mensal do Spy.", "value": p["valor"], "deductions": 0,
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


def resumo(banco: Banco, cnpj: str, hoje: date) -> dict:
    aj = ajustes(banco)
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM assinantes WHERE cnpj=?", (cnpj,)).fetchone()
        pags = [pagamento_tela(x) for x in con.execute(
            "SELECT * FROM pagamentos WHERE cnpj=? AND status<>'DELETED' ORDER BY coalesce(vencimento, criado_em) DESC LIMIT 36",
            (cnpj,))]
        usuarios = con.execute("SELECT count(*) FROM usuarios WHERE cnpj=? AND admin=0", (cnpj,)).fetchone()[0]
    a = dict(r) if r else None
    s = situacao(a, hoje, int(aj["tolerancia"]))
    pend = [p for p in pags if p["status"] in ("PENDING", "OVERDUE")]
    pend.sort(key=lambda p: p.get("vencimento") or "")
    return {"situacao": s, "empresa": a, "valor": valor_da(a or {}, aj), "dias_teste": int(aj["dias_teste"]),
            "pagamentos": pags, "pendente": pend[0] if pend else None, "usuarios": usuarios,
            "max_usuarios": int(aj["max_usuarios"]), "cobranca_ligada": configurado(),
            "tem_assinatura": bool(a and a.get("asaas_assinatura") and a.get("status") != "cancelada")}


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
    cont = {"total": len(empresas), "teste": 0, "ativa": 0, "atrasada": 0, "bloqueadas": 0, "cortesia": 0, "canceladas": 0}
    mensal = 0.0
    lista = []
    for e in empresas:
        s = situacao(e, hoje, tol)
        st = s["status"]
        if st == "teste":
            cont["teste"] += 1
        elif st == "ativa":
            cont["ativa"] += 1
            mensal += valor_da(e, aj)
        elif st == "atrasada":
            cont["atrasada"] += 1
            mensal += valor_da(e, aj)
        elif st == "cortesia":
            cont["cortesia"] += 1
        elif st in ("cancelada", "encerrada"):
            cont["canceladas"] += 1
        if not s["libera"]:
            cont["bloqueadas"] += 1
        dono = donos.get(e["cnpj"]) or {}
        lista.append({**e, "situacao": s, "usuarios": usuarios.get(e["cnpj"], 0), "valor_efetivo": valor_da(e, aj),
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
