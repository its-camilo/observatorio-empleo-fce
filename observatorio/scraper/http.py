"""Cliente HTTP educado: pausas, reintentos con espera creciente y proxies rotativos."""
from __future__ import annotations

import itertools
import logging
import random
import time
from collections.abc import Callable

import requests

from observatorio.config import ajustes

log = logging.getLogger("observatorio.http")

AGENTES = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:131.0) Gecko/20100101 Firefox/131.0",
]


class FuenteBloqueada(Exception):
    """La fuente respondió repetidamente con bloqueo (429/999/403)."""


class ConsultaLinkedInAbortada(Exception):
    """Una consulta concreta superó el tiempo tolerable ante bloqueos HTTP."""


class ClienteHttp:
    def __init__(
        self,
        fuente: str,
        retraso: tuple[float, float] = (2.0, 4.0),
        proxies: list[str] | None = None,
        reintentos: int = 4,
        espera_base: float = 20.0,
        idioma: str = "es-CO,es;q=0.9,en;q=0.7",
        *,
        navegador_invitado: bool = False,
    ):
        self.fuente = fuente
        self.retraso = retraso
        self.reintentos = reintentos
        self.espera_base = espera_base
        self.navegador_invitado = navegador_invitado
        self._referer = "https://www.linkedin.com/jobs/"
        if proxies is not None:
            self.proxies = proxies
        elif navegador_invitado:
            self.proxies = []
        else:
            self.proxies = ajustes().proxies
        self._ciclo = itertools.cycle(self.proxies) if self.proxies else None
        self.sesion = requests.Session()
        self.sesion.headers.update({"Accept-Language": idioma,
                                    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"})
        self.limitado = False
        self.bloqueos_seguidos = 0
        self.peticiones = 0
        self._penalizar_hasta: dict[str, float] = {}
        self._proxy_actual: str | None = None
        self._429_en_consulta = 0
        self._consultas_bloqueadas_seguidas = 0
        self._inicio_consulta: float | None = None
        self.max_segundos_consulta_bloqueada = 900.0
        self.max_consultas_bloqueadas_seguidas = 5
        self.pausa_fuente_bloqueada_seg = 20 * 60
        self.on_espera_larga: Callable[[], None] | None = None
        self._umbral_espera_larga_seg = 20.0

    def fijar_referer(self, url: str) -> None:
        self._referer = url

    def _headers_pedido(self, url: str, ua: str, extra: dict | None = None) -> dict:
        h = {"User-Agent": ua, **(extra or {})}
        if not self.navegador_invitado:
            return h
        api = "/jobs-guest/" in url or "/jobs/api/" in url
        h.update(
            {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "es-CO,es;q=0.9,en;q=0.8",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
                "Referer": self._referer,
                "Sec-Fetch-Dest": "empty" if api else "document",
                "Sec-Fetch-Mode": "cors" if api else "navigate",
                "Sec-Fetch-Site": "same-origin",
                "Upgrade-Insecure-Requests": "1",
            }
        )
        if "Chrome" in ua:
            h["Sec-Ch-Ua"] = '"Chromium";v="130", "Google Chrome";v="130", "Not?A_Brand";v="99"'
            h["Sec-Ch-Ua-Mobile"] = "?0"
            h["Sec-Ch-Ua-Platform"] = '"Windows"'
        return h

    def iniciar_consulta(self) -> None:
        """Reinicia contadores de bloqueo por consulta."""
        self._429_en_consulta = 0
        self._inicio_consulta = time.time()
        if self._ciclo:
            self._proxy_actual = self._elegir_proxy()
        else:
            self._proxy_actual = None

    def finalizar_consulta(self, *, bloqueada: bool) -> None:
        if bloqueada:
            self._consultas_bloqueadas_seguidas += 1
        else:
            self._consultas_bloqueadas_seguidas = 0
            self.bloqueos_seguidos = 0

    def debe_enfriar_fuente(self) -> bool:
        return self._consultas_bloqueadas_seguidas >= self.max_consultas_bloqueadas_seguidas

    def _dormir(self, segundos: float) -> None:
        if segundos >= self._umbral_espera_larga_seg and self.on_espera_larga:
            try:
                self.on_espera_larga()
            except Exception:  # noqa: BLE001
                log.debug("[%s] liberar_bd antes de espera falló", self.fuente, exc_info=True)
        time.sleep(segundos)

    def enfriar_fuente(self) -> None:
        espera = self.pausa_fuente_bloqueada_seg * random.uniform(0.9, 1.1)
        log.warning("[%s] Varias consultas bloqueadas seguidas; pausa %.0f s antes de seguir", self.fuente, espera)
        self._dormir(espera)
        self._consultas_bloqueadas_seguidas = 0

    def consulta_supera_tope_bloqueo(self) -> bool:
        if self._inicio_consulta is None:
            return False
        if self._429_en_consulta == 0:
            return False
        return (time.time() - self._inicio_consulta) > self.max_segundos_consulta_bloqueada

    def _elegir_proxy(self) -> str | None:
        if not self._ciclo or not self.proxies:
            return None
        ahora = time.time()
        intentos = len(self.proxies)
        for _ in range(intentos):
            p = next(self._ciclo)
            if self._penalizar_hasta.get(p, 0) <= ahora:
                return p
        return min(self.proxies, key=lambda x: self._penalizar_hasta.get(x, 0))

    def _proxy(self) -> dict | None:
        p = self._proxy_actual or self._elegir_proxy()
        if not p:
            return None
        self._proxy_actual = p
        return {"http": p, "https": p}

    def _penalizar_proxy_actual(self) -> None:
        if self._proxy_actual:
            self._penalizar_hasta[self._proxy_actual] = time.time() + 600

    def pausa(self) -> None:
        lo, hi = self.retraso
        extra = 12.0 if self.limitado else 0.0
        self._dormir(random.uniform(lo, hi) + extra)

    def get(self, url: str, *, pausar: bool = True, **kwargs) -> requests.Response | None:
        return self.pedir("GET", url, pausar=pausar, **kwargs)

    def post(self, url: str, *, pausar: bool = True, **kwargs) -> requests.Response | None:
        return self.pedir("POST", url, pausar=pausar, **kwargs)

    def pedir(self, metodo: str, url: str, *, pausar: bool = True, **kwargs) -> requests.Response | None:
        """Devuelve la respuesta 200, None si es 404/410, o lanza FuenteBloqueada."""
        if pausar:
            self.pausa()
        kwargs.setdefault("timeout", 30)
        bloqueos_en_peticion = 0
        for intento in range(self.reintentos + 1):
            ua = random.choice(AGENTES)
            extra = kwargs.pop("headers", {})
            headers = self._headers_pedido(url, ua, extra)
            try:
                r = self.sesion.request(metodo, url, headers=headers, proxies=self._proxy(), **kwargs)
                self.peticiones += 1
            except requests.RequestException as e:
                espera = min(self.espera_base * (2 ** intento), 300) * random.uniform(0.6, 1.2)
                log.info("[%s] Error de conexión (%s); reintento en %.0fs", self.fuente, type(e).__name__, espera)
                if intento < self.reintentos:
                    self._dormir(espera)
                continue
            if r.status_code == 200:
                self.limitado = False
                return r
            if r.status_code in (404, 410):
                return None
            if r.status_code in (429, 999, 403, 503) or r.status_code >= 500:
                self.limitado = True
                self._429_en_consulta += 1
                bloqueos_en_peticion += 1
                self.bloqueos_seguidos += 1
                self._penalizar_proxy_actual()
                ra = r.headers.get("Retry-After")
                espera = float(ra) if ra and ra.isdigit() else min(self.espera_base * (2 ** intento), 300)
                espera *= random.uniform(0.8, 1.3)
                if intento < self.reintentos:
                    log.info("[%s] La fuente pidió bajar el ritmo (HTTP %s); espera %.0fs y reintenta",
                             self.fuente, r.status_code, espera)
                    self._dormir(espera)
                continue
            log.info("[%s] Respuesta inesperada HTTP %s en %s", self.fuente, r.status_code, url[:120])
            return None
        if bloqueos_en_peticion >= 1 and self.bloqueos_seguidos >= 3:
            raise FuenteBloqueada(f"{self.fuente} bloqueó varias consultas seguidas")
        return None


def explicar_error(fuente: str, e: Exception) -> str:
    """Mensaje en lenguaje sencillo para el reporte de ejecución (RF-16)."""
    nombre = {"linkedin": "LinkedIn", "indeed": "Indeed", "google": "Google Jobs", "computrabajo": "Computrabajo",
              "coursera": "Coursera", "edx": "edX", "platzi": "Platzi"}.get(fuente, fuente)
    texto = str(e)
    if isinstance(e, ConsultaLinkedInAbortada):
        return (f"{nombre} limitó esta consulta durante demasiado tiempo (HTTP 429). "
                "Se pasó a la siguiente consulta; reanude la corrida más tarde.")
    if isinstance(e, FuenteBloqueada) or "429" in texto or "999" in texto or "blocked" in texto.lower():
        return (f"{nombre} está limitando o bloqueando las consultas. Se guardó lo que ya se había extraído. "
                f"Reintente más tarde (la corrida se puede reanudar).")
    if isinstance(e, (requests.ConnectionError, requests.Timeout)) or "timed out" in texto.lower():
        return f"No hubo conexión estable con {nombre}. Se guardó lo extraído; reintente más tarde."
    if isinstance(e, (KeyError, AttributeError, IndexError, ValueError)):
        return (f"La página de {nombre} parece haber cambiado y no se pudo leer ({type(e).__name__}). "
                f"Las demás fuentes siguieron. Avise a Desarrollo (ver documentación técnica, 'Si una página cambia').")
    return f"Error en {nombre}: {texto[:300]}"