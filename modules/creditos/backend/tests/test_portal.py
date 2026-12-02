"""Portal del ciudadano (Fase 1): SSO Mi Catamarca (mock), segregación de realms y simulador.

El proveedor real requiere credenciales por entorno; sin ellas se usa el MOCK determinista
(sin red, sin el WAF de Cloudflare), que es lo que ejercitan estos tests."""
import os
from datetime import date, timedelta

os.environ["DATABASE_URL"] = "sqlite+pysqlite:///./_portal.db"
os.environ["ENVIRONMENT"] = "development"

import pytest
from fastapi.testclient import TestClient
from tests.resolucion import otorgar


@pytest.fixture()
def client():
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def padron(monkeypatch):
    """El alta en el maestro pasa por el padrón del módulo Clientes (red): acá lo atiende uno en memoria."""
    from app.core import clientes_padron
    personas = {}          # id → ficha

    def _importar(lote):
        creados, existentes = {}, {}
        for p in lote:
            cid = next((i for i, f in personas.items() if f["documento"] == p["documento"]), None)
            if cid is not None:
                existentes[p["documento"]] = cid; continue
            cid = 7001 + len(personas)
            personas[cid] = {"client_id": cid, "documento": p["documento"],
                             "nombre": ", ".join(x for x in (p["apellido"], p["nombres"]) if x),
                             "domicilio": p.get("domicilio", ""), "localidad": p.get("localidad", ""),
                             "telefono": p.get("telefono", ""), "email": p.get("email", ""), "cbu": "", "activo": True}
            creados[p["documento"]] = cid
        return {"creados": creados, "existentes": existentes}

    monkeypatch.setattr(clientes_padron, "importar", _importar)
    monkeypatch.setattr(clientes_padron, "ficha", lambda cid: personas.get(cid))
    monkeypatch.setattr(clientes_padron, "copiar_documentos",
                        lambda cid, docs: {"guardados": len(docs), "repetidos": 0})
    return personas


def _ingresar(client) -> dict:
    """Corre el flujo SSO mock y devuelve el header con el token de sesión del portal."""
    r = client.get("/api/creditos/portal/auth/login")
    assert r.status_code == 200 and r.json()["mock"] is True
    state = r.json()["authorize_url"].split("state=")[1]
    cb = client.get("/api/creditos/portal/auth/callback",
                    params={"code": "mock-code", "state": state}, follow_redirects=False)
    assert cb.status_code in (302, 307)
    loc = cb.headers["location"]
    assert "/ingreso#token=" in loc
    return {"Authorization": f"Bearer {loc.split('#token=')[1]}"}


def test_flujo_sso_mock_emite_sesion(client):
    h = _ingresar(client)
    me = client.get("/api/creditos/portal/me", headers=h).json()
    assert me["sub"] == "mc-demo-30123456"
    assert me["email"] and me["nombre"]


def test_mock_authorize_redirige_al_callback(client):
    state = client.get("/api/creditos/portal/auth/login").json()["authorize_url"].split("state=")[1]
    r = client.get("/api/creditos/portal/auth/mock-authorize", params={"state": state}, follow_redirects=False)
    assert r.status_code in (302, 307)
    assert "/api/creditos/portal/auth/callback" in r.headers["location"]
    assert "code=mock-code" in r.headers["location"]


def test_state_invalido_rechazado(client):
    r = client.get("/api/creditos/portal/auth/callback",
                   params={"code": "x", "state": "no-es-un-state"}, follow_redirects=False)
    assert r.status_code == 400


def test_state_no_reutilizable(client):
    """H-158: el state OIDC es de un solo uso. Un segundo callback con el mismo state (replay dentro de la
    ventana de validez) se rechaza (400), aunque el JWT siga firmado y sin expirar."""
    state = client.get("/api/creditos/portal/auth/login").json()["authorize_url"].split("state=")[1]
    r1 = client.get("/api/creditos/portal/auth/callback", params={"code": "mock-code", "state": state}, follow_redirects=False)
    assert r1.status_code in (302, 307)   # primer uso: OK (redirect con token)
    r2 = client.get("/api/creditos/portal/auth/callback", params={"code": "mock-code", "state": state}, follow_redirects=False)
    assert r2.status_code == 400          # replay: rechazado


def test_el_login_guarda_el_desafio_en_el_servidor(client):
    """PKCE y el nonce OIDC se guardan del lado del servidor: al navegador sólo le llega el state
    firmado (y, con el proveedor real, el hash del verifier). El verifier nunca sale de acá."""
    from app import models_productos as mp
    from app.core.database import SessionLocal
    from app.core.security import decode_token

    url = client.get("/api/creditos/portal/auth/login").json()["authorize_url"]
    state = url.split("state=")[1]
    nonce = decode_token(state)["nonce"]
    with SessionLocal() as db:
        rec = db.get(mp.PPIdempotencia, f"oidc-state:{nonce}")
        assert rec is not None and rec.respuesta["code_verifier"]
        assert rec.respuesta["code_verifier"] not in url
        assert rec.respuesta["nonce"]

    client.get("/api/creditos/portal/auth/callback", params={"code": "mock-code", "state": state},
               follow_redirects=False)
    with SessionLocal() as db:      # consumido: el desafío no queda disponible para un replay
        assert db.get(mp.PPIdempotencia, f"oidc-state:{nonce}") is None


def test_callback_con_error_vuelve_al_portal_con_aviso(client):
    """El ciudadano cancela en Mi Catamarca: vuelve al login con un aviso, no a una pantalla de error."""
    r = client.get("/api/creditos/portal/auth/callback",
                   params={"error": "access_denied", "error_description": "El usuario canceló"},
                   follow_redirects=False)
    assert r.status_code in (302, 307) and "#error=sso" in r.headers["location"]


def _proveedor_bloqueado(monkeypatch):
    """Proveedor real cuyo /token lo rechaza Cloudflare (como pasa en producción)."""
    from app.api import portal as portal_api
    from app.services import mi_catamarca as mc

    class Bloqueado(mc.MiCatamarcaProvider):
        def __init__(self):
            self.intercambios = []

        def identidad_desde_code(self, code, desafio):
            self.intercambios.append({
                "paso": "token", "metodo": "POST", "url": "https://api-mi.catamarca.gob.ar/openid/token/",
                "solicitud": {"headers": {"Accept": "application/json"},
                              "datos": {"grant_type": "authorization_code", "client_secret": "[oculto, 40 caracteres]"}},
                "estado_http": 403, "respuesta": {"headers": {"cf-mitigated": "challenge"}, "cuerpo": "Just a moment..."},
                "duracion_ms": 120, "error": ""})
            raise RuntimeError("Client error '403 Forbidden'")

    monkeypatch.setattr(portal_api, "get_provider", lambda: Bloqueado())


def test_si_falla_el_canje_vuelve_al_portal_con_la_evidencia(client, monkeypatch):
    """El ciudadano ve en la pantalla de ingreso qué se le mandó a Mi Catamarca y qué respondió."""
    state = client.get("/api/creditos/portal/auth/login").json()["authorize_url"].split("state=")[1]
    _proveedor_bloqueado(monkeypatch)
    r = client.get("/api/creditos/portal/auth/callback", params={"code": "c", "state": state}, follow_redirects=False)
    assert r.status_code in (302, 307)
    loc = r.headers["location"]
    assert "/ingreso#error=sso&evidencia=" in loc and "403" not in loc
    intento = loc.split("evidencia=")[1]

    ev = client.get(f"/api/creditos/portal/auth/evidencia/{intento}")
    assert ev.status_code == 200
    e = ev.json()
    assert e["resultado"] == "ERROR" and "403 Forbidden" in e["error"]
    (llamada,) = e["llamadas"]
    assert llamada["url"].endswith("/openid/token/") and llamada["estado_http"] == 403
    assert llamada["respuesta"]["headers"]["cf-mitigated"] == "challenge"
    assert "vinculo" not in str(e)


def test_la_evidencia_solo_la_ve_el_navegador_que_ingreso(client, monkeypatch):
    state = client.get("/api/creditos/portal/auth/login").json()["authorize_url"].split("state=")[1]
    _proveedor_bloqueado(monkeypatch)
    loc = client.get("/api/creditos/portal/auth/callback", params={"code": "c", "state": state},
                     follow_redirects=False).headers["location"]
    intento = loc.split("evidencia=")[1]
    client.cookies.clear()
    assert client.get(f"/api/creditos/portal/auth/evidencia/{intento}").status_code == 404
    assert client.get("/api/creditos/portal/auth/evidencia/" + "0" * 32).status_code == 404


def test_con_el_mock_no_se_guarda_evidencia(client):
    from app import models_productos as mp
    from app.core.database import SessionLocal
    with SessionLocal() as db:
        antes = db.query(mp.PortalSsoIntercambio).count()
    _ingresar(client)
    with SessionLocal() as db:
        assert db.query(mp.PortalSsoIntercambio).count() == antes


def test_callback_sin_parametros_es_400(client):
    assert client.get("/api/creditos/portal/auth/callback", follow_redirects=False).status_code == 400


def test_realms_separados(client):
    """Un token de portal NO abre el backoffice; un token interno NO abre el portal."""
    h_portal = _ingresar(client)
    # Portal → interno: rechazado.
    assert client.get("/api/creditos/creditos/lineas", headers=h_portal).status_code == 401
    # Interno → portal: rechazado.
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    h_int = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/creditos/portal/me", headers=h_int).status_code == 401
    # Sin token: rechazado.
    assert client.get("/api/creditos/portal/me").status_code == 401


def test_simulador_usa_producto_nuevo_y_motor_unico(client):
    """El simulador del portal corre sobre PRODUCTOS PUBLICADOS (product builder) y usa el mismo
    `cronograma` que la simulación/originación del backoffice: mismo total (simulado == contratado)."""
    h = _ingresar(client)
    prods = client.get("/api/creditos/portal/productos", headers=h).json()
    assert prods, "debe haber al menos un producto PUBLICADO y vigente"
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    # Para CADA producto publicado (incluida la tasa variable): portal == simulación pp interna.
    for p in prods:
        assert p["tna"] >= 0
        monto = min(max(500000.0, p["monto_min"]), p["monto_max"])
        plazo = min(max(12, p["plazo_min"]), p["plazo_max"])
        sim_portal = client.post("/api/creditos/portal/simular", headers=h,
                                 json={**CONSENT, "producto_id": p["id"], "monto": monto, "plazo": plazo}).json()
        assert sim_portal["cantidad_cuotas"] == plazo
        assert sim_portal["total_a_pagar"] > 0
        sim_int = client.post(f"/api/creditos/productos/{p['id']}/simulaciones", headers=hi,
                              json={"monto": monto, "plazo": plazo}).json()
        # Mismo motor y misma TNA base (fija o índice+margen) → mismo total al centavo.
        assert round(sim_portal["total_a_pagar"], 2) == round(sim_int["totalCuotas"], 2)


