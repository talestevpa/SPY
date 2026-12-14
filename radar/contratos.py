"""Gestão de contratos da empresa: vigência, aditivos, planilha, financeiro e comunicações."""
import logging
import re
import urllib.parse
from datetime import date, timedelta

from . import avisos
from .db import Banco

log = logging.getLogger("radar.contratos")

STATUS = ["ativo", "suspenso", "encerrado", "rescindido"]
SITUACOES = ["vigente", "a_expirar", "vencido", "encerrado"]
NOMES_SITUACAO = {"vigente": "Vigente", "a_expirar": "A expirar", "vencido": "Vencido", "encerrado": "Encerrado"}

# campos aceitos: t = texto, n = número, d = data AAAA-MM-DD, i = inteiro, e:<opções> = escolha
CAMPOS = {
    "contratos": {
        "numero": "t", "orgao": "t", "orgao_cnpj": "t", "objeto": "t", "processo": "t", "modalidade": "t",
        "valor_inicial": "n", "data_assinatura": "d", "vigencia_inicio": "d", "vigencia_fim": "d",
        "status": "e:" + ",".join(STATUS), "gestor_nome": "t", "gestor_email": "t", "gestor_telefone": "t",
        "fiscal_nome": "t", "observacoes": "t", "avisar_dias": "i", "licitacao_id": "t",
        "data_base": "d", "indice_reajuste": "t",
    },
    "itens": {"numero": "t", "descricao": "t", "unidade": "t", "quantidade": "n", "valor_unitario": "n", "qtd_executada": "n"},
    "aditivos": {"numero": "t", "tipo": "e:prazo,valor,prazo_valor,reequilibrio,apostilamento,outro", "data": "d",
                 "nova_vigencia_fim": "d", "valor": "n", "descricao": "t"},
    "registros": {"tipo": "e:email,notificacao,documento", "titulo": "t", "data": "d", "de_para": "t", "texto": "t",
                  "prazo_resposta": "d", "situacao": "e:pendente,respondida,arquivada"},
    "financeiro": {"tipo": "e:empenho,medicao,nota_fiscal,pagamento", "numero": "t", "data": "d", "competencia": "t",
                   "valor": "n", "vencimento": "d", "situacao": "e:pendente,paga", "descricao": "t"},
}
TABELAS = {"itens": "contrato_itens", "aditivos": "contrato_aditivos", "registros": "contrato_registros",
           "financeiro": "contrato_financeiro"}
OBRIGATORIOS = {"contratos": ["objeto"], "itens": ["descricao"], "aditivos": ["tipo"], "registros": ["tipo", "titulo"],
                "financeiro": ["tipo", "valor"]}
COM_ARQUIVO = {"aditivos", "registros", "financeiro"}


class Erro(ValueError):
    pass


