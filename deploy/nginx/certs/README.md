# Nginx TLS 证书目录

本目录用于存放 Nginx 终结 HTTPS 所需的证书与私钥（`portal.crt` 与 `portal.key`）。
`.gitignore` 已忽略 `*.key`、`*.crt`、`*.pem`，严禁将真实私钥提交到 Git。

## 生成内网自签证书

```bash
python scripts/gen_self_signed_cert.py
```

如需为局域网域名或宿主机 IP 追加 SAN：

```bash
python scripts/gen_self_signed_cert.py --cn portal.corp.local --san DNS:portal.corp.local --san IP:192.168.1.50 --force
```
