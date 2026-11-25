"""Client API Legifrance (PISTE) — OAuth2 + recherche + consultation d'articles."""

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Dataclass resultat (conservee pour retrocompat avec chat.py)
# ---------------------------------------------------------------------------


@dataclass
class ResultatLegifrance:
    """Un resultat de recherche Legifrance."""
    texte: str
    titre: str
    reference: str
    url: str


def formater_contexte_legifrance(resultats: list[ResultatLegifrance]) -> str:
    """Formate les resultats Legifrance en texte pour le prompt LLM.

    Conservee pour retrocompat — a terme supprimable.
    """
    if not resultats:
        return "Aucun resultat trouve sur Legifrance."
    if len(resultats) == 1 and resultats[0].reference == "":
        return resultats[0].texte
    parties = []
    for i, r in enumerate(resultats, 1):
        header = f"[{i}] {r.reference}"
        if r.url:
            header += f"\n    Lien: {r.url}"
        parties.append(f"{header}\n{r.texte}")
    return "\n\n---\n\n".join(parties)


# ---------------------------------------------------------------------------
# URLs par defaut (production PISTE)
# ---------------------------------------------------------------------------

_DEFAULT_OAUTH_URL = "https://oauth.piste.gouv.fr/api/oauth/token"
_DEFAULT_API_BASE = "https://api.piste.gouv.fr/dila/legifrance/lf-engine-app"

# Nombre max d'articles renvoyes au LLM par une recherche
_MAX_ARTICLES_SEARCH = 10

# Erreurs transitoires (quota depasse, passerelle indisponible) : un seul
# nouvel essai apres une courte pause.
_CODES_TRANSITOIRES = {429, 502, 503, 504}
_PAUSE_RETRY_S = 1.0
_PAUSE_RETRY_MAX_S = 5.0


class LegifranceIndisponible(Exception):
    """L'API Legifrance n'a pas pu repondre (erreur HTTP, timeout, quota).

    A distinguer d'une recherche sans resultat : le LLM ne doit pas en
    conclure qu'aucun article n'existe.
    """


def _pause_retry(resp: httpx.Response | None) -> float:
    """Duree d'attente avant le nouvel essai (Retry-After si fourni, borne)."""
    if resp is not None:
        try:
            return min(float(resp.headers.get("Retry-After", "")), _PAUSE_RETRY_MAX_S)
        except ValueError:
            pass
    return _PAUSE_RETRY_S


# ---------------------------------------------------------------------------
# LegifranceClient
# ---------------------------------------------------------------------------


