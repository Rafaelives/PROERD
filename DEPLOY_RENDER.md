# Docker, PostgreSQL e Render

O aplicativo agora possui uma imagem Docker para Flask/Gunicorn, um ambiente
local com PostgreSQL 18 e um Blueprint opcional para o Render. SQLite, XLSX,
`.env` e credenciais nao entram na imagem nem no Git.

## 1. Testar localmente com Docker Compose

Instale e inicie o Docker Desktop. Depois, na raiz do projeto:

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Edite `.env`, substitua todos os valores `troque_...` e mantenha
`POSTGRES_PASSWORD` com caracteres seguros para URL, como letras, numeros,
ponto, hifen e sublinhado.

Valide e suba os tres servicos (`db`, `migrate` e `app`):

```bash
docker compose config --quiet
docker compose build --pull
docker compose up -d
docker compose ps
docker compose logs -f app
```

Abra `http://127.0.0.1:8000`. O servico `migrate` copia um snapshot consistente
de `instance/proerd.db` apenas na primeira subida. Nas proximas, ele reconhece
o marcador no PostgreSQL antes de consultar o SQLite e preserva todas as
alteracoes feitas pelo CRUD.
O endpoint `/healthz` somente fica saudavel depois que as tabelas e a carga
inicial estiverem prontas.

Confira o resumo diretamente no PostgreSQL local:

```bash
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT COUNT(*) AS registros, SUM(total_classes) AS turmas, SUM(total_students) AS alunos FROM proerd_records;"'
```

Para parar sem apagar o banco:

```bash
docker compose down
```

Nao remova o volume `postgres_data` se quiser manter os dados locais.

## 2. Criar o Render Postgres antes do Web Service

Como os dados privados nao entram na imagem, a sequencia mais segura e criar e
migrar o banco antes de liberar o Web Service:

1. No Render, escolha **New > Postgres**.
2. Use o mesmo projeto e a mesma regiao em que ficara o Web Service Docker.
3. Para esta base pequena, comece com `basic-256mb`, PostgreSQL 18 e 1 GB.
4. Aguarde o status **Available**.
5. Em **Networking**, permita temporariamente somente o IP publico do seu Mac.
6. Em **Connect**, copie a **External Database URL**.

No macOS com zsh, leia a URL sem grava-la no historico e migre o snapshot local:

```bash
source venv/bin/activate
read -s "DATABASE_URL?Cole a External Database URL: "
export DATABASE_URL
echo
python migrate_sqlite_to_postgres.py
python migrate_sqlite_to_postgres.py --check
unset DATABASE_URL
```

O primeiro comando recusa um destino que ja tenha dados. `--check` e somente
leitura e compara registros, IDs, timestamps, metadados, turmas e alunos. Se o
destino precisar ser substituido, crie um backup antes de usar explicitamente
`--replace`.

Depois da verificacao, remova novamente a regra de acesso externo ao banco.
O Web Service usara apenas a **Internal Database URL**.

## 3. Subir a imagem no Render

Para um Web Service novo:

1. Escolha **New > Web Service** e conecte o repositorio.
2. Em **Language**, selecione **Docker**.
3. Use a mesma regiao do PostgreSQL.
4. Selecione o plano Standard.
5. Mantenha `Dockerfile Path` como `./Dockerfile`.
6. Deixe `Docker Command` vazio; o Render usara o `CMD` da imagem.
7. Configure `Health Check Path` como `/healthz`.
8. Configure as variaveis abaixo e faca o deploy.

```text
DATABASE_URL=<Internal Database URL>
APP_SECRET_KEY=<segredo aleatorio longo>
APP_USERNAME=<usuario de producao>
APP_PASSWORD=<senha forte>
APP_COOKIE_SECURE=1
FLASK_DEBUG=0
```

Se o Web Service atual usa runtime Python, crie outro Web Service com runtime
Docker. O runtime de um servico existente nao pode ser trocado pelo Blueprint.
Valide o novo servico antes de mover dominio ou retirar o antigo.

## 4. Alternativa com Blueprint

O `render.yaml` cria somente o novo Web Service Docker. Ele nao cria um banco
vazio automaticamente: antes de sincroniza-lo, conclua a secao 2 e tenha em
maos a **Internal Database URL** do PostgreSQL ja migrado.

Antes de sincronizar, troque `oregon` se nao for a regiao escolhida. No Render,
escolha **New > Blueprint**, conecte o repositorio e informe `DATABASE_URL`,
`APP_USERNAME` e `APP_PASSWORD` quando solicitado. O deploy automatico
permanece desligado ate a validacao final.

## 5. Validacao final

Depois do deploy:

- abra `/healthz` e confirme `{"status":"ok"}`; antes da migracao ele retorna
  HTTP 503 em vez de aprovar um banco vazio;
- autentique com as credenciais de producao;
- confira indicadores, filtros, ordenacao e paginacao;
- crie, edite e exclua um registro descartavel;
- reinicie e redeploye o Web Service;
- confirme que os dados permanecem no PostgreSQL;
- confira os logs sem publicar URLs ou credenciais;
- crie um export logico inicial no Render.

Com PostgreSQL, o Web Service nao precisa de Persistent Disk para o CRUD.
