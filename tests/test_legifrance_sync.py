"""Tests de la synchronisation Legifrance -> ChromaDB (juria/ingestion/legifrance_sync.py).

On combine une vraie base ChromaDB temporaire (chroma_tmp) et le faux modele
d'embeddings (faux_modele) : on verifie ainsi l'etat reel de la base apres
chaque synchronisation.
"""

from datetime import date

import pytest

from juria.ingestion import legifrance_sync
from juria.ingestion.legifrance_sync import synchroniser_article
from juria.rag.vector_store import get_vector_store

pytestmark = pytest.mark.chroma

ARTICLE_ID = "LEGIARTI000032041571"
DOC_ID = f"legi_{ARTICLE_ID}"
META = {"code": "Code civil", "num": "1240",
        "url": "https://www.legifrance.gouv.fr/codes/article_lc/" + ARTICLE_ID}


@pytest.fixture
def base(chroma_tmp, faux_modele):
    return get_vector_store()


def _lire(base):
    return base.collection.get(ids=[DOC_ID], include=["documents", "metadatas"])


class TestArticleEnVigueur:

    def test_absent_de_la_base_ajoute(self, base, faux_modele):
        statut = synchroniser_article(ARTICLE_ID, "Tout fait quelconque...", "VIGUEUR", META)

        assert statut == "ajoute"
        stocke = _lire(base)
        assert stocke["documents"] == ["Tout fait quelconque..."]
        assert faux_modele.appels == ["Tout fait quelconque..."]

    def test_metadonnees_stockees(self, base):
        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META)

        aujourd_hui = date.today().isoformat()
        assert _lire(base)["metadatas"][0] == {
            "legi_id": ARTICLE_ID,
            "code": "Code civil",
            "num": "1240",
            "url": META["url"],
            "etat": "VIGUEUR",
            "source_type": "legifrance",
            "source": "legifrance_fallback",
            "date_ajout": aujourd_hui,
            "date_verification": aujourd_hui,
        }

    def test_meta_incomplete_remplacee_par_des_chaines_vides(self, base):
        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", {})

        meta = _lire(base)["metadatas"][0]
        assert meta["code"] == meta["num"] == meta["url"] == ""

    def test_texte_identique_verifie(self, base):
        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META)

        assert synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META) == "verifie"
        assert base.compter() == 1

    def test_texte_modifie_mis_a_jour(self, base):
        synchroniser_article(ARTICLE_ID, "ancienne version", "VIGUEUR", META)

        statut = synchroniser_article(ARTICLE_ID, "nouvelle version", "VIGUEUR", META)

        assert statut == "mis_a_jour"
        assert _lire(base)["documents"] == ["nouvelle version"]

    def test_re_verification_conserve_date_ajout_et_rafraichit_date_verification(self, base):
        # Article ajoute il y a longtemps, donc marque [A_REVERIFIER]
        base.upsert(ids=[DOC_ID], embeddings=[[0.1] * 8], documents=["texte"],
                    metadatas=[{"date_ajout": "2024-01-01", "date_verification": "2024-01-01"}])

        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META)

        meta = _lire(base)["metadatas"][0]
        assert meta["date_ajout"] == "2024-01-01"
        assert meta["date_verification"] == date.today().isoformat()


class TestArticleNonEnVigueur:

    @pytest.mark.parametrize("etat", ["ABROGE", "MODIFIE", "PERIME", ""])
    def test_present_dans_la_base_retire(self, base, etat):
        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META)

        assert synchroniser_article(ARTICLE_ID, "texte", etat, META) == "retire"
        assert base.compter() == 0

    def test_absent_de_la_base_ignore(self, base, faux_modele):
        assert synchroniser_article(ARTICLE_ID, "texte", "ABROGE", META) == "ignore"
        assert base.compter() == 0
        assert faux_modele.appels == []  # aucun encodage inutile

    def test_ne_touche_pas_aux_autres_articles(self, base):
        synchroniser_article("AUTRE", "autre", "VIGUEUR", META)
        synchroniser_article(ARTICLE_ID, "texte", "VIGUEUR", META)

        synchroniser_article(ARTICLE_ID, "texte", "ABROGE", META)

        assert base.collection.get()["ids"] == ["legi_AUTRE"]


