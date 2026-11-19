# CLAUDE.md — TOKTOW (toktow.net) — Version 3.0 (03/08/2026)

## ⚠️ Lire avant toute chose

Ce serveur héberge **DEUX produits distincts dans la même app FastAPI**, qui cohabitent :

1. **Call1/2/3** — plateforme de télévente immobilière historique (HelloVecard/HelloStar), rôles `admin`/`superviseur`/`agent`/`onboarding`/`partenaire`. Décrite en détail plus bas.
2. **Ludvine / Skinova** — CRM multi-tenant SMS + Voice pour commerçants (Ludvine Owusu-Ansah, Skinova, esthétique), rôles `sms_agent`/`sms_manager`. Ajouté après le système Call1/2/3, longtemps non documenté ici — **c'est ce qui a causé un vrai incident le 03/08/2026** (voir plus bas).

Avant de dire qu'une fonctionnalité "n'existe pas", chercher largement dans `routers/*.py` ET `templates/*.html` — le nommage n'est pas toujours évident (ex: la "licence payée" existe sous le nom **"Licence Version"**, pas "licence").

**Historique** : git initialisé le 03/08/2026 (commit `8e1788f` = premier snapshot de l'état en prod à cette date, pas un vrai historique avant ça). Avant cette date, les changements étaient tracés par des fichiers `NOMFICHIER.bak_avant_XXX_YYYYMMDD_HHMMSS` éparpillés à côté des fichiers réels — ils existent toujours (gitignorés, pas dans le repo) si besoin de retrouver un état très ancien.

---

## Stack technique (commune aux deux produits)

- **Serveur** : Ubuntu, VPS IONOS, IP `194.164.162.177`, domaines `toktow.net` (+ sous-domaines clients type `skinova.toktow.net`)
- **Backend** : Python 3.12, FastAPI, Uvicorn (1 worker), service systemd `toktow.service`, port 8000, reverse-proxy Nginx (SSL wildcard `*.toktow.net`)
- **Base de données** : SQLite unique `/var/www/toktow/crm.db` (les deux produits partagent la même base, tables séparées)
- **Frontend** : HTML/CSS/JS vanilla + Jinja2, pas de framework JS
- **Venv** : `/var/www/toktow/venv/`
- **Après tout changement de code Python** : `systemctl restart toktow.service` (les templates Jinja2 se rechargent seuls, pas besoin de restart pour un `.html` seul)
- **Toujours tester en session HTTP neuve** (`curl` avec un cookie jar vide, ou navigation privée) — un navigateur avec un vieux cookie masque des bugs d'auth (voir incident plus bas)

---

## SYSTÈME B — Ludvine / Skinova (SMS + Voice + CRM commerçants)

### Multi-tenant
- Table `toktow_clients` : `id, nom, numero, crm_actif, sms_actif, voice_actif, created_at, slug`. Un client = un commerçant (ex: Skinova, id=1, slug="skinova"). Les flags `*_actif` gatent l'accès aux modules mais rien ne les bascule automatiquement à 0 aujourd'hui (pas de webhook de résiliation détecté).
- Table `agents` : `id, equipe_id, nom, prenom, email, mot_de_passe (bcrypt), role, actif, client_id, ...`. Rôles réellement utilisés pour ce système : `sms_agent`, `sms_manager`. Convention email imposée depuis le 03/08/2026 : `prenom@toktow.net` (identifiant interne, PAS une vraie boîte mail — jamais d'envoi réel dessus), imposée côté serveur dans `webhook_ajouter_agent` (`routers/toktow_sms.py`).

### Modules
- **SMS** : `routers/toktow_sms.py`, préfixe `/sms`. Table `sms_ludvine_messages` (historique), `sms_ludvine_conv_meta` (privé/public par conversation, `owner_agent_id`). Conversation privée = un seul agent y a accès (sauf manager qui voit tout).
- **Voice** : `routers/voice_ludvine.py`, préfixe `/sms/voice` (nom historique, reste sous `/sms`). Vonage pour la téléphonie. Table `appels_voix_ludvine`. Page softphone = "Toktow Voice" (renommé le 03/08, affiche le numéro d'appel du commerce à côté du titre).
- **Répertoire de contacts** (ajouté 03/08/2026) : table `agent_contacts (agent_id, tel, nom)`, **strictement propre à chaque agent** — jamais partagé entre agents d'un même commerce, même s'ils voient le même numéro. `tel` stocké SANS le `+` (compatible avec le format `tel_distant` des appels vocaux). Édition uniquement via la conversation SMS (`POST /sms/conversation/{tel}/nom`), affiché en lecture seule dans le listing d'appels vocaux. Helpers : `_get_contact_nom`/`_set_contact_nom` dans `toktow_sms.py`, importés dans `voice_ludvine.py`.
- **Facturation SMS/appels** : prépayé via `toktow_credits` (recharges) vs conso réelle (`sms_ludvine_messages.cout`, `appels_voix_ludvine.cout`). Page `/sms/stats`.

### Système de licences payantes (existe déjà, ne PAS recréer)
Voir memory `reference_toktow_licences_paiement` pour le détail complet. En résumé :
- **"Licence Version"** — 20€/mois, compte de base. Tunnel `hellostar.be/inscription/toktow-compte/` → webhook `POST /webhook/creer-compte`.
- **"User version"** — 5€/mois/agent ajouté. Tunnel `hellostar.be/inscription/toktow-personne/` → webhook `POST /webhook/ajouter-agent`.
- Les deux webhooks sont dans `toktow_sms.py`, idempotents via `order_ref` (table `toktow_clients_creation_log`).
- **Garde-fou licence active (TERMINÉ 03/08/2026, double couche)** : (1) `webhook_ajouter_agent` renvoie HTTP 402 si `toktow_clients.crm_actif=0` — filet final, aucun agent créé. (2) `GET /webhook/statut-client?slug=X&secret=Y` (lecture seule, même secret) appelé depuis `entry.php` sur hellostar.be **avant** d'afficher le bouton de paiement des 5€ — si licence inactive, le formulaire de paiement n'apparaît même pas, juste un lien vers l'achat de la Licence Version. Fail-open en cas de panne réseau du check amont (la couche 1 protège quand même). Skinova/Ludvine a `crm_actif=0` actuellement (crédit d'appel à jour, licence de base pas payée — situation normale, pas une erreur).

### ⚠️ PIÈGE CRITIQUE — Deux systèmes d'authentification distincts et incompatibles

Il existe **DEUX logins et DEUX cookies séparés** pour la même plateforme :

1. **Login racine** (`routers/auth_router.py`, `POST /login`) — pour Call1/2/3 (admin/agent/superviseur/onboarding/partenaire). Pose le cookie **`access_token`**. Après connexion, redirige selon un `redirect_map` par rôle.
2. **Login SMS** (`routers/toktow_sms.py`, `POST /sms/login`) — pose le cookie **`sms_access_token`**. `require_sms_role` (dans `auth.py`, via `get_current_sms_agent`) exige CE cookie précis, pas `access_token`.

**Incident réel du 03/08/2026** : Ludvine (rôle `sms_manager`) s'est connectée via le login racine (`www.toktow.net/login`, celui qu'un utilisateur normal tape en premier) → obtenait `access_token` mais jamais `sms_access_token` → `/sms/inbox` la renvoyait en boucle vers `/sms/login`, ou pire, le `redirect_map` (qui utilisait encore les anciens noms de rôles `sms_ludvine`/`sms_ludvine_manager` au lieu de `sms_agent`/`sms_manager`) l'envoyait sur `/call1/prod` → 403 "Accès refusé". **Bug invisible en test manuel** si le navigateur de test a déjà un vieux `sms_access_token` valide d'une session précédente — se reproduit uniquement en session 100% neuve (d'où l'importance de toujours tester avec un cookie jar vide).

**Fix appliqué (03/08/2026)** : `redirect_map` corrigé avec les vrais noms de rôles, ET le login racine pose désormais AUSSI `sms_access_token` (même JWT, `create_access_token` vient du même module `auth.py` pour les deux) quand `role in ("sms_agent", "sms_manager")`.

**How to apply** : si un futur bug d'accès "Accès refusé" ou de redirection bizarre apparaît pour un agent SMS/Voice, vérifier en premier lieu quels cookies sont réellement posés (`curl -i`, jamais se fier à un test dans un navigateur qui a déjà une session).

---

## SYSTÈME A — Call1/2/3 (télévente immobilière, HelloVecard/HelloStar)

### Contexte
John est le fondateur de **HelloVecard** (hellovecard.com) et **HelloStar** (hellostar.be), vendant des cartes de visite NFC digitales à des agences immobilières en Belgique. Ce système reste actif en parallèle du système Ludvine.

### Rôles
`admin`, `superviseur`, `agent`, `onboarding`, `partenaire` — redirigent respectivement vers `/recap-john`, `/call1/recap`, `/call1/prod`, `/call3/prod`, `/partenaire/agenda` après connexion (voir `redirect_map` dans `auth_router.py`).

### Tables principales
- `equipes` : `id, code_equipe, nom, responsable, created_at`
- `prospects` (stock global) : agence, contact, téléphones, email, statut email, agent assigné, garage...
- `campagnes` / `campagne_equipes` / `campagne_prospects`
- `statuts_ref` : référentiel des statuts d'appel (a_appeler, rdv_pris, bc_ok, etc.)
- `appels` : historique d'appels Call1, pack commandé, prix, mode de paiement
- `garage` : zone de stock commun (fiches redistribuées par l'admin)
- `agents_profil` : profils encodés pendant l'appel

### Workflow
- Stock à deux niveaux : `non_ok_envoi_mail` (invisible pour Call1) → email envoyé → `ok_envoi_mail` (visible)
- Distribution auto de fiches à la connexion de l'agent (rappels du jour d'abord, puis RDV du jour, puis nouvelles fiches)
- Attribution définitive d'une fiche dès qu'un agent la qualifie
- Garage : fiches redistribuées manuellement par l'admin, nom d'agent d'origine visible seulement par l'admin

### Écrans
- **Call1** (agents) : 3 colonnes (script / fiche prospect / navigation TODAY-STOCK-GARAGE), max 768px sans scroll, header vert `#0F6E56`
- **Call2** (John/admin uniquement) : BC OK + paiement, header bleu `#185FA5`
- **Call3** (onboarding) : dossiers payés, formulaire photo, header orange `#854F0B`
- **Dashboard admin** : vue globale, header noir `#2C2C2A`

### Produits HelloVecard
| Pack | Prix base | Profils |
|------|-----------|---------|
| Chef + 2 agents | 100€ | 3 profils |
| Chef + 3 agents | 144€ | 4 profils |
| Chef + 4 agents | 184€ | 5 profils |
| Chef + 5 agents | 225€ | 6 profils |

Codes promo : -5€, -7€, -10€, -12€, -15€. Paiement : Payconiq, Visa, Mastercard, Karma, Link.

### Commissions
| CA mensuel agent | Taux agent | Taux superviseur |
|---|---|---|
| 0-1000€ | 30% | 5% |
| 1000-2000€ | 33% | 6% |
| 2000-3000€ | 36% | 7% |
| 3000-4000€ | 39% | 8% |
| 4000€+ | 40% | 10% |

### Notes
- Un prospect actif dans une seule campagne à la fois
- Transitions Call1→2→3 automatiques selon statut
- Call2 uniquement `admin`
- Email uniquement pour ce système (pas de SMS — le SMS c'est le système Ludvine)
- Page de login Call1/2/3 : image de fond `/var/www/toktow/static/interface toktow.png`, ne pas modifier

---

## Ce qui reste à faire / points ouverts (03/08/2026)

- Aucun webhook ne fait passer `crm_actif`/`sms_actif`/`voice_actif` à 0 en cas d'impayé/résiliation — à construire si besoin un jour.
- Deux fichiers stray à la racine (`e()`, `qlite3`) — visiblement des captures accidentelles de sortie de commande (less, systemctl status), gitignorés, jamais nettoyés faute d'être sûr qu'ils ne servent à rien.
