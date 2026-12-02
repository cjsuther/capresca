"""
Middleware de autenticación y autorización del API Gateway.

Flujo:
  1. Extraer JWT del header Authorization
  2. Validar firma localmente (sin llamar al módulo security)
  3. Obtener permisos del usuario (con caché de 60 s)
  4. Verificar que el usuario tiene el permiso requerido para la ruta
  5. Reenviar la solicitud al microservicio correspondiente
"""
import hashlib
import hmac
import logging
import posixpath
from typing import Optional

import httpx
from cachetools import TTLCache
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from jose import JWTError, jwt
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import settings
from app.routes.mapping import get_service_url, get_required_permission
from app.routes.stepup import describir, regla_step_up
from app import clave_interna
from app.services import auditoria

logger = logging.getLogger("proxy.auth")

# Caché de permisos: key=user_id, value=permissions_dict, TTL=60s
_permissions_cache: TTLCache = TTLCache(maxsize=1000, ttl=settings.permissions_cache_ttl)
# Tokens vigentes confirmados contra security (un logout tarda a lo sumo esto en cortar la sesión) y
# tokens revocados (no vuelven a ser válidos: se recuerdan hasta su vencimiento, 8 h).
_vigentes: TTLCache = TTLCache(maxsize=5000, ttl=30)
_revocados: TTLCache = TTLCache(maxsize=5000, ttl=8 * 3600)

# Caracteres que no pueden aparecer en la ruta ya decodificada: el permiso se decide con esta ruta, pero
# al reenviarla un `?` o `#` (que llegaron como %3F/%23) cortaría la ruta que ve el módulo.
_CARACTERES_INVALIDOS = set("?#%\\") | {chr(c) for c in range(32)} | {chr(127)}

# Rutas que no requieren autenticación. Los pasos del login con doble factor tampoco: todavía no hay
# sesión, sólo el token temporal (`mfa_token`, en el cuerpo) que valida security.
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/refresh", "/health",
                "/api/auth/2fa/login", "/api/auth/2fa/login/enrolar", "/api/auth/2fa/login/activar"}

# Firma de los tokens de step-up: clave derivada de JWT_SECRET (la misma derivación que security,
# app/services/auth_service.py::clave_derivada). Un token de sesión no valida como step-up ni al revés.
SCOPE_STEP_UP = "step_up"


def _clave_step_up() -> str:
    return hmac.new(settings.jwt_secret.encode(), f"portezuelo-2fa:{SCOPE_STEP_UP}".encode(),
                    hashlib.sha256).hexdigest()


