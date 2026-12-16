"""Taxi Tunisie Maps Engine : recherche de lieux multi-sources (Google Places, TomTom, OpenStreetMap, Overture, base interne).

Point d'entrée : `apps.geo.engine.search.search(...)`, appelé par `apps.geo.views.AutocompleteView`.
Chaque fournisseur est un connecteur indépendant (apps/geo/engine/providers/) ; le service central orchestre, normalise,
déduplique, classe et enregistre. Aucune clé n'est lue ici : tout passe par `settings` (.env).
"""
