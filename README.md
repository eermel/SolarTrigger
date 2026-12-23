# Solar Trigger

Système autonome de pilotage photographique des éclipses solaires, conçu pour
fonctionner sur Raspberry Pi sans Internet sur le terrain.

Le runtime possède le temps, les séquences et les périphériques. L'IHM web
est un terminal de commande et d'affichage accessible depuis un iPad, un
iPhone ou un ordinateur. Le Wi-Fi local sert à l'IHM **et**, le cas échéant,
au pilotage des Sony compatibles. Les autres appareils photo communiquent
via USB/libgphoto2, sous réserve de leurs capacités et de leur caractérisation.

## Installation et utilisation

- **[Installation sur une Raspberry Pi vierge](docs/INSTALL_RASPBERRY_PI.md)** :
  préparation de l'OS et du réseau, génération du ZIP, compilation native
  optionnelle du bridge Sony, installation, vérifications et mises à jour.
- [Manuel utilisateur (Word, anglais)](docs/Solar_Trigger_User_Manual.doc)
- [Console Trigger : DEBUG, DRY-RUN, D-DAY](docs/TRIGGER_OPERATOR.md)
- [Caractérisation caméra](docs/CAMERA_CHARACTERIZATION.md)
- [Intégration Sony Wi-Fi](docs/SONY_WIFI_MULTICAMERA.md)
- [Résilience du runtime](docs/TRIGGER_RUNTIME_RESILIENCE.md)

La procédure standard utilise une release versionnée, avec les données et
caractérisations conservées dans `~/solartrigger/var`, indépendamment de la
release active. Les ZIP ne contiennent pas le SDK propriétaire Sony. Le
bridge est compilé sur la machine cible à partir des sources. L’installateur
propose de vérifier et d’extraire le ZIP Sony Linux fourni séparément, de
télécharger le ZIP ARM64 de référence depuis le miroir du projet après accord,
ou de réutiliser un SDK déjà installé. Un appareil USB et un
navigateur Wi-Fi ne nécessitent pas le SDK Sony.

Pour le terrain, configurer jusqu'à quatre RIGs, synchroniser le GPS,
préparer les circonstances et réglages photo, caractériser et vérifier les
caméras, puis sélectionner le mode dans Trigger et utiliser APPLY avant
START pour chaque RIG. Répéter une séquence complète avec le matériel réel
avant le jour J.

---

## Notes de développement historiques

Les sections suivantes conservent le contexte de la migration du calculateur
et des plugins GPS. Pour installer et exploiter la version courante, suivre
le guide ci-dessus.

## Migration vers le moteur Python local

La migration remplace le calcul JS piloté par navigateur par un moteur Python
alimenté par des datasets versionnés. Elle ne modifie ni l'IHM, ni ses routes et
formats d'échange, ni la séquence de déclenchement. Le calculateur historique
`scripts/eclipse_calculator_jubier.py` reste l'oracle de comparaison pendant la
validation ; Playwright n'est requis que pour ce test différentiel (voir son guide
d'installation officiel), pas pour le moteur Python en exploitation.

### Générer les datasets

L'outil `scripts/eclipse_dataset_builder.py` lit exclusivement les sources locales
`jubier_files/index.html` (`select#eclipse_index`) et
`jubier_files/SolarEclipseTimerSVG_VML.js` (`elements`). Il écrit dans
`data/eclipses/` : un fichier `<YYYY-MM-DD>.json` par éclipse et, pour
`build-all`, le registre `registry.json`.

Depuis la racine du dépôt :

```bash
python3 scripts/eclipse_dataset_builder.py list
python3 scripts/eclipse_dataset_builder.py build-all
python3 scripts/eclipse_dataset_builder.py build-one 2027-08-02
```

- `list` inventorie les options valides sans écrire de fichier.
- `build-all` régénère tous les datasets valides et remplace `registry.json`.
- `build-one` remplace uniquement le JSON demandé ; il ne crée ni ne met à jour
  `registry.json`. Il sert donc à régénérer une date déjà enregistrée, pas à
  publier seul une nouvelle date.
- Une option mal formée, une date absente, une valeur non numérique ou une tranche
  de moins de 28 éléments est signalée sous `Skipped eclipses`, exclue de la
  sortie et provoque un code de retour non nul. L'outil ne complète ni ne corrige
  silencieusement les sources.

