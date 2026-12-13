"""
Misiones de Discord — relay local + farmer, server-side (con token).

Pensado para integrarse en Pichoni cuando el usuario está en modo token.
NO necesita CDP ni tocar el renderer de Discord: usa la HTTP API de Discord
con el token del usuario, y el gateway (que ya tiene abierto el modo token)
para unirse a un canal de voz cuando una quest de actividad lo requiere.

Expone dos cosas:
    Relay   — HTTP server local en 127.0.0.1:43210 que puede proxyear a
              <app_id>.discordsays.com (para quests de achievement si alguien
              quisiera seguir corriendo el farmer viejo en el browser).
    Farmer  — corre las quests una por una, con pausas chill, y expone un
              dict de estado para que la UI pueda refrescar.

API pública (lo que usa app.py):
    Relay().iniciar() / .detener() / .activo
    Farmer(token, obtener_conexion).iniciar() / .detener() / .estado()
"""

from __future__ import annotations

import http.server
import json
import random
import socketserver
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Callable, Iterable

import requests

API = "https://discord.com/api/v10"
PUERTO_RELAY = 43210
TOPE_LOG = 80


# ------------------------------- relay HTTP -------------------------------

class _RelayHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass

    def _responder(self, codigo: int, ctype: str, body: bytes) -> None:
        self.send_response(codigo)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._responder(204, "text/plain", b"")

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/ping":
            self._responder(200, "application/json", b'{"ok":true,"name":"pichoni"}')
            return
        self._responder(404, "text/plain", b"not found")

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/proxy":
            self._responder(404, "text/plain", b"not found")
            return
        tam = int(self.headers.get("Content-Length", "0"))
        crudo = self.rfile.read(tam) if tam else b"{}"
        try:
            payload = json.loads(crudo.decode("utf-8"))
        except Exception as e:
            self._responder(400, "application/json",
                            json.dumps({"error": f"bad json: {e}"}).encode())
            return
        # Compat con el formato viejo del farmer en browser:
        #   {app_id, path, method, body, headers}
        # o con formato URL completa:
        #   {url, method, body, headers}
        app_id = str(payload.get("app_id", "")).strip()
        ruta = str(payload.get("path", "")).strip()
        url = payload.get("url")
        if not url:
            if not app_id or not ruta.startswith("/"):
                self._responder(400, "application/json",
                                b'{"error":"app_id + /path requeridos"}')
                return
            url = f"https://{app_id}.discordsays.com/.proxy{ruta}"
        metodo = str(payload.get("method", "POST")).upper()
        cuerpo = payload.get("body")
        cabeceras = payload.get("headers") or {}
        datos = None
        if cuerpo is not None:
            if isinstance(cuerpo, (dict, list)):
                datos = json.dumps(cuerpo).encode("utf-8")
                cabeceras.setdefault("Content-Type", "application/json")
            else:
                datos = str(cuerpo).encode("utf-8")
        peticion = urllib.request.Request(url, data=datos, method=metodo, headers=cabeceras)
        try:
            with urllib.request.urlopen(peticion, timeout=20) as resp:
                self._responder(
                    resp.status,
                    resp.headers.get("Content-Type", "application/json"),
                    resp.read(),
                )
        except urllib.error.HTTPError as e:
            self._responder(e.code, "application/json",
                            json.dumps({"error": f"{e.code} {e.reason}"}).encode())
        except Exception as e:
            self._responder(502, "application/json",
                            json.dumps({"error": str(e)}).encode())


class Relay:
    def __init__(self, puerto: int = PUERTO_RELAY) -> None:
        self.puerto = puerto
        self._servidor: socketserver.ThreadingTCPServer | None = None
        self._hilo: threading.Thread | None = None

    @property
    def activo(self) -> bool:
        return self._servidor is not None

    def iniciar(self) -> bool:
        if self.activo:
            return True
        try:
            srv = socketserver.ThreadingTCPServer(("127.0.0.1", self.puerto), _RelayHandler)
        except OSError:
            return False
        srv.allow_reuse_address = True
        self._servidor = srv
        self._hilo = threading.Thread(target=srv.serve_forever, daemon=True)
        self._hilo.start()
        return True

    def detener(self) -> None:
        srv = self._servidor
        self._servidor = None
        self._hilo = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass


# ------------------------------- farmer -------------------------------

ORDEN = [
    "PLAY_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO",
    "WATCH_VIDEO_ON_MOBILE",
    "ACHIEVEMENT_IN_ACTIVITY",
    "STREAM_ON_DESKTOP",
]


