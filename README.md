# Spy — licitações de todo o Brasil

Site + API que pesquisam licitações de todo o Brasil, com lista de licitações salvas, contatos de WhatsApp e login de administrador.

## Como colocar no ar (VPS)

1. Contrate uma VPS com **Ubuntu** (1 GB de RAM já basta).
2. Envie esta pasta para a VPS (pelo painel do provedor ou com `scp`).
3. Na VPS, dentro da pasta, rode:

   ```
   sudo bash instalar.sh
   ```

4. O instalador pergunta o domínio (pode deixar vazio) e no final mostra o **endereço, o usuário e a senha** do administrador.
5. Abra `https://SEU-DOMINIO` (ou `http://IP-DA-VPS`) e entre com o usuário e a senha. A documentação técnica da API fica em `/docs`.

> Para usar um domínio, aponte antes um registro **A** do domínio para o IP da VPS. O cadeado (HTTPS) é colocado automaticamente.

## De onde vêm as licitações

Do **PNCP** (Portal Nacional de Contratações Públicas), fonte oficial obrigatória pela Lei 14.133. A cada 3 horas o Radar baixa todas as licitações com propostas abertas e guarda num banco próprio. Isso é necessário porque a API do PNCP não tem busca por texto nem por valor; aqui a busca é local e rápida.

## Endpoints principais

| O quê | Como |
|---|---|
| Login | `POST /auth/login` `{"usuario": "...", "senha": "..."}` → devolve o `token` |
| Pesquisar | `GET /licitacoes?q=merenda escolar&valor_min=50000&uf=SP&uf=MG` |
| Opções dos filtros | `GET /licitacoes/opcoes` |
| Detalhe | `GET /licitacoes/{id}` |
| Arquivos do edital | `GET /licitacoes/{id}/edital` → links para baixar |
| Enviar por WhatsApp | `POST /licitacoes/{id}/enviar` `{"contato_ids": [1, 2]}` |
| Salvos | `GET /salvos`, `POST /salvos` `{"licitacao_id": "..."}`, `DELETE /salvos/{id}` |
| Contatos | `GET /contatos`, `POST /contatos` `{"nome": "...", "whatsapp": "+351 912 345 678"}`, `DELETE /contatos/{id}` |
| Coletar agora | `POST /admin/coletar` |
| Usuários | `GET/POST /admin/usuarios`, `DELETE /admin/usuarios/{id}` |

Todas as rotas (menos login) pedem o cabeçalho `Authorization: Bearer SEU_TOKEN`.

### Filtros da pesquisa

| Filtro | Exemplo | Observação |
|---|---|---|
| `q` | `merenda -carne` / `"material de limpeza"` | Palavras do objeto, sem ligar para acento. `-` exclui, aspas = frase exata |
| `valor_min`, `valor_max` | `50000` | Valor estimado em R$ |
| `esfera` | `municipal` | federal, estadual, municipal, distrital (pode repetir) |
| `uf` | `SP` | Pode repetir: `uf=SP&uf=RJ` |
| `municipio` / `municipio_ibge` | `Campinas` / `3509502` | |
| `modalidade` | `6` | 6 pregão eletrônico, 4 concorrência eletrônica, 8 dispensa… (veja `/licitacoes/opcoes`) |
| `srp` | `true` | Só registro de preços (`false` = só sem registro) |
| `financiamento` | `BID` | BID, BIRD, CAF, BNDES, NDB, FONPLATA, AFD, KfW ou `qualquer` |
| `financiamento_tipo` | `internacional` | internacional ou nacional |
| `abertura_de`, `abertura_ate` | `2027-01-10` | Período da data de abertura/sessão |
| `orgao` | `prefeitura de campinas` ou CNPJ | |
| `somente_abertas` | `false` | Por padrão esconde as que já aconteceram |
| `ordem` | `-valor` | sessao, -sessao, valor, -valor, publicacao, relevancia |
| `pagina`, `por_pagina` | `2`, `50` | Até 100 por página |

## Regras importantes

- **Data de abertura** = data em que termina o envio de propostas no PNCP (quando a disputa acontece).
- **Salvos se apagam sozinhos** quando essa data passa (verificação a cada 15 minutos).
- **Financiamento** é detectado no texto da licitação (objeto, informações complementares e fundamento legal). Licitações com fundamento no art. 1º, § 3º da Lei 14.133 (recursos de organismo internacional) entram como `internacional` mesmo sem citar o banco.
- **WhatsApp**: aceita números de qualquer país. Sem DDI, assume Brasil.

## WhatsApp: dois modos

