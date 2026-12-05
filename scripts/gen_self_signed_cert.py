"""Generate a self-signed TLS certificate for the Nginx ingress (Layer 6).

Cross-platform standard-library helper that invokes ``openssl`` to emit
``portal.crt`` and ``portal.key`` with X.509 v3 SAN entries. Existing files are
left untouched unless ``--force`` is passed.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_DIR = REPO_ROOT / "deploy" / "nginx" / "certs"
DEFAULT_SANS = ("DNS:localhost", "DNS:portal.local", "IP:127.0.0.1")


def find_openssl() -> str:
    """Locate the ``openssl`` binary on PATH or standard Windows Git installs."""
    found = shutil.which("openssl")
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files\Git\ucrt64\bin\openssl.exe"),
        Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe"),
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files (x86)\Git\ucrt64\bin\openssl.exe"),
        Path(r"C:\Program Files (x86)\Git\usr\bin\openssl.exe"),
    ]
    git = shutil.which("git")
    if git:
        git_root = Path(git).resolve().parent.parent
        candidates = [
            git_root / "ucrt64" / "bin" / "openssl.exe",
            git_root / "mingw64" / "bin" / "openssl.exe",
            git_root / "usr" / "bin" / "openssl.exe",
            *candidates,
        ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError("openssl binary not found on PATH or in Git for Windows")


def _build_openssl_config(common_name: str, sans: list[str]) -> str:
    unique_sans = list(dict.fromkeys(sans))
    lines = [
        "[req]",
        "default_bits = 2048",
        "prompt = no",
        "default_md = sha256",
        "distinguished_name = dn",
        "x509_extensions = v3_req",
        "",
        "[dn]",
        f"CN = {common_name}",
        "",
        "[v3_req]",
        "basicConstraints = CA:FALSE",
        "keyUsage = digitalSignature, keyEncipherment",
        "extendedKeyUsage = serverAuth",
        f"subjectAltName = {', '.join(unique_sans)}",
        "",
    ]
    return "\n".join(lines)


def generate_self_signed_cert(
    out_dir: Path,
    *,
    common_name: str = "portal.local",
    extra_sans: list[str] | None = None,
    days: int = 3650,
    force: bool = False,
) -> tuple[Path, Path]:
    """Generate ``portal.crt`` and ``portal.key`` under ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cert_path = out_dir / "portal.crt"
    key_path = out_dir / "portal.key"

    if not force and cert_path.exists() and key_path.exists():
        return cert_path, key_path

    openssl = find_openssl()
    sans = [*DEFAULT_SANS, *(extra_sans or [])]
    if "." in common_name and f"DNS:{common_name}" not in sans and f"IP:{common_name}" not in sans:
        sans.append(f"DNS:{common_name}")

    cfg_text = _build_openssl_config(common_name, sans)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".cnf", delete=False, newline="\n"
    ) as tmp:
        tmp.write(cfg_text)
        cfg_path = Path(tmp.name)

    try:
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-nodes",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-days",
                str(days),
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-config",
                str(cfg_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    finally:
        cfg_path.unlink(missing_ok=True)

    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return cert_path, key_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate self-signed TLS certs (portal.crt / portal.key) for Nginx."
    )
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--cn", default="portal.local")
    parser.add_argument("--days", type=int, default=3650)
    parser.add_argument(
        "--san",
        action="append",
        default=[],
        help="Additional SubjectAltName entry (e.g. DNS:ai.corp.local or IP:10.0.0.10)",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite existing cert/key")
    args = parser.parse_args(argv)

    existed = (args.out_dir / "portal.crt").exists() and (args.out_dir / "portal.key").exists()
    cert_path, key_path = generate_self_signed_cert(
        args.out_dir,
        common_name=args.cn,
        extra_sans=args.san,
        days=args.days,
        force=args.force,
    )
    if existed and not args.force:
        print(f"Existing certificate kept: {cert_path} / {key_path} (pass --force to replace)")
    else:
        print(f"Generated self-signed certificate: {cert_path} / {key_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
