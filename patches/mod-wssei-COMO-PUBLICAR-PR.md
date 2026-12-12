# Como publicar o PR no mod-wssei

O material está pronto e **nada foi publicado**. O commit está no patch:

```
patches/mod-wssei-pesquisar-usuario-gerador.patch
```

Ele está no formato `git am` e foi gerado sobre o `master` do
`pengovbr/mod-wssei` no commit `67d45bf` (27/11/2026).

## 1. Preparar a conta e o fork

1. Entre na conta do GitHub que vai assinar o PR.
2. Adicione a chave SSH em **Settings → SSH and GPG keys**.
3. Abra https://github.com/pengovbr/mod-wssei e clique em **Fork**.
4. Clone o **seu fork** (a porta 22 do GitHub é bloqueada nesta rede; use a 443):

```bash
git clone ssh://git@ssh.github.com:443/<sua-conta>/mod-wssei.git
cd mod-wssei
git config user.name "Seu Nome"
git config user.email "seu-email@exemplo"
git checkout -b feat/pesquisa-usuario-gerador
```

## 2. Aplicar o commit

```bash
git am /caminho/para/mcp-sei/patches/mod-wssei-pesquisar-usuario-gerador.patch
```

Se quiser que o commit fique no nome/e-mail da conta nova:

```bash
git commit --amend --reset-author --no-edit
```

## 3. Conferir

```bash
git log -1 --stat
php -l src/dto/MdWsSeiPesquisaProtocoloSolrDTO.php
php -l src/rn/MdWsSeiProcedimentoRN.php
php -l src/versao/v2/MdWsSeiServicosV2.php
```

O `phpcs` e o `rector` exigem `composer install`; já passaram na preparação
(`vendor/bin/phpcs` e `vendor/bin/rector process --dry-run`).

Se o `master` do upstream tiver avançado desde `67d45bf`, atualize antes do push:

```bash
git remote add upstream https://github.com/pengovbr/mod-wssei.git
git fetch upstream
git rebase upstream/master
```

## 4. Push

```bash
git push -u origin feat/pesquisa-usuario-gerador
```

## 5. Abrir o PR

Abra:

```
https://github.com/pengovbr/mod-wssei/compare/master...<sua-conta>:feat/pesquisa-usuario-gerador
```

Use como título e corpo o conteúdo de:

```
patches/mod-wssei-pesquisar-usuario-gerador-PR.md
```

## Observações

- O patch inclui `swagger/wssei.json` e `swagger/wssei.yaml`.
- A variante `patches/mod-wssei-pesquisar-usuario-gerador-2.2.1.patch` é para
  SEI 4.1.x (instalações antigas) e **não** faz parte deste PR.
- Não faça push para o repositório upstream; o PR sai do seu fork.
