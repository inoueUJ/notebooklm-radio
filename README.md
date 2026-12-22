# notebooklm-radio

毎朝、追っている技術ニュースを「自分専用のラジオ番組」として自動生成・配信するツールです。

RSS やサイトマップから新着記事を自動で取得し、Google NotebookLM の「音声の概要（ホスト2名による対談形式）」を作成して Slack / Discord に通知します。GitHub Actions の定期実行（cron）だけで動くため、自前のサーバーやデータベースは一切不要です。

## 概要

気になる技術ブログやサイトを登録しておくだけで、新着記事をピックアップして NotebookLM の対談ラジオ（ポッドキャスト）を自動生成します。朝の通勤時間や作業中など、「記事を読む時間は取れないけれど、耳なら使える」というスキマ時間での情報収集に是非!!!

- **公式ブログは 1 記事 1 本**（`episode: solo`）: 読み応えのある記事は、ほかの記事と混ぜずに 1 本の番組にします。
- **短い更新はまとめて 1 本**（`episode: digest`、既定）: changelog などの細かい更新は、トピックごとに 1 枚の原稿へまとめて、上から順に紹介します。
- **逃したくないフィードは最優先**（`priority: true`）: 新着が多い日でも後回しにせず、遅れても必ず流します。
- **失敗は自動でやり直し**: 取り込めなかった記事や作れなかった音声は、次の回に拾い直します。

音声の言語はデフォルトで日本語に対応しており、NotebookLM がサポートする他の言語に変更することも可能です。

画面付きの詳しいセットアップ手順や設定方法は以下URLで公開しています。