La génération est idempotente sur le contenu astronomique : à sources identiques,
les dates, offsets, métadonnées de source et 28 éléments sont identiques, et les
fichiers de même nom sont remplacés. Elle n'est pas identique octet pour octet car
`generated_utc` est renouvelé à chaque exécution. `build-all` ne supprime pas
d'éventuels fichiers obsolètes déjà présents dans `data/eclipses/` ; seul son
`registry.json` définit les datasets chargeables.

### Utiliser et valider le moteur Python

Le point d'entrée utilisateur est `scripts/eclipse_calculator_py.py`. Il charge
uniquement une date déclarée dans `data/eclipses/registry.json`, calcule les
circonstances locales, puis produit le même document de configuration destiné au
trigger que le flux historique :

```bash
python3 scripts/eclipse_calculator_py.py \
  --lat 25.6872 --lon 32.6396 --alt 80 --tz 2 \
  --eclipse 2027-08-02 --output todayeclipse.json
```

Sans `--output`, le résultat est écrit sous
`data/eclipses/out/<date>_<latitude>_<longitude>.json`. `--tz` est le décalage
UTC total en heures, heure d'été comprise ; les champs `C1` à `C4` et `TMAX`
restent en UTC et leurs variantes `_local` appliquent ce décalage.

La procédure de non-régression est :

```bash
~/dev/eclipse-ai/.venv/bin/python -m pytest -q \
  tests/test_eclipse_dataset_builder.py \
  tests/test_eclipse_datasets.py \
  tests/test_eclipse_loader.py \
  tests/test_eclipse_observer.py \
  tests/test_eclipse_compute.py \
  tests/test_eclipse_calculator_py.py

ECLIPSE_DIFF_DATES=2026-08-12,2027-08-02 \
  ~/dev/eclipse-ai/.venv/bin/python -m pytest -q \
  tests/test_diff_jubier_vs_python.py

~/dev/eclipse-ai/.venv/bin/python -m pytest -q
```

Sans `ECLIPSE_DIFF_DATES`, le test différentiel couvre toutes les dates du registre,
à Louxor, Madrid et Sydney. La politique de tolérance par rapport au JS Jubier est
de `0,5 s` par contact (écart circulaire sur 24 h), `1e-6` pour la magnitude et le
rapport Lune/Soleil, et `0,05°` pour l'altitude de chaque contact. Le type d'éclipse
et la présence ou l'absence de chaque contact doivent être strictement identiques.
Le test est explicitement ignoré si Playwright ou un Chromium lançable manque ;
un tel skip ne constitue donc pas une validation différentielle réussie. Après les
tests automatisés, vérifier dans l'IHM qu'un JSON produit se charge et s'affiche
comme avant, sans changement de route, de champ ou de séquencement.


---

*Projet SolarEclipse — Raspberry Pi 3B — 2026/2027*

## 🛰️ Architecture GPS — v5.26

Le GPS n'est plus conçu comme un matériel codé en dur dans le backend. Les sources GPS sont derrière le contrat `GpsPlugin` :

```text
GPS Service (futur)
        │
    GpsPlugin
        ├── SerialNmeaGps   → dongle USB/TTL NMEA (BU-353N5, autre)
        └── GpsdPlugin      → gpsd
```

### Plugin `serial_nmea`

Configuration typique du GlobalSat BU-353N5 :

```json
{
  "plugin": "serial_nmea",
  "port": null,
  "vid": "067b",
  "pid": "2303",
  "baudrate": 4800,
  "timeout": 1.0
}
```

Le VID/PID identifie le matériel, mais le plugin reste générique : un autre dongle NMEA peut être utilisé avec un autre VID/PID, ou avec un port explicite.

Le plugin normalise les informations `position`, `heure UTC`, `altitude`, `satellites`, `HDOP` et vitesse. Il ne modifie pas l'heure système : la synchronisation système reste une responsabilité distincte.

### Plugin `gpsd`

Le plugin `gpsd` permet d'utiliser un GPS déjà exposé par `gpsd`, sans dépendre directement du port série.

Les deux plugins sont importables sans imposer la présence de leurs dépendances optionnelles (`pyserial` / module Python `gps`) tant que le plugin concerné n'est pas utilisé.

## Backend v6.0

La version 6.0 introduit un backend séparé de Flask : état/persistance, journalisation, acquisition GPS ponctuelle, validation et cycle de vie du trigger sont dans `backend/`.

### v6.1
La simulation backend est maintenant explicitement séparée du démarrage réel via `POST /api/trigger/simulate` (JSON optionnel `{"speed":60}`). Le mode simulation n'accède jamais à la caméra réelle.
