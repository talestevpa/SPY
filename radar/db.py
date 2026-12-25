"""Banco de dados SQLite do Radar (arquivo único, sem servidor)."""
import sqlite3
import threading
from contextlib import contextmanager

ESQUEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS licitacoes (
    id                  TEXT PRIMARY KEY,         -- numeroControlePNCP
    objeto              TEXT NOT NULL,
    informacao          TEXT,
    valor_estimado      REAL,
    modalidade_id       INTEGER,
    modalidade          TEXT,
    srp                 INTEGER NOT NULL DEFAULT 0,  -- registro de preços
    esfera              TEXT,                      -- federal|estadual|municipal|distrital
    orgao_cnpj          TEXT,
    orgao_nome          TEXT,
    unidade_nome        TEXT,
    uf                  TEXT,
    municipio           TEXT,
    municipio_ibge      TEXT,
    ano                 INTEGER,
    sequencial          INTEGER,
    data_publicacao     TEXT,
    data_abertura       TEXT,                      -- início do recebimento de propostas
    data_sessao         TEXT,                      -- fim das propostas / disputa
    situacao            TEXT,
    amparo_legal        TEXT,
    financiamento       TEXT,                      -- ex.: "BID,BNDES"
    financiamento_tipo  TEXT,                      -- internacional|nacional
    link_origem         TEXT,
    link_pncp           TEXT,
    fonte               TEXT NOT NULL DEFAULT 'pncp',  -- pncp|comprasgov|diario|petrobras
    estatal             INTEGER NOT NULL DEFAULT 0,
    atualizado_em       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_lic_valor   ON licitacoes(valor_estimado);
CREATE INDEX IF NOT EXISTS ix_lic_uf      ON licitacoes(uf, municipio);
CREATE INDEX IF NOT EXISTS ix_lic_sessao  ON licitacoes(data_sessao);
CREATE INDEX IF NOT EXISTS ix_lic_esfera  ON licitacoes(esfera);

-- Busca por palavras no objeto, ignorando acentos
CREATE VIRTUAL TABLE IF NOT EXISTS licitacoes_fts USING fts5(
    objeto, informacao, orgao_nome,
    content='licitacoes', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS lic_ai AFTER INSERT ON licitacoes BEGIN
  INSERT INTO licitacoes_fts(rowid, objeto, informacao, orgao_nome)
  VALUES (new.rowid, new.objeto, new.informacao, new.orgao_nome);
END;
CREATE TRIGGER IF NOT EXISTS lic_ad AFTER DELETE ON licitacoes BEGIN
  INSERT INTO licitacoes_fts(licitacoes_fts, rowid, objeto, informacao, orgao_nome)
  VALUES ('delete', old.rowid, old.objeto, old.informacao, old.orgao_nome);
END;
CREATE TRIGGER IF NOT EXISTS lic_au AFTER UPDATE ON licitacoes
WHEN old.objeto IS NOT new.objeto OR old.informacao IS NOT new.informacao OR old.orgao_nome IS NOT new.orgao_nome BEGIN
  INSERT INTO licitacoes_fts(licitacoes_fts, rowid, objeto, informacao, orgao_nome)
  VALUES ('delete', old.rowid, old.objeto, old.informacao, old.orgao_nome);
  INSERT INTO licitacoes_fts(rowid, objeto, informacao, orgao_nome)
  VALUES (new.rowid, new.objeto, new.informacao, new.orgao_nome);
END;

CREATE TABLE IF NOT EXISTS usuarios (
    id         INTEGER PRIMARY KEY,
    usuario    TEXT UNIQUE NOT NULL,
    senha_hash TEXT NOT NULL,
    admin      INTEGER NOT NULL DEFAULT 0,
    criado_em  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS salvos (
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    licitacao_id  TEXT NOT NULL REFERENCES licitacoes(id) ON DELETE CASCADE,
    nota          TEXT,
    salvo_em      TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (usuario_id, licitacao_id)
);

CREATE TABLE IF NOT EXISTS contatos (
    id         INTEGER PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    nome       TEXT NOT NULL,
    whatsapp   TEXT NOT NULL,          -- formato internacional: +5511999998888
    criado_em  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (usuario_id, whatsapp)
);

CREATE TABLE IF NOT EXISTS envios (
    id            INTEGER PRIMARY KEY,
    contato_id    INTEGER REFERENCES contatos(id) ON DELETE SET NULL,
    licitacao_id  TEXT,
    status        TEXT,
    detalhe       TEXT,
    enviado_em    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS coletas (
    id          INTEGER PRIMARY KEY,
    inicio      TEXT NOT NULL DEFAULT (datetime('now')),
    fim         TEXT,
    novas       INTEGER DEFAULT 0,
    atualizadas INTEGER DEFAULT 0,
    erro        TEXT,
    fonte       TEXT NOT NULL DEFAULT 'pncp'
);

-- buscas salvas no servidor, com alerta automático
CREATE TABLE IF NOT EXISTS buscas (
    id           INTEGER PRIMARY KEY,
    usuario_id   INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    nome         TEXT NOT NULL,
    filtros      TEXT NOT NULL,              -- JSON com os filtros da tela
    alerta       INTEGER NOT NULL DEFAULT 0, -- 1 = manda as novidades todo dia
    ultimo_envio TEXT,
    criado_em    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- eventos da agenda com lembretes
CREATE TABLE IF NOT EXISTS eventos (
    id           INTEGER PRIMARY KEY,
    usuario_id   INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    titulo       TEXT NOT NULL,
    descricao    TEXT,
    inicio       TEXT NOT NULL,              -- AAAA-MM-DD HH:MM:SS (horário de Brasília)
    licitacao_id TEXT,
    lembretes    TEXT NOT NULL DEFAULT '[1440,60]',  -- minutos antes (JSON)
    contato_ids  TEXT NOT NULL DEFAULT '[]',         -- contatos de WhatsApp que recebem (JSON)
    avisar_eu    INTEGER NOT NULL DEFAULT 1,
    criado_em    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_evt_inicio ON eventos(inicio);
CREATE TABLE IF NOT EXISTS lembretes_enviados (
    evento_id INTEGER NOT NULL REFERENCES eventos(id) ON DELETE CASCADE,
    minutos   INTEGER NOT NULL,
    enviado_em TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (evento_id, minutos)
);

-- documentos da empresa com validade (certidões etc.)
CREATE TABLE IF NOT EXISTS documentos (
    id           INTEGER PRIMARY KEY,
    usuario_id   INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    nome         TEXT NOT NULL,
    validade     TEXT NOT NULL,              -- AAAA-MM-DD
    observacao   TEXT,
    avisar_dias  INTEGER NOT NULL DEFAULT 15,
    ultimo_aviso TEXT,
    criado_em    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- caixa de notificações dentro do app
CREATE TABLE IF NOT EXISTS notificacoes (
    id         INTEGER PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    titulo     TEXT NOT NULL,
    texto      TEXT,
    link       TEXT,
    lida       INTEGER NOT NULL DEFAULT 0,
    criada_em  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_not_usuario ON notificacoes(usuario_id, lida);

-- dados da empresa para o papel timbrado (um por usuário)
CREATE TABLE IF NOT EXISTS empresa (
    usuario_id INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
    dados      TEXT NOT NULL DEFAULT '{}',
    logo       TEXT,                       -- caminho do arquivo da logo
    atualizado_em TEXT NOT NULL DEFAULT (datetime('now'))
);

-- análises de edital feitas pela IA (compartilhadas entre usuários)
CREATE TABLE IF NOT EXISTS analises (
    licitacao_id TEXT PRIMARY KEY,
    dados        TEXT NOT NULL,
    modelo       TEXT,
    fonte_texto  TEXT,                     -- de onde veio o texto analisado
    criado_em    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- acompanhamento das licitações salvas: última foto do PNCP e o que mudou
CREATE TABLE IF NOT EXISTS acompanhamento (
    licitacao_id  TEXT PRIMARY KEY,
    estado        TEXT NOT NULL,
    verificado_em TEXT
);
CREATE TABLE IF NOT EXISTS acompanhamento_eventos (
    id           INTEGER PRIMARY KEY,
    licitacao_id TEXT NOT NULL,
    tipo         TEXT,
    titulo       TEXT NOT NULL,
    texto        TEXT,
    link         TEXT,
    quando       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_acev_lic ON acompanhamento_eventos(licitacao_id, id);

-- consultas de fornecedor (licitações vencidas e atas) guardadas por algumas horas
CREATE TABLE IF NOT EXISTS fornecedor_cache (
    cnpj       TEXT NOT NULL,
    meses      INTEGER NOT NULL,
    dados      TEXT NOT NULL,
    buscado_em TEXT NOT NULL,
    PRIMARY KEY (cnpj, meses)
);
-- objeto/órgão/cidade das compras do PNCP já consultadas
CREATE TABLE IF NOT EXISTS compras_cache (
    id    TEXT PRIMARY KEY,
    dados TEXT NOT NULL
);

-- CNPJs da empresa (matriz e filiais), conferidos na Receita toda semana
CREATE TABLE IF NOT EXISTS cnpjs (
    id            INTEGER PRIMARY KEY,
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    cnpj          TEXT NOT NULL,
    apelido       TEXT,
    principal     INTEGER NOT NULL DEFAULT 0,
    dados         TEXT,
    situacao      TEXT,
    verificado_em TEXT,
    alterado_em   TEXT,
    mudancas      TEXT,
    erro          TEXT,
    UNIQUE(usuario_id, cnpj)
);

CREATE TABLE IF NOT EXISTS controle (
    chave TEXT PRIMARY KEY,
    valor TEXT
);

-- ---------------------------------------------------------- contratos da empresa
-- "empresa" = CNPJ (só números) de quem cadastrou; usuários com o mesmo CNPJ veem os mesmos contratos
CREATE TABLE IF NOT EXISTS contratos (
    id              INTEGER PRIMARY KEY,
    empresa         TEXT NOT NULL,
    usuario_id      INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    numero          TEXT,
    orgao           TEXT,
    orgao_cnpj      TEXT,
    objeto          TEXT NOT NULL,
    processo        TEXT,
    modalidade      TEXT,
    valor_inicial   REAL NOT NULL DEFAULT 0,
    data_assinatura TEXT,
    vigencia_inicio TEXT,
    vigencia_fim    TEXT,
    status          TEXT NOT NULL DEFAULT 'ativo',     -- ativo, suspenso, encerrado, rescindido
    gestor_nome     TEXT,
    gestor_email    TEXT,
    gestor_telefone TEXT,
    fiscal_nome     TEXT,
    observacoes     TEXT,
    avisar_dias     INTEGER NOT NULL DEFAULT 90,
    licitacao_id    TEXT,
    origem          TEXT NOT NULL DEFAULT 'manual',    -- manual ou comprasgov
    chave_externa   TEXT,
    criado_em       TEXT NOT NULL DEFAULT (datetime('now')),
    atualizado_em   TEXT
);
CREATE INDEX IF NOT EXISTS ix_ctr_empresa ON contratos(empresa);
CREATE UNIQUE INDEX IF NOT EXISTS ix_ctr_externa ON contratos(empresa, chave_externa);

CREATE TABLE IF NOT EXISTS contrato_itens (          -- planilha do contrato
    id             INTEGER PRIMARY KEY,
    contrato_id    INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
    numero         TEXT,
    descricao      TEXT NOT NULL,
    unidade        TEXT,
    quantidade     REAL NOT NULL DEFAULT 0,
    valor_unitario REAL NOT NULL DEFAULT 0,
    qtd_executada  REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_cti_contrato ON contrato_itens(contrato_id);

CREATE TABLE IF NOT EXISTS contrato_aditivos (
    id                INTEGER PRIMARY KEY,
    contrato_id       INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
    numero            TEXT,
    tipo              TEXT NOT NULL DEFAULT 'prazo',   -- prazo, valor, prazo_valor, reequilibrio, apostilamento, outro
    data              TEXT,
    nova_vigencia_fim TEXT,
    valor             REAL NOT NULL DEFAULT 0,         -- acréscimo (+) ou supressão (-)
    descricao         TEXT,
    arquivo           TEXT,
    arquivo_nome      TEXT
);
CREATE INDEX IF NOT EXISTS ix_cta_contrato ON contrato_aditivos(contrato_id);

CREATE TABLE IF NOT EXISTS contrato_registros (       -- e-mails, notificações e documentos
    id             INTEGER PRIMARY KEY,
    contrato_id    INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
    tipo           TEXT NOT NULL,                     -- email, notificacao, documento
    titulo         TEXT NOT NULL,
    data           TEXT,
    de_para        TEXT,
    texto          TEXT,
    prazo_resposta TEXT,
    situacao       TEXT,                              -- pendente, respondida, arquivada
    arquivo        TEXT,
    arquivo_nome   TEXT,
    usuario_id     INTEGER,
    criado_em      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_ctg_contrato ON contrato_registros(contrato_id, tipo);

CREATE TABLE IF NOT EXISTS contrato_financeiro (
    id           INTEGER PRIMARY KEY,
    contrato_id  INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
    tipo         TEXT NOT NULL,                       -- empenho, medicao, nota_fiscal, pagamento
    numero       TEXT,
    data         TEXT,
    competencia  TEXT,
    valor        REAL NOT NULL DEFAULT 0,
    vencimento   TEXT,
    situacao     TEXT,                                -- pendente, paga
    descricao    TEXT,
    arquivo      TEXT,
    arquivo_nome TEXT
);
CREATE INDEX IF NOT EXISTS ix_ctf_contrato ON contrato_financeiro(contrato_id, tipo);

CREATE TABLE IF NOT EXISTS contrato_avisos (           -- marcos já avisados (para não repetir)
    contrato_id INTEGER NOT NULL REFERENCES contratos(id) ON DELETE CASCADE,
    marco       TEXT NOT NULL,
    enviado_em  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (contrato_id, marco)
);

-- ---------------------------------------------------------- itens e resultados (PNCP)
CREATE TABLE IF NOT EXISTS itens (
    licitacao_id   TEXT NOT NULL,
    numero         INTEGER NOT NULL,
    descricao      TEXT NOT NULL,
    quantidade     REAL,
    unidade        TEXT,
    valor_unitario REAL,
    valor_total    REAL,
    tipo           TEXT,                 -- Material ou Serviço
    situacao       TEXT,
    tem_resultado  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (licitacao_id, numero)
);
CREATE VIRTUAL TABLE IF NOT EXISTS itens_fts USING fts5(descricao, content='itens', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS itens_ai AFTER INSERT ON itens BEGIN
  INSERT INTO itens_fts(rowid, descricao) VALUES (new.rowid, new.descricao);
END;
CREATE TRIGGER IF NOT EXISTS itens_ad AFTER DELETE ON itens BEGIN
  INSERT INTO itens_fts(itens_fts, rowid, descricao) VALUES ('delete', old.rowid, old.descricao);
END;
CREATE TRIGGER IF NOT EXISTS itens_au AFTER UPDATE OF descricao ON itens BEGIN
  INSERT INTO itens_fts(itens_fts, rowid, descricao) VALUES ('delete', old.rowid, old.descricao);
  INSERT INTO itens_fts(rowid, descricao) VALUES (new.rowid, new.descricao);
END;

-- resultados ficam guardados mesmo depois que a licitação sai do Spy (histórico de preços)
CREATE TABLE IF NOT EXISTS resultados (
    licitacao_id     TEXT NOT NULL,
    numero_item      INTEGER NOT NULL,
    sequencial       INTEGER NOT NULL,
    descricao        TEXT NOT NULL,
    unidade          TEXT,
    quantidade       REAL,
    valor_unitario   REAL,
    valor_estimado   REAL,                -- valor unitário estimado pelo órgão
    desconto         REAL,
    fornecedor_cnpj  TEXT,
    fornecedor_nome  TEXT,
    porte            TEXT,
    data             TEXT,
    orgao_nome       TEXT,
    uf               TEXT,
    municipio        TEXT,
    segmento         TEXT,
    link             TEXT,
    PRIMARY KEY (licitacao_id, numero_item, sequencial)
);
CREATE INDEX IF NOT EXISTS ix_res_fornecedor ON resultados(fornecedor_cnpj);
CREATE INDEX IF NOT EXISTS ix_res_data ON resultados(data);
CREATE VIRTUAL TABLE IF NOT EXISTS resultados_fts USING fts5(descricao, content='resultados', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS res_ai AFTER INSERT ON resultados BEGIN
  INSERT INTO resultados_fts(rowid, descricao) VALUES (new.rowid, new.descricao);
END;
CREATE TRIGGER IF NOT EXISTS res_ad AFTER DELETE ON resultados BEGIN
  INSERT INTO resultados_fts(resultados_fts, rowid, descricao) VALUES ('delete', old.rowid, old.descricao);
END;

CREATE TABLE IF NOT EXISTS carteira_arquivos (       -- "drive" de cada licitação da carteira
    id            INTEGER PRIMARY KEY,
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    licitacao_id  TEXT NOT NULL,
    pasta         TEXT NOT NULL DEFAULT 'Outros',
    nome          TEXT NOT NULL,
    caminho       TEXT NOT NULL,
    tamanho       INTEGER,
    criado_em     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_carq ON carteira_arquivos(usuario_id, licitacao_id);

CREATE TABLE IF NOT EXISTS boletins (                -- boletim semanal da carteira
    id            INTEGER PRIMARY KEY,
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    semana        TEXT NOT NULL,                     -- segunda-feira, AAAA-MM-DD
    dados         TEXT NOT NULL,
    criado_em     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (usuario_id, semana)
);

CREATE TABLE IF NOT EXISTS checklists (              -- documentos de habilitação já separados, por licitação
    usuario_id    INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    licitacao_id  TEXT NOT NULL,
    marcados      TEXT NOT NULL DEFAULT '[]',
    total         INTEGER NOT NULL DEFAULT 0,
    atualizado_em TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (usuario_id, licitacao_id)
);

CREATE TABLE IF NOT EXISTS perfis (                 -- perfil de interesse (sugestões de licitações)
    usuario_id    INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
    dados         TEXT NOT NULL,
    atualizado_em TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS aceites (                -- prova de que a pessoa aceitou os termos (LGPD)
    id         INTEGER PRIMARY KEY,
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    cnpj       TEXT,
    versao     TEXT NOT NULL,
    ip         TEXT,
    quando     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS pedidos_privacidade (    -- pedidos do titular dos dados (LGPD, art. 18)
    id           INTEGER PRIMARY KEY,
    usuario_id   INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    nome         TEXT,
    email        TEXT,
    tipo         TEXT NOT NULL,
    texto        TEXT,
    criado_em    TEXT NOT NULL DEFAULT (datetime('now')),
    atendido_em  TEXT
);

CREATE TABLE IF NOT EXISTS uasgs (
    codigo     TEXT PRIMARY KEY,
    nome       TEXT,
    uf         TEXT,
    municipio  TEXT
);
"""

GATILHO_TEXTO = ESQUEMA[ESQUEMA.index("CREATE TRIGGER IF NOT EXISTS lic_au"):].split("END;")[0] + "END"

_lock = threading.Lock()
_local = threading.local()   # uma conexão aberta por linha de execução (thread) e por arquivo de banco


class Banco:
    def __init__(self, caminho: str):
        self.caminho = caminho
        with self.conexao() as c:
            c.executescript(ESQUEMA)
            self._migrar(c)
            from .assinaturas import preparar   # venda do Spy: empresas assinantes e cobranças
            preparar(c)
            from . import chat   # chat interno de cada empresa
            chat.preparar(c)

    @staticmethod
    def _migrar(c):
        """Atualiza bancos criados por versões anteriores sem perder dados."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(licitacoes)")}
        novas = "fonte" not in cols or "estatal" not in cols
        if "fonte" not in cols:
            c.execute("ALTER TABLE licitacoes ADD COLUMN fonte TEXT NOT NULL DEFAULT 'pncp'")
        if "estatal" not in cols:
            c.execute("ALTER TABLE licitacoes ADD COLUMN estatal INTEGER NOT NULL DEFAULT 0")
        if "fonte" not in {r[1] for r in c.execute("PRAGMA table_info(coletas)")}:
            c.execute("ALTER TABLE coletas ADD COLUMN fonte TEXT NOT NULL DEFAULT 'pncp'")
        for col, tipo in (("origens", "TEXT"), ("origem_detalhe", "TEXT"), ("origem_fonte", "TEXT"),
                          ("origem_verificada", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE licitacoes ADD COLUMN {col} {tipo}")
                if col == "origens":  # classifica pelo texto o que já está no banco
                    from .recursos import classificar_texto, _juntar
                    for r in c.execute("SELECT id, objeto, informacao, amparo_legal FROM licitacoes").fetchall():
                        o, d = classificar_texto(r[1], r[2], r[3])
                        if o or d:
                            c.execute("UPDATE licitacoes SET origens=?, origem_detalhe=?, origem_fonte='texto' WHERE id=?",
                                      (_juntar(o), ", ".join(d) or None, r[0]))
        if "inserido_em" not in cols:
            c.execute("ALTER TABLE licitacoes ADD COLUMN inserido_em TEXT")
        scols = {r[1] for r in c.execute("PRAGMA table_info(salvos)")}
        for col, tipo in (("etapa", "TEXT NOT NULL DEFAULT 'analisando'"), ("responsavel", "TEXT"), ("atualizado_em", "TEXT"),
                          ("acompanhar", "INTEGER NOT NULL DEFAULT 1")):
            if col not in scols:
                c.execute(f"ALTER TABLE salvos ADD COLUMN {col} {tipo}")
        dcols = {r[1] for r in c.execute("PRAGMA table_info(documentos)")}
        for col in ("arquivo", "arquivo_nome"):
            if col not in dcols:
                c.execute(f"ALTER TABLE documentos ADD COLUMN {col} TEXT")
        ucols = {r[1] for r in c.execute("PRAGMA table_info(usuarios)")}
        for col in ("email", "whatsapp", "nome", "cpf", "cnpj"):
            if col not in ucols:
                c.execute(f"ALTER TABLE usuarios ADD COLUMN {col} TEXT")
        for col, tipo in (("modulos", "TEXT"), ("ativo", "INTEGER NOT NULL DEFAULT 1"), ("ultimo_acesso", "TEXT"),
                          ("trocar_senha", "INTEGER NOT NULL DEFAULT 0"), ("cargo", "TEXT")):
            if col not in ucols:
                c.execute(f"ALTER TABLE usuarios ADD COLUMN {col} {tipo}")
        if "agenda_token" not in ucols:
            c.execute("ALTER TABLE usuarios ADD COLUMN agenda_token TEXT")
        if "certidoes_auto" not in ucols:
            c.execute("ALTER TABLE usuarios ADD COLUMN certidoes_auto INTEGER NOT NULL DEFAULT 1")
        c.execute("UPDATE usuarios SET email=lower(trim(email)) WHERE email IS NOT NULL AND email<>lower(trim(email))")
        try:
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_usu_email ON usuarios(email) WHERE email IS NOT NULL")
        except sqlite3.IntegrityError:
            pass  # e-mails repetidos antigos: o login usa o primeiro
        for col in ("auto_tipo", "situacao", "emitida_em", "codigo", "chave"):
            if col not in dcols:
                c.execute(f"ALTER TABLE documentos ADD COLUMN {col} TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS ix_lic_inserido ON licitacoes(inserido_em)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_lic_origem ON licitacoes(origem_verificada, data_sessao)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_lic_fonte ON licitacoes(fonte)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_lic_estatal ON licitacoes(estatal)")
        if novas:
            # garante o índice de busca íntegro antes de mexer nas linhas
            c.execute("INSERT INTO licitacoes_fts(licitacoes_fts) VALUES('rebuild')")
            from .estatais import eh_estatal
            ids = [r[0] for r in c.execute("SELECT id, orgao_nome FROM licitacoes") if eh_estatal(r[1])]
            c.executemany("UPDATE licitacoes SET estatal=1 WHERE id=?", [(i,) for i in ids])

        if "segmento" not in cols:
            # classifica as licitações que já existem (sem mexer no índice de texto, que não muda)
            c.execute("ALTER TABLE licitacoes ADD COLUMN segmento TEXT")
            from .segmentos import classificar
            gatilho = c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='lic_au'").fetchone()
            c.execute("DROP TRIGGER IF EXISTS lic_au")
            lote = [(classificar(o), i) for i, o in c.execute("SELECT id, objeto FROM licitacoes")]
            c.executemany("UPDATE licitacoes SET segmento=? WHERE id=?", lote)
            if gatilho:
                c.execute(gatilho[0])
        c.execute("CREATE INDEX IF NOT EXISTS ix_lic_segmento ON licitacoes(segmento)")
        for nome, onde in (("ix_usu_cnpj", "usuarios(cnpj)"), ("ix_evt_usuario", "eventos(usuario_id, inicio)"),
                           ("ix_bus_usuario", "buscas(usuario_id)"), ("ix_doc_usuario", "documentos(usuario_id, validade)"),
                           ("ix_sal_licitacao", "salvos(licitacao_id)")):
            c.execute(f"CREATE INDEX IF NOT EXISTS {nome} ON {onde}")
        # o índice de palavras só é refeito quando o texto muda (antes, qualquer atualização refazia)
        g = c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='lic_au'").fetchone()
        if g and "WHEN" not in g[0]:
            c.execute("DROP TRIGGER lic_au")
            c.execute(GATILHO_TEXTO)
        ccols = {r[1] for r in c.execute("PRAGMA table_info(contratos)")}
        for col in ("data_base", "indice_reajuste"):
            if col not in ccols:
                c.execute(f"ALTER TABLE contratos ADD COLUMN {col} TEXT")
        for col in ("itens_ok", "resultados_ok", "itens_tentado", "resultados_tentado", "origem_tentada"):
            if col not in cols:
                c.execute(f"ALTER TABLE licitacoes ADD COLUMN {col} TEXT")
        if "pncp_atualizado" not in cols:
            c.execute("ALTER TABLE licitacoes ADD COLUMN pncp_atualizado TEXT")
        for col in ("consorcio", "consorcio_trecho", "consorcio_fonte"):   # aceita consórcio? (aviso, edital ou IA)
            if col not in cols:
                c.execute(f"ALTER TABLE licitacoes ADD COLUMN {col} TEXT")
        if "consorcio_v2" not in cols:   # a leitura ficou mais rigorosa: refaz o que a 1ª versão tinha gravado
            c.execute("ALTER TABLE licitacoes ADD COLUMN consorcio_v2 INTEGER")
            c.execute("UPDATE licitacoes SET consorcio=NULL, consorcio_trecho=NULL, consorcio_fonte=NULL WHERE consorcio IS NOT NULL")
        ucols = {r[1] for r in c.execute("PRAGMA table_info(usuarios)")}
        for col, tipo in (("totp_segredo", "TEXT"), ("totp_ativo", "INTEGER NOT NULL DEFAULT 0"),
                          ("resumo_diario", "INTEGER NOT NULL DEFAULT 1"),
                          ("boletim_semanal", "INTEGER NOT NULL DEFAULT 1")):
            if col not in ucols:
                c.execute(f"ALTER TABLE usuarios ADD COLUMN {col} {tipo}")

    def _abrir(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.caminho, timeout=30, check_same_thread=False)
        con.row_factory = sqlite3.Row
        for pragma in ("foreign_keys=ON", "busy_timeout=30000", "synchronous=NORMAL", "temp_store=MEMORY",
                       "cache_size=-16000", "mmap_size=268435456"):
            con.execute(f"PRAGMA {pragma}")
        return con

    @contextmanager
    def conexao(self):
        """Conexão reaproveitada por linha de execução (abrir uma nova a cada consulta custava mais que a consulta).
        Blocos dentro de blocos usam a mesma conexão; só o de fora confirma (commit) ou desfaz."""
        loc = _local.__dict__.setdefault("cons", {})
        item = loc.get(self.caminho)
        if item is None:
            item = loc[self.caminho] = [self._abrir(), 0]
        con = item[0]
        item[1] += 1
        try:
            yield con
            if item[1] == 1:
                con.commit()
        except BaseException:
            if item[1] == 1:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            item[1] -= 1

    @contextmanager
    def escrita(self):
        """Uma escrita por vez (o coletor roda em paralelo com a API)."""
        with _lock, self.conexao() as con:
            yield con
