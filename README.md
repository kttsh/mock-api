# poc-mock（試験用のモック API）

MuleSoft の実機検証で、社内の Mule runtime（VM-A）の試験用アプリと API プロキシが呼ぶモック API である。
Azure 上の RHEL 9（VM-B）で動く。役割は二つある。

1. 呼び出し先の業務システムの代わり。処理が遅い相手（`/slow/orders`）、まとめて登録する相手（`/bulk/registrations`）、
   受注照会の API（`/orders/v1`）を演じ、指示どおりに障害を起こす。
2. 試験の測定器。受けた呼び出しをすべて SQLite に記録する。欠落、二重、順序の乱れ、同時実行の重なりは、この記録で判定する。

仕様は要件書（`mock-api-requirements.md`、2026-12-20 版）と、全パスの OpenAPI（[spec/mock-api.yaml](spec/mock-api.yaml)）にある。
両者が食い違うときは要件書を正とし、ここの「決め打ちした点」に書いた。

## ファイル構成

```text
README.md                 このファイル
pyproject.toml            パッケージの定義と pytest の設定
requirements.in           本番で直接入れるライブラリ（版なし）
requirements.txt          本番で入れるライブラリの版
requirements-dev.in       試験で使うライブラリ（版なし）
requirements-dev.txt      試験で使うライブラリの版
src/poc_mock/
  __main__.py             python -m poc_mock で uvicorn を 1 プロセスで起動する
  main.py                 FastAPI のアプリとパス
  middleware.py           記録、障害の注入、X-Mock-* ヘッダー（すべての呼び出しの前後で動く）
  faults.py               障害の注入
  store.py                SQLite への書き込み役と読み出し
  stats.py                今の run の集計
  data.py                 受注データの生成（種を固定）
  models.py               要求と応答の型、検査
  state.py                プロセスで 1 つだけ持つ状態（今の run、設定など）
  config.py               環境変数から読む設定と定数
  util.py                 時刻の書式、JSON の測定、エラーの本文
spec/
  mock-api.yaml           このモックの全パスの OpenAPI
deploy/
  install.sh              VM-B で root が実行する（何度実行しても同じ結果になる）
  poc-mock.service        systemd のユニット
  poc-mock.env.example    設定の例（/etc/poc-mock/poc-mock.env に置く）
  firewalld.sh            PORT/tcp を開け、送信元を ALLOW_SOURCES に絞る
  offline-install.md      pip の取得が社内プロキシで止まるときの手順
tests/                    pytest の試験（受け入れ試験 T-1〜T-15 を含む）
  shim/fastapi/           FastAPI が入っていない環境で試験するための代わり（本物があれば使わない）
tools/
  smoke.sh                curl だけで主なパスを 1 回ずつ呼ぶ
  lock-requirements.sh    依存まで含めて版を固定し直す（PyPI につながる場所で実行する）
```

## 使い方

### 手元で動かす

