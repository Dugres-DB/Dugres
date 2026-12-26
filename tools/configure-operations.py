#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare local Compose credentials and independent TLS service certificates."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile


SERVICES = ("db", "pooler", "exporter", "flight", "prometheus")
PASSWORDS = ("dugres_password.txt", "monitor_password.txt", "metrics_password.txt", "backup_password.txt", "prometheus_password.txt")


def sync_directory(directory: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def private_directory(directory: Path) -> None:
    if directory.is_symlink():
        raise ValueError("The secrets directory must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        raise ValueError("Automatic permission setup currently requires POSIX; use a private Linux or WSL directory")
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise ValueError("The secrets directory must be owned by this user with mode 0700")
    finally:
        os.close(descriptor)


def read_owned(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o022:
            raise ValueError("Existing credentials must be owned regular files without group or other write permission")
        if metadata.st_size > 65536:
            raise ValueError("An existing credential exceeds the allowed size")
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            return source.read(65537)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def publish(path: Path, content: bytes, mode: int) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".dugres-prepare-", delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        # Hard-link publication refuses an existing target rather than replacing it.
        os.link(temporary, path, follow_symlinks=False)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def mounted_mode(path: Path) -> None:
    # Compose local secrets are bind mounts and retain host ownership. The
    # private parent prevents other host users from traversing these files.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
            raise ValueError("A mounted credential changed during preparation")
        os.fchmod(descriptor, 0o444)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main() -> int:
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--secrets-dir", type=Path, default=project / "secrets")
    parser.add_argument("--openssl", default="openssl", help="Path to a host OpenSSL executable")
    args = parser.parse_args()
    if not shutil.which(args.openssl):
        raise ValueError("OpenSSL is required; specify a host executable with --openssl")
    directory = args.secrets_dir.absolute()
    private_directory(directory)

    def openssl(*arguments: str) -> bytes:
        result = subprocess.run([args.openssl, *map(str, arguments)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=60, check=False)
        if result.returncode:
            raise ValueError("OpenSSL credential generation or verification failed; existing files were preserved")
        return result.stdout

    for filename in PASSWORDS:
        path = directory / filename
        if not path.exists() and not path.is_symlink():
            publish(path, (secrets.token_hex(32) + "\n").encode("ascii"), 0o444)
        value = read_owned(path).decode("utf-8").rstrip("\r\n")
        if len(value) < 16 or any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("An existing password must contain one line of at least 16 characters")
        if value.casefold() in {"change-me", "password", "changeme", "change-me-change-me", "passwordpassword"}:
            raise ValueError("Replace an existing example password before preparing operations")
        if filename in {"metrics_password.txt", "prometheus_password.txt"} and len(value.encode("utf-8")) > 72:
            raise ValueError("The metrics HTTP password must fit bcrypt's 72-byte limit")
        if filename == "monitor_password.txt" and value != value.strip():
            raise ValueError("The monitor password must not begin or end with whitespace")
        mounted_mode(path)
    segment = directory / "segment.key"
    if not segment.exists() and not segment.is_symlink():
        publish(segment, secrets.token_bytes(32), 0o444)
    if len(read_owned(segment)) != 32:
        raise ValueError("The existing segment encryption key must contain exactly 32 bytes")
    mounted_mode(segment)

    ca_key, ca_certificate = directory / "operations-ca.key", directory / "operations-ca.crt"
    with tempfile.TemporaryDirectory(prefix=".dugres-tls-", dir=directory) as temporary:
        work = Path(temporary)

        def key(path: Path, bits: int) -> None:
            if path.exists() or path.is_symlink():
                read_owned(path)
                openssl("pkey", "-in", path, "-check", "-noout")
                return
            output = work / (path.stem + ".generated.key")
            openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", f"rsa_keygen_bits:{bits}", "-out", output)
            publish(path, output.read_bytes(), 0o600)

        if ca_certificate.exists() and not ca_key.exists():
            raise ValueError("The existing CA certificate has no signing key; supply matching material without replacing it")
        key(ca_key, 3072)
        os.chmod(ca_key, 0o600)
        if not ca_certificate.exists() and not ca_certificate.is_symlink():
            output = work / "ca.crt"
            openssl("req", "-new", "-x509", "-sha256", "-days", "3650", "-key", ca_key,
                    "-subj", "/CN=DUGRES local operations CA", "-out", output,
                    "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                    "-addext", "keyUsage=critical,keyCertSign,cRLSign")
            publish(ca_certificate, output.read_bytes(), 0o444)
        read_owned(ca_certificate)
        ca_public_key = openssl("pkey", "-in", ca_key, "-pubout")
        if ca_public_key != openssl("x509", "-in", ca_certificate, "-pubkey", "-noout"):
            raise ValueError("The existing CA certificate and signing key do not match")
        openssl("verify", "-CAfile", ca_certificate, ca_certificate)
        mounted_mode(ca_certificate)

        public_keys = set()
        for service in SERVICES:
            private_key, certificate = directory / (service + ".key"), directory / (service + ".crt")
            if certificate.exists() and not private_key.exists():
                raise ValueError("An existing service certificate has no private key; existing files were preserved")
            key(private_key, 2048)
            if not certificate.exists() and not certificate.is_symlink():
                csr, output, extension = work / (service + ".csr"), work / (service + ".crt"), work / (service + ".ext")
                extension.write_text("basicConstraints=critical,CA:FALSE\n"
                                     "keyUsage=critical,digitalSignature,keyEncipherment\n"
                                     "extendedKeyUsage=serverAuth\n"
                                     f"subjectAltName=DNS:{service},DNS:localhost,IP:127.0.0.1\n", encoding="ascii")
                openssl("req", "-new", "-key", private_key, "-subj", "/CN=" + service, "-out", csr)
                openssl("x509", "-req", "-sha256", "-days", "365", "-in", csr,
                        "-CA", ca_certificate, "-CAkey", ca_key, "-set_serial", str(secrets.randbits(159) + 1),
                        "-extfile", extension, "-out", output)
                publish(certificate, output.read_bytes(), 0o444)
            read_owned(certificate)
            public_key = openssl("pkey", "-in", private_key, "-pubout")
            if public_key != openssl("x509", "-in", certificate, "-pubkey", "-noout"):
                raise ValueError("An existing service certificate and private key do not match")
            if public_key == ca_public_key:
                raise ValueError("The CA signing key must not be reused by a service")
            fingerprint = hashlib.sha256(public_key).digest()
            if fingerprint in public_keys:
                raise ValueError("Each service must use an independent TLS private key")
            public_keys.add(fingerprint)
            for flag, name in (("-verify_hostname", service), ("-verify_hostname", "localhost"), ("-verify_ip", "127.0.0.1")):
                openssl("verify", "-purpose", "sslserver", "-CAfile", ca_certificate, flag, name, certificate)
            mounted_mode(private_key)
            mounted_mode(certificate)

    sync_directory(directory)
    print("Prepared DUGRES operations credentials and five independently keyed TLS certificates.")
    print("Existing credential bytes were preserved. Keep the private secrets directory and backups secure.")
    print("The CA signing key stays on the host and is not mounted by the operations overlay.")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError, UnicodeError) as error:
        print("dugres-prepare: " + str(error), file=sys.stderr)
        sys.exit(1)
