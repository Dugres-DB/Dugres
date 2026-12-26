# SPDX-License-Identifier: MIT
"""Authentication and connection policy, importable without optional packages."""

from dataclasses import dataclass, field
import base64
import binascii
import ipaddress
import os
import secrets
import ssl
import threading
import time


class AuthenticationError(Exception):
    pass


class QuotaError(Exception):
    pass


def is_loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_listener(host, tls):
    if not tls and not is_loopback(host):
        raise ValueError("non-loopback Flight listeners require TLS")


def authorization(headers):
    values = []
    for key, items in headers.items():
        key = key.decode("ascii") if isinstance(key, bytes) else key
        if key.lower() == "authorization":
            values.extend(items if isinstance(items, (list, tuple)) else [items])
    if len(values) != 1:
        raise AuthenticationError("one authorization header is required")
    value = values[0]
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeError as error:
            raise AuthenticationError("invalid authorization header") from error
    if not isinstance(value, str) or len(value) > 8192:
        raise AuthenticationError("invalid authorization header")
    parts = value.split(" ")
    if len(parts) != 2 or not parts[1]:
        raise AuthenticationError("invalid authorization header")
    return parts[0].lower(), parts[1]


def basic_credentials(value):
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
        user, password = decoded.split(":", 1)
        if not user or not password or "\x00" in decoded or len(user.encode("utf-8")) > 63:
            raise ValueError()
        return user, password
    except (binascii.Error, UnicodeError, ValueError) as error:
        raise AuthenticationError("invalid Basic credentials") from error


def postgres_connection(user, password, *, environment=None):
    """Authenticate as the supplied PostgreSQL role; never retain its password."""
    import pg8000.dbapi
    env = os.environ if environment is None else environment
    host = env.get("PGHOST", "127.0.0.1")
    port = int(env.get("PGPORT", "5432"))
    mode = env.get("PGSSLMODE", "disable" if host.startswith("/") or is_loopback(host) else "verify-full")
    if mode not in {"disable", "verify-full"}:
        raise ValueError("PGSSLMODE must be disable or verify-full")
    if mode == "disable" and not host.startswith("/") and not is_loopback(host):
        raise ValueError("remote PostgreSQL connections require verify-full TLS")
    options = dict(user=user, password=password, database=env.get("PGDATABASE", "dugres"),
                   port=port, timeout=10, ssl_context=False)
    if host.startswith("/"):
        options["unix_sock"] = os.path.join(host, f".s.PGSQL.{port}")
    else:
        options["host"] = host
    if mode == "verify-full":
        options["ssl_context"] = ssl.create_default_context(cafile=env.get("PGSSLROOTCERT"))
    return pg8000.dbapi.connect(**options)


@dataclass
class Session:
    token: str
    user: str
    connection: object
    expires: float
    lock: object = field(default_factory=threading.Lock)
    active: object = None


class Sessions:
    def __init__(self, connect=postgres_connection, *, ttl=300, maximum=32, clock=time.monotonic):
        if ttl <= 0 or maximum <= 0:
            raise ValueError("session limits must be positive")
        self.connect, self.ttl, self.maximum, self.clock = connect, ttl, maximum, clock
        self.sessions = {}
        self.lock = threading.RLock()

    def authenticate(self, headers):
        scheme, value = authorization(headers)
        self.expire()
        with self.lock:
            if scheme == "bearer":
                session = self.sessions.get(value)
                if session is None or self.clock() >= session.expires:
                    raise AuthenticationError("invalid or expired Bearer token")
                return session
            if scheme != "basic":
                raise AuthenticationError("Basic or Bearer authentication is required")
            user, password = basic_credentials(value)
            if len(self.sessions) >= self.maximum:
                raise QuotaError("Flight session limit reached")
            try:
                connection = self.connect(user, password)
            except Exception:
                raise AuthenticationError("PostgreSQL role authentication failed") from None
            token = secrets.token_urlsafe(32)
            session = Session(token, user, connection, self.clock() + self.ttl)
            self.sessions[token] = session
            return session

    def check(self, session):
        with self.lock:
            if self.sessions.get(session.token) is not session or self.clock() >= session.expires:
                raise AuthenticationError("invalid or expired Bearer token")

    def expire(self):
        now = self.clock()
        with self.lock:
            for token, session in list(self.sessions.items()):
                active_expired = session.active is not None and now >= session.active.expires
                if now < session.expires and not active_expired:
                    continue
                if not session.lock.acquire(blocking=False):
                    continue
                try:
                    if now >= session.expires:
                        try:
                            session.connection.close()
                        except Exception:
                            pass
                        del self.sessions[token]
                    else:
                        session.connection.rollback()
                        session.active = None
                except Exception:
                    try:
                        session.connection.close()
                    except Exception:
                        pass
                    del self.sessions[token]
                finally:
                    session.lock.release()

    def close(self):
        with self.lock:
            for session in self.sessions.values():
                try:
                    session.connection.close()
                except Exception:
                    pass
            self.sessions.clear()
