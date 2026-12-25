"""Agenda, lembretes, alertas de busca, documentos com validade e backup.

Tudo aqui roda sozinho pelo agendador (tarefas.py). As funções recebem o
horário "agora" como parâmetro para poderem ser testadas.
"""
import json
import logging
import threading
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

from . import auth, avisos, busca, config
from .db import Banco

log = logging.getLogger("radar.agenda")

ETAPAS = ["analisando", "participar", "proposta", "ganhou", "perdeu", "desistiu"]
NOMES_ETAPAS = {"analisando": "Analisando", "participar": "Vou participar", "proposta": "Proposta enviada",
                "ganhou": "Ganhei", "perdeu": "Perdi", "desistiu": "Desisti"}


def agora_br() -> datetime:
    """Horário de Brasília (sem horário de verão desde 2019)."""
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _br(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y às %H:%M")


def _ler(v: str) -> datetime:
    v = (v or "").strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            pass
    raise ValueError(f"Data inválida: {v}")


def _antecedencia(minutos: int) -> str:
    """Tempo que falta, em linguagem simples (arredondado)."""
    if minutos <= 1:
        return "agora"
    if minutos < 60:
        return f"em {minutos} minutos"
    if minutos < 1440 - 30:
        h = round(minutos / 60)
        return f"em {h} hora" + ("s" if h > 1 else "")
    d = round(minutos / 1440)
    return f"em {d} dia" + ("s" if d > 1 else "")


def _link_site(caminho: str = "") -> str:
    return f"{config.SITE_URL}/{caminho.lstrip('/')}" if config.SITE_URL else ""


# ---------------------------------------------------------------- controle de tarefas diárias

def ja_rodou_hoje(banco: Banco, chave: str, hoje: str) -> bool:
    with banco.conexao() as con:
        r = con.execute("SELECT valor FROM controle WHERE chave=?", (chave,)).fetchone()
    return bool(r and r[0] == hoje)


def marcar_rodou(banco: Banco, chave: str, hoje: str):
    with banco.escrita() as con:
        con.execute("INSERT OR REPLACE INTO controle (chave, valor) VALUES (?, ?)", (chave, hoje))


# ---------------------------------------------------------------- eventos e lembretes

def criar_evento(banco: Banco, usuario_id: int, titulo: str, inicio: str, descricao: str = "",
                 lembretes: list[int] | None = None, contato_ids: list[int] | None = None,
                 licitacao_id: str | None = None, avisar_eu: bool = True) -> int:
    _ler(inicio)  # valida a data
    lembretes = sorted({int(m) for m in (lembretes if lembretes is not None else [1440, 60]) if int(m) >= 0}, reverse=True)
    with banco.escrita() as con:
        return con.execute(
            "INSERT INTO eventos (usuario_id, titulo, descricao, inicio, licitacao_id, lembretes, contato_ids, avisar_eu) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (usuario_id, titulo.strip()[:200], (descricao or "").strip()[:2000], _fmt(_ler(inicio)), licitacao_id,
             json.dumps(lembretes), json.dumps([int(c) for c in (contato_ids or [])]), 1 if avisar_eu else 0),
        ).lastrowid


def evento_da_licitacao(banco: Banco, usuario_id: int, lic: dict, lembretes=None, contato_ids=None) -> int:
    if not lic.get("data_sessao"):
        raise ValueError("Essa licitação não tem data de abertura definida")
    local = " / ".join(x for x in (lic.get("municipio"), lic.get("uf")) if x)
    desc = "\n".join(x for x in [
        f"Órgão: {lic.get('orgao_nome')}" if lic.get("orgao_nome") else "",
        f"Local: {local}" if local else "",
        f"Modalidade: {lic.get('modalidade')}" if lic.get("modalidade") else "",
        f"Edital: {lic.get('link_pncp') or lic.get('link_origem')}" if (lic.get("link_pncp") or lic.get("link_origem")) else "",
    ] if x)
    return criar_evento(banco, usuario_id, f"Abertura: {lic['objeto'][:150]}", lic["data_sessao"], desc,
                        lembretes, contato_ids, lic["id"])


