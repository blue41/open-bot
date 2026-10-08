"""HTTPS for LAN mode: a self-signed certificate made on first use, kept in data/tls/.

The iPhone can't verify a self-signed certificate against a CA, so it pins this certificate's
SHA-256 fingerprint instead (trust on first connect; the Mac's pairing window shows the same
fingerprint for comparison). Plain HTTP stays on 127.0.0.1 for the web UI and the Mac app.
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import os
from pathlib import Path

from . import config


def paths() -> tuple[Path, Path]:
    d = config.DATA_DIR / "tls"
    return d / "cert.pem", d / "key.pem"


def ensure_cert(extra_ips: list[str] | None = None) -> tuple[Path, Path]:
    """Create the certificate and key if missing. The key file is owner-only."""
    cert_path, key_path = paths()
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Open Bot")])
    sans: list[x509.GeneralName] = [x509.DNSName("localhost")]
    for ip in ["127.0.0.1", *(extra_ips or [])]:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=825))  # Apple's max for TLS server certs
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def fingerprint() -> str | None:
    """SHA-256 of the certificate (DER), as uppercase hex pairs: what the iPhone pins."""
    cert_path, _ = paths()
    if not cert_path.exists():
        return None
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(serialization.Encoding.DER)
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
