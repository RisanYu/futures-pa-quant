"""签发 Let's Encrypt 证书（HTTP-01 验证）。

验证文件由监控服务在 80 端口的 /.well-known/acme-challenge/ 路径提供。

用法：
    python issue_cert.py start    创建订单并放置验证文件
    python issue_cert.py finish   完成验证，保存 state/cert.pem 与 state/key.pem
"""
from __future__ import annotations

import argparse
import json
import os
import warnings
from datetime import datetime, timedelta
from pathlib import Path

import josepy as jose
import requests
from acme import challenges, client, messages
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
ACME_DIR = STATE / "acme"
CHALLENGE_DIR = STATE / "acme-challenge"
DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
DOMAIN = os.environ.get("QUANT_DOMAIN", "your-domain.example.com")


def _new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _save_key(key, path: Path) -> None:
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    )


def _load_key(path: Path):
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def _build_client(account_key, regr=None):
    jwk = jose.JWKRSA(key=account_key)
    net = client.ClientNetwork(jwk, account=regr, timeout=90)
    directory = messages.Directory.from_json(requests.get(DIRECTORY, timeout=90).json())
    return client.ClientV2(directory, net), jwk, net


def start(method: str = "dns") -> None:
    ACME_DIR.mkdir(parents=True, exist_ok=True)
    CHALLENGE_DIR.mkdir(parents=True, exist_ok=True)

    account_key = _new_key()
    _save_key(account_key, ACME_DIR / "account.key")
    cert_key = _new_key()
    _save_key(cert_key, ACME_DIR / "cert.key")

    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, DOMAIN)]))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(DOMAIN)]), critical=False)
        .sign(cert_key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM)

    acme_client, jwk, net = _build_client(account_key)
    regr = acme_client.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
    net.account = regr
    (ACME_DIR / "regr.json").write_text(json.dumps(regr.to_json()), encoding="utf-8")

    order = acme_client.new_order(csr_pem)
    (ACME_DIR / "order.json").write_text(json.dumps(order.to_json()), encoding="utf-8")

    records = []
    wanted = challenges.DNS01 if method == "dns" else challenges.HTTP01
    for authz in order.authorizations:
        for challb in authz.body.challenges:
            if not isinstance(challb.chall, wanted):
                continue
            record = {"domain": authz.body.identifier.value, "challb": challb.to_json()}
            if method == "dns":
                record["txt_name"] = f"_acme-challenge.{DOMAIN}"
                record["txt_value"] = challb.chall.validation(jwk)
                print("\n请在域名 DNS 解析里添加这条 TXT 记录：")
                print(f"  主机记录：_acme-challenge")
                print(f"  记录类型：TXT")
                print(f"  记录值：{record['txt_value']}")
                print("添加并生效后（通常几分钟），运行：python issue_cert.py finish\n")
            else:
                token = challb.chall.encode("token")
                (CHALLENGE_DIR / token).write_text(challb.chall.key_authorization(jwk), encoding="utf-8")
                print(f"验证文件已放置：http://{DOMAIN}/.well-known/acme-challenge/{token}")
            records.append(record)
    (ACME_DIR / "challenges.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    print(f"共 {len(records)} 个验证项。")


def finish() -> None:
    account_key = _load_key(ACME_DIR / "account.key")
    regr = messages.RegistrationResource.from_json(json.loads((ACME_DIR / "regr.json").read_text(encoding="utf-8")))
    acme_client, jwk, _ = _build_client(account_key, regr)

    records = json.loads((ACME_DIR / "challenges.json").read_text(encoding="utf-8"))
    for record in records:
        challb = messages.ChallengeBody.from_json(record["challb"])
        acme_client.answer_challenge(challb, challb.chall.response(jwk))
        print(f"已提交验证：{record['domain']}")

    order = messages.OrderResource.from_json(json.loads((ACME_DIR / "order.json").read_text(encoding="utf-8")))
    finalized = acme_client.poll_and_finalize(order, deadline=datetime.now() + timedelta(minutes=5))

    (STATE / "cert.pem").write_text(finalized.fullchain_pem, encoding="utf-8")
    (STATE / "key.pem").write_bytes((ACME_DIR / "cert.key").read_bytes())
    cert = x509.load_pem_x509_certificate((STATE / "cert.pem").read_bytes())
    print(f"证书已保存：state/cert.pem，state/key.pem")
    print(f"域名：{DOMAIN}，有效期至 {cert.not_valid_after_utc:%Y-%m-%d}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Let's Encrypt 证书签发")
    parser.add_argument("action", choices=["start", "finish"])
    parser.add_argument("--method", choices=["dns", "http"], default="dns", help="验证方式，家宽封 80 时用 dns")
    args = parser.parse_args()
    if args.action == "start":
        start(args.method)
    else:
        finish()


if __name__ == "__main__":
    main()
