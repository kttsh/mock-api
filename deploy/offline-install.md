# pip の取得が社内プロキシで止まるときの手順

`deploy/install.sh` は、ふだんは VM-B から PyPI へ、社内の外向きプロキシ（SSL 検査あり）を通してライブラリを取る。
止まったときは、次の順に試す。

## 1. プロキシと証明書を渡す

SSL 検査のあるプロキシは、社内の CA で証明書を差し替える。pip にその CA を信頼させる。

```bash
# 社内 CA を OS の信頼の束に入れる（一度だけ）
sudo cp corp-root-ca.pem /etc/pki/ca-trust/source/anchors/
sudo update-ca-trust

# プロキシと証明書の束を渡して実行する
sudo HTTPS_PROXY=http://<プロキシ>:<ポート> \
     PIP_CERT=/etc/pki/tls/certs/ca-bundle.crt \
     deploy/install.sh
```

`pip` が `CERTIFICATE_VERIFY_FAILED` で止まるなら証明書、`ProxyError` や `407` ならプロキシの設定が足りない。
検証を切るオプション（`--trusted-host` など）は使わない。

## 2. 外で wheel を集めて持ち込む

インターネットにつながる別の機械で、VM-B と同じ形（Linux x86_64、CPython 3.11）の wheel を集める。
集める機械の OS は問わない（`--platform` などで VM-B 向けを指定する）。

```bash
git clone <このリポジトリ> poc-mock && cd poc-mock
python3 -m pip download -r requirements.txt -d wheels \
    --only-binary=:all: \
    --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux_2_28_x86_64 \
    --python-version 3.11 --implementation cp
ls wheels   # fastapi、starlette、uvicorn、pydantic、pydantic_core などが並ぶ
```

`wheels/` をリポジトリごと VM-B に運び（`scp -r` など）、wheel の場所を渡して実行する。

```bash
sudo WHEELHOUSE=$PWD/wheels deploy/install.sh
```

`install.sh` は `pip install --no-index --find-links $WHEELHOUSE` で入れるので、PyPI には出ていかない。
requirements.txt に依存の版まで書いていないうちは（README の「版の記録」）、集めた wheel の版を README に書き残す。

Python 3.11 そのもの（`python3.11`、`python3.11-pip`）は RHEL の AppStream から dnf で入れる。
dnf も外に出られないときは、社内のリポジトリ（Satellite など）の設定を担当者に確かめる。

## 3. Podman のイメージで動かす

wheel も持ち込めないときは、外でイメージを作って持ち込む。VM-B には `podman` だけがあればよい。

外の機械で、リポジトリの直下に次の `Containerfile` を置いて作る。

```dockerfile
FROM registry.access.redhat.com/ubi9/python-311
WORKDIR /opt/poc-mock
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/poc_mock ./app/poc_mock
ENV PYTHONPATH=/opt/poc-mock/app DATA_DIR=/var/lib/poc-mock PORT=8080
USER 1001
EXPOSE 8080
CMD ["python", "-m", "poc_mock"]
```

```bash
podman build -t poc-mock:1.0.0 .
podman save -o poc-mock-1.0.0.tar poc-mock:1.0.0
```

VM-B に `poc-mock-1.0.0.tar` を運び、読み込んで動かす。データのディレクトリは SELinux のラベルを付けるため `:Z` を付けて渡す。
ポートは `-p` で転送せず、`--network host` でホストのポートで直接待ち受ける。
`-p` の転送は firewalld の送信元の絞り込み（INPUT の rich rule）を通らないことがあるためである。

```bash
sudo podman load -i poc-mock-1.0.0.tar
sudo install -d -m 0750 /var/lib/poc-mock
sudo chown 1001:0 /var/lib/poc-mock
sudo podman run -d --name poc-mock --restart=always \
     --network host \
     --env-file /etc/poc-mock/poc-mock.env \
     -v /var/lib/poc-mock:/var/lib/poc-mock:Z \
     poc-mock:1.0.0
```

この場合も `deploy/firewalld.sh` で送信元を絞る。再起動の後も上げるには、systemd のユニットを
`podman generate systemd --new --name poc-mock` で作るか、Quadlet（`/etc/containers/systemd/poc-mock.container`）を置く。