def test_login_no_requiere_token(client):
    assert client.get("/api/creditos/portal/auth/login").status_code == 200


def _un_producto(client, h):
    return client.get("/api/creditos/portal/productos", headers=h).json()[0]


# CBU + consentimientos + identidad declarada, obligatorios para enviar (se ignoran en /simular). H-162.
VIDEOS = ["video1", "video2", "video3"]   # los obligatorios por defecto (config `portal_videos`)
# La solicitud pide fecha de nacimiento (la edad se calcula) y contacto del ciudadano.
NACIMIENTO_40 = f"{date.today().year - 40}-01-01"
CONSENT = {"cbu": "2850590940090418135201", "acepta_terminos": True, "acepta_datos": True,
           "apellido": "PEREZ", "nombre": "JUAN CARLOS", "cuil": "20301234563", "videos_vistos": VIDEOS,
           "fecha_nacimiento": NACIMIENTO_40, "email": "juan@example.com", "telefono": "3834123456"}


def test_videos_obligatorios_del_paso_4(client):
    """El portal lista los videos que hay que ver completos antes de confirmar."""
    h = _ingresar(client)
    vs = client.get("/api/creditos/portal/videos", headers=h).json()
    assert [v["id"] for v in vs] == VIDEOS
    assert vs[0] == {"id": "video1", "titulo": "Video 1", "url": "/portal-creditos/videos/video1.mp4"}
    assert client.get("/api/creditos/portal/videos").status_code == 401   # sólo con sesión del ciudadano


def test_no_se_envia_sin_ver_todos_los_videos(client):
    """Aunque se llame a la API salteando el portal, sin los tres videos vistos no hay solicitud; con
    ellos, queda registrado en la solicitud que los vio (auditoría)."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    base = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": 12}
    for vistos in ([], ["video1", "video2"], ["video1", "video2", "otro"]):
        r = client.post("/api/creditos/portal/solicitudes", headers=h, json={**base, "videos_vistos": vistos})
        assert r.status_code == 422 and "videos" in r.json()["detail"]
    r = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "vid-ok"}, json=base)
    assert r.status_code == 201, r.text
    from app.core.database import SessionLocal
    from app import models_productos as _m
    with SessionLocal() as db:
        sol = db.query(_m.PPSolicitud).filter_by(numero=r.json()["numero"]).one()
        assert sol.datos_adicionales["videos_vistos"]["videos"] == VIDEOS


def test_sin_videos_configurados_no_se_exigen(client, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "portal_videos", "")
    h = _ingresar(client)
    assert client.get("/api/creditos/portal/videos", headers=h).json() == []
    p = _un_producto(client, h)
    r = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "vid-none"},
                    json={**CONSENT, "videos_vistos": [], "producto_id": p["id"], "monto": 500000.0, "plazo": 12})
    assert r.status_code == 201, r.text


def test_enviar_exige_identidad_declarada(client):
    """H-162: Mi Catamarca sólo confirma que la persona existe; el ciudadano DECLARA apellido/nombre/DNI.
    Enviar sin ellos (o con DNI inválido) da 422; el DNI declarado queda en cliente_datos."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    base = {"cbu": "2850590940090418135201", "acepta_terminos": True, "acepta_datos": True,
            "producto_id": p["id"], "monto": 500000.0, "plazo": 12, "videos_vistos": VIDEOS,
            "fecha_nacimiento": NACIMIENTO_40, "email": "ana@example.com", "telefono": "3834765432"}
    # sin apellido/nombre → 422
    assert client.post("/api/creditos/portal/solicitudes", headers=h, json=base).status_code == 422
    # CUIL corto, o con el dígito verificador mal → 422
    for cuil in ("123", "27-27345678-0"):
        r = client.post("/api/creditos/portal/solicitudes", headers=h,
                        json={**base, "apellido": "GOMEZ", "nombre": "ANA", "cuil": cuil})
        assert r.status_code == 422 and "CUIL" in r.text, r.text
    # completo → 201, con la identidad declarada, el CUIL normalizado y el DNI que sale de él
    r = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "idc-1"},
                    json={**base, "apellido": "GOMEZ", "nombre": "ANA", "cuil": "20-30123456-3"})
    assert r.status_code == 201, r.text
    numero = r.json()["numero"]
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    s = next(x for x in client.get("/api/creditos/solicitudes", headers={"Authorization": f"Bearer {tok}"}).json()["items"]
             if x["numero"] == numero)
    assert s["clienteDatos"]["apellido_nombre"] == "GOMEZ, ANA"
    assert (s["clienteDatos"]["cuil"], s["clienteDatos"]["dni"]) == ("20301234563", "30123456")
    assert s["clienteCuil"] == "20301234563"


def test_ciudadano_envia_solicitud_cae_en_inbox(client):
    """Fase 2: el ciudadano envía la solicitud → PPSolicitud EN_EVALUACION en el Inbox del backoffice."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    monto = min(max(500000.0, p["monto_min"]), p["monto_max"])
    plazo = min(max(12, p["plazo_min"]), p["plazo_max"])

    r = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "sol-portal-1"},
                    json={**CONSENT, "producto_id": p["id"], "monto": monto, "plazo": plazo})
    assert r.status_code == 201, r.text
    sol = r.json()
    assert sol["estado"] == "EN_EVALUACION" and sol["numero"].startswith("SOL-")
    assert sol["cuota_estimada"] > 0   # la cuota que vio al simular queda guardada (no depende de elegibilidad)

    # El ciudadano ve la suya en "mis solicitudes".
    mias = client.get("/api/creditos/portal/solicitudes", headers=h).json()
    assert any(s["numero"] == sol["numero"] for s in mias)

    # Aparece en el backoffice: listado de solicitudes y en el Inbox de aprobaciones.
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    back = client.get("/api/creditos/solicitudes", headers=hi, params={"estado": "EN_EVALUACION"}).json()
    match = next(s for s in back["items"] if s["numero"] == sol["numero"])
    assert match["origen"] == "PORTAL" and match["estado"] == "EN_EVALUACION"
    inbox = client.get("/api/creditos/aprobaciones/inbox", headers=hi).json()
    assert any(str(sol["numero"]) in str(it) for it in inbox.get("items", inbox if isinstance(inbox, list) else []))


def test_envio_solicitud_es_idempotente(client):
    """Un doble-clic con la misma Idempotency-Key crea UNA sola solicitud."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    body = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])}
    hk = {**h, "Idempotency-Key": "sol-dup-1"}
    n1 = client.post("/api/creditos/portal/solicitudes", headers=hk, json=body).json()["numero"]
    n2 = client.post("/api/creditos/portal/solicitudes", headers=hk, json=body).json()["numero"]
    assert n1 == n2
    assert len(client.get("/api/creditos/portal/solicitudes", headers=h).json()) == 1


