"""Resumo diário: licitações novas que combinam com o perfil, aberturas do funil e certidões vencendo."""
import logging
from datetime import date, datetime, timedelta

from . import auth, avisos, config, sugestoes
from .db import Banco

log = logging.getLogger("radar.resumo")


def _moeda(v) -> str:
    if not v:
        return "valor não informado"
    if v >= 1_000_000:
        return f"R$ {v / 1_000_000:.1f} mi".replace(".", ",")
    if v >= 1000:
        return f"R$ {v / 1000:.0f} mil"
    return f"R$ {v:.2f}".replace(".", ",")


def _dt(v: str | None) -> str:
    if not v or len(v) < 10:
        return "sem data"
    return f"{v[8:10]}/{v[5:7]}" + (f" às {v[11:16]}" if len(v) >= 16 and v[11:16] != "00:00" else "")


def montar(banco: Banco, uid: int, agora: datetime | None = None, max_novas: int = 5) -> dict | None:
    """Monta o resumo do dia de um usuário. Devolve None quando não há nada a dizer."""
    if agora is None:
        from .agenda import agora_br
        agora = agora_br()
    hoje = agora.date()
    limite_novas = (agora + timedelta(hours=3) - timedelta(hours=26)).strftime("%Y-%m-%d %H:%M")  # inserido_em é UTC
    partes, contagem = [], {"novas": 0, "aberturas": 0, "certidoes": 0}

    try:
        sug = sugestoes.sugerir(banco, uid, agora, limite=400)
    except Exception:
        log.exception("Sugestões do resumo falharam")
        sug = {"configurado": False, "itens": []}
    if sug.get("configurado"):
        novas = [x for x in sug["itens"] if (x.get("inserido_em") or x.get("data_publicacao") or "") >= limite_novas]
        contagem["novas"] = len(novas)
        if novas:
            linhas = [f"{i}. {x['objeto'][:110]} — {x.get('orgao_nome') or ''} ({x.get('uf') or '?'}) · {_moeda(x.get('valor_estimado'))}"
                      f" · abre {_dt(x.get('data_sessao'))} · {x['nota']}% compatível" for i, x in enumerate(novas[:max_novas], 1)]
            mais = f"\n…e mais {len(novas) - max_novas}." if len(novas) > max_novas else ""
            partes.append(f"✨ {len(novas)} nova{'s' if len(novas) > 1 else ''} para você:\n" + "\n".join(linhas) + mais)

    with banco.conexao() as con:
        eu = con.execute("SELECT id, cnpj, admin, modulos FROM usuarios WHERE id=?", (uid,)).fetchone()
        amb, mods = auth.dono_do_ambiente(con, uid), (auth.mods_do_usuario(con, eu) if eu else [])   # carteira e certidões são da empresa
        prox = [dict(r) for r in con.execute(
            "SELECT l.objeto, l.data_sessao, s.etapa FROM salvos s JOIN licitacoes l ON l.id=s.licitacao_id "
            "WHERE s.usuario_id=? AND s.etapa NOT IN ('perdeu','desistiu','ganhou') AND l.data_sessao >= ? AND l.data_sessao < ? "
            "ORDER BY l.data_sessao LIMIT 8",
            (amb if "licitacoes" in mods else None, agora.strftime("%Y-%m-%d %H:%M"), (hoje + timedelta(days=4)).isoformat()))]
        docs = [dict(r) for r in con.execute(
            "SELECT nome, validade FROM documentos WHERE usuario_id=? AND validade <= ? ORDER BY validade LIMIT 8",
            (amb if "certidoes" in mods else None, (hoje + timedelta(days=7)).isoformat()))]
    if prox:
        contagem["aberturas"] = len(prox)
        partes.append("📅 Aberturas do seu funil nos próximos dias:\n" + "\n".join(
            f"• {_dt(x['data_sessao'])} — {x['objeto'][:100]}" for x in prox))
    docs = [d for d in docs if d["validade"] >= (hoje - timedelta(days=30)).isoformat()]
    if docs:
        contagem["certidoes"] = len(docs)
        partes.append("📄 Certidões para renovar:\n" + "\n".join(
            f"• {d['nome']} — {'vencida' if d['validade'] < hoje.isoformat() else 'vence ' + _dt(d['validade'])}" for d in docs))
    if not partes:
        return None
    if config.SITE_URL:
        partes.append(f"Ver tudo: {config.SITE_URL}")
    return {"titulo": f"Resumo do Spy · {hoje.strftime('%d/%m')}", "texto": "\n\n".join(partes), "contagem": contagem}


def processar(banco: Banco, agora: datetime | None = None) -> int:
    """Manda o resumo do dia (app, WhatsApp e e-mail) para quem deixou ligado."""
    with banco.conexao() as con:
        uids = [r[0] for r in con.execute(
            "SELECT id FROM usuarios WHERE ativo=1 AND COALESCE(resumo_diario,1)=1 "
            "AND (admin=1 OR modulos IS NULL OR modulos LIKE '%\"licitacoes\"%')")]
    enviados = 0
    for uid in uids:
        try:
            r = montar(banco, uid, agora)
            if r:
                avisos.avisar(banco, uid, r["titulo"], r["texto"])
                enviados += 1
        except Exception:
            log.exception("Resumo do usuário %s falhou", uid)
    return enviados
