"""Análise do edital com IA (Claude, da Anthropic).

Baixa o edital publicado no PNCP (PDF, Word ou ZIP), extrai o texto e pede um
resumo estruturado: objeto, prazos, habilitação, declarações exigidas e
pontos de atenção. O resultado fica guardado para não pagar duas vezes.
"""
import base64
import io
import json
import logging
import re
import urllib.error
import urllib.request
import zipfile

from . import config, pncp
from .declaracoes import ORDEM as DECLARACOES

log = logging.getLogger("radar.ia")

LIMITE_ARQUIVO = 30 * 1024 * 1024
LIMITE_TEXTO = 180_000  # caracteres enviados à IA (editais muito longos são cortados)


class SemChave(Exception):
    pass


class FalhaIA(Exception):
    pass


def configurada() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


# ---------------------------------------------------------------- edital → texto

def _baixar(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Spy/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        dados = r.read(LIMITE_ARQUIVO + 1)
    if len(dados) > LIMITE_ARQUIVO:
        raise FalhaIA("O arquivo do edital é grande demais para analisar (mais de 30 MB)")
    return dados


def _tipo(dados: bytes) -> str:
    if dados[:5] == b"%PDF-":
        return "pdf"
    if dados[:2] == b"PK":
        try:
            nomes = zipfile.ZipFile(io.BytesIO(dados)).namelist()
        except zipfile.BadZipFile:
            return "?"
        return "docx" if "word/document.xml" in nomes else "zip"
    return "?"


def texto_pdf(dados: bytes) -> str:
    from pypdf import PdfReader
    leitor = PdfReader(io.BytesIO(dados))
    partes, total = [], 0
    for pag in leitor.pages:
        try:
            t = pag.extract_text() or ""
        except Exception:
            t = ""
        partes.append(t)
        total += len(t)
        if total > LIMITE_TEXTO:
            break
    return "\n".join(partes)


def texto_docx(dados: bytes) -> str:
    import docx
    d = docx.Document(io.BytesIO(dados))
    linhas = [p.text for p in d.paragraphs]
    for tab in d.tables:
        for lin in tab.rows:
            linhas.append(" | ".join(c.text for c in lin.cells))
    return "\n".join(linhas)


def _peso_nome(nome: str) -> int:
    n = nome.lower()
    return (3 if "edital" in n else 0) + (1 if "termo" in n or "referencia" in n or "referência" in n else 0)


def texto_arquivo(dados: bytes, nome: str = "") -> tuple[str, bytes | None]:
    """Devolve (texto, pdf_original_se_houver)."""
    tipo = _tipo(dados)
    if tipo == "pdf":
        return texto_pdf(dados), dados
    if tipo == "docx":
        return texto_docx(dados), None
    if tipo == "zip":
        z = zipfile.ZipFile(io.BytesIO(dados))
        candidatos = [i for i in z.infolist() if not i.is_dir() and re.search(r"\.(pdf|docx)$", i.filename, re.I)
                      and i.file_size < LIMITE_ARQUIVO]
        candidatos.sort(key=lambda i: (_peso_nome(i.filename), i.file_size), reverse=True)
        textos, pdf = [], None
        for i in candidatos[:3]:
            t, p = texto_arquivo(z.read(i), i.filename)
            textos.append(f"===== {i.filename} =====\n{t}")
            pdf = pdf or p
            if sum(len(x) for x in textos) > LIMITE_TEXTO:
                break
        return "\n\n".join(textos), pdf
    raise FalhaIA("Formato do edital não reconhecido (esperado PDF, Word ou ZIP)")


def obter_texto(lic: dict) -> tuple[str, str, bytes | None]:
    """Busca o texto da licitação: edital do PNCP ou, se não houver, o próprio aviso."""
    base = (f"Objeto: {lic.get('objeto')}\nÓrgão: {lic.get('orgao_nome')}\nModalidade: {lic.get('modalidade')}\n"
            f"Local: {lic.get('municipio')}/{lic.get('uf')}\nValor estimado: {lic.get('valor_estimado')}\n"
            f"Abertura: {lic.get('data_sessao')}\nInformações: {lic.get('informacao') or ''}")
    if (lic.get("fonte") or "pncp") == "pncp":
        try:
            arquivos = [a for a in pncp.arquivos_edital(lic) if a.get("url")]
        except Exception as e:
            log.warning("Arquivos do PNCP indisponíveis: %s", e)
            arquivos = []
        arquivos.sort(key=lambda a: _peso_nome(f"{a.get('titulo', '')} {a.get('tipo', '')}"), reverse=True)
        for a in arquivos[:3]:
            try:
                texto, pdf = texto_arquivo(_baixar(a["url"]), a.get("titulo") or "")
            except Exception as e:
                log.warning("Não deu para ler %s: %s", a.get("url"), e)
                continue
            if len(texto.strip()) > 200 or pdf:
                return base + "\n\n" + texto[:LIMITE_TEXTO], f"Edital: {a.get('titulo') or a['url']}", pdf
    return base, "Dados do aviso (o edital não estava disponível para leitura)", None


# ---------------------------------------------------------------- IA

INSTRUCOES = """Você é um especialista em licitações públicas no Brasil (Lei 14.133/2021, Lei 13.303/2016, LC 123/2006).
Leia o material abaixo e responda SOMENTE com um JSON válido, sem texto antes ou depois, neste formato:
{
 "resumo": "3 a 6 frases em português simples: o que está sendo comprado, quem compra, quando e como é a disputa",
 "objeto": "objeto resumido",
 "orgao": "órgão licitante",
 "numero": "número da licitação/pregão, ex.: 90012/2026 (ou null)",
 "processo": "número do processo administrativo (ou null)",
 "modalidade": "ex.: Pregão Eletrônico",
 "criterio_julgamento": "ex.: menor preço por item",
 "data_abertura": "data e hora da sessão no formato AAAA-MM-DD HH:MM (ou null)",
 "plataforma": "onde acontece a disputa, ex.: Compras.gov.br, BLL, Licitanet (ou null)",
 "valor_estimado": "valor total estimado em reais, como texto (ou 'sigiloso' ou null)",
 "participacao_me_epp": "exclusiva ME/EPP, cota reservada, ampla ou não informado",
 "registro_de_precos": true ou false,
 "prazo_entrega_execucao": "prazo de entrega ou execução (ou null)",
 "vigencia": "vigência do contrato ou da ata (ou null)",
 "garantia": "garantia de proposta/contrato exigida (ou null)",
 "visita_tecnica": "obrigatória, facultativa ou não exigida, com detalhes",
 "amostra": "se exige amostra ou prova de conceito, com detalhes (ou null)",
 "habilitacao": {
   "juridica": ["..."], "fiscal_trabalhista": ["..."], "economico_financeira": ["..."], "tecnica": ["..."]
 },
 "declaracoes_exigidas": ["use somente estas chaves quando aplicável: %s"],
 "outras_declaracoes": ["declarações exigidas que não estão na lista acima"],
 "pontos_de_atencao": ["riscos, exigências incomuns, prazos curtos, penalidades relevantes"],
 "prazos_importantes": ["impugnação até ..., esclarecimentos até ..., envio de proposta até ..."],
 "consorcio": {"permitido": true se o edital permite empresas reunidas em consórcio, false se veda, null se não diz,
               "detalhe": "regra do edital sobre consórcio, em poucas palavras (limite de empresas, líder, acréscimo de habilitação) ou null"},
 "qualificacao_tecnica": {
   "atestados_empresa": [{"servico": "serviço/obra que o atestado da EMPRESA (capacidade técnico-operacional) precisa comprovar",
                          "quantidade_minima": "quantitativo mínimo exigido, com unidade (ex.: 2.000 m², 50%% do item, 12 meses) ou null",
                          "parcela_relevante": true ou false}],
   "acervo_profissional": [{"servico": "serviço que a CAT / acervo técnico do PROFISSIONAL (capacidade técnico-profissional) precisa comprovar",
                            "profissional": "profissional exigido (ex.: engenheiro civil, engenheiro eletricista, arquiteto) ou null",
                            "quantidade_minima": "quantitativo mínimo, se houver, ou null"}],
   "registro_conselho": "registro exigido da empresa e/ou do profissional (CREA, CAU, CRA, CRQ...) ou null",
   "vinculo_profissional": "como comprovar o vínculo do responsável técnico (CTPS, contrato, sócio, declaração de contratação futura) ou null",
   "outras_exigencias": ["outras exigências técnicas: equipe mínima, equipamentos, certificações, declaração de disponibilidade"]
 },
 "fonte_recursos": {
   "origens": ["use somente: proprio (recursos do próprio órgão/ente), federal (transferência da União: convênio, fundo a fundo, FNDE, SUS, emenda), estadual (transferência do Estado), emprestimo (operação de crédito: BID, BIRD, CAF, BNDES etc.)"],
   "financiador": "banco ou organismo financiador, se houver (ou null)",
   "programa": "programa, convênio ou fundo citado (ou null)",
   "detalhe": "trecho curto da dotação orçamentária/fonte de recursos do edital (ou null)"
 }
}
Em "qualificacao_tecnica", copie com fidelidade os serviços e quantitativos das parcelas de maior relevância exigidos nos atestados e nas CATs; não misture o atestado da empresa com o acervo do profissional.
Se uma informação não estiver no material, use null ou lista vazia. Não invente."""


def _chamar(conteudo: list[dict]) -> str:
    if not configurada():
        raise SemChave("A análise com IA ainda não foi configurada no servidor")
    corpo = {"model": config.ANTHROPIC_MODELO, "max_tokens": 6000,
             "messages": [{"role": "user", "content": conteudo}]}
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(corpo).encode(), method="POST",
        headers={"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detalhe = e.read().decode(errors="replace")[:300]
        log.warning("IA respondeu %s: %s", e.code, detalhe)
        raise FalhaIA({401: "A chave da IA está incorreta", 429: "Limite de uso da IA atingido; tente daqui a pouco",
                       529: "A IA está sobrecarregada; tente daqui a pouco"}.get(e.code, f"A IA respondeu com erro {e.code}"))
    except (urllib.error.URLError, TimeoutError) as e:
        raise FalhaIA(f"Não consegui falar com a IA: {e}")
    return "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")


def ler_json(texto: str) -> dict:
    t = texto.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    ini, fim = t.find("{"), t.rfind("}")
    if ini < 0 or fim < ini:
        raise FalhaIA("A IA não devolveu um resumo no formato esperado")
    try:
        d = json.loads(t[ini:fim + 1])
    except json.JSONDecodeError:
        raise FalhaIA("A IA não devolveu um resumo no formato esperado")
    d["declaracoes_exigidas"] = [c for c in (d.get("declaracoes_exigidas") or []) if c in DECLARACOES]
    return d


def analisar(lic: dict) -> tuple[dict, str]:
    texto, fonte, pdf = obter_texto(lic)
    instrucoes = INSTRUCOES % ", ".join(DECLARACOES)
    conteudo: list[dict] = []
    # PDF escaneado (sem texto): manda o próprio arquivo para a IA ler as páginas
    if pdf and len(texto.strip()) < 2000 and len(pdf) < 20 * 1024 * 1024:
        conteudo.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                         "data": base64.b64encode(pdf).decode()}})
    conteudo.append({"type": "text", "text": instrucoes + "\n\n===== MATERIAL =====\n" + texto})
    return ler_json(_chamar(conteudo)), fonte


