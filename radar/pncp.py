"""Coletor do PNCP (Portal Nacional de Contratações Públicas).

A API pública de consulta do PNCP não tem busca por texto nem por valor,
então o Radar baixa as licitações abertas para um banco próprio e faz a
busca localmente, com todos os filtros.
"""
import http.client
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from . import memoria, config, ritmo
from . import segmentos
from .db import Banco
from .estatais import eh_estatal

log = logging.getLogger("radar.pncp")

ESFERAS = {"F": "federal", "E": "estadual", "M": "municipal", "D": "distrital"}

MODALIDADES = {
    1: "Leilão - Eletrônico", 2: "Diálogo Competitivo", 3: "Concurso",
    4: "Concorrência - Eletrônica", 5: "Concorrência - Presencial",
    6: "Pregão - Eletrônico", 7: "Pregão - Presencial",
    8: "Dispensa de Licitação", 9: "Inexigibilidade", 10: "Manifestação de Interesse",
    11: "Pré-qualificação", 12: "Credenciamento", 13: "Leilão - Presencial",
}

# Órgãos financiadores detectados no texto da licitação
FINANCIADORES = {
    "BID": [r"\bBID\b", r"banco interamericano"],
    "BIRD": [r"\bBIRD\b", r"banco mundial", r"world bank", r"banco internacional para reconstrucao"],
    "CAF": [r"\bCAF\b", r"corporacao andina", r"banco de desenvolvimento da america latina"],
    "BNDES": [r"\bBNDES\b", r"banco nacional de desenvolvimento economico"],
    "NDB": [r"\bNDB\b", r"novo banco de desenvolvimento", r"banco do brics"],
    "FONPLATA": [r"\bFONPLATA\b"],
    "AFD": [r"\bAFD\b", r"agence francaise", r"agencia francesa de desenvolvimento"],
    "KfW": [r"(?<![a-z])kfw(?![a-z])"],
}
INTERNACIONAIS = {"BID", "BIRD", "CAF", "NDB", "FONPLATA", "AFD", "KfW"}
# Lei 14.133, art. 1º, § 3º: contratações com recursos de organismo internacional
_RE_ART1_P3 = re.compile(r"art\.?\s*1\D{0,6}\s*§\s*3", re.I)
_RE_EMPRESTIMO = re.compile(r"emprestimo|financiamento|contrato de credito|acordo de credito", re.I)


def sem_acento(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t or "") if unicodedata.category(c) != "Mn")


def detectar_financiamento(*textos: str) -> tuple[str | None, str | None]:
    texto = sem_acento(" ".join(t for t in textos if t))
    achados = []
    for sigla, padroes in FINANCIADORES.items():
        for p in padroes:
            # siglas maiúsculas exigem caixa alta, nomes por extenso não
            flags = 0 if p.startswith(r"\b") and p[2:-2].isupper() else re.I
            if re.search(p, texto, flags):
                achados.append(sigla)
                break
    if not achados:
        if _RE_ART1_P3.search(texto):
            return "organismo internacional", "internacional"
        return None, None
    tipo = "internacional" if any(a in INTERNACIONAIS for a in achados) else "nacional"
    return ",".join(achados), tipo


def _data(v: str | None) -> str | None:
    if not v:
        return None
    return v.replace("T", " ")[:19]


