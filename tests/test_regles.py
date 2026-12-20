"""Tests des règles déterministes : tournent sans API (pytest -q)."""
import json
from datetime import date
from pathlib import Path

import pytest

import regles as r

BASE = Path(__file__).resolve().parents[1]
TABLE = json.loads((BASE / "data" / "code_postal_vers_ecole.json").read_text(encoding="utf-8"))["codes"]


# --- Rentrée et année scolaire ---------------------------------------------

def test_rentree_cible():
    assert r.rentree_cible(date(2026, 12, 19)) == "2027-09"
    assert r.rentree_cible(date(2027, 3, 1)) == "2027-09"
    assert r.rentree_cible(date(2027, 9, 15)) == "2028-09"


def test_annee_scolaire_janvier_appartient_a_l_annee_precedente():
    assert r.annee_scolaire("2027-09") == 2027
    assert r.annee_scolaire("2027-01") == 2026


# --- Niveaux ---------------------------------------------------------------

@pytest.mark.parametrize("naissance, niveau", [
    ("2024-04-12", "PS"),
    ("2023-11-05", "MS"),
    ("2022-01-01", "GS"),
    ("2022-12-31", "GS"),
    ("2021-11-10", "elementaire"),   # piège : 5 ans 10 mois mais né en Y-6
    ("2019-05-01", "elementaire"),
    ("2025-03-01", "TPS"),
    ("2025-09-01", "TPS"),           # 2 ans pile au 1er septembre
    ("2025-09-02", "trop_jeune"),    # 2 ans le lendemain
    ("2025-10-15", "trop_jeune"),
    ("2026-02-14", "trop_jeune"),
    (None, "inconnu"),
    ("", "inconnu"),
    ("pas une date", "inconnu"),
])
def test_niveau_rentree_2027(naissance, niveau):
    assert r.niveau_rentree(naissance, 2027) == niveau


def test_niveau_rentree_en_janvier():
    # Cas #6 : GS pour septembre 2027, mais MS pour une entrée en janvier 2027.
    assert r.niveau_rentree("2022-10-08", r.annee_scolaire("2027-09")) == "GS"
    assert r.niveau_rentree("2022-10-08", r.annee_scolaire("2027-01")) == "MS"


def test_eligibilite():
    assert all(r.est_eligible(n) for n in ["TPS", "PS", "MS", "GS"])
    assert not any(r.est_eligible(n) for n in ["trop_jeune", "elementaire", "inconnu"])


# --- Codes postaux ---------------------------------------------------------

def test_codes_postaux_du_message():
    assert r.codes_postaux_du_message("Nous allons au 92130 bientôt") == ["92130"]
    assert r.codes_postaux_du_message("déménagement à Paris 15e en août") == ["75015"]
    assert r.codes_postaux_du_message("Paris 1er") == ["75001"]
    assert r.codes_postaux_du_message("Paris 15ème") == ["75015"]
    assert r.codes_postaux_du_message("Lyon 69003") == []
    assert r.codes_postaux_du_message("") == []


def test_trouver_ecole_formulaire():
    res = r.trouver_ecole("75011", "", TABLE)
    assert res["ecole_suggeree"] == "paris_11"
    assert res["hors_zone"] is False
    assert res["source_code_postal"] == "formulaire"


def test_trouver_ecole_hors_zone():
    res = r.trouver_ecole("69003", "Avez-vous une école à Lyon ?", TABLE)
    assert res["ecole_suggeree"] is None
    assert res["hors_zone"] is True


def test_trouver_ecole_code_postal_futur_dans_le_message():
    res = r.trouver_ecole("69003", "Nous déménageons à Paris 15e en août 2027.", TABLE)
    assert res["ecole_suggeree"] == "paris_15"
    assert res["hors_zone"] is True          # l'adresse actuelle reste hors zone
    assert res["source_code_postal"] == "message"


def test_code_postal_formulaire_prioritaire_sur_le_message():
    res = r.trouver_ecole("75013", "Nous déménageons à Paris 15e", TABLE)
    assert res["ecole_suggeree"] == "paris_13"


def test_table_coherente_avec_ecoles():
    ecoles = {e["id"] for e in json.loads((BASE / "data" / "ecoles.json").read_text(encoding="utf-8"))}
    for cp, entree in TABLE.items():
        assert 1 <= len(entree["ecoles"]) <= 2, cp
        assert set(entree["ecoles"]) <= ecoles, cp


# --- Priorité --------------------------------------------------------------

