> **0.2.0 update:** see [CHANGELOG-0.2.0.md](CHANGELOG-0.2.0.md) for changed behavior and limitations. Original usage notes below may describe 0.1.0.

# SonyRemoteLab 0.1.0 — prototype expérimental

Laboratoire CLI autonome C++17 pour Sony Camera Remote SDK. Aucun changement de SolarTrigger, de son service ou de libgphoto2. Le SDK propriétaire n'est pas redistribué. Le backend natif utilise directement l'API C++ ; le simulateur est une cible distincte.

## Installation sur trigger1

SDK 2.02.00 déjà extrait dans `~/dev/sony-sdk/SimpleCli`, CMake, GCC/G++, Python 3 et dépendances Sony installés. Quitter les exemples Sony et s'assurer qu'aucun autre logiciel ne pilote le boîtier. Recharger la batterie. Ne pas utiliser pendant une éclipse réelle.

```bash
cd ~/dev
unzip SonyRemoteLab-v0.1.0.zip
cd sony-remote-lab
./build.sh
./run.sh
```

La compilation ARM64 native est **à vérifier** : les binaires et en-têtes propriétaires 2.02.00 ne sont pas présents dans l'environnement de création. Le backend natif est écrit mais non compilé ni testé sur matériel. En cas d'erreur, conserver la sortie de compilation complète. Le script ne télécharge rien, ne nécessite pas sudo et ne démarre aucun service. `JOBS=2 ./build.sh` autorise deux tâches de compilation. `SONY_SDK_ROOT=/chemin ./build.sh` change le chemin du SDK.

Simulation sans SDK : `./build.sh mock && ./run.sh mock`. Elle vérifie la logique applicative, pas les performances Sony. Les sessions simulées utilisent des identifiants distincts ; les logs sont enregistrés dans le même répertoire privé.

## Première utilisation

Dans le CLI : `help`, `discover`, `connect INDEX` (choisir le bon boîtier), `info`, `caps`, `caps ShutterSpeed`, `get IsoSensitivity`. Le mot de passe Wi-Fi est saisi sans affichage. Vérifier l'empreinte auprès d'une source indépendante, pas uniquement la valeur présentée dans le terminal. Mémorisation facultative dans un fichier local en clair, permissions 0600, répertoire 0700 ; ne pas partager ces fichiers. `forget INDEX` permet d'oublier les identifiants. Le prototype exige une authentification SSH pour les appareils non USB ; les anciens modèles réseau sans SSH ne sont pas encore pris en charge.

### Paramètres et capture

`set IsoSensitivity 100`, `set ShutterSpeed 65661` (1/125 s), `caps FNumber`, `set FNumber 560` (f/5,6 si disponible), `caps ShutterType`, `set ShutterType 3` (électronique si supporté). Les écritures numériques sont limitées à une liste de propriétés autorisées ; la disponibilité et la relecture sont contrôlées. `single`, `bracket 3`, `bracket 5`, `bracket 9`. Le backend prépare MF, RAW, carte seule et le mode de déclenchement adapté. Brackets natifs 3/5/9 à 1 EV uniquement dans cette version. Les réglages sont modifiés et ne sont pas restaurés automatiquement. Vérifier les fichiers RAW et EXIF sur la carte.

### Horloge

Vérifier préalablement `date -u`, `date` et la source de synchronisation système (p. ex. GPS ou `timedatectl status`). `clock` affiche UTC ; `caps DateTime_Settings` vérifie la propriété ; `sync-clock` envoie l'époque Unix en secondes et attend le résultat SDK. La propriété classique est write-only ; vérifier manuellement l'heure du boîtier et les EXIF. `zone` / `sync-zone +0200 0` utilisent les API dédiées si le boîtier annonce `AreaTimeZoneSettingVersion`. Le second argument représente l'heure d'été (hypothèse +1 h). Exemple +0200 0 = UTC+2 sans DST, pas une zone géographique ni une règle DST automatique. Les API timezone et leur interprétation des callbacks restent expérimentales. Aucune synchronisation automatique.

### Caractérisation

`bench-set IsoSensitivity 100 200 10` : alternance et latence de relecture. `bench 1 10` : dix captures simples. `bench 9 10 30` : dix brackets de neuf, timeout 30 s. `characterize 1` : 27 images (1+3+5+9 courtes, 9 longues), alternance ISO et vitesse. `validate` : scénario autonome de 21 images (1+3+5+3+9), distinct de la validation de production SolarTrigger. Chaque échec arrête la séquence. `multi 3` : capture concurrente sur toutes les sessions connectées ; non qualifiée matériellement, aucune garantie de synchronisation des obturateurs. `watch 60` : observation de la reconnexion SDK en débranchant/rebranchant volontairement hors capture. `recover` exige acquittement explicite et contrôle de l'état inactif ; pas de répétition automatique d'une capture incertaine.

### Mesures et sécurité

Horloge monotone pour les durées, UTC pour les logs. Retour de l'appel API, premier/dernier callback et état prêt observé : ce ne sont pas des mesures de l'instant physique d'exposition. L'état prêt inclut une fenêtre de silence intentionnelle ; le polling et la journalisation ajoutent du délai. Les résultats statistiques ne portent que sur les séquences réussies. Les échecs restent journalisés. Les callbacks sont comptés mais leur correspondance exacte avec les fichiers reste à qualifier. Le stockage est limité au slot 1 ; certains modèles peuvent ne pas exposer toutes les propriétés nécessaires, auquel cas le laboratoire refuse de capturer. Les délais SDK internes peuvent dépasser le timeout de la boucle applicative.

Logs persistants et CSV sous `~/.sony-remote-lab/`, commande `logs`. Marqueur de capture en attente, écrit avant déclenchement et supprimé après succès événementiel : une capture incertaine bloque les suivantes, même après redémarrage pour le même identifiant de session appareil/transport. Le verrou de processus empêche deux instances de ce CLI, mais pas un autre logiciel ni un autre utilisateur. En cas de changement de transport USB/Wi-Fi, vérifier physiquement l'état du boîtier avant de reprendre. Le relâchement est tenté en cas d'erreur, sans garantie si le réseau est coupé. Les identifiants d'appareil et horodatages figurent dans les logs ; ne pas les publier sans vérification.

## Architecture et limites

`lab.hpp/.cpp` : contrat caméra, propriétés, captures, statistiques, logs ; `controller.hpp/.cpp` : orchestration, sessions, scénarios, récupération ; `sony.cpp` : adaptateur SDK natif ; `mock.cpp` : simulateur ; `main.cpp` : terminal de commande et affichage ; `gen_properties.py` : noms de propriétés générés depuis les en-têtes SDK installés. Aucun état métier critique dans le CLI. Pas encore d'IPC Python, d'IHM web, de comparaison libgphoto2 intégrée ni de qualification temps réel. L'export CSV sert de base pour comparer USB et Wi-Fi. Une reconnexion n'autorise pas automatiquement la reprise des captures. Les tests locaux ne valident pas les signatures ABI du SDK ni les capacités matérielles.