def converter(item: dict) -> dict:
    """Converte um registro da API do PNCP para o formato do Radar."""
    orgao = item.get("orgaoEntidade") or {}
    unidade = item.get("unidadeOrgao") or {}
    amparo = item.get("amparoLegal") or {}
    amparo_txt = " ".join(str(amparo.get(k) or "") for k in ("nome", "descricao")).strip()
    cnpj = orgao.get("cnpj")
    ano, seq = item.get("anoCompra"), item.get("sequencialCompra")
    fin, fin_tipo = detectar_financiamento(
        item.get("objetoCompra"), item.get("informacaoComplementar"), amparo_txt
    )
    mod_id = item.get("modalidadeId")
    return {
        "id": item["numeroControlePNCP"],
        "objeto": (item.get("objetoCompra") or "").strip(),
        "informacao": item.get("informacaoComplementar"),
        "valor_estimado": item.get("valorTotalEstimado"),
        "modalidade_id": mod_id,
        "modalidade": item.get("modalidadeNome") or MODALIDADES.get(mod_id),
        "srp": 1 if item.get("srp") else 0,
        "esfera": ESFERAS.get(orgao.get("esferaId")),
        "orgao_cnpj": cnpj,
        "orgao_nome": orgao.get("razaoSocial"),
        "unidade_nome": unidade.get("nomeUnidade"),
        "uf": unidade.get("ufSigla"),
        "municipio": unidade.get("municipioNome"),
        "municipio_ibge": str(unidade.get("codigoIbge") or "") or None,
        "ano": ano,
        "sequencial": seq,
        "data_publicacao": _data(item.get("dataPublicacaoPncp")),
        "data_abertura": _data(item.get("dataAberturaProposta")),
        "data_sessao": _data(item.get("dataEncerramentoProposta")),
        "situacao": item.get("situacaoCompraNome"),
        "amparo_legal": amparo_txt or None,
        "financiamento": fin,
        "financiamento_tipo": fin_tipo,
        "link_origem": item.get("linkSistemaOrigem"),
        "link_pncp": f"https://pncp.gov.br/app/editais/{cnpj}/{ano}/{seq}" if cnpj and ano and seq else None,
        "fonte": "pncp",
        "estatal": 1 if eh_estatal(orgao.get("razaoSocial")) else 0,
        **origens_do_texto(item.get("objetoCompra"), item.get("informacaoComplementar"), amparo_txt),
        "segmento": None,  # preenchido em salvar() pelas palavras do objeto
        "pncp_atualizado": _data(item.get("dataAtualizacaoGlobal") or item.get("dataAtualizacao")),
    }


def origens_do_texto(*textos) -> dict:
    from .recursos import _juntar, classificar_texto
    o, d = classificar_texto(*textos)
    return {"origens": _juntar(o), "origem_detalhe": ", ".join(d) or None,
            "origem_fonte": "texto" if (o or d) else None}


_CAMPOS = list(converter({"numeroControlePNCP": "x"}).keys())
_SQL_UPSERT = (
    f"INSERT INTO licitacoes ({', '.join(_CAMPOS)}, atualizado_em, inserido_em) "
    f"VALUES ({', '.join(':' + c for c in _CAMPOS)}, datetime('now'), datetime('now')) "
    "ON CONFLICT(id) DO UPDATE SET "
    + ", ".join(
        # a origem confirmada pelo PNCP ou pela IA não é apagada pela leitura do texto
        f"{c}=CASE WHEN licitacoes.origem_fonte IN ('pncp','ia') THEN licitacoes.{c} ELSE excluded.{c} END"
        if c in ("origens", "origem_detalhe", "origem_fonte") else f"{c}=excluded.{c}"
        for c in _CAMPOS if c != "id")
    + ", atualizado_em=datetime('now') "
    # igual ao que já está guardado: não regrava (a coleta relê milhares de avisos sem mudança)
    + "WHERE " + " OR ".join(f"licitacoes.{c} IS NOT excluded.{c}" for c in _CAMPOS
                             if c not in ("id", "origens", "origem_detalhe", "origem_fonte"))
    + " OR (licitacoes.origem_fonte IS NULL OR licitacoes.origem_fonte NOT IN ('pncp','ia')) AND ("
    + " OR ".join(f"licitacoes.{c} IS NOT excluded.{c}" for c in ("origens", "origem_detalhe", "origem_fonte")) + ")"
)