def step_up_valido(token: str, sesion: dict) -> bool:
    """El token de step-up es de este usuario, de ESTA sesión (sid = jti) y no venció."""
    if not token:
        return False
    try:
        p = jwt.decode(token, _clave_step_up(), algorithms=["HS256"])
    except JWTError:
        return False
    return (p.get("scope") == SCOPE_STEP_UP and str(p.get("sub")) == str(sesion.get("sub"))
            and bool(sesion.get("jti")) and p.get("sid") == sesion.get("jti"))


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # La ruta decodificada del ASGI, la misma que usa el router para reenviar. `request.url.path` NO:
        # se rearma reparseando y un `%3F` decodificado la corta (`/x/1%3F/y` → `/x/1`), con lo que el
        # permiso se decidiría sobre una ruta distinta de la que llega al módulo.
        path = request.scope["path"]

        # ── Ruta normalizada ──────────────────────────────────────
        # El permiso se decide con esta ruta, pero el cliente HTTP que reenvía al módulo colapsa los
        # ".." antes de salir: si no se rechazan acá, `/api/x/cuentas/../config` pasa el control de
        # `cuentas` y termina pegándole a `config` (escalada de permisos).
        if path != posixpath.normpath(path) or any(ch in _CARACTERES_INVALIDOS for ch in path):
            return JSONResponse(status_code=400, content={"detail": "Ruta inválida"})

        # ── Rutas públicas ────────────────────────────────────────
        if path in PUBLIC_PATHS or not path.startswith("/api/"):
            return await call_next(request)

        # ── Validar JWT ───────────────────────────────────────────
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(status_code=401, content={"detail": "Token requerido"})

        token = auth_header.split(" ", 1)[1]
        payload = self._decode_token(token)
        if payload is None:
            return JSONResponse(status_code=401, content={"detail": "Token inválido o expirado"})

        user_id: int = int(payload["sub"])

        # ── Sesión cerrada (logout) ───────────────────────────────
        revocado = await self._revocado(payload["jti"])
        if revocado is None:
            return JSONResponse(status_code=503, content={"detail": "Servicio de seguridad no disponible"})
        if revocado:
            return JSONResponse(status_code=401, content={"detail": "Sesión cerrada"})

        # ── Obtener permisos del usuario (con caché) ──────────────
        permissions = await self._get_permissions(user_id)
        if permissions is None:
            return JSONResponse(status_code=503, content={"detail": "Servicio de seguridad no disponible"})

        # Sin ningún módulo habilitado no hay nada que hacer en el sistema (p.ej. usuario dado de baja:
        # security devuelve permisos vacíos). Antes pasaba a las rutas sin permiso requerido.
        if not permissions.get("modules"):
            logger.warning("Usuario sin permisos user_id=%s ruta=%s", user_id, path)
            self._auditar_rechazo(request, path, user_id, payload.get("username", ""))
            return JSONResponse(status_code=403, content={"detail": "Usuario sin permisos asignados"})

        # ── Verificar permiso requerido para la ruta ──────────────
        required = get_required_permission(request.method, path)
        if required and not self._has_permission(permissions, required):
            logger.warning("Acceso denegado user_id=%s ruta=%s permiso=%s", user_id, path, required)
            detalle = required if isinstance(required, str) else " | ".join(required)
            self._auditar_rechazo(request, path, user_id, payload.get("username", ""), detalle)
            return JSONResponse(status_code=403, content={"detail": "Acceso denegado", "required": detalle})

        # ── Step-up: operaciones sensibles piden el código otra vez ──
        if settings.tokenserver_enabled:
            rechazo = self._step_up(request, path, payload)
            if rechazo is not None:
                return rechazo

        # Continuar al router de proxy (routes/proxy.py inyecta la identidad en los headers)
        request.state.user_id = user_id
        request.state.username = payload.get("username", "")
        request.state.permissions = permissions
        return await call_next(request)

    @classmethod
    def _step_up(cls, request: Request, path: str, payload: dict) -> Optional[JSONResponse]:
        regla = regla_step_up(request.method, path)
        if regla is None:
            return None
        operacion = describir(regla, request.method, path)
        if step_up_valido(request.headers.get("x-2fa-token", ""), payload):
            # Para la auditoría del gateway (routes/proxy.py): quién la autorizó es el usuario de la sesión.
            request.state.step_up = f"Autorizado con doble factor (step-up): {operacion}"
            return None
        tiene_2fa = "otp" in (payload.get("amr") or [])
        if not tiene_2fa:
            # La marca de la regla manda (Seguridad: siempre "bloquear"); si no tiene, la de la transición.
            politica = (regla.sin_2fa or settings.tokenserver_stepup_sin_2fa).strip().lower()
            if politica == "permitir":
                request.state.step_up = f"Sin doble factor (TOKENSERVER_STEPUP_SIN_2FA=permitir): {operacion}"
                return None
            logger.warning("Step-up sin 2FA bloqueado user_id=%s %s %s", payload.get("sub"), request.method, path)
            cls._auditar_rechazo(request, path, int(payload["sub"]), payload.get("username", ""),
                                 descripcion=f"Bloqueado: exige doble factor y el usuario no lo tiene ({operacion})")
            detalle = regla.mensaje_sin_2fa or (
                f"{operacion}: esta operación exige doble factor. Activalo desde tu menú → Doble factor.")
            return JSONResponse(status_code=403, content={
                "detail": detalle, "code": "2fa_requerido", "operacion": operacion})
        return JSONResponse(status_code=403, content={
            "detail": f"{operacion}: ingresá el código de tu app autenticadora para confirmar.",
            "code": "step_up_requerido", "operacion": operacion})

    @staticmethod
    def _auditar_rechazo(request: Request, path: str, user_id: int, username: str, permiso: str = "",
                         descripcion: str = "") -> None:
        """Un intento de modificar algo sin permiso también es auditable (no llega al router)."""
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        partes = path.strip("/").split("/")
        fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        auditoria.registrar({
            "usuario": username or f"usuario-{user_id}", "usuario_id": user_id,
            "ip": (fwd or (request.client.host if request.client else ""))[:64],
            "modulo": partes[1] if len(partes) > 1 else "", "metodo": request.method, "ruta": path,
            "estado_http": 403, "exito": False, "origen": "GATEWAY",
            "descripcion": (descripcion or f"Acceso denegado{f' (falta {permiso})' if permiso else ''}")[:300],
        })

    def _decode_token(self, token: str) -> Optional[dict]:
        try:
            payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        except JWTError:
            return None
        # Sólo tokens de sesión de Portezuelo: con `sub` numérico y `jti`. Un token con `scope` es de otro
        # realm (p.ej. el del portal ciudadano): si alguien configurara el mismo secreto, sería una
        # sesión de backoffice con el id que el ciudadano eligiera.
        if "scope" in payload or not payload.get("jti") or not str(payload.get("sub", "")).isdigit():
            return None
        return payload

    async def _revocado(self, jti: str) -> Optional[bool]:
        """¿El token se dio de baja con un logout? None si security no responde."""
        if jti in _revocados:
            return True
        if jti in _vigentes:
            return False
        try:
            async with httpx.AsyncClient(timeout=5.0, headers=clave_interna.headers()) as client:
                resp = await client.get(f"{settings.security_service_url}/internal/tokens/{jti}/revocado")
            if resp.status_code != 200:
                return None
            revocado = bool(resp.json().get("revocado"))
        except (httpx.RequestError, ValueError) as e:
            logger.error("Error consultando revocación del token: %s", e)
            return None
        (_revocados if revocado else _vigentes)[jti] = True
        return revocado

    async def _get_permissions(self, user_id: int) -> Optional[dict]:
        if user_id in _permissions_cache:
            return _permissions_cache[user_id]

        try:
            async with httpx.AsyncClient(timeout=5.0, headers=clave_interna.headers()) as client:
                resp = await client.get(
                    f"{settings.security_service_url}/internal/permissions/{user_id}"
                )
                if resp.status_code == 200:
                    data = resp.json()
                    _permissions_cache[user_id] = data
                    return data
        except httpx.RequestError as e:
            logger.error("Error consultando permisos: %s", e)

        return None

    @classmethod
    def _has_permission(cls, permissions: dict, required) -> bool:
        """
        required tiene formato 'module:action' ej: 'cajeros:requests:read'
        permissions["actions"] es { "cajeros": ["requests:read", ...] }
        'module:*' = cualquier permiso del módulo (la autorización fina la hace el módulo).
        Una tupla/lista = alcanza con tener CUALQUIERA de esos permisos (pantallas que cruzan de área).
        """
        if isinstance(required, (tuple, list)):
            return any(cls._has_permission(permissions, r) for r in required)
        parts = required.split(":", 1)
        if len(parts) != 2:
            return False
        module, action = parts
        if action == "*":
            return bool(permissions.get("actions", {}).get(module))
        return action in permissions.get("actions", {}).get(module, [])
