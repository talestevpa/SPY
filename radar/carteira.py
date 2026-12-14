"""Carteira de licitações: boletim da semana e arquivos ("drive") de cada licitação."""
import json
import logging
from datetime import date, datetime, timedelta

from . import avisos, config
from .db import Banco

log = logging.getLogger("radar.carteira")

PASTAS = ["Edital", "Habilitação", "Proposta", "Esclarecimentos", "Resultado", "Outros"]
DIAS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
ETAPAS_ENCERRADAS = ("ganhou", "perdeu", "desistiu")


def segunda(d: date) -> date:
    return d - timedelta(days=d.weekday())


def boletim(banco: Banco, uid: int, inicio: date) -> dict:
    """Licitações da carteira com abertura de `inicio` até 7 dias depois."""
    fim = inicio + timedelta(days=7)
    with banco.conexao() as con:
        linhas = [dict(r) for r in con.execute(
            "SELECT l.id, l.objeto, l.orgao_nome, l.uf, l.municipio, l.valor_estimado, l.data_sessao, s.etapa, s.responsavel, "
            "ck.total ck_total, json_array_length(ck.marcados) ck_feitos, "
            "(SELECT COUNT(*) FROM carteira_arquivos a WHERE a.usuario_id=s.usuario_id AND a.licitacao_id=s.licitacao_id) arquivos "
            "FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id "
            "LEFT JOIN checklists ck ON ck.usuario_id=s.usuario_id AND ck.licitacao_id=s.licitacao_id "
            "WHERE s.usuario_id=? AND l.data_sessao >= ? AND l.data_sessao < ? ORDER BY l.data_sessao",
            (uid, inicio.isoformat(), fim.isoformat()))]
    dias = []
    for i in range(7):
        d = inicio + timedelta(days=i)
        itens = [x for x in linhas if (x["data_sessao"] or "")[:10] == d.isoformat()]
        if itens:
            dias.append({"data": d.isoformat(), "dia": DIAS[d.weekday()], "itens": itens})
    ativas = [x for x in linhas if x.get("etapa") not in ETAPAS_ENCERRADAS]
    pendentes = [x for x in ativas if not x.get("ck_total") or (x.get("ck_feitos") or 0) < x["ck_total"]]
    return {"inicio": inicio.isoformat(), "fim": (fim - timedelta(days=1)).isoformat(), "total": len(linhas),
            "valor": round(sum(x["valor_estimado"] or 0 for x in linhas), 2),
            "habilitacao_pendente": len(pendentes), "sem_arquivos": len([x for x in ativas if not x["arquivos"]]), "dias": dias}


def _texto(b: dict) -> str:
    br = lambda v: f"{v[8:10]}/{v[5:7]}"
    if not b["total"]:
        return f"Semana de {br(b['inicio'])} a {br(b['fim'])}: nenhuma abertura na sua carteira."
    v = f"R$ {b['valor']:,.0f}".replace(",", ".")
    partes = [f"{b['total']} abertura{'s' if b['total'] > 1 else ''} na semana de {br(b['inicio'])} a {br(b['fim'])} · {v} estimados."]
    for d in b["dias"]:
        partes.append(f"\n{d['dia']} {br(d['data'])}:")
        for x in d["itens"]:
            hora = (x["data_sessao"] or "")[11:16]
            ck = f" · habilitação {x['ck_feitos'] or 0}/{x['ck_total']}" if x.get("ck_total") else ""
            partes.append(f"• {hora} {x['objeto'][:90]} ({x.get('uf') or '?'}){ck}")
    if b["habilitacao_pendente"]:
        partes.append(f"\n⚠ {b['habilitacao_pendente']} ainda com habilitação pendente.")
    if config.SITE_URL:
        partes.append(f"\nVer a carteira: {config.SITE_URL}/#carteira")
    return "\n".join(partes)


def registrar(banco: Banco, uid: int, inicio: date, avisar: bool = True) -> dict:
    b = boletim(banco, uid, inicio)
    with banco.escrita() as con:
        con.execute("INSERT INTO boletins (usuario_id, semana, dados) VALUES (?, ?, ?) "
                    "ON CONFLICT(usuario_id, semana) DO UPDATE SET dados=excluded.dados, criado_em=datetime('now')",
                    (uid, inicio.isoformat(), json.dumps(b, ensure_ascii=False)))
    if avisar and b["total"]:
        avisos.avisar(banco, uid, f"Boletim da semana · {b['total']} abertura{'s' if b['total'] > 1 else ''}", _texto(b))
    return b


def processar_semanal(banco: Banco, hoje: date) -> int:
    """Toda segunda: registra o boletim da semana de cada usuário com carteira."""
    if hoje.weekday() != 0:
        return 0
    with banco.conexao() as con:
        uids = [r[0] for r in con.execute(
            "SELECT DISTINCT s.usuario_id FROM salvos s JOIN usuarios u ON u.id=s.usuario_id WHERE u.ativo=1")]
    n = 0
    for uid in uids:
        try:
            registrar(banco, uid, hoje)
            n += 1
        except Exception:
            log.exception("Boletim do usuário %s falhou", uid)
    return n


def historico(banco: Banco, uid: int, limite: int = 12) -> list[dict]:
    with banco.conexao() as con:
        return [{"semana": r["semana"], "criado_em": r["criado_em"], **json.loads(r["dados"])} for r in con.execute(
            "SELECT * FROM boletins WHERE usuario_id=? ORDER BY semana DESC LIMIT ?", (uid, limite))]