def salvar(banco: Banco, registros: list[dict]) -> tuple[int, int]:
    """Grava licitações de qualquer fonte (campos ausentes ficam vazios)."""
    novas = atualizadas = gravou = 0
    agora = _agora_br().strftime("%Y-%m-%d %H:%M:%S")
    mudancas = []
    with banco.escrita() as con:
        for r in registros:
            r = {c: r.get(c) for c in _CAMPOS}
            r["fonte"] = r["fonte"] or "pncp"
            r["estatal"] = 1 if r["estatal"] else 0
            r["srp"] = 1 if r["srp"] else 0
            if not r["objeto"]:
                continue
            if not r.get("segmento"):
                r["segmento"] = segmentos.classificar(r["objeto"])
            existe = con.execute("SELECT data_sessao, pncp_atualizado FROM licitacoes WHERE id=?", (r["id"],)).fetchone()
            if existe and r.get("pncp_atualizado") and existe[1] and r["pncp_atualizado"] > existe[1] \
                    and (r.get("data_sessao") or "9") >= agora:   # depois da abertura, quem avisa é o acompanhamento
                mudancas.append((r["id"], r["objeto"], existe[0], r.get("data_sessao")))
            gravou += con.execute(_SQL_UPSERT, r).rowcount > 0
            if existe:
                atualizadas += 1
            else:
                novas += 1
    if gravou:
        memoria.mudou()
    if mudancas:
        avisar_alteracoes(banco, mudancas)
    return novas, atualizadas


def avisar_alteracoes(banco: Banco, mudancas: list):
    """Quem tem a licitação no funil fica sabendo quando o órgão altera algo no PNCP."""
    from . import auth, avisos
    with banco.conexao() as con:
        donos = {}
        for lid, *_ in mudancas:
            donos[lid] = [uid for x in con.execute("SELECT usuario_id FROM salvos WHERE licitacao_id=?", (lid,)).fetchall()
                          for uid in auth.equipe_do_ambiente(con, x[0], "licitacoes")]
    for lid, objeto, sessao_antes, sessao_agora in mudancas:
        if not donos.get(lid):
            continue
        if sessao_antes and sessao_agora and sessao_antes[:16] != sessao_agora[:16]:
            br = lambda v: f"{v[8:10]}/{v[5:7]}/{v[:4]} {v[11:16]}"
            texto = f"A abertura mudou de {br(sessao_antes)} para {br(sessao_agora)}. Confira o edital e os prazos."
            titulo = "Data de abertura alterada"
        else:
            texto = "O órgão atualizou essa licitação no PNCP (edital, anexos ou dados). Vale conferir se houve retificação."
            titulo = "Licitação alterada no PNCP"
        for uid in donos[lid]:
            try:
                avisos.notificar(banco, uid, f"{titulo}: {objeto[:80]}", texto)
            except Exception:
                log.exception("Aviso de alteração falhou")


def _agora_br() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)


def _get_json(url: str, tentativas: int = 4):
    espera = 3
    r_ = ritmo.da(url)
    for n in range(tentativas):
        if r_:
            time.sleep(r_.reservar())
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Spy/1.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                if r_:
                    r_.deu_certo()
                if r.status == 204:
                    return None
                corpo = r.read()
                return json.loads(corpo) if corpo else None
        except urllib.error.HTTPError as e:
            if e.code == 204:
                return None
            if e.code < 500 and e.code != 429:
                raise
            erro = e
            if r_ and e.code == 429:      # as tarefas de fundo param juntas e voltam mais devagar
                cab = (e.headers.get("Retry-After") or "") if e.headers else ""
                r_.recusado(float(cab) if cab.isdigit() else None)
                continue
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            erro = e
        log.warning("PNCP falhou (%s), tentando de novo em %ss", erro, espera)
        time.sleep(espera)
        espera = min(espera * 2, 40)
    raise RuntimeError(f"{_nome_fonte(url)} indisponível: {url}")


