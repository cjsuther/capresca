"""Líneas de crédito (crear, publicar, reactivar, editar, borrar) y enviar un lote a Interbanking: exigen step-up y, como
Seguridad, sin 2FA se bloquean aunque TOKENSERVER_STEPUP_SIN_2FA diga "permitir". Listar y ver, no.
Cada operación autorizada deja en la auditoría del gateway que se confirmó con doble factor."""
import re

import pytest

from app.config import settings
from app.routes.mapping import get_service_url
from app.routes.stepup import (
    MENSAJE_INTERBANKING_SIN_2FA, MENSAJE_LINEAS_SIN_2FA, STEP_UP_SIEMPRE_2FA, regla_step_up, requiere_step_up,
)
from tests.test_auditoria import cola, eventos  # noqa: F401  (fixture)
from tests.test_stepup import sesion, step_up

CREDITOS = {"creditos": ["creditos:read", "creditos:write"]}
TESORERIA = {"tesoreria": ["lotes:read", "lotes:write", "lotes:enviar"]}

PROTEGIDAS = [
    ("POST",   "/api/creditos/productos",                             "Crear una línea de crédito",     MENSAJE_LINEAS_SIN_2FA),
    ("POST",   "/api/creditos/admin/lineas",                          "Crear una línea de crédito",     MENSAJE_LINEAS_SIN_2FA),
    ("POST",   "/api/creditos/productos/LP-PERS-01/reactivar",        "Reactivar una línea de crédito", MENSAJE_LINEAS_SIN_2FA),
    ("POST",   "/api/creditos/productos/LP-PERS-01/publicar",         "Publicar una línea de crédito",  MENSAJE_LINEAS_SIN_2FA),
    ("POST",   "/api/creditos/productos/LP-PERS-01/publicar-directo", "Publicar una línea de crédito",  MENSAJE_LINEAS_SIN_2FA),
    ("PUT",    "/api/creditos/productos/LP-PERS-01/config",           "Editar una línea de crédito",    MENSAJE_LINEAS_SIN_2FA),
    ("PUT",    "/api/creditos/productos/LP-PERS-01/disponibilidad",   "Editar una línea de crédito",    MENSAJE_LINEAS_SIN_2FA),
    ("PUT",    "/api/creditos/productos/LP-PERS-01/requisitos",       "Editar una línea de crédito",    MENSAJE_LINEAS_SIN_2FA),
    ("DELETE", "/api/creditos/productos/LP-PERS-01",                  "Borrar una línea de crédito",    MENSAJE_LINEAS_SIN_2FA),
    ("PUT",    "/api/creditos/admin/lineas/12",                       "Editar una línea de crédito",    MENSAJE_LINEAS_SIN_2FA),
    ("POST",   "/api/tesoreria/lotes/12/enviar",                      "Enviar un lote a Interbanking",  MENSAJE_INTERBANKING_SIN_2FA),
]


@pytest.fixture
def transicion(monkeypatch):
    """2FA prendido y, en general, sin 2FA se permite (lo que corre hoy)."""
    monkeypatch.setattr(settings, "tokenserver_enabled", True)
    monkeypatch.setattr(settings, "tokenserver_stepup_sin_2fa", "permitir")


def _permisos_de(ruta):
    return CREDITOS if ruta.startswith("/api/creditos") else TESORERIA


@pytest.mark.parametrize("metodo,ruta,operacion,mensaje", PROTEGIDAS)
def test_exigen_step_up_bloquean_sin_2fa_y_estan_publicadas(metodo, ruta, operacion, mensaje):
    regla = regla_step_up(metodo, ruta)
    assert regla is not None and regla.descripcion == operacion
    assert regla.sin_2fa == "bloquear" and regla.mensaje_sin_2fa == mensaje
    assert get_service_url(metodo, ruta), f"{metodo} {ruta} no está publicada en mapping.py"


def test_cada_regla_tiene_su_ejemplo():
    sin_ejemplo = [(m, rx) for m, rx, *_ in STEP_UP_SIEMPRE_2FA
                   if not any(m == pm and re.match(rx, pr) for pm, pr, *_ in PROTEGIDAS)]
    assert sin_ejemplo == []