AUCUN = {"demenagement_ou_besoin_proche": False, "fratrie_inscrite": False}
DEMENAGEMENT = {"demenagement_ou_besoin_proche": True, "fratrie_inscrite": False}
FRATRIE = {"demenagement_ou_besoin_proche": False, "fratrie_inscrite": True}


@pytest.mark.parametrize("type_demande, eligible, hors_zone, signaux, attendu", [
    ("spam_commercial", False, False, AUCUN, "basse"),
    ("parent_actuel", True, False, DEMENAGEMENT, "basse"),
    ("admission", False, False, DEMENAGEMENT, "basse"),     # non éligible
    ("admission", True, True, AUCUN, "basse"),              # hors zone
    ("admission", True, True, DEMENAGEMENT, "moyenne"),     # hors zone qui déménage
    ("admission", True, False, DEMENAGEMENT, "haute"),
    ("admission", True, False, FRATRIE, "haute"),
    ("admission", True, False, AUCUN, "moyenne"),
    ("autre", True, False, AUCUN, "moyenne"),
])
def test_calculer_priorite(type_demande, eligible, hors_zone, signaux, attendu):
    assert r.calculer_priorite(type_demande, eligible, hors_zone, signaux) == attendu


# --- Finalisation ----------------------------------------------------------

def _faits(lead):
    ecoles = {e["id"]: e for e in json.loads((BASE / "data" / "ecoles.json").read_text(encoding="utf-8"))}
    return r.faits_avant_appel(lead, date(2026, 12, 19), TABLE, ecoles)


def test_finaliser_niveau_modifie_par_rentree_mentionnee():
    lead = {"code_postal": "75013", "date_naissance_enfant": "2022-10-08", "message": ""}
    faits = _faits(lead)
    assert faits["niveau_rentree"] == "GS"
    llm = {"type_demande": "admission", "rentree_mentionnee": "2027-01",
           "signaux": DEMENAGEMENT, "besoin_humain": False}
    final = r.finaliser(lead, faits, llm)
    assert final["niveau_rentree"] == "MS"
    assert final["faits_modifies_apres_appel"] is True
    assert final["priorite_finale"] == "haute"


def test_finaliser_rentree_invalide_ignoree():
    lead = {"code_postal": "75015", "date_naissance_enfant": "2024-04-12", "message": ""}
    final = r.finaliser(lead, _faits(lead), {"type_demande": "admission", "rentree_mentionnee": "bientôt"})
    assert final["rentree_retenue"] == "2027-09"
    assert final["faits_modifies_apres_appel"] is False


def test_finaliser_force_besoin_humain():
    lead = {"code_postal": "75011", "date_naissance_enfant": "2022-03-11", "message": ""}
    parent = r.finaliser(lead, _faits(lead), {"type_demande": "parent_actuel", "besoin_humain": False})
    assert parent["besoin_humain"] is True
    spam = r.finaliser(lead, _faits(lead), {"type_demande": "spam_commercial", "besoin_humain": True,
                                            "raison_besoin_humain": "hors_sujet"})
    assert spam["besoin_humain"] is False and spam["raison_besoin_humain"] is None


# --- Contrôles email -------------------------------------------------------

BON_CORPS = ("Bonjour Camille,\n\nMerci pour votre message. Nous serions ravis de vous accueillir à l'école M Paris 15."
             " Ms. Smith\n\nL'équipe admissions de l'école M")


def _email(corps):
    return {"objet": "Votre demande", "corps": corps}


def test_controles_email_ok():
    res = r.controles_email(_email(BON_CORPS), "admission", "école M Paris 15")
    assert all(res.values()), res


@pytest.mark.parametrize("ajout, controle", [
    ("Les frais sont de 900 € par mois.", "sans_prix"),
    ("Comptez 12 000 euros par an.", "sans_prix"),
    ("Une place est réservée pour votre fille.", "sans_promesse_place"),
    ("Your spot is guaranteed.", "sans_promesse_place"),
    ("Elle entrerait en MS.", "sans_classe"),
    ("Votre fils serait en grande section.", "sans_classe"),
    ("Toute petite section possible.", "sans_classe"),
    ("Signé M Education.", "sans_m_education"),
    ("L'équipe vous rappellera très rapidement.", "sans_delai_canal_superlatif"),
    ("Nous vous contacterons par téléphone.", "sans_delai_canal_superlatif"),
    ("L'école est idéalement située.", "sans_delai_canal_superlatif"),
    ("We will call you by phone.", "sans_delai_canal_superlatif"),
    (" mot" * 180, "max_180_mots"),
])
def test_controles_email_detecte(ajout, controle):
    res = r.controles_email(_email(BON_CORPS + "\n\n" + ajout), "admission", "école M Paris 15")
    assert res[controle] is False
    assert all(ok for nom, ok in res.items() if nom != controle), res