def _nome_fonte(url: str) -> str:
    """Nome da fonte para as mensagens de erro (antes todas diziam "PNCP", mesmo quando era outra)."""
    host = urllib.parse.urlparse(url).netloc.lower()
    for chave, nome in (("pncp.gov.br", "PNCP"), ("compras.gov.br", "Compras.gov.br"),
                        ("queridodiario", "Querido Diário"), ("petrobras", "Petrobras"), ("petronect", "Petronect")):
        if chave in host:
            return nome
    return host or "Fonte"


class SemDados(Exception):
    """O PNCP respondeu "não encontrado" nos dois endereços: ainda não há nada publicado para essa compra."""


# o PNCP está mudando os endereços de /api/pncp para /api/consulta aos poucos: tenta os dois e lembra o que funcionou
_BASE_PREFERIDA: dict = {}


def _aceita_tentativas(f) -> bool:
    import inspect
    try:
        ps = inspect.signature(f).parameters
    except (TypeError, ValueError):
        return False
    return "tentativas" in ps or any(p.kind == p.VAR_KEYWORD for p in ps.values())


def get_compra(cnpj, ano, seq, sufixo: str = "", tentativas: int = 2, buscar=None):
    """Dados de uma compra no PNCP (sufixo: "/itens", "/arquivos", "/fonte-orcamentaria"...), no endereço que responder."""
    buscar = buscar or _get_json
    tipo = sufixo.split("?")[0].strip("/").split("/")[0] or "detalhe"
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        pass
    bases = [config.PNCP_API, config.PNCP_CONSULTA]
    pref = _BASE_PREFERIDA.get(tipo)
    if pref in bases:
        bases.remove(pref)
        bases.insert(0, pref)
    ultimo = None
    for base in bases:
        try:
            url = f"{base}/v1/orgaos/{cnpj}/compras/{ano}/{seq}{sufixo}"
            r = buscar(url, tentativas=tentativas) if _aceita_tentativas(buscar) else buscar(url)
        except urllib.error.HTTPError as e:
            if e.code in (301, 404, 410):
                ultimo = e
                continue
            raise
        _BASE_PREFERIDA[tipo] = base
        return r
    raise SemDados(f"nada publicado no PNCP ({tipo}): {ultimo}")


def _pagina_proposta(data_final: str, pagina: int, modalidade: int | None):
    q = {"dataFinal": data_final, "pagina": pagina, "tamanhoPagina": 50}
    if modalidade:
        q["codigoModalidadeContratacao"] = modalidade
    return _get_json(f"{config.PNCP_CONSULTA}/v1/contratacoes/proposta?{urllib.parse.urlencode(q)}", tentativas=5)