def test_solicitud_guarda_destino(client):
    """El destino del crédito (opcional) se normaliza a su código, se persiste y el detalle lo muestra
    con su etiqueta; un destino desconocido se ignora (queda vacío)."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    base = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])}
    # 'vivienda' (minúsculas) → VIVIENDA → etiqueta.
    n1 = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "dest-ok"},
                     json={**base, "destino": "vivienda"}).json()["numero"]
    assert client.get(f"/api/creditos/portal/solicitudes/{n1}", headers=h).json()["destino"] == "Vivienda / refacción"
    # Destino desconocido → se ignora (detalle vacío).
    n2 = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "dest-bad"},
                     json={**base, "destino": "lo-que-sea"}).json()["numero"]
    assert client.get(f"/api/creditos/portal/solicitudes/{n2}", headers=h).json()["destino"] == ""


def test_mis_creditos_y_notificaciones(client):
    """Punto 2: el ciudadano ve el crédito otorgado (a partir de su solicitud), sus cuotas y notificaciones."""
    h = _ingresar(client)
    # Producto WEB-elegible para empleado público (Personal Flexible): el ciudadano envía la solicitud.
    prods = client.get("/api/creditos/portal/productos", headers=h).json()
    p = next((x for x in prods if "Flexible" in x["nombre"]), None)
    if p is None:
        import pytest as _pt; _pt.skip("no hay producto WEB-elegible sembrado")
    body = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": min(max(12, p["plazo_min"]), p["plazo_max"]),
            "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01"}
    numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "mc-1"}, json=body).json()["numero"]

    # Antes de originar: no hay créditos.
    assert client.get("/api/creditos/portal/creditos", headers=h).json() == []

    # Backoffice: aprobar la solicitud del portal y originarla como contrato.
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    # H-203: el cliente del portal es NO_REGISTRADO → hay que darlo de alta en el maestro antes de aprobar.
    client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={})
    ap = client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})
    assert ap.status_code == 200 and ap.json()["estado"] == "APROBADA", ap.text
    otorgar(sid)   # la resolución de Despacho, antes de originar
    orig = client.post("/api/creditos/contratos/originar", headers=hi, json={
        "producto_id": p["id"], "cliente_nombre": "JUAN CARLOS PEREZ", "monto": 500000, "plazo": body["plazo"],
        "solicitud_pp_id": sid, "desembolsar": True})
    assert orig.status_code == 201, orig.text

    # El ciudadano ve su crédito, sus cuotas y sus notificaciones.
    creds = client.get("/api/creditos/portal/creditos", headers=h).json()
    assert len(creds) == 1
    cr = creds[0]
    assert cr["cuotas_total"] == body["plazo"] and cr["proxima"] is not None
    det = client.get(f"/api/creditos/portal/creditos/{cr['contrato']}", headers=h).json()
    assert len(det["cuotas"]) == body["plazo"] and all("estado" in q for q in det["cuotas"])
    notis = client.get("/api/creditos/portal/notificaciones", headers=h).json()
    assert any(n["tipo"] == "otorgado" for n in notis)
    # Owner-scoping: un crédito inexistente/ajeno → 404.
    assert client.get("/api/creditos/portal/creditos/CTO-9999-99999", headers=h).status_code == 404


def test_originacion_web_es_revision_y_bloquea_sin_datos(client):
    """Canal web (H-134): la originación es una revisión. La solicitud llega con identidad (DNI de
    Mi Catamarca) + CBU → 'lista para liquidar'. Si falta un dato obligatorio, originar se bloquea (422)."""
    h = _ingresar(client)
    prods = client.get("/api/creditos/portal/productos", headers=h).json()
    p = next((x for x in prods if "Flexible" in x["nombre"]), None)
    if p is None:
        import pytest as _pt; _pt.skip("no hay producto WEB-elegible sembrado")
    body = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": min(max(12, p["plazo_min"]), p["plazo_max"]),
            "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01"}
    numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "rev-1"}, json=body).json()["numero"]

    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    s = next(x for x in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if x["numero"] == numero)
    sid = s["id"]
    # Revisión: aplica al canal web, viene el CUIL declarado y el CBU → lista para liquidar.
    dl = s["datosLiquidacion"]
    assert dl["aplica"] is True and dl["lista"] is True, dl
    assert s["clienteDatos"]["dni"] == "30123456"      # el documento de Mi Catamarca viajó (ya no vacío)
    # H-203: registrar el cliente en el maestro (alta) antes de aprobar.
    client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={})
    client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})

    # Si se pierde un dato obligatorio (el CUIL del cliente en el maestro), la originación se bloquea.
    from app.core.database import SessionLocal
    from app import models_productos as _m
    from app import models as _mm
    with SessionLocal() as db:
        sol = db.query(_m.PPSolicitud).filter_by(numero=numero).first()
        cli = db.get(_mm.Cliente, sol.cliente_id)
        cli.cuil = ""; db.commit()
    otorgar(sid)   # la resolución de Despacho, antes de originar
    blocked = client.post("/api/creditos/contratos/originar", headers=hi, json={
        "producto_id": p["id"], "cliente_nombre": "JUAN CARLOS PEREZ", "monto": 500000, "plazo": body["plazo"],
        "solicitud_pp_id": sid, "desembolsar": True})
    assert blocked.status_code == 422 and "CUIL" in blocked.json()["detail"], blocked.text


def test_originacion_deja_a_liquidar_y_lote_desembolsa(client):
    """H-135: originar desde una solicitud (canal web) deja el contrato A_LIQUIDAR aunque se pida
    desembolsar; el lote de liquidación lo agrupa por día y al liquidarlo pasa a ACTIVO."""
    h = _ingresar(client)
    p = next((x for x in client.get("/api/creditos/portal/productos", headers=h).json() if "Flexible" in x["nombre"]), None)
    if p is None:
        import pytest as _pt; _pt.skip("sin producto WEB-elegible")
    body = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": 12, "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01"}
    numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "lote-t"}, json=body).json()["numero"]
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={})   # H-203: alta en maestro antes de aprobar
    client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})
    otorgar(sid)   # la resolución de Despacho, antes de originar
    cto = client.post("/api/creditos/contratos/originar", headers=hi, json={
        "producto_id": p["id"], "cliente_nombre": "JUAN CARLOS PEREZ", "monto": 500000, "plazo": 12,
        "segmento": "AGENTE_PUBLICO", "canal": "WEB", "solicitud_pp_id": sid, "desembolsar": True}).json()
    # Aunque se pida desembolsar, al venir de una solicitud el contrato queda A_LIQUIDAR (no se desembolsa).
    assert cto["estado"] == "A_LIQUIDAR", cto

    hoy = date.today().isoformat()
    lote = next(l for l in client.get("/api/creditos/contratos/lotes-liquidacion", headers=hi).json()["items"] if l["fecha"] == hoy)
    assert any(c["numero"] == cto["numero_contrato"] for c in lote["contratos"])

    r = client.post("/api/creditos/contratos/liquidar-lote", headers=hi, json={"fecha": hoy}).json()
    assert cto["numero_contrato"] in r["desembolsados"], r
    assert client.get(f"/api/creditos/contratos/{cto['id']}", headers=hi).json()["estado"] == "ACTIVO"


def test_alta_maestro_completa_cuil(client, monkeypatch):
    """H-137: el alta de una solicitud express valida el CUIL (11 díg.) y da de alta a la persona en el
    PADRÓN (módulo Clientes) con el CUIL/DNI que confirmó el asesor; la solicitud pasa a REGISTRADA."""
    from app.core import clientes_padron
    monkeypatch.setattr(clientes_padron, "importar",
                        lambda personas: {"creados": {personas[0]["documento"]: 5501}, "existentes": {}})
    monkeypatch.setattr(clientes_padron, "ficha", lambda cid: {
        "client_id": cid, "nombre": "JUAN CARLOS PEREZ", "documento": "20301234567",
        "domicilio": "", "localidad": "", "telefono": "", "email": "", "cbu": "", "activo": True})
    h = _ingresar(client)
    p = _un_producto(client, h)
    body = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])}
    numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "alta-t"}, json=body).json()["numero"]
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    s = next(x for x in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if x["numero"] == numero)
    assert s["solicitanteTipo"] == "NO_REGISTRADO" and s["clienteDatos"]["dni"] == "30123456"
    # CUIL inválido → 422.
    bad = client.post(f"/api/creditos/solicitudes/{s['id']}/promover-cliente", headers=hi, json={"cuil": "123"})
    assert bad.status_code == 422 and "CUIL" in bad.json()["detail"]
    # CUIL válido (con guiones) → cliente registrado con cuil/dni normalizados.
    r = client.post(f"/api/creditos/solicitudes/{s['id']}/promover-cliente", headers=hi,
                    json={"cuil": "20-30123456-7", "dni": "30123456", "apellido_nombre": "JUAN CARLOS PEREZ"})
    assert r.status_code == 200 and r.json()["solicitud"]["solicitanteTipo"] == "REGISTRADO", r.text
    cid = r.json()["clienteId"]
    from app.core.database import SessionLocal
    from app import models as _mm
    assert cid == 5501                                   # el id lo asigna el padrón
    with SessionLocal() as db:
        cli = db.get(_mm.Cliente, cid)                   # y acá queda el espejo
        assert cli.cuil == "20301234567" and cli.apellido_nombre == "JUAN CARLOS PEREZ"


def test_no_aprobar_cliente_no_registrado(client):
    """H-203: una solicitud de cliente NO registrado (portal/express) no se puede aprobar hasta darlo de
    alta en el maestro (o vincular uno existente); recién ahí se aprueba."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    body = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])}
    numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "noreg-t"}, json=body).json()["numero"]
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    r = client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})
    assert r.status_code == 409 and "registrado" in r.json()["detail"].lower(), r.text
    client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={})
    ok = client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})
    assert ok.status_code == 200 and ok.json()["estado"] == "APROBADA", ok.text


def test_lote_marca_pendientes_de_aprobacion(client):
    """H-139: con el workflow DESEMBOLSO activo, liquidar el lote deja los contratos esperando aprobación
    (no se desembolsan) y el lote los marca `pendienteAprobacion`."""
    h = _ingresar(client)
    p = next((x for x in client.get("/api/creditos/portal/productos", headers=h).json() if "Flexible" in x["nombre"]), None)
    if p is None:
        import pytest as _pt; _pt.skip("sin producto WEB-elegible")
    from tests.config_falsa import CONFIG
    CONFIG.activar("DESEMBOLSO")   # regla del workflow, en Configuraciones
    try:
        body = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": 12, "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01"}
        numero = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "pend-t"}, json=body).json()["numero"]
        tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
        hi = {"Authorization": f"Bearer {tok}"}
        sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
        client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={})   # H-203: alta en maestro antes de aprobar
        client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hi, json={"accion": "aprobar"})
        otorgar(sid)   # la resolución de Despacho, antes de originar
        cto = client.post("/api/creditos/contratos/originar", headers=hi, json={
            "producto_id": p["id"], "cliente_nombre": "JUAN CARLOS PEREZ", "monto": 500000, "plazo": 12,
            "segmento": "AGENTE_PUBLICO", "canal": "WEB", "solicitud_pp_id": sid}).json()
        hoy = date.today().isoformat()
        res = client.post("/api/creditos/contratos/liquidar-lote", headers=hi, json={"fecha": hoy}).json()
        assert cto["numero_contrato"] in res["pendientesAprobacion"]
        assert cto["numero_contrato"] not in res["desembolsados"]
        lote = next(l for l in client.get("/api/creditos/contratos/lotes-liquidacion", headers=hi).json()["items"] if l["fecha"] == hoy)
        ct = next(x for x in lote["contratos"] if x["numero"] == cto["numero_contrato"])
        assert ct["pendienteAprobacion"] is True and lote["pendientes"] >= 1
        assert client.get(f"/api/creditos/contratos/{cto['id']}", headers=hi).json()["estado"] == "A_LIQUIDAR"
    finally:
        CONFIG.activar("DESEMBOLSO", False)


def test_pre_aprobado_respeta_afectacion(client):
    """El pre-aprobado devuelve el mayor monto cuya cuota no supera la afectación (≤ %·sueldo)."""
    h = _ingresar(client)
    p = next((x for x in client.get("/api/creditos/portal/productos", headers=h).json() if "Flexible" in x["nombre"]), None)
    if p is None:
        import pytest as _pt; _pt.skip("sin producto")
    sueldo, plazo = 900000, 18
    r = client.post("/api/creditos/portal/pre-aprobado", headers=h,
                    json={"producto_id": p["id"], "plazo": plazo, "sueldo": sueldo, "afectacion_max": 30}).json()
    assert p["monto_min"] <= r["monto_maximo"] <= p["monto_max"]
    assert r["afectacion"] <= 30.5   # la cuota del máximo no supera el margen (±redondeo)
    # Simular ese monto máximo da una cuota que respeta la afectación.
    sim = client.post("/api/creditos/portal/simular", headers=h,
                      json={**CONSENT, "producto_id": p["id"], "monto": r["monto_maximo"], "plazo": plazo, "sueldo": sueldo}).json()
    assert sim["afectacion"] <= 31


def test_haberes_mock_disponible(client):
    """Sin API real configurada, /portal/haberes devuelve el mock (datos demo para autocompletar)."""
    h = _ingresar(client)
    r = client.get("/api/creditos/portal/haberes", headers=h).json()
    assert r["disponible"] is True and r["fuente"] == "mock"
    assert r["sueldo"] and r["antiguedad_meses"] and r["segmento"]


