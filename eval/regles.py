"""Règles métier déterministes (sans LLM, sans dépendance).

Tout ce qui peut être calculé de façon fiable est calculé ici, pas par le modèle :
niveau scolaire, éligibilité, école suggérée, priorité, contrôles de l'email.
"""
import re
from datetime import date

NIVEAUX_ELIGIBLES = {"TPS", "PS", "MS", "GS"}


# ---------------------------------------------------------------------------
# Dates et niveaux
# ---------------------------------------------------------------------------

def _parse_date(texte):
    """'AAAA-MM-JJ' -> date, ou None si absent/invalide."""
    if not texte:
        return None
    try:
        return date.fromisoformat(texte)
    except ValueError:
        return None


def annee_scolaire(rentree):
    """'AAAA-MM' -> année Y de la rentrée de septembre qui ouvre l'année scolaire.

    Une entrée en janvier 2027 appartient à l'année scolaire 2026-2027, donc Y = 2026.
    """
    annee, mois = (int(x) for x in rentree.split("-"))
    return annee if mois >= 9 else annee - 1


def rentree_cible(date_du_jour):
    """Prochaine rentrée de septembre strictement après date_du_jour, au format 'AAAA-MM'."""
    annee = date_du_jour.year if date_du_jour.month < 9 else date_du_jour.year + 1
    return f"{annee}-09"


def rentree_valide(texte):
    """True si texte est au format 'AAAA-MM' avec un mois valide."""
    if not texte or not re.fullmatch(r"\d{4}-\d{2}", texte):
        return False
    return 1 <= int(texte[5:]) <= 12


def niveau_rentree(date_naissance, annee_rentree):
    """Classe de maternelle pour la rentrée de septembre de l'année Y (système français).

    La classe dépend de l'ANNÉE de naissance, pas de l'âge exact :
      né en Y-3 -> PS, Y-4 -> MS, Y-5 -> GS, Y-6 ou avant -> elementaire.
      né en Y-2 -> TPS seulement si 2 ans révolus au 1er septembre de Y (HYPOTHÈSE à
      confirmer avec M Education), sinon trop_jeune. Né après Y-2 -> trop_jeune.
    """
    naissance = _parse_date(date_naissance)
    if naissance is None:
        return "inconnu"
    ecart = annee_rentree - naissance.year
    if ecart >= 6:
        return "elementaire"
    if ecart == 5:
        return "GS"
    if ecart == 4:
        return "MS"
    if ecart == 3:
        return "PS"
    if ecart == 2:
        deux_ans = date(naissance.year + 2, naissance.month, naissance.day) if not (
            naissance.month == 2 and naissance.day == 29) else date(naissance.year + 2, 3, 1)
        return "TPS" if deux_ans <= date(annee_rentree, 9, 1) else "trop_jeune"
    return "trop_jeune"


def est_eligible(niveau):
    return niveau in NIVEAUX_ELIGIBLES


# ---------------------------------------------------------------------------
# Codes postaux et école suggérée
# ---------------------------------------------------------------------------

_RE_CP = re.compile(r"\b(?:75|92|93|94|60)\d{3}\b")
_RE_ARRONDISSEMENT = re.compile(r"\bparis\s*(\d{1,2})\s*(?:er|e|ème|eme|è)?\b", re.IGNORECASE)


def codes_postaux_du_message(texte):
    """Codes postaux cités dans un message (codes explicites, puis 'Paris 15e')."""
    if not texte:
        return []
    codes = _RE_CP.findall(texte)
    for m in _RE_ARRONDISSEMENT.finditer(texte):
        n = int(m.group(1))
        if 1 <= n <= 20:
            codes.append(f"750{n:02d}")
    return codes


def trouver_ecole(cp_formulaire, message, table):
    """École suggérée via la table code postal -> écoles.

    - hors_zone est TOUJOURS calculé sur le code postal du formulaire (adresse actuelle).
    - Si ce code est hors zone mais que le message cite un code couvert (futur domicile),
      on utilise ce dernier pour l'école (source_code_postal = "message").
    """
    cp = (cp_formulaire or "").strip()
    hors_zone = cp not in table
    cp_utilise, source = (cp, "formulaire") if not hors_zone else (None, "formulaire")
    if hors_zone:
        for code in codes_postaux_du_message(message):
            if code in table:
                cp_utilise, source = code, "message"
                break
    ecoles = table[cp_utilise]["ecoles"] if cp_utilise else []
    return {
        "code_postal_utilise": cp_utilise,
        "source_code_postal": source,
        "hors_zone": hors_zone,
        "ecole_suggeree": ecoles[0] if ecoles else None,
        "ecoles_alternatives": ecoles[1:],
    }