def coletar(banco: Banco, dias_a_frente: int | None = None, max_paginas: int | None = None) -> dict:
    """Baixa todas as licitações com propostas abertas no PNCP.

    Percorre modalidade por modalidade (listas menores e mais estáveis) e,
    se uma página falhar, pula para a próxima em vez de abandonar a coleta.
    """
    dias = dias_a_frente or config.COLETA_DIAS_A_FRENTE
    data_final = (date.today() + timedelta(days=dias)).strftime("%Y%m%d")
    with banco.escrita() as con:
        coleta_id = con.execute("INSERT INTO coletas (fonte) VALUES ('pncp')").lastrowid
    total_novas = total_atual = paginas_lidas = 0
    falhas: list[str] = []

    def progresso():
        with banco.escrita() as con:
            con.execute("UPDATE coletas SET novas=?, atualizadas=? WHERE id=?", (total_novas, total_atual, coleta_id))

    inicio = _agora_br()

    def percorrer(mod):
        nonlocal total_novas, total_atual, paginas_lidas
        pagina, total_pag, seguidas = 1, None, 0
        while True:
            try:
                dados = _pagina_proposta(data_final, pagina, mod)
                seguidas = 0
            except Exception as e:
                seguidas += 1
                falhas.append(f"mod {mod} pág {pagina}: {type(e).__name__}")
                log.warning("PNCP modalidade %s página %s falhou: %s", mod, pagina, e)
                if seguidas >= 3 or total_pag is None:
                    break  # desiste desta modalidade; a próxima coleta tenta de novo
                pagina += 1
                continue
            itens = (dados or {}).get("data") or []
            if not itens:
                break
            regs = _converter_lista(itens)
            n, a = salvar(banco, regs)
            total_novas += n
            total_atual += a
            paginas_lidas += 1
            total_pag = (dados or {}).get("totalPaginas") or pagina
            log.info("PNCP %s – página %s/%s: %s novas, %s atualizadas", MODALIDADES.get(mod, "todas"), pagina, total_pag, n, a)
            if paginas_lidas % 10 == 0:
                progresso()
            if pagina >= total_pag or (max_paginas and pagina >= max_paginas):
                break
            pagina += 1

    for mod in sorted(MODALIDADES):
        antes = len(falhas)
        percorrer(mod)
        if len(falhas) == antes:
            _marcar(banco, f"pncp:ate:{mod}", inicio)
    if paginas_lidas == 0:  # se o filtro por modalidade não funcionar, busca tudo de uma vez
        percorrer(None)
    if paginas_lidas and len(falhas) < 5 and not max_paginas:
        _marcar(banco, "pncp:completa", inicio)
    erro = None
    if falhas:
        erro = f"{len(falhas)} página(s) falharam e serão tentadas de novo: " + "; ".join(falhas[:8])
    with banco.escrita() as con:
        con.execute(
            "UPDATE coletas SET fim=datetime('now'), novas=?, atualizadas=?, erro=? WHERE id=?",
            (total_novas, total_atual, erro, coleta_id),
        )
    return {"novas": total_novas, "atualizadas": total_atual, "paginas": paginas_lidas, "erro": erro}


def _converter_lista(itens: list) -> list[dict]:
    regs = []
    for i in itens:
        try:
            if i.get("numeroControlePNCP"):
                regs.append(converter(i))
        except Exception as e:  # um registro estranho não derruba a página
            log.warning("Registro ignorado (%s): %s", i.get("numeroControlePNCP"), e)
    return regs


