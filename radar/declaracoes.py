"""Declarações de habilitação no papel timbrado da empresa (arquivo Word .docx).

Os textos seguem os modelos usuais da Lei 14.133/2021. Sempre confira se o
edital traz modelo próprio: quando traz, ele prevalece.
"""
import io
import os
import re
from datetime import date

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]

# chave -> (título, fundamento, [parágrafos]). {empresa}, {cnpj}, {endereco}, {representante}, {cpf},
# {cargo}, {referencia} e {orgao} são preenchidos com os dados da empresa e da licitação.
MODELOS = {
    "habilitacao": (
        "DECLARAÇÃO DE CUMPRIMENTO DOS REQUISITOS DE HABILITAÇÃO",
        "Art. 63, inciso I, da Lei nº 14.133/2021",
        ["{abertura}, DECLARA, sob as penas da lei, que cumpre plenamente os requisitos de habilitação exigidos "
         "no edital da {referencia}, e que as declarações e documentos apresentados são verdadeiros, "
         "responsabilizando-se pela veracidade das informações prestadas, na forma da lei."]),
    "menor": (
        "DECLARAÇÃO DE NÃO EMPREGO DE MENOR",
        "Art. 7º, inciso XXXIII, da Constituição Federal e art. 68, inciso VI, da Lei nº 14.133/2021",
        ["{abertura}, DECLARA, para fins do disposto no art. 7º, inciso XXXIII, da Constituição Federal, que não "
         "emprega menor de 18 (dezoito) anos em trabalho noturno, perigoso ou insalubre e não emprega menor de "
         "16 (dezesseis) anos, salvo na condição de aprendiz, a partir de 14 (quatorze) anos."]),
    "pcd": (
        "DECLARAÇÃO DE RESERVA DE CARGOS PARA PESSOA COM DEFICIÊNCIA E REABILITADO",
        "Art. 63, inciso IV, da Lei nº 14.133/2021 e art. 93 da Lei nº 8.213/1991",
        ["{abertura}, DECLARA, para fins da {referencia}, que cumpre as exigências de reserva de cargos para pessoa "
         "com deficiência e para reabilitado da Previdência Social, previstas em lei e em outras normas específicas, "
         "nos termos do art. 63, inciso IV, da Lei nº 14.133/2021."]),
    "me_epp": (
        "DECLARAÇÃO DE ENQUADRAMENTO COMO MICROEMPRESA OU EMPRESA DE PEQUENO PORTE",
        "Art. 3º da Lei Complementar nº 123/2006 e art. 4º da Lei nº 14.133/2021",
        ["{abertura}, DECLARA, sob as penas da lei, que se enquadra como {porte_extenso}, nos termos do art. 3º da "
         "Lei Complementar nº 123/2006, que não se enquadra em nenhuma das vedações do § 4º do mesmo artigo e que "
         "está apta a usufruir do tratamento favorecido estabelecido nos arts. 42 a 49 da referida Lei Complementar "
         "na {referencia}.",
         "Declara, ainda, que no ano-calendário de realização da licitação não celebrou contratos com a "
         "Administração Pública cujos valores somados extrapolem a receita bruta máxima admitida para fins de "
         "enquadramento como empresa de pequeno porte, conforme o art. 4º, § 2º, da Lei nº 14.133/2021."]),
    "impedimento": (
        "DECLARAÇÃO DE INEXISTÊNCIA DE FATO IMPEDITIVO",
        "Art. 14 da Lei nº 14.133/2021",
        ["{abertura}, DECLARA, sob as penas da lei, que até a presente data inexistem fatos impeditivos para sua "
         "habilitação e participação na {referencia}, que não se enquadra em nenhuma das vedações do art. 14 da "
         "Lei nº 14.133/2021 e que está ciente da obrigatoriedade de declarar ocorrências posteriores."]),
    "proposta_custos": (
        "DECLARAÇÃO DE QUE A PROPOSTA COMPREENDE A INTEGRALIDADE DOS CUSTOS",
        "Art. 63, § 1º, da Lei nº 14.133/2021",
        ["{abertura}, DECLARA que sua proposta econômica para a {referencia} compreende a integralidade dos custos "
         "para atendimento dos direitos trabalhistas assegurados na Constituição Federal, nas leis trabalhistas, "
         "nas normas infralegais, nas convenções coletivas de trabalho e nos termos de ajustamento de conduta "
         "vigentes na data de entrega das propostas."]),
    "independente": (
        "DECLARAÇÃO DE ELABORAÇÃO INDEPENDENTE DE PROPOSTA",
        "Princípios da competitividade e da probidade (Lei nº 14.133/2021, art. 5º)",
        ["{abertura}, DECLARA, sob as penas da lei, em especial do art. 299 do Código Penal, que:",
         "a) a proposta apresentada para a {referencia} foi elaborada de maneira independente, e o seu conteúdo não "
         "foi, no todo ou em parte, direta ou indiretamente, informado, discutido ou recebido de qualquer outro "
         "participante potencial ou de fato da licitação, por qualquer meio ou por qualquer pessoa;",
         "b) a intenção de apresentar a proposta não foi informada, discutida ou recebida de qualquer outro "
         "participante potencial ou de fato da licitação;",
         "c) não tentou, por qualquer meio ou por qualquer pessoa, influir na decisão de qualquer outro participante "
         "potencial ou de fato quanto a participar ou não da licitação;",
         "d) o conteúdo da proposta não será, no todo ou em parte, comunicado ou discutido com qualquer outro "
         "participante antes da adjudicação do objeto, nem foi informado ou discutido com qualquer integrante do "
         "órgão licitante antes da abertura oficial das propostas;",
         "e) está plenamente ciente do teor e da extensão desta declaração e detém plenos poderes e informações "
         "para firmá-la."]),
    "trabalho_forcado": (
        "DECLARAÇÃO DE NÃO UTILIZAÇÃO DE TRABALHO DEGRADANTE OU FORÇADO",
        "Art. 1º, incisos III e IV, e art. 5º, inciso III, da Constituição Federal",
        ["{abertura}, DECLARA que não possui, em sua cadeia produtiva, empregados executando trabalho degradante ou "
         "forçado, observando o disposto nos incisos III e IV do art. 1º e no inciso III do art. 5º da Constituição "
         "Federal."]),
    "vinculo": (
        "DECLARAÇÃO DE INEXISTÊNCIA DE VÍNCULO COM O ÓRGÃO LICITANTE",
        "Art. 14, inciso IV, da Lei nº 14.133/2021",
        ["{abertura}, DECLARA que não possui, em seu quadro societário ou de empregados, agente público do órgão "
         "ou entidade licitante, nem pessoa que mantenha com dirigente ou agente público que desempenhe função na "
         "licitação ou atue na fiscalização ou na gestão do contrato vínculo de natureza técnica, comercial, "
         "econômica, financeira, trabalhista ou civil, ou que seja cônjuge, companheiro ou parente em linha reta, "
         "colateral ou por afinidade, até o terceiro grau, nos termos do art. 14, inciso IV, da Lei nº 14.133/2021."]),
    "vistoria": (
        "DECLARAÇÃO DE CONHECIMENTO DAS CONDIÇÕES DO LOCAL (DISPENSA DE VISTORIA)",
        "Art. 63, §§ 2º e 3º, da Lei nº 14.133/2021",
        ["{abertura}, DECLARA que tem pleno conhecimento das condições e peculiaridades inerentes à natureza do "
         "trabalho objeto da {referencia}, assumindo total responsabilidade por esse fato, e que não utilizará "
         "deste para quaisquer questionamentos futuros que ensejem desavenças técnicas ou financeiras com o "
         "contratante, optando por não realizar a vistoria prévia, nos termos do art. 63, § 3º, da Lei nº 14.133/2021."]),
    "ciencia": (
        "DECLARAÇÃO DE CIÊNCIA E CONCORDÂNCIA COM O EDITAL",
        "Lei nº 14.133/2021",
        ["{abertura}, DECLARA que tomou conhecimento de todas as informações e condições para o cumprimento das "
         "obrigações objeto da {referencia}, que concorda integralmente com os termos do edital e seus anexos e "
         "que sua proposta atende a todas as exigências nele previstas."]),
}
ORDEM = ["habilitacao", "impedimento", "menor", "pcd", "proposta_custos", "me_epp", "independente",
         "trabalho_forcado", "vinculo", "vistoria", "ciencia"]
