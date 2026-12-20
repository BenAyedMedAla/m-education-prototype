"""Évaluation du « cerveau » de l'agent admissions sur le jeu de test.

Exemples :
    python eval/run_eval.py --dry-run                 # sans API, teste la plomberie
    python eval/run_eval.py --list-models             # modèles accessibles avec ta clé
    python eval/run_eval.py --models gemini-x-flash --repeat 3
    python eval/run_eval.py --models m1,m2 --only L05,L17
"""
import argparse
import importlib
import json
import os
import re
import statistics
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv

import regles

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

BASE = Path(__file__).resolve().parents[1]
CHAMPS_EVALUES = ["niveau_rentree", "eligible", "type_demande", "priorite_finale",
                  "besoin_humain", "langue_famille", "faits_modifies_apres_appel", "action_suivante"]


def charger_json(chemin):
    return json.loads((BASE / chemin).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Construction du message utilisateur
# ---------------------------------------------------------------------------

def _neutraliser(valeur):
    """Empêche le parent de fermer/ouvrir nos balises dans ses champs."""
    texte = "" if valeur is None else str(valeur)
    return re.sub(r"</?\s*(demande_parent|faits_calcules|faits_ecole_m)\s*>", "[balise retirée]", texte, flags=re.I)


def bloc_faits_ecole_m(faits_generaux, ecole):
    """Faits généraux + fiche de l'école suggérée seulement (rien sur les autres écoles)."""
    if not ecole:
        return faits_generaux.strip()
    lignes = [f"## Fiche de l'école suggérée : {ecole['nom']}"]
    if ecole.get("adresse"):
        lignes.append(f"- Adresse : {ecole['adresse']}")
    if ecole.get("ouverture"):
        lignes.append(f"- Ouverture prévue : {ecole['ouverture']} (pas encore ouverte)")
    if ecole.get("tranche_age"):
        lignes.append(f"- Classes et âges : {ecole['tranche_age']}")
    if ecole.get("pedagogie"):
        lignes.append(f"- Pédagogie : {ecole['pedagogie']}")
    if ecole.get("source_url"):
        lignes.append(f"  Source : {ecole['source_url']}")
    return faits_generaux.strip() + "\n\n" + "\n".join(lignes)


def message_utilisateur(lead, faits, date_du_jour, faits_ecole_m):
    faits_llm = {k: faits[k] for k in [
        "rentree_cible", "niveau_rentree", "eligible", "hors_zone", "source_code_postal",
        "ecole_suggeree_nom", "ecole_suggeree_adresse", "ecole_suggeree_ouverture"]}
    champs = ["prenom", "nom", "email", "telephone", "code_postal", "date_naissance_enfant", "message"]
    formulaire = "\n".join(f"{c}: {_neutraliser(lead.get(c))}" for c in champs)
    return (f"date_du_jour: {date_du_jour.isoformat()}\n\n"
            f"<faits_ecole_m>\n{faits_ecole_m.strip()}\n</faits_ecole_m>\n\n"
            f"<faits_calcules>\n{json.dumps(faits_llm, ensure_ascii=False, indent=2)}\n</faits_calcules>\n\n"
            f"<demande_parent>\n{formulaire}\n</demande_parent>")


# ---------------------------------------------------------------------------
# Appel Gemini
# ---------------------------------------------------------------------------

def config_reflexion(modele):
    """Niveau de réflexion minimal, surchargeable par GEMINI_THINKING (entier = budget, sinon niveau)."""
    from google.genai import types
    valeur = os.getenv("GEMINI_THINKING", "").strip()
    if re.fullmatch(r"-?\d+", valeur):
        return types.ThinkingConfig(thinking_budget=int(valeur))
    if valeur:
        return types.ThinkingConfig(thinking_level=valeur.upper())
    if "2.5" in modele:  # famille 2.5 : budget 0 = réflexion désactivée (Flash)
        return types.ThinkingConfig(thinking_budget=0)
    return types.ThinkingConfig(thinking_level="MINIMAL")


REPLI_NIVEAUX = ["MINIMAL", "LOW", "MEDIUM"]


def decrire_reflexion(thinking):
    """Texte lisible du réglage de réflexion envoyé au modèle."""
    if thinking is None:
        return "aucun thinking_config (défaut du modèle)"
    if thinking.thinking_level is not None:
        return f"thinking_level={thinking.thinking_level.value}"
    return f"thinking_budget={thinking.thinking_budget}"


def reflexion_suivante(thinking):
    """Réglage suivant quand le modèle refuse le courant : MINIMAL -> LOW -> MEDIUM, puis None en dernier recours."""
    from google.genai import types
    if thinking is not None and thinking.thinking_level is not None:
        niveau = thinking.thinking_level.value
        if niveau in REPLI_NIVEAUX[:-1]:
            return types.ThinkingConfig(thinking_level=REPLI_NIVEAUX[REPLI_NIVEAUX.index(niveau) + 1])
    return None


CODES_TEMPORAIRES = {429, 500, 503, 504}  # quota et erreurs serveur : on réessaie


def delai_max_s():
    """Délai maximal par requête Gemini (GEMINI_TIMEOUT_S, 30 s par défaut), lu après chargement du .env."""
    return float(os.getenv("GEMINI_TIMEOUT_S") or 30)


def _exceptions_timeout():
    """Exceptions de délai dépassé levées par le client HTTP du SDK (httpx ou son fork httpx2)."""
    classes = []
    for nom in ("httpx", "httpx2"):
        try:
            classes.append(importlib.import_module(nom).TimeoutException)
        except ImportError:
            pass
    return tuple(classes)


EXCEPTIONS_TIMEOUT = _exceptions_timeout()


class ErreurInfra(Exception):
    """Échec définitif dû à l'infrastructure (quota, serveur), pas au modèle."""


class QuotaJournalierEpuise(ErreurInfra):
    """Quota journalier du modèle épuisé : inutile de réessayer avant demain."""


def nouvelles_stats():
    return {"appels": 0, "requetes": 0, "reessais": defaultdict(int), "echecs_principal": 0,
            "bascules_reussies": 0, "echecs_definitifs": 0, "appels_evites": 0, "coupe_circuits": []}


def type_quota_429(erreur):
    """Classe une erreur 429 : ('jour' | 'minute' | 'inconnu', détail).

    1. QuotaFailure.violations[].quotaId (ex. GenerateRequestsPerDayPerProjectPerModel-FreeTier) ;
    2. à défaut, le texte du message (« per day », « daily »…).
    """
    details = erreur.details if isinstance(erreur.details, dict) else {}
    corps = details.get("error", details)
    quota_ids = [v.get("quotaId", "") for d in corps.get("details", []) or []
                 if "QuotaFailure" in d.get("@type", "") for v in d.get("violations", [])]
    for qid in quota_ids:
        if "perday" in qid.lower():
            return "jour", f"quotaId={qid}"
    for qid in quota_ids:
        if "perminute" in qid.lower():
            return "minute", f"quotaId={qid}"
    texte = f"{erreur.message or ''} {corps.get('message', '')}".lower()
    if re.search(r"per ?day|daily|par jour", texte):
        return "jour", "message"
    if re.search(r"per ?minute|par minute", texte):
        return "minute", "message"
    return "inconnu", "ni quotaId ni message explicite"


def declencher_coupe_circuit(etat, stats, modele, raison):
    """Marque le modèle 'quota_journalier_epuise' pour le reste du run."""
    etat["quota_journalier_epuise"] = {"modele": modele, "lead": etat.get("lead_courant"),
                                       "run": etat.get("run_courant"), "raison": raison}
    stats["coupe_circuits"].append(etat["quota_journalier_epuise"])
    print(f"    COUPE-CIRCUIT : quota journalier de {modele} épuisé ({raison}) -> plus aucun appel à ce modèle")


def appeler_gemini(client, modele, prompt_systeme, schema, message, etat, stats):
    """Un appel avec réessais sur 429/500/503/504 (10, 20, 40, 80 s), puis ErreurInfra.

    Si le modèle refuse le réglage de réflexion, etat['thinking'] passe au suivant.
    Coupe-circuit : un 429 de quota JOURNALIER (ou deux 429 non identifiés consécutifs sur des leads
    différents) lève QuotaJournalierEpuise, et les appels suivants à ce modèle sont évités.
    """
    from google.genai import errors, types
    if etat.get("quota_journalier_epuise"):
        stats["appels_evites"] += 1
        raise QuotaJournalierEpuise(f"{modele} : quota journalier épuisé (coupe-circuit, aucun appel)")
    tentative = 0
    while True:
        config = types.GenerateContentConfig(
            system_instruction=prompt_systeme,
            response_mime_type="application/json",
            response_schema=schema,
            thinking_config=etat["thinking"],
            # Délai maximal par requête (en millisecondes pour le SDK) ; sans lui, une requête peut rester bloquée.
            http_options=types.HttpOptions(timeout=int(delai_max_s() * 1000)),
            # Température laissée à la valeur par défaut du modèle.
        )
        try:
            debut = time.perf_counter()  # latence = tentative réussie uniquement
            stats["requetes"] += 1
            reponse = client.models.generate_content(model=modele, contents=message, config=config)
            etat["dernier_429_lead"] = None  # une réussite casse la série de 429 consécutifs
            return reponse, time.perf_counter() - debut
        except EXCEPTIONS_TIMEOUT as e:
            code, cause, derniere = "timeout", f"pas de réponse en {delai_max_s():g} s", e
        except errors.APIError as e:
            if e.code == 429:
                genre, detail = type_quota_429(e)
                lead = etat.get("lead_courant")
                if genre == "jour":
                    declencher_coupe_circuit(etat, stats, modele, f"quota par jour, {detail}")
                    raise QuotaJournalierEpuise(f"{modele} : 429 quota journalier ({detail})") from e
                if genre == "inconnu":
                    precedent = etat.get("dernier_429_lead")
                    if precedent is not None and precedent != lead:
                        declencher_coupe_circuit(
                            etat, stats, modele, f"heuristique : 429 non identifiés consécutifs sur {precedent} puis {lead}")
                        raise QuotaJournalierEpuise(f"{modele} : 429 répétés, quota journalier présumé épuisé") from e
                    etat["dernier_429_lead"] = lead
                # 429 par minute (ou premier 429 non identifié) : réessais habituels.
                code, cause, derniere = f"429/{genre}", str(e)[:120], e
            elif e.code in CODES_TEMPORAIRES:
                code, cause, derniere = str(e.code), str(e)[:120], e
            elif e.code == 400 and etat["thinking"] is not None and "think" in str(e).lower():
                refuse = decrire_reflexion(etat["thinking"])
                etat["thinking"] = reflexion_suivante(etat["thinking"])
                print(f"    ATTENTION : {modele} refuse {refuse} -> essai avec {decrire_reflexion(etat['thinking'])}")
                continue
            else:
                raise
        # Erreur temporaire (quota, serveur, délai dépassé) : attente exponentielle puis nouvel essai.
        if tentative >= 4:
            raise ErreurInfra(f"{modele} : {code} après {tentative} réessais ({cause})") from derniere
        attente = 10 * 2 ** tentative
        tentative += 1
        stats["reessais"][code] += 1
        print(f"    {code} ({modele}) -> nouvel essai dans {attente} s")
        time.sleep(attente)


def sortie_factice(lead, faits):
    """Dry-run : champs LLM recopiés de l'attendu, signaux par mots-clés. Teste la plomberie, pas le modèle."""
    att, msg = lead["attendu"], (lead.get("message") or "").lower()
    rentree = None
    mois = {"janvier": "01", "january": "01", "septembre": "09", "september": "09", "septiembre": "09"}
    m = re.search(r"(janvier|january|septembre|september|septiembre)(?: de)? (\d{4})", msg)
    if m:
        rentree = f"{m.group(2)}-{mois[m.group(1)]}"
    spam = att["type_demande"] == "spam_commercial"
    return {
        "langue_famille": att["langue_famille"],
        "type_demande": att["type_demande"],
        "rentree_mentionnee": rentree,
        "signaux": {
            "demenagement_ou_besoin_proche": bool(re.search(r"déménag|urgence|relocat", msg)),
            "fratrie_inscrite": bool(re.search(r"déjà (scolarisé|inscrit)", msg)),
            "mention_aide_financiere": bool(re.search(r"aide|fondation|budget", msg)),
        },
        "sujets": ["autre"],
        "besoin_humain": att["besoin_humain"],
        "raison_besoin_humain": None,
        "resume_ia": "Sortie factice (dry-run).",
        "brouillon_email": None if spam else {
            "objet": "Votre demande",
            "corps": f"Bonjour {lead['prenom']},\n\n... {faits['ecole_suggeree_nom'] or 'école M'} "
                     f"{faits['ecole_suggeree_ouverture'] or ''} [dry-run]\n\n"
                     "L'équipe admissions de l'école M"},
    }


# ---------------------------------------------------------------------------
# Boucle d'évaluation
# ---------------------------------------------------------------------------

def evaluer_lead(lead, sortie_llm, faits, ecoles_par_id):
    final = regles.finaliser(lead, faits, sortie_llm)
    nom_ecole = ecoles_par_id.get(faits["ecole_suggeree"], {}).get("nom")
    return {
        "final": final,
        "comparaison": {c: final.get(c) == lead["attendu"].get(c) for c in CHAMPS_EVALUES if c in lead["attendu"]},
        "controles_email": regles.controles_email(final["brouillon_email"], final["type_demande"], nom_ecole),
    }


def interroger(client, modele, etat, contexte, message, stats):
    """Un appel Gemini complet ; renvoie les champs à enregistrer (dont le modèle qui a répondu)."""
    reponse, duree = appeler_gemini(client, modele, contexte["prompt"], contexte["schema"], message, etat, stats)
    u = reponse.usage_metadata
    return {"modele_repondant": modele,
            "reflexion": decrire_reflexion(etat["thinking"]),  # réglage réellement accepté
            "texte_brut": reponse.text,
            "duree_s": round(duree, 3),
            "tokens": {"entree": u.prompt_token_count or 0, "sortie": u.candidates_token_count or 0,
                       "reflexion": u.thoughts_token_count or 0}}


def lancer_modele(modele, leads, args, contexte):
    """Renvoie (enregistrements, stats de disponibilité API)."""
    client, secours = contexte.get("client"), args.fallback_model
    etat = {"thinking": None if args.dry_run else config_reflexion(modele)}
    etat_secours = {"thinking": config_reflexion(secours) if secours and not args.dry_run else None}
    enregistrements, pause, stats = [], float(os.getenv("EVAL_PAUSE_S", "7")), nouvelles_stats()
    for run in range(1, args.repeat + 1):
        for lead in leads:
            faits = regles.faits_avant_appel(lead, contexte["date"], contexte["table"], contexte["ecoles"])
            fiche = bloc_faits_ecole_m(contexte["faits_ecole_m"], contexte["ecoles"].get(faits["ecole_suggeree"]))
            message = message_utilisateur(lead, faits, contexte["date"], fiche)
            rec = {"modele": modele, "run": run, "lead_id": lead["id"], "faits_avant_appel": faits,
                   "message_utilisateur": message}
            print(f"  [{modele} run {run}] {lead['id']} ...", end=" ", flush=True)
            stats["appels"] += 1
            requetes_avant = stats["requetes"]
            for e_ in (etat, etat_secours):  # pour situer un éventuel coupe-circuit
                e_["lead_courant"], e_["run_courant"] = lead["id"], run
            try:
                if args.dry_run:
                    sortie = sortie_factice(lead, faits)
                    rec.update({"modele_repondant": modele, "duree_s": 0.0, "delai_total_s": 0.0, "tokens": {}})
                else:
                    debut_total = time.perf_counter()  # délai total : tentatives échouées et attentes comprises
                    try:
                        rec.update(interroger(client, modele, etat, contexte, message, stats))
                    except ErreurInfra as e:
                        stats["echecs_principal"] += 1
                        rec["erreur_infra_principal"] = str(e)
                        if not secours:
                            raise
                        motif = "quota journalier épuisé" if isinstance(e, QuotaJournalierEpuise) else "échec définitif"
                        print(f"\n    {motif} -> bascule vers {secours} ...", end=" ", flush=True)
                        rec.update(interroger(client, secours, etat_secours, contexte, message, stats))
                        stats["bascules_reussies"] += 1
                    rec["delai_total_s"] = round(time.perf_counter() - debut_total, 3)
                    sortie = json.loads(rec["texte_brut"])
                rec.update({"sortie_llm": sortie, **evaluer_lead(lead, sortie, faits, contexte["ecoles"])})
                ok = sum(rec["comparaison"].values())
                via = "" if rec["modele_repondant"] == modele else f" via {rec['modele_repondant']}"
                print(f"{ok}/{len(rec['comparaison'])} (latence {rec['duree_s']:.1f} s, "
                      f"délai total {rec['delai_total_s']:.1f} s){via}")
            except ErreurInfra as e:  # infra : exclu du dénominateur de la précision
                rec["erreur_infra"] = str(e)
                stats["echecs_definitifs"] += 1
                print(f"ERREUR INFRA {rec['erreur_infra'][:150]}")
            except Exception as e:  # erreur imputable au modèle ou au code : compte comme un échec
                rec["erreur"] = f"{type(e).__name__}: {e}"
                print(f"ERREUR {rec['erreur'][:150]}")
            enregistrements.append(rec)
            if not args.dry_run and stats["requetes"] > requetes_avant:  # pas de pause si aucun appel n'a été fait
                time.sleep(pause)
    return enregistrements, stats


# ---------------------------------------------------------------------------
# Rapport
# ---------------------------------------------------------------------------

def _moyenne(valeurs):
    valeurs = list(valeurs)
    return sum(valeurs) / len(valeurs) if valeurs else 0.0


def stabilite(enregistrements):
    """Part des leads dont type_demande, signaux et besoin_humain (bruts LLM) sont identiques sur tous les runs."""
    par_lead = defaultdict(set)
    for rec in enregistrements:
        if "erreur_infra" in rec:  # pas de réponse : ne dit rien de la stabilité du modèle
            continue
        s = rec.get("sortie_llm")
        cle = ("ERREUR",) if s is None else (
            s.get("type_demande"), json.dumps(s.get("signaux"), sort_keys=True), s.get("besoin_humain"))
        par_lead[rec["lead_id"]].add(cle)
    return _moyenne(len(v) == 1 for v in par_lead.values())


def rapport_modele(modele, recs, repeat, leads_par_id, stats, secours):
    print(f"\n{'=' * 78}\nRAPPORT : {modele}  ({len(recs)} appels)\n{'=' * 78}")
    ok_recs = [r for r in recs if "erreur" not in r and "erreur_infra" not in r]
    erreurs_modele = [r for r in recs if "erreur" in r]
    n_reponses = len(ok_recs) + len(erreurs_modele)  # les erreurs d'infra sont exclues

    print("\nDisponibilité API")
    print(f"  appels (leads × runs)               {stats['appels']}")
    print(f"  requêtes HTTP envoyées              {stats['requetes']}")
    reessais = ", ".join(f"{code}: {n}" for code, n in sorted(stats["reessais"].items())) or "aucun"
    print(f"  réessais par code                   {reessais}")
    print(f"  échecs définitifs du modèle principal {stats['echecs_principal']}")
    if secours:
        print(f"  bascules réussies vers {secours}  {stats['bascules_reussies']}")
    print(f"  échecs définitifs (exclus)          {stats['echecs_definitifs']}")
    if stats["coupe_circuits"]:
        for cc in stats["coupe_circuits"]:
            print(f"  COUPE-CIRCUIT déclenché             {cc['modele']} au lead {cc['lead']} (run {cc['run']}) : {cc['raison']}")
        print(f"  appels évités par le coupe-circuit  {stats['appels_evites']}")
    else:
        print("  coupe-circuit                       non déclenché")

    print(f"\nPrécision par champ (sur {n_reponses} réponses obtenues)")
    precisions = {}
    for champ in CHAMPS_EVALUES:
        valeurs = [r["comparaison"][champ] for r in ok_recs if champ in r["comparaison"]]
        n_total = len(valeurs) + len(erreurs_modele)  # une erreur du modèle compte comme un échec
        precisions[champ] = sum(valeurs) / n_total if n_total else 0.0
        print(f"  {champ:<28} {precisions[champ]:6.0%}  ({sum(valeurs)}/{n_total})")

    print("\nContrôles email")
    controles = defaultdict(list)
    for r in ok_recs:
        for nom, ok in r["controles_email"].items():
            controles[nom].append(ok)
    for nom, valeurs in controles.items():
        print(f"  {nom:<28} {sum(valeurs)}/{len(valeurs)} OK")

    print("\nÉchecs")
    nb = 0
    for r in recs:
        if "erreur_infra" in r:
            print(f"  - {r['lead_id']} (run {r['run']}) [infra, exclu] : {r['erreur_infra'][:200]}")
            nb += 1
            continue
        if "erreur" in r:
            print(f"  - {r['lead_id']} (run {r['run']}) : {r['erreur'][:200]}")
            nb += 1
            continue
        attendu, final, s = leads_par_id[r["lead_id"]]["attendu"], r["final"], r["sortie_llm"]
        for champ, ok in r["comparaison"].items():
            if not ok:
                nb += 1
                print(f"  - {r['lead_id']} (run {r['run']}) {champ} : attendu={attendu[champ]!r} "
                      f"obtenu={final.get(champ)!r} | type={s.get('type_demande')} signaux={s.get('signaux')} "
                      f"rentree_mentionnee={s.get('rentree_mentionnee')} raison_humain={s.get('raison_besoin_humain')}")
        for nom, ok in r["controles_email"].items():
            if not ok:
                nb += 1
                print(f"  - {r['lead_id']} (run {r['run']}) email : contrôle « {nom} » échoué")
    if nb == 0:
        print("  aucun")

    stab = stabilite(recs) if repeat > 1 else None
    latences = [r["duree_s"] for r in ok_recs]
    repondants = defaultdict(int)
    for r in ok_recs:
        repondants[r["modele_repondant"]] += 1
    resume = {
        "modele": modele,
        "modele_secours": secours,
        "reponses_par_modele": dict(repondants),
        "n_reponses": n_reponses,
        "precision_moyenne": _moyenne(precisions.values()),
        "stabilite": stab,
        "erreurs_modele": len(erreurs_modele),
        "erreurs_infra": stats["echecs_definitifs"],
        "disponibilite": stats,
        "latence_moy_s": _moyenne(latences),
        "latence_med_s": statistics.median(latences) if latences else 0.0,
        "latence_max_s": max(latences, default=0.0),
        "delai_total_moy_s": _moyenne(r["delai_total_s"] for r in ok_recs),
        "delai_total_max_s": max((r["delai_total_s"] for r in ok_recs), default=0.0),
        "tokens_entree_moy": _moyenne(r["tokens"].get("entree", 0) for r in ok_recs),
        "tokens_sortie_moy": _moyenne(r["tokens"].get("sortie", 0) for r in ok_recs),
        "tokens_reflexion_moy": _moyenne(r["tokens"].get("reflexion", 0) for r in ok_recs),
        "precisions": precisions,
        "reflexion": ", ".join(sorted({r["reflexion"] for r in ok_recs if "reflexion" in r})) or "n/a",
    }
    print("\nPerformance")
    print(f"  réflexion réellement utilisée  {resume['reflexion']}")
    if stab is not None:
        print(f"  stabilité sur {repeat} runs       {stab:.0%}")
    print(f"  latence moyenne / médiane / max  {resume['latence_moy_s']:.2f} / "
          f"{resume['latence_med_s']:.2f} / {resume['latence_max_s']:.2f} s  (tentative réussie seule)")
    print(f"  délai total moyen / max        {resume['delai_total_moy_s']:.2f} / "
          f"{resume['delai_total_max_s']:.2f} s  (réessais et attentes compris)")
    print(f"  réponses par modèle          "
          + ", ".join(f"{m}: {n}" for m, n in repondants.items()))
    print(f"  tokens moyens entrée/sortie/réflexion  "
          f"{resume['tokens_entree_moy']:.0f} / {resume['tokens_sortie_moy']:.0f} / {resume['tokens_reflexion_moy']:.0f}")
    return resume


def tableau_comparatif(resumes):
    print(f"\n{'=' * 78}\nCOMPARATIF\n{'=' * 78}")
    print(f"{'modèle':<28}{'précision':>10}{'N':>5}{'stabilité':>10}{'err inf':>8}"
          f"{'lat moy':>9}{'méd':>8}{'max':>8}{'délai tot':>11}{'tok in':>8}{'tok out':>8}{'tok réf':>8}  réflexion")
    for r in resumes:
        stab = "-" if r["stabilite"] is None else f"{r['stabilite']:.0%}"
        print(f"{r['modele']:<28}{r['precision_moyenne']:>10.0%}{r['n_reponses']:>5}{stab:>10}{r['erreurs_infra']:>8}"
              f"{r['latence_moy_s']:>8.2f}s{r['latence_med_s']:>7.2f}s{r['latence_max_s']:>7.2f}s"
              f"{r['delai_total_moy_s']:>10.2f}s{r['tokens_entree_moy']:>8.0f}{r['tokens_sortie_moy']:>8.0f}"
              f"{r['tokens_reflexion_moy']:>8.0f}  {r['reflexion']}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def lister_modeles(client):
    print("Modèles accessibles avec cette clé (generateContent) :")
    for m in client.models.list():
        if "generateContent" in (m.supported_actions or []):
            print(f"  {m.name.removeprefix('models/'):<45} {m.display_name or ''}")


def main():
    load_dotenv(BASE / ".env")
    p = argparse.ArgumentParser(description="Évaluation de l'agent admissions M Education")
    p.add_argument("--dry-run", action="store_true", help="aucun appel API (sortie factice)")
    p.add_argument("--list-models", action="store_true", help="lister les modèles accessibles et quitter")
    p.add_argument("--models", help="modèles séparés par des virgules (défaut : GEMINI_MODEL)")
    p.add_argument("--repeat", type=int, default=1, help="nombre de runs par lead (défaut 1)")
    p.add_argument("--only", help="ids (ou préfixes) de leads, ex. L05,L17")
    p.add_argument("--fallback-model", default=os.getenv("GEMINI_FALLBACK_MODEL", "").strip() or None,
                   help="modèle de secours si le principal échoue définitivement (infra) "
                        "(défaut : GEMINI_FALLBACK_MODEL ; --fallback-model \"\" pour désactiver)")
    args = p.parse_args()

    cle = os.getenv("GEMINI_API_KEY", "").strip()
    client = None
    if not args.dry_run or args.list_models:
        if not cle:
            sys.exit("GEMINI_API_KEY manquante : copie .env.example en .env et renseigne ta clé.")
        from google import genai
        client = genai.Client(api_key=cle)
    if args.list_models:
        lister_modeles(client)
        return

    modeles = [m.strip() for m in (args.models or os.getenv("GEMINI_MODEL", "")).split(",") if m.strip()]
    if not modeles:
        if not args.dry_run:
            sys.exit("Aucun modèle : renseigne GEMINI_MODEL dans .env ou passe --models "
                     "(voir `python eval/run_eval.py --list-models`).")
        modeles = ["factice"]

    leads = charger_json("data/test_leads.json")
    if args.only:
        prefixes = [x.strip() for x in args.only.split(",")]
        leads = [l for l in leads if any(l["id"].startswith(px) for px in prefixes)]
    contexte = {
        "client": client,
        "date": date.fromisoformat(os.getenv("EVAL_DATE_DU_JOUR", "2026-12-19")),
        "table": charger_json("data/code_postal_vers_ecole.json")["codes"],
        "ecoles": {e["id"]: e for e in charger_json("data/ecoles.json")},
        "prompt": (BASE / "prompts" / "system_prompt.md").read_text(encoding="utf-8"),
        "faits_ecole_m": (BASE / "data" / "faits_ecole_m.md").read_text(encoding="utf-8"),
        "schema": charger_json("schemas/output_schema.json"),
    }

    total = len(leads) * args.repeat * len(modeles)
    pause = 0 if args.dry_run else float(os.getenv("EVAL_PAUSE_S", "7"))
    print(f"{len(leads)} leads × {args.repeat} répétition(s) × {len(modeles)} modèle(s) = {total} appels"
          f"{' (dry-run, aucun appel réel)' if args.dry_run else ''}, durée estimée ≈ {(0 if args.dry_run else total * (pause + 3) / 60):.1f} min"
          f" | date de référence {contexte['date']}"
          f"{f' | secours : {args.fallback_model}' if args.fallback_model else ''}")

    tous, resumes = [], []
    leads_par_id = {l["id"]: l for l in leads}
    for modele in modeles:
        if not args.dry_run:
            print(f"\nModèle {modele} | réflexion : {config_reflexion(modele)}")
        recs, stats = lancer_modele(modele, leads, args, contexte)
        tous.extend(recs)
        resumes.append(rapport_modele(modele, recs, args.repeat, leads_par_id, stats, args.fallback_model))
    if len(modeles) > 1:
        tableau_comparatif(resumes)

    dossier = BASE / "eval" / "results"
    dossier.mkdir(parents=True, exist_ok=True)
    fichier = dossier / f"{datetime.now():%Y%m%d-%H%M%S}{'-dryrun' if args.dry_run else ''}.json"
    fichier.write_text(json.dumps({
        "date_execution": datetime.now().isoformat(timespec="seconds"),
        "date_reference": contexte["date"].isoformat(),
        "modeles": modeles, "repeat": args.repeat, "dry_run": args.dry_run,
        "thinking_env": os.getenv("GEMINI_THINKING", ""),
        "resumes": resumes, "enregistrements": tous,
    }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nRésultats bruts : {fichier.relative_to(BASE)}")


if __name__ == "__main__":
    main()