- **導入ガイド**: [Web版 導入ガイド](https://inoueuj.github.io/tech-feed-catalog/guide/)
- **設定ビルダー（Web UI）**: [tech-feed-catalog 設定ビルダー](https://inoueuj.github.io/tech-feed-catalog/)（配信元の選択と `config.yaml` の生成）
- **おすすめフィード一覧**: [tech-feed-catalog](https://github.com/inoueUJ/tech-feed-catalog) ([feeds.json](https://inoueuj.github.io/tech-feed-catalog/feeds.json))

## ⚠️ ご利用前の注意事項

- **公式 API ではありません**: NotebookLM には公式 API が提供されていないため、非公式ライブラリ（[notebooklm-py](https://github.com/teng-lin/notebooklm-py)）を利用してブラウザ操作を自動化しています。Google 側の仕様変更によって動作しなくなる可能性があります。
- **個人利用を前提とした設計**: ご自身の Google アカウントの認証情報（セッション Cookie）を GitHub Actions の Secrets に登録して利用します。認証情報が外部に送信されることはありませんが、第三者に提供するサービスとしての運用は想定していません。
- **定期的な再ログインが必要（これまでの実績で 15〜50 日ごと）**: Google のセッションが切れると動作が停止し、その旨が通知されます。手元で専用スクリプトを実行し、ブラウザから再ログインを行ってください（所要時間は3分程度です）。使うたびに新しくなるログインを次の回へ引き継ぐ機能（任意）もあります。背景と設定は [docs/OPERATIONS.md](docs/OPERATIONS.md) をご参照ください。
- **NotebookLM の利用枠の範囲で動きます**: 音声の生成には、5 時間ごとと週ごとの利用枠があります。無料のプランで作れるのは、5 時間におよそ 3 本です（[実測の報告](https://elephas.app/blog/notebooklm-source-limits)）。`limits.solo` を小さくして始めることをおすすめします。
- **私的利用の範囲でご使用ください**: 生成される音声は各記事の要約です。著作権および各種規約に配慮し、ご自身で聴く範囲にとどめ、ポッドキャスト等での一般公開や再配信は行わないでください。

## 処理の流れ

```mermaid
flowchart LR
    A[GitHub Actions<br/>1日1〜2回の定期実行] --> B[RSS / サイトマップを巡回]
    B --> C{新着記事あり?}
    C -- なし --> D[😪 新着なし通知<br/>（無通知＝障害と判別可能）]
    C -- あり --> E{記事を番組に分ける}
    E -- 公式ブログ --> F[1 記事 1 本]
    E -- 短い更新 --> G[トピックごとに 1 本<br/>※1 枚の原稿にまとめる]
    F --> H[その日のノートブックにソースとして登録し<br/>番組ごとに音声の概要を生成]
    G --> H
    H --> I[🎙️ Slack/Discord に<br/>今日の番組と要点を通知]
    H --> J[state.json を自動コミット<br/>（タイムスタンプ／URL集合による既読管理）]
    J -. 失敗した記事と音声は次の回に .-> B
```

「過去記事が一気に1,000件以上新着扱いになってしまう問題」や「認証失効に気づかず長期間停止してしまう問題」など、開発・運用中に遭遇した課題への対策やアーキテクチャの詳細は、[docs/DESIGN.md](docs/DESIGN.md) および [docs/OPERATIONS.md](docs/OPERATIONS.md) にまとめています。

## ドキュメント一覧

| 目的・知りたいこと | 参照先 |
|---|---|
| スクリーンショット付きで順番に進めたい | [Web版 導入ガイド](https://inoueuj.github.io/tech-feed-catalog/guide/) |
| とりあえず最速でセットアップしたい | [クイックスタート](#クイックスタート) |
| 購読するフィードを選んで設定ファイルを作成したい | [設定ビルダー (Web)](https://inoueuj.github.io/tech-feed-catalog/) |
| 動作確認済みの技術系フィード一覧（70件以上・毎週死活確認） | [tech-feed-catalog](https://github.com/inoueUJ/tech-feed-catalog) ([feeds.json](https://inoueuj.github.io/tech-feed-catalog/feeds.json)) |
| `config.yaml` の全設定項目 | [config.schema.json](config.schema.json) |
| アーキテクチャの背景や設計思想 | [docs/DESIGN.md](docs/DESIGN.md) |
| 認証情報の更新手順・トラブルシューティング事例 | [docs/OPERATIONS.md](docs/OPERATIONS.md) |

## クイックスタート

詳しい手順は [Web版 導入ガイド](https://inoueuj.github.io/tech-feed-catalog/guide/) を見てください。流れだけ書くとこうなります。

1. [設定ビルダー](https://inoueuj.github.io/tech-feed-catalog/) で `config.yaml` と cron の設定を作る
2. 「Use this template」から自分用のリポジトリを作る（`state.json` が自動コミットされるので必ず **Private**）
3. `config.yaml` と `.github/workflows/rss-radio.yml` の cron を書き換えて push（`python radio_batch.py --check-config` で事前に構文チェックできます）
4. 手元で `python3 scripts/setup.py` を1度だけ実行（ログイン・Secrets 登録・初回実行まで自動）

設定項目は `config.yaml` のコメントと [config.schema.json](config.schema.json) に、運用（ログインが切れたときの `python3 scripts/setup.py renew` など）は [docs/OPERATIONS.md](docs/OPERATIONS.md) に、設計の理由は [docs/DESIGN.md](docs/DESIGN.md) にまとめています。

GitHub の定期実行は、混んでいると数時間遅れることがあります。決まった時刻に聴きたい場合は、[朝の見回り](docs/OPERATIONS.md#朝の見回りmorning-tick任意) を有効にしてください。

## サポート

個人が日常的に使うツールとして開発しているため、対応はベストエフォートとなります。Issue や Pull Request によるフィードバックは歓迎しますが、稼働保証や即時対応（SLA）はありませんのでご了承ください。なお、NotebookLM 側の仕様変更が発生した場合は、依存ライブラリ（`notebooklm-py`）の対応を待つ必要があります。

## クレジットとライセンス

- NotebookLM の操作・自動化には、Teng Lin 氏が開発する [notebooklm-py](https://github.com/teng-lin/notebooklm-py) (MIT License) を使用しています。
- 本リポジトリのライセンスは [MIT License](LICENSE) です。