def numero_br(v) -> float | None:
    """Aceita 1.234,56 · 1234.56 · R$ 1.234 · 12,5."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d,.\-]", "", str(v))
    if not s or s in "-.,":
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") > 1 or re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def data_iso(v) -> str | None:
    s = str(v or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        a, mm, d = m.groups()
    else:
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
        if not m:
            raise Erro(f"Data inválida: {s}. Use DD/MM/AAAA")
        d, mm, a = m.groups()
    try:
        return date(int(a), int(mm), int(d)).isoformat()
    except ValueError:
        raise Erro(f"Data inválida: {s}")


def limpar(tipo: str, dados: dict, parcial: bool = False) -> dict:
    """Confere e converte os campos de um formulário."""
    saida = {}
    for campo, regra in CAMPOS[tipo].items():
        if campo not in dados:
            continue
        v = dados[campo]
        if regra == "t":
            v = str(v or "").strip()[:4000] or None
        elif regra == "n":
            v = numero_br(v)
            if v is None and dados[campo] not in (None, ""):
                raise Erro(f"Valor inválido em {campo}")
        elif regra == "i":
            v = int(numero_br(v) or 0)
        elif regra == "d":
            v = data_iso(v)
        elif regra.startswith("e:"):
            v = str(v or "").strip() or None
            if v and v not in regra[2:].split(","):
                raise Erro(f"Opção inválida em {campo}")
        saida[campo] = v
    if not parcial:
        for campo in OBRIGATORIOS[tipo]:
            if saida.get(campo) in (None, ""):
                raise Erro({"objeto": "Descreva o objeto do contrato", "descricao": "Descreva o item",
                            "titulo": "Escreva um título", "valor": "Informe o valor"}.get(campo, f"Preencha {campo}"))
    for k in ("valor_inicial", "quantidade", "valor_unitario", "qtd_executada"):
        if k in saida and saida[k] is None:
            saida[k] = 0
    if tipo == "aditivos" and "valor" in saida and saida["valor"] is None:
        saida["valor"] = 0
    return saida


# ---------------------------------------------------------------- cálculos


def _soma(lista, tipo=None, campo="valor"):
    return round(sum((x.get(campo) or 0) for x in lista if tipo is None or x.get("tipo") == tipo), 2)


def resumo(c: dict, itens: list, aditivos: list, financeiro: list, registros: list, hoje: date, dias_alerta: int | None = None) -> dict:
    vig = c.get("vigencia_fim")
    for a in aditivos:
        if a.get("nova_vigencia_fim") and (not vig or a["nova_vigencia_fim"] > vig):
            vig = a["nova_vigencia_fim"]
    valor_atual = round((c.get("valor_inicial") or 0) + _soma(aditivos), 2)
    dias = (date.fromisoformat(vig) - hoje).days if vig else None
    limite = c.get("avisar_dias") if dias_alerta is None else dias_alerta
    if c.get("status") in ("encerrado", "rescindido"):
        sit = "encerrado"
    elif dias is None:
        sit = "vigente"
    elif dias < 0:
        sit = "vencido"
    elif dias <= (limite if limite is not None else 90):
        sit = "a_expirar"
    else:
        sit = "vigente"
    faturado = _soma(financeiro, "nota_fiscal")
    medido = _soma(financeiro, "medicao")
    recebido = _soma(financeiro, "pagamento")
    executado = max(faturado, medido)
    hoje_s = hoje.isoformat()
    nfs_vencidas = [f for f in financeiro if f.get("tipo") == "nota_fiscal" and f.get("situacao") != "paga"
                    and f.get("vencimento") and f["vencimento"] < hoje_s]
    pend = [r for r in registros if r.get("tipo") == "notificacao" and (r.get("situacao") or "pendente") == "pendente"]
    prox = min((r["prazo_resposta"] for r in pend if r.get("prazo_resposta")), default=None)
    planilha_total = round(sum((i.get("quantidade") or 0) * (i.get("valor_unitario") or 0) for i in itens), 2)
    planilha_exec = round(sum((i.get("qtd_executada") or 0) * (i.get("valor_unitario") or 0) for i in itens), 2)
    reaj = proximo_reajuste(c, hoje)
    return {
        "proximo_reajuste": reaj,
        "vigencia_atual": vig, "dias_restantes": dias, "situacao": sit, "situacao_nome": NOMES_SITUACAO[sit],
        "valor_atual": valor_atual, "aditivos_valor": _soma(aditivos), "n_aditivos": len(aditivos),
        "empenhado": _soma(financeiro, "empenho"), "medido": medido, "faturado": faturado, "recebido": recebido,
        "a_receber": round(faturado - recebido, 2), "saldo": round(valor_atual - executado, 2),
        "executado_pct": round(100 * executado / valor_atual, 1) if valor_atual else 0,
        "nfs_vencidas": len(nfs_vencidas), "nfs_vencidas_valor": _soma(nfs_vencidas),
        "notificacoes_pendentes": len(pend), "proximo_prazo": prox,
        "planilha_total": planilha_total, "planilha_executado": planilha_exec,
        "n_itens": len(itens), "n_emails": sum(1 for r in registros if r.get("tipo") == "email"),
        "n_documentos": sum(1 for r in registros if r.get("tipo") == "documento"),
        "n_notificacoes": sum(1 for r in registros if r.get("tipo") == "notificacao"),
    }


def proximo_reajuste(c: dict, hoje: date) -> str | None:
    """Aniversário da data-base (ou do início da vigência) a partir de 12 meses."""
    base = c.get("data_base") or c.get("vigencia_inicio")
    if not base or c.get("status") in ("encerrado", "rescindido"):
        return None
    try:
        b = date.fromisoformat(base)
    except ValueError:
        return None
    ano = max(hoje.year, b.year + 1)
    for a in (ano, ano + 1):
        try:
            d = b.replace(year=a)
        except ValueError:  # 29/02
            d = date(a, 3, 1)
        if d >= hoje and d > b:
            return d.isoformat()
    return None


def _filhos(con, ids: list[int]) -> dict:
    out = {i: {"itens": [], "aditivos": [], "registros": [], "financeiro": []} for i in ids}
    if not ids:
        return out
    ph = ",".join("?" * len(ids))
    for sub, tab in TABELAS.items():
        ordem = {"itens": "id", "aditivos": "COALESCE(data,'') , id", "registros": "COALESCE(data, criado_em) DESC, id DESC",
                 "financeiro": "COALESCE(data,'') DESC, id DESC"}[sub]
        for r in con.execute(f"SELECT * FROM {tab} WHERE contrato_id IN ({ph}) ORDER BY {ordem}", ids):
            d = dict(r)
            d["tem_arquivo"] = bool(d.pop("arquivo", None)) if "arquivo" in d else False
            out[d["contrato_id"]][sub].append(d)
    return out


def listar(banco: Banco, empresa: str, hoje: date, situacao: str | None = None, dias: int | None = None,
           q: str | None = None) -> dict:
    with banco.conexao() as con:
        cs = [dict(r) for r in con.execute("SELECT * FROM contratos WHERE empresa=? ORDER BY COALESCE(vigencia_fim,'9999')",
                                           (empresa,))]
        filhos = _filhos(con, [c["id"] for c in cs])
    termo = (q or "").strip().lower()
    itens, contagem = [], {k: 0 for k in SITUACOES}
    totais = {"valor_atual": 0.0, "a_receber": 0.0, "saldo": 0.0}
    for c in cs:
        f = filhos[c["id"]]
        r = resumo(c, f["itens"], f["aditivos"], f["financeiro"], f["registros"], hoje, dias)
        if termo and termo not in " ".join(str(c.get(k) or "") for k in ("numero", "orgao", "objeto", "processo")).lower():
            continue
        contagem[r["situacao"]] += 1
        if situacao and situacao != "todos" and r["situacao"] != situacao:
            continue
        if r["situacao"] != "encerrado":
            for k in totais:
                totais[k] += r[k]
        itens.append({**c, **r})
    ordem = {"vencido": 0, "a_expirar": 1, "vigente": 2, "encerrado": 3}
    itens.sort(key=lambda x: (ordem[x["situacao"]], x["vigencia_atual"] or "9999"))
    contagem["todos"] = sum(contagem[k] for k in SITUACOES)
    return {"itens": itens, "contagem": contagem, "totais": {k: round(v, 2) for k, v in totais.items()}}


def detalhe(banco: Banco, empresa: str, cid: int, hoje: date) -> dict | None:
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM contratos WHERE id=? AND empresa=?", (cid, empresa)).fetchone()
        if not r:
            return None
        c = dict(r)
        f = _filhos(con, [cid])[cid]
    return {**c, **f, "resumo": resumo(c, f["itens"], f["aditivos"], f["financeiro"], f["registros"], hoje)}


# ---------------------------------------------------------------- planilha colada do Excel


def ler_planilha(texto: str) -> list[dict]:
    """Linhas copiadas do Excel: [item] descrição, [unidade], quantidade, valor unitário (tab ou ;)."""
    itens = []
    for linha in (texto or "").splitlines():
        cols = [c.strip() for c in (linha.split("\t") if "\t" in linha else linha.split(";"))]
        while cols and cols[-1] == "":
            cols.pop()
        if len(cols) < 2:
            continue
        numero = None
        if len(cols) >= 5 and re.fullmatch(r"\d+(\.\d+)*", cols[0]):
            numero, cols = cols[0], cols[1:]
        if len(cols) >= 4:
            desc, unid, qtd, vu = cols[0], cols[1] or None, numero_br(cols[2]), numero_br(cols[3])
        elif len(cols) == 3:
            desc, unid, qtd, vu = cols[0], None, numero_br(cols[1]), numero_br(cols[2])
        else:
            desc, unid, qtd, vu = cols[0], None, numero_br(cols[1]), 0
        if qtd is None or not desc:  # cabeçalho ou linha sem número
            continue
        itens.append({"numero": numero, "descricao": desc[:500], "unidade": unid, "quantidade": qtd, "valor_unitario": vu or 0})
    return itens


# ---------------------------------------------------------------- importação do Compras.gov.br

COMPRAS = "https://dadosabertos.compras.gov.br"


def _chave_comprasgov(i: dict) -> str:
    return "comprasgov:" + (str(i.get("numeroControlePncpContrato") or "").strip()
                            or f"{i.get('codigoUnidadeGestora')}-{i.get('numeroContrato')}")


def converter_comprasgov(i: dict) -> dict | None:
    if i.get("contratoExcluido") in (True, "true", 1):
        return None
    objeto = " ".join(str(i.get("objeto") or "").split())
    if not objeto:
        return None
    def d(k):
        v = str(i.get(k) or "")[:10]
        return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else None
    return {"numero": str(i.get("numeroContrato") or "").strip() or None,
            "orgao": (i.get("nomeUnidadeGestora") or i.get("nomeOrgao") or "").strip() or None,
            "objeto": objeto[:4000], "processo": (str(i.get("processo") or "").strip() or None),
            "modalidade": (i.get("nomeModalidadeCompra") or "").strip() or None,
            "valor_inicial": numero_br(i.get("valorGlobal")) or 0,
            "vigencia_inicio": d("dataVigenciaInicial"), "vigencia_fim": d("dataVigenciaFinal"),
            "chave_externa": _chave_comprasgov(i)}


def importar_comprasgov(banco: Banco, empresa: str, cnpj: str, usuario_id: int, anos: int = 5, buscar=None) -> dict:
    """Traz os contratos federais em que o CNPJ é o fornecedor (com a planilha de itens)."""
    from .fontes import _itens
    from .pncp import _get_json
    buscar = buscar or _get_json
    hoje = date.today()
    novos = atualizados = itens_n = 0
    for a in range(anos, -1, -1):
        ini = date(hoje.year - a, 1, 1)
        fim = min(date(hoje.year - a, 12, 31), hoje + timedelta(days=1))
        janela = {"niFornecedor": cnpj, "dataVigenciaInicialMin": ini.isoformat(), "dataVigenciaInicialMax": fim.isoformat(),
                  "tamanhoPagina": 500}
        pagina = 1
        while True:
            dados = buscar(f"{COMPRAS}/modulocontratos/1_consultarContratos?{urllib.parse.urlencode({**janela, 'pagina': pagina})}")
            lista, paginas = _itens(dados)
            for i in lista:
                c = converter_comprasgov(i)
                if not c:
                    continue
                with banco.escrita() as con:
                    r = con.execute("SELECT * FROM contratos WHERE empresa=? AND chave_externa=?",
                                    (empresa, c["chave_externa"])).fetchone()
                    if r:  # só completa o que estiver vazio: não desfaz edições da empresa
                        vazios = {k: v for k, v in c.items() if v and not r[k]}
                        if vazios:
                            sets = ", ".join(f"{k}=?" for k in vazios)
                            con.execute(f"UPDATE contratos SET {sets}, atualizado_em=datetime('now') WHERE id=?",
                                        [*vazios.values(), r["id"]])
                            atualizados += 1
                    else:
                        cols = ["empresa", "usuario_id", "origem", *c]
                        con.execute(f"INSERT INTO contratos ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                                    [empresa, usuario_id, "comprasgov", *c.values()])
                        novos += 1
            if not lista or (paginas and pagina >= paginas) or len(lista) < 500:
                break
            pagina += 1
        # planilha (itens) dos contratos do período que ainda não têm itens
        try:
            pagina = 1
            while True:
                dados = buscar(f"{COMPRAS}/modulocontratos/2_consultarContratosItem?{urllib.parse.urlencode({**janela, 'pagina': pagina})}")
                lista, paginas = _itens(dados)
                itens_n += _gravar_itens(banco, empresa, lista)
                if not lista or (paginas and pagina >= paginas) or len(lista) < 500:
                    break
                pagina += 1
        except Exception as e:
            log.info("Itens de contrato não importados (%s): %s", ini.year, e)
    return {"novos": novos, "atualizados": atualizados, "itens": itens_n}


def _gravar_itens(banco: Banco, empresa: str, lista: list) -> int:
    n = 0
    ja_tem = {}
    with banco.escrita() as con:
        for i in lista:
            if i.get("contratoItemExcluido") in (True, "true", 1) or i.get("contratoExcluido") in (True, "true", 1):
                continue
            r = con.execute("SELECT id FROM contratos WHERE empresa=? AND chave_externa=?", (empresa, _chave_comprasgov(i))).fetchone()
            if not r:
                continue
            cid = r["id"]
            if cid not in ja_tem:
                ja_tem[cid] = bool(con.execute("SELECT 1 FROM contrato_itens WHERE contrato_id=? LIMIT 1", (cid,)).fetchone())
            if ja_tem[cid] is True:
                continue
            con.execute("INSERT INTO contrato_itens (contrato_id, numero, descricao, quantidade, valor_unitario) VALUES (?, ?, ?, ?, ?)",
                        (cid, str(i.get("numeroItem") or "") or None,
                         " ".join(str(i.get("descricaoIitem") or i.get("descricaoItem") or "Item").split())[:500],
                         numero_br(i.get("quantidadeItem")) or 0, numero_br(i.get("valorUnitarioItem")) or 0))
            ja_tem.setdefault(cid, "novo")
            n += 1
    return n


# ---------------------------------------------------------------- avisos diários

MARCOS = [120, 90, 60, 30, 15, 7, 3, 1, 0]


def _usuarios_da_empresa(con, empresa: str) -> list[int]:
    if empresa.startswith("u"):
        return [int(empresa[1:])]
    return [r[0] for r in con.execute("SELECT id FROM usuarios WHERE cnpj=? AND ativo=1 AND (admin=1 OR modulos IS NULL "
                                      "OR modulos LIKE '%\"contratos\"%')", (empresa,))]


def processar_avisos(banco: Banco, hoje: date | None = None) -> int:
    """Vigência perto do fim, prazos de resposta a notificações e notas fiscais vencidas."""
    hoje = hoje or date.today()
    enviados = 0
    with banco.conexao() as con:
        cs = [dict(r) for r in con.execute("SELECT * FROM contratos WHERE status NOT IN ('encerrado','rescindido')")]
        filhos = _filhos(con, [c["id"] for c in cs])
        feitos = {(r[0], r[1]) for r in con.execute("SELECT contrato_id, marco FROM contrato_avisos")}
    for c in cs:
        f = filhos[c["id"]]
        r = resumo(c, f["itens"], f["aditivos"], f["financeiro"], f["registros"], hoje)
        nome = f"Contrato {c.get('numero') or c['id']}" + (f" · {c['orgao']}" if c.get("orgao") else "")
        mensagens = []
        d = r["dias_restantes"]
        if d is not None and 0 <= d <= (c.get("avisar_dias") or 90):
            chave = f"vig{r['vigencia_atual']}-{min((m for m in MARCOS if m >= d), default=0)}"
            if (c["id"], chave) not in feitos:
                quando = "vence hoje" if d == 0 else f"vence em {d} dia{'s' if d > 1 else ''} ({_br(r['vigencia_atual'])})"
                mensagens.append((chave, f"{nome}: {quando}", f"Objeto: {c['objeto'][:200]}\nVeja se cabe aditivo de prazo ou prepare o encerramento."))
        if r.get("proximo_reajuste") and (c.get("data_base") or c.get("indice_reajuste")):
            dr = (date.fromisoformat(r["proximo_reajuste"]) - hoje).days
            for m in (60, 30, 0):
                if dr <= m:
                    chave = f"reaj{r['proximo_reajuste']}-{m}"
                    if (c["id"], chave) not in feitos and dr >= 0:
                        mensagens.append((chave, f"{nome}: reajuste {'hoje' if dr == 0 else f'em {dr} dias'} ({_br(r['proximo_reajuste'])})",
                                          f"Índice: {c.get('indice_reajuste') or 'ver contrato'}. Prepare o pedido de reajuste ao órgão."))
                    break
        for reg in f["registros"]:
            if reg["tipo"] != "notificacao" or (reg.get("situacao") or "pendente") != "pendente" or not reg.get("prazo_resposta"):
                continue
            dn = (date.fromisoformat(reg["prazo_resposta"]) - hoje).days
            if dn in (3, 1, 0):
                chave = f"not{reg['id']}-{dn}"
                if (c["id"], chave) not in feitos:
                    mensagens.append((chave, f"{nome}: responder notificação " + ("hoje" if dn == 0 else f"em {dn} dia{'s' if dn > 1 else ''}"),
                                      f"{reg['titulo']}\nPrazo de resposta: {_br(reg['prazo_resposta'])}"))
        for fin in f["financeiro"]:
            if fin["tipo"] == "nota_fiscal" and fin.get("situacao") != "paga" and fin.get("vencimento") and fin["vencimento"] < hoje.isoformat():
                chave = f"nf{fin['id']}-{fin['vencimento']}"
                if (c["id"], chave) not in feitos:
                    mensagens.append((chave, f"{nome}: nota fiscal {fin.get('numero') or ''} vencida e não paga".replace("  ", " "),
                                      f"Valor R$ {fin['valor']:,.2f} · venceu em {_br(fin['vencimento'])}".replace(",", "X").replace(".", ",").replace("X", ".")))
        if not mensagens:
            continue
        with banco.conexao() as con:
            uids = _usuarios_da_empresa(con, c["empresa"])
        for chave, titulo, texto in mensagens:
            with banco.escrita() as con:
                con.execute("INSERT OR IGNORE INTO contrato_avisos (contrato_id, marco) VALUES (?, ?)", (c["id"], chave))
            for uid in uids:
                avisos.avisar(banco, uid, titulo, texto)
            enviados += 1
    return enviados


def _br(v: str | None) -> str:
    return f"{v[8:10]}/{v[5:7]}/{v[:4]}" if v and len(v) >= 10 else "—"


def financeiro_geral(banco: Banco, empresa: str, hoje: date, ano: int | None = None) -> dict:
    """Visão do dinheiro de todos os contratos: por mês, por órgão e o que está atrasado."""
    ano = ano or hoje.year
    with banco.conexao() as con:
        cs = {r["id"]: dict(r) for r in con.execute("SELECT id, numero, orgao, objeto, status FROM contratos WHERE empresa=?", (empresa,))}
        if not cs:
            return {"ano": ano, "meses": [], "orgaos": [], "atrasadas": [], "totais": {}}
        ph = ",".join("?" * len(cs))
        fins = [dict(r) for r in con.execute(f"SELECT * FROM contrato_financeiro WHERE contrato_id IN ({ph})", list(cs))]
    meses = [{"mes": m, "faturado": 0.0, "recebido": 0.0} for m in range(1, 13)]
    orgaos: dict = {}
    atrasadas = []
    hoje_s = hoje.isoformat()
    for f in fins:
        c = cs[f["contrato_id"]]
        d = f.get("data") or ""
        if d[:4] == str(ano) and f["tipo"] in ("nota_fiscal", "pagamento"):
            meses[int(d[5:7]) - 1]["faturado" if f["tipo"] == "nota_fiscal" else "recebido"] += f["valor"] or 0
        o = orgaos.setdefault(c.get("orgao") or "Órgão não informado", {"orgao": c.get("orgao") or "Órgão não informado", "faturado": 0.0, "recebido": 0.0})
        if f["tipo"] == "nota_fiscal":
            o["faturado"] += f["valor"] or 0
            if f.get("situacao") != "paga" and f.get("vencimento") and f["vencimento"] < hoje_s:
                atrasadas.append({"contrato_id": c["id"], "contrato": c.get("numero") or str(c["id"]), "orgao": c.get("orgao"),
                                  "numero": f.get("numero"), "valor": f["valor"], "vencimento": f["vencimento"],
                                  "dias": (hoje - date.fromisoformat(f["vencimento"])).days})
        elif f["tipo"] == "pagamento":
            o["recebido"] += f["valor"] or 0
    lista_org = []
    for o in orgaos.values():
        o["a_receber"] = round(o["faturado"] - o["recebido"], 2)
        lista_org.append(o)
    lista_org.sort(key=lambda x: -x["a_receber"])
    atrasadas.sort(key=lambda x: -x["dias"])
    tot_fat = sum(m["faturado"] for m in meses)
    tot_rec = sum(m["recebido"] for m in meses)
    return {"ano": ano, "meses": [{**m, "faturado": round(m["faturado"], 2), "recebido": round(m["recebido"], 2)} for m in meses],
            "orgaos": lista_org[:15], "atrasadas": atrasadas[:30],
            "totais": {"faturado_ano": round(tot_fat, 2), "recebido_ano": round(tot_rec, 2),
                       "a_receber": round(sum(o["a_receber"] for o in lista_org), 2),
                       "atrasado": round(sum(a["valor"] for a in atrasadas), 2)}}
