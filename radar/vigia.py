"""Vigia da coleta: percebe quando uma fonte de licitações para, avisa o dono do Spy e diz ao cliente a hora certa da última atualização."""
import logging
from datetime import datetime, timedelta

from . import avisos, config
from .db import Banco

log = logging.getLogger("radar.vigia")

NOMES = {"pncp": "PNCP", "comprasgov": "Compras.gov.br", "diarios": "Diários oficiais", "petrobras": "Petrobras"}
# leitura que valeu: terminou e, se teve falhas, mesmo assim trouxe alguma coisa
VALEU = "fim IS NOT NULL AND (erro IS NULL OR (novas + atualizadas > 0 AND erro NOT LIKE 'Interrompida%'))"
REPETIR_HORAS = 24   # enquanto continuar parada, lembra uma vez por dia


def horas_limite(fonte: str) -> float:
    """Quanto tempo sem uma leitura boa até considerar a fonte parada."""
    if fonte == "pncp":
        return max(6.0, 4 * config.COLETA_MUDANCAS_MIN / 60)
    return max(12.0, 4 * config.COLETA_INTERVALO_HORAS)


def _dt(v: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


def situacao(banco: Banco, agora: datetime | None = None) -> list[dict]:
    """Situação de cada fonte ligada. Horários em UTC, como estão no banco."""
    agora = agora or datetime.utcnow()
    saida = []
    with banco.conexao() as con:
        for f in ["pncp", *[x for x in config.FONTES if x != "pncp"]]:
            ok = con.execute(f"SELECT fim FROM coletas WHERE fonte=? AND {VALEU} ORDER BY id DESC LIMIT 1", (f,)).fetchone()
            ult = con.execute("SELECT inicio, fim, novas, atualizadas, erro FROM coletas WHERE fonte=? ORDER BY id DESC LIMIT 1", (f,)).fetchone()
            primeira = con.execute("SELECT min(inicio) FROM coletas WHERE fonte=?", (f,)).fetchone()[0]
            # a leitura completa do PNCP é demorada: se está andando e trazendo licitações, não está parada
            andando = bool(ult and not ult["fim"] and (ult["novas"] or 0) + (ult["atualizadas"] or 0) > 0
                           and agora - (_dt(ult["inicio"]) or agora) < timedelta(hours=12))
            desde = _dt(ok["fim"]) if ok else _dt(primeira)
            horas = (agora - desde).total_seconds() / 3600 if desde else None
            saida.append({"fonte": f, "nome": NOMES.get(f, f), "ultima_ok": ok["fim"] if ok else None,
                          "horas": round(horas, 1) if horas is not None else None, "limite": horas_limite(f),
                          "parada": bool(config.COLETA_AUTOMATICA and horas is not None and horas > horas_limite(f) and not andando),
                          "erro": ult["erro"] if ult else None})
    return saida


def avisar_donos(banco: Banco, titulo: str, texto: str) -> int:
    with banco.conexao() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM usuarios WHERE admin=1 AND ativo=1")]
    for uid in ids:
        try:
            avisos.avisar(banco, uid, titulo, texto)
        except Exception:
            log.exception("Aviso ao dono do Spy falhou")
    return len(ids)


def _br(utc: str | None) -> str:
    d = _dt(utc)
    return (d - timedelta(hours=3)).strftime("%d/%m às %H:%M") if d else "nunca"


def rodar(banco: Banco, agora: datetime | None = None) -> list[str]:
    """Avisa quando uma fonte para, lembra uma vez por dia e avisa quando ela volta."""
    agora = agora or datetime.utcnow()
    feitos = []
    for s in situacao(banco, agora):
        chave = "vigia:" + s["fonte"]
        with banco.conexao() as con:
            r = con.execute("SELECT valor FROM controle WHERE chave=?", (chave,)).fetchone()
        avisado = _dt(r[0]) if r else None
        if s["parada"] and (not avisado or agora - avisado >= timedelta(hours=REPETIR_HORAS)):
            with banco.escrita() as con:   # marca antes: se o envio falhar no meio, não repete a cada rodada
                con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                            (chave, agora.isoformat(timespec="seconds")))
            avisar_donos(banco, f"{s['nome']} parou de atualizar no Spy",
                         f"Última leitura boa: {_br(s['ultima_ok'])}. Os clientes veem esse horário na busca. "
                         "O Spy continua tentando sozinho e avisa quando voltar."
                         + (f"\nÚltimo erro: {s['erro'][:300]}" if s["erro"] else ""))
            feitos.append("parou:" + s["fonte"])
        elif avisado and not s["parada"]:
            with banco.escrita() as con:
                con.execute("DELETE FROM controle WHERE chave=?", (chave,))
            avisar_donos(banco, f"{s['nome']} voltou a atualizar", f"Leitura boa em {_br(s['ultima_ok'])}. Está tudo normal de novo.")
            feitos.append("voltou:" + s["fonte"])
    return feitos
