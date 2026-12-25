"""Pesquisa de licitações com filtros."""
import re
from array import array
from dataclasses import dataclass, field

from . import consorcio, memoria, segmentos
from .db import Banco

ORDENS = {
    "sessao": "l.data_sessao IS NULL, l.data_sessao ASC",
    "-sessao": "l.data_sessao DESC",
    "valor": "l.valor_estimado IS NULL, l.valor_estimado ASC",
    "-valor": "l.valor_estimado IS NULL, l.valor_estimado DESC",
    "publicacao": "l.data_publicacao DESC",
    "relevancia": "f.rank",
}


@dataclass
class Filtros:
    q: str | None = None                 # palavras do objeto; "-palavra" exclui
    valor_min: float | None = None
    valor_max: float | None = None
    esfera: list[str] = field(default_factory=list)       # federal, estadual, municipal, distrital
    uf: list[str] = field(default_factory=list)
    municipio: str | None = None
    municipio_ibge: str | None = None
    modalidade: list[int] = field(default_factory=list)
    srp: bool | None = None               # registro de preços
    financiamento: list[str] = field(default_factory=list)  # BID, BIRD, CAF, BNDES... ou "qualquer"
    financiamento_tipo: str | None = None  # internacional | nacional
    abertura_de: str | None = None         # período da sessão/abertura (AAAA-MM-DD)
    abertura_ate: str | None = None
    publicado_de: str | None = None
    somente_abertas: bool = True
    orgao: str | None = None
    fonte: list[str] = field(default_factory=list)   # pncp, comprasgov, diario, petrobras
    estatal: bool | None = None                       # True = só estatais
    novas_desde: str | None = None
    segmento: list[str] = field(default_factory=list)
    origem: list[str] = field(default_factory=list)  # proprio, federal, estadual, emprestimo, nao_identificada                    # só licitações que entraram no Spy depois disso
    ordem: str = "sessao"
    pagina: int = 1
    por_pagina: int = 20


_TOKEN = re.compile(r"-?[\wÀ-ÿ]+", re.UNICODE)


def montar_fts(q: str) -> str | None:
    """Transforma o texto digitado numa consulta FTS5 segura.

    "merenda escolar -carne" -> "merenda"* AND "escolar"* NOT "carne"*
    Frases entre aspas são mantidas: "material de limpeza".
    """
    frases = re.findall(r'"([^"]+)"', q)
    resto = re.sub(r'"[^"]+"', " ", q)
    incluir = [f'"{f.strip()}"' for f in frases if f.strip()]
    excluir = []
    for t in _TOKEN.findall(resto):
        if t.startswith("-"):
            if len(t) > 1:
                excluir.append(f'"{t[1:]}"*')
        elif len(t) >= 2:
            incluir.append(f'"{t}"*')
    if not incluir:
        return None
    expr = " AND ".join(incluir)
    for e in excluir:
        expr += f" NOT {e}"
    return expr


