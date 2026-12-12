# feat(pesquisa): filtro por usuário gerador em `/processo/pesquisar`

## Contexto

A tela **Pesquisar → Documentos** do SEI permite filtrar por até três usuários
geradores. No core, esses campos são `PesquisaProtocoloSolrDTO::IdUsuarioGerador1..3`,
e a consulta ao Solr recebe `(id_usu_ger:X OR id_usu_ger:Y OR id_usu_ger:Z)`.

A rota `GET /api/v2/processo/pesquisar` não expõe esses campos. Em bases grandes,
quem precisa listar ou contar documentos de um usuário em um período longo tem de
baixar todos os resultados e filtrar no cliente — o que gera respostas de vários
MB e pode terminar em 504.

## Solução

Adiciona três parâmetros **opcionais** à rota, espelhando a tela web:

| Parâmetro | Tipo | Descrição |
|---|---|---|
| `idUsuarioGerador1` | inteiro | id do 1º usuário gerador |
| `idUsuarioGerador2` | inteiro | id do 2º usuário gerador |
| `idUsuarioGerador3` | inteiro | id do 3º usuário gerador |

Implementação:

- `src/dto/MdWsSeiPesquisaProtocoloSolrDTO.php`: declara os três atributos.
- `src/versao/v2/MdWsSeiServicosV2.php`: lê os parâmetros e valida com
  `FILTER_VALIDATE_INT` antes de preencher o DTO.
- `src/rn/MdWsSeiProcedimentoRN.php`: em `montaConsultaSolr`, acrescenta
  `(id_usu_ger:X OR ...)` ao `$partialfields`, com cast `(int)`.
- `swagger/wssei.json` e `swagger/wssei.yaml`: documentam os parâmetros.

Sem os parâmetros, a consulta é exatamente a mesma de hoje. O filtro é combinado
com os demais por `AND`, como na tela web.

## Como testar

1. Escolha um período e um usuário que tenha documentos.
2. Compare o `total` da API com o total da tela web (Pesquisar → Documentos,
   Usuário Gerador + Data entre).
3. Repita com dois ou três usuários: o total deve ser a união.
4. Chame sem os parâmetros e confirme que o resultado não mudou.

Exemplo:

```bash
curl -s "$SEI_URL/processo/pesquisar?limit=10&start=0&dataInicio=01/11/2026&dataFim=30/11/2026&staTipoData=0&idUsuarioGerador1=123" \
  -H "token: $TOKEN"
```

## Segurança

Os ids são validados com `FILTER_VALIDATE_INT` na rota e convertidos com `(int)`
na RN. Um valor com sintaxe de consulta é descartado ou neutralizado; nenhum
texto livre entra na query do Solr.

## Verificação

- `php -l` nos arquivos alterados: ok.
- `vendor/bin/phpcs` (PSR12 + PHPCompatibility + security audit): ok.
- `vendor/bin/rector process --dry-run`: ok.
- Patch aplicado com `git apply --check` contra `master` e `v3.0.6`.

## Observação

Não incluí bump de versão nem entrada de changelog: fica a critério do release.
