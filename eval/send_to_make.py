"""Envoie un ou plusieurs leads de test au webhook Make, sans appeler Gemini.

Le payload contient le message utilisateur que run_eval.py envoie à Gemini, le prompt système,
le schéma de sortie et gemini_request_body : le corps REST complet de generateContent, que le
scénario Make n'a plus qu'à envoyer à l'API Gemini.

Exemples :
    python eval/send_to_make.py --lead L01
    python eval/send_to_make.py --lead L02,L06,L17
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date

from dotenv import load_dotenv

import regles
from run_eval import BASE, bloc_faits_ecole_m, charger_json, message_utilisateur


def corps_requete_gemini(system_prompt, message, schema):
    """Corps REST (camelCase) de generateContent, mêmes réglages que run_eval.py.

    Contournement Make : le champ de schéma (déprécié) du module Gemini renvoyait un objet vide.
    Make appelle donc directement l'API REST (module HTTP) avec ce corps, qui porte responseSchema.
    """
    return {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": message}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "thinkingConfig": {"thinkingLevel": "MINIMAL"},
        },
    }


def construire_payload(lead, contexte):
    """Même construction que run_eval.lancer_modele : faits calculés, fiche de l'école, message."""
    faits = regles.faits_avant_appel(lead, contexte["date"], contexte["table"], contexte["ecoles"])
    fiche = bloc_faits_ecole_m(contexte["faits_ecole_m"], contexte["ecoles"].get(faits["ecole_suggeree"]))
    message = message_utilisateur(lead, faits, contexte["date"], fiche)
    corps = corps_requete_gemini(contexte["prompt"], message, contexte["schema"])
    return {
        "lead_id": lead["id"],
        **{c: lead.get(c) for c in ["prenom", "nom", "email", "telephone", "code_postal", "date_naissance_enfant"]},
        "faits": {
            "ecole_suggeree_id": faits["ecole_suggeree"],
            "ecole_suggeree_nom": faits["ecole_suggeree_nom"],
            "niveau_rentree": faits["niveau_rentree"],
            "eligible": faits["eligible"],
            "hors_zone": faits["hors_zone"],
            "rentree_cible": faits["rentree_cible"],
        },
        "system_prompt": contexte["prompt"],
        "message_utilisateur": message,
        "response_schema": contexte["schema"],
        # Chaîne JSON prête à coller dans le corps d'un module HTTP Make (POST generateContent).
        "gemini_request_body": json.dumps(corps, ensure_ascii=False),
    }


def envoyer(url, payload):
    """POST JSON ; renvoie (code HTTP, début de la réponse)."""
    requete = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with urllib.request.urlopen(requete, timeout=30) as reponse:
            return reponse.status, reponse.read(200).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:  # Make a répondu avec une erreur (400, 410, 429…)
        return e.code, e.read(200).decode("utf-8", "replace")


def main():
    load_dotenv(BASE / ".env")
    p = argparse.ArgumentParser(description="Envoie des leads de test au webhook Make (sans appeler Gemini)")
    p.add_argument("--lead", required=True, help="ids (ou préfixes) de leads séparés par des virgules, ex. L01,L06")
    args = p.parse_args()

    url = os.getenv("MAKE_WEBHOOK_URL", "").strip()
    if not url:
        sys.exit("MAKE_WEBHOOK_URL manquante : renseigne l'URL du webhook Make dans .env.")

    tous = charger_json("data/test_leads.json")
    demandes = [x.strip() for x in args.lead.split(",") if x.strip()]
    leads = []
    for d in demandes:
        trouves = [l for l in tous if l["id"].startswith(d)]
        if not trouves:
            sys.exit(f"Lead inconnu : {d}")
        leads.extend(trouves)

    contexte = {
        "date": date.fromisoformat(os.getenv("EVAL_DATE_DU_JOUR", "2026-12-19")),
        "table": charger_json("data/code_postal_vers_ecole.json")["codes"],
        "ecoles": {e["id"]: e for e in charger_json("data/ecoles.json")},
        "prompt": (BASE / "prompts" / "system_prompt.md").read_text(encoding="utf-8"),
        "faits_ecole_m": (BASE / "data" / "faits_ecole_m.md").read_text(encoding="utf-8"),
        "schema": charger_json("schemas/output_schema.json"),
    }

    print(f"Webhook : {url[:40]}…  ({len(leads)} lead(s), date de référence {contexte['date']})")
    for lead in leads:
        try:
            code, corps = envoyer(url, construire_payload(lead, contexte))
            print(f"  {lead['id']} -> HTTP {code}  {corps.strip()[:80]}")
        except urllib.error.URLError as e:  # réseau, DNS, délai dépassé
            print(f"  {lead['id']} -> ÉCHEC réseau : {e.reason}")


if __name__ == "__main__":
    main()