CAMPOS_EMPRESA = ["razao_social", "nome_fantasia", "cnpj", "inscricao_estadual", "endereco", "cidade", "uf", "cep",
                  "telefone", "email", "site", "representante_nome", "representante_cpf", "representante_rg",
                  "representante_cargo", "porte", "cor"]
PORTES = {"ME": "microempresa", "EPP": "empresa de pequeno porte"}


def catalogo() -> list[dict]:
    return [{"chave": k, "titulo": MODELOS[k][0], "fundamento": MODELOS[k][1]} for k in ORDEM]


def faltando(emp: dict) -> list[str]:
    nomes = {"razao_social": "razão social", "cnpj": "CNPJ", "endereco": "endereço", "cidade": "cidade",
             "uf": "UF", "representante_nome": "nome do representante", "representante_cpf": "CPF do representante"}
    return [v for k, v in nomes.items() if not (emp.get(k) or "").strip()]


def referencia(lic: dict | None, analise: dict | None = None) -> tuple[str, str]:
    """Texto como "licitação Pregão Eletrônico nº 90012/2026 do(a) Prefeitura de X"."""
    if not lic:
        return "presente licitação", ""
    a = analise or {}
    mod = (a.get("modalidade") or lic.get("modalidade") or "licitação").replace(" - ", " ")
    num = a.get("numero")
    if not num and lic.get("sequencial") and lic.get("ano"):
        num = f"{lic['sequencial']}/{lic['ano']}"
    orgao = a.get("orgao") or lic.get("orgao_nome") or ""
    ref = mod + (f" nº {num}" if num else "")
    if orgao:
        ref += f", realizada pelo órgão {orgao}"
    return ref, orgao


