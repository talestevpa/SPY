"""Contatos e envio de licitações por WhatsApp."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import config


class NumeroInvalido(ValueError):
    pass


def normalizar_numero(bruto: str) -> str:
    """Aceita números do Brasil ou de qualquer país e devolve no formato +DDI...

    "(11) 99999-8888"   -> +5511999998888   (sem DDI = Brasil)
    "+1 415 555 0100"   -> +14155550100
    "00351 912 345 678" -> +351912345678
    """
    s = (bruto or "").strip()
    internacional = s.startswith("+") or s.startswith("00")
    digitos = re.sub(r"\D", "", s)
    if s.startswith("00"):
        digitos = digitos[2:]
    if not internacional:
        digitos = digitos.lstrip("0")
        if len(digitos) in (10, 11):  # DDD + número brasileiro
            digitos = "55" + digitos
        elif not (len(digitos) in (12, 13) and digitos.startswith("55")):
            raise NumeroInvalido("Use o formato internacional com +DDI, ex.: +351912345678")
    if not re.fullmatch(r"[1-9]\d{7,14}", digitos):
        raise NumeroInvalido("Número de WhatsApp inválido")
    return "+" + digitos


def _moeda(v) -> str:
    if v is None:
        return "não informado"
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


def _data_br(v: str | None) -> str:
    if not v:
        return "a definir"
    d, _, h = v.partition(" ")
    a, m, dia = d.split("-")
    return f"{dia}/{m}/{a}" + (f" às {h[:5]}" if h else "")


def mensagem(lic: dict) -> str:
    local = " - ".join(x for x in (lic.get("municipio"), lic.get("uf")) if x)
    linhas = [
        "*Spy — licitação*",
        f"*Objeto:* {lic['objeto'][:600]}",
        f"*Órgão:* {lic.get('orgao_nome') or '-'}" + (f" ({local})" if local else ""),
        f"*Modalidade:* {lic.get('modalidade') or '-'}" + (" · Registro de preços" if lic.get("srp") else ""),
        f"*Valor estimado:* {_moeda(lic.get('valor_estimado'))}",
        f"*Abertura/sessão:* {_data_br(lic.get('data_sessao'))}",
    ]
    if lic.get("financiamento"):
        fin = lic["financiamento"]
        linhas.append(f"*Financiamento:* {', '.join(fin) if isinstance(fin, list) else fin}")
    link = lic.get("link_pncp") or lic.get("link_origem")
    if link:
        linhas.append(f"*Edital:* {link}")
    return "\n".join(linhas)


def link_wa_me(numero: str, texto: str) -> str:
    return f"https://wa.me/{numero.lstrip('+')}?text={urllib.parse.quote(texto)}"


def cloud_api_configurada() -> bool:
    return bool(config.WHATSAPP_TOKEN and config.WHATSAPP_PHONE_ID)


def enviar(numero: str, lic: dict) -> dict:
    """Envia pela WhatsApp Cloud API (Meta) se configurada; senão devolve link wa.me."""
    texto = mensagem(lic)
    if not cloud_api_configurada():
        return {"status": "link", "link": link_wa_me(numero, texto)}

    if config.WHATSAPP_TEMPLATE:
        # Modelo aprovado: funciona mesmo se a pessoa nunca falou com o número do Radar.
        # O modelo deve ter 4 variáveis: {{1}} objeto, {{2}} órgão, {{3}} sessão, {{4}} link
        corpo = {
            "messaging_product": "whatsapp", "to": numero.lstrip("+"), "type": "template",
            "template": {
                "name": config.WHATSAPP_TEMPLATE,
                "language": {"code": config.WHATSAPP_TEMPLATE_LANG},
                "components": [{"type": "body", "parameters": [
                    {"type": "text", "text": lic["objeto"][:900]},
                    {"type": "text", "text": lic.get("orgao_nome") or "-"},
                    {"type": "text", "text": _data_br(lic.get("data_sessao"))},
                    {"type": "text", "text": lic.get("link_pncp") or lic.get("link_origem") or "-"},
                ]}],
            },
        }
    else:
        # Texto livre: a Meta só entrega se a pessoa falou com o número nas últimas 24h
        corpo = {"messaging_product": "whatsapp", "to": numero.lstrip("+"), "type": "text",
                 "text": {"body": texto, "preview_url": True}}

    return _postar(corpo, numero, texto)


def _postar(corpo: dict, numero: str, texto: str) -> dict:
    req = urllib.request.Request(
        f"https://graph.facebook.com/v21.0/{config.WHATSAPP_PHONE_ID}/messages",
        data=json.dumps(corpo).encode(),
        headers={"Authorization": f"Bearer {config.WHATSAPP_TOKEN}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read() or b"{}")
        return {"status": "enviado", "id": (resp.get("messages") or [{}])[0].get("id")}
    except urllib.error.HTTPError as e:
        detalhe = e.read().decode(errors="replace")[:500]
        return {"status": "erro", "detalhe": detalhe, "link": link_wa_me(numero, texto)}
    except urllib.error.URLError as e:
        return {"status": "erro", "detalhe": str(e), "link": link_wa_me(numero, texto)}


def enviar_texto(numero: str, texto: str) -> dict:
    """Envia um aviso livre (lembrete, alerta). Sem a API da Meta, devolve link wa.me."""
    if not cloud_api_configurada():
        return {"status": "link", "link": link_wa_me(numero, texto)}
    if config.WHATSAPP_TEMPLATE_AVISO:
        # modelos da Meta não aceitam quebras de linha nas variáveis
        plano = " · ".join(l.strip("* ") for l in texto.splitlines() if l.strip())[:1000]
        corpo = {"messaging_product": "whatsapp", "to": numero.lstrip("+"), "type": "template",
                 "template": {"name": config.WHATSAPP_TEMPLATE_AVISO, "language": {"code": config.WHATSAPP_TEMPLATE_LANG},
                              "components": [{"type": "body", "parameters": [{"type": "text", "text": plano}]}]}}
    else:
        corpo = {"messaging_product": "whatsapp", "to": numero.lstrip("+"), "type": "text",
                 "text": {"body": texto, "preview_url": True}}
    return _postar(corpo, numero, texto)