@pytest.mark.parametrize("metodo,ruta", [
    # Listar y ver.
    ("GET", "/api/creditos/productos"), ("GET", "/api/creditos/productos/LP-PERS-01/raw"),
    ("GET", "/api/creditos/productos/LP-PERS-01/versiones"), ("GET", "/api/creditos/admin/lineas"),
    ("GET", "/api/creditos/creditos/lineas"), ("GET", "/api/tesoreria/lotes/12"), ("GET", "/api/tesoreria/lotes"),
    # Escrituras que no son crear/publicar/reactivar/editar/borrar una línea ni enviar el lote (enviar a
    # revisión, aprobar, rechazar y retirar van por /estado; una nueva versión es un borrador que para regir
    # se publica, con doble factor).
    ("POST", "/api/creditos/productos/preview"), ("POST", "/api/creditos/productos/LP-PERS-01/simular-preview"),
    ("POST", "/api/creditos/productos/LP-PERS-01/estado"), ("POST", "/api/creditos/productos/LP-PERS-01/nueva-version"),
    ("POST", "/api/creditos/productos/LP-PERS-01/simulaciones"),
    ("DELETE", "/api/creditos/productos/LP-PERS-01/simulaciones/3"),
    ("POST", "/api/creditos/admin/lineas/12"),
    ("POST", "/api/tesoreria/lotes/12/actualizar"), ("POST", "/api/tesoreria/lotes/12/rechazar"),
])
def test_lo_demas_no_pide_step_up(metodo, ruta):
    assert requiere_step_up(metodo, ruta) is None


@pytest.mark.parametrize("metodo,ruta,operacion,mensaje", PROTEGIDAS)
def test_sin_2fa_se_bloquea_aunque_la_politica_global_permita(client, permisos, transicion,
                                                             metodo, ruta, operacion, mensaje):
    llamadas = permisos(_permisos_de(ruta))
    tok, _ = sesion(amr=("pwd",))
    r = client.request(metodo, ruta, headers={"Authorization": f"Bearer {tok}"}, json={})
    assert r.status_code == 403
    assert r.json() == {"detail": mensaje, "code": "2fa_requerido", "operacion": operacion}
    assert not any(c["metodo"] == metodo and c["url"].endswith(ruta) for c in llamadas.llamadas)  # no llegó