def pesquisar(banco: Banco, f: Filtros) -> dict:
    where, params, join = [], [], ""
    ordem = ORDENS.get(f.ordem, ORDENS["sessao"])

    fts = montar_fts(f.q) if f.q else None
    if fts and f.ordem == "relevancia":
        join = "JOIN licitacoes_fts f ON f.rowid = l.rowid"
        where.append("licitacoes_fts MATCH ?")
        params.append(fts)
    elif fts:
        # procura no objeto e também na descrição dos itens
        where.append("(l.rowid IN (SELECT rowid FROM licitacoes_fts WHERE licitacoes_fts MATCH ?) OR l.id IN "
                     "(SELECT i.licitacao_id FROM itens_fts fi JOIN itens i ON i.rowid = fi.rowid WHERE itens_fts MATCH ?))")
        params += [fts, fts]
    elif f.ordem == "relevancia":
        ordem = ORDENS["sessao"]

    if f.valor_min is not None:
        where.append("l.valor_estimado >= ?"); params.append(f.valor_min)
    if f.valor_max is not None:
        where.append("l.valor_estimado <= ?"); params.append(f.valor_max)

    def _em(coluna, valores):
        where.append(f"{coluna} IN ({','.join('?' * len(valores))})")
        params.extend(valores)

    if f.esfera:
        _em("l.esfera", [e.lower() for e in f.esfera])
    if f.uf:
        _em("l.uf", [u.upper() for u in f.uf])
    if f.modalidade:
        _em("l.modalidade_id", list(f.modalidade))
    if f.municipio:
        where.append("l.municipio LIKE ?"); params.append(f"%{f.municipio}%")
    if f.municipio_ibge:
        where.append("l.municipio_ibge = ?"); params.append(f.municipio_ibge)
    if f.orgao:
        where.append("(l.orgao_nome LIKE ? OR l.orgao_cnpj = ?)")
        params += [f"%{f.orgao}%", re.sub(r"\D", "", f.orgao)]
    if f.fonte:
        _em("l.fonte", [x.lower() for x in f.fonte])
    segs = [x for x in f.segmento if x]
    if segs:
        where.append("(" + " OR ".join("COALESCE(l.segmento,'') LIKE ?" for _ in segs) + ")")
        params += [f"%,{x},%" for x in segs]
    ors = [o for o in f.origem if o]
    if ors:
        partes = []
        for o in ors:
            if o == "nao_identificada":
                partes.append("(l.origens IS NULL OR l.origens = '')")
            else:
                partes.append("(',' || COALESCE(l.origens,'') || ',') LIKE ?")
                params.append(f"%,{o},%")
        where.append("(" + " OR ".join(partes) + ")")
    if f.novas_desde:
        where.append("l.inserido_em > ?"); params.append(f.novas_desde)
    if f.estatal is not None:
        where.append("l.estatal = ?"); params.append(1 if f.estatal else 0)
    if f.srp is not None:
        where.append("l.srp = ?"); params.append(1 if f.srp else 0)

    fins = [x.strip() for x in f.financiamento if x.strip()]
    if any(x.lower() == "nenhum" for x in fins):
        where.append("l.financiamento IS NULL")
    elif any(x.lower() == "qualquer" for x in fins):
        where.append("l.financiamento IS NOT NULL")
    elif fins:
        # financiamento é guardado como "BID,BNDES"
        where.append("(" + " OR ".join("(',' || l.financiamento || ',') LIKE ?" for _ in fins) + ")")
        params += [f"%,{x.upper() if x.lower() != 'kfw' else 'KfW'},%" for x in fins]
    if f.financiamento_tipo:
        where.append("l.financiamento_tipo = ?"); params.append(f.financiamento_tipo.lower())

    if f.abertura_de:
        where.append("l.data_sessao >= ?"); params.append(f.abertura_de[:10])
    if f.abertura_ate:
        where.append("l.data_sessao < date(?, '+1 day')"); params.append(f.abertura_ate[:10])
    if f.publicado_de:
        where.append("l.data_publicacao >= ?"); params.append(f.publicado_de[:10])
    if f.somente_abertas:
        where.append("(l.data_sessao IS NULL OR l.data_sessao >= datetime('now', '-3 hours'))")

    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    por_pagina = max(1, min(f.por_pagina, 100))
    pagina = max(1, f.pagina)

    def _achar():
        with banco.conexao() as con:
            return array("q", (r[0] for r in con.execute(
                f"SELECT l.rowid FROM licitacoes l {join} {sql_where} ORDER BY {ordem}", params)))

    # a lista de quais licitações casam (e a ordem) é igual para todos: calcula uma vez e serve para todas as páginas.
    # Os dados de cada licitação são sempre lidos na hora.
    ids = memoria.lembrar(("busca", banco.caminho, sql_where, ordem, tuple(params)), 45, _achar)
    total = len(ids)
    pag = ids[(pagina - 1) * por_pagina:pagina * por_pagina]
    linhas = []
    if pag:
        with banco.conexao() as con:
            achadas = {r["_rid"]: r for r in con.execute(
                f"SELECT l.*, l.rowid AS _rid FROM licitacoes l WHERE l.rowid IN ({','.join('?' * len(pag))})", list(pag))}
        for i in pag:
            if i in achadas:
                linhas.append({k: achadas[i][k] for k in achadas[i].keys() if k != "_rid"})
    return {
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "paginas": (total + por_pagina - 1) // por_pagina,
        "itens": [formatar(dict(r)) for r in linhas],
    }


def formatar(r: dict) -> dict:
    r["srp"] = bool(r.get("srp"))
    r["estatal"] = bool(r.get("estatal"))
    r["origens"] = r["origens"].split(",") if r.get("origens") else []
    r.pop("origem_verificada", None)
    r["segmentos"] = [x for x in (r.pop("segmento", None) or "").split(",") if x]
    r["financiamento"] = r["financiamento"].split(",") if r.get("financiamento") else []
    if not r.get("consorcio"):   # o próprio aviso já diz se aceita consórcio (só quando é claro)
        a = consorcio.analisar_texto(f"{r.get('objeto') or ''}\n{r.get('informacao') or ''}")
        if a["situacao"] in (consorcio.PERMITIDO, consorcio.VEDADO):
            r["consorcio"], r["consorcio_trecho"], r["consorcio_fonte"] = a["situacao"], a["trecho"], "aviso"
    return r


def obter(banco: Banco, lic_id: str) -> dict | None:
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM licitacoes WHERE id=?", (lic_id,)).fetchone()
    return formatar(dict(r)) if r else None


