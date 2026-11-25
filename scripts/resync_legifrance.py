"""Re-verifie sur Legifrance tous les articles synchronises dans ChromaDB.

A lancer apres un changement d'environnement PISTE (ex. sandbox -> prod) :
chaque article est relu via l'API configuree dans .env, puis ajoute a jour,
mis a jour ou retire de la base. Les articles en erreur restent intacts.

Usage:
    python scripts/resync_legifrance.py --simulation   # compare sans ecrire
    python scripts/resync_legifrance.py                # applique
"""

import argparse
import asyncio
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dotenv import load_dotenv

from juria.ingestion.legifrance_client import LegifranceClient
from juria.ingestion.legifrance_sync import resynchroniser_articles


async def _lancer(simulation: bool) -> int:
    client = LegifranceClient()
    if not client._client_id or not client._client_secret:
        print("Erreur : LEGIFRANCE_CLIENT_ID / LEGIFRANCE_CLIENT_SECRET absents du .env.")
        return 1

    mode = "SIMULATION (rien n'est ecrit)" if simulation else "APPLICATION"
    print(f"Environnement PISTE : {client.environnement} — {mode}\n")

    try:
        rapport = await resynchroniser_articles(client, simulation=simulation)
    finally:
        if client._http is not None:
            await client._http.aclose()
    if not rapport:
        print("Aucun article Legifrance dans la base.")
        return 0

    for e in rapport:
        libelle = f"{e['code']} art. {e['num']}".strip() if e["num"] else e["code"]
        detail = f" ({e['detail']})" if e["detail"] else ""
        print(f"  {e['statut']:<11} {e['legi_id']}  {libelle}{detail}")

    compte = Counter(e["statut"] for e in rapport)
    print("\nBilan : " + ", ".join(f"{n} {s}" for s, n in sorted(compte.items())))
    return 1 if compte["erreur"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--simulation", action="store_true",
                        help="compare avec Legifrance sans modifier ChromaDB")
    args = parser.parse_args()

    load_dotenv()
    sys.exit(asyncio.run(_lancer(args.simulation)))


if __name__ == "__main__":
    main()
