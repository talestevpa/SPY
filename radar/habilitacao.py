"""Documentação da empresa: tudo o que se pede na habilitação de uma licitação (Lei 14.133/2021, arts. 62 a 70).

Junta num só lugar as certidões (manuais e automáticas), os documentos sem validade (contrato social,
atestados), os CNPJs da empresa (matriz e filiais) com verificação automática na Receita e as declarações.
"""
import io
import json
import logging
import os
import re
import time
import unicodedata
import zipfile
from datetime import date, datetime, timedelta

from . import auth, avisos, cadastro
from .db import Banco

log = logging.getLogger("radar.habilitacao")

SEM_VALIDADE = "9999-12-31"   # documentos que não vencem (contrato social, atestados…)

GRUPOS = [
    ("juridica", "Habilitação jurídica", "Art. 66"),
    ("fiscal", "Regularidade fiscal, social e trabalhista", "Art. 68"),
    ("economica", "Qualificação econômico-financeira", "Art. 69"),
    ("tecnica", "Qualificação técnica", "Art. 67"),
    ("declaracoes", "Declarações", "Art. 63"),
]

RECEITA_CNPJ = "https://solucoes.receita.fazenda.gov.br/Servicos/cnpjreva/Cnpjreva_Solicitacao.asp"

# chave, grupo, nome, validade usual (dias; None = não vence), obrigatório na maioria dos editais, padrão do nome,
# onde conseguir, o que o Spy faz sozinho
ITENS = [
    ("contrato_social", "juridica", "Contrato social ou ato constitutivo (consolidado ou com as alterações)", None, True,
     r"contrato social|ato constitutivo|estatuto|requerimento de empres|ccmei|\bmei\b|consolida|alteracao contratual",
     "https://www.gov.br/empresas-e-negocios/pt-br/redesim", None),
    ("docs_socios", "juridica", "Documento de identidade dos sócios e do representante", None, True,
     r"\brg\b|\bcnh\b|identidade|documento d[oe]s? (socio|representante)", None, None),
    ("procuracao", "juridica", "Procuração do representante (quando não é sócio)", 365, False,
     r"procuracao", None, None),
    ("cartao_cnpj", "fiscal", "Comprovante de inscrição no CNPJ (cartão CNPJ)", 90, True,
     r"cartao (do )?cnpj|comprovante de inscricao|inscricao (no |e situacao )?cnpj", RECEITA_CNPJ, "cnpj"),
    ("inscricao_contribuinte", "fiscal", "Inscrição estadual ou municipal (cadastro de contribuinte)", None, True,
     r"inscricao (estadual|municipal)|cadastro de contribuinte|\bfic\b|sintegra|\bbic\b", None, None),
    ("federal", "fiscal", "CND Federal (Receita/PGFN)", 180, True,
     r"cnd federal|receita federal|pgfn|tributos federais|divida ativa da uniao",
     "https://solucoes.receita.fazenda.gov.br/Servicos/certidaointernet/PJ/Emitir", "certidao"),
    ("fgts", "fiscal", "Certificado de Regularidade do FGTS (CRF)", 30, True,
     r"fgts|\bcrf\b", "https://consulta-crf.caixa.gov.br/consultacrf/pages/consultaEmpregador.jsf", "certidao"),
    ("trabalhista", "fiscal", "CNDT – Débitos Trabalhistas", 180, True,
     r"cndt|trabalhist", "https://cndt-certidao.tst.jus.br/inicio.faces", "certidao"),
    ("estadual", "fiscal", "Certidão negativa de débitos estaduais", 90, True,
     r"estadua|sefaz|fazenda do estado|secretaria da fazenda", None, None),
    ("municipal", "fiscal", "Certidão negativa de débitos municipais", 90, True,
     r"municipa|prefeitura|tributos mobiliarios|\biss\b", None, None),
    ("balanco", "economica", "Balanço patrimonial e DRE dos 2 últimos exercícios", 365, True,
     r"balanco|\bdre\b|demonstracao (do resultado|contab)|demonstracoes contab|indices contab", None, None),
    ("falencia", "economica", "Certidão negativa de falência e recuperação judicial", 90, True,
     r"falencia|recuperacao judicial|concordata", None, None),
    ("atestados", "tecnica", "Atestados de capacidade técnica", None, True,
     r"atestado|capacidade tecnica|\bcat\b|acervo tecnico", None, None),
    ("registro_conselho", "tecnica", "Registro no conselho profissional (CREA, CAU, CRA, CRC…)", 365, False,
     r"\bcrea\b|\bcau\b|\bcra\b|\bcrc\b|conselho regional|registro profissional|certidao de registro", None, None),
    ("alvara", "tecnica", "Alvará de funcionamento", 365, False,
     r"alvara|licenca de funcionamento", None, None),
    ("licencas", "tecnica", "Licenças do ramo (sanitária, ambiental, ANVISA, bombeiros…)", 365, False,
     r"licenca (sanitaria|ambiental)|vigilancia sanitaria|anvisa|\bafe\b|bombeiro|\bavcb\b|ambiental", None, None),
    ("sicaf", "tecnica", "Cadastro no SICAF ou certificado de registro cadastral (CRC)", 365, False,
     r"sicaf|registro cadastral|\bcrc\b", "https://www.gov.br/compras/pt-br/sistemas/conheca-o-compras/sicaf-digital", None),
]
POR_CHAVE = {i[0]: i for i in ITENS}
NOMES_GRUPOS = {g[0]: g[1] for g in GRUPOS}