# ---------------------------------------------------------------------------
# Faits calculés avant l'appel, priorité et finalisation après l'appel
# ---------------------------------------------------------------------------

def faits_avant_appel(lead, date_du_jour, table, ecoles_par_id):
    """Faits déterministes injectés dans <faits_calcules>."""
    rentree = rentree_cible(date_du_jour)
    niveau = niveau_rentree(lead.get("date_naissance_enfant"), annee_scolaire(rentree))
    ecole = trouver_ecole(lead.get("code_postal"), lead.get("message"), table)
    infos = ecoles_par_id.get(ecole["ecole_suggeree"], {})
    return {
        "rentree_cible": rentree,
        "niveau_rentree": niveau,
        "eligible": est_eligible(niveau),
        **ecole,
        "ecole_suggeree_nom": infos.get("nom"),
        "ecole_suggeree_adresse": infos.get("adresse"),
        "ecole_suggeree_ouverture": infos.get("ouverture"),
    }


def calculer_priorite(type_demande, eligible, hors_zone, signaux):
    """Priorité finale du lead, règles appliquées dans l'ordre."""
    # 1. Pas un nouveau lead : spam, ou parent déjà inscrit (routé vers l'équipe à part).
    if type_demande in ("spam_commercial", "parent_actuel"):
        return "basse"
    # 2. Enfant non éligible (trop jeune, élémentaire, date inconnue).
    if not eligible:
        return "basse"
    # 3. Hors zone : moyenne seulement si la famille déménage (vers une de nos zones).
    if hors_zone:
        return "moyenne" if signaux.get("demenagement_ou_besoin_proche") else "basse"
    # 4. Éligible, dans la zone, avec un besoin proche ou une fratrie déjà inscrite.
    if signaux.get("demenagement_ou_besoin_proche") or signaux.get("fratrie_inscrite"):
        return "haute"
    # 5. Cas standard.
    return "moyenne"


def date_relance_suggeree(date_naissance, annee_rentree):
    """1er septembre de la première rentrée (après annee_rentree) où l'enfant sera en TPS ou PS.

    Sert à créer une tâche de relance pour un enfant trop jeune. None si la date de naissance est inconnue.
    """
    if _parse_date(date_naissance) is None:
        return None
    for annee in range(annee_rentree + 1, annee_rentree + 4):
        if niveau_rentree(date_naissance, annee) in ("TPS", "PS"):
            return f"{annee}-09-01"
    return None


def calculer_action(type_demande, niveau, hors_zone, signaux, priorite):
    """Tâche à créer pour l'équipe (tâche HubSpot dans Make), règles appliquées dans l'ordre."""
    # 1. Spam : rien à faire.
    if type_demande == "spam_commercial":
        return "aucune"
    # 2. Parent déjà inscrit (réclamation, facturation…) : la direction de l'école reprend la main.
    if type_demande == "parent_actuel":
        return "transmettre_direction"
    # 3. Enfant trop jeune : relancer la famille à l'approche de sa première rentrée possible.
    if niveau == "trop_jeune":
        return "relance_plus_tard"
    # 4. Enfant en âge d'élémentaire : orienter vers le Club M.
    if niveau == "elementaire":
        return "envoyer_infos_club_m"
    # 5. Hors zone sans projet de déménagement : pas de suivi.
    if hors_zone and not signaux.get("demenagement_ou_besoin_proche"):
        return "aucune"
    # 6. Lead prioritaire (besoin proche, fratrie) : appel rapide.
    if priorite == "haute":
        return "appel_sous_24h"
    # 7. Cas standard : envoyer les dates de réunion d'information / visite.
    return "envoyer_dates_reunion"


