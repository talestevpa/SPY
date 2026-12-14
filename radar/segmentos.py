"""Classificação das licitações por segmento de mercado, pelas palavras do objeto."""
import re
import unicodedata

# chave -> (nome, padrões). Os padrões são procurados no objeto sem acentos e em minúsculas.
SEGMENTOS = {
    "obras": ("Obras e engenharia", r"\bobras?\b|engenharia|constru[cç]|reforma|pavimenta|recapeamento|drenagem|ampliac|edifica|"
              r"saneamento|esgotamento|terraplenagem|ponte|calcamento|manutencao predial|instalac(ao|oes) eletric"),
    "saude": ("Saúde e hospitalar", r"medicament|hospital|saude|odontolog|laborator|farmac|cirurg|enfermagem|"
              r"\bexames?\b|ortese|protese|insumos? medic|material medic|vacina|ambulancia|fisioterap"),
    "alimentacao": ("Alimentação", r"aliment|merenda|generos? alimenticio|refeic|lanche|hortifruti|carne|\bpao\b|"
                    r"agricultura familiar|cesta basica|cafe\b|agua mineral|kit lanche"),
    "ti": ("Tecnologia e informática", r"informatica|computador|notebook|software|sistema (de|integrado)|licenc(a|as) de uso|"
           r"tecnologia da informacao|\bti\b|servidor(es)? de rede|impressora|toner|cartucho|rede logica|internet|"
           r"telefonia|link de dados|nuvem|desenvolvimento de sistema"),
    "limpeza": ("Limpeza e higiene", r"limpeza|higiene|higienizac|saneantes|descartave|copa e cozinha|conservacao e limpeza|"
                r"material de limpeza|dedetizac|desinsetizac"),
    "veiculos": ("Veículos, combustível e transporte", r"veicul|combustiv|gasolina|diesel|etanol|\bpneus?\b|locac(ao|oes) de (veiculos|carros|onibus)|"
                 r"transporte escolar|frete|onibus|motocicleta|caminhao|pecas automotiv|manutencao (de )?frota|lubrificante"),
    "educacao": ("Educação e material escolar", r"material escolar|material didatic|escolar|livros?\b|uniforme escolar|"
                 r"brinquedo|pedagogic|educac"),
    "expediente": ("Material de escritório", r"expediente|material de escritorio|papel a4|papelaria|suprimentos? de escritorio|grafica|impressos"),
    "mobiliario": ("Móveis e equipamentos", r"mobiliario|moveis|cadeiras?\b|mesas?\b|armario|ar[- ]condicionado|eletrodomestic|"
                   r"equipamentos? (e|de) |climatizac|geladeira|freezer|bebedouro"),
    "terceirizacao": ("Mão de obra e terceirização", r"mao de obra|terceiriz|vigilancia|seguranca patrimonial|portaria|recepcion|"
                      r"apoio administrativo|postos? de trabalho|cuidadores?|motoristas?\b|zeladoria"),
    "consultoria": ("Consultoria e serviços técnicos", r"consultoria|assessoria|auditoria|treinamento|capacitac|projeto (basico|executivo)|"
                    r"elaboracao de projeto|estudos? tecnico|georreferenc|topografi|pericia"),
    "eventos": ("Eventos, publicidade e comunicação", r"\beventos?\b|publicidade|propaganda|comunicacao|sonorizac|palco|"
                r"buffet|show|marketing|divulgacao|grafica e"),
    "agro": ("Agro e meio ambiente", r"agricol|sementes|mudas|adubo|fertilizant|trator|implementos agricolas|meio ambiente|"
             r"residuos solidos|coleta de lixo|aterro|poda|jardinagem|ambiental"),
    "seguranca": ("Segurança e defesa", r"armamento|municao|colete balistic|viaturas? policiais|seguranca publica|bombeiro|"
                  r"equipamentos? de protecao individual|\bepi\b|monitoramento eletronico|cftv|camera"),
}
NOMES = {k: v[0] for k, v in SEGMENTOS.items()}
_RE = {k: re.compile(v[1]) for k, v in SEGMENTOS.items()}


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(t.split())


def classificar(objeto: str, maximo: int = 2) -> str | None:
    """Até 2 segmentos, guardados como ",obras,saude," para filtrar com LIKE."""
    t = normalizar(objeto)
    if not t:
        return None
    achados = []
    for k, r in _RE.items():
        n = len(r.findall(t))
        if n:
            achados.append((n, k))
    if not achados:
        return None
    achados.sort(key=lambda x: (-x[0], list(SEGMENTOS).index(x[1])))
    return "," + ",".join(k for _, k in achados[:maximo]) + ","


def lista(valor: str | None) -> list[str]:
    return [s for s in (valor or "").split(",") if s]