def test_solicitud_registra_fuente_de_haberes(client):
    """La solicitud guarda si los haberes fueron declarados o verificados (Mi Catamarca)."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    body = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"]),
            "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01", "sueldo": 920000, "haberes_fuente": "micatamarca"}
    num = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "hab-1"}, json=body).json()["numero"]
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    back = client.get("/api/creditos/solicitudes", headers={"Authorization": f"Bearer {tok}"}).json()
    match = next(s for s in back["items"] if s["numero"] == num)
    assert match["datosAdicionales"]["haberes_fuente"] == "micatamarca"


def test_simular_con_datos_evalua_elegibilidad_y_afectacion(client):
    """Fase 3: con datos declarados, la simulación devuelve elegibilidad + afectación (cuota/sueldo)."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    monto = min(max(500000.0, p["monto_min"]), p["monto_max"])
    plazo = min(max(12, p["plazo_min"]), p["plazo_max"])
    r = client.post("/api/creditos/portal/simular", headers=h, json={
        **CONSENT, "producto_id": p["id"], "monto": monto, "plazo": plazo,
        "segmento": "AGENTE_PUBLICO", "fecha_nacimiento": f"{date.today().year - 40}-01-01", "antiguedad_meses": 60, "sueldo": 900000}).json()
    assert r["elegible"] in (True, False)          # declaró datos → se evaluó
    assert r["afectacion"] is not None and r["afectacion"] > 0
    # Sin datos → elegible None, afectación None.
    r2 = client.post("/api/creditos/portal/simular", headers=h,
                     json={"producto_id": p["id"], "monto": monto, "plazo": plazo}).json()
    assert r2["elegible"] is None and r2["afectacion"] is None