INSTRUCOES_CONTRATO = """Você lê contratos administrativos brasileiros (Lei 14.133/2021 e 8.666/1993).
Extraia os dados do contrato abaixo e responda SOMENTE com um JSON válido, sem comentários, neste formato:
{
 "numero": "número do contrato, ex. 012/2026",
 "orgao": "órgão contratante",
 "orgao_cnpj": "CNPJ do contratante",
 "objeto": "objeto do contrato, resumido em até 300 caracteres",
 "processo": "número do processo administrativo",
 "modalidade": "modalidade da licitação que originou o contrato",
 "valor_inicial": 0.0,
 "data_assinatura": "AAAA-MM-DD",
 "vigencia_inicio": "AAAA-MM-DD",
 "vigencia_fim": "AAAA-MM-DD",
 "gestor_nome": "gestor do contrato pelo órgão",
 "gestor_email": "e-mail do gestor, se houver",
 "fiscal_nome": "fiscal do contrato",
 "data_base": "AAAA-MM-DD da data-base do reajuste (data do orçamento ou da proposta), se houver",
 "indice_reajuste": "índice de reajuste (IPCA, INPC, IGP-M, INCC...), se houver",
 "itens": [{"numero": "1", "descricao": "...", "unidade": "un", "quantidade": 0, "valor_unitario": 0.0}]
}
Use null quando a informação não estiver no texto. Valores numéricos sem "R$" e com ponto decimal.
Se a vigência estiver em meses/dias a partir de uma data, calcule a data final."""