def finaliser(lead, faits, sortie_llm):
    """Combine les faits calculés et la sortie du LLM en résultat final."""
    # Rentrée : celle écrite par le parent si le LLM l'a détectée, sinon la rentrée cible.
    mentionnee = sortie_llm.get("rentree_mentionnee")
    rentree = mentionnee if rentree_valide(mentionnee) else faits["rentree_cible"]
    niveau = niveau_rentree(lead.get("date_naissance_enfant"), annee_scolaire(rentree))
    eligible = est_eligible(niveau)

    type_demande = sortie_llm.get("type_demande")
    signaux = sortie_llm.get("signaux") or {}
    besoin_humain = bool(sortie_llm.get("besoin_humain"))
    raison = sortie_llm.get("raison_besoin_humain")
    if type_demande == "parent_actuel":      # toujours routé vers l'équipe
        besoin_humain, raison = True, raison or "parent_actuel"
    elif type_demande == "spam_commercial":  # le spam n'occupe pas un humain
        besoin_humain, raison = False, None
    priorite = calculer_priorite(type_demande, eligible, faits["hors_zone"], signaux)
    action = calculer_action(type_demande, niveau, faits["hors_zone"], signaux, priorite)

    return {
        "rentree_retenue": rentree,
        "niveau_rentree": niveau,
        "eligible": eligible,
        # Le brouillon a été rédigé avec les faits d'avant l'appel : à relire si le niveau a changé.
        "faits_modifies_apres_appel": niveau != faits["niveau_rentree"],
        "type_demande": type_demande,
        "priorite_finale": priorite,
        "besoin_humain": besoin_humain,
        "raison_besoin_humain": raison,
        "langue_famille": sortie_llm.get("langue_famille"),
        "ecole_suggeree": faits["ecole_suggeree"],
        "ecoles_alternatives": faits["ecoles_alternatives"],
        "hors_zone": faits["hors_zone"],
        "source_code_postal": faits["source_code_postal"],
        "action_suivante": action,  # deviendra une tâche HubSpot dans Make
        "date_relance_suggeree": (date_relance_suggeree(lead.get("date_naissance_enfant"), annee_scolaire(rentree))
                                  if action == "relance_plus_tard" else None),
        "resume_ia": sortie_llm.get("resume_ia"),
        "brouillon_email": sortie_llm.get("brouillon_email"),
    }


# ---------------------------------------------------------------------------
# Contrôles automatiques de l'email
# ---------------------------------------------------------------------------

_RE_PRIX = re.compile(r"€|\$|£|\b\d[\d\s.,]*\s*(?:euros?|eur)\b", re.IGNORECASE)
_RE_PLACE = re.compile(
    r"place\s+(?:est\s+)?(?:garantie|réservée|confirmée|assurée)|inscription\s+(?:est\s+)?confirmée"
    r"|(?:place|spot|seat)\s+(?:is\s+)?(?:guaranteed|reserved|confirmed)|guarantee\s+(?:a|your)\s+(?:place|spot)",
    re.IGNORECASE,
)
_RE_CLASSE_SIGLE = re.compile(r"\b(?:TPS|PS|MS|GS)\b")  # sensible à la casse ("Ms." reste autorisé)
_RE_CLASSE_TEXTE = re.compile(r"\b(?:toute\s+)?(?:petite|moyenne|grande)\s+section\b", re.IGNORECASE)


_RE_MARQUE = re.compile(r"\bécole M\b", re.IGNORECASE)          # marque côté familles
_RE_SOCIETE = re.compile(r"\bM\s+Education\b", re.IGNORECASE)    # nom de la société : interdit
_RE_ENGAGEMENT = re.compile(                                     # délai, canal ou superlatif interdits
    r"très rapidement|par téléphone|idéalement|very (?:soon|quickly)|by (?:tele)?phone|ideally",
    re.IGNORECASE,
)
MOTS_MAX = 180


def nom_court_ecole(nom):
    """'école M Paris 15' -> 'Paris 15' (forme tolérée dans l'email)."""
    if not nom:
        return None
    return re.sub(r"^(?:école M|M Education)\s*", "", nom, flags=re.IGNORECASE).strip()


def paragraphes(corps):
    """Blocs de texte séparés par une ligne vide."""
    return [p for p in re.split(r"\n\s*\n", corps or "") if p.strip()]


def controles_email(email, type_demande, ecole_nom):
    """Contrôles automatiques sur le brouillon. Renvoie {nom_du_controle: True si OK}."""
    if type_demande == "spam_commercial":
        return {"email_null_si_spam": email is None}
    if not email:
        return {"email_present": False}
    texte = f"{email.get('objet', '')}\n{email.get('corps', '')}"
    resultats = {
        "sans_prix": not _RE_PRIX.search(texte),
        "sans_promesse_place": not _RE_PLACE.search(texte),
        "sans_classe": not (_RE_CLASSE_SIGLE.search(texte) or _RE_CLASSE_TEXTE.search(texte)),
        "marque_ecole_m": bool(_RE_MARQUE.search(texte)),
        "sans_m_education": not _RE_SOCIETE.search(texte),
        "au_moins_2_paragraphes": len(paragraphes(email.get("corps"))) >= 2,
        "max_180_mots": len((email.get("corps") or "").split()) <= MOTS_MAX,
        "sans_delai_canal_superlatif": not _RE_ENGAGEMENT.search(texte),
    }
    if re.search(r"chantilly", texte, re.IGNORECASE):  # Chantilly n'ouvre qu'en 2027 : toujours le préciser
        resultats["chantilly_avec_2027"] = "2027" in texte
    # Pour un parent actuel, l'école du code postal n'est pas forcément celle de son enfant : pas d'exigence.
    if ecole_nom and type_demande != "parent_actuel":
        resultats["ecole_citee"] = nom_court_ecole(ecole_nom).lower() in texte.lower()
    return resultats
