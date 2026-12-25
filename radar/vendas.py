"""Números da venda do Spy por dia, semana ou mês: dinheiro recebido, cadastros, testes, novos clientes e cancelamentos."""
from datetime import date, timedelta

from .assinaturas import PAGOS, mais_um_mes
from .db import Banco

QUANTOS = {"dia": 30, "semana": 12, "mes": 12}
CAMPOS = ("recebido", "pagamentos", "cadastros", "testes", "novos", "cancelamentos", "estornos")
MESES = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")


def inicio_de(d: date, periodo: str) -> date:
    """Primeiro dia do período em que a data cai (a semana começa na segunda)."""
    if periodo == "semana":
        return d - timedelta(days=d.weekday())
    return d.replace(day=1) if periodo == "mes" else d


def _andar(ini: date, periodo: str, n: int) -> date:
    return mais_um_mes(ini, n) if periodo == "mes" else ini + timedelta(days=n * (7 if periodo == "semana" else 1))


def _rotulo(ini: date, periodo: str) -> str:
    if periodo == "mes":
        return f"{MESES[ini.month - 1]}/{ini.year % 100:02d}"
    if periodo == "semana":
        return f"{ini:%d/%m} a {ini + timedelta(days=6):%d/%m}"
    return f"{ini:%d/%m}"


def _fatos(banco: Banco, desde: date) -> list[tuple[date, str, float]]:
    """(dia, campo, quanto) de tudo o que aconteceu desde a data. O banco guarda em UTC; aqui vale o dia de Brasília."""
    d0, pg = desde.isoformat(), ",".join("?" * len(PAGOS))
    pago = f"FROM pagamentos WHERE status IN ({pg}) AND valor>0"
    dia = "coalesce(pago_em, vencimento, criado_em)"
    fatos = []
    with banco.conexao() as con:
        def juntar(sql, args, *campos):
            for r in con.execute(sql, args):
                for i, c in enumerate(campos):
                    fatos.append((date.fromisoformat(r[0]), c, r[i + 1]))
        juntar(f"SELECT substr({dia},1,10) d, valor, 1 {pago} AND substr({dia},1,10)>=?", (*PAGOS, d0), "recebido", "pagamentos")
        juntar(f"SELECT min(substr({dia},1,10)) d, 1 {pago} GROUP BY cnpj HAVING d>=?", (*PAGOS, d0), "novos")
        juntar("SELECT date(criado_em,'-3 hours') d, 1 FROM assinantes WHERE origem<>'migracao' AND d>=?", (d0,), "cadastros")
        juntar("SELECT date(cartao_em,'-3 hours') d, 1 FROM assinantes WHERE cartao_em IS NOT NULL AND d>=?", (d0,), "testes")
        # o Asaas repete avisos: conta uma vez por empresa (ou pagamento) no dia
        for tipo, campo in (("cancelou", "cancelamentos"), ("estorno", "estornos")):
            juntar("SELECT date(min(quando),'-3 hours') d, 1 FROM assinatura_eventos WHERE tipo=? "
                   "GROUP BY cnpj, CASE WHEN tipo='estorno' THEN texto ELSE date(quando,'-3 hours') END HAVING d>=?", (tipo, d0), campo)
    return fatos


def _somar(fatos, de: date, ate: date) -> dict:
    s = dict.fromkeys(CAMPOS, 0)
    for d, c, v in fatos:
        if de <= d <= ate:
            s[c] += v
    s["recebido"] = round(s["recebido"], 2)
    s["ticket"] = round(s["recebido"] / s["pagamentos"], 2) if s["pagamentos"] else 0
    return s


def relatorio(banco: Banco, hoje: date, periodo: str = "dia") -> dict:
    if periodo not in QUANTOS:
        raise ValueError("Período deve ser dia, semana ou mes")
    atual = inicio_de(hoje, periodo)
    inicio = _andar(atual, periodo, 1 - QUANTOS[periodo])
    antes = _andar(atual, periodo, -1)
    fatos = _fatos(banco, min(inicio, antes))
    linhas = []
    for i in range(QUANTOS[periodo]):
        ini = _andar(inicio, periodo, i)
        linhas.append({"inicio": ini.isoformat(), "rotulo": _rotulo(ini, periodo),
                       **_somar(fatos, ini, _andar(ini, periodo, 1) - timedelta(days=1))})
    # comparação justa: o período de agora até hoje contra o mesmo pedaço do período anterior
    ate = min(antes + (hoje - atual), atual - timedelta(days=1))
    return {"periodo": periodo, "linhas": linhas, "atual": _somar(fatos, atual, hoje), "anterior": _somar(fatos, antes, ate),
            "total": _somar(fatos, inicio, hoje)}
