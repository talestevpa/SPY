"""CPF, CNPJ e e-mail: validação, formatação e dados públicos da empresa pelo CNPJ."""
import json
import logging
import re
import urllib.request

log = logging.getLogger("radar.cadastro")


class Invalido(ValueError):
    pass


def digitos(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def _dv(numeros: str, pesos: list[int]) -> int:
    s = sum(int(n) * p for n, p in zip(numeros, pesos)) % 11
    return 0 if s < 2 else 11 - s


def cpf_valido(v) -> bool:
    d = digitos(v)
    if len(d) != 11 or d == d[0] * 11:
        return False
    return _dv(d[:9], list(range(10, 1, -1))) == int(d[9]) and _dv(d[:10], list(range(11, 1, -1))) == int(d[10])


def cnpj_valido(v) -> bool:
    d = digitos(v)
    if len(d) != 14 or d == d[0] * 14:
        return False
    p1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    return _dv(d[:12], p1) == int(d[12]) and _dv(d[:13], [6] + p1) == int(d[13])


def fmt_cpf(v) -> str:
    d = digitos(v)
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}" if len(d) == 11 else str(v or "")


def fmt_cnpj(v) -> str:
    d = digitos(v)
    return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}" if len(d) == 14 else str(v or "")


def email(v) -> str:
    e = str(v or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) or len(e) > 120:
        raise Invalido("E-mail inválido")
    return e


def cpf(v) -> str:
    if not cpf_valido(v):
        raise Invalido("CPF inválido. Confira os números.")
    return digitos(v)


def cnpj(v) -> str:
    if not cnpj_valido(v):
        raise Invalido("CNPJ inválido. Confira os números.")
    return digitos(v)


# ---------------------------------------------------------------- dados públicos do CNPJ

BRASILAPI = "https://brasilapi.com.br/api/cnpj/v1/"
PORTES = {"MICRO EMPRESA": "ME", "EMPRESA DE PEQUENO PORTE": "EPP"}


def consultar_cnpj(numero: str) -> dict:
    """Razão social, endereço etc. pela BrasilAPI (dados abertos da Receita). Devolve no formato da tela Empresa."""
    d = digitos(numero)
    req = urllib.request.Request(BRASILAPI + d, headers={"Accept": "application/json", "User-Agent": "Spy/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        j = json.loads(r.read())
    return converter_cnpj(j)


def converter_cnpj(j: dict) -> dict:
    def t(k):
        return str(j.get(k) or "").strip()

    rua = " ".join(x for x in (t("descricao_tipo_de_logradouro"), t("logradouro")) if x)
    endereco = ", ".join(x for x in (rua, t("numero"), t("complemento"), t("bairro")) if x)
    fone = digitos(t("ddd_telefone_1"))
    if len(fone) >= 10:
        fone = f"({fone[:2]}) {fone[2:-4]}-{fone[-4:]}"
    cep = digitos(t("cep"))
    porte = PORTES.get(t("porte").upper(), "DEMAIS" if t("porte") else "")
    return {k: v for k, v in {
        "razao_social": t("razao_social"), "nome_fantasia": t("nome_fantasia"), "cnpj": fmt_cnpj(t("cnpj")),
        "endereco": endereco, "cidade": t("municipio").title(), "uf": t("uf").upper(),
        "cep": f"{cep[:5]}-{cep[5:]}" if len(cep) == 8 else cep, "telefone": fone, "email": t("email").lower(),
        "porte": porte, "situacao": t("descricao_situacao_cadastral"),
    }.items() if v}