def ler_contrato(dados: bytes, nome: str = "") -> dict:
    """Lê o PDF/Word de um contrato e devolve os campos para preencher o cadastro."""
    if len(dados) > LIMITE_ARQUIVO:
        raise FalhaIA("O arquivo é grande demais (máximo 30 MB)")
    texto, pdf = texto_arquivo(dados, nome)
    texto = (texto or "")[:LIMITE_TEXTO]
    conteudo: list[dict] = []
    if pdf and len(texto.strip()) < 1500 and len(pdf) < 20 * 1024 * 1024:
        conteudo.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                         "data": base64.b64encode(pdf).decode()}})
    elif len(texto.strip()) < 200:
        raise FalhaIA("Não consegui ler o texto desse arquivo")
    conteudo.append({"type": "text", "text": INSTRUCOES_CONTRATO + "\n\n===== CONTRATO =====\n" + texto})
    t = _chamar(conteudo).strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    ini, fim = t.find("{"), t.rfind("}")
    try:
        d = json.loads(t[ini:fim + 1])
    except (ValueError, json.JSONDecodeError):
        raise FalhaIA("A IA não devolveu os dados no formato esperado")
    itens = [i for i in (d.pop("itens", None) or []) if isinstance(i, dict) and i.get("descricao")]
    campos = {k: v for k, v in d.items() if v not in (None, "", "null")}
    return {"dados": campos, "itens": itens[:500]}