1. **Sem configurar nada** – `POST /licitacoes/{id}/enviar` devolve um link `wa.me` para cada contato, com a mensagem pronta. É só clicar e enviar.
2. **Envio automático** – crie um app na Meta (WhatsApp Cloud API) e preencha `WHATSAPP_TOKEN` e `WHATSAPP_PHONE_ID` no arquivo `.env`. Para mandar para quem nunca falou com o número do Radar, a Meta exige um **modelo de mensagem aprovado**: crie um com 4 variáveis ({{1}} objeto, {{2}} órgão, {{3}} data, {{4}} link) e coloque o nome dele em `WHATSAPP_TEMPLATE`. Depois rode `docker compose up -d`.

## Manutenção

```
docker compose logs -f api      # ver o que está acontecendo
docker compose restart api      # reiniciar
docker compose up -d --build    # aplicar uma nova versão
```

O banco fica no volume `dados` do Docker. Para backup: `docker compose cp api:/data/radar.db ./backup.db`.

## Testes

```
python3 -m unittest discover tests
```


## Recursos do app

- **Busca** em PNCP, Compras.gov.br, diários oficiais e Petrobras, com exportação para Excel.
- **Funil**: Analisando → Vou participar → Proposta enviada → Ganhei/Perdi/Desisti, com anotações e responsável.
- **Agenda**: eventos com lembretes (na hora, 15 min, 1 h, 3 h, 1 dia, 2 dias, 1 semana), aberturas das licitações do funil
  e vencimento de documentos. Exporta para Google Agenda ou arquivo .ics.
- **Alertas**: buscas salvas mandam as novidades todo dia às 7h (HORA_RESUMO).
- **Documentos**: certidões com validade e aviso antes de vencer.
- **Avisos**: sino de notificações no app; WhatsApp automático se a API da Meta estiver configurada
  (senão, o aviso traz o botão "Toque para enviar"); e-mail se o SMTP estiver configurado.
- **App no celular** (Android e iPhone): abra o site e use "Instalar app" / "Adicionar à Tela de Início".
- **Backup** diário automático em /data/backups (últimos 7). A cópia completa (dados dos clientes + arquivos) é conferida todo dia
  e vai para um armazenamento S3 configurado em Administração › Cópia de segurança. Para voltar uma cópia, com o Spy parado
  (`docker compose stop api`): `docker compose run --rm -v /root/copia.zip:/tmp/copia.zip:ro api python -m radar.copia restaurar /tmp/copia.zip --trocar`.
  O banco atual fica guardado com outro nome. As chaves dos serviços (Asaas, IA, e-mail) precisam ser coladas de novo.
- **Vigia da coleta**: avisa o dono quando uma fonte para. `/saude/coletas` responde 503 nessa hora, para um monitor externo.
- **Vendas por período**: por dia, semana e mês, na aba Vendas.
- **Análise do edital com IA**: botão "Analisar com IA" lê o edital do PNCP (PDF, Word ou ZIP) e resume objeto, datas,
  habilitação, declarações exigidas e pontos de atenção. Precisa de ANTHROPIC_API_KEY no .env.
- **Declarações no papel timbrado**: cadastre a empresa e a logo em "Empresa e declarações"; em cada licitação o botão
  "Declarações" gera um Word com as declarações (já marcadas conforme a análise da IA).
- **Certidões**: anexe o arquivo de cada certidão, veja a validade e baixe todas as válidas num ZIP.

## Contratos, cadastro e certidões automáticas

- **Login pelo e-mail.** Cada usuário tem nome, e-mail, CPF e o CNPJ da empresa. Quem tem o mesmo CNPJ vê os mesmos contratos.
- **Contratos** (menu Contratos): vigentes, a expirar (prazo escolhido), vencidos e encerrados. Cada contrato tem planilha
  (cole do Excel), aditivos (atualizam vigência e valor), financeiro (empenho, medição, nota fiscal, pagamento), e-mails,
  notificações com prazo de resposta e documentos. "Importar do governo" traz do Compras.gov.br os contratos federais
  em que o CNPJ é o fornecedor. Avisos automáticos de vencimento (120, 90, 60, 30, 15, 7, 3, 1 e 0 dias), de prazos de
  notificação e de notas fiscais vencidas.
- **Certidões automáticas**: com o token da Infosimples (Administração › Integrações), o Spy emite CND Federal, FGTS e
  CNDT pelo CNPJ e renova sozinho antes de vencer, guardando o arquivo em Certidões e documentos.

## Usuários e módulos

Em Administração, cada usuário tem módulos liberados (Licitações, IA, Contratos, Agenda, Certidões, Empresa e
declarações, Contatos). O servidor bloqueia o que não foi liberado. Usuários podem ser bloqueados sem perder dados;
quem recebe senha provisória escolhe a própria senha no primeiro acesso.
