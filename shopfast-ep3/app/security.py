"""Controles de seguridad: autenticación, autorización, anti-PII y rate limiting."""

from __future__ import annotations

from collections import defaultdict, deque
import hmac
import re
import threading
import time
from typing import Any, Deque, Dict, Optional

from fastapi import Header, HTTPException, Request, status

from app.config import get_settings


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s-]{7,}\d)")
FORBIDDEN_PII_KEYS = {"nombre", "name", "correo", "email", "telefono", "phone", "rut", "dni", "direccion"}


class SlidingWindowRateLimiter:
    def __init__(self, max_requests_per_min: int):
        self.max_requests_per_min = max(1, max_requests_per_min)
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            dq = self._hits[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests_per_min:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Límite de tasa excedido; reintente en unos segundos.",
                    headers={"Retry-After": "10"},
                )
            dq.append(now)


_rate_limiter: Optional[SlidingWindowRateLimiter] = None


def get_rate_limiter() -> SlidingWindowRateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = SlidingWindowRateLimiter(get_settings().rate_limit_per_min)
    return _rate_limiter


def configured_roles() -> dict[str, str]:
    settings = get_settings()
    roles = {
        "admin": settings.admin_auth_token,
        "operator": settings.api_auth_token,
        "observer": settings.dashboard_read_token,
    }
    if any(len(value) < 32 for value in roles.values()) or len(set(roles.values())) != 3:
        raise RuntimeError("Configure tres tokens distintos de al menos 32 caracteres.")
    return roles


def require_role(role: str, *allowed: str) -> None:
    if role not in allowed:
        raise HTTPException(status_code=403, detail="Permisos insuficientes para esta operación.")


def verify_api_auth(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    """Valida token Bearer o X-API-Key con comparación en tiempo constante."""
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales requeridas (Authorization: Bearer o X-API-Key).",
        )

    role = next((role for role, secret in configured_roles().items()
                 if hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8"))), None)
    if role is None:
        raise HTTPException(status_code=403, detail="Token no autorizado.")

    client_ip = request.client.host if request.client else "unknown"
    get_rate_limiter().check(f"{client_ip}:{role}")
    return role


def assert_no_pii(data: Dict[str, Any]) -> None:
    """Bloquea datos personales directos (nombres, correos, teléfonos) en cargas de API/eventos."""
    for key, val in data.items():
        if str(key).lower() in FORBIDDEN_PII_KEYS and val is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Campo personal directo no permitido: '{key}'. Use identificadores seudonimizados.",
            )
        if isinstance(val, str):
            if EMAIL_RE.search(val):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Valor con formato de correo no permitido en '{key}'. Use ID seudonimizado.",
                )
            if key in {"usuario", "sesion"} and PHONE_RE.search(val):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Valor con formato telefónico no permitido en '{key}'. Use ID seudonimizado.",
                )
