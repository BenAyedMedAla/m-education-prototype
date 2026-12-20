# Agent de premier contact admissions — école M

Prototype réalisé pour un cas pratique de stage « IA & Automatisation » chez M Education, un réseau d'écoles maternelles bilingues français/anglais (marque « école M »).

## Objectif
Quand une famille remplit le formulaire de contact, l'agent doit, en quelques secondes :
- comprendre la demande (admission, parent déjà inscrit, spam, langue, sujets, urgence) ;
- proposer l'école la plus proche et vérifier l'éligibilité de l'enfant ;
- fixer une priorité et la prochaine action pour l'équipe admissions ;
- préparer un **brouillon** d'email de réponse, relu par un humain avant envoi.

Le « cerveau » (prompt, schéma, règles, jeu de test) a été construit et évalué en Python **avant** d'être branché dans Make → HubSpot.

## Schéma du flux
```
Formulaire HubSpot
   │
   ▼
Make : webhook
   │
   ▼
Règles déterministes (Python → module Code dans Make)
   niveau à la rentrée · éligibilité · école suggérée (table code postal)
   │
   ▼
Gemini 3.5 Flash-Lite (API REST, sortie JSON imposée par schéma)
   langue · type de demande · signaux · besoin d'un humain · résumé · brouillon d'email
   │
   ▼
Règles déterministes, 2e passe
   niveau recalculé si une autre rentrée est mentionnée · priorité · action suivante · date de relance
   │
   ▼
HubSpot : mise à jour du contact + note contenant le brouillon à valider (aucun envoi automatique)
```

## Choix d'architecture
- **Tout ce qui se calcule est calculé en Python**, pas par le LLM : le niveau scolaire selon l'année de naissance, l'éligibilité, l'école selon le code postal, la priorité et l'action suivante (`eval/regles.py`, couvert par 74 tests pytest). Le résultat est reproductible, testable et explicable.
- **Le LLM sert uniquement à comprendre et à rédiger** : classer la demande, repérer les signaux (déménagement, fratrie, aide financière), résumer, écrire l'email. Sa sortie est contrainte par un schéma JSON (`schemas/output_schema.json`).
- **L'email ne s'appuie que sur des faits validés** : une fiche de faits sourcés sur ecolem.fr (`data/faits_ecole_m.md`) et la fiche de l'école suggérée (`data/ecoles.json`). Il ne mentionne ni prix, ni place garantie, ni classe de l'enfant.
- **Résistance à l'injection de prompt** : le message du parent est traité comme une donnée et isolé entre balises. Une tentative de manipulation est détectée et transmise à un humain.
- **Aucun framework** : le SDK `google-genai`, sans LangChain ni LangGraph.

## Résultats
Le jeu de test compte 17 leads fictifs (`data/test_leads.json`), choisis pour couvrir les cas difficiles : enfant trop jeune ou en âge d'élémentaire, entrée en janvier, famille hors zone qui déménage, parent mécontent, tentative d'injection, spam, messages en anglais, en espagnol ou vides.

Run de référence : [`docs/eval_17_cas.json`](docs/eval_17_cas.json), sur gemini-3.5-flash-lite avec une réflexion minimale.

| Mesure | Résultat |
|---|---|
| Précision (8 champs : niveau, éligibilité, type, priorité, besoin humain, langue, faits modifiés, action) | **17/17** sur chaque champ |
| Latence médiane / max | **1,7 s** / 2,0 s |
| Contrôles automatiques de l'email (prix, promesse de place, classe, marque, longueur, Chantilly 2027…) | tous passés, sauf 1 faux positif (« by phone » cité dans une étape de la fiche) |

Rapport détaillé (précision par champ, contrôles des emails, fiabilité, cas couverts) : [`docs/rapport_evaluation.pdf`](docs/rapport_evaluation.pdf).