def processar_lembretes(banco: Banco, agora: datetime | None = None) -> int:
    """Envia os lembretes que chegaram na hora. Devolve quantos enviou."""
    agora = agora or agora_br()
    with banco.conexao() as con:
        eventos = [dict(r) for r in con.execute(
            "SELECT e.* FROM eventos e JOIN usuarios u ON u.id=e.usuario_id WHERE u.ativo=1 AND e.inicio >= ? AND e.inicio <= ?",
            (_fmt(agora - timedelta(minutes=15)), _fmt(agora + timedelta(days=31))))]
        enviados = {(r[0], r[1]) for r in con.execute("SELECT evento_id, minutos FROM lembretes_enviados")}
    total = 0
    for ev in eventos:
        inicio = _ler(ev["inicio"])
        for m in avisos.lista_json(ev["lembretes"]):
            m = int(m)
            momento = inicio - timedelta(minutes=m)
            if (ev["id"], m) in enviados or momento > agora:
                continue
            if agora - momento > timedelta(hours=12) or agora > inicio + timedelta(minutes=15):
                # perdeu a hora (Spy estava desligado): marca para não mandar atrasado
                with banco.escrita() as con:
                    con.execute("INSERT OR IGNORE INTO lembretes_enviados (evento_id, minutos) VALUES (?, ?)", (ev["id"], m))
                continue
            titulo = f"Lembrete: {ev['titulo']}"
            falta = max(0, int((inicio - agora).total_seconds() // 60))
            texto = f"Começa {_antecedencia(falta)} – {_br(inicio)}."
            if ev.get("descricao"):
                texto += "\n" + ev["descricao"]
            if _link_site():
                texto += f"\nAgenda: {_link_site('#agenda')}"
            avisos.avisar(banco, ev["usuario_id"], titulo, texto, avisos.lista_json(ev["contato_ids"]), bool(ev["avisar_eu"]))
            with banco.escrita() as con:
                con.execute("INSERT OR IGNORE INTO lembretes_enviados (evento_id, minutos) VALUES (?, ?)", (ev["id"], m))
            total += 1
    return total


# ---------------------------------------------------------------- alertas de buscas salvas

def _linha(x: dict) -> str:
    partes = [x["objeto"][:140]]
    local = "/".join(v for v in (x.get("municipio"), x.get("uf")) if v)
    if local:
        partes.append(local)
    if x.get("valor_estimado"):
        partes.append("R$ " + f"{x['valor_estimado']:,.0f}".replace(",", "."))
    if x.get("data_sessao"):
        partes.append("abre " + _ler(x["data_sessao"]).strftime("%d/%m"))
    return "• " + " – ".join(partes)


def processar_alertas(banco: Banco) -> int:
    """Manda, para cada busca com alerta, as licitações que entraram desde o último envio."""
    with banco.conexao() as con:
        buscas = [dict(r) for r in con.execute("SELECT b.* FROM buscas b JOIN usuarios u ON u.id=b.usuario_id WHERE b.alerta=1 AND u.ativo=1 "
            "AND (u.admin=1 OR u.modulos IS NULL OR u.modulos LIKE '%\"licitacoes\"%')")]
        # marca d'água: a licitação mais nova que já existe agora
        marca = con.execute("SELECT MAX(inserido_em) FROM licitacoes").fetchone()[0] or ""
    enviados = 0
    for b in buscas:
        try:
            filtros = json.loads(b["filtros"])
        except ValueError:
            continue
        f = busca.filtros_de_dict(filtros)
        desde = max(b["ultimo_envio"] or "", b["criado_em"] or "")
        f.novas_desde = desde
        f.por_pagina, f.ordem = 8, "sessao"
        r = busca.pesquisar(banco, f)
        if r["total"]:
            n = r["total"]
            texto = "\n".join(_linha(x) for x in r["itens"])
            if n > len(r["itens"]):
                texto += f"\n… e mais {n - len(r['itens'])}."
            if _link_site():
                texto += f"\nVer todas: {_link_site()}"
            avisos.avisar(banco, b["usuario_id"], f"{n} licitação(ões) nova(s) em “{b['nome']}”", texto)
            enviados += 1
        with banco.escrita() as con:
            con.execute("UPDATE buscas SET ultimo_envio=? WHERE id=?", (max(marca, desde), b["id"]))
    return enviados


# ---------------------------------------------------------------- documentos com validade

def processar_documentos(banco: Banco, hoje: date | None = None) -> int:
    hoje = hoje or agora_br().date()
    with banco.conexao() as con:
        docs = [dict(r) for r in con.execute("SELECT * FROM documentos")]
        equipes = {uid: auth.equipe_do_ambiente(con, uid, "certidoes") for uid in {d["usuario_id"] for d in docs}}
    avisados = 0
    for d in docs:
        if not equipes[d["usuario_id"]]:
            continue
        try:
            validade = date.fromisoformat(d["validade"][:10])
        except ValueError:
            continue
        faltam = (validade - hoje).days
        if faltam > d["avisar_dias"] or faltam < -30:
            continue
        ultimo = date.fromisoformat(d["ultimo_aviso"]) if d.get("ultimo_aviso") else None
        marco = faltam in (d["avisar_dias"], 7, 3, 1, 0)
        if ultimo == hoje or not (ultimo is None or marco or (hoje - ultimo).days >= 7):
            continue
        if faltam > 0:
            titulo = f"{d['nome']} vence em {faltam} dia" + ("s" if faltam > 1 else "")
        elif faltam == 0:
            titulo = f"{d['nome']} vence hoje"
        else:
            titulo = f"{d['nome']} está vencido"
        texto = f"Validade: {validade.strftime('%d/%m/%Y')}. Renove para não ser desclassificado."
        if d.get("observacao"):
            texto += "\n" + d["observacao"]
        for uid in equipes[d["usuario_id"]]:
            avisos.avisar(banco, uid, titulo, texto)
        with banco.escrita() as con:
            con.execute("UPDATE documentos SET ultimo_aviso=? WHERE id=?", (hoje.isoformat(), d["id"]))
        avisados += 1
    return avisados


# ---------------------------------------------------------------- backup

def fazer_backup(banco: Banco, pasta: str | None = None, manter: int | None = None) -> str:
    pasta = pasta or os.path.join(os.path.dirname(banco.caminho) or ".", "backups")
    manter = manter or config.BACKUPS_MANTER
    os.makedirs(pasta, exist_ok=True)
    destino = os.path.join(pasta, f"spy-{agora_br().strftime('%Y-%m-%d')}.db")
    origem = sqlite3.connect(banco.caminho)
    copia = sqlite3.connect(destino)
    try:
        origem.backup(copia)
    finally:
        copia.close()
        origem.close()
    arquivos = sorted(f for f in os.listdir(pasta) if f.startswith("spy-") and f.endswith(".db"))
    for velho in arquivos[:-manter]:
        os.remove(os.path.join(pasta, velho))
    return destino


def ultimo_backup(banco: Banco) -> str | None:
    pasta = os.path.join(os.path.dirname(banco.caminho) or ".", "backups")
    if not os.path.isdir(pasta):
        return None
    arquivos = sorted(f for f in os.listdir(pasta) if f.startswith("spy-") and f.endswith(".db"))
    return os.path.join(pasta, arquivos[-1]) if arquivos else None


# ---------------------------------------------------------------- tarefas diárias

def tarefas_diarias(banco: Banco, agora: datetime | None = None) -> dict:
    agora = agora or agora_br()
    hoje = agora.date().isoformat()
    feito = {}
    if agora.hour >= 3 and not ja_rodou_hoje(banco, "backup", hoje):
        try:
            feito["backup"] = fazer_backup(banco)
        except Exception as e:
            log.exception("Backup falhou")
            feito["backup"] = f"erro: {e}"
        marcar_rodou(banco, "backup", hoje)
    if agora.hour >= config.HORA_RESUMO and not ja_rodou_hoje(banco, "resumo", hoje):
        marcar_rodou(banco, "resumo", hoje)  # marca antes: se falhar no meio, não repete mensagens
        feito["alertas"] = processar_alertas(banco)
        from . import carteira
        try:
            feito["boletim"] = carteira.processar_semanal(banco, agora.date())
        except Exception:
            log.exception("Boletim semanal falhou")
        from . import resumo
        try:
            feito["resumo"] = resumo.processar(banco, agora)
        except Exception:
            log.exception("Resumo diário falhou")
        feito["documentos"] = processar_documentos(banco, agora.date())
        from . import assinaturas
        try:
            feito["cobrancas"] = assinaturas.avisar_cobrancas(banco, agora.date())
        except Exception:
            log.exception("Avisos de cobrança falharam")
        from . import contratos
        try:
            feito["contratos"] = contratos.processar_avisos(banco, agora.date())
        except Exception:
            log.exception("Avisos de contratos falharam")
    if agora.hour >= 6 and not ja_rodou_hoje(banco, "cnpjs", hoje):
        marcar_rodou(banco, "cnpjs", hoje)
        from . import habilitacao  # consulta a Receita: roda à parte
        threading.Thread(target=habilitacao.verificar_todos, args=(banco,), daemon=True).start()
        feito["cnpjs"] = "verificando"
    if agora.hour >= 5 and not ja_rodou_hoje(banco, "certidoes", hoje):
        marcar_rodou(banco, "certidoes", hoje)
        from . import certidoes
        if certidoes.configurado():  # pode demorar: roda à parte para não atrasar os lembretes
            threading.Thread(target=certidoes.renovar, args=(banco, agora.date()), daemon=True).start()
            feito["certidoes"] = "renovando"
    return feito