def test_sin_2fa_tampoco_con_la_politica_bloquear(client, permisos, monkeypatch):
    monkeypatch.setattr(settings, "tokenserver_enabled", True)
    monkeypatch.setattr(settings, "tokenserver_stepup_sin_2fa", "bloquear")
    permisos(TESORERIA)
    tok, _ = sesion(amr=None)
    r = client.post("/api/tesoreria/lotes/12/enviar", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403 and r.json()["code"] == "2fa_requerido"


@pytest.mark.parametrize("metodo,ruta,operacion,mensaje", PROTEGIDAS)
def test_con_2fa_pide_el_codigo_y_con_el_token_pasa(client, permisos, transicion, metodo, ruta, operacion, mensaje):
    llamadas = permisos(_permisos_de(ruta))
    tok, jti = sesion()
    r = client.request(metodo, ruta, headers={"Authorization": f"Bearer {tok}"}, json={})
    assert r.status_code == 403
    assert r.json()["code"] == "step_up_requerido" and r.json()["operacion"] == operacion
    r = client.request(metodo, ruta, headers={"Authorization": f"Bearer {tok}", "X-2FA-Token": step_up(sid=jti)},
                       json={})
    assert r.status_code == 200
    assert any(c["metodo"] == metodo and c["url"].endswith(ruta) for c in llamadas.llamadas)


def test_listar_y_ver_sin_2fa_siguen_andando(client, permisos, transicion):
    permisos(CREDITOS)
    tok, _ = sesion(amr=None)
    h = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/creditos/productos", headers=h).status_code == 200
    assert client.get("/api/creditos/admin/lineas", headers=h).status_code == 200


def test_apagado_no_cambia_nada(client, permisos, monkeypatch):
    monkeypatch.setattr(settings, "tokenserver_enabled", False)
    permisos(CREDITOS)
    tok, _ = sesion(amr=None)
    r = client.post("/api/creditos/productos/LP-PERS-01/publicar", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200


# ── Auditoría: quién autorizó cada operación con step-up ─────────────────────────────────────────
def test_la_auditoria_registra_quien_autorizo_con_doble_factor(client, permisos, transicion, cola):  # noqa: F811
    permisos(TESORERIA)
    tok, jti = sesion(user_id=7)
    client.post("/api/tesoreria/lotes/12/enviar",
                headers={"Authorization": f"Bearer {tok}", "X-2FA-Token": step_up(user_id=7, sid=jti)})
    e = [x for x in eventos(cola) if x["ruta"] == "/api/tesoreria/lotes/12/enviar"][-1]
    assert e["usuario"] == "ana" and e["usuario_id"] == 7 and e["estado_http"] == 200
    assert e["descripcion"] == "Autorizado con doble factor (step-up): Enviar un lote a Interbanking"


def test_la_auditoria_registra_el_intento_bloqueado_sin_2fa(client, permisos, transicion, cola):  # noqa: F811
    permisos(CREDITOS)
    tok, _ = sesion(amr=("pwd",))
    client.delete("/api/creditos/productos/LP-PERS-01", headers={"Authorization": f"Bearer {tok}"})
    e = eventos(cola)[-1]
    assert e["ruta"] == "/api/creditos/productos/LP-PERS-01" and e["estado_http"] == 403 and e["exito"] is False
    assert "Borrar una línea de crédito" in e["descripcion"] and "doble factor" in e["descripcion"]


def test_la_auditoria_marca_lo_que_paso_sin_2fa_por_la_politica_permitir(client, permisos, transicion, cola):  # noqa: F811
    permisos({"tesoreria": ["lotes:read", "lotes:write", "lotes:aprobar"]})
    tok, _ = sesion(amr=None)
    assert client.post("/api/tesoreria/lotes/12/aprobar", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
    e = eventos(cola)[-1]
    assert e["descripcion"].startswith("Sin doble factor (TOKENSERVER_STEPUP_SIN_2FA=permitir)")


def test_una_escritura_comun_no_lleva_marca(client, permisos, transicion, cola):  # noqa: F811
    permisos(CREDITOS)
    tok, _ = sesion()
    client.post("/api/creditos/productos/preview", headers={"Authorization": f"Bearer {tok}"}, json={})
    assert eventos(cola)[-1]["descripcion"] == ""


def test_reactivar_lo_puede_hacer_un_aprobador_sin_creditos_write(client, permisos, transicion):
    """Reactivar, como publicar, es acción del aprobador: el gateway la deja pasar con cualquier permiso de
    Créditos (el módulo exige el rol aprobador), pero siempre con doble factor."""
    llamadas = permisos({"creditos": ["aprobaciones:aprobar"]})
    tok, jti = sesion()
    ruta = "/api/creditos/productos/LP-PERS-01/reactivar"
    r = client.post(ruta, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403 and r.json()["code"] == "step_up_requerido"
    r = client.post(ruta, headers={"Authorization": f"Bearer {tok}", "X-2FA-Token": step_up(sid=jti)})
    assert r.status_code == 200 and any(c["url"].endswith(ruta) for c in llamadas.llamadas)


def test_la_auditoria_registra_la_creacion_con_doble_factor(client, permisos, transicion, cola):  # noqa: F811
    permisos(CREDITOS)
    tok, jti = sesion(user_id=7)
    client.post("/api/creditos/productos", json={"nombre": "Nueva"},
                headers={"Authorization": f"Bearer {tok}", "X-2FA-Token": step_up(user_id=7, sid=jti)})
    e = [x for x in eventos(cola) if x["ruta"] == "/api/creditos/productos"][-1]
    assert e["estado_http"] == 200 and e["usuario_id"] == 7
    assert e["descripcion"] == "Autorizado con doble factor (step-up): Crear una línea de crédito"