**Fiabilité** (`eval/run_eval.py`) :
- **Délai maximal** : 30 s par requête (`GEMINI_TIMEOUT_S`). Au-delà, la requête est traitée comme une erreur temporaire.
- **Réessais** : sur les erreurs 429, 500, 503, 504 et sur les délais dépassés, jusqu'à 4 réessais (10, 20, 40, puis 80 s d'attente).
- **Modèle de secours** : gemini-3.7-flash prend le relais si le modèle principal échoue définitivement. Le rapport indique quel modèle a répondu.
- **Coupe-circuit** : quand le quota journalier est épuisé, les appels suivants sont arrêtés au lieu de réessayer.
- Les erreurs d'infrastructure sont exclues de la précision et comptées à part.

## Captures
Toutes les données affichées sont fictives (leads du jeu de test).

![Scénario Make](docs/captures/1_scenario_make.png)
*Scénario Make : webhook → appel REST Gemini → Parse JSON → contact HubSpot → note (seulement si un brouillon existe).*

![Contacts HubSpot avec priorité](docs/captures/2_hubspot_priorites.png)
*Contacts HubSpot enrichis par l'agent : priorité du lead, langue, école suggérée et résumé IA.*

![Fiche contact et note](docs/captures/3_fiche_note.png)
*Fiche d'un contact : la note « Brouillon à relire avant envoi » contient l'email préparé par l'agent.*

## Lancer le projet
```bash
python -m venv .venv
.venv/Scripts/Activate.ps1          # Windows ; macOS/Linux : source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                # renseigner GEMINI_API_KEY (fichier jamais versionné)

pytest -q                                   # règles métier, sans API
python eval/run_eval.py --dry-run           # toute la chaîne, sans appel au modèle
python eval/run_eval.py                     # éval réelle des 17 cas
python eval/send_to_make.py --lead L06      # envoie un lead au webhook Make (MAKE_WEBHOOK_URL)
```

## Intégration Make
Le module Gemini natif de Make renvoyait un objet vide avec son champ de schéma déprécié. Make appelle donc directement l'API REST Gemini avec un module HTTP. Le corps de la requête (`gemini_request_body`) est préparé par `eval/send_to_make.py` à l'identique de l'éval : prompt système, message, `responseSchema` et réflexion minimale. Un appel réel avec ce corps a été vérifié : la réponse est un JSON valide qui respecte le schéma.

Scénario Make importable : [`docs/make_blueprint.json`](docs/make_blueprint.json) (Scenarios → ⋮ → Import Blueprint ; il faudra recréer les connexions Gemini et HubSpot).

## Limites connues
- **Table code postal** : c'est une approximation à l'arrondissement. En production, il faudrait géocoder l'adresse (API Adresse, BAN) et calculer la distance réelle.
- **Règle TPS** (enfant de 2 ans) : c'est une hypothèse, à confirmer avec M Education.
- **Données du site incohérentes** : la page d'accueil et les pages des écoles se contredisent sur certaines tranches d'âge (Paris 13, 15, 19, Clichy). La page de l'école a été retenue et l'écart noté dans `data/ecoles.json`.
- **Contrôle « délai ou canal »** de l'email : il est trop strict et produit un faux positif quand l'email cite une étape de la fiche.
- **Jeu de test** : 17 cas fictifs, c'est utile pour itérer, mais trop petit pour mesurer précisément la qualité en production.

## Prochaines étapes
1. **Gestion des places** : l'agent ignore les places disponibles. Paris 11 est par exemple annoncée complète pour septembre 2027, mais il propose quand même une réunion. Il faudra brancher une source de disponibilités par école et par rentrée.
2. **Recalcul du niveau dans Make** : porter `finaliser()` (niveau recalculé selon la rentrée mentionnée, priorité, action suivante, date de relance) dans un module Code de Make, après l'appel à Gemini.
3. **Validation de la sortie** dans Make avant l'écriture dans HubSpot, avec un renvoi vers un humain en cas d'anomalie.
4. **Tâche HubSpot** : créer, en plus de la note, une tâche assignée à l'équipe à partir de `action_suivante` (rappel sous 24 h, envoi des dates de réunion, relance à `date_relance_suggeree`…).
5. **Évaluation sur de vraies demandes**, anonymisées, avec plusieurs runs pour mesurer la stabilité (`--repeat 3`).
