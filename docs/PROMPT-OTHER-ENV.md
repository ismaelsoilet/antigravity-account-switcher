# Prompt para corrigir outro ambiente

Copie o bloco abaixo para o agente/T3 da outra máquina. Ele é autossuficiente.

---

Você está em uma máquina com o **Antigravity Account Switcher** e possivelmente
com o **T3 Code** usando o provider Antigravity. O objetivo é atualizar para a
versão **v1.8.13** e deixar o cofre de contas, os tokens e o T3 consistentes,
sem repetir o incidente de gasto de cota causado por tokens vencidos e troca de
conta no meio de tasks.

## Contexto do problema

- O cofre guarda perfis de várias contas Google.
- Perfis antigos podem ter access tokens expirados; ao trocar de conta, todas as
  superfícies (IDE, Desktop, CLI, hubs, T3) tentam renovar ao mesmo tempo.
- Isso gera um refresh storm, invalida o cache de prompt e faz a conta nova
  reprocessar contextos de 400–500K tokens, queimando a cota 5h em minutos.
- A versão 1.8.13 corrige: refresh antes da troca, reparo de token entre
  categorias do mesmo perfil, guarda de cota/hubs/T3, botão de cleanup e
  mensagem clara de “login required”.

## Objetivo

1. Atualizar o repositório e a extensão para **v1.8.13**.
2. Recarregar todas as superfícies do Antigravity.
3. Renovar os tokens do cofre; reparar irmãos válidos; identificar perfis que
   precisam de novo login.
4. Garantir que o token do T3 está na conta ativa e válido.
5. Deixar `agy-switch doctor` sem warnings (ou só com avisos esperados).
6. Não trocar de conta no meio de tasks; não usar `--force` sem necessidade.

## Passos

### 1. Atualizar o checkout

```bash
cd ~/antigravity-account-switcher
git fetch --tags
git checkout v1.8.13
git log -1 --oneline
```

### 2. Backup do cofre antes de qualquer remoção

```bash
cp ~/.gemini/antigravity_profiles.json \
   ~/.gemini/antigravity_profiles.json.bak-$(date +%Y%m%d-%H%M%S)
```

### 3. Instalar extensão + CLI

```bash
./install.sh
```

Isso instala a extensão nos diretórios do WSL/Windows/Desktop e o `agy-switch`
em `~/.local/bin`. **Não instale só o VSIX**: a interface usa a CLI para o
refresh e a checagem de cota antes da troca.

### 4. Recarregar as superfícies

- WSL: Command Palette → `Developer: Reload Window`.
- Windows: feche e reabra a IDE do Antigravity (o reload sozinho pode não
  substituir o extension host do Windows).
- Confirme que a página da extensão mostra **Version 1.8.13** e o dashboard
  mostra **v1.8.13**.

### 5. Renovar e diagnosticar

```bash
agy-switch refresh
agy-switch doctor
agy-switch quota --all
```

- `refresh`: renova tokens expirados; se uma categoria estiver válida, repara as
  irmãs. Se o refresh token foi rejeitado, imprime
  `login required (refresh token expired)`.
- `doctor`: esperado `(none)` em warnings. Se houver `stale surface`, reinicie a
  superfície indicada. Se houver `orphan hub`, rode `agy-switch cleanup --yes`.
- `quota --all`: mostra a cota de cada conta sem trocar de conta.

### 6. Perfis que precisam de novo login

Para cada conta que o `refresh`/`quota --all` marcar como
`login required (refresh token expired)`:

1. Confirme que **não é a conta ativa**.
2. Remova o perfil antigo (o backup do passo 2 já foi feito):
   ```bash
   agy-switch delete <label-ou-email>
   ```
3. Abra o dashboard → **Add account** (ou o fluxo de login do Antigravity) e
   entre com essa conta.
4. Salve o perfil novamente (`Save current` ou `agy-switch save`).
5. Rode `agy-switch refresh <email>` e `agy-switch quota --all` para confirmar.

Não remova a conta ativa. Não apague o backup.

### 7. T3 Code

O switcher grava o token do T3 em
`~/.t3/userdata/providers/antigravity/<hash>/antigravity-acp/antigravity-oauth-token`
e reinicia o provider ACP após uma troca.

Verifique:

```bash
find ~/.t3/userdata/providers/antigravity -name antigravity-oauth-token -type f \
  -exec python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); t=d.get("token",{}); print(sys.argv[1], d.get("id_token_email"), t.get("expiry"))' {} \;
```

O e-mail e a expiry devem bater com a conta ativa. Se o log do T3 reclamar de
projeto ausente:

```bash
T3_PROVIDER=$(find ~/.t3/userdata/providers/antigravity -maxdepth 1 -mindepth 1 -type d | head -1)
mkdir -p "$T3_PROVIDER/config/projects"
cp ~/.gemini/config/projects/default-cli-project.json "$T3_PROVIDER/config/projects/"
```

### 8. Verificação final

```bash
agy-switch current
agy-switch doctor
agy-switch quota --all
```

Critérios de aceite:

- [ ] `agy-switch --version` = `agy-switch 1.8.13`.
- [ ] Dashboard e página da extensão mostram `1.8.13`.
- [ ] Conta ativa é a esperada; token standalone e CLI válidos.
- [ ] Token do T3 tem o mesmo e-mail e expiry da conta ativa.
- [ ] `doctor` sem warnings (ou só `login required` de perfis que você optou por
      não re-logar).
- [ ] `quota --all` mostra a cota de todas as contas sem 401.
- [ ] Nenhum `orphan hub`; superfícies antigas reiniciadas.

## Regras de segurança

- **Não troque de conta com tasks ou threads Antigravity do T3 rodando.** Pare
  tudo primeiro; o guard da 1.8.13 avisa, mas `--force` ignora.
- **Não use `--force`** para contornar cota baixa (<10%) ou hubs rodando, a não
  ser que você tenha certeza de que as tasks pararam.
- **Não faça commit de segredos.** O cliente OAuth é descoberto do binário
  `agy` ou de `AGY_OAUTH_CLIENT_SECRET`; nunca hardcode `GOCSPX-...`.
- **Não delete a conta ativa** nem o backup do cofre.
- **Não retome conversas de 400–500K** depois de trocar de conta; comece uma
  conversa nova.
- Se o Google rejeitar o refresh token, o perfil precisa de login; não fique
  tentando `refresh` em loop.

## Resultado esperado

O ambiente fica com a extensão/CLI 1.8.13, tokens frescos na conta ativa, T3
sincronizado, perfis inválidos removidos para novo login e o doctor limpo. A
partir daí, a troca pelo dashboard faz refresh + checagem de cota antes de
gravar o perfil, e o gasto de cota deixa de ser causado por token vencido.
