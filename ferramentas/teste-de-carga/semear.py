"""Monta um banco parecido com o de produção para o teste de carga:
~25 mil licitações abertas, 1000 empresas (CNPJ) com 3 usuários cada, carteira, contatos, documentos, contratos, agenda e chat."""
import os
import random
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "shim"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import radar.main  # noqa: F401  (carrega os módulos na ordem certa)
from radar import auth
from radar.db import Banco

random.seed(7)
CAMINHO = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "dados", "spy.db")
os.makedirs(os.path.dirname(CAMINHO), exist_ok=True)
for ext in ("", "-wal", "-shm"):
    if os.path.exists(CAMINHO + ext):
        os.remove(CAMINHO + ext)
b = Banco(CAMINHO)
auth.garantir_admin(b, "admin", "senha12345")

OBJ = ["Contratação de empresa especializada em", "Aquisição de", "Registro de preços para", "Prestação de serviços de",
       "Fornecimento de", "Execução de obra de"]
COISAS = ["manutenção predial preventiva e corretiva", "gêneros alimentícios para merenda escolar", "material de expediente",
          "pavimentação asfáltica", "limpeza e conservação", "medicamentos hospitalares", "equipamentos de informática",
          "locação de veículos", "combustível", "serviços de vigilância armada", "reforma de escola municipal",
          "uniformes escolares", "material de construção", "serviços de engenharia elétrica", "manutenção de ar-condicionado",
          "pneus e câmaras de ar", "mobiliário escolar", "transporte escolar", "coleta de resíduos sólidos", "software de gestão"]
UFS = ["SP", "RJ", "MG", "PA", "BA", "PR", "RS", "PE", "CE", "GO", "AM", "SC", "MA", "PB", "ES"]
MODS = [(6, "Pregão - Eletrônico"), (4, "Concorrência - Eletrônica"), (8, "Dispensa"), (12, "Credenciamento")]
agora = datetime.now() - timedelta(hours=3)
N_LIC = 25000
lics = []
with b.escrita() as con:
    for i in range(N_LIC):
        m = random.choice(MODS)
        uf = random.choice(UFS)
        lid = f"{10000000000000 + i:014d}-1-{i:06d}/2026"
        lics.append(lid)
        con.execute(
            "INSERT INTO licitacoes (id, objeto, informacao, valor_estimado, modalidade_id, modalidade, srp, esfera, orgao_cnpj, orgao_nome, "
            "uf, municipio, ano, sequencial, data_publicacao, data_abertura, data_sessao, fonte, inserido_em) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, f"{random.choice(OBJ)} {random.choice(COISAS)} {random.choice(COISAS)}", "", round(random.uniform(5e3, 5e7), 2),
             m[0], m[1], random.random() < .3, random.choice(["federal", "estadual", "municipal"]), f"{20000000000000 + i % 3000:014d}",
             f"PREFEITURA MUNICIPAL {i % 3000}", uf, f"Cidade {i % 500}", 2026, i,
             (agora - timedelta(days=random.randint(0, 30))).strftime("%Y-%m-%d %H:%M:%S"),
             (agora - timedelta(days=random.randint(0, 20))).strftime("%Y-%m-%d %H:%M:%S"),
             (agora + timedelta(days=random.randint(0, 60), hours=random.randint(0, 9))).strftime("%Y-%m-%d %H:%M:%S"),
             "pncp", (agora - timedelta(hours=random.randint(0, 72))).strftime("%Y-%m-%d %H:%M:%S")))

SENHA = auth.hash_senha("segredo123")
N_EMP = int(os.environ.get("EMPRESAS", "1000"))
contas = []
with b.escrita() as con:
    for e in range(N_EMP):
        cnpj = f"{30000000000000 + e:014d}"
        con.execute("INSERT INTO assinantes (cnpj, razao_social, status, teste_ate, origem) VALUES (?, ?, 'cortesia', ?, 'teste')",
                    (cnpj, f"Empresa Teste {e} Ltda", (agora + timedelta(days=30)).date().isoformat()))
        ids = []
        for k in range(3):
            email = f"u{k}.e{e}@teste.com"
            uid = con.execute("INSERT INTO usuarios (usuario, senha_hash, admin, email, nome, cpf, cnpj, ativo, gestor) "
                              "VALUES (?, ?, 0, ?, ?, ?, ?, 1, ?)",
                              (email, SENHA, email, f"Pessoa {k} da {e}", f"{e:08d}{k:03d}", cnpj, 1 if k == 0 else 0)).lastrowid
            ids.append(uid)
            contas.append((email, cnpj))
            for j in range(3):
                con.execute("INSERT INTO eventos (usuario_id, titulo, inicio) VALUES (?, ?, ?)",
                            (uid, f"Reunião {j}", (agora + timedelta(days=random.randint(0, 20))).strftime("%Y-%m-%d %H:%M")))
            con.execute("INSERT INTO buscas (usuario_id, nome, filtros, alerta) VALUES (?, 'minha busca', ?, 1)",
                        (uid, '{"q":"manutenção predial","uf":["PA"]}'))
        dono = ids[0]
        for lid in random.sample(lics, 12):
            con.execute("INSERT INTO salvos (usuario_id, licitacao_id, etapa) VALUES (?, ?, ?)",
                        (dono, lid, random.choice(["analisando", "participar", "proposta"])))
        for j in range(3):
            con.execute("INSERT INTO contatos (usuario_id, nome, whatsapp) VALUES (?, ?, ?)", (dono, f"Contato {j}", f"55919{e:04d}{j:04d}"))
        for j, nome in enumerate(["CND Federal", "FGTS", "CNDT", "Estadual", "Municipal", "Contrato social"]):
            con.execute("INSERT INTO documentos (usuario_id, nome, validade, avisar_dias) VALUES (?, ?, ?, 15)",
                        (dono, nome, (agora + timedelta(days=random.randint(-5, 120))).date().isoformat() if j < 5 else "2099-12-31"))
        for j in range(3):
            con.execute("INSERT INTO contratos (empresa, usuario_id, numero, orgao, objeto, valor_inicial, vigencia_inicio, vigencia_fim, status, avisar_dias) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ativo', 60)",
                        (cnpj, dono, f"{j:03d}/2026", f"Prefeitura {j}", "Manutenção predial", random.uniform(1e4, 2e6),
                         (agora - timedelta(days=200)).date().isoformat(), (agora + timedelta(days=random.randint(10, 400))).date().isoformat()))
        for j in range(20):
            con.execute("INSERT INTO chat_mensagens (empresa, canal, usuario_id, autor, texto) VALUES (?, 'geral', ?, ?, ?)",
                        (cnpj, random.choice(ids), "Pessoa", f"Mensagem {j} da equipe"))

with open(os.path.join(os.path.dirname(CAMINHO), "contas.txt"), "w") as f:
    f.write("\n".join(f"{a};{c}" for a, c in contas))
with b.conexao() as con:
    print("licitações", con.execute("SELECT count(*) FROM licitacoes").fetchone()[0],
          "| empresas", con.execute("SELECT count(*) FROM assinantes").fetchone()[0],
          "| usuários", con.execute("SELECT count(*) FROM usuarios").fetchone()[0])
print("tamanho", round(os.path.getsize(CAMINHO) / 1e6, 1), "MB")
