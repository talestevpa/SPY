"""Configurações lidas do arquivo .env / variáveis de ambiente."""
import os


def _bool(v: str | None, padrao: bool = False) -> bool:
    if v is None:
        return padrao
    return v.strip().lower() in ("1", "true", "sim", "yes", "on")


DB_PATH = os.getenv("RADAR_DB", "/data/radar.db")

# Login do administrador (criado automaticamente na primeira execução)
ADMIN_USUARIO = os.getenv("ADMIN_USUARIO", "admin")
ADMIN_SENHA = os.getenv("ADMIN_SENHA", "")
SEGREDO = os.getenv("RADAR_SEGREDO", "")  # chave para assinar os tokens de login
TOKEN_HORAS = int(os.getenv("TOKEN_HORAS", "72"))

# Coleta automática no PNCP
COLETA_AUTOMATICA = _bool(os.getenv("COLETA_AUTOMATICA"), True)
COLETA_INTERVALO_HORAS = float(os.getenv("COLETA_INTERVALO_HORAS", "3"))
COLETA_MUDANCAS_MIN = float(os.getenv("COLETA_MUDANCAS_MIN", "60"))   # de quantos em quantos minutos busca o que mudou no PNCP
COLETA_DIAS_A_FRENTE = int(os.getenv("COLETA_DIAS_A_FRENTE", "60"))
PNCP_CONSULTA = os.getenv("PNCP_CONSULTA", "https://pncp.gov.br/api/consulta")
PNCP_API = os.getenv("PNCP_API", "https://pncp.gov.br/api/pncp")
# Fontes extras ligadas (separe por vírgula; deixe vazio para usar só o PNCP)
# Diários oficiais (Querido Diário) saíram da tela e a API deles recusa a conexão segura: fora da coleta automática.
# Para voltar, ponha FONTES=comprasgov,diarios,petrobras no .env.
FONTES = [f.strip() for f in os.getenv("FONTES", "comprasgov,petrobras").split(",") if f.strip()]

# WhatsApp Cloud API (opcional). Sem isso, a API devolve links wa.me prontos.
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID = os.getenv("WHATSAPP_PHONE_ID", "")
WHATSAPP_TEMPLATE = os.getenv("WHATSAPP_TEMPLATE", "")  # nome do modelo aprovado
WHATSAPP_TEMPLATE_LANG = os.getenv("WHATSAPP_TEMPLATE_LANG", "pt_BR")

# Endereço do site (para CORS)
SITE_ORIGENS = [o.strip() for o in os.getenv("SITE_ORIGENS", "*").split(",") if o.strip()]

# Aviso de lembretes/alertas pelo WhatsApp oficial (opcional): modelo aprovado com 1 variável {{1}}
WHATSAPP_TEMPLATE_AVISO = os.getenv("WHATSAPP_TEMPLATE_AVISO", "")

# E-mail (opcional) para alertas e lembretes. Ex.: Gmail com "senha de app".
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORTA = int(os.getenv("SMTP_PORTA", "587"))
SMTP_USUARIO = os.getenv("SMTP_USUARIO", "")
SMTP_SENHA = os.getenv("SMTP_SENHA", "")
SMTP_REMETENTE = os.getenv("SMTP_REMETENTE", "") or SMTP_USUARIO

# Endereço público do site (usado nos links das mensagens)
SITE_URL = os.getenv("SITE_URL", "").rstrip("/")

# Horário (Brasília) do resumo diário de alertas e documentos, e quantos backups manter
HORA_RESUMO = int(os.getenv("HORA_RESUMO", "7"))
BACKUPS_MANTER = int(os.getenv("BACKUPS_MANTER", "7"))

# Análise de edital com IA (Claude, da Anthropic). Crie a chave em console.anthropic.com
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODELO = os.getenv("ANTHROPIC_MODELO", "claude-sonnet-5-5")

# Pasta dos arquivos enviados (logos, certidões). Fica no mesmo volume do banco.
ARQUIVOS = os.getenv("RADAR_ARQUIVOS", "") or os.path.join(os.path.dirname(DB_PATH) or ".", "arquivos")

# Certidões automáticas: conta paga na Infosimples (api.infosimples.com). Sem token, as certidões ficam manuais.
CERTIDOES_TOKEN = os.getenv("CERTIDOES_TOKEN", "")
CERTIDOES_RENOVAR_DIAS = int(os.getenv("CERTIDOES_RENOVAR_DIAS", "5"))  # renova quando faltar isso para vencer

# Chaves que o administrador pode colar pelo site (ficam guardadas no banco)
# Cobrança do Spy pelo Asaas (asaas.com › Integrações › Chave de API)
ASAAS_API_KEY = os.getenv("ASAAS_API_KEY", "")

# Cópia de segurança fora do servidor: armazenamento compatível com S3 (Backblaze B2, Cloudflare R2, Amazon S3)
COPIA_ENDERECO = os.getenv("COPIA_ENDERECO", "")   # ex.: s3.us-west-004.backblazeb2.com
COPIA_BALDE = os.getenv("COPIA_BALDE", "")         # nome do bucket (privado)
COPIA_CHAVE = os.getenv("COPIA_CHAVE", "")
COPIA_SEGREDO = os.getenv("COPIA_SEGREDO", "")

CHAVES_PELO_SITE = ("ANTHROPIC_API_KEY", "CERTIDOES_TOKEN", "ASAAS_API_KEY", "SMTP_HOST", "SMTP_USUARIO", "SMTP_SENHA",
                    "COPIA_ENDERECO", "COPIA_BALDE", "COPIA_CHAVE", "COPIA_SEGREDO")