def test_utilise_la_collection_principale(monkeypatch, faux_modele):
    """Variante sans ChromaDB : on verifie seulement ce qui est envoye au store."""

    class StoreEspion:
        def __init__(self):
            self.collection = self
            self.upserts = []

        def get(self, ids, include=None):
            return {"ids": [], "documents": [], "metadatas": []}

        def upsert(self, **kwargs):
            self.upserts.append(kwargs)

    espion = StoreEspion()
    monkeypatch.setattr(legifrance_sync, "get_vector_store", lambda: espion)

    synchroniser_article("L1", "texte", "VIGUEUR", META)

    (appel,) = espion.upserts
    assert appel["ids"] == ["legi_L1"]
    assert appel["embeddings"] == [faux_modele.encode("texte").tolist()]


# ---------------------------------------------------------------------------
# Resynchronisation de toute la base (changement d'environnement PISTE)
# ---------------------------------------------------------------------------

class FauxClient:
    """get_article renvoie la reponse configuree par ID et note les appels."""

    def __init__(self, articles):
        self.articles = articles
        self.appels = []

    async def get_article(self, article_id):
        self.appels.append(article_id)
        return self.articles[article_id]


def _peupler(*articles):
    """articles : (legi_id, texte, num)."""
    for legi_id, texte, num in articles:
        synchroniser_article(legi_id, texte, "VIGUEUR",
                             {"code": "Code civil", "num": num, "url": f"u/{legi_id}"})


def _frais(texte, etat="VIGUEUR", num="", **autres):
    return {"texte": texte, "etat": etat, "num": num, "url": "", **autres}


class TestResynchroniserArticles:

    async def test_rapport_et_base_mise_a_jour(self, base):
        _peupler(("A", "inchange", "1"), ("B", "ancien", "2"), ("C", "abroge", "3"),
                 ("D", "en panne", "4"))
        base.collection.add(ids=["pdf_1"], embeddings=[[0.1] * 8], documents=["cours"],
                            metadatas=[{"source": "cours.pdf"}])
        client = FauxClient({
            "A": _frais("inchange"),
            "B": _frais("nouveau", num="2"),
            "C": _frais("", etat="ABROGE"),
            "D": _frais("", etat="", erreur="429 Too Many Requests"),
        })

        rapport = await legifrance_sync.resynchroniser_articles(client)

        statuts = {e["legi_id"]: e["statut"] for e in rapport}
        assert statuts == {"A": "verifie", "B": "mis_a_jour", "C": "retire", "D": "erreur"}
        assert sorted(client.appels) == ["A", "B", "C", "D"]  # le PDF n'est pas concerne
        restant = base.collection.get(include=["documents"])
        assert dict(zip(restant["ids"], restant["documents"])) == {
            "legi_A": "inchange", "legi_B": "nouveau", "legi_D": "en panne", "pdf_1": "cours",
        }
        erreur = next(e for e in rapport if e["legi_id"] == "D")
        assert erreur["detail"] == "429 Too Many Requests"
        assert next(e for e in rapport if e["legi_id"] == "C")["detail"] == "etat ABROGE"

    async def test_conserve_code_et_url_si_l_api_ne_les_donne_pas(self, base):
        _peupler(("A", "ancien", "1240"))

        await legifrance_sync.resynchroniser_articles(FauxClient({"A": _frais("nouveau")}))

        meta = base.collection.get(ids=["legi_A"])["metadatas"][0]
        assert (meta["code"], meta["num"], meta["url"]) == ("Code civil", "1240", "u/A")

    async def test_simulation_n_ecrit_rien(self, base):
        _peupler(("A", "inchange", "1"), ("B", "ancien", "2"), ("C", "abroge", "3"))
        avant = base.collection.get(include=["documents", "metadatas"])
        client = FauxClient({
            "A": _frais("inchange"), "B": _frais("nouveau"), "C": _frais("", etat="ABROGE"),
        })

        rapport = await legifrance_sync.resynchroniser_articles(client, simulation=True)

        assert {e["legi_id"]: e["statut"] for e in rapport} == {
            "A": "verifie", "B": "mis_a_jour", "C": "retire"}
        assert base.collection.get(include=["documents", "metadatas"]) == avant

    async def test_texte_vide_en_vigueur_traite_comme_erreur(self, base):
        _peupler(("A", "texte", "1"))

        rapport = await legifrance_sync.resynchroniser_articles(FauxClient({"A": _frais("")}))

        assert rapport[0]["statut"] == "erreur"
        assert base.collection.get(ids=["legi_A"])["documents"] == ["texte"]

    async def test_base_sans_article_legifrance(self, base):
        assert await legifrance_sync.resynchroniser_articles(FauxClient({})) == []