def test_solicitud_guarda_datos_y_detalle(client):
    """La solicitud guarda los datos declarados; el detalle trae el cronograma y los datos."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    body = {**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"]),
            "segmento": "DOCENTE", "fecha_nacimiento": f"{date.today().year - 35}-01-01", "antiguedad_meses": 24, "sueldo": 800000}
    sol = client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "f3-1"}, json=body).json()
    det = client.get(f"/api/creditos/portal/solicitudes/{sol['numero']}", headers=h).json()
    assert det["segmento"] == "DOCENTE" and det["edad"] == 35 and det["fecha_nacimiento"] == f"{date.today().year - 35}-01-01" and det["antiguedad_meses"] == 24
    assert det["sueldo"] == 800000 and det["afectacion"] is not None
    assert len(det["cuotas"]) == body["plazo"] and det["total_a_pagar"] > 0
    # El backoffice ve el segmento declarado.
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    back = client.get("/api/creditos/solicitudes", headers={"Authorization": f"Bearer {tok}"}).json()
    match = next(s for s in back["items"] if s["numero"] == sol["numero"])
    assert match["segmento"] == "DOCENTE" and match["edad"] == 35


def test_detalle_404_ajeno(client):
    h = _ingresar(client)
    assert client.get("/api/creditos/portal/solicitudes/SOL-9999-99999", headers=h).status_code == 404


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 200   # bytes con content-type image/png


def _crear_sol(client, h):
    p = _un_producto(client, h)
    return client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": f"doc-{p['id']}"},
                       json={**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
                             "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])}).json()["numero"]


def test_documento_subir_listar_descargar(client):
    """El ciudadano adjunta un documento a su solicitud; lo lista y lo descarga; el asesor también."""
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                    files={"archivo": ("dni.png", PNG, "image/png")}, data={"tipo": "DNI_FRENTE"})
    assert r.status_code == 201, r.text
    doc = r.json()
    assert doc["tipo"] == "DNI_FRENTE" and doc["tamano"] == len(PNG)

    lst = client.get(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h).json()
    assert lst["puede_subir"] is True and len(lst["items"]) == 1

    dl = client.get(f"/api/creditos/portal/solicitudes/{numero}/documentos/{doc['id']}", headers=h)
    assert dl.status_code == 200 and dl.content == PNG and dl.headers["content-type"].startswith("image/png")

    # El backoffice ve y descarga el documento (por el id de la solicitud).
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    assert len(client.get(f"/api/creditos/solicitudes/{sid}/documentos", headers=hi).json()["items"]) == 1
    assert client.get(f"/api/creditos/solicitudes/{sid}/documentos/{doc['id']}", headers=hi).content == PNG


def test_documento_con_nombre_no_ascii_se_abre(client):
    """Regresión: las capturas de macOS traen un espacio angosto (U+202F) antes de "a. m."; el nombre iba
    tal cual al encabezado Content-Disposition (sólo latin-1) y abrir el documento daba 500, tanto en el
    portal como en la plataforma. Ahora va en UTF-8 (filename*) con un respaldo ASCII."""
    from urllib.parse import quote
    nombre = "Captura de pantalla 2026-09-22 a la(s) 11.46.03\u202fa.\u00a0m. — Peña.png"
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    doc = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                      files={"archivo": (nombre, PNG, "image/png")}, data={"tipo": "DNI_FRENTE"}).json()
    dl = client.get(f"/api/creditos/portal/solicitudes/{numero}/documentos/{doc['id']}", headers=h)
    assert dl.status_code == 200 and dl.content == PNG
    cd = dl.headers["content-disposition"]
    assert cd.startswith("inline; filename=\"Captura de pantalla") and f"filename*=UTF-8''{quote(doc['nombre'], safe='')}" in cd

    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    r = client.get(f"/api/creditos/solicitudes/{sid}/documentos/{doc['id']}", headers=hi)
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"].startswith("image/png")


def _sol_portal_con_docs(client):
    """Solicitud del portal (express) con DNI y recibo adjuntos; devuelve (numero, sid, headers backoffice)."""
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    for nombre, tipo, ct, contenido in (("dni.png", "DNI_FRENTE", "image/png", PNG),
                                        ("recibo.pdf", "RECIBO", "application/pdf", b"%PDF-1.4\n" + b"1" * 100)):
        client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                    files={"archivo": (nombre, contenido, ct)}, data={"tipo": tipo})
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    return numero, sid, hi


def _padron_falso(monkeypatch, cliente_id=4321):
    """Módulo Clientes simulado: alta en el padrón, ficha y guardado de documentos (idempotente)."""
    from app.core import clientes_padron
    estado = {"importados": [], "guardados": {}}

    def importar(personas):
        estado["importados"].append(personas)
        return {"creados": {personas[0]["documento"]: cliente_id}, "existentes": {}}

    def copiar(cid, docs):
        ya = estado["guardados"].setdefault(cid, set())
        nuevos = [d for d in docs if d["contenido_base64"] not in ya]
        ya.update(d["contenido_base64"] for d in docs)
        estado.setdefault("lotes", []).append((cid, docs))
        return {"guardados": len(nuevos), "repetidos": len(docs) - len(nuevos)}

    monkeypatch.setattr(clientes_padron, "importar", importar)
    monkeypatch.setattr(clientes_padron, "copiar_documentos", copiar)
    monkeypatch.setattr(clientes_padron, "ficha", lambda cid: {
        "client_id": cid, "nombre": "PEREZ, JUAN CARLOS", "documento": "20301234569", "domicilio": "Sarmiento 100",
        "localidad": "Catamarca", "telefono": "3834000000", "email": "juan@example.com", "cbu": "", "activo": True})
    return estado


def test_crear_cliente_desde_la_solicitud_lleva_datos_y_documentos(client, monkeypatch):
    """El asesor crea el cliente en el módulo Clientes con lo que trajo la solicitud (completando el CUIL y el
    contacto) y los adjuntos del ciudadano quedan guardados en la ficha del cliente."""
    import base64
    estado = _padron_falso(monkeypatch)
    numero, sid, hi = _sol_portal_con_docs(client)
    r = client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={
        "cuil": "20-30123456-9", "telefono": "3834000000", "domicilio": "Sarmiento 100", "localidad": "Catamarca"})
    assert r.status_code == 200, r.text
    assert r.json()["clienteId"] == 4321 and r.json()["documentos"] == {"guardados": 2, "repetidos": 0}
    persona = estado["importados"][0][0]
    assert persona["documento"] == "20301234569" and persona["tipo_documento"] == "CUIL"
    assert persona["apellido"] == "PEREZ" and persona["nombres"] == "JUAN CARLOS"
    assert persona["telefono"] == "3834000000" and persona["localidad"] == "Catamarca"
    assert persona["email"]                     # el mail del ciudadano (Mi Catamarca) viaja solo
    cid, docs = estado["lotes"][0]
    assert cid == 4321 and [d["tipo"] for d in docs] == ["DNI_FRENTE", "RECIBO"]
    assert {d["origen"] for d in docs} == {f"Solicitud {numero}"}
    assert base64.b64decode(docs[0]["contenido_base64"]) == PNG


def test_guardar_documentos_en_el_cliente_es_idempotente(client, monkeypatch):
    estado = _padron_falso(monkeypatch)
    _, sid, hi = _sol_portal_con_docs(client)
    # sin cliente todavía → primero hay que crearlo o vincularlo
    assert client.post(f"/api/creditos/solicitudes/{sid}/documentos/copiar-al-cliente", headers=hi).status_code == 409
    client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={"cuil": "20301234569"})
    r = client.post(f"/api/creditos/solicitudes/{sid}/documentos/copiar-al-cliente", headers=hi)
    assert r.status_code == 200 and r.json() == {"clienteId": 4321, "guardados": 0, "repetidos": 2}
    assert len(estado["lotes"]) == 2


def test_vincular_un_cliente_existente_tambien_guarda_los_documentos(client, monkeypatch):
    estado = _padron_falso(monkeypatch)
    _, sid, hi = _sol_portal_con_docs(client)
    cid = client.get("/api/creditos/clientes", headers=hi).json()["items"][0]["id"]
    r = client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={"cliente_id": cid})
    assert r.status_code == 200 and r.json()["documentos"]["guardados"] == 2
    assert estado["lotes"][0][0] == cid


def test_si_clientes_no_guarda_los_documentos_el_alta_igual_queda(client, monkeypatch):
    """El alta no se deshace porque falle la copia de documentos: se informa y se puede reintentar."""
    from app.core import clientes_padron
    _padron_falso(monkeypatch)

    def cae(_cid, _docs):
        raise clientes_padron.PadronNoDisponible("timeout")

    monkeypatch.setattr(clientes_padron, "copiar_documentos", cae)
    _, sid, hi = _sol_portal_con_docs(client)
    r = client.post(f"/api/creditos/solicitudes/{sid}/promover-cliente", headers=hi, json={"cuil": "20301234569"})
    assert r.status_code == 200 and r.json()["solicitud"]["solicitanteTipo"] == "REGISTRADO"
    assert "No se pudieron copiar" in r.json()["documentos"]["error"]
    assert client.post(f"/api/creditos/solicitudes/{sid}/documentos/copiar-al-cliente", headers=hi).status_code == 503


def test_documento_valida_formato_y_owner(client):
    """Rechaza formatos no permitidos (422) y solicitudes ajenas (404); permite borrar el propio."""
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    bad = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                      files={"archivo": ("virus.exe", b"MZ...", "application/octet-stream")})
    assert bad.status_code == 422
    assert client.post("/api/creditos/portal/solicitudes/SOL-9999-99999/documentos", headers=h,
                       files={"archivo": ("x.png", PNG, "image/png")}).status_code == 404
    doc = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                      files={"archivo": ("recibo.pdf", b"%PDF-1.4 " + b"0" * 50, "application/pdf")},
                      data={"tipo": "RECIBO"}).json()
    assert client.delete(f"/api/creditos/portal/solicitudes/{numero}/documentos/{doc['id']}", headers=h).status_code == 200
    assert len(client.get(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h).json()["items"]) == 0


def test_un_solo_documento_de_cada_uno_de_los_pedidos(client):
    """El ciudadano adjunta exactamente un DNI frente, un DNI dorso y un recibo: ni otros tipos, ni un
    segundo del mismo (aunque llame a la API salteando el portal)."""
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    url = f"/api/creditos/portal/solicitudes/{numero}/documentos"
    subir = lambda tipo, nombre="x.png": client.post(url, headers=h, files={"archivo": (nombre, PNG, "image/png")},
                                                      data={"tipo": tipo} if tipo is not None else None)
    for tipo in ("OTRO", "LIBRETA", None):            # sin tipo cae en OTRO
        r = subir(tipo)
        assert r.status_code == 422 and "DNI" in r.json()["detail"]
    for tipo in ("DNI_FRENTE", "DNI_DORSO", "SELFIE_DNI", "RECIBO",
                 "CERTIFICADO_SERVICIOS", "CONSTANCIA_CBU"):
        assert subir(tipo).status_code == 201
    r = subir("DNI_FRENTE", "otra-foto.png")
    assert r.status_code == 409 and "Ya adjuntaste «DNI (frente)»" in r.json()["detail"]
    r = subir("SELFIE_DNI", "otra-selfie.png")
    assert r.status_code == 409 and "Ya adjuntaste «Selfie con el DNI en la mano»" in r.json()["detail"]
    r = subir("CONSTANCIA_CBU", "otro-cbu.png")
    assert r.status_code == 409 and "Ya adjuntaste «Constancia de CBU»" in r.json()["detail"]
    tipos = [d["tipo"] for d in client.get(url, headers=h).json()["items"]]
    assert sorted(tipos) == ["CERTIFICADO_SERVICIOS", "CONSTANCIA_CBU", "DNI_DORSO", "DNI_FRENTE",
                             "RECIBO", "SELFIE_DNI"]


def test_mis_solicitudes_solo_las_propias(client):
    """'Mis solicitudes' devuelve sólo las del ciudadano autenticado; un token interno no entra."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    client.post("/api/creditos/portal/solicitudes", headers={**h, "Idempotency-Key": "k1"},
                json={**CONSENT, "producto_id": p["id"], "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
                      "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])})
    assert client.get("/api/creditos/portal/solicitudes", headers=h).status_code == 200
    # Realm: un token interno no puede usar el endpoint del portal.
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    assert client.get("/api/creditos/portal/solicitudes", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def _bo(client):
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def _publicar_con_canales(client, hb, nombre, canales, cfg=None, **extra):
    """Crea y publica (backoffice) un producto con Disponibilidad → canales dados (+ reglas extra)."""
    pid = client.post("/api/creditos/productos", headers=hb, json={"nombre": nombre}).json()["id"]
    if cfg:
        base = client.get(f"/api/creditos/productos/{pid}", headers=hb).json()["cfg"]
        assert client.put(f"/api/creditos/productos/{pid}/config", headers=hb,
                          json={**base, **cfg}).status_code == 200
    det = client.get(f"/api/creditos/productos/{pid}", headers=hb).json()
    comps = [{"codigo": c["codigo"], "config": c["config"], "activo": c["activo"], "heredado": c.get("heredado", False)}
             for c in det["componentes"]]
    av = next((c for c in comps if c["codigo"] == "AVAILABILITY"), None)
    if av is None:
        av = {"codigo": "AVAILABILITY", "config": {}, "activo": True, "heredado": False}; comps.append(av)
    av["activo"] = True
    av["config"] = {**(av["config"] or {}), "canales": canales, **extra}
    assert client.put(f"/api/creditos/productos/{pid}/config", headers=hb, json={**det["cfg"], "componentes": comps}).status_code == 200
    for acc in ("revisar", "aprobar", "publicar"):
        url = f"/api/creditos/productos/{pid}/" + ("publicar" if acc == "publicar" else "estado")
        assert client.post(url, headers=hb, json={"accion": acc}).status_code == 200
    return pid


def test_canal_web_filtra_portal_y_es_configurable(client):
    """H-185: el portal sólo lista/acepta productos habilitados en el canal del portal (Parámetro
    CANAL_PORTAL, configurable). Un producto sólo-SUCURSAL no se ve ni se puede solicitar desde la web;
    cambiar el parámetro cambia qué canal habilita el portal."""
    hb = _bo(client)
    hp = _ingresar(client)
    pid_web = _publicar_con_canales(client, hb, "Solo Web QA", ["WEB"])
    pid_suc = _publicar_con_canales(client, hb, "Solo Sucursal QA", ["SUCURSAL"])

    ids = {p["id"] for p in client.get("/api/creditos/portal/productos", headers=hp).json()}
    assert pid_web in ids            # web-only aparece
    assert pid_suc not in ids        # sucursal-only NO aparece en el portal

    # Guarda dura: aunque conozca el id, no puede solicitar el sucursal-only por la web.
    r = client.post("/api/creditos/portal/solicitudes", headers=hp, json={
        "producto_id": pid_suc, "monto": 500000, "plazo": 12, "apellido": "Perez", "nombre": "Juan",
        "cuil": "20301234563", "cbu": "2850590940090418135201", "acepta_terminos": True, "acepta_datos": True})
    assert r.status_code == 422 and "canal" in r.text.lower()

    # Configurable: si el canal del portal pasa a SUCURSAL, se invierte qué producto se ofrece.
    assert client.post("/api/creditos/admin/parametros", headers=hb, json={"clave": "CANAL_PORTAL", "valor": "SUCURSAL"}).status_code == 201
    ids2 = {p["id"] for p in client.get("/api/creditos/portal/productos", headers=hp).json()}
    assert pid_suc in ids2 and pid_web not in ids2
    # restaurar
    client.post("/api/creditos/admin/parametros", headers=hb, json={"clave": "CANAL_PORTAL", "valor": "WEB"})


def test_portal_no_muestra_sin_disponibilidad(client):
    """H-189: OPT-IN público — un producto con la Disponibilidad NO configurada (componente inactivo) NO
    aparece en el portal; al activarla con el canal del portal, aparece. Y la disponibilidad se puede
    EDITAR aunque la línea esté publicada (sin crear versión nueva)."""
    hb = _bo(client)
    hp = _ingresar(client)
    # producto publicado SIN disponibilidad (se crea con AVAILABILITY inactiva por defecto)
    pid = client.post("/api/creditos/productos", headers=hb, json={"nombre": "Sin Disp QA"}).json()["id"]
    det = client.get(f"/api/creditos/productos/{pid}", headers=hb).json()
    comps = [{"codigo": c["codigo"], "config": c["config"], "activo": c["activo"], "heredado": c.get("heredado", False)}
             for c in det["componentes"] if c["codigo"] != "AVAILABILITY"]   # sin availability
    client.put(f"/api/creditos/productos/{pid}/config", headers=hb, json={**det["cfg"], "componentes": comps})
    for acc in ("revisar", "aprobar", "publicar"):
        url = f"/api/creditos/productos/{pid}/" + ("publicar" if acc == "publicar" else "estado")
        assert client.post(url, headers=hb, json={"accion": acc}).status_code == 200

    ids = {p["id"] for p in client.get("/api/creditos/portal/productos", headers=hp).json()}
    assert pid not in ids   # sin disponibilidad configurada → NO se ofrece por el portal
    # tampoco se puede solicitar
    r = client.post("/api/creditos/portal/solicitudes", headers=hp, json={
        "producto_id": pid, "monto": 500000, "plazo": 12, "apellido": "P", "nombre": "J", "cuil": "20301234563",
        "cbu": "2850590940090418135201", "acepta_terminos": True, "acepta_datos": True})
    assert r.status_code == 422

    # H-189: editar la disponibilidad de la línea PUBLICADA (activarla con canal WEB) sin versión nueva
    r2 = client.put(f"/api/creditos/productos/{pid}/disponibilidad", headers=hb, json={"activo": True, "canales": ["WEB"]})
    assert r2.status_code == 200
    det2 = client.get(f"/api/creditos/productos/{pid}", headers=hb).json()
    assert det2["estado"] == "PUBLICADO" and det2["disponibilidad"]["canales"] == ["WEB"]
    # ahora sí aparece en el portal
    ids2 = {p["id"] for p in client.get("/api/creditos/portal/productos", headers=hp).json()}
    assert pid in ids2


# ─────────────── Fecha de nacimiento y contacto en la solicitud (H-219) ───────────────

def _enviar(client, h, p, **cambios):
    body = {**CONSENT, "producto_id": p["id"], "monto": 500000.0, "plazo": 12, "segmento": "AGENTE_PUBLICO"}
    body.update(cambios)
    return client.post("/api/creditos/portal/solicitudes", headers=h, json=body)


def test_la_solicitud_pide_fecha_de_nacimiento_y_contacto(client):
    """Ya no se declara la edad: se carga la fecha de nacimiento (y la edad se calcula), más email y
    teléfono para poder avisarle al ciudadano."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    assert _enviar(client, h, p, fecha_nacimiento=None).status_code == 422
    assert "fecha de nacimiento" in _enviar(client, h, p, fecha_nacimiento=None).json()["detail"]
    menor = f"{date.today().year - 15}-01-01"
    assert _enviar(client, h, p, fecha_nacimiento=menor).status_code == 422
    assert _enviar(client, h, p, email="no-es-un-email").status_code == 422
    assert _enviar(client, h, p, telefono="123").status_code == 422

    r = _enviar(client, h, p)
    assert r.status_code == 201, r.text
    numero = r.json()["numero"]
    det = client.get(f"/api/creditos/portal/solicitudes/{numero}", headers=h).json()
    assert det["edad"] == 40 and det["fecha_nacimiento"] == NACIMIENTO_40


def test_el_backoffice_ve_el_nacimiento_el_contacto_y_la_edad_calculada(client):
    """Lo declarado en el portal llega a la ficha del backoffice (y alimenta el alta del cliente)."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    numero = _enviar(client, h, p).json()["numero"]

    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    s = next(x for x in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if x["numero"] == numero)

    assert s["fechaNacimiento"] == NACIMIENTO_40 and s["edad"] == 40
    assert s["clienteDatos"]["email"] == "juan@example.com"
    assert s["clienteDatos"]["telefono"] == "3834123456"
    assert s["clienteDatos"]["nacimiento"] == NACIMIENTO_40


def test_la_edad_se_calcula_y_no_envejece_sola(client):
    """La edad guardada sale de la fecha: una solicitud vieja no cambia de edad con el tiempo."""
    from app.core.personas import edad_de
    assert edad_de(date(1986, 9, 23), al=date(2026, 9, 22)) == 39     # el día antes del cumpleaños
    assert edad_de(date(1986, 9, 23), al=date(2026, 9, 23)) == 40
    assert edad_de(None) is None



def test_tope_del_credito_se_configura_por_linea(client):
    """El tope de la cuota sobre el sueldo NO está fijo en 30%: lo fija cada línea en Disponibilidad
    ('Tope del crédito'). El portal ya no lo manda; el pre-aprobado y el envío usan el de la línea."""
    hb, hp = _bo(client), _ingresar(client)
    pid = _publicar_con_canales(client, hb, "Tope 25 QA", ["WEB"], afectacionMaxPct=25)
    p = next(x for x in client.get("/api/creditos/portal/productos", headers=hp).json() if x["id"] == pid)

    sueldo, plazo = 900000, 18
    r = client.post("/api/creditos/portal/pre-aprobado", headers=hp,
                    json={"producto_id": pid, "plazo": plazo, "sueldo": sueldo}).json()
    assert r["afectacion_max"] == 25
    assert r["afectacion"] <= 25.5           # el máximo ofrecido respeta el tope de la línea, no el 30%

    # Un monto cuya cuota se pasa del 25% no se puede enviar, y el motivo lo dice.
    monto = min(p["monto_max"], max(p["monto_min"], r["monto_maximo"] * 1.4))
    sim = client.post("/api/creditos/portal/simular", headers=hp,
                      json={**CONSENT, "producto_id": pid, "monto": monto, "plazo": plazo, "sueldo": sueldo}).json()
    assert sim["afectacion"] > 25 and sim["elegible"] is False
    assert any("25%" in m for m in sim["motivos"])
    env = client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": "tope-1"},
                      json={**CONSENT, "producto_id": pid, "monto": monto, "plazo": plazo, "sueldo": sueldo})
    assert env.status_code == 422 and "25%" in env.text

    # Con la cuota dentro del tope, la misma línea deja enviar.
    ok = client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": "tope-2"},
                     json={**CONSENT, "producto_id": pid, "monto": r["monto_maximo"], "plazo": plazo, "sueldo": sueldo})
    assert ok.status_code == 201, ok.text