Python 3.11 以上が要る。

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
PYTHONPATH=src DATA_DIR=./data PORT=8080 .venv/bin/python -m poc_mock
curl http://localhost:8080/health
```

### 試験

```bash
.venv/bin/python -m pytest
```

待ち時間のかかる試験は、`/admin/config` で `slowDelayMs` などを小さくしてから呼ぶ。全体で 15 秒ほどかかる。
`tests/test_server.py` は `python -m poc_mock` を別のプロセスで起動し、本物の uvicorn で確かめる。
受け入れ試験（要件書の 9 章）と試験の対応は次のとおり。

| ID | 試験 |
|---|---|
| T-1 | `test_orders.py::test_list_*` |
| T-2 | `test_orders.py::test_get_order_*` |
| T-3 | `test_orders.py::test_same_seed_same_data`、`test_generated_data_rules` |
| T-4 | `test_slow_orders.py::test_sequential_calls_have_no_overlap`、`test_two_concurrent_calls_overlap_once` |
| T-5 | `test_slow_orders.py::test_duplicate_receipt_is_counted`、`test_smaller_seq_is_out_of_order_but_duplicates_are_not` |
| T-6 | `test_slow_orders.py::test_poison_is_rejected_unless_accept_poison` |
| T-7 | `test_bulk.py::test_bulk_created_then_duplicate`、`test_bulk_too_many_rows`、`test_bulk_rejected_and_invalid_rows` |
| T-8 | `test_faults.py::test_error_fault_expires_automatically` |
| T-9 | `test_faults.py::test_hang_is_not_counted_as_inflight` |
| T-10 | `test_faults.py::test_flaky_fails_about_half` |
| T-11 | `test_faults.py::test_ratelimit_rejects_over_rps` |
| T-12 | `test_orders.py::test_post_probe_*` |
| T-13 | `test_admin.py::test_reset_changes_run_and_keeps_old_records` |
| T-14 | `test_bulk.py::test_import_report_roundtrip` |
| T-15 | `test_admin.py::test_stats_match_sqlite` |

ほかに、SIGTERM で記録を書き込んでから終わること、hang の最中に相手が切ったときの記録、起動し直した後も前の run の記録が読めること、
50 万件の記録がある run の集計が 1 秒以内に返ること（`test_server.py`）を確かめている。

### VM-B に置く

リポジトリを VM-B に置き、root で実行する。

```bash
sudo HTTPS_PROXY=http://<プロキシ>:<ポート> PIP_CERT=/etc/pki/tls/certs/ca-bundle.crt deploy/install.sh
sudo vi /etc/poc-mock/poc-mock.env      # 初回は ALLOW_SOURCES を実際の IP に直す
sudo deploy/install.sh                  # 直したらもう一度（firewalld の設定を合わせ直す）
```

`install.sh` は次を行う。python3.11 を入れ、ユーザー `pocmock` を作り、`/opt/poc-mock`（プログラムと venv）、
`/var/lib/poc-mock`（SQLite）、`/etc/poc-mock/poc-mock.env`（設定。あれば残す）を置き、SELinux のラベルを付け直し、
`poc-mock.service` を有効にして起動し直し、`firewalld.sh` で送信元を絞り、`/health` が 200 になるのを待つ。
pip の取得が社内プロキシで止まるときは [deploy/offline-install.md](deploy/offline-install.md) を見る。

置いた後の確かめ（要件書の D-1〜D-5）:

```bash
sudo deploy/install.sh && sudo deploy/install.sh   # D-1 2 回実行しても失敗しない
systemctl status poc-mock                          # D-2 active。再起動の後も上がる（enable 済み）
curl http://<VM-B>:8080/health                     # D-3 VM-A から 200。許可していない送信元からは届かない
journalctl -u poc-mock -f                          # ログ
tools/smoke.sh http://<VM-B>:8080                  # 主なパスを 1 回ずつ（run を切り替えるので試験の最中には使わない）
```

D-4（サービスを再起動しても前の run の記録が残る）は `GET /admin/events?runId=<前の run>` で、
D-5（性能）は試験ツールの `poc-test run mock-selftest` で確かめる。

## 設定

環境変数で渡す。VM-B では `/etc/poc-mock/poc-mock.env` に書き、systemd が読む。

| 変数 | 既定 | 中身 |
|---|---|---|
| `PORT` | `8080` | 待ち受けのポート |
| `HOST` | `0.0.0.0` | 待ち受けのアドレス |
| `MOCK_SEED` | `20261220` | 受注データと flaky の乱数の種 |
| `DATA_DIR` | `/var/lib/poc-mock` | SQLite のファイル `poc-mock.sqlite3` を置くディレクトリ |
| `ACCESS_LOG` | `false` | uvicorn のアクセスログ。負荷の邪魔になるので既定は切る |
| `LOG_LEVEL` | `info` | ログの細かさ（`critical`、`error`、`warning`、`info`、`debug`） |
| `ALLOW_SOURCES` | なし | `firewalld.sh` だけが読む。PORT に届いてよい送信元の IP か CIDR をカンマで区切る |

`POST /admin/config` で変える設定（`POST /admin/reset` の `keepFaults` が false なら既定に戻る）:

| 項目 | 既定 | 中身 |
|---|---|---|
| `slowDelayMs` | `200` | `/slow/orders` の 1 件の処理時間 |
| `bulkDelayMs` | `50` | `/bulk/registrations` の 1 回の処理時間 |
| `acceptPoison` | `false` | true なら `/slow/orders` は poison のデータも処理する |

## パスの一覧

細かい形は [spec/mock-api.yaml](spec/mock-api.yaml) にある。

| メソッドとパス | 動き | 記録 |
|---|---|---|
| `GET /orders/v1/orders` | 受注の一覧。from、to、siteCode、status、limit（1〜500、既定 50）、offset で絞る | する |
| `GET /orders/v1/orders/{orderId}` | 受注 1 件 | する |
| `GET /orders/v1/orders/{orderId}/lines` | 受注の明細 | する |
| `POST /orders/v1/orders` | 試験用。1 MB までの JSON を受け、バイト数、深さ、いちばん長い文字列の長さを返す（201） | する |
| `POST /slow/orders` | 1 件ずつしか処理できない相手。重なりは 409、二重と順序の乱れを数える | する |
| `POST /bulk/registrations` | 1〜100 行をまとめて登録する。行ごとに created、duplicate、rejected、invalid | する |
| `POST /bulk/import-reports` | Mule の Batch Job の集計を受け取る（201） | する |
| `POST /admin/reset` | run を切り替える。`{"runId": "...", "keepFaults": false}` | しない |
| `POST /admin/fault` | 障害を注入する（error、hang、slow、flaky、ratelimit、none） | しない |
| `GET /admin/fault` | 効いている障害の一覧 | しない |
| `DELETE /admin/fault?target=<パス>` | 障害を解く。target を省くとすべて | しない |
| `POST /admin/config` | 設定を変える | しない |
| `GET /admin/stats` | 今の run の集計 | しない |
| `GET /admin/timeline?path=<パス>&bucketSec=1` | 区切りごとの呼び出し数と応答コード別の数 | しない |
| `GET /admin/events?path=<パス>&runId=<名前>&format=csv` | 記録そのもの（csv か json）。少しずつ流して返す | しない |
| `GET /admin/import-reports?runId=<名前>` | 受け取った Batch Job の集計 | しない |
| `GET /health` | 死活確認 | しない |

すべての応答にヘッダー `X-Mock-Run-Id`（今の runId）と `X-Mock-Seq`（起動からの通し番号）を付ける。

## 記録

`$DATA_DIR/poc-mock.sqlite3`（WAL モード）に次の表を持つ。時刻は UTC の epoch ミリ秒で持ち、API で返すときに日本時間（`+09:00`）にする。

| 表 | 中身 |
|---|---|
| `requests` | 受けた呼び出し 1 件ずつ。`/admin/events` の項目と同じ並び（列名は snake_case） |
| `registrations` | runId と regKey ごとに、最初の importId、最初に登録した時刻、受けた回数 |
| `import_reports` | 受け取った Batch Job の集計（本文は受けたまま） |
| `faults` | 注入した障害。対象、種類、設定値、始めた時刻、解いた時刻 |

書き込みは 1 本のスレッドにまとめ、0.5 秒か 500 件ごとにコミットする。呼び出しの応答は書き込みを待たない。
`/admin/timeline`、`/admin/events`、`/admin/import-reports` は、それまでの分を書き込んでから読む。

## 決め打ちした点

要件書に書いていないか、解釈で迷った点である。迷ったときは単純なほうを選んだ。

置き場所と作り

1. 置き場所はリポジトリの直下にした（担当者の指示）。要件書の `30-poc/common/mock-backend/` の中身にあたる。
   Python のコードは要件書の `app/` ではなく `src/poc_mock/`（src レイアウト）に置いた。
   モジュールは要件書の 6 つ（main、faults、store、stats、data、models）に、middleware、state、config、util を足した。
2. `spec/orders-api.yaml`（demo-sample-data の受注照会 API の仕様）は受け取っていない。受注照会の形（Order、OrderList、OrderLine、エラーの形）は
   `spec/mock-api.yaml` に従った。受け取ったら `spec/` に写し、食い違いがないか確かめる。
3. `spec/mock-api.yaml` は FastAPI から書き出さず、受け取った手書きのものを置いた。各パスは Request だけを受け取って自分で検査するので、
   FastAPI が作る OpenAPI では中身がほとんど空になるためである。同じ理由で `/docs` と `/openapi.json` も出さない。
4. pydantic はコードから直接使わず、検査は `models.py` に書いた。400 と日本語の説明を返すためである（pydantic は FastAPI の依存として入る）。
   FastAPI から使うのは FastAPI クラスとパスの登録だけで、Request や Response は FastAPI が下に使う Starlette のものを使う。
5. 試験の HTTP クライアントは httpx ではなく httpx2 にした。Starlette 1.x（FastAPI の TestClient の中身）が httpx2 を使い、httpx を非推奨にしているためである。
6. 送信元 IP は TCP の相手のまま記録する（uvicorn の proxy_headers を切った）。X-Forwarded-For は別の列に残す。
7. 末尾に / が付いたパス（`/slow/orders/` など）は転送せず 404 にする。

エラーの形

8. エラーの本文は、`/orders/v1` の下では `{"code", "message"}`、それ以外では `{"error": {"code", "message"}}` にした（mock-api.yaml のとおり）。404 と 405 も同じ形にする。
9. code は次のとおり。`INVALID_PARAMETER`（受注照会の条件や orderId が正しくない）、`INVALID_JSON`（`POST /orders/v1/orders` の本文が JSON でない）、
   `NOT_FOUND`、`METHOD_NOT_ALLOWED`、`PAYLOAD_TOO_LARGE`、`INVALID`（`/orders/v1` の外の 400）、`CONCURRENT`、`TOO_MANY_ROWS`、
   `FAULT_INJECTED`、`FAULT_HANG`、`FAULT_RATELIMIT`、`INTERNAL_ERROR`（モックの中の想定外のエラー。500 で返して記録する）。
10. `/admin` の本文に知らない項目があれば 400 にする（打ち間違いに気づくため）。

受注照会

11. 受注番号は受注日の順に、年ごとの連番にした（`SO-2026-000001` から、`SO-2027-000001` から）。
12. 得意先 40 社の名前は「サンプル、テスト、見本、模擬、架空」と「精機、工業、商事、電機、物産、化学、製作所、産業」の組み合わせで、
    「株式会社」を前と後に交互に付ける。コードは `C-10001`〜`C-10040`。
13. 品目は製品（`PRD-`、単位は台）30 と部品（`PRT-`、単位は個）30。状態の割合は 受付 20、引当済み 20、出荷済み 25、請求済み 25、取消 10。
    希望納期は受注日の 7〜30 日後。数量は製品 1〜5、部品 1〜50。
14. 日付の条件は `YYYY-MM-DD` の形だけを受け付ける。from が to より後なら 0 件を返す（400 にしない）。同じ条件を 2 回書いたら後のほうを使い、知らない条件は無視する。
15. 1 MB は 1,048,576 バイトとした。

JSON の測り方

16. NaN と Infinity は JSON ではないとして断る。入れ子が深すぎて Python が読めない本文（およそ 1,000 段より深いもの）も JSON でないとして 400 にする。記録には残るが、深さは null になる。
17. 深さと長さは `POST /orders/v1/orders` だけでなく、JSON の本文があるすべての記録に入れる（mock-api.yaml の CSV の例に合わせた）。
    `/admin/stats` の `maxDepthSeen` と `maxStringLengthSeen` は `POST /orders/v1/orders` の分だけを見る。

`/slow/orders`

18. receiptId は空でない文字列、seq は 1 以上の整数（`1.0` や `true` は不可）とする。poison は真偽値の true のときだけ poison と見なす。
19. 順序の判定に使う「処理した seq の最大値」には、二重のものも含める。
20. firstAt と lastAt は、応答コードによらず受けた時刻の最初と最後である。処理時間の集計には 400 と 409 も含める（除くのは hang だけ）。

`/bulk/registrations` と `/bulk/import-reports`

21. qty は JSON の整数だけを正しいとする（`3.0` は invalid）。regKey と itemCode は空でない文字列ならよい（空白だけでも空とは見なさない）。
22. 同じ要求の中に同じ regKey が 2 回あれば、2 回目を duplicate にする。行の判定は、bulkDelayMs だけ待つ前に行う。
23. registrations 表の「受けた回数」は created と duplicate の回数である。rejected と invalid の行は残さない。
24. `maxRowsPerCall` には、413 で断った呼び出しの行数も含める（Mule が 101 行以上を送ったことに気づくため）。
25. import-reports は importId が空でない文字列でなければ 400 にする。本文は受けたまま（UTF-8 の文字列で）残す。

障害の注入

26. target が複数一致したら、いちばん長い target の障害を使う。`*` はいちばん弱い。前方一致は文字列のまま比べる（`/slow/orders` は `/slow/orders2` にも効く）。
27. 記録の fault 欄は、error、hang、slow は効いた呼び出しすべてに、flaky と ratelimit は断った呼び出しだけに入れる。
28. hang で止める時間は、受けたときに決める（durationSec の残りか 120 秒の短いほう。durationSec が 0 なら 120 秒）。
    途中で障害を解いても、止めている呼び出しはその時間まで止める。解いた後に来た呼び出しは、ふつうに処理する。
29. hang で止めている間に相手が切ったら（Mule がタイムアウトであきらめたら）、そこで止めるのをやめ、記録の status、respondedAt、latencyMs を null にする。
    その呼び出しは `received` には数えるが、`byStatus` と timeline の `byStatus` には入れない。
30. ratelimit の「直近 1 秒の呼び出し」は、通した呼び出しだけを数える（429 で断ったものは数えない）。断ったものも数えると、
    上限を超えて送り続けたときに 1 件も通らなくなるためである。窓は target ごとに持つ。
31. flaky の乱数の種は `MOCK_SEED` と target から作る。同じ target に注入し直すと、同じ順で失敗する。
32. mode `none` は、その target の障害を解いて、解いた障害を返す。なければ mode `none` のものを返す。
    `DELETE /admin/fault?target=` のように target が空なら、省いたのと同じ（すべて解く）にする。
33. 時間が来た障害は、次に障害を見たとき（呼び出しを受けたとき、`/admin` で一覧や集計を読んだとき、止めるとき）に解く。
    解いた時刻には予定の終わりの時刻を入れる。見回りの仕組みは持たないので、SQLite の faults 表の `ended_at` もそのときに入る。

run と記録

34. `keepFaults` が true の reset では、効いている障害を新しい run に引き継ぎ、新しい run の `faultHistory` にも出す。faults 表では注入した run の行のままにする。
35. runId は使い回さない前提である。使い回すと、集計はゼロから始まるが、SQLite には前の分も同じ runId で残る（二重の判定も前の分を知らない）。
36. 起動し直すと runId は `default` に戻る。`default` の集計はその起動からの分で、SQLite の `default` には前の起動の分も含まれる。
37. 記録しないのは `/health` と `/admin`（とその下）だけで、ないパス（404）への呼び出しも記録する。本文のない GET の bodyBytes は null にする。
38. `/admin/events` は、指定した runId の記録が requests 表に 1 件もなければ 404 にする（今の run なら空でも 200）。
    `/admin/import-reports` は、記録がなくても空の配列を返す。
39. timeline の区切りは、UTC の epoch を bucketSec で割った境目である（日本時間でも時と分の境目は同じになる）。
40. 処理時間は 0.1 ミリ秒の単位で記録し、p50 などは最近順位法（nearest-rank）で出す。
41. SIGTERM を受けたら、uvicorn は処理中の呼び出しを 5 秒まで待ち、残りを打ち切ってから記録を書き込んで終わる。
    uvicorn は片付けの後に SIGTERM を出し直して終わるが、systemd はこれを正常な停止と見なす。

## 版の記録

| 対象 | 固定した版 | 調べ方（2026-12-20） | 作った環境で試した版 |
|---|---|---|---|
| Python | 3.11（RHEL 9 の AppStream） | 要件書のとおり | 3.11.18、3.13.18 |
| fastapi | 0.165.1 | Web 検索。二つの検索結果（うち一つは OX Security の PyPI の頁）が 2026-12-03 公開で一致。FastAPI のリリースノートの頁は古い写しで 0.163.0（2026-11-14）までだった | 試していない（入れられなかった） |
| uvicorn | 0.55.0 | Web 検索（newreleases.io、OX Security。2026-11-28） | 0.54.0 |
| pydantic | 2.13.5 | Web 検索では 2.13.4（2026-05-06）までしか見つからなかったが、作った環境に 2.13.5 が入っていたので、そちらにした | 2.13.5（コードからは使わない） |
| starlette | 固定しない（fastapi が決める） | — | 1.7.0 |
| pytest | 9.1.1 | Web 検索（GitHub の releases。2026-06-19） | 9.1.1 |
| httpx2 | 2.18.1 | Web 検索（piwheels。PyPI では確かめていない） | 2.13.1 |

作った環境（クラウドの作業用コンテナ）は PyPI につながらず、FastAPI が入っていなかった。そのため次のようにした。

- requirements.txt の版は Web 検索で調べた値で、PyPI で確かめておらず、この組み合わせを pip で入れて試してもいない。
  依存（starlette、anyio など）の版も書いていない。PyPI につながる場所で `tools/lock-requirements.sh` を実行し、依存まで含めて固定し直す。
- 試験は FastAPI の代わりに `tests/shim/fastapi`（Starlette の上に、FastAPI のうち使う部分だけを置いたもの）で行った。
  本物の FastAPI が入っていれば、試験は自動で本物を使う（pytest の最初の行に `fastapi: <版>` と出る）。VM-B か、PyPI につながる機械で一度流すこと。
- 性能（要件書の 7 章）は、`poc-test` がないため、手元の負荷の道具で 2 CPU に絞って測った（FastAPI の代わりの Starlette で動かした値）。

| 確かめたこと | 基準 | 結果（モックが受けてから返すまで / 呼び出し元で測った値） |
|---|---|---|
| `GET /orders/v1/orders?limit=50` を毎秒 200 件で 60 秒 | エラー 0、p95 30 ms 以内 | エラー 0 / 12,000 件、p95 0.5 ms / 1.7 ms |
| `POST /bulk/registrations`（100 行）を毎秒 20 件で 30 秒 | エラー 0、p95 150 ms 以内（bulkDelayMs 50 を含む） | エラー 0 / 600 件、p95 52.1 ms / 54.2 ms |

## まだ済んでいないこと

- 本物の FastAPI での試験と、requirements.txt の版の確認（上の「版の記録」）。
- `spec/orders-api.yaml` との突き合わせ（決め打ちした点の 2）。
- VM-B での確かめ（D-1〜D-5）と、`poc-test run mock-selftest` での性能の確認。
