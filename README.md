# Obsidian MCP

Obsidian の Vault を MCP クライアントから検索・読み書きできます。

- Vault と同じ Windows・macOS・Linux の PC から使う場合は、[手元の Vault を使う](#手元の-vault-を使う) に進みます。
- ChatGPT・Claude・Gemini の Web アプリなど、別のマシンから使う場合は、[リモートから接続する](#リモートから接続する) に進みます。
- VS Code の GitHub Copilot Chat では、[ローカル接続](#github-copilot-chat-vs-code)と[リモート接続](#github-copilot-chat-vs-code-のリモート接続)を選べます。

## Windows・iPhone・iPad と同じ Vault を使う構成

3 端末の Obsidian に [Self-hosted LiveSync](https://community.obsidian.md/plugins/obsidian-livesync) を入れ、自宅の CouchDB に接続します。サーバー側は `compose.livesync.yaml` で CouchDB と [LiveSync CLI](https://github.com/vrtmrz/obsidian-livesync/blob/main/src/apps/cli/README.md) を動かし、`/home/watariku/memory` を双方向同期します。MCP の読み書き先も `/home/watariku/memory` です。Obsidian Sync の契約は不要です。

CouchDB は `127.0.0.1:15984` で待ち受けます。端末からの HTTPS 接続には `sudo tailscale serve --bg --https=8458 http://127.0.0.1:15984` を使います。Tailscale Serve が表示する HTTPS URL を使い、各端末では既存の同期への参加を選んで、サーバーのノートを取得します。データベース名は `memory` です。サーバー側の接続設定と初回同期前のバックアップは `.livesync-state/` にあります。 [LiveSync のセットアップ手順](https://github.com/vrtmrz/obsidian-livesync/blob/main/docs/quick_setup.md)

ChatGPT、Claude、Gemini の Web アプリからは公開 HTTPS 経由で接続できます。Vault と同じ PC では Antigravity CLI、Gemini CLI、Claude Code からローカル接続できます。Codex はローカルとリモートの両方に対応します。 [Codex の MCP 設定](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## 手元の Vault を使う

Vault と同じ PC に Git と uv を用意し、Obsidian で使っている Vault フォルダーの絶対パスを控えます。初回起動時に uv が Python 3.14 と `requirements.txt` の依存関係を用意します。このローカル接続には Docker や GitHub OAuth の設定は不要です。

### Windows（PowerShell）

Git と uv が未導入の場合は `winget` でインストールし、PowerShell を開き直します。

~~~powershell
winget install --id Git.Git -e
winget install --id astral-sh.uv -e
~~~

~~~powershell
git --version
uv --version
git clone https://github.com/piku-2/Obsidian-MCP.git "$HOME\Obsidian-MCP"
Set-Location "$HOME\Obsidian-MCP"
uv run --no-project --python 3.14 --with-requirements requirements.txt python server.py --help
~~~

### macOS・Linux（ターミナル）

macOS で Git が未導入の場合は `xcode-select --install` を実行します。Linux ではディストリビューションのパッケージマネージャーで Git を入れます（Ubuntu・Debian は `sudo apt install git`、Fedora は `sudo dnf install git`、Arch Linux は `sudo pacman -S --needed git`）。uv は公式インストーラーを使うか、Homebrew を使っている場合は `brew install uv` で入れます。インストール後はターミナルを開き直します。 [uv のインストール手順](https://docs.astral.sh/uv/getting-started/installation/)

~~~sh
git --version
uv --version
git clone https://github.com/piku-2/Obsidian-MCP.git "$HOME/Obsidian-MCP"
cd "$HOME/Obsidian-MCP"
uv run --no-project --python 3.14 --with-requirements requirements.txt python server.py --help
~~~

### MCP クライアントに登録する

`--help` で `--stdio VAULT` が表示されたら、クライアントに `stdio` サーバーとして登録します。クライアントが必要なときに起動します。`requirements.txt`、`server.py`、Vault には実際の絶対パスを指定します。

**Windows** の `command` と `args` の設定例です。JSON では `\` を `\\` と記述します。

~~~json
{
  "command": "uv",
  "args": [
    "run", "--no-project", "--python", "3.14",
    "--with-requirements", "C:\\Users\\alice\\Obsidian-MCP\\requirements.txt",
    "python", "C:\\Users\\alice\\Obsidian-MCP\\server.py",
    "--stdio", "C:\\Users\\alice\\Documents\\My Vault"
  ]
}
~~~

**macOS・Linux** の設定例です。macOS ではホームフォルダーが通常 `/Users/ユーザー名` になります。

~~~json
{
  "command": "uv",
  "args": [
    "run", "--no-project", "--python", "3.14",
    "--with-requirements", "/home/alice/Obsidian-MCP/requirements.txt",
    "python", "/home/alice/Obsidian-MCP/server.py",
    "--stdio", "/home/alice/Documents/My Vault"
  ]
}
~~~

クライアントが `uv` を見つけられない場合は、Windows なら `(Get-Command uv).Source`、macOS・Linux なら `command -v uv` で確認した実行ファイルの絶対パスを `command` に指定します。

接続したら、既存ノートの題名で `search` を試してください。`fetch` が返す Obsidian リンクには Vault のフォルダー名を使います。Obsidian に登録した名前が異なる場合は、クライアントの環境変数 `OBSIDIAN_VAULT_NAME` で指定できます。

### GitHub Copilot Chat (VS Code)

Copilot を使う PC に、上の手順で uv と Obsidian MCP を用意します。個人用の `~/.copilot/mcp-config.json`（`COPILOT_HOME` を設定している場合は `$COPILOT_HOME/mcp-config.json`）に次の設定を追加します。既に `mcpServers` がある場合は、その中に `obsidian` を追加します。 [VS Code の MCP 設定](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#portable-configuration)

~~~json
{
  "mcpServers": {
    "obsidian": {
      "type": "stdio",
      "command": "uv",
      "args": [
        "run", "--no-project", "--python", "3.14",
        "--with-requirements", "/home/alice/Obsidian-MCP/requirements.txt",
        "python", "/home/alice/Obsidian-MCP/server.py",
        "--stdio", "/home/alice/Documents/My Vault"
      ],
      "tools": ["*"]
    }
  }
}
~~~

`args` のパスは実際の絶対パスに差し替えます。Windows では上の Windows 用 `command` と `args` を使います。VS Code の Copilot Chat で `Chat: Open Customizations` → **MCP Servers** を開き、`obsidian` を有効にします。エージェントセッションで「Obsidian の `search` で『既存ノートの題名』を検索して」と入力して確認します。

### Antigravity CLI・Gemini CLI・Claude Code

利用するクライアントのコマンドを実行し、起動後に `/mcp`（Gemini CLI では `/mcp list`）で `obsidian` を確認します。別の端末では `uv`、リポジトリ、同期済み Vault のパスをその端末の絶対パスに置き換えてください。

~~~sh
# Antigravity CLI
agy mcp add --type stdio obsidian -- /usr/bin/uv run --no-project --python 3.14 \
  --with-requirements /opt/obsidian-mcp/requirements.txt \
  python /opt/obsidian-mcp/server.py --stdio /home/watariku/memory

# Gemini CLI
gemini mcp add --scope user --transport stdio obsidian /usr/bin/uv run -- --no-project --python 3.14 \
  --with-requirements /opt/obsidian-mcp/requirements.txt \
  python /opt/obsidian-mcp/server.py --stdio /home/watariku/memory

# Claude Code
claude mcp add --scope user --transport stdio obsidian -- /usr/bin/uv run --no-project --python 3.14 \
  --with-requirements /opt/obsidian-mcp/requirements.txt \
  python /opt/obsidian-mcp/server.py --stdio /home/watariku/memory
~~~

[Antigravity CLI の MCP 設定](https://antigravity.google/docs/cli/mcp/) · [Gemini CLI の MCP 設定](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md) · [Claude Code の MCP 設定](https://code.claude.com/docs/en/mcp)

## リモートから接続する

リモート接続は Streamable HTTP を使い、GitHub OAuth で設定済みの本人アカウントだけに許可します。HTTP モードは GitHub OAuth App の認証情報が空なら起動を停止します。以下は自宅の Arch Linux で、ノートを `/home/watariku/memory` に置く構成です。

### 既存の HTTPS プロキシがある場合

下記の GitHub OAuth と `.env` の設定を済ませ、リポジトリ直下から uv で起動します。HTTPS プロキシの転送先は `http://127.0.0.1:8000` です。`PUBLIC_BASE_URL` にはクライアントが使う HTTPS オリジンを設定し、GitHub OAuth のコールバックと MCP のメタデータも同じホストを使います。

~~~sh
VAULT_PATH=/home/watariku/memory FASTMCP_HOME="$PWD/oauth-state" \
  uv run --no-project --with-requirements requirements.txt --env-file .env \
  python server.py --host 127.0.0.1
~~~

Tailscale 内の同期用アドレスは端末の LiveSync に使います。ChatGPT や Claude のクラウドからは、外部から届く MCP 用 HTTPS エンドポイントか、クライアントが対応する専用トンネルを使います。

このサーバーでは同じ uv 起動を `systemd/obsidian-mcp.service` に登録できます。`systemctl --user enable --now /opt/obsidian-mcp/systemd/obsidian-mcp.service` で起動し、`systemctl --user status obsidian-mcp.service` で状態を確認します。ログアウト後も動かす場合は `sudo loginctl enable-linger "$(id -un)"` を実行します。

## 1. Arch Linux で準備する

この実装を既存の ~/obsidian-mcp に取り込んでから実行します。添付の Git パッチを使う場合は、そのパッチをサーバーに転送し、先に git apply --check で確認してから git apply で適用します。ZIP を使う場合は別フォルダーに展開し、既存ファイルと比較して取り込みます。

次のコマンドは、Docker と Docker Compose が未導入なら導入し、Docker を起動します。既に稼働している場合は docker info と docker compose version で動作を確認してください。以降は Docker を利用できるサーバーユーザーで実行します。標準の Docker ソケットへの接続権限にはホストの管理者相当の権限があるため、自分で管理するアカウントに限って付与してください。

~~~sh
sudo pacman -S --needed docker docker-compose
sudo systemctl enable --now docker.service
docker info
docker compose version
~~~

Vault が新規の場合だけ install -d -m 0700 /home/watariku/memory で作ります。既存の Vault は Git 管理の外に置き、所有権・アクセス権を維持し、MCP_UID と MCP_GID に指定するユーザーで必要な読み書きができるか先に確認します。MCP が作るファイルとディレクトリは原則そのユーザー専用です。

~~~sh
sudo install -d -m 0700 -o "$(id -u)" -g "$(id -g)" \
  /opt/obsidian-mcp-state /home/watariku/memory-backups
cd ~/obsidian-mcp
(umask 077; cp -n .env.example .env)
id -u
id -g
openssl rand -hex 32
~~~

公開用ドメインの A/AAAA をサーバーへ向け、TCP 80 と 443 を Caddy に届けます。動的 IP の場合は DDNS を利用できます。自宅回線が CGNAT 配下で外部から到達できない場合は、公開 HTTPS を提供する既存のリバースプロキシやトンネルが必要です。その場合も GitHub と MCP の OAuth URL には同じ公開ホスト名を使います。同梱の Caddy 構成は 80/443 を直接利用できる場合向けです。アプリ本体の 8000 番はホストへ公開されません。[Caddy の HTTPS 設定](https://caddyserver.com/docs/automatic-https)

## 2. GitHub OAuth と .env を設定する

1. GitHub の設定から [OAuth App](https://github.com/settings/developers) を新規作成します。Homepage URL は https://memory.example.net、Authorization callback URL は https://memory.example.net/auth/callback とし、実際のドメインに置き換えます。発行された Client ID と Client Secret を控えます。
2. curl -fsS https://api.github.com/users/自分のユーザー名 で表示される JSON の数値 id を確認します。
3. .env の MCP_UID / MCP_GID、MCP_DOMAIN / PUBLIC_BASE_URL、GITHUB_OWNER_ID、GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET、MCP_SIGNING_KEY を設定します。MCP_SIGNING_KEY は前節の openssl の出力を入れます。秘密情報の保存先は .env です。ノート、バックアップ、OAuth 状態はリポジトリの外に置きます。
4. `MCP_CLIENT_REDIRECT_URIS` には MCP クライアントの OAuth コールバックを JSON 配列で指定します。`.env.example` には ChatGPT、Claude、Gemini Apps、VS Code の GitHub Copilot Chat 用のコールバックを記載しています。Gemini Apps は自動登録時に本番・sandbox・test のコールバック計 6 件をまとめて送信するため、既存の `.env` では 6 件すべてを追加してください。個別のコールバック URL に絞る場合は、クライアントが登録時に送る URL をすべて指定します。GitHub 側に登録するコールバックは手順 1 の `/auth/callback` です。 [OpenAI の OAuth 仕様](https://developers.openai.com/plugins/build/auth) · [Claude の接続手順](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Gemini Apps の OAuth 仕様](https://developers.google.com/connected-apps/mcp/oauth)

~~~sh
docker compose config --quiet
docker compose build mcp
docker compose run --rm --no-deps mcp python -m unittest discover -s tests -v
docker compose up -d
docker compose logs --tail=100 mcp https
~~~

設定を変えた後は、Docker 構成なら `docker compose up -d --force-recreate mcp`、systemd 構成なら `systemctl --user restart obsidian-mcp.service` を実行します。OAuth 設定ファイルを共有する場合は `.env.example` を使います。`docker compose config` の通常出力には秘密値が含まれ得るため、確認時は `--quiet` を使ってください。

## 3. MCP クライアントからリモート接続する

モバイル回線など自宅の外から、証明書と認証を確認します。

~~~sh
BASE=https://memory.example.net
curl -si -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "$BASE/mcp"
curl -fsS "$BASE/.well-known/oauth-protected-resource/mcp"
curl -fsS "$BASE/.well-known/oauth-authorization-server"
~~~

/mcp が 401 を返し、WWW-Authenticate に protected resource の URL が出ることを確認します。2 個のメタデータ URL は JSON を返します。resource が公開 URL の /mcp で終わり、OAuth のメタデータに S256 と registration_endpoint があることを確認します。

- **ChatGPT Web / PC** — Plugins → ＋ → Add custom MCP server で公開 URL の /mcp と OAuth を選びます。クライアント登録は DCR（自動登録）を使います。GitHub OAuth App の Client ID / Secret はサーバーの .env に設定済みなので、ChatGPT 側の静的クライアント資格情報は空欄にします。追加・インストール後、新しい会話でプラグインを選び、ツールの初回実行時に自分の GitHub アカウントで認可します。書き込みを含む Custom MCP は、Business または Enterprise/Edu の ChatGPT Web が対象です。Pro では読み取り・取得に制限されます。ワークスペース制限も確認してください。[OpenAI の接続手順と対応範囲](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)
- **Claude Web / Desktop / モバイル** — Claude Web の Customize → Connectors → Add からカスタムコネクタを追加し、公開 `/mcp` URL を登録します。認証方式は OAuth、クライアントは Automatic registration (DCR) を選びます。Connect を押して本人の GitHub アカウントで認可します。同じ Claude アカウントの Desktop や iOS / Android でも会話からコネクタを選べます。 [Claude の接続手順](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Claude での利用方法](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities)
- **Gemini Web / モバイル** — Gemini Web の Settings → Connected Apps → Custom apps で公開 `/mcp` URL を追加し、Next から本人の GitHub アカウントで認可します。OAuth クライアントは自動登録されます。追加後は Web またはモバイルの会話で `@` から選択できます。Google の現行要件は米国内の 18 歳以上、個人 Google アカウント、履歴オン、英語です。 [Gemini Apps の接続手順と利用条件](https://support.google.com/gemini/answer/17209137?hl=en)
- **その他の MCP クライアント** — Streamable HTTP と OAuth 2.1（PKCE・DCR）対応のクライアントを使い、公開 URL の /mcp を指定します。そのクライアントのコールバック URL を許可リストに追加してください。Obsidian アプリで直接使う場合の端末間同期は別途設定します。

### GitHub Copilot Chat (VS Code) のリモート接続

1. 既存のサーバーでは `.env` の `MCP_CLIENT_REDIRECT_URIS` の配列に `"http://127.0.0.1:*"`、`"https://vscode.dev/redirect"`、`"https://insiders.vscode.dev/redirect"` を追加し、MCP サーバーを再起動します。`127.0.0.1` は Copilot が動作する端末上のコールバック用で、ポートは接続時に変わることがあります。 [VS Code の OAuth 登録実装](https://github.com/microsoft/vscode/blob/main/src/vs/base/common/oauth.ts)
2. Copilot の個人用 `mcp-config.json` の `mcpServers` に次の `obsidian-remote` を追加し、`url` を実際の HTTPS エンドポイントに置き換えます。 [VS Code の HTTP サーバー設定](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#portable-configuration)

~~~json
{
  "mcpServers": {
    "obsidian-remote": {
      "type": "http",
      "url": "https://memory.example.net/mcp",
      "tools": ["*"]
    }
  }
}
~~~

3. `Chat: Open Customizations` → **MCP Servers** で `obsidian-remote` を有効にし、メニューの **Authenticate** から認証します。ブラウザーでサーバーの同意画面を確認し、`.env` の `GITHUB_OWNER_ID` に対応する GitHub アカウントで認可します。Copilot は OAuth クライアントを自動登録します。接続後はエージェントセッションで `search` を試します。 [VS Code の MCP サーバー管理](https://code.visualstudio.com/docs/agents/run/manage-mcp-servers)

OAuth のクライアント資格情報は Copilot 側では空欄にします。再接続時にクライアント ID の入力を求められる場合は、サーバーの `.env` の反映状況と `POST /register` のログを確認してください。

### 最初の接続確認

最初は検証用の一時ノートだけを使います。

1. write_note で mcp-check/接続確認.md を作成し、search と fetch で読みます。
2. fetch が返す revision を使い、append_note、move_note の順に実行します。変更のたびに新しい revision を使います。
3. trash_note の trash_id を控え、restore_note で元に戻します。
4. 下の手順で保護ノートを作成し、追記が成功すること、上書き・移動・削除が拒否されることを確認します。
5. 自分以外の GitHub アカウントを使った検証では、認証後も /mcp のツールを呼び出せないことを確認します。

## 4. ノート操作と保護

| ツール | 操作 |
| --- | --- |
| search | ファイル名と本文を大文字小文字を区別せず部分一致で検索。 `include_snippets: true` で本文の一致箇所を最大160文字返します |
| fetch | 相対パスで本文、revision、保護状態を取得。 `metadata_only: true` で本文を省略できます。 `offset`（先頭は0）と `max_chars`（最大4000文字）で範囲を指定し、続きは `next_offset` から取得できます |
| write_note | 相対パスで新規作成。既存ノートの上書きには revision が必要 |
| append_note | revision を指定して段落を追記。保護ノートにも使用可能 |
| move_note | revision を指定して移動・改名。移動先の既存ファイルは拒否 |
| trash_note | revision を指定してゴミ箱に移動し、trash_id を返す |
| restore_note | trash_id で元のパスへ復元。元のパスが使用中なら拒否 |

保護するノートには、Vault の所有者が Obsidian またはサーバー上で次のプロパティを設定します。設定する場所は Vault 内の任意の .md です。訂正時は日付、訂正する元の記録、正しい内容を新しい段落に追記します。

~~~markdown
---
type: fact
policy: append-only
---

- ここに確認済みの事実を書く。
~~~

MCP で保護ノートを上書き・移動・削除すると拒否されます。新規の保護設定も所有者の直接操作で行います。追記後は元のバイト列が保たれます。保護の適用範囲は MCP 経由の操作です。ファイルに直接書き込めるユーザーは保護プロパティを編集できます。

ツールで扱うのは UTF-8 の Markdown（1 ファイル 1 MiB まで）です。.obsidian 内では Markdown のみ扱えます。絶対パス、親フォルダー参照、リンク、内部管理ディレクトリは拒否されます。新規作成・移動先の親フォルダーは必要に応じて作成されます。移動後に Obsidian の WikiLink や相対リンクを更新してください。同じ Vault でファイルを直接編集する場合は、MCP 書き込みと時間を分けてください。MCP とバックアップ同士はロックを共有しますが、直接編集するアプリはそのロックに参加しません。Vault へ書き込める OS ユーザーも信頼境界に含まれます。

## 5. バックアップと定期実行

添付、.obsidian 設定、MCP ゴミ箱を含む日次スナップショットを作成します。Git 管理情報・リンク・特殊ファイルは対象外です。成功したバックアップの後に、このジョブが命名した 30 日より古いアーカイブを整理します。別ディスクへ保存する場合は .env の MCP_BACKUP_DIR にその絶対パスを設定し、MCP_UID / MCP_GID で読み書きできるようにします。

~~~sh
docker compose run --rm --no-deps backup
install -d ~/.config/systemd/user
install -m 0644 systemd/obsidian-memory-backup.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now obsidian-memory-backup.timer
systemctl --user list-timers obsidian-memory-backup.timer
~~~

タイマーは JST 毎日 03:30 です。ログアウト中も動かす場合は sudo loginctl enable-linger "$(id -un)" を設定します。systemd のサービスは /opt/obsidian-mcp を指定しています。別の場所にチェックアウトした場合はサービスの WorkingDirectory を変更してください。実行結果は journalctl --user -u obsidian-memory-backup.service で確認できます。

### アーカイブからの復旧

先に空の検証先へ展開し、内容を確認します。次の例では /home/watariku/memory-backups のアーカイブを使い、現在の Vault をコンテナにマウントせずに復旧確認します。

~~~sh
BACKUPS=/home/watariku/memory-backups
ARCHIVE=memory-YYYYMMDDTHHMMSSZ-XXXXXXXX.tar.gz
CHECK_DIR=$(mktemp -d)
IMAGE=$(docker compose images -q mcp)
test -n "$IMAGE" && docker run --rm --network none --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$BACKUPS,target=/backups,readonly" \
  --mount "type=bind,source=$CHECK_DIR,target=/check" \
  "$IMAGE" python backup.py restore "/backups/$ARCHIVE" /check/restored
ls -la "$CHECK_DIR/restored"
~~~

本番へ反映する場合は MCP と直接編集するクライアントを停止し、現在の Vault を別の場所に保存してから、確認済みの復旧ファイルを反映します。MCP が必要とするアクセス権を確認してから再起動します。
## 記憶検索 `recall` の並行検証

`MCP_RECALL_DB` にSQLiteの絶対パスを設定したMCPサーバーで `recall` を利用できます。VaultのMarkdownを別の検証用ディレクトリに複製し、`System/MCP/Recall seed.md` の参照先7件を同じ相対パスで配置します。取り込みは出典と引用の一意性を照合し、登録した原文の版をSQLiteに保存します。DBとアーカイブの保存先にはVaultとリポジトリの外を指定します。

```sh
uv run --no-project --with-requirements requirements.txt python recall_store.py \
  --db /path/to/preview.sqlite ingest /path/to/vault-copy --seed /path/to/Recall-seed.md

MCP_RECALL_DB=/path/to/preview.sqlite \
  uv run --no-project --with-requirements requirements.txt python server.py --stdio /path/to/vault-copy
```

Hermesにはこのstdioコマンドを検証用の別名で登録できます。HTTPで試す場合は、別のHTTPS接続先とその接続先用のOAuth設定で検証インスタンスを起動し、ChatGPTに検証用として追加します。コンテナではSQLiteを読み取り専用でマウントし、コンテナ側のパスを `MCP_RECALL_DB` に設定します。

`recall` で現在の記録、履歴、引用を検索できます。過去の状態を調べるときは `as_of`、その時点までに知られていた根拠を調べるときは `known_on` を指定します。日付形式は `YYYY-MM-DD` です。検索文の月日から年が一意に決まる場合は `resolved_date` を返し、複数年に候補がある場合は `candidate_dates` を添えて `ambiguous` を返します。現在の状態を裏付ける構造化記録が見つからない場合は、話題・状態・日付が分かる原文を探します。根拠の全文は `fetch` の `version:<version_id>` または `evidence:<evidence_id>` で取得できます。構造化記録の根拠は `start_byte`／`end_byte` を保持し、原文一致（`raw_matches`）の evidence にも同じ区間が付きます。アーカイブの正確なバイト区間は `fetch` の `version:<version_id>:<start>:<end>` で取得でき、`max_excerpt_chars` で抜粋が切られていても同じ箇所へ再到達できます。

別名、検索語、登録済みの項目で候補を絞り込みます。言い換えの検索を有効にするには、実行環境に `sentence-transformers` を用意し、端末上に保存済みの多言語モデルのディレクトリを `MCP_RECALL_EMBEDDING_MODEL` に指定します。

原文と履歴を保存・復元するには、次の管理コマンドを使います。

```sh
uv run --no-project --with-requirements requirements.txt python recall_store.py \
  --db /path/to/preview.sqlite export /path/to/recall.jsonl
uv run --no-project --with-requirements requirements.txt python recall_store.py \
  --db /path/to/restored.sqlite restore /path/to/recall.jsonl
```

### 本番の Markdown 同期

`obsidian-recall-sync.timer` が4分ごとに稼働中の Compose の `mcp` で同期します。MCP と同じ Vault、UID、ロックを使い、`/oauth/recall.sqlite` に原文の変更だけを反映し、同じディレクトリの `index.json` に Vault の索引を生成します。既存の構造化記憶を追加・更新する処理は `ingest --seed` です。

```sh
install -m 0644 systemd/obsidian-recall-sync.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now obsidian-recall-sync.timer
systemctl --user start obsidian-recall-sync.service
systemctl --user list-timers obsidian-recall-sync.timer obsidian-memory-backup.timer
journalctl --user -u obsidian-recall-sync.service -n 30 --no-pager
```

systemd は同じサービスの重複起動を抑止し、停止中に逃した実行をタイマー復帰時に補います。SQLite の書き込みトランザクションが手動取り込みとの並行更新も直列化します。異常終了した場合は次の4分枠で再試行します。サービスのログには `scanned_notes` と `scan_errors` が出ます。失敗行には相対パス、例外の型、理由が出ます。ログには個人ノートのファイル名が含まれます。

リンク、特殊ファイル、内部管理パスを走査対象から除外します。UTF-8、1 MiB 以下の Markdown を取り込みます。読み取りエラーや走査中の変更を検出した場合は、正常に読めた更新を保存し、見つからなかったパスの削除判定を次回に延期します。LiveSync は MCP のロックを共有しないため、走査中の変更はファイルとディレクトリの状態で検出します。

同一内容の移動先を一意に識別できると、移動前の原文 ID を引き継ぎます。移動と内容変更が同じ走査間隔に起きた場合や同一内容の移動先が複数ある場合は、新しい出典として登録されることがあります。原文検索は現在のパスと版を使い、構造化記憶の引用は登録時の版を参照し続けます。

### SQLite のバックアップと復旧

日次バックアップでは Vault のアーカイブ作成後に SQLite のオンラインバックアップ API を使い、同じバックアップ先へ権限 `0600` の `recall-*.sqlite` を保存します。SQLite の整合性と外部キーを検査してから確定ファイル名へリネームします。最新の作成に成功した後、30日より古い SQLite スナップショットを整理します。稼働 DB は `DELETE` ジャーナルモードを使います。オンラインバックアップ API は WAL を使う DB のコミット済み変更も取得できます。

障害時は `systemctl --user start obsidian-recall-sync.service` で再試行できます。DB を復旧する場合は、スナップショットを空の検証ディレクトリにコピーし、次のコマンドで `integrity_check` が `ok`、`foreign_key_check` の結果が空であることと、構造化記憶の件数を確認します。

```sh
sqlite3 -readonly /path/to/verified-copy.sqlite \
  'PRAGMA integrity_check; PRAGMA foreign_key_check; SELECT count(*) FROM claims;'
```

本番復旧では、タイマーと同期サービスを止めてから `docker compose stop mcp` で接続を閉じます。バックアップサービスの実行中は完了を待ちます。現在の DB と、存在する場合は同名の `-journal`、`-wal`、`-shm` をまとめて Vault 外の保全先に退避します。検証済みのコピーを MCP と同じ UID/GID、モード `0600` で `/opt/obsidian-mcp-state/recall.sqlite` に配置します。 `docker compose up -d --no-deps mcp`、手動同期、タイマー起動の順に行い、ログと `recall` を確認します。スナップショット以後に作成された構造化記憶や原文の中間版は退避した DB から確認できます。

DB のサイズ、原文の版数、使用ページと空きページは以下で確認できます。原文の履歴は DB 内に保持します。

```sh
du -h /opt/obsidian-mcp-state/recall.sqlite
sqlite3 -readonly /opt/obsidian-mcp-state/recall.sqlite \
  'PRAGMA page_count; PRAGMA page_size; PRAGMA freelist_count;
   SELECT count(*) AS versions, sum(length(body)) AS markdown_bytes FROM source_versions;
   SELECT count(*) AS claims FROM claims;'
```

## 生成索引 `index`

`recall` とは別に、Vault の構造を低コストで確認するための索引を生成します。`index.py` が Markdown を走査し、コレクション、各ノートの `path`・`title`・`headings`・`links`、解決できない wikilink（`dangling_links`）、`MEMORY.md` のルートのうち実在しない参照（`stale_routes`）を JSON にまとめます。DB と同じディレクトリへ `index.json` を原子的に書き出し、`obsidian-recall-sync.timer` の同期時に併せて更新します。

```sh
uv run --no-project --with-requirements requirements.txt python index.py build /path/to/vault --out /path/to/index.json
```

MCPサーバーは、`MCP_INDEX_PATH`、または `MCP_RECALL_DB` と同じディレクトリの `index.json` を読む読み取り専用ツール `index(query, collection, limit)` を公開します。無指定なら `generated_at`・`collections`・`totals`・`dangling_links`・`stale_routes` を返し、`query` は `path`・`title`・`headings` の部分一致、`collection` はパスの前方一致で絞り込みます。コードブロックとインラインコード内の `[[...]]` はリンクとして扱わず、表のセルで `\|` とエスケープされた目標の末尾の `\` は除去します。