def test_el_maximo_del_pre_aprobado_se_puede_enviar(client):
    """El pre-aprobado y el envío tienen que medir la afectación con la MISMA cuota: la primera, que es
    la más alta. Con la promedio, en un sistema alemán el portal ofrecía un máximo que después el envío
    rechazaba por pasarse del tope."""
    hb, hp = _bo(client), _ingresar(client)
    pid = _publicar_con_canales(client, hb, "Aleman Tope QA", ["WEB"], afectacionMaxPct=25,
                                cfg={"sistema": "ALEMAN", "tna": 48, "montoMin": 100000,
                                     "montoMax": 5000000, "plazoMin": 6, "plazoMax": 60})
    sueldo, plazo = 900000, 18
    r = client.post("/api/creditos/portal/pre-aprobado", headers=hp,
                    json={"producto_id": pid, "plazo": plazo, "sueldo": sueldo}).json()
    assert r["monto_maximo"] > 0 and r["afectacion"] <= 25

    sim = client.post("/api/creditos/portal/simular", headers=hp,
                      json={**CONSENT, "producto_id": pid, "monto": r["monto_maximo"],
                            "plazo": plazo, "sueldo": sueldo}).json()
    assert sim["elegible"] is True and sim["afectacion"] <= 25
    # La afectación que se muestra es la de la primera cuota, no la del promedio (en alemán difieren).
    assert sim["afectacion"] >= round(sim["cuota_promedio"] / sueldo * 100, 1)

    env = client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": "aleman-1"},
                      json={**CONSENT, "producto_id": pid, "monto": r["monto_maximo"],
                            "plazo": plazo, "sueldo": sueldo})
    assert env.status_code == 201, env.text


def test_el_paso_de_videos_se_puede_omitir_por_parametro(client):
    """Parámetro PORTAL_OMITIR_VIDEOS (Créditos → Parámetros): con el paso omitido el portal no pide
    videos y el envío tampoco los exige."""
    hb, hp = _bo(client), _ingresar(client)
    assert len(client.get("/api/creditos/portal/videos", headers=hp).json()) > 0   # por defecto se piden

    r = client.post("/api/creditos/admin/parametros", headers=hb,
                    json={"clave": "PORTAL_OMITIR_VIDEOS", "valor": "true", "ambito": "creditos"})
    assert r.status_code == 201
    assert client.get("/api/creditos/portal/videos", headers=hp).json() == []

    p = _un_producto(client, hp)
    env = client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": "sin-videos"},
                      json={**CONSENT, "videos_vistos": [], "producto_id": p["id"],
                            "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
                            "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])})
    assert env.status_code == 201, env.text

    # Se vuelve a exigir al apagarlo.
    client.post("/api/creditos/admin/parametros", headers=hb,
                json={"clave": "PORTAL_OMITIR_VIDEOS", "valor": "false", "ambito": "creditos"})
    assert len(client.get("/api/creditos/portal/videos", headers=hp).json()) > 0
    env2 = client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": "con-videos"},
                       json={**CONSENT, "videos_vistos": [], "producto_id": p["id"],
                             "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
                             "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])})
    assert env2.status_code == 422 and "videos" in env2.text

# --------------------------------------------------------------------------- documentación pedida
TODOS_LOS_DOCS = {"DNI_FRENTE", "DNI_DORSO", "SELFIE_DNI", "RECIBO", "CERTIFICADO_SERVICIOS",
                  "CONSTANCIA_CBU"}


def _pedidos(client, hp) -> list[dict]:
    p = _un_producto(client, hp)
    r = client.get(f"/api/creditos/portal/productos/{p['id']}/requisitos", headers=hp)
    assert r.status_code == 200, r.text
    return r.json()["documentos"]


def _pedir_documentos(client, hb, valor):
    r = client.post("/api/creditos/admin/parametros", headers=hb,
                    json={"clave": "PORTAL_DOCUMENTOS", "valor": valor, "ambito": "creditos"})
    assert r.status_code in (200, 201), r.text


def test_sin_configurar_se_piden_todos_los_documentos(client):
    """El default es el comportamiento de antes de que esto fuera configurable."""
    hp = _ingresar(client)
    d = _pedidos(client, hp)
    assert {x["tipo"] for x in d} == TODOS_LOS_DOCS
    assert all(x["titulo"] for x in d)


def test_se_elige_que_documentos_pide_la_solicitud(client):
    hb, hp = _bo(client), _ingresar(client)
    _pedir_documentos(client, hb, "DNI_FRENTE,RECIBO")

    d = _pedidos(client, hp)
    assert [x["tipo"] for x in d] == ["DNI_FRENTE", "RECIBO"]   # en el orden del circuito, no el tecleado


def test_no_se_puede_adjuntar_un_documento_que_no_se_pide(client):
    hb, hp = _bo(client), _ingresar(client)
    _pedir_documentos(client, hb, "DNI_FRENTE")
    numero = _crear_sol(client, hp)

    ok = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                     data={"tipo": "DNI_FRENTE"}, files={"archivo": ("dni.png", PNG, "image/png")})
    assert ok.status_code == 201, ok.text

    no = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                     data={"tipo": "CONSTANCIA_CBU"}, files={"archivo": ("cbu.png", PNG, "image/png")})
    assert no.status_code == 422 and "no se pide" in no.json()["detail"]


def test_se_puede_no_pedir_ninguno(client):
    """El parámetro vacío es una decisión explícita: el portal saltea el paso."""
    hb, hp = _bo(client), _ingresar(client)
    _pedir_documentos(client, hb, "")
    assert _pedidos(client, hp) == []


def test_un_tipo_inventado_se_ignora(client):
    hb, hp = _bo(client), _ingresar(client)
    _pedir_documentos(client, hb, "DNI_FRENTE,PARTIDA_DE_NACIMIENTO")
    assert [x["tipo"] for x in _pedidos(client, hp)] == ["DNI_FRENTE"]


# --------------------------------------------------------------------------- requisitos por línea
SALUD = {
    "documentos": [
        {"codigo": "DNI_FRENTE", "titulo": "DNI (frente)", "ayuda": "", "obligatorio": True},
        {"codigo": "ORDEN_MEDICA", "titulo": "Orden médica", "ayuda": "Firmada por el profesional",
         "obligatorio": True},
        {"codigo": "PRESUPUESTO", "titulo": "Presupuesto del prestador", "ayuda": "", "obligatorio": False}],
    "campos": [
        {"codigo": "COBERTURA", "etiqueta": "Obra social", "ayuda": "", "tipo": "UNICA",
         "opciones": ["OSEP", "PAMI", "Sin cobertura"], "obligatorio": True},
        {"codigo": "TRATAMIENTO", "etiqueta": "Tipo de tratamiento", "ayuda": "", "tipo": "MULTIPLE",
         "opciones": ["Cirugía", "Odontología", "Óptica", "Medicamentos"], "obligatorio": False}],
}


