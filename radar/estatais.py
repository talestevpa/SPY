"""Identifica empresas estatais (empresas públicas e sociedades de economia mista) pelo nome."""
import re
import unicodedata

_PADRAO = re.compile(
    r"\bS\s*[./]?\s*A\b\.?|\bS/A\b|\bEMPRESA\b|\bCOMPANHIA\b|\bCIA\b|\bBANCO\b|CAIXA ECONOMICA|"
    r"PETROBRAS|PETROLEO BRASILEIRO|TRANSPETRO|ELETRONUCLEAR|ELETROBRAS|CORREIOS|SERPRO|DATAPREV|"
    r"EBSERH|CONAB|CODEVASF|INFRAERO|EMBRAPA|HEMOBRAS|NUCLEP|INDUSTRIAS NUCLEARES|CASA DA MOEDA|"
    r"SABESP|COPASA|CEDAE|COMPESA|EMBASA|SANEPAR|CASAN|CAGECE|CAERN|CAGEPA|DESO\b|CEMIG|COPEL|CELESC|"
    r"\bMETRO\b|METROPOLITANO|TRENSURB|CPTM|\bDOCAS\b|PORTOS? DO|CODEBA|CODESP|SUAPE|"
    r"BNDES|FINEP|\bBASA\b|BANCO DO NORDESTE|BANCO DA AMAZONIA|BANRISUL|BANESTES|BRB\b"
)
# entidades que têm essas palavras no nome mas não são estatais
_EXCECOES = re.compile(r"SERVICO SOCIAL|SERVICO NACIONAL DE APRENDIZAGEM|\bSESI\b|\bSENAI\b|\bSESC\b|\bSENAC\b|\bSEBRAE\b|CONSELHO REGIONAL|CONSELHO FEDERAL")


def _norm(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t or "") if unicodedata.category(c) != "Mn").upper()


def eh_estatal(nome: str | None) -> bool:
    n = _norm(nome or "")
    if not n or _EXCECOES.search(n):
        return False
    return bool(_PADRAO.search(n))