class LegifranceClient:
    """Client asynchrone pour l'API Legifrance via PISTE.

    - Token OAuth2 cache en memoire, renouvele 60s avant expiration
    - httpx.AsyncClient singleton lazy, recree si ferme
    - Retry unique sur 401 (token expire)
    """

    def __init__(self):
        self._client_id = os.getenv("LEGIFRANCE_CLIENT_ID", "")
        self._client_secret = os.getenv("LEGIFRANCE_CLIENT_SECRET", "")
        self._oauth_url = os.getenv("PISTE_OAUTH_URL", _DEFAULT_OAUTH_URL)
        self._api_base = os.getenv("PISTE_API_BASE", _DEFAULT_API_BASE)

        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._http: httpx.AsyncClient | None = None
        self._environnement_logue = False

    @property
    def environnement(self) -> str:
        """"prod", "sandbox" ou "personnalise" selon l'URL OAuth utilisee."""
        if self._oauth_url == _DEFAULT_OAUTH_URL:
            return "prod"
        if "sandbox" in self._oauth_url:
            return "sandbox"
        return "personnalise"

    # --- HTTP client lifecycle ---

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=30.0)
        return self._http

    async def _post(self, url: str, **kwargs) -> httpx.Response:
        """POST avec un nouvel essai unique sur erreur transitoire.

        Concerne les codes 429/502/503/504 et les timeouts / erreurs de
        connexion. Les autres erreurs sont renvoyees telles quelles.
        """
        http = self._get_http()
        try:
            resp = await http.post(url, **kwargs)
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            logger.info("Legifrance : %s, nouvel essai...", type(exc).__name__)
            await asyncio.sleep(_PAUSE_RETRY_S)
            return await http.post(url, **kwargs)

        if resp.status_code in _CODES_TRANSITOIRES:
            pause = _pause_retry(resp)
            logger.info("Legifrance : HTTP %s, nouvel essai dans %.1f s",
                        resp.status_code, pause)
            await asyncio.sleep(pause)
            resp = await http.post(url, **kwargs)
        return resp

    # --- OAuth2 ---

    async def _ensure_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        if not self._environnement_logue:
            # Warning hors prod : une config sandbox oubliee doit se voir
            niveau = logging.INFO if self.environnement == "prod" else logging.WARNING
            logger.log(niveau, "API Legifrance : environnement PISTE %s (%s)",
                       self.environnement, self._api_base)
            self._environnement_logue = True

        resp = await self._post(
            self._oauth_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "scope": "openid",
            },
        )
        if resp.status_code in (400, 401, 403):
            logger.error(
                "Authentification PISTE refusee (HTTP %s, environnement %s) : "
                "verifier LEGIFRANCE_CLIENT_ID / LEGIFRANCE_CLIENT_SECRET et que "
                "l'application PISTE correspond bien a cet environnement.",
                resp.status_code, self.environnement,
            )
        resp.raise_for_status()
        data = resp.json()

        self._token = data["access_token"]
        self._token_expires_at = now + data.get("expires_in", 3600)
        return self._token

    async def _api_post(self, path: str, body: dict, *, _retried: bool = False) -> dict:
        """POST vers l'API PISTE avec gestion du token et retry 401 unique."""
        token = await self._ensure_token()

        resp = await self._post(
            f"{self._api_base}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=body,
        )

        if resp.status_code == 401 and not _retried:
            logger.info("Token expire, renouvellement...")
            self._token = None
            return await self._api_post(path, body, _retried=True)

        resp.raise_for_status()
        return resp.json()

    # --- Recherche ---

    async def search(
        self,
        mots_cles: str,
        nom_code: str | None = None,
    ) -> list[dict]:
        """Recherche dans les codes en vigueur.

        Essaie d'abord TOUS_LES_MOTS_DANS_UN_CHAMP, puis fallback
        UN_DES_MOTS si aucun resultat.

        Retourne liste de dicts {id, code, num, extrait} (vide si aucun
        resultat ou si les credentials ne sont pas configurees).

        Raises:
            LegifranceIndisponible: erreur API (500, quota, timeout...) apres
                le nouvel essai eventuel.
        """
        if not self._client_id or not self._client_secret:
            logger.warning("Credentials Legifrance non configurees.")
            return []

        for type_recherche in ("TOUS_LES_MOTS_DANS_UN_CHAMP", "UN_DES_MOTS"):
            try:
                resultats = await self._search_with_type(
                    mots_cles, type_recherche, nom_code
                )
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                logger.warning("Legifrance search %s echoue : %s", type_recherche, exc)
                raise LegifranceIndisponible(str(exc) or type(exc).__name__) from exc
            if resultats:
                return resultats

        return []

    async def _search_with_type(
        self,
        mots_cles: str,
        type_recherche: str,
        nom_code: str | None,
    ) -> list[dict]:
        # DATE_VERSION attend un timestamp en ms (version en vigueur a cette
        # date). Une valeur texte ("VIGUEUR") fait repondre l'API en 500.
        filtres = [{"facette": "DATE_VERSION", "singleDate": int(time.time() * 1000)}]
        if nom_code:
            filtres.append({"facette": "NOM_CODE", "valeurs": [nom_code]})

        body = {
            "recherche": {
                "champs": [
                    {
                        "typeChamp": "ALL",
                        "criteres": [
                            {
                                "typeRecherche": type_recherche,
                                "valeur": mots_cles,
                                "operateur": "ET",
                            }
                        ],
                        "operateur": "ET",
                    }
                ],
                "filtres": filtres,
                "pageNumber": 1,
                "pageSize": 8,
                "sort": "PERTINENCE",
                "typePagination": "DEFAUT",
            },
            "fond": "CODE_DATE",
        }

        data = await self._api_post("/search", body)
        return self._parse_search_results(data)

    @staticmethod
    def _parse_search_results(data: dict) -> list[dict]:
        """Chaque resultat est un code ; les articles correspondants sont dans
        sections[].extracts[] (id LEGIARTI..., num, values = extraits surlignes)."""

        def _nettoyer(texte: str | None) -> str:
            return re.sub(r"</?mark>", "", texte or "").strip()

        resultats = []
        for item in data.get("results", []):
            titles = item.get("titles") or []
            code = _nettoyer(titles[0].get("title")) if titles else ""
            for section in item.get("sections") or []:
                for extract in section.get("extracts") or []:
                    if not extract.get("id"):
                        continue
                    values = extract.get("values") or []
                    resultats.append({
                        "id": extract["id"],
                        "code": code,
                        "num": extract.get("num") or extract.get("title") or "",
                        "extrait": _nettoyer(values[0] if values else ""),
                    })
                    if len(resultats) >= _MAX_ARTICLES_SEARCH:
                        return resultats
        return resultats

    # --- Consultation d'article ---

    async def get_article(self, article_id: str) -> dict:
        """Recupere le texte integral d'un article.

        Retourne {texte, etat, num, url}.
        En cas d'erreur API, retourne des champs vides + erreur.
        """
        if not self._client_id or not self._client_secret:
            logger.warning("Credentials Legifrance non configurees.")
            return {"texte": "", "etat": "", "num": "", "url": ""}

        try:
            data = await self._api_post("/consult/getArticle", {"id": article_id})
        except (httpx.HTTPStatusError, httpx.RequestError) as exc:
            logger.warning("Legifrance getArticle echoue pour %s : %s", article_id, exc)
            erreur = str(exc) or type(exc).__name__
            return {"texte": "", "etat": "", "num": "", "url": "", "erreur": erreur}

        article = data.get("article", data)
        texte_html = article.get("texte", article.get("texteHtml", ""))
        texte = re.sub(r"<[^>]+>", "", texte_html).strip()

        etat = article.get("etat", article.get("articleVersions", [{}])[0].get("etat", ""))
        num = article.get("num", "")

        url = f"https://www.legifrance.gouv.fr/codes/article_lc/{article_id}"

        return {
            "texte": texte,
            "etat": etat,
            "num": num,
            "url": url,
        }


# ---------------------------------------------------------------------------
# Singleton lazy
# ---------------------------------------------------------------------------

_client: LegifranceClient | None = None


def get_legifrance_client() -> LegifranceClient:
    """Retourne le singleton LegifranceClient."""
    global _client
    if _client is None:
        _client = LegifranceClient()
    return _client