def _configurar_requisitos(producto_id: str, config: dict, activo: bool = True) -> None:
    """Le pone a la versión publicada del producto su componente "Documentación y datos"."""
    from app import models_productos as m
    from app.api.portal import _version_publicada_vigente
    from app.core.database import SessionLocal
    with SessionLocal() as db:
        v = _version_publicada_vigente(db.get(m.PPProducto, producto_id))
        db.add(m.PPComponente(producto_version_id=v.id, componente_codigo="REQUIREMENTS", orden=14,
                              requerido=False, activo=activo, config=config))
        db.commit()


def _enviar_con(client, hp, p, respuestas, clave):
    return client.post("/api/creditos/portal/solicitudes", headers={**hp, "Idempotency-Key": clave},
                       json={**CONSENT, "producto_id": p["id"], "respuestas": respuestas,
                             "monto": min(max(500000.0, p["monto_min"]), p["monto_max"]),
                             "plazo": min(max(12, p["plazo_min"]), p["plazo_max"])})


def test_la_linea_define_su_documentacion_y_sus_datos(client):
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD)

    r = client.get(f"/api/creditos/portal/productos/{p['id']}/requisitos", headers=hp).json()

    assert [(d["tipo"], d["obligatorio"]) for d in r["documentos"]] == [
        ("DNI_FRENTE", True), ("ORDEN_MEDICA", True), ("PRESUPUESTO", False)]
    assert r["documentos"][1]["ayuda"] == "Firmada por el profesional"
    assert [(c["codigo"], c["tipo"], c["obligatorio"]) for c in r["campos"]] == [
        ("COBERTURA", "UNICA", True), ("TRATAMIENTO", "MULTIPLE", False)]
    assert r["campos"][0]["opciones"] == ["OSEP", "PAMI", "Sin cobertura"]


def test_la_linea_que_no_lo_configura_pide_lo_general(client):
    """Con el componente inactivo vale el parámetro de siempre, y no hay datos para completar."""
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD, activo=False)
    r = client.get(f"/api/creditos/portal/productos/{p['id']}/requisitos", headers=hp).json()
    assert {d["tipo"] for d in r["documentos"]} == TODOS_LOS_DOCS and r["campos"] == []


def test_la_solicitud_guarda_lo_que_completo_el_ciudadano(client):
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD)

    env = _enviar_con(client, hp, p, {"COBERTURA": ["OSEP"], "TRATAMIENTO": ["Óptica", "Cirugía"]}, "salud-ok")

    assert env.status_code == 201, env.text
    from app import models_productos as m
    from app.core.database import SessionLocal
    with SessionLocal() as db:
        s = db.query(m.PPSolicitud).filter_by(numero=env.json()["numero"]).one()
        assert s.datos_adicionales["requisitos"] == [
            {"codigo": "COBERTURA", "etiqueta": "Obra social", "tipo": "UNICA", "valores": ["OSEP"]},
            # En el orden de las opciones, no en el que se tildaron.
            {"codigo": "TRATAMIENTO", "etiqueta": "Tipo de tratamiento", "tipo": "MULTIPLE",
             "valores": ["Cirugía", "Óptica"]}]


@pytest.mark.parametrize("respuestas, mensaje", [
    ({}, "Completá «Obra social»"),
    ({"COBERTURA": ["OSEP", "PAMI"]}, "una sola opción"),
    ({"COBERTURA": ["IOMA"]}, "no es una opción"),
    ({"COBERTURA": ["OSEP"], "GRUPO_SANGUINEO": ["0+"]}, "no pide"),
])
def test_los_datos_se_validan_contra_la_linea(client, respuestas, mensaje):
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD)
    env = _enviar_con(client, hp, p, respuestas, f"salud-{abs(hash(mensaje))}")
    assert env.status_code == 422 and mensaje in env.json()["detail"], env.text


def test_se_adjunta_la_documentacion_propia_de_la_linea(client):
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD)
    numero = _enviar_con(client, hp, p, {"COBERTURA": ["PAMI"]}, "salud-docs").json()["numero"]
    url = f"/api/creditos/portal/solicitudes/{numero}/documentos"

    ok = client.post(url, headers=hp, data={"tipo": "ORDEN_MEDICA"},
                     files={"archivo": ("orden.pdf", b"%PDF-1.4 orden", "application/pdf")})
    assert ok.status_code == 201, ok.text

    otra = client.post(url, headers=hp, data={"tipo": "RECIBO"}, files={"archivo": ("r.png", PNG, "image/png")})
    assert otra.status_code == 422 and "Orden médica" in otra.json()["detail"]
    repetida = client.post(url, headers=hp, data={"tipo": "ORDEN_MEDICA"},
                           files={"archivo": ("o2.png", PNG, "image/png")})
    assert repetida.status_code == 409 and "«Orden médica»" in repetida.json()["detail"]


def test_el_asesor_ve_el_titulo_de_la_linea_y_lo_que_falta(client):
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    _configurar_requisitos(p["id"], SALUD)
    numero = _enviar_con(client, hp, p, {"COBERTURA": ["OSEP"]}, "salud-bo").json()["numero"]
    client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp, data={"tipo": "ORDEN_MEDICA"},
                files={"archivo": ("orden.png", PNG, "image/png")})

    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    hi = {"Authorization": f"Bearer {tok}"}
    sid = next(s for s in client.get("/api/creditos/solicitudes", headers=hi).json()["items"] if s["numero"] == numero)["id"]
    d = client.get(f"/api/creditos/solicitudes/{sid}/documentos", headers=hi).json()

    assert [x["titulo"] for x in d["items"]] == ["Orden médica"]
    assert d["faltantes"] == ["DNI (frente)"]          # el presupuesto es opcional: no se reclama


def test_la_configuracion_invalida_no_se_guarda():
    from app.services.requisitos import errores
    assert errores(SALUD) == []
    malo = {"documentos": [{"codigo": "orden médica", "titulo": ""}, {"codigo": "X", "titulo": "X"},
                           {"codigo": "X", "titulo": "Otra"}],
            "campos": [{"codigo": "C", "etiqueta": "Cobertura", "tipo": "UNICA", "opciones": ["OSEP"]},
                       {"codigo": "D", "etiqueta": "Destino", "tipo": "LIBRE", "opciones": ["a", "a"]}]}
    e = errores(malo)
    assert "documento #1: falta el título" in e
    assert any("documento #1: el código" in x for x in e)
    assert "documento #3: el código X está repetido" in e
    assert "dato Cobertura: necesita al menos dos opciones" in e
    assert "dato Destino: el tipo debe ser selección única o múltiple" in e
    assert "dato Destino: hay opciones repetidas" in e


def test_la_documentacion_se_edita_con_la_linea_publicada(client):
    """Regresión: con la línea publicada, "Documentación y datos" quedaba en sólo lectura y no había
    forma de cargarla sin crear otra línea. Se edita como la disponibilidad, sin versión nueva."""
    hb = _bo(client)
    hp = _ingresar(client)
    p = _un_producto(client, hp)

    r = client.put(f"/api/creditos/productos/{p['id']}/requisitos", headers=hb, json={"activo": True, **SALUD})

    assert r.status_code == 200 and r.json()["estado"] == "PUBLICADO"
    req = client.get(f"/api/creditos/portal/productos/{p['id']}/requisitos", headers=hp).json()
    assert [d["tipo"] for d in req["documentos"]] == ["DNI_FRENTE", "ORDEN_MEDICA", "PRESUPUESTO"]
    assert [c["codigo"] for c in req["campos"]] == ["COBERTURA", "TRATAMIENTO"]


def test_la_documentacion_de_la_linea_publicada_se_valida(client):
    hb = _bo(client)
    p = _un_producto(client, _ingresar(client))
    malo = {"documentos": [], "campos": [{"codigo": "OS", "etiqueta": "Obra social", "tipo": "UNICA",
                                          "opciones": ["OSEP"], "obligatorio": True}]}

    r = client.put(f"/api/creditos/productos/{p['id']}/requisitos", headers=hb, json=malo)

    assert r.status_code == 422 and "dos opciones" in r.text


def test_los_documentos_estandar_entran_en_la_configuracion(client):
    """Regresión: CERTIFICADO_SERVICIOS (21 letras) superaba el tope de 20 del código y la línea no se
    podía guardar con ese documento; tampoco entraba en pp_solicitud_documento.tipo."""
    from app.services import documentos as docs_generales
    hb = _bo(client)
    p = _un_producto(client, _ingresar(client))
    todos = [{"codigo": t, "titulo": docs_generales.TITULOS.get(t, t), "ayuda": "", "obligatorio": True}
             for t in docs_generales.TIPOS_PORTAL]

    r = client.put(f"/api/creditos/productos/{p['id']}/requisitos", headers=hb,
                   json={"documentos": todos, "campos": []})

    assert r.status_code == 200, r.text


# ─────────────── Solicitud OBSERVADA: el asesor pide corregir, el ciudadano corrige y reenvía ───────────────

def _observable(client):
    """Una solicitud del portal con el DNI adjunto, lista para que el asesor la observe."""
    hp, hb = _ingresar(client), _bo(client)
    p = _un_producto(client, hp)
    numero = _enviar(client, hp, p).json()["numero"]
    client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                files={"archivo": ("dni.png", PNG, "image/png")}, data={"tipo": "DNI_FRENTE"})
    sid = next(i["id"] for i in client.get("/api/creditos/solicitudes", headers=hb).json()["items"]
               if i["numero"] == numero)
    return hp, hb, numero, sid


def _observar(client, hb, sid, **kw):
    body = {"accion": "observar", "detalle": "El DNI está borroso y falta el certificado de servicios.",
            "documentos": ["DNI_FRENTE", "CERTIFICADO_SERVICIOS"], "corregir_cbu": True, **kw}
    return client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hb, json=body)