def test_controles_email_ecole_et_marque():
    res = r.controles_email(_email("Bonjour,\n\nBienvenue à Clichy."), "admission", "école M Paris 15")
    assert res["ecole_citee"] is False and res["marque_ecole_m"] is False


def test_controles_email_un_seul_paragraphe():
    res = r.controles_email(_email(BON_CORPS.replace("\n\n", " ")), "admission", "école M Paris 15")
    assert res["au_moins_2_paragraphes"] is False


def test_nom_court_ecole():
    assert r.nom_court_ecole("école M Clichy-Levallois") == "Clichy-Levallois"
    assert r.nom_court_ecole("M Education Paris 15") == "Paris 15"


def test_controles_email_spam():
    assert r.controles_email(None, "spam_commercial", None) == {"email_null_si_spam": True}
    assert r.controles_email(_email("x"), "spam_commercial", None) == {"email_null_si_spam": False}


def test_controles_email_parent_actuel_sans_ecole_citee():
    res = r.controles_email(_email("Bonjour Lou,\n\nVotre demande est transmise.\n\nL'équipe de l'école M"),
                            "parent_actuel", "école M Paris 11")
    assert "ecole_citee" not in res and all(res.values()), res


@pytest.mark.parametrize("ajout, attendu", [
    ("Nos écoles sont à Paris et à Chantilly.", False),
    ("L'école M Chantilly ouvrira en septembre 2027.", True),
])
def test_controles_email_chantilly(ajout, attendu):
    res = r.controles_email(_email(BON_CORPS + "\n\n" + ajout), "admission", "école M Paris 15")
    assert res["chantilly_avec_2027"] is attendu


def test_pas_de_controle_chantilly_sans_mention():
    assert "chantilly_avec_2027" not in r.controles_email(_email(BON_CORPS), "admission", "école M Paris 15")


# --- Action suivante -------------------------------------------------------

@pytest.mark.parametrize("type_demande, niveau, hors_zone, signaux, priorite, attendu", [
    ("spam_commercial", "inconnu", False, AUCUN, "basse", "aucune"),
    ("parent_actuel", "GS", False, AUCUN, "basse", "transmettre_direction"),
    ("parent_actuel", "trop_jeune", True, AUCUN, "basse", "transmettre_direction"),  # l'ordre compte
    ("admission", "trop_jeune", False, DEMENAGEMENT, "basse", "relance_plus_tard"),
    ("admission", "elementaire", False, AUCUN, "basse", "envoyer_infos_club_m"),
    ("admission", "elementaire", True, AUCUN, "basse", "envoyer_infos_club_m"),        # avant hors zone
    ("admission", "PS", True, AUCUN, "basse", "aucune"),                               # hors zone
    ("admission", "MS", True, DEMENAGEMENT, "moyenne", "envoyer_dates_reunion"),       # hors zone qui déménage
    ("admission", "MS", False, FRATRIE, "haute", "appel_sous_24h"),
    ("admission", "PS", False, AUCUN, "moyenne", "envoyer_dates_reunion"),
])
def test_calculer_action(type_demande, niveau, hors_zone, signaux, priorite, attendu):
    assert r.calculer_action(type_demande, niveau, hors_zone, signaux, priorite) == attendu


@pytest.mark.parametrize("naissance, attendu", [
    ("2026-02-14", "2028-09-01"),   # TPS en 2028 (2 ans le 14/02/2028)
    ("2025-10-15", "2028-09-01"),   # trop jeune en 2027, PS en 2028
    ("2026-10-01", "2029-09-01"),   # TPS 2028 impossible (2 ans le 01/10/2028), PS en 2029
    ("2026-08-31", "2028-09-01"),   # 2 ans le 31/08/2028 -> TPS
    (None, None),
])
def test_date_relance_suggeree(naissance, attendu):
    assert r.date_relance_suggeree(naissance, 2027) == attendu


def test_finaliser_trop_jeune_avec_relance():
    lead = {"code_postal": "75015", "date_naissance_enfant": "2025-10-15", "message": ""}
    final = r.finaliser(lead, _faits(lead), {"type_demande": "admission", "signaux": AUCUN})
    assert final["action_suivante"] == "relance_plus_tard"
    assert final["date_relance_suggeree"] == "2028-09-01"
