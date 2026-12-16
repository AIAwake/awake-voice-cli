"""Authenticate the ephemeral TLS certificate with the installation token."""

import hashlib
import hmac
import secrets
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

PROOF_PATH = "/v1/awake/proof"
CHALLENGE_HEADER = "Awake-Challenge"


def certificate_proof(token, certificate, challenge, host):
    message = (b"awake-voice TLS v1\0" + challenge.encode("ascii") + b"\0"
               + host.encode("ascii") + b"\0" + hashlib.sha256(certificate).digest())
    return hmac.new(token.encode("ascii"), message, "sha256").hexdigest()


def client_context():
    # The application proof pins the peer after the TLS handshake, before
    # credentials, PCM or any other protected request are sent.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


def server_credentials():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Awake Voice loopback")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365)).sign(key, hashes.SHA256())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    password = secrets.token_hex(32).encode("ascii")
    # The standard library loads PEM from files. The key is encrypted while
    # staged, with a random password used only for this load.
    with TemporaryDirectory(prefix="awake-voice-tls-") as directory:
        key_path = Path(directory) / "key.pem"
        cert_path = Path(directory) / "cert.pem"
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.BestAvailableEncryption(password)))
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        context.load_cert_chain(cert_path, key_path, password)
    return context, certificate.public_bytes(serialization.Encoding.DER)