def test_observada_el_ciudadano_corrige_y_reenvia(client):
    hp, hb, numero, sid = _observable(client)

    r = _observar(client, hb, sid)
    assert r.status_code == 200, r.text
    assert r.json()["estado"] == "OBSERVADA"

    det = client.get(f"/api/creditos/portal/solicitudes/{numero}", headers=hp).json()
    assert det["estado"] == "OBSERVADA" and det["puede_adjuntar"] is True
    assert det["observacion"]["detalle"].startswith("El DNI está borroso")
    assert det["observacion"]["pendientes"] == ["DNI (frente)", "Certificado de servicios", "el CBU"]
    observados = {d["tipo"]: d for d in det["documentacion"] if d["observado"]}
    assert set(observados) == {"DNI_FRENTE", "CERTIFICADO_SERVICIOS"}
    assert observados["DNI_FRENTE"]["adjunto"]["nombre"] == "dni.png"
    noti = next(n for n in client.get("/api/creditos/portal/notificaciones", headers=hp).json() if n["tipo"] == "observada")
    assert noti["solicitud"] == numero

    # Con algo pendiente no se puede reenviar.
    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/reenviar", headers=hp)
    assert r.status_code == 422 and "Certificado de servicios" in r.text

    # Reemplaza el DNI (el observado se pisa, no da "ya adjuntaste"), suma el certificado y corrige el CBU.
    up = lambda nombre, tipo: client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                                          files={"archivo": (nombre, PNG, "image/png")}, data={"tipo": tipo})
    assert up("dni-nitido.png", "DNI_FRENTE").status_code == 201
    assert up("certificado.png", "CERTIFICADO_SERVICIOS").status_code == 201
    assert client.put(f"/api/creditos/portal/solicitudes/{numero}/cbu", headers=hp,
                      json={"cbu": "0110599520000001234567"}).status_code == 200

    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/reenviar", headers=hp)
    assert r.status_code == 200, r.text
    assert r.json()["estado"] == "EN_EVALUACION"

    bo = next(i for i in client.get("/api/creditos/solicitudes", headers=hb).json()["items"] if i["id"] == sid)
    assert bo["estado"] == "EN_EVALUACION" and bo["datosAdicionales"]["cbu"] == "0110599520000001234567"
    obs = bo["datosAdicionales"]["correcciones"][-1]
    assert obs["respondida"] and obs["cbu_corregido"] is True
    docs = client.get(f"/api/creditos/solicitudes/{sid}/documentos", headers=hb).json()["items"]
    assert sorted(d["nombre"] for d in docs) == ["certificado.png", "dni-nitido.png"]   # el borroso se reemplazó


def test_observar_exige_la_explicacion_y_documentos_de_la_linea(client):
    _, hb, _, sid = _observable(client)
    assert _observar(client, hb, sid, detalle="  ").status_code == 422
    r = _observar(client, hb, sid, documentos=["ORDEN_MEDICA"])
    assert r.status_code == 422 and "no pide" in r.text


def test_sin_observacion_no_se_reemplaza_ni_se_corrige_el_cbu(client):
    hp, _, numero, _ = _observable(client)
    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                    files={"archivo": ("otro.png", PNG, "image/png")}, data={"tipo": "DNI_FRENTE"})
    assert r.status_code == 409
    assert client.put(f"/api/creditos/portal/solicitudes/{numero}/cbu", headers=hp,
                      json={"cbu": "0110599520000001234567"}).status_code == 422
    assert client.post(f"/api/creditos/portal/solicitudes/{numero}/reenviar", headers=hp).status_code == 409


def test_en_evaluacion_puede_sumar_el_documento_que_le_falto(client):
    """Regresión: si un archivo no subió al enviar (p. ej. el certificado de servicios), el ciudadano lo
    adjunta después desde el detalle, sin esperar a que se lo observen."""
    hp, _, numero, _ = _observable(client)
    det = client.get(f"/api/creditos/portal/solicitudes/{numero}", headers=hp).json()
    cert = next(d for d in det["documentacion"] if d["tipo"] == "CERTIFICADO_SERVICIOS")
    assert cert["adjunto"] is None and det["puede_adjuntar"] is True and det["observacion"] is None
    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=hp,
                    files={"archivo": ("cert.png", PNG, "image/png")}, data={"tipo": "CERTIFICADO_SERVICIOS"})
    assert r.status_code == 201


# ─────────────── Espera después de un rechazo ───────────────

def _rechazar(client, hb, numero):
    sid = next(i["id"] for i in client.get("/api/creditos/solicitudes", headers=hb).json()["items"] if i["numero"] == numero)
    r = client.post(f"/api/creditos/solicitudes/{sid}/estado", headers=hb, json={"accion": "rechazar", "motivo": "Sin margen"})
    assert r.status_code == 200, r.text
    return sid


def _parametro_espera(client, hb, valor):
    client.post("/api/creditos/admin/parametros", headers=hb,
                json={"clave": "PORTAL_ESPERA_RECHAZO_DIAS", "valor": valor, "ambito": "creditos"})


def test_tras_un_rechazo_hay_que_esperar_para_volver_a_pedir(client):
    hp, hb = _ingresar(client), _bo(client)
    _parametro_espera(client, hb, "30")
    p = _un_producto(client, hp)
    numero = _enviar(client, hp, p).json()["numero"]
    _rechazar(client, hb, numero)

    hasta = (date.today() + timedelta(days=30)).strftime("%d/%m/%Y")
    r = _enviar(client, hp, p)
    assert r.status_code == 409 and numero in r.text and hasta in r.text, r.text
    assert hasta in client.get("/api/creditos/portal/me", headers=hp).json()["espera_rechazo"]

    # En 0 la regla no aplica.
    _parametro_espera(client, hb, "0")
    assert _enviar(client, hp, p).status_code == 201
    assert client.get("/api/creditos/portal/me", headers=hp).json()["espera_rechazo"] == ""


def test_la_espera_vence_y_cuenta_tambien_por_cuil(client):
    from app.core.database import SessionLocal
    from app.services import espera_rechazo
    hp, hb = _ingresar(client), _bo(client)
    _parametro_espera(client, hb, "30")
    numero = _enviar(client, hp, _un_producto(client, hp)).json()["numero"]
    _rechazar(client, hb, numero)
    with SessionLocal() as db:
        # Otra cuenta del portal con el mismo CUIL también espera.
        assert espera_rechazo.bloqueo(db, "portal:otra-cuenta", "20-30123456-3")["numero"] == numero
        assert espera_rechazo.bloqueo(db, "portal:otra-cuenta", "27273456789") is None
        # Pasados los 30 días, ya puede.
        assert espera_rechazo.bloqueo(db, "portal:otra-cuenta", "20301234563",
                                      hoy=date.today() + timedelta(days=30)) is None
    _parametro_espera(client, hb, "0")


def test_parametros_avisa_que_lineas_tienen_su_propia_documentacion(client):
    """PORTAL_DOCUMENTOS no vale para la línea con su componente "Documentación y datos": la pantalla de
    parámetros tiene que poder decir cuáles son."""
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    url = "/api/creditos/admin/parametros/documentacion-por-linea"
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"})
    h = {"Authorization": f"Bearer {tok.json()['access_token']}"}
    assert all(x["id"] != p["id"] for x in client.get(url, headers=h).json())
    _configurar_requisitos(p["id"], SALUD)
    linea = next(x for x in client.get(url, headers=h).json() if x["id"] == p["id"])
    assert (linea["documentos"], linea["obligatorios"]) == (3, 2)


def test_la_solicitud_de_quien_ya_es_cliente_entra_vinculada(client, monkeypatch):
    """Si el CUIL (o el DNI que sale de él) ya está en el padrón, la solicitud del portal no llega como
    'cliente no registrado': entra vinculada a esa persona."""
    from app.core import clientes_padron
    monkeypatch.setattr(clientes_padron, "ids_por_documento",
                        lambda docs: {"30123456": 5150} if "30123456" in docs else {})
    monkeypatch.setattr(clientes_padron, "ficha", lambda cid: {
        "client_id": cid, "nombre": "PEREZ, JUAN CARLOS", "documento": "30123456", "domicilio": "",
        "localidad": "", "telefono": "", "email": "", "cbu": "", "activo": True})
    hp = _ingresar(client)
    p = _un_producto(client, hp)
    r = _enviar(client, hp, p)
    assert r.status_code in (200, 201), r.text
    tok = client.post("/api/creditos/auth/login", data={"username": "admin", "password": "admin123"}).json()["access_token"]
    s = next(x for x in client.get("/api/creditos/solicitudes", headers={"Authorization": f"Bearer {tok}"}).json()["items"]
             if x["numero"] == r.json()["numero"])
    assert s["solicitanteTipo"] == "REGISTRADO" and s["clienteId"] == 5150
    assert s["clienteNombre"] == "PEREZ, JUAN CARLOS"


def test_en_su_dominio_propio_los_videos_salen_de_la_raiz(client, monkeypatch):
    """En producción el portal está en la raíz de mi.ccypp.gob.ar: los videos ya no llevan /portal-creditos."""
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "portal_web_url", "https://mi.ccypp.gob.ar")
    h = _ingresar(client)
    vs = client.get("/api/creditos/portal/videos", headers=h).json()
    assert vs[0]["url"] == "/videos/video1.mp4"


# ── Endurecimiento (revisión de seguridad 2026-10) ─────────────────────────────────────────────────
def test_no_se_puede_pedir_a_nombre_de_otro(client):
    """Mi Catamarca informó el documento 30123456: un CUIL de otra persona se rechaza."""
    h = _ingresar(client)
    p = _un_producto(client, h)
    r = client.post("/api/creditos/portal/solicitudes", headers=h, json={
        "cbu": "2850590940090418135201", "acepta_terminos": True, "acepta_datos": True,
        "producto_id": p["id"], "monto": 500000.0, "plazo": 12, "videos_vistos": VIDEOS,
        "fecha_nacimiento": NACIMIENTO_40, "email": "ana@example.com", "telefono": "3834765432",
        "apellido": "GOMEZ", "nombre": "ANA", "cuil": "27-27345678-9"})
    assert r.status_code == 422 and "no corresponde" in r.text


def test_el_callback_desde_otro_navegador_no_inicia_sesion(client):
    """Login CSRF: el link del callback de otra persona no sirve sin la cookie de quien empezó el ingreso."""
    state = client.get("/api/creditos/portal/auth/login").json()["authorize_url"].split("state=")[1]
    client.cookies.clear()                       # otro navegador
    cb = client.get("/api/creditos/portal/auth/callback",
                    params={"code": "mock-code", "state": state}, follow_redirects=False)
    assert cb.status_code in (302, 307)
    assert "#error=sso" in cb.headers["location"] and "token=" not in cb.headers["location"]


def test_un_archivo_que_no_es_lo_que_dice_se_rechaza(client):
    h = _ingresar(client)
    numero = _crear_sol(client, h)
    r = client.post(f"/api/creditos/portal/solicitudes/{numero}/documentos", headers=h,
                    files={"archivo": ("dni.png", b"<html><script>x</script></html>", "image/png")},
                    data={"tipo": "DNI_FRENTE"})
    assert r.status_code == 422 and "no es la imagen" in r.text
