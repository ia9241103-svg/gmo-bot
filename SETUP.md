# GMOコイン 暗号資産FX 自動売買ボット

移動平均クロス（短期SMAが長期SMAを上抜けたら買い、下抜けたら売り）で売買し、損切り・利確・1日の損失上限で守るボットです。Python 3.9以上だけで動きます（追加インストール不要）。

## 1. APIキーを作る

GMOコインの会員ページ → API → APIキー発行。

- 権限は **「取引（注文）」と「口座情報の照会」だけ** にする
- **「出金」「振替」の権限は付けない**
- 可能ならIPアドレス制限をかける

## 2. キーを設定する

Mac / Linux:

```
export GMO_API_KEY=発行したAPIキー
export GMO_API_SECRET=発行したシークレット
```

Windows (PowerShell):

```
$env:GMO_API_KEY="発行したAPIキー"
$env:GMO_API_SECRET="発行したシークレット"
```

キーはコードやconfig.jsonに直接書かないでください。

## 3. まず過去データで検証

```
python3 gmo_fx_bot.py backtest 30
```

直近30日の1時間足で、この設定ならどうだったかを表示します（手数料・レバレッジ手数料は含まない簡易版）。

## 4. お試しモードで動かす

`config.json` の `"dry_run": true` のまま起動します。注文は出ず、売買の記録が `trades.csv` に残ります。

```
python3 gmo_fx_bot.py run
```

止めるときは Ctrl + C。

## 5. 本番（実際に注文）

1. `python3 gmo_fx_bot.py status` で証拠金と建玉が表示されることを確認
2. `config.json` の `"dry_run": false` に変更
3. `size` は最小（BTC_JPYなら0.01）から始める

## 設定項目（config.json）

| 項目 | 意味 |
|---|---|
| symbol | 銘柄（BTC_JPY, ETH_JPY など） |
| size | 1回の注文数量 |
| interval | ローソク足（1min〜1hour） |
| fast_period / slow_period | 短期 / 長期の移動平均の本数 |
| allow_short | 売りから入るか |
| stop_loss_pct / take_profit_pct | 損切り / 利確の幅（%） |
| daily_max_loss_jpy | 1日の損失がこれを超えたら当日の新規注文を停止 |
| poll_seconds | 価格チェック間隔（秒） |
| dry_run | true＝注文を出さない |

## 注意

- ボット起動中は、同じ銘柄を手動で取引しないでください（建玉の把握がずれます）
- 建玉を翌日に持ち越すとレバレッジ手数料がかかります
- 損益表示は概算です。正確な損益はGMOコインの取引履歴で確認してください
- 利益は保証されません。失っても困らない資金で使ってください

## スマホ通知（iPhone / Android 共通）

1. スマホに「ntfy」アプリを入れる
2. アプリで「+」→ 他人に推測されにくい名前（例: `gmo-bot-8f3k2x9q`）を購読
3. `config.json` の `"ntfy_topic"` に同じ名前を書く

起動・新規注文・決済・エラーのたびに通知が届きます。名前を知っている人は通知を読めるので、長くランダムな名前にしてください。

## Androidで動かす（Termux）

1. F-Droid から「Termux」を入れる（Playストア版は古いので非推奨）
2. Termuxで以下を実行

```
pkg install python unzip
termux-setup-storage
cp ~/storage/downloads/gmo_fx_bot.zip ~ && cd ~ && unzip gmo_fx_bot.zip && cd gmo_fx_bot
export GMO_API_KEY=発行したAPIキー
export GMO_API_SECRET=発行したシークレット
termux-wake-lock
python gmo_fx_bot.py run
```

3. 端末の設定でTermuxの「電池の最適化」をオフにする

## ずっと動かす（GitHub Actions・無料・スマホだけで設定可）

GitHubのサーバーが30分ごとにボットを起動します。スマホやPCの電源が切れていても動きます。

### 手順

1. github.com でアカウントを作る
2. 右上「+」→「New repository」。名前は自由、**必ず Private（非公開）** を選んで作成
3. 「Add file」→「Upload files」で `gmo_fx_bot.py` と `config.json` をアップロード →「Commit changes」
4. 「Add file」→「Create new file」。ファイル名に `.github/workflows/bot.yml` と入力し、zip内の同名ファイルの中身を貼り付けて「Commit changes」
5. 「Settings」→「Secrets and variables」→「Actions」→「New repository secret」で3つ登録
   - `GMO_API_KEY` … APIキー
   - `GMO_API_SECRET` … シークレット
   - `NTFY_TOPIC` … ntfyで購読した名前
6. 「Actions」タブ →「GMO FX Bot」→「Run workflow」で手動実行し、緑のチェックになるか確認

以後は自動で動きます。最初は `config.json` の `dry_run` を `true` のままにして数日様子を見て、問題なければ GitHub 上で `config.json` を編集して `false` にします。

### 止めたいとき

「Actions」→「GMO FX Bot」→ 右上「…」→「Disable workflow」。
**建玉は残るので、必要ならGMOコインのアプリで決済してください。**

### 知っておくこと

- 実行は5分ごと（公開リポジトリなので無料）。GitHubが混んでいると数分〜十数分遅れることがあります。急変時の損切りが遅れる可能性があるので、通知はこまめに見てください
- 非公開リポジトリの無料枠（月2,000分）に収まる頻度にしています
- 売買の記録は「Actions」の各実行ログと、スマホ通知で確認できます
- GitHubのサーバーは海外にあるため、もしGMOコインが海外からの接続を受け付けない場合は手動実行の時点でエラーになります。その場合はエラー内容を教えてください
- GitHubのサーバーは毎回IPアドレスが変わるので、APIキーのIP制限は使えません。そのぶん出金権限は絶対に付けないでください

## 常時見張る（VPS・おすすめ）

VPS（レンタルの小さなサーバー）で動かすと、15秒ごとに価格を確認し続けます。止まっても10秒後に自動で再起動します。

1. VPSを契約し、OSは **Ubuntu** を選ぶ（いちばん小さいプランで十分）
2. このフォルダ一式をVPSにアップロードする
3. VPSで次を実行し、APIキーなどを聞かれたら入力する

```
sudo bash vps/setup.sh
```

よく使う操作:

| やりたいこと | コマンド |
|---|---|
| ログを見る | `journalctl -u gmo-fx-bot -f` |
| 止める | `sudo systemctl stop gmo-fx-bot` |
| 再開する | `sudo systemctl start gmo-fx-bot` |
| 設定変更を反映 | config.jsonを編集して `sudo systemctl restart gmo-fx-bot` |

- APIキーは `/etc/gmo-fx-bot.env` に、本人だけが読める形で保存されます
- 日本のVPSならIPアドレスが固定なので、GMOコインのAPIキーにIP制限をかけてください
- VPSを使う場合は、GitHub Actions側は止めてください（二重に売買してしまいます）
- 無料枠の残りは「Settings」→「Billing and plans」で確認できます。手動実行を何度もすると枠を使うので注意

## 損切りの仕組み

- 本番モードでは、エントリーした直後に **GMOコイン側へ損切りの逆指値注文** を出します。ボットが寝ている間も、価格が届いた瞬間にGMOコインのサーバーで決済されます
- 利確と新しい売買サインは、ボットの起動ごと（約5分おき）に確認します
- 仮想取引モードでは、起動の合間に付けた高値・安値まで見て、損切り・利確に届いたかを判定します