def opcoes(banco: Banco) -> dict:
    """Valores disponíveis para montar os filtros no site (iguais para todos; refeitos a cada minuto)."""
    return memoria.lembrar(("opcoes", banco.caminho), 60, lambda: _opcoes(banco))


def contagens(banco: Banco, agora_s: str, sete: str) -> dict:
    """Números gerais do painel (iguais para todos; refeitos a cada minuto)."""
    def fazer():
        with banco.conexao() as con:
            um = lambda sql, *p: con.execute(sql, p).fetchone()[0]
            return {"abertas": um("SELECT COUNT(*) FROM licitacoes WHERE data_sessao IS NULL OR data_sessao >= ?", agora_s),
                    "novas_24h": um("SELECT COUNT(*) FROM licitacoes WHERE inserido_em >= datetime('now','-1 day')"),
                    "abrem_7_dias": um("SELECT COUNT(*) FROM licitacoes WHERE data_sessao >= ? AND data_sessao <= ?", agora_s, sete)}
    return memoria.lembrar(("contagens", banco.caminho), 60, fazer)


def _opcoes(banco: Banco) -> dict:
    with banco.conexao() as con:
        ufs = [r[0] for r in con.execute("SELECT DISTINCT uf FROM licitacoes WHERE uf IS NOT NULL ORDER BY uf")]
        mods = [dict(r) for r in con.execute(
            "SELECT modalidade_id AS id, modalidade AS nome, COUNT(*) AS total FROM licitacoes "
            "WHERE modalidade_id IS NOT NULL GROUP BY modalidade_id ORDER BY total DESC")]
        fins = {}
        for (v,) in con.execute("SELECT financiamento FROM licitacoes WHERE financiamento IS NOT NULL"):
            for s in v.split(","):
                fins[s] = fins.get(s, 0) + 1
        ult = con.execute("SELECT * FROM coletas WHERE fonte='pncp' ORDER BY id DESC LIMIT 1").fetchone()
        total = con.execute("SELECT COUNT(*) FROM licitacoes").fetchone()[0]
        por_fonte = {r[0]: r[1] for r in con.execute("SELECT fonte, COUNT(*) FROM licitacoes GROUP BY fonte")}
        estatais = con.execute("SELECT COUNT(*) FROM licitacoes WHERE estatal=1").fetchone()[0]
        segs = {}
        for (v, n) in con.execute("SELECT segmento, COUNT(*) FROM licitacoes WHERE segmento IS NOT NULL "
                                  "AND (data_sessao IS NULL OR data_sessao >= datetime('now','-3 hours')) GROUP BY segmento"):
            for x in v.split(","):
                if x:
                    segs[x] = segs.get(x, 0) + n
        coletas_fonte = {r["fonte"]: dict(r) for r in con.execute(
            "SELECT c.* FROM coletas c JOIN (SELECT fonte, MAX(id) mid FROM coletas GROUP BY fonte) u ON c.id=u.mid")}
    return {
        "esferas": ["federal", "estadual", "municipal", "distrital"],
        "ufs": ufs,
        "modalidades": mods,
        "financiamentos": [{"sigla": k, "total": v} for k, v in sorted(fins.items(), key=lambda x: -x[1])],
        "total_licitacoes": total,
        "por_fonte": por_fonte,
        "estatais": estatais,
        "segmentos": [{"chave": k, "nome": n, "total": segs.get(k, 0)} for k, n in segmentos.NOMES.items()],
        "coletas_por_fonte": coletas_fonte,
        "ultima_coleta": dict(ult) if ult else None,
    }


def _lista(v):
    if v is None or v == "":
        return []
    return v if isinstance(v, list) else [x for x in str(v).split(",") if x]


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _bool(v):
    if v in (None, ""):
        return None
    return str(v).lower() in ("1", "true", "sim")


def filtros_de_dict(d: dict) -> Filtros:
    """Monta os filtros a partir dos mesmos nomes usados na API /licitacoes."""
    d = d or {}
    return Filtros(
        q=d.get("q") or None, valor_min=_num(d.get("valor_min")), valor_max=_num(d.get("valor_max")),
        esfera=_lista(d.get("esfera")), uf=_lista(d.get("uf")), municipio=d.get("municipio") or None,
        modalidade=[int(x) for x in _lista(d.get("modalidade")) if str(x).isdigit()],
        srp=_bool(d.get("srp")), financiamento=_lista(d.get("financiamento")),
        financiamento_tipo=d.get("financiamento_tipo") or None, abertura_de=d.get("abertura_de") or None,
        abertura_ate=d.get("abertura_ate") or None, orgao=d.get("orgao") or None, fonte=_lista(d.get("fonte")),
        estatal=_bool(d.get("estatal")), ordem=d.get("ordem") or "sessao", origem=_lista(d.get("origem")), segmento=_lista(d.get("segmento")),
    )