def _ranking(k: str) -> int:
    try:
        return ORDEN.index(k)
    except ValueError:
        return 999


class ErrorMision(Exception):
    pass


class Farmer:
    """
    Corre quests una por una con pausa chill.

    `obtener_conexion` devuelve la Conexion abierta por app.py (o None si no
    estamos en modo token). Se usa para self-join a canales de voz cuando una
    quest PLAY_ACTIVITY lo requiere.
    """

    def __init__(
        self,
        obtener_token: Callable[[], str],
        obtener_conexion: Callable[[], Any],
    ) -> None:
        self._obtener_token = obtener_token
        self._obtener_conexion = obtener_conexion
        self._parar = False
        self._hilo: threading.Thread | None = None
        self._estado_candado = threading.RLock()
        self._estado: dict[str, Any] = {
            "activo": False,
            "total": 0,
            "hecho": 0,
            "actual": "",
            "log": [],
            "esperando_voice": False,
            "error": None,
        }
        self._log: deque = deque(maxlen=TOPE_LOG)

    # ---------------- estado ----------------

    def estado(self) -> dict[str, Any]:
        with self._estado_candado:
            e = dict(self._estado)
            e["log"] = list(self._log)
            return e

    def _set(self, **kw) -> None:
        with self._estado_candado:
            self._estado.update(kw)

    def _log_msg(self, texto: str, tono: str = "info") -> None:
        with self._estado_candado:
            self._log.appendleft({"t": time.time(), "texto": texto, "tono": tono})

    # ---------------- control ----------------

    def iniciar(self) -> bool:
        if self._estado["activo"]:
            return False
        if not self._obtener_token():
            self._set(error="Pichoni no tiene tu token (modo RPC). Cambiá a modo token.")
            return False
        self._parar = False
        self._log.clear()
        self._set(activo=True, total=0, hecho=0, actual="", error=None, esperando_voice=False)
        self._hilo = threading.Thread(target=self._correr_seguro, daemon=True)
        self._hilo.start()
        return True

    def detener(self) -> None:
        self._parar = True
        self._log_msg("deteniendo…", "warn")

    # ---------------- core ----------------

    def _cabeceras(self) -> dict[str, str]:
        import base64
        sp = {
            "os": "Windows", "browser": "Discord Client",
            "release_channel": "stable", "client_version": "1.0.9273",
            "os_version": "10.0.26300", "os_arch": "x64", "app_arch": "x64",
            "system_locale": "es-ES",
            "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) discord/1.0.9273 Chrome/128.0.6613.186 Electron/32.2.0 Safari/537.36",
            "browser_version": "32.2.0", "client_build_number": 693686,
            "native_build_number": 101316, "client_event_source": None,
            "has_client_mods": False,
        }
        xsp = base64.b64encode(json.dumps(sp, separators=(",", ":")).encode()).decode()
        return {
            "Authorization": self._obtener_token(),
            "Content-Type": "application/json",
            "X-Super-Properties": xsp,
            "X-Discord-Locale": "es-ES",
            "X-Discord-Timezone": "America/Argentina/Buenos_Aires",
            "User-Agent": sp["browser_user_agent"],
        }

    def _get(self, ruta: str) -> Any:
        r = requests.get(f"{API}{ruta}", headers=self._cabeceras(), timeout=15)
        if r.status_code >= 400:
            raise ErrorMision(f"GET {ruta} -> {r.status_code} {r.text[:200]}")
        return r.json() if r.content else None

    def _post(self, ruta: str, cuerpo: dict | None = None) -> Any:
        r = requests.post(f"{API}{ruta}", headers=self._cabeceras(),
                          json=cuerpo or {}, timeout=20)
        if r.status_code >= 400:
            raise ErrorMision(f"POST {ruta} -> {r.status_code} {r.text[:200]}")
        return r.json() if r.content else None

    def _del(self, ruta: str) -> None:
        requests.delete(f"{API}{ruta}", headers=self._cabeceras(), timeout=10)

    def _chill(self, a: float, b: float) -> None:
        total = random.uniform(a, b)
        fin = time.time() + total
        while time.time() < fin:
            if self._parar:
                return
            time.sleep(0.2)

    # ---------------- iter principal ----------------

    def _correr_seguro(self) -> None:
        try:
            self._correr()
        except Exception as e:
            self._log_msg(f"error: {e}", "bad")
            self._set(error=str(e))
        finally:
            self._set(activo=False, actual="", esperando_voice=False)
            self._log_msg("terminado", "ok")

    def _correr(self) -> None:
        self._log_msg("buscando misiones…", "info")
        quests = self._misiones_vivas()
        if not quests:
            self._log_msg("no hay misiones activas", "info")
            return

        # Fase 1: aceptar las que no están aceptadas
        no_aceptadas = [q for q in quests if not (q.get("user_status") or {}).get("enrolled_at")]
        if no_aceptadas:
            self._log_msg(f"aceptando {len(no_aceptadas)}…", "info")
            for q in no_aceptadas:
                if self._parar:
                    return
                nombre = self._nombre(q)
                try:
                    self._post(f"/quests/{q['id']}/enroll", {
                        "location": 11,
                        "platform": "desktop",
                        "is_targeted": False,
                        "metadata_sealed": None,
                        "traffic_metadata_sealed": q.get("traffic_metadata_sealed"),
                    })
                    self._log_msg(f"✓ aceptada: {nombre}", "ok")
                except ErrorMision as e:
                    self._log_msg(f"× {nombre}: {e}", "bad")
                self._chill(2.5, 4.5)

        # Fase 2: farmear de a 1
        quests = self._misiones_vivas()
        pendientes = [q for q in quests if not (q.get("user_status") or {}).get("completed_at")]
        self._set(total=len(pendientes), hecho=0)
        if not pendientes:
            self._log_msg("nada para farmear", "info")
            return
        self._log_msg(f"farmeando {len(pendientes)} de a 1", "info")
        for i, q in enumerate(pendientes):
            if self._parar:
                return
            nombre = self._nombre(q)
            self._set(actual=nombre)
            self._log_msg(f"▶ {nombre}", "info")
            try:
                self._una(q)
                self._log_msg(f"✓ {nombre}", "ok")
            except ErrorMision as e:
                self._log_msg(f"× {nombre}: {e}", "bad")
            self._set(hecho=i + 1)
            self._chill(4.0, 7.0)

    # ---------------- helpers quests ----------------

    def _misiones_vivas(self) -> list[dict[str, Any]]:
        try:
            datos = self._get("/quests/@me")
        except ErrorMision as e:
            self._log_msg(f"no pude listar misiones: {e}", "bad")
            return []
        ahora = time.time()
        vivas: list[dict[str, Any]] = []
        for q in datos.get("quests", []) if isinstance(datos, dict) else datos:
            cfg = q.get("config", {})
            try:
                expira = _ts(cfg.get("expires_at"))
                empieza = _ts(cfg.get("starts_at"))
            except Exception:
                continue
            if ahora >= expira or ahora < empieza:
                continue
            if (q.get("user_status") or {}).get("completed_at"):
                continue
            vivas.append(q)
        return vivas

    def _nombre(self, q: dict) -> str:
        return ((q.get("config") or {}).get("messages", {}).get("quest_name")
                or q.get("id", "quest"))

    def _tareas(self, q: dict) -> dict[str, dict]:
        cfg = q.get("config", {})
        for clave in ("task_config_v2", "task_config"):
            tc = cfg.get(clave) or {}
            if tc.get("tasks"):
                return tc["tasks"]
        return {}

    def _tipos(self, q: dict) -> list[str]:
        return sorted(self._tareas(q).keys(), key=_ranking)

    def _app_id(self, q: dict, kind: str) -> str | None:
        t = self._tareas(q).get(kind, {})
        apps = t.get("applications") or []
        if apps and apps[0].get("id"):
            return str(apps[0]["id"])
        return str(t.get("application_id")
                   or (q.get("config") or {}).get("application", {}).get("id")
                   or (q.get("config") or {}).get("application_id") or "") or None

    def _meta(self, q: dict, kind: str) -> int:
        t = self._tareas(q).get(kind, {})
        return int(t.get("target") or t.get("target_value") or 0)

    def _progreso(self, q: dict, kind: str) -> int:
        try:
            cur = self._get(f"/quests/{q['id']}")
        except ErrorMision:
            cur = q
        return int(((cur or {}).get("user_status") or {}).get("progress", {})
                   .get(kind, {}).get("value") or 0)

    def _hecha(self, q: dict, kind: str) -> bool:
        try:
            cur = self._get(f"/quests/{q['id']}")
        except ErrorMision:
            return False
        s = (cur or {}).get("user_status") or {}
        if s.get("completed_at"):
            return True
        meta = self._meta(q, kind)
        if not meta:
            return False
        return ((s.get("progress") or {}).get(kind, {}).get("value") or 0) >= meta

    # ---------------- orquestador por quest ----------------

    def _una(self, q: dict) -> None:
        tipos = self._tipos(q)
        if not tipos:
            raise ErrorMision("sin tareas definidas")
        ultimo: Exception | None = None
        for k in tipos:
            if self._parar:
                return
            if self._hecha(q, k):
                continue
            try:
                self._handler(k)(q, k)
                break
            except ErrorMision as e:
                ultimo = e
                self._log_msg(f"  {k} falló: {e}", "warn")
        else:
            if ultimo:
                raise ultimo
        self._reclamar(q)

    def _handler(self, kind: str) -> Callable[[dict, str], None]:
        if "WATCH_VIDEO" in kind:
            return self._video
        if kind == "PLAY_ACTIVITY":
            return self._actividad
        if "ACHIEVEMENT" in kind:
            return self._achievement
        if kind == "PLAY_ON_DESKTOP":
            return self._desktop
        return self._generico

    # ---------------- handlers ----------------

    def _video(self, q: dict, k: str) -> None:
        meta = self._meta(q, k) or 300
        got = self._progreso(q, k)
        ventana = 10
        primero = True
        fin = time.time() + min(max(meta * 1.5, 180), 25 * 60)
        enrolled = ((q.get("user_status") or {}).get("enrolled_at")
                    or self._get(f"/quests/{q['id']}")["user_status"]["enrolled_at"])
        try:
            enrol_ts = _ts(enrolled)
        except Exception:
            enrol_ts = time.time()
        while not self._parar and got < meta and time.time() < fin:
            permitido = meta if primero else int(min(meta, (time.time() - enrol_ts) + ventana))
            primero = False
            if permitido <= got:
                time.sleep(1.0)
                continue
            try:
                resp = self._post(f"/quests/{q['id']}/video-progress",
                                  {"timestamp": float(round(permitido, 6))})
                nueva = ((resp.get("progress") or {}).get(k, {}).get("value") or 0)
                if nueva:
                    got = max(got, int(nueva))
                    ventana = max(ventana, got)
                if resp.get("completed_at") or got >= meta:
                    return
            except ErrorMision:
                ventana = 10
            time.sleep(1.0)
        if got < meta:
            raise ErrorMision(f"timeout video ({got}/{meta})")

    def _desktop(self, q: dict, k: str) -> None:
        # Sin inyección en el renderer: Discord verifica el "running game" en
        # el cliente, así que desde Python no podemos spoofearlo.
        # Dejamos la quest para el farmer del browser; marcamos como skip.
        raise ErrorMision("PLAY_ON_DESKTOP requiere el farmer del browser (Discord Desktop)")

    def _generico(self, q: dict, k: str) -> None:
        raise ErrorMision(f"tipo {k} sin handler")

    def _achievement(self, q: dict, k: str) -> None:
        app_id = self._app_id(q, k)
        if not app_id:
            raise ErrorMision("sin application id")
        meta = self._meta(q, k) or 1
        # Rescatar ids de tokens previos para limpiar después
        try:
            tokens_antes = {t["id"] for t in (self._get("/oauth2/tokens") or [])
                            if (t.get("application") or {}).get("id") == app_id}
        except ErrorMision:
            tokens_antes = set()
        nuevos: list[str] = []
        try:
            # 1) authorize
            params = ("response_type=code&client_id=" + app_id +
                      "&scope=" + "identify applications.commands applications.entitlements".replace(" ", "+"))
            resp = self._post(f"/oauth2/authorize?{params}", {
                "permissions": "0",
                "authorize": True,
                "integration_type": 1,
                "location_context": {"guild_id": "10000", "channel_id": "10000", "channel_type": 10000},
            })
            location = resp.get("location") or ""
            import urllib.parse as _u
            code = _u.parse_qs(_u.urlparse(location).query).get("code", [""])[0]
            if not code:
                raise ErrorMision("sin code en authorize")
            # 2) proxy ticket
            ticket = self._post(f"/applications/{app_id}/proxy-tickets", {})["ticket"]
            # 3) acf authorize + progress — directamente a discordsays.com
            ref = (f"https://{app_id}.discordsays.com/?instance_id=example-cl-instance"
                   f"&platform=desktop&discord_proxy_ticket={_u.quote(ticket, safe='')}")
            hdr = {"Content-Type": "application/json", "X-Discord-Quest-ID": q["id"], "Referer": ref}
            auth = requests.post(
                f"https://{app_id}.discordsays.com/.proxy/acf/authorize",
                json={"code": code},
                headers={**hdr, "X-Auth-Token": ""},
                timeout=20,
            )
            if auth.status_code >= 400:
                raise ErrorMision(f"authorize {auth.status_code}: {auth.text[:200]}")
            tok = auth.json()["token"]
            prog = requests.post(
                f"https://{app_id}.discordsays.com/.proxy/acf/quest/progress",
                json={"quest_id": q["id"], "progress": meta},
                headers={**hdr, "X-Auth-Token": tok},
                timeout=20,
            )
            if prog.status_code >= 400:
                raise ErrorMision(f"progress {prog.status_code}: {prog.text[:200]}")
            # pequeña espera para que el servidor marque la quest completa
            for _ in range(10):
                if self._parar or self._hecha(q, k):
                    break
                time.sleep(2)
        finally:
            try:
                for t in (self._get("/oauth2/tokens") or []):
                    if ((t.get("application") or {}).get("id") == app_id
                            and t["id"] not in tokens_antes):
                        self._del(f"/oauth2/tokens/{t['id']}")
            except Exception:
                pass

    def _actividad(self, q: dict, k: str) -> None:
        app_id = self._app_id(q, k)
        if not app_id:
            raise ErrorMision("sin application id")
        meta = self._meta(q, k) or 300

        conex = self._obtener_conexion()
        if conex is None or not hasattr(conex, "unirse_voz"):
            raise ErrorMision("necesita modo token (Conexion con gateway)")

        # buscar algún canal de voz de algún guild del usuario
        guild_id, channel_id = self._pick_voice(conex)
        if not guild_id:
            raise ErrorMision("entrá a un servidor con canal de voz para esta quest")

        usuario = self._get("/users/@me")
        uid = str(usuario["id"])

        self._log_msg(f"uniéndome al voice {channel_id}…", "info")
        conex.unirse_voz(guild_id, channel_id)
        # darle tiempo al gateway para que la sesión esté lista
        time.sleep(2.5)

        stream_key = f"guild:{guild_id}:{channel_id}:{uid}"
        body = {"stream_key": stream_key, "application_id": str(app_id), "terminal": False}

        fin = time.time() + 25 * 60
        ultimo_prog = -1
        estancado = 0
        try:
            while not self._parar and time.time() < fin:
                try:
                    r = self._post(f"/quests/{q['id']}/heartbeat", body)
                except ErrorMision as e:
                    # si era 404 la quest ya no existe, se corta; otros reintenta
                    if "404" in str(e):
                        raise
                    r = None
                prog = (r or {}).get("progress", {}).get(k, {}).get("value", 0) if r else 0
                if prog == ultimo_prog:
                    estancado += 1
                else:
                    estancado = 0
                ultimo_prog = prog
                if self._hecha(q, k):
                    try:
                        self._post(f"/quests/{q['id']}/heartbeat",
                                   {**body, "terminal": True})
                    except Exception:
                        pass
                    return
                if estancado >= 5:
                    raise ErrorMision(f"activity estancado en {prog}")
                # chill 20s
                for _ in range(100):
                    if self._parar:
                        return
                    time.sleep(0.2)
            raise ErrorMision("timeout activity")
        finally:
            try:
                conex.salir_voz()
            except Exception:
                pass

    def _pick_voice(self, conex: Any) -> tuple[str | None, str | None]:
        """
        Devuelve (guild_id, channel_id) de ALGÚN canal de voz al que el usuario
        pueda entrar. Pregunta al API con el token.
        """
        try:
            guilds = self._get("/users/@me/guilds") or []
        except ErrorMision:
            return None, None
        for g in guilds:
            gid = str(g["id"])
            try:
                canales = self._get(f"/guilds/{gid}/channels") or []
            except ErrorMision:
                continue
            for c in canales:
                if c.get("type") == 2:  # GUILD_VOICE
                    return gid, str(c["id"])
        return None, None

    def _reclamar(self, q: dict) -> None:
        try:
            cur = self._get(f"/quests/{q['id']}")
        except ErrorMision:
            return
        s = (cur or {}).get("user_status") or {}
        if not s.get("completed_at") or s.get("claimed_at"):
            return
        try:
            platforms = (q.get("config") or {}).get("rewards_config", {}).get("platforms") or [0]
            self._post(f"/quests/{q['id']}/claim-reward", {
                "location": 11,
                "platform": platforms[0] if platforms else 0,
            })
            self._log_msg(f"  reward reclamada", "ok")
        except ErrorMision as e:
            self._log_msg(f"  claim: {e}", "warn")


def _ts(valor: Any) -> float:
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    s = str(valor)
    # ISO8601 con/ sin "Z"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    from datetime import datetime
    return datetime.fromisoformat(s).timestamp()
