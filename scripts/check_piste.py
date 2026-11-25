"""Verifie la connexion a l'API Legifrance (PISTE) configuree dans .env.

Enchaine token OAuth -> recherche -> lecture d'un article et affiche
l'environnement vise. Ne modifie pas la base.

Usage:
    python scripts/check_piste.py
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dotenv import load_dotenv

from juria.ingestion.legifrance_client import LegifranceClient, LegifranceIndisponible

MOTS_CLES = "responsabilite fait des choses"
NOM_CODE = "Code civil"
NUM_ATTENDU = "1242"


async def verifier() -> int:
    client = LegifranceClient()
    print(f"Environnement PISTE : {client.environnement}")
    print(f"  OAuth : {client._oauth_url}")
    print(f"  API   : {client._api_base}")

    if not client._client_id or not client._client_secret:
        print("ECHEC : LEGIFRANCE_CLIENT_ID / LEGIFRANCE_CLIENT_SECRET absents du .env.")
        return 1

    try:
        # 1. Token (appel direct : search/get_article masquent l'erreur)
        try:
            await client._ensure_token()
        except Exception as exc:
            print(f"ECHEC token OAuth : {exc}")
            return 1
        print("OK    token OAuth")

        # 2. Recherche
        try:
            resultats = await client.search(MOTS_CLES, nom_code=NOM_CODE)
        except LegifranceIndisponible as exc:
            print(f"ECHEC recherche : {exc}")
            return 1
        if not resultats:
            print(f"ECHEC recherche : aucun article pour « {MOTS_CLES} » ({NOM_CODE})")
            return 1
        print(f"OK    recherche « {MOTS_CLES} » : {len(resultats)} article(s)")

        # 3. Lecture d'article
        cible = next((r for r in resultats if r.get("num") == NUM_ATTENDU), resultats[0])
        article = await client.get_article(cible["id"])
        if article.get("erreur") or not article.get("texte"):
            print(f"ECHEC lecture {cible['id']} : {article.get('erreur') or 'texte vide'}")
            return 1
        print(f"OK    article {article['num']} ({article['etat']}) : "
              f"{article['texte'][:80]}...")
        print(f"      {article['url']}")
    finally:
        if client._http is not None:
            await client._http.aclose()

    print("\nConnexion Legifrance operationnelle.")
    return 0


def main():
    load_dotenv()
    sys.exit(asyncio.run(verifier()))


if __name__ == "__main__":
    main()
