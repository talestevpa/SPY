"""Perfil de interesse da empresa e licitações sugeridas com nota de compatibilidade (0 a 100)."""
import json
import re
from datetime import datetime, timedelta

from . import busca, memoria, segmentos
from .db import Banco

UFS = {"AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR", "PE", "PI", "RJ",
       "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"}


def _termos(v, maximo=15) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[,;\n]", v)
    out = []
    for t in v or []:
        t = " ".join(str(t).split())[:60]
        if len(t) >= 3 and t.lower() not in [o.lower() for o in out]:
            out.append(t)
    return out[:maximo]


def limpar(d: dict) -> dict:
    def num(x):
        from .contratos import numero_br
        v = numero_br(x)
        return v if v and v > 0 else None
    return {"palavras": _termos(d.get("palavras")), "excluir": _termos(d.get("excluir")),
            "segmentos": [s for s in (d.get("segmentos") or []) if s in segmentos.NOMES],
            "ufs": sorted({str(u).upper().strip() for u in (d.get("ufs") or []) if str(u).upper().strip() in UFS}),
            "valor_min": num(d.get("valor_min")), "valor_max": num(d.get("valor_max"))}


def ler(banco: Banco, uid: int) -> dict:
    with banco.conexao() as con:
        r = con.execute("SELECT dados FROM perfis WHERE usuario_id=?", (uid,)).fetchone()
    try:
        return limpar(json.loads(r[0])) if r else limpar({})
    except (TypeError, ValueError):
        return limpar({})


def gravar(banco: Banco, uid: int, dados: dict) -> dict:
    p = limpar(dados)
    with banco.escrita() as con:
        con.execute("INSERT INTO perfis (usuario_id, dados) VALUES (?, ?) ON CONFLICT(usuario_id) DO UPDATE SET "
                    "dados=excluded.dados, atualizado_em=datetime('now')", (uid, json.dumps(p, ensure_ascii=False)))
    return p


def configurado(p: dict) -> bool:
    return bool(p["palavras"] or p["segmentos"])


def _fts(termo: str) -> str:
    palavras = [w for w in re.findall(r"\w+", termo, re.UNICODE) if len(w) > 1]
    return " ".join(f'"{w}"' for w in palavras)


def sugerir(banco: Banco, uid: int, agora: datetime, limite: int = 30) -> dict:
    p = ler(banco, uid)
    if not configurado(p):
        return {"configurado": False, "perfil": p, "itens": []}
    chave = ("sugestoes", banco.caminho, json.dumps(p, sort_keys=True), agora.strftime("%Y-%m-%d %H:%M"), limite)
    r = memoria.lembrar(chave, 60, lambda: _sugerir(banco, p, agora, limite))
    return {**r, "perfil": p, "itens": [dict(x) for x in r["itens"]]}


def _sugerir(banco: Banco, p: dict, agora: datetime, limite: int) -> dict:
    agora_s = agora.strftime("%Y-%m-%d %H:%M:%S")
    prazo_bom = (agora + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    base = "l.data_sessao >= ?"
    params_base: list = [agora_s]
    if p["ufs"]:
        base += f" AND l.uf IN ({','.join('?' * len(p['ufs']))})"
        params_base += p["ufs"]
    acertos: dict[str, set] = {}
    with banco.conexao() as con:
        for termo in p["palavras"]:
            q = _fts(termo)
            if not q:
                continue
            for (i,) in con.execute(f"SELECT l.id FROM licitacoes_fts f JOIN licitacoes l ON l.rowid=f.rowid "
                                    f"WHERE licitacoes_fts MATCH ? AND {base} LIMIT 3000", [q, *params_base]):
                acertos.setdefault(i, set()).add(termo)
        por_seg = set()
        for sg in p["segmentos"]:
            for (i,) in con.execute(f"SELECT l.id FROM licitacoes l WHERE COALESCE(l.segmento,'') LIKE ? AND {base} LIMIT 3000",
                                    [f"%,{sg},%", *params_base]):
                por_seg.add(i)
        ids = list(set(acertos) | por_seg)
        linhas = []
        for k in range(0, len(ids), 500):
            parte = ids[k:k + 500]
            linhas += [dict(r) for r in con.execute(f"SELECT id, objeto, segmento, uf, valor_estimado, data_sessao FROM licitacoes WHERE id IN ({','.join('?' * len(parte))})", parte)]
    excl = [segmentos.normalizar(t) for t in p["excluir"]]
    n_pal = max(1, min(len(p["palavras"]), 3))
    itens = []
    for r in linhas:
        if excl:
            obj = segmentos.normalizar(r["objeto"])
            if any(t and t in obj for t in excl):
                continue
        nota, motivos = 0, []
        pal = sorted(acertos.get(r["id"], ()))
        if pal:
            nota += round(45 * min(1, len(pal) / n_pal))
            motivos.append("fala de " + ", ".join(f"“{t}”" for t in pal[:3]))
        segs = set(segmentos.lista(r.get("segmento"))) & set(p["segmentos"])
        if segs:
            nota += 25
            motivos.append("segmento " + ", ".join(segmentos.NOMES[s] for s in segs))
        if p["ufs"]:
            nota += 15
            motivos.append(f"em {r.get('uf')}")
        else:
            nota += 8
        v = r.get("valor_estimado")
        if p["valor_min"] is None and p["valor_max"] is None:
            nota += 5
        elif v:
            if (p["valor_min"] is None or v >= p["valor_min"]) and (p["valor_max"] is None or v <= p["valor_max"]):
                nota += 10
                motivos.append("valor na sua faixa")
            else:
                nota -= 10
        if (r.get("data_sessao") or "") >= prazo_bom:
            nota += 5
        r["nota"] = max(1, min(100, nota))
        r["motivos"] = motivos
        itens.append(r)
    itens.sort(key=lambda x: (-x["nota"], x.get("data_sessao") or ""))
    completas = []   # os dados completos só das que vão aparecer
    for x in itens[:limite]:
        r = busca.obter(banco, x["id"])
        if r:
            completas.append({**r, "nota": x["nota"], "motivos": x["motivos"]})
    return {"configurado": True, "perfil": p, "total": len(itens), "itens": completas}