def _marcar(banco: Banco, chave: str, quando: datetime):
    with banco.escrita() as con:
        con.execute("INSERT INTO controle (chave, valor) VALUES (?, ?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                    (chave, quando.strftime("%Y-%m-%d %H:%M:%S")))


def _marca(banco: Banco, chave: str) -> datetime | None:
    with banco.conexao() as con:
        r = con.execute("SELECT valor FROM controle WHERE chave=?", (chave,)).fetchone()
    try:
        return datetime.strptime(r[0], "%Y-%m-%d %H:%M:%S") if r else None
    except (TypeError, ValueError):
        return None


def precisa_completa(banco: Banco, agora: datetime | None = None) -> bool:
    """A leitura de tudo é uma conferência diária, de madrugada; no resto do dia bastam as mudanças."""
    agora = agora or _agora_br()
    ult = _marca(banco, "pncp:completa")
    if not ult:
        return True
    horas = (agora - ult).total_seconds() / 3600
    return horas > 30 or (horas > 18 and 1 <= agora.hour <= 5)


def _pagina_mudancas(de: str, ate: str, pagina: int, modalidade: int):
    q = {"dataInicial": de, "dataFinal": ate, "codigoModalidadeContratacao": modalidade, "pagina": pagina, "tamanhoPagina": 50}
    return _get_json(f"{config.PNCP_CONSULTA}/v1/contratacoes/atualizacao?{urllib.parse.urlencode(q)}", tentativas=5)


def coletar_mudancas(banco: Banco) -> dict:
    """Lê só o que entrou ou mudou no PNCP desde a última vez.

    A lista vem da mudança mais antiga para a mais nova: lê do fim para o começo e para quando chega no que já conhece.
    Se um dia vier fora de ordem, lê todas as páginas do período.
    """
    inicio = _agora_br()
    with banco.escrita() as con:
        coleta_id = con.execute("INSERT INTO coletas (fonte) VALUES ('pncp')").lastrowid
    tot = {"novas": 0, "atualizadas": 0, "paginas": 0}
    falhas: list[str] = []

    def guardar(itens: list):
        agora = _agora_br().strftime("%Y-%m-%d %H:%M:%S")
        regs = _converter_lista(itens)
        with banco.conexao() as con:
            # as encerradas só interessam se já estavam no Spy
            regs = [r for r in regs if (r["data_sessao"] or "") >= agora
                    or con.execute("SELECT 1 FROM licitacoes WHERE id=?", (r["id"],)).fetchone()]
        n, a = salvar(banco, regs)
        tot["novas"] += n
        tot["atualizadas"] += a

    for mod in sorted(MODALIDADES):
        desde = (_marca(banco, f"pncp:ate:{mod}") or inicio - timedelta(days=2)) - timedelta(minutes=20)
        corte = desde.strftime("%Y-%m-%d %H:%M:%S")
        de, ate = desde.strftime("%Y%m%d"), inicio.strftime("%Y%m%d")
        antes = len(falhas)

        def ler(pag):
            dados = _pagina_mudancas(de, ate, pag, mod) or {}
            itens = dados.get("data") or []
            guardar(itens)
            tot["paginas"] += 1
            return [_data(i.get("dataAtualizacaoGlobal")) or "" for i in itens], dados.get("totalPaginas") or 1

        try:
            _, total = ler(1)
        except Exception as e:
            falhas.append(f"mod {mod}: {type(e).__name__}")
            log.warning("Mudanças do PNCP (%s) falharam: %s", MODALIDADES[mod], e)
            continue
        em_ordem, menor, seguidas = True, "9", 0
        for pag in range(total, 1, -1):
            try:
                horas, _ = ler(pag)
                seguidas = 0
            except Exception as e:
                falhas.append(f"mod {mod} pág {pag}: {type(e).__name__}")
                seguidas += 1
                if seguidas >= 3:
                    break
                continue
            if horas:
                em_ordem = em_ordem and "" not in horas and horas == sorted(horas) and horas[-1] <= menor
                menor = horas[0]
                if em_ordem and menor < corte:
                    break
        if len(falhas) == antes:
            _marcar(banco, f"pncp:ate:{mod}", inicio)
    erro = f"{len(falhas)} consulta(s) falharam e serão refeitas: " + "; ".join(falhas[:8]) if falhas else None
    with banco.escrita() as con:
        con.execute("UPDATE coletas SET fim=datetime('now'), novas=?, atualizadas=?, erro=? WHERE id=?",
                    (tot["novas"], tot["atualizadas"], erro, coleta_id))
    return {**tot, "erro": erro}


def atualizar(banco: Banco) -> dict:
    """Coleta automática: completa uma vez por dia, só as mudanças no resto do tempo. Sempre no ritmo do PNCP."""
    completa = precisa_completa(banco)
    with ritmo.com_calma():
        r = coletar(banco) if completa else coletar_mudancas(banco)
    return {"tipo": "completa" if completa else "mudanças", **r}


def arquivos_edital(lic: dict) -> list[dict]:
    """Lista os arquivos (edital, termo de referência, anexos) de uma licitação."""
    cnpj, ano, seq = lic.get("orgao_cnpj"), lic.get("ano"), lic.get("sequencial")
    if not (cnpj and ano and seq):
        return []
    try:
        dados = get_compra(cnpj, ano, seq, "/arquivos", tentativas=4) or []
    except SemDados:
        dados = []
    saida = []
    for a in dados:
        saida.append({
            "titulo": a.get("titulo"),
            "tipo": a.get("tipoDocumentoNome") or a.get("tipoDocumentoDescricao"),
            "url": a.get("url") or a.get("uri"),
            "data": a.get("dataPublicacaoPncp"),
        })
    return saida