def _cor(hexa: str | None) -> RGBColor:
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (hexa or "").strip())
    return RGBColor.from_string((m.group(1) if m else "0B3D66").upper())


def _borda_inferior(paragrafo, cor_hex: str):
    p_pr = paragrafo._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    b = OxmlElement("w:bottom")
    b.set(qn("w:val"), "single"); b.set(qn("w:sz"), "12"); b.set(qn("w:space"), "4"); b.set(qn("w:color"), cor_hex)
    bdr.append(b)
    p_pr.append(bdr)


def _timbre(doc: Document, emp: dict, logo: str | None):
    sec = doc.sections[0]
    sec.page_height, sec.page_width = Cm(29.7), Cm(21)
    sec.top_margin, sec.bottom_margin = Cm(1.2), Cm(1.5)
    sec.left_margin = sec.right_margin = Cm(2.2)
    sec.header_distance, sec.footer_distance = Cm(0.8), Cm(0.8)
    cor = _cor(emp.get("cor"))
    cor_hex = str(cor)

    cab = sec.header
    cab.is_linked_to_previous = False
    tab = cab.add_table(rows=1, cols=2, width=Cm(16.6))
    tab.alignment = WD_TABLE_ALIGNMENT.CENTER
    c_logo, c_txt = tab.rows[0].cells
    c_logo.width, c_txt.width = Cm(4), Cm(12.6)
    if logo and os.path.exists(logo):
        try:
            c_logo.paragraphs[0].add_run().add_picture(logo, height=Cm(1.8))
        except Exception:
            pass  # logo em formato que o Word não aceita: segue sem ela
    p = c_txt.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    r = p.add_run((emp.get("razao_social") or "").upper())
    r.bold, r.font.size, r.font.color.rgb = True, Pt(12), cor
    linha2 = " · ".join(x for x in [f"CNPJ {emp['cnpj']}" if emp.get("cnpj") else "",
                                    f"IE {emp['inscricao_estadual']}" if emp.get("inscricao_estadual") else ""] if x)
    end = ", ".join(x for x in [emp.get("endereco"), f"{emp.get('cidade', '')}/{emp.get('uf', '')}".strip("/"),
                                f"CEP {emp['cep']}" if emp.get("cep") else ""] if x)
    for t in (linha2, end):
        if t:
            q = c_txt.add_paragraph(t)
            q.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            q.runs[0].font.size = Pt(8.5)
    sep = cab.add_paragraph()
    _borda_inferior(sep, cor_hex)

    rod = sec.footer
    rod.is_linked_to_previous = False
    contato = " · ".join(x for x in [emp.get("telefone"), emp.get("email"), emp.get("site")] if x)
    f = rod.paragraphs[0]
    f.alignment = WD_ALIGN_PARAGRAPH.CENTER
    rr = f.add_run(contato)
    rr.font.size, rr.font.color.rgb = Pt(8), RGBColor(0x55, 0x66, 0x77)


