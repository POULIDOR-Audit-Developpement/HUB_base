# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Client HTTP du moteur de mise à jour de l'hôte (hubctl-update, :8778).

hub-api ne parle JAMAIS au socket Docker pour un déploiement : toute mise
à jour (Hub, socle, apps) est un job du moteur hôte, soumis et suivi par
ce client (spec 2026-12-06, livraison 3). Le démon `hubctl update --serve`
(settings.update_service_url, http://host.docker.internal:8778) est le
même service que proxifient routes/updates.py, atelier.py et
vault.py — même patron, même jeton :

- un httpx.AsyncClient NEUF par appel (timeout update_engine_timeout) ;
- jeton partagé X-Atelier-Token, RÉUTILISÉ du fichier atelier (monté :ro,
  cf. _read_atelier_token) sur tout sauf GET /health (liveness publique) :
  aucune nouvelle surface, aucun nouveau secret ;
- moteur injoignable (connexion refusée, timeout, connexion coupée en
  cours d'échange) ou jeton absent ou inutilisable ⇒ EngineUnreachable :
  l'appelant répond un état verbalisé, JAMAIS un repli local ;
- code hors contrat ou réponse illisible ⇒ EngineError(status, body).

Contrat du démon (tâche 2 du plan, figé) :

    GET  /health                        {service, ok, engine, job_active}
    GET  /jobs?active=1&compact=1       {jobs: [vue…]}
    GET  /jobs/<id>                     vue
    GET  /jobs/<id>/events?after=<seq>  {events: […]}
    GET  /jobs/<id>/log?step=&offset=   {step, offset, next_offset, lines}
    POST /jobs                          {kind, subject, dry_run,
                                         auto_approve, …request}
    POST /jobs/<id>/approve             {"values": {…}}
    POST /jobs/<id>/(recheck|resume|cancel)
    GET  /source ; PUT /source          {"url"?, "pat"?} → {url, pat_set}

Les méthodes d'action rendent (status, body) TELS QUELS pour
200/202/400/409 — passthrough strict : la shape est décidée par le
moteur, le Hub ne la déduit pas (un 409 reste un 409, jamais un 500
masqué). Les méthodes de lecture rendent la vue (200 attendu) ; les
enveloppes {jobs: …} et {events: …} sont déballées en listes. Toute
autre réponse lève EngineError, qui porte le code et le corps du moteur
(une route proxy peut ainsi les restituer) : « journal absent » (404 de
/jobs/<id>/log) est un état NOMINAL du suivi et n'est pas journalisé.

Journal : AUCUNE ligne ne contient un corps de requête — le PAT du
réglage Source ne voyage que dans le corps de PUT /source — ni un corps
de réponse, ni le jeton. Seules les anomalies sont journalisées
(méthode, chemin, code) : le miroir relit les jobs toutes les 2 s.
"""
import logging
from collections.abc import Collection
from urllib.parse import quote

import httpx

from app.config import get_settings
from app.routes.atelier import _read_atelier_token

logger = logging.getLogger(__name__)

# Codes que les méthodes d'action rendent tels quels : succès (200, 202)
# et refus NOMINAUX du moteur (400 demande invalide, 409 transition
# impossible). Tout autre code (401/403 jeton désynchronisé, 404 job
# inconnu, 5xx) est une EngineError.
PASSTHROUGH_STATUSES = frozenset({200, 202, 400, 409})

# Le seul code attendu d'une lecture.
_OK = frozenset({200})

# Corps verbalisé quand celui du moteur est illisible ou d'une forme
# inattendue (même libellé que les proxys de routes/updates.py).
INVALID_BODY_DETAIL = "Réponse invalide du moteur de mise à jour."


class EngineUnreachable(Exception):
    """Le moteur n'a pas répondu — connexion refusée, timeout, connexion
    coupée — ou le jeton partagé manque côté Hub (absent, vide, inutilisable
    comme en-tête).

    L'état du moteur est alors INCONNU : l'appelant renonce et le dit
    (503 verbalisé, opération d'atelier refusée, miroir inchangé), il ne
    déduit rien et n'exécute rien localement.
    """


class EngineError(Exception):
    """Réponse du moteur hors contrat de la méthode appelée.

    ``status`` et ``body`` sont ceux du moteur (502 + INVALID_BODY_DETAIL
    si le corps est illisible) : une route proxy peut les restituer tels
    quels. Le message ne reprend JAMAIS le corps — un moteur qui y
    échoïterait un secret ne passerait pas par un journal d'erreurs.
    """

    def __init__(self, status: int, body: dict,
                 message: str | None = None) -> None:
        super().__init__(message or f"moteur de mise à jour : HTTP {status}")
        self.status = status
        self.body = body


def _segment(value: object) -> str:
    """Valeur encodée comme UN segment de chemin (un identifiant hostile
    ne déforme ni la route ni la requête)."""
    return quote(str(value), safe="")


def _json_object(resp: httpx.Response) -> dict | None:
    """Corps JSON objet de la réponse ; None s'il est illisible ou n'est
    pas un objet."""
    try:
        payload = resp.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _header_safe(value: str) -> bool:
    """Valeur utilisable comme valeur d'en-tête HTTP : ASCII imprimable.

    Tout autre caractère fait échouer l'échange HORS du contrat
    d'exceptions — UnicodeEncodeError pour du non-ASCII, en-tête illégal
    pour un caractère de contrôle.
    """
    return bool(value) and value.isascii() and value.isprintable()


class EngineClient:
    """Client du démon : base_url + jeton, sans état — chaque appel ouvre
    et ferme son propre httpx.AsyncClient (patron des proxys de
    routes/updates.py)."""

    def __init__(self, base_url: str, token: str,
                 *, timeout: float = 30.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout

    # ── Transport ──────────────────────────────────────────────────────

    async def _send(self, method: str, path: str, *,
                    params: dict[str, str] | None = None,
                    json_body: dict | None = None,
                    auth: bool = True) -> httpx.Response:
        """Un échange avec le moteur.

        `path` est un chemin du moteur, sans query (elle est construite
        par `params`) ; `json_body` le corps, `None` = sans corps. Les
        journaux ne citent que la méthode et le chemin, plus ce que
        l'erreur httpx a de sûr : son message pour un refus de connexion
        ou un délai, sa seule CLASSE pour toute autre erreur de transport
        (un en-tête illégal y est cité en clair) — jamais la requête,
        ses en-têtes ni son corps.
        """
        headers = {"X-Atelier-Token": self._token} if auth else None
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as http:
                return await http.request(
                    method, f"{self._base_url}{path}",
                    params=params, json=json_body, headers=headers)
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            logger.warning(f"moteur de mise à jour injoignable "
                           f"({method} {path}) : {e}")
            raise EngineUnreachable(
                f"Moteur de mise à jour injoignable ({method} {path})") from e
        except httpx.TransportError as e:
            # Connexion coupée en cours d'échange : l'état du moteur est
            # inconnu, exactement comme sur un refus de connexion — même
            # exception, pour que le garde-fou atelier et le miroir ne
            # dépendent que d'elle.
            # Seule la CLASSE est journalisée, et la cause n'est pas
            # chaînée : une erreur de protocole locale (en-tête illégal)
            # cite la valeur de l'en-tête — donc le jeton — dans son
            # message.
            logger.warning("connexion au moteur de mise à jour coupée "
                           f"({method} {path}) : {type(e).__name__}")
            raise EngineUnreachable(
                "Connexion au moteur de mise à jour coupée "
                f"({method} {path})") from None
        except httpx.HTTPError as e:
            logger.warning(f"erreur HTTP vers le moteur de mise à jour "
                           f"({method} {path}) : {e}")
            raise EngineError(502, {"detail": INVALID_BODY_DETAIL}) from e

    async def _exchange(self, method: str, path: str, *,
                        accepted: Collection[int],
                        params: dict[str, str] | None = None,
                        json_body: dict | None = None,
                        auth: bool = True,
                        quiet: Collection[int] = ()) -> tuple[int, dict]:
        """Un échange, décodé une seule fois pour toutes les méthodes :
        (code, corps) si le code est accepté, EngineError sinon.

        EngineError porte le code du moteur et son corps — ou le corps
        verbalisé INVALID_BODY_DETAIL s'il est illisible ; un corps
        illisible sous un code accepté est une 502 : on ne rend jamais un
        corps inventé. Les codes de `quiet` sont des états nominaux, non
        journalisés. Ni le succès ni un refus attendu ne le sont : la
        route proxy audite.
        """
        resp = await self._send(method, path, params=params,
                                json_body=json_body, auth=auth)
        payload = _json_object(resp)
        if resp.status_code not in accepted:
            if resp.status_code not in quiet:
                logger.warning("code HTTP inattendu du moteur de mise à "
                               f"jour ({method} {path} : HTTP "
                               f"{resp.status_code})")
            raise EngineError(
                resp.status_code,
                payload if payload is not None
                else {"detail": INVALID_BODY_DETAIL})
        if payload is None:
            logger.warning("réponse non JSON du moteur de mise à jour "
                           f"({method} {path} : HTTP {resp.status_code})")
            raise EngineError(502, {"detail": INVALID_BODY_DETAIL})
        return resp.status_code, payload

    async def _view(self, path: str, *, method: str = "GET",
                    params: dict[str, str] | None = None,
                    json_body: dict | None = None, auth: bool = True,
                    quiet: Collection[int] = ()) -> dict:
        """Méthode de lecture : la vue du moteur (200 attendu)."""
        _, view = await self._exchange(method, path, accepted=_OK,
                                       params=params, json_body=json_body,
                                       auth=auth, quiet=quiet)
        return view

    async def _views(self, path: str, key: str, *,
                     params: dict[str, str] | None = None) -> list[dict]:
        """Une enveloppe {key: [vue…]} → la liste des vues. Une forme
        inattendue est une erreur : une liste vide ferait croire à un
        parc sans job."""
        payload = await self._view(path, params=params)
        views = payload.get(key)
        if not isinstance(views, list) or not all(
                isinstance(view, dict) for view in views):
            logger.warning("réponse inattendue du moteur de mise à jour "
                           f"({path} : « {key} » absent ou non liste)")
            raise EngineError(502, {"detail": INVALID_BODY_DETAIL})
        return views

    async def _act(self, path: str,
                   json_body: dict | None = None) -> tuple[int, dict]:
        """Méthode d'action : (code, corps) du moteur tels quels pour
        PASSTHROUGH_STATUSES, EngineError sinon."""
        return await self._exchange("POST", path, json_body=json_body,
                                    accepted=PASSTHROUGH_STATUSES)

    # ── Lectures ───────────────────────────────────────────────────────

    async def health(self) -> dict:
        """GET /health — liveness SANS jeton : {service, ok, engine,
        job_active}."""
        return await self._view("/health", auth=False)

    async def list_jobs(self, *, active: bool = False,
                        compact: bool = True) -> list[dict]:
        """GET /jobs — les derniers jobs, le plus récent d'abord.

        compact (défaut) : vues sans `log_tail`. active : seuls les états
        non terminaux (les deux filtres se combinent).
        """
        params: dict[str, str] = {}
        if active:
            params["active"] = "1"
        if compact:
            params["compact"] = "1"
        return await self._views("/jobs", "jobs", params=params or None)

    async def get_job(self, job_id: str) -> dict:
        """GET /jobs/<id> — la vue du job (avec `log_tail` et `remedy`)."""
        return await self._view(f"/jobs/{_segment(job_id)}")

    async def events(self, job_id: str, *, after: int = 0) -> list[dict]:
        """GET /jobs/<id>/events?after=<seq> — les événements de seq >
        after (suivi incrémental)."""
        return await self._views(
            f"/jobs/{_segment(job_id)}/events", "events",
            params={"after": str(after)})

    async def log_tail(self, job_id: str, *, step: str | None = None,
                       offset: int = 0) -> dict:
        """GET /jobs/<id>/log?step=&offset= — {step, offset, next_offset,
        lines} : les lignes du journal de `step` (défaut : l'étape
        courante du job) au-delà de `offset`.

        Journal absent → EngineError(404, {"erreur": "journal absent"}) :
        étape pas encore écrite, état NOMINAL du suivi (non journalisé).
        """
        params: dict[str, str] = {}
        if step is not None:
            params["step"] = step
        params["offset"] = str(offset)
        return await self._view(f"/jobs/{_segment(job_id)}/log",
                                params=params, quiet=frozenset({404}))

    async def get_source(self) -> dict:
        """GET /source — {url, pat_set} : l'état du réglage, JAMAIS le
        PAT."""
        return await self._view("/source")

    # ── Actions ────────────────────────────────────────────────────────

    async def create_job(self, kind: str, subject: str, *,
                         dry_run: bool = False, auto_approve: bool = False,
                         request: dict | None = None) -> tuple[int, dict]:
        """POST /jobs — soumet un job (`kind` hub|app) et rend (status,
        corps) du moteur : (202, {"job": vue}), (409, {"detail": …}),
        (400, {"erreur": …}).

        `request` porte la demande de transaction d'app (mode, identity,
        values) ; les arguments font foi sur toute clé homonyme (même
        règle que le moteur : les drapeaux sont rangés au premier niveau
        de la demande). Aucun secret n'y entre — le moteur le refuse.
        """
        body = {**(request or {}), "kind": kind, "subject": subject,
                "dry_run": bool(dry_run), "auto_approve": bool(auto_approve)}
        return await self._act("/jobs", body)

    async def approve(self, job_id: str,
                      values: dict[str, str]) -> tuple[int, dict]:
        """POST /jobs/<id>/approve — corps {"values": {…}} (valeurs non
        secrètes de la demande d'app)."""
        return await self._act(f"/jobs/{_segment(job_id)}/approve",
                               {"values": dict(values)})

    async def _transition(self, job_id: str, action: str) -> tuple[int, dict]:
        """POST /jobs/<id>/<action>, corps JSON vide."""
        return await self._act(f"/jobs/{_segment(job_id)}/{action}", {})

    async def recheck(self, job_id: str) -> tuple[int, dict]:
        """POST /jobs/<id>/recheck — recontrôle après étape hôte
        (409 si le job n'est pas `blocked_host_step`)."""
        return await self._transition(job_id, "recheck")

    async def resume(self, job_id: str) -> tuple[int, dict]:
        """POST /jobs/<id>/resume — reprise d'un job `interrupted`
        (409 sinon)."""
        return await self._transition(job_id, "resume")

    async def cancel(self, job_id: str) -> tuple[int, dict]:
        """POST /jobs/<id>/cancel — 409 si le job est en cours."""
        return await self._transition(job_id, "cancel")

    async def set_source(self, *, url: str | None,
                         pat: str | None) -> dict:
        """PUT /source — change le réglage Source et rend la vue {url,
        pat_set}.

        None = inchangé (la clé est omise) ; pat="" supprime le PAT de
        l'hôte. Le PAT ne voyage que dans le corps de cette requête :
        jamais dans l'URL, un en-tête ou un journal. Refus du moteur (400
        : URL invalide, PAT mal formé) → EngineError(400, corps).
        """
        body: dict = {}
        if url is not None:
            body["url"] = url
        if pat is not None:
            body["pat"] = pat
        return await self._view("/source", method="PUT", json_body=body)


def get_engine() -> EngineClient:
    """Le client configuré par les réglages du Hub (update_service_url,
    jeton du fichier atelier, timeout update_engine_timeout).

    Jeton absent, vide, ou inutilisable comme valeur d'en-tête HTTP
    (non ASCII, caractère de contrôle) → EngineUnreachable AVANT tout
    échange : sans jeton utilisable, l'état du moteur est inconnu —
    l'appelant renonce (à resynchroniser, pas un 401 du service). Même
    conduite que les proxys (routes/updates.py) : rien n'est
    journalisé ici, _read_atelier_token le fait déjà pour un fichier
    illisible.
    """
    settings = get_settings()
    token = _read_atelier_token(settings.atelier_service_token_file)
    if not _header_safe(token):
        raise EngineUnreachable(
            "Jeton atelier absent, vide ou inutilisable comme en-tête "
            f"HTTP côté Hub ({settings.atelier_service_token_file})")
    return EngineClient(settings.update_service_url, token,
                        timeout=settings.update_engine_timeout)