def _sem_acento(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", (t or "").lower()) if unicodedata.category(c) != "Mn")


def classificar(nome: str) -> str | None:
    """Descobre de que item da lista é um documento cadastrado só com o nome."""
    t = _sem_acento(nome)
    # certidões automáticas e as mais comuns primeiro (o padrão "estadual" pegaria "CND Estadual do FGTS")
    for chave in ("fgts", "trabalhista", "federal", "falencia", "cartao_cnpj", "balanco", "contrato_social", "atestados",
                  "inscricao_contribuinte", "procuracao", "alvara", "licencas", "sicaf", "registro_conselho"):
        if re.search(POR_CHAVE[chave][5], t):
            return chave
    for chave, *_resto in ITENS:
        if re.search(POR_CHAVE[chave][5], t):
            return chave
    return None


def catalogo() -> list[dict]:
    return [{"chave": i[0], "grupo": i[1], "nome": i[2], "validade_dias": i[3], "obrigatorio": i[4], "link": i[6],
             "auto": i[7]} for i in ITENS]


def validade_sugerida(chave: str, hoje: date | None = None) -> str:
    dias = (POR_CHAVE.get(chave) or (None,) * 4)[3]
    if dias is None:
        return SEM_VALIDADE
    return ((hoje or date.today()) + timedelta(days=dias)).isoformat()


# ---------------------------------------------------------------- CNPJs (matriz e filiais)

CAMPOS_VIGIADOS = {"razao_social": "razão social", "endereco": "endereço", "cidade": "cidade", "uf": "UF",
                   "situacao": "situação cadastral", "porte": "porte", "cep": "CEP"}


def _cnpj_principal(banco: Banco, uid: int) -> str | None:
    with banco.conexao() as con:
        e = con.execute("SELECT dados FROM empresa WHERE usuario_id=?", (uid,)).fetchone()
        u = con.execute("SELECT cnpj FROM usuarios WHERE id=?", (uid,)).fetchone()
    try:
        d = cadastro.digitos(json.loads(e["dados"] or "{}").get("cnpj")) if e else ""
    except ValueError:
        d = ""
    if len(d) != 14:
        d = cadastro.digitos(u["cnpj"]) if u and u["cnpj"] else ""
    return d if cadastro.cnpj_valido(d) else None


def garantir_principal(banco: Banco, uid: int) -> None:
    """O CNPJ da empresa (tela Empresa ou Minha conta) entra sozinho na lista, como matriz."""
    d = _cnpj_principal(banco, uid)
    if not d:
        return
    with banco.escrita() as con:
        con.execute("INSERT OR IGNORE INTO cnpjs (usuario_id, cnpj, apelido, principal) VALUES (?, ?, ?, 1)",
                    (uid, d, "Matriz" if d[8:12] == "0001" else "Principal"))
        con.execute("UPDATE cnpjs SET principal = (cnpj = ?) WHERE usuario_id=?", (d, uid))


def listar_cnpjs(banco: Banco, uid: int) -> list[dict]:
    garantir_principal(banco, uid)
    with banco.conexao() as con:
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM cnpjs WHERE usuario_id=? ORDER BY principal DESC, apelido, cnpj", (uid,))]
    for r in rows:
        r["dados"] = json.loads(r["dados"] or "{}")
        r["cnpj_fmt"] = cadastro.fmt_cnpj(r["cnpj"])
        r["ativa"] = (r.get("situacao") or "").upper() == "ATIVA"
        r["mudancas"] = json.loads(r["mudancas"] or "[]")
    return rows


def adicionar_cnpj(banco: Banco, uid: int, numero: str, apelido: str | None) -> int:
    d = cadastro.cnpj(numero)   # levanta Invalido
    apelido = (apelido or "").strip()[:60] or ("Matriz" if d[8:12] == "0001" else f"Filial {d[8:12]}")
    with banco.escrita() as con:
        r = con.execute("SELECT id FROM cnpjs WHERE usuario_id=? AND cnpj=?", (uid, d)).fetchone()
        if r:
            con.execute("UPDATE cnpjs SET apelido=? WHERE id=?", (apelido, r["id"]))
            return r["id"]
        return con.execute("INSERT INTO cnpjs (usuario_id, cnpj, apelido) VALUES (?, ?, ?)", (uid, d, apelido)).lastrowid


def verificar_cnpj(banco: Banco, cid: int, consultar=None, avisar: bool = True) -> dict:
    """Consulta a Receita (dados abertos) e avisa se a situação ou o cadastro mudaram."""
    consultar = consultar or cadastro.consultar_cnpj
    with banco.conexao() as con:
        r = con.execute("SELECT * FROM cnpjs WHERE id=?", (cid,)).fetchone()
    if not r:
        raise KeyError(cid)
    r = dict(r)
    try:
        novo = consultar(r["cnpj"])
    except Exception as e:
        with banco.escrita() as con:
            con.execute("UPDATE cnpjs SET erro=?, verificado_em=datetime('now') WHERE id=?", (str(e)[:200], cid))
        raise
    antigo = json.loads(r["dados"] or "{}")
    mudou = [rot for k, rot in CAMPOS_VIGIADOS.items()
             if antigo and _sem_acento(str(antigo.get(k) or "")) != _sem_acento(str(novo.get(k) or ""))]
    situacao = novo.get("situacao") or ""
    historico = json.loads(r["mudancas"] or "[]")
    if mudou:
        historico = ([{"data": date.today().isoformat(), "campos": mudou}] + historico)[:10]
    with banco.escrita() as con:
        con.execute("UPDATE cnpjs SET dados=?, situacao=?, verificado_em=datetime('now'), erro=NULL, mudancas=?, "
                    "alterado_em=CASE WHEN ? THEN datetime('now') ELSE alterado_em END WHERE id=?",
                    (json.dumps(novo, ensure_ascii=False), situacao, json.dumps(historico, ensure_ascii=False),
                     1 if mudou else 0, cid))
    nome = f"{r['apelido']} ({cadastro.fmt_cnpj(r['cnpj'])})"
    with banco.conexao() as con:
        equipe = auth.equipe_do_ambiente(con, r["usuario_id"], "certidoes")
    if avisar and situacao and situacao.upper() != "ATIVA" and (r.get("situacao") or "").upper() != situacao.upper():
        for uid in equipe:
            avisos.avisar(banco, uid, f"CNPJ {nome} está {situacao.lower()} na Receita",
                          "Com o CNPJ fora da situação ativa a empresa não consegue se habilitar. Confira com o contador.")
    elif avisar and mudou:
        for uid in equipe:
            avisos.avisar(banco, uid, f"Mudou o cadastro do CNPJ {nome}",
                          "A Receita mostra mudança em: " + ", ".join(mudou) + ". Atualize o cartão CNPJ e os dados da "
                          "empresa no Spy, e confira se o contrato social está de acordo.")
    return {"id": cid, "situacao": situacao, "mudou": mudou, "dados": novo}


def verificar_todos(banco: Banco, dias: int = 7, consultar=None, pausa: float = 1.5) -> dict:
    """Roda todo dia: confere na Receita os CNPJs que não são verificados há uma semana."""
    with banco.conexao() as con:
        uids = [r[0] for r in con.execute("SELECT id FROM usuarios WHERE ativo=1").fetchall()
                if auth.dono_do_ambiente(con, r[0]) == r[0]]   # uma lista por empresa, não por pessoa da equipe
    for uid in uids:
        try:
            garantir_principal(banco, uid)
        except Exception:
            log.exception("CNPJ principal do usuário %s", uid)
    with banco.conexao() as con:
        ids = [r[0] for r in con.execute(
            "SELECT c.id FROM cnpjs c JOIN usuarios u ON u.id=c.usuario_id WHERE u.ativo=1 AND "
            "(c.verificado_em IS NULL OR c.verificado_em < datetime('now', ?))", (f"-{dias} days",))]
    ok = falhas = 0
    for cid in ids:
        try:
            verificar_cnpj(banco, cid, consultar)
            ok += 1
        except Exception as e:
            falhas += 1
            log.info("CNPJ %s não verificado: %s", cid, e)
        if pausa:
            time.sleep(pausa)
    return {"verificados": ok, "falhas": falhas}


# ---------------------------------------------------------------- situação da habilitação

def _completar_chaves(banco: Banco, uid: int) -> None:
    """Documentos antigos (cadastrados só com o nome) ganham o item da lista correspondente."""
    with banco.conexao() as con:
        sem = [dict(r) for r in con.execute("SELECT id, nome, auto_tipo FROM documentos WHERE usuario_id=? AND chave IS NULL",
                                            (uid,))]
    if not sem:
        return
    with banco.escrita() as con:
        for d in sem:
            con.execute("UPDATE documentos SET chave=? WHERE id=?", (d["auto_tipo"] or classificar(d["nome"]) or "", d["id"]))


def _estado_doc(d: dict, hoje: date) -> tuple[str, int | None]:
    if d["validade"] >= SEM_VALIDADE:
        return ("pendencia" if d.get("situacao") == "pendente" else "ok"), None
    dias = (date.fromisoformat(d["validade"][:10]) - hoje).days
    if dias < 0:
        return "vencido", dias
    if d.get("situacao") == "pendente":
        return "pendencia", dias
    return ("vence" if dias <= (d.get("avisar_dias") or 15) else "ok"), dias


def situacao(banco: Banco, uid: int, empresa_faltando: list[str] | None = None, hoje: date | None = None) -> dict:
    hoje = hoje or date.today()
    _completar_chaves(banco, uid)
    with banco.conexao() as con:
        docs = [dict(r) for r in con.execute("SELECT * FROM documentos WHERE usuario_id=? ORDER BY validade DESC", (uid,))]
    principal = next((c for c in listar_cnpjs(banco, uid) if c["principal"]), None)
    por_chave: dict[str, list[dict]] = {}
    for d in docs:
        por_chave.setdefault(d.get("chave") or "", []).append(d)

    grupos = {g[0]: {"chave": g[0], "nome": g[1], "artigo": g[2], "itens": []} for g in GRUPOS}
    for chave, grupo, nome, dias, obrig, _p, link, auto in ITENS:
        lista = por_chave.get(chave, [])
        melhor = None
        for d in lista:   # o mais longe de vencer (já vem ordenado)
            st, faltam = _estado_doc(d, hoje)
            melhor = {"id": d["id"], "nome": d["nome"], "validade": d["validade"], "sem_validade": d["validade"] >= SEM_VALIDADE,
                      "dias": faltam, "arquivo": bool(d.get("arquivo")), "arquivo_nome": d.get("arquivo_nome"),
                      "automatica": bool(d.get("auto_tipo")), "estado": st}
            break
        estado = melhor["estado"] if melhor else ("falta" if obrig else "opcional")
        observacao = None
        if auto == "cnpj" and principal:
            if principal.get("verificado_em"):
                ativa = principal["ativa"]
                observacao = (f"Receita: {principal.get('situacao') or 'sem resposta'} · conferido em "
                              f"{principal['verificado_em'][8:10]}/{principal['verificado_em'][5:7]}")
                if not ativa and principal.get("situacao"):
                    estado = "pendencia"
                elif ativa and estado in ("falta", "vencido"):
                    estado = "ok_auto"   # situação ativa conferida, falta só guardar o comprovante
            else:
                observacao = "O Spy confere a situação na Receita toda semana"
        grupos[grupo]["itens"].append({"chave": chave, "nome": nome, "obrigatorio": obrig, "validade_dias": dias,
                                        "link": link, "auto": auto, "estado": estado, "documento": melhor,
                                        "outros": max(0, len(lista) - 1), "observacao": observacao})

    faltando = empresa_faltando or []
    grupos["declaracoes"]["itens"].append({
        "chave": "declaracoes", "nome": "Declarações de habilitação (geradas pelo Spy em Word)", "obrigatorio": True,
        "validade_dias": None, "link": None, "auto": "declaracoes", "documento": None, "outros": 0,
        "estado": "ok_auto" if not faltando else "falta",
        "observacao": "Prontas para gerar" if not faltando else "Complete os dados da empresa: " + ", ".join(faltando)})

    obrig = [i for g in grupos.values() for i in g["itens"] if i["obrigatorio"]]
    prontos = [i for i in obrig if i["estado"] in ("ok", "ok_auto", "vence")]
    atencao = [i for g in grupos.values() for i in g["itens"] if i["estado"] in ("vencido", "vence", "pendencia")
               or (i["obrigatorio"] and i["estado"] == "falta")]
    extras = [{"id": d["id"], "nome": d["nome"], "validade": d["validade"], "estado": _estado_doc(d, hoje)[0]}
              for d in por_chave.get("", [])]
    return {"grupos": [grupos[g[0]] for g in GRUPOS], "obrigatorios": len(obrig), "prontos": len(prontos),
            "percentual": round(100 * len(prontos) / len(obrig)) if obrig else 0,
            "pronto": all(i["estado"] in ("ok", "ok_auto", "vence") for i in obrig),
            "atencao": len(atencao), "outros_documentos": extras,
            "cnpj_principal": ({"cnpj": principal["cnpj_fmt"], "situacao": principal.get("situacao"),
                                "verificado_em": principal.get("verificado_em")} if principal else None)}


# ---------------------------------------------------------------- pasta de habilitação (ZIP)

def _nome_arquivo(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\- ]", "", t.replace("–", "-").replace("/", "-"))).strip()[:70]


def montar_pasta(banco: Banco, uid: int, declaracoes_docx: bytes | None, empresa: dict | None = None,
                 hoje: date | None = None, somente_validos: bool = True) -> tuple[bytes, dict]:
    """ZIP com uma pasta por grupo da lei, os arquivos válidos, as declarações e uma lista do que falta."""
    hoje = hoje or date.today()
    sit = situacao(banco, uid, None if declaracoes_docx else ["dados da empresa"], hoje)
    with banco.conexao() as con:
        docs = {r["id"]: dict(r) for r in con.execute(
            "SELECT * FROM documentos WHERE usuario_id=? AND arquivo IS NOT NULL", (uid,))}
    buf = io.BytesIO()
    incluidos, faltam, usados = 0, [], set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, g in enumerate(sit["grupos"], 1):
            pasta = f"{n} - {_nome_arquivo(g['nome'])}"
            for i in g["itens"]:
                if i["chave"] == "declaracoes":
                    if declaracoes_docx:
                        z.writestr(f"{pasta}/Declaracoes de habilitacao.docx", declaracoes_docx)
                        incluidos += 1
                    else:
                        faltam.append((g["nome"], i["nome"], i["observacao"]))
                    continue
                # todos os documentos daquele item com arquivo (ex.: vários atestados)
                deste = sorted((d for d in docs.values() if d.get("chave") == i["chave"]), key=lambda d: d["validade"], reverse=True)
                postos = 0
                for d in deste:
                    vencido = d["validade"] < hoje.isoformat()
                    if (somente_validos and vencido) or not os.path.exists(d["arquivo"]):
                        continue
                    if i["validade_dias"] and postos:   # certidão: só a mais nova
                        break
                    ext = os.path.splitext(d["arquivo"])[1]
                    val = "" if d["validade"] >= SEM_VALIDADE else f" (val {d['validade'][8:10]}-{d['validade'][5:7]}-{d['validade'][:4]})"
                    nome = f"{pasta}/{_nome_arquivo(d['nome']) or 'documento'}{val}{ext}"
                    while nome in usados:
                        nome = nome.replace(pasta + "/", pasta + "/_", 1)
                    usados.add(nome)
                    z.write(d["arquivo"], nome)
                    postos += 1
                incluidos += postos
                if not postos and (i["obrigatorio"] or i["documento"]):
                    motivo = ("vencido" if i["estado"] == "vencido" else "sem arquivo anexado" if i["documento"]
                              else "não cadastrado")
                    faltam.append((g["nome"], i["nome"], motivo))
        # documentos que não entram em nenhum item da lista
        for d in docs.values():
            if d.get("chave") or (somente_validos and d["validade"] < hoje.isoformat()) or not os.path.exists(d["arquivo"]):
                continue
            nome = f"6 - Outros documentos/{_nome_arquivo(d['nome']) or 'documento'}{os.path.splitext(d['arquivo'])[1]}"
            while nome in usados:
                nome = nome.replace("documentos/", "documentos/_", 1)
            usados.add(nome)
            z.write(d["arquivo"], nome)
            incluidos += 1
        emp = (empresa or {}).get("razao_social") or ""
        linhas = [f"PASTA DE HABILITAÇÃO{' - ' + emp if emp else ''}", f"Montada pelo Spy em {hoje.strftime('%d/%m/%Y')}",
                  f"Itens obrigatórios prontos: {sit['prontos']} de {sit['obrigatorios']}", ""]
        if faltam:
            linhas.append("O QUE AINDA FALTA OU PRECISA DE ATENÇÃO:")
            linhas += [f"- [{g}] {n}: {m}" for g, n, m in faltam]
        else:
            linhas.append("Todos os itens obrigatórios estão na pasta.")
        linhas += ["", "Confira sempre o edital: ele pode pedir documentos a mais (ou dispensar alguns)."]
        z.writestr("LEIA-ME.txt", "\r\n".join(linhas).encode("utf-8-sig"))
    return buf.getvalue(), {"incluidos": incluidos, "faltam": len(faltam)}