def _data_extenso(cidade: str, uf: str, hoje: date | None = None) -> str:
    hoje = hoje or date.today()
    local = f"{cidade}/{uf}" if cidade and uf else (cidade or "")
    return f"{local}, {hoje.day} de {MESES[hoje.month - 1]} de {hoje.year}."


def gerar(emp: dict, chaves: list[str], lic: dict | None = None, analise: dict | None = None,
          logo: str | None = None, hoje: date | None = None) -> bytes:
    """Monta um .docx com uma declaração por página, todas no papel timbrado."""
    chaves = [c for c in ORDEM if c in set(chaves)]
    if not chaves:
        raise ValueError("Escolha pelo menos uma declaração")
    ref, orgao = referencia(lic, analise)
    porte = (emp.get("porte") or "").upper()
    rep = emp.get("representante_nome") or "[NOME DO REPRESENTANTE]"
    abertura = (f"A empresa {emp.get('razao_social') or '[RAZÃO SOCIAL]'}, inscrita no CNPJ sob o nº "
                f"{emp.get('cnpj') or '[CNPJ]'}, com sede em {emp.get('endereco') or '[ENDEREÇO]'}"
                f"{', ' + emp['cidade'] + '/' + emp.get('uf', '') if emp.get('cidade') else ''}, por intermédio de seu "
                f"representante legal, {rep}, portador(a) do CPF nº {emp.get('representante_cpf') or '[CPF]'}")
    valores = {"abertura": abertura, "referencia": (f"licitação na modalidade {ref}" if lic else ref), "orgao": orgao,
               "porte_extenso": PORTES.get(porte, "microempresa ou empresa de pequeno porte")}

    doc = Document()
    estilo = doc.styles["Normal"]
    estilo.font.name, estilo.font.size = "Calibri", Pt(11.5)
    estilo.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    _timbre(doc, emp, logo)
    cor = _cor(emp.get("cor"))

    for i, chave in enumerate(chaves):
        titulo, fundamento, paragrafos = MODELOS[chave]
        if i:
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        if orgao:
            d = doc.add_paragraph(f"Ao(À) {orgao}")
            d.paragraph_format.space_after = Pt(2)
            r = doc.add_paragraph(f"Ref.: {ref.split(', realizada')[0]}")
            r.paragraph_format.space_after = Pt(18)
        t = doc.add_paragraph()
        t.alignment = WD_ALIGN_PARAGRAPH.CENTER
        tr = t.add_run(titulo)
        tr.bold, tr.font.size, tr.font.color.rgb = True, Pt(13), cor
        fp = doc.add_paragraph(f"({fundamento})")
        fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        fp.runs[0].italic, fp.runs[0].font.size = True, Pt(9)
        fp.paragraph_format.space_after = Pt(18)
        for texto in paragrafos:
            par = doc.add_paragraph(texto.format(**valores))
            par.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            par.paragraph_format.first_line_indent = Cm(1.25)
            par.paragraph_format.line_spacing = 1.4
            par.paragraph_format.space_after = Pt(8)
        par = doc.add_paragraph("Por ser expressão da verdade, firma a presente declaração.")
        par.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        par.paragraph_format.first_line_indent = Cm(1.25)
        dt = doc.add_paragraph(_data_extenso(emp.get("cidade", ""), emp.get("uf", ""), hoje))
        dt.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        dt.paragraph_format.space_before = Pt(18)
        dt.paragraph_format.space_after = Pt(48)
        for txt, negrito in [("_" * 45, False), (rep, True),
                             (emp.get("representante_cargo") or "Representante legal", False),
                             (f"CPF {emp['representante_cpf']}" if emp.get("representante_cpf") else "", False),
                             (emp.get("razao_social") or "", False)]:
            if not txt:
                continue
            a = doc.add_paragraph()
            a.alignment = WD_ALIGN_PARAGRAPH.CENTER
            a.paragraph_format.space_after = Pt(0)
            run = a.add_run(txt)
            run.bold = negrito
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
