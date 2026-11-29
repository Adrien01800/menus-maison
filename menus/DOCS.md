# Menus de la maison

Ouvrez « Menus » dans la barre latérale de Home Assistant.

## Réglages
- **gemini_api_key** : clé Google AI Studio, pour lire une recette depuis un lien, un texte ou une photo.
- **gemini_model** : modèle Gemini utilisé (par défaut gemini-2.5-flash).
- **liste_courses** : liste de courses Home Assistant où partent les articles.

Les données (recettes, menu, choix de magasins) restent sur le Raspberry, dans le dossier du module, et sont comprises dans les sauvegardes Home Assistant.

## Semaines

Les flèches ‹ › à côté du titre font passer d'une semaine à l'autre. Chaque semaine garde son propre menu : on peut préparer la semaine suivante sans toucher à celle en cours. Le jour en cours est encadré et marqué « Aujourd'hui ». Les menus de plus de 12 semaines sont effacés automatiquement.

## Invités

Sous chaque plat, les boutons − et + changent le nombre de personnes pour ce repas (3 par défaut). Les quantités de la liste de courses suivent : grammes et centilitres au prorata, pièces arrondies au-dessus.
