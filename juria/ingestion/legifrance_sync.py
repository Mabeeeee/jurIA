"""Synchronisation d'articles Legifrance dans ChromaDB."""

import logging
from datetime import date

from juria.config import get_embedding_model
from juria.rag.vector_store import get_vector_store

logger = logging.getLogger(__name__)


def synchroniser_article(
    article_id: str,
    texte: str,
    etat: str,
    meta: dict,
) -> str:
    """Synchronise un article Legifrance dans ChromaDB.

    Args:
        article_id: Identifiant LEGIARTI de l'article.
        texte: Texte integral de l'article.
        etat: Etat juridique (ex: "VIGUEUR", "ABROGE").
        meta: Dict avec au moins {code, num, url}.

    Returns:
        Statut: "retire", "ignore", "ajoute", "verifie" ou "mis_a_jour".
    """
    store = get_vector_store()
    doc_id = f"legi_{article_id}"
    today = date.today().isoformat()

    # --- Article non en vigueur ---
    if etat != "VIGUEUR":
        existant = store.collection.get(ids=[doc_id])
        if existant and existant["ids"]:
            store.collection.delete(ids=[doc_id])
            logger.info("Article %s retire (etat=%s)", article_id, etat)
            return "retire"
        return "ignore"

    # --- Article en vigueur : upsert ---
    existant = store.collection.get(ids=[doc_id], include=["documents", "metadatas"])
    ancien_texte = ""
    date_ajout = today
    if existant and existant["ids"]:
        ancien_texte = (existant["documents"] or [""])[0]
        ancien_meta = (existant["metadatas"] or [{}])[0]
        date_ajout = ancien_meta.get("date_ajout", today)

    embedding = get_embedding_model().encode(texte).tolist()

    metadatas = {
        "legi_id": article_id,
        "code": meta.get("code", ""),
        "num": meta.get("num", ""),
        "url": meta.get("url", ""),
        "etat": etat,
        "source_type": "legifrance",
        "source": "legifrance_fallback",
        "date_ajout": date_ajout,
        "date_verification": today,
    }

    store.upsert(
        ids=[doc_id],
        embeddings=[embedding],
        documents=[texte],
        metadatas=[metadatas],
    )

    if not ancien_texte:
        logger.info("Article %s ajoute dans ChromaDB", article_id)
        return "ajoute"
    if ancien_texte == texte:
        logger.info("Article %s verifie (inchange)", article_id)
        return "verifie"

    logger.info("Article %s mis a jour dans ChromaDB", article_id)
    return "mis_a_jour"


def lister_articles_synchronises() -> list[dict]:
    """Articles Legifrance presents dans ChromaDB : [{legi_id, texte, metadata}]."""
    store = get_vector_store()
    data = store.collection.get(
        where={"source_type": "legifrance"},
        include=["documents", "metadatas"],
    )
    articles = []
    for doc, meta in zip(data.get("documents") or [], data.get("metadatas") or []):
        meta = meta or {}
        if meta.get("legi_id"):
            articles.append({"legi_id": meta["legi_id"], "texte": doc or "", "metadata": meta})
    return articles


async def resynchroniser_articles(client, *, simulation: bool = False) -> list[dict]:
    """Relit chaque article synchronise sur Legifrance et met la base a jour.

    Sert apres un changement d'environnement PISTE (sandbox -> prod) ou pour
    re-verifier toute la base d'un coup, sans attendre FRAICHEUR_JOURS.

    Args:
        client: LegifranceClient (ou objet exposant `async get_article`).
        simulation: si True, compare sans rien ecrire dans ChromaDB.

    Returns:
        Une entree par article : {legi_id, code, num, statut, detail}, avec
        statut parmi "verifie", "mis_a_jour", "retire" (cf.
        synchroniser_article) ou "erreur" (article laisse intact).
    """
    rapport = []
    for article in lister_articles_synchronises():
        legi_id = article["legi_id"]
        meta = article["metadata"]
        entree = {"legi_id": legi_id, "code": meta.get("code", ""),
                  "num": meta.get("num", ""), "statut": "", "detail": ""}

        frais = await client.get_article(legi_id)
        etat = frais.get("etat", "")
        texte = frais.get("texte", "")

        if frais.get("erreur") or not etat or (etat == "VIGUEUR" and not texte):
            entree["statut"] = "erreur"
            entree["detail"] = frais.get("erreur") or "reponse vide"
        elif simulation:
            if etat != "VIGUEUR":
                entree["statut"] = "retire"
            elif texte == article["texte"]:
                entree["statut"] = "verifie"
            else:
                entree["statut"] = "mis_a_jour"
        else:
            entree["statut"] = synchroniser_article(
                legi_id, texte, etat,
                meta={
                    "code": meta.get("code", ""),
                    "num": frais.get("num") or meta.get("num", ""),
                    "url": frais.get("url") or meta.get("url", ""),
                },
            )
        if entree["statut"] == "retire":
            entree["detail"] = f"etat {etat}"
        rapport.append(entree)
    return rapport
