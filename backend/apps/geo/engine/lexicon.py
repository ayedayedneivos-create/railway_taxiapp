"""Compréhension de l'intention d'une saisie (catégorie, rue, marque) — lexique multilingue AR / FR / EN, sans ville ni coordonnée codée.

Rôle : distinguer « بنك الزيتونة » (une banque, marque Zitouna) de « نهج الزيتون » (une rue) avant le classement.
- `detect(norm)` découpe la saisie : mots de catégorie (banque, pharmacie…), mots de voie (rue, نهج…), marque reconnue, « noyau » (le reste).
- `candidate_kind(...)` classe un lieu renvoyé par une source : `poi` (établissement) / `street` / `area` / `unknown`.
- Le lieu explicitement demandé (« … Tunis », « … المنستير ») n'est PAS reconnu par une liste de villes : le classement le déduit des
  adresses réellement renvoyées par les sources (voir ranking.locality_match). Aucune ville n'est donc figée dans le code.

Les tables ci-dessous sont des données d'alias (extensibles) et non de la logique ; toutes les formes sont passées par `text.normalize`.
"""
from dataclasses import dataclass, field
from typing import Optional

from apps.geo.engine import text as T


def _n(words):
    return tuple(dict.fromkeys(T.normalize(w) for w in words if T.normalize(w)))


# catégorie → (synonymes de saisie AR/FR/EN, mots-clés présents dans la catégorie renvoyée par les sources, balise OSM)
CATEGORIES = {
    "bank": {
        "words": _n(["bank", "banque", "banc", "بنك", "مصرف", "agence bancaire", "atm", "dab", "guichet", "بنوك"]),
        "tags": ("bank", "atm", "financ", "banque"),
        "osm": ('"amenity"="bank"',),
    },
    "pharmacy": {
        "words": _n(["pharmacie", "pharmacies", "pharmacy", "pharmacien", "صيدلية", "صيدليات"]),
        "tags": ("pharmac", "drugstore", "chemist"),
        "osm": ('"amenity"="pharmacy"',),
    },
    "restaurant": {
        "words": _n(["restaurant", "resto", "مطعم", "fast food", "fastfood", "pizzeria", "snack", "مطاعم"]),
        "tags": ("restaurant", "fast_food", "food", "pizza", "snack"),
        "osm": ('"amenity"~"^(restaurant|fast_food)$"',),
    },
    "cafe": {
        "words": _n(["cafe", "café", "coffee", "مقهى", "قهوة"]),
        "tags": ("cafe", "coffee", "bar", "pub"),
        "osm": ('"amenity"="cafe"',),
    },
    "hotel": {
        "words": _n(["hotel", "hôtel", "فندق", "résidence", "residence", "auberge"]),
        "tags": ("hotel", "motel", "lodging", "guest_house", "hostel", "resort"),
        "osm": ('"tourism"~"^(hotel|motel|guest_house|hostel|resort)$"',),
    },
    "fuel": {
        "words": _n(["station service", "station essence", "essence", "carburant", "petrol", "gas station", "fuel", "محطة بنزين", "بنزين"]),
        "tags": ("fuel", "petrol", "gas_station", "gas station"),
        "osm": ('"amenity"="fuel"',),
    },
    "station": {   # « station » / « محطة » seuls : essence OU transport
        "words": _n(["station", "محطة", "محطه"]),
        "tags": ("fuel", "petrol", "gas", "station", "railway", "bus", "tram", "metro", "transit", "public_transport"),
        "osm": ('"amenity"~"^(fuel|bus_station)$"', '"railway"="station"'),
    },
    "hospital": {
        "words": _n(["hopital", "hôpital", "hospital", "مستشفى", "clinique", "clinic", "عيادة", "polyclinique", "dispensaire", "مستوصف"]),
        "tags": ("hospital", "clinic", "health", "doctor", "medical"),
        "osm": ('"amenity"~"^(hospital|clinic)$"', '"healthcare"'),
    },
    "supermarket": {
        "words": _n(["supermarche", "supermarché", "supermarket", "سوبرماركت", "مغازة", "hypermarche", "mall", "centre commercial"]),
        "tags": ("supermarket", "market", "shop", "mall", "grocery", "retail"),
        "osm": ('"shop"~"^(supermarket|mall|convenience)$"',),
    },
    "school": {
        "words": _n(["ecole", "école", "school", "مدرسة", "lycee", "lycée", "collège", "college", "معهد"]),
        "tags": ("school", "college", "education"),
        "osm": ('"amenity"~"^(school|college)$"',),
    },
    "university": {
        "words": _n(["universite", "université", "university", "جامعة", "faculte", "faculté", "كلية"]),
        "tags": ("university", "college", "education", "school"),
        "osm": ('"amenity"="university"',),
    },
    "mosque": {
        "words": _n(["mosquee", "mosquée", "mosque", "جامع", "مسجد"]),
        "tags": ("mosque", "worship", "religious", "place_of_worship"),
        "osm": ('"amenity"="place_of_worship"',),
    },
    "airport": {
        "words": _n(["aeroport", "aéroport", "airport", "مطار"]),
        "tags": ("airport", "aerodrome", "aeroway"),
        "osm": ('"aeroway"="aerodrome"',),
    },
    "post": {
        "words": _n(["poste", "post office", "بريد", "la poste"]),
        "tags": ("post",),
        "osm": ('"amenity"="post_office"',),
    },
    "police": {
        "words": _n(["police", "garde nationale", "شرطة", "حرس"]),
        "tags": ("police", "gendarm"),
        "osm": ('"amenity"="police"',),
    },
    "company": {
        "words": _n([
            "entreprise", "societe", "société", "usine", "fabrique", "manufacture", "zone industrielle",
            "company", "factory", "industrial", "corporate", "office",
            "شركة", "شركه", "مصنع", "معمل", "مؤسسة", "منطقة صناعية",
        ]),
        "tags": ("company", "corporate", "office", "industrial", "factory", "manufactur", "business", "works"),
        "osm": ('"office"', '"industrial"', '"man_made"="works"'),
    },
    "shop": {
        "words": _n(["magasin", "boutique", "commerce", "shop", "store", "متجر", "محل", "محلات"]),
        "tags": ("shop", "store", "retail", "boutique", "commerce"),
        "osm": ('"shop"',),
    },
    "public_service": {
        "words": _n([
            "mairie", "municipalite", "municipalité", "commune", "tribunal", "delegation", "délégation",
            "administration", "recette des finances", "cnam", "cnss", "steg", "sonede",
            "municipality", "city hall", "townhall", "court", "public service",
            "بلدية", "معتمدية", "محكمة", "ادارة", "إدارة", "قباضة",
        ]),
        "tags": ("townhall", "government", "courthouse", "public", "municipality", "civic", "administration", "local_government_office"),
        "osm": ('"amenity"~"^(townhall|courthouse|public_building)$"', '"office"="government"'),
    },
    "landmark": {
        "words": _n([
            "gare", "port", "marina", "stade", "musee", "musée", "ribat", "plage", "corniche", "parc",
            "stadium", "museum", "beach", "harbor", "landmark", "monument",
            "ميناء", "ملعب", "متحف", "رباط", "شاطئ", "كورنيش", "حديقة",
        ]),
        "tags": ("stadium", "museum", "marina", "harbour", "beach", "park", "attraction", "monument", "historic", "landmark", "station"),
        "osm": ('"tourism"~"^(attraction|museum)$"', '"historic"', '"leisure"~"^(stadium|marina|park)$"'),
    },
}

SUBTYPES = {
    "night_duty": {
        "category": "pharmacy",
        "phrases": _n([
            "de garde", "de nuit", "garde", "nuit", "garde nuit",
            "حراسة", "للحراسة", "ليلية", "مناوبة", "مناوبه", "ليلي",
            "night duty", "on duty", "24h", "24 7",
        ]),
        "cand_tags": _n(["garde", "nuit", "حراسة", "ليلية", "مناوبة", "24h", "24/7", "night"]),
    },
}

# Expressions d'ouverture immédiate : ne doivent JAMAIS être activées par « Pharmacie de nuit » / « صيدلية حراسة ».
OPEN_NOW_PHRASES = _n([
    "open now", "currently open", "open today", "open",
    "ouvert maintenant", "ouverte maintenant", "ouvert actuellement", "ouvert", "ouverte",
    "مفتوح الان", "مفتوحة الان", "مفتوح الآن", "مفتوحة الآن", "مفتوح حاليا", "مفتوحة حاليا", "مفتوح", "مفتوحة",
])
_MULTIWORD_OPEN_PHRASES = tuple(p for p in OPEN_NOW_PHRASES if " " in p)

# Pays explicitement nommés dans la saisie (sans inclure « tunis »/« تونس » qui désignent souvent la ville).
EXPLICIT_COUNTRIES = {
    **{k: "TN" for k in _n(["tunisie", "tunisia", "الجمهورية التونسية"])},
    **{k: "FR" for k in _n(["france", "فرنسا"])},
    **{k: "IT" for k in _n(["italie", "italy", "ايطاليا"])},
    **{k: "ES" for k in _n(["espagne", "spain", "اسبانيا"])},
    **{k: "DE" for k in _n(["allemagne", "germany", "المانيا"])},
    **{k: "GB" for k in _n(["uk", "angleterre", "england", "britain", "royaume uni", "بريطانيا"])},
    **{k: "TR" for k in _n(["turquie", "turkey", "تركيا"])},
    **{k: "MA" for k in _n(["maroc", "morocco", "المغرب"])},
    **{k: "DZ" for k in _n(["algerie", "algérie", "algeria", "الجزائر"])},
    **{k: "LY" for k in _n(["libye", "libya", "ليبيا"])},
    **{k: "EG" for k in _n(["egypte", "egypt", "مصر"])},
    **{k: "AE" for k in _n(["emirats", "émirats", "uae", "الامارات"])},
    **{k: "SA" for k in _n(["arabie saoudite", "saudi arabia", "السعودية"])},
    **{k: "QA" for k in _n(["qatar", "قطر"])},
    **{k: "US" for k in _n(["usa", "etats unis", "états unis", "united states", "امريكا"])},
    **{k: "CA" for k in _n(["canada", "كندا"])},
    **{k: "BE" for k in _n(["belgique", "belgium", "بلجيكا"])},
    **{k: "CH" for k in _n(["suisse", "switzerland", "سويسرا"])},
}
_COUNTRY_PHRASES = [(tuple(k.split()), code) for k, code in EXPLICIT_COUNTRIES.items()]

# Mots désignant un quartier / une ville (classification fine sans bloquer les noms propres).
NEIGHBORHOOD_WORDS = frozenset(_n(["quartier", "cite", "cité", "lotissement", "residence", "hay", "حي", "منطقة"]))
CITY_WORDS = frozenset(_n(["ville", "centre ville", "gouvernorat", "city", "downtown", "مدينة", "وسط المدينة", "ولاية"]))

# Mots désignant une voie : la saisie vise une rue (ou un lieu-dit) et non un établissement.
STREET_WORDS = frozenset(_n(["rue", "avenue", "av", "boulevard", "bd", "route", "impasse", "street", "road", "نهج", "شارع", "زنقة", "طريق", "حي", "cite", "cité"]))
# Mots d'accompagnement sans valeur discriminante dans un nom d'établissement.
FILLER_WORDS = frozenset(_n(["agence", "agency", "branch", "succursale", "وكالة", "فرع", "de", "du", "des", "la", "le", "les", "el", "al", "ال", "in", "at", "à", "a"]))

# Marques : clé canonique → variantes (graphies AR / FR / EN, simples ou composées). Deux noms qui partagent une clé désignent la même marque ;
# « الزيتون » (olivier / نهج الزيتون) et « الأمانة » (نهج الأمانة) ne sont volontairement PAS des variantes de « الزيتونة » ni « الأمان ».
BRANDS = {
    "zitouna": _n(["zitouna", "zeitouna", "zaitouna", "zaytouna", "ezzitouna", "ez-zitouna", "الزيتونة", "زيتونة", "الزيتونه", "زيتونه"]),
    "biat": _n(["biat", "بياط", "بيات", "banque internationale arabe de tunisie"]),
    "amen": _n(["amen", "الأمان", "الامان", "امان", "أمان"]),
    "attijari": _n(["attijari", "attijariwafa", "التجاري", "التجارى", "تجاري"]),
    "stb": _n(["stb", "الشركة التونسية للبنك", "societe tunisienne de banque"]),
    "bna": _n(["bna", "البنك الوطني الفلاحي", "banque nationale agricole"]),
    "uib": _n(["uib", "الاتحاد الدولي للبنوك"]),
    "atb": _n(["atb", "arab tunisian bank", "البنك العربي لتونس"]),
    "ubci": _n(["ubci"]),
    "bh": _n(["bh", "بنك الإسكان", "بنك الاسكان", "banque de l habitat"]),
    "qnb": _n(["qnb"]),
    "wifak": _n(["wifak", "الوفاق", "وفاق"]),
    "albaraka": _n(["al baraka", "albaraka", "البركة", "بركة"]),
    "bt": _n(["bt", "banque de tunisie", "بنك تونس"]),
    "bte": _n(["bte"]),
    "btk": _n(["btk"]),
    "btl": _n(["btl"]),
    "bfpme": _n(["bfpme"]),
    "abc": _n(["abc"]),
    "tsb": _n(["tsb"]),
    "total": _n(["total", "totalenergies", "طوطال", "توتال"]),
    "shell": _n(["shell", "شيل", "vivo energy"]),
    "agil": _n(["agil", "agil energy", "عجيل"]),
    "oilibya": _n(["oilibya", "ola energy", "اوليبيا", "أوليبيا"]),
    "carrefour": _n(["carrefour", "كارفور"]),
    "monoprix": _n(["monoprix", "مونوبري"]),
    "aziza": _n(["aziza", "عزيزة"]),
}
BRAND_DOMAINS = {
    **{k: "bank" for k in (
        "zitouna", "biat", "amen", "attijari", "stb", "bna", "uib", "atb", "ubci",
        "bh", "qnb", "wifak", "albaraka", "bt", "bte", "btk", "btl", "bfpme", "abc", "tsb",
    )},
    "total": "fuel",
    "shell": "fuel",
    "agil": "fuel",
    "oilibya": "fuel",
    "carrefour": "supermarket",
    "monoprix": "supermarket",
    "aziza": "supermarket",
}
_INSURANCE_GROUP = _n(["insurance", "assurance", "assurances", "تامين", "التامين", "لتامين"])
CONFLICTING_BUSINESS_KEYWORDS = {
    "bank": _n([
        *_INSURANCE_GROUP,
        "immobilier", "immo", "realestate", "real estate",
        "leasing", "sicar", "bourse", "invest", "investissement",
        "service auto", "auto service", "garage", "mecanique", "location voiture",
        "universite", "ecole", "cafe", "restaurant", "hotel", "pharmacie",
    ]),
    "fuel": _n(["louage", "train", "metro", "sncft"]),
}
_VARIANT_TO_BRAND = {v: k for k, vs in BRANDS.items() for v in vs if " " not in v}
_PHRASE_BRANDS = [(tuple(v.split()), k) for k, vs in BRANDS.items() for v in vs if " " in v]

_NON_POI_TAGS = ("street", "route", "highway", "residential", "road", "address", "street_address", "intersection", "area", "locality",
                 "political", "neighborhood", "neighbourhood", "sublocality", "administrative", "geography", "place:", "boundary",
                 "suburb", "village", "town", "city", "district", "postal_code")


@dataclass
class QueryIntent:
    category: Optional[str] = None          # clé de CATEGORIES ou None
    street: bool = False                     # la saisie contient un mot de voie (hors catégorie explicite)
    query_type: str = "ambiguous"            # business | poi | address | street | neighborhood | city | landmark | ambiguous
    core_tokens: list = field(default_factory=list)   # mots restants (marque, nom propre, lieu éventuel)
    brands: dict = field(default_factory=dict)        # {token: clé de marque}
    subtypes: tuple = ()                              # sous-types détectés (ex. ("night_duty",))
    open_now: bool = False                            # uniquement pour ouverture immédiate (« open now », « ouvert maintenant »…)
    explicit_country: Optional[str] = None            # code ISO-2 si un pays est explicitement nommé dans la saisie
    provider_query: str = ""                          # requête nettoyée pour les APIs (sans « open now » etc.)
    domain_conflict_words: tuple = ()                 # mots-clés de conflit demandés explicitement par l'utilisateur (ex. « assurance »)

    @property
    def core_norm(self) -> str:
        return " ".join(self.core_tokens)


def _find_phrase(tokens: list, phrase: tuple) -> int:
    n = len(phrase)
    for i in range(len(tokens) - n + 1):
        if tuple(tokens[i:i + n]) == phrase:
            return i
    return -1


def _strip_article(tok: str) -> str:
    return tok[2:] if tok.startswith("ال") and len(tok) > 3 else tok


def brand_of(token: str) -> Optional[str]:
    """Clé de marque d'un mot normalisé (avec ou sans article arabe), sinon None."""
    return _VARIANT_TO_BRAND.get(token) or _VARIANT_TO_BRAND.get(_strip_article(token))


def brands_in_text(norm: str) -> set:
    """Clés de marques reconnues dans un nom ou une saisie normalisés (variantes simples et composées)."""
    toks = T.tokens(norm)
    found = {b for t in toks for b in (brand_of(t),) if b}
    for ph, key in _PHRASE_BRANDS:
        if _find_phrase(toks, ph) >= 0:
            found.add(key)
    return found


def detect(norm: str, raw_text: str = "") -> QueryIntent:
    """Analyse une saisie déjà normalisée (`text.normalize`) sans jamais inventer de coordonnée ni forcer open_now à tort."""
    tokens = T.tokens(norm)
    used = [False] * len(tokens)
    open_mask = [False] * len(tokens)
    category = None
    best_len = 0
    best_span = (0, 0)
    for key, spec in CATEGORIES.items():
        for w in spec["words"]:
            ph = tuple(w.split())
            if not ph:
                continue
            i = _find_phrase(tokens, ph)
            if i >= 0 and len(ph) > best_len and not (key == "station" and category == "fuel"):
                category, best_len = key, len(ph)
                best_span = (i, len(ph))
    if category is not None:
        i, n = best_span
        for j in range(i, i + n):
            used[j] = True
        # les autres occurrences de synonymes de la même catégorie (« bank banque ») sont aussi neutralisées
        for w in CATEGORIES[category]["words"]:
            ph = tuple(w.split())
            k = _find_phrase(tokens, ph) if ph else -1
            if k >= 0:
                for j in range(k, k + len(ph)):
                    used[j] = True

    # Sous-types (ex. « Pharmacie de nuit » / « صيدلية حراسة » → subtypes=('night_duty',), open_now=False)
    subtypes = []
    for sub_key, spec in SUBTYPES.items():
        if spec.get("category") and spec["category"] != category:
            continue
        for phrase in sorted(spec["phrases"], key=lambda s: len(s.split()), reverse=True):
            ph = tuple(phrase.split())
            start = 0
            while start <= len(tokens) - len(ph):
                idx = _find_phrase(tokens[start:], ph)
                if idx < 0:
                    break
                pos = start + idx
                for j in range(pos, pos + len(ph)):
                    used[j] = True
                if sub_key not in subtypes:
                    subtypes.append(sub_key)
                start = pos + len(ph)

    # Ouverture immédiate explicite uniquement (« open now », « ouvert maintenant », « مفتوح الان »...)
    open_now = False
    open_candidates = sorted(OPEN_NOW_PHRASES, key=lambda s: len(s.split()), reverse=True)
    for phrase in open_candidates:
        ph = tuple(phrase.split())
        if len(ph) == 1 and category is None:
            continue
        start = 0
        while start <= len(tokens) - len(ph):
            idx = _find_phrase(tokens[start:], ph)
            if idx < 0:
                break
            pos = start + idx
            # Ne pas consommer un mot déjà rattaché au nom de catégorie ou au sous-type « night_duty »
            if not any(used[j] for j in range(pos, pos + len(ph))):
                for j in range(pos, pos + len(ph)):
                    used[j] = True
                    open_mask[j] = True
                open_now = True
            start = pos + len(ph)

    explicit_country = None
    for ph, code in sorted(_COUNTRY_PHRASES, key=lambda item: len(item[0]), reverse=True):
        if _find_phrase(tokens, ph) >= 0:
            explicit_country = code
            break

    core = []
    brands = {}
    for t, u in zip(tokens, used):
        if u or t in FILLER_WORDS or t in STREET_WORDS:
            continue
        core.append(t)
        b = brand_of(t)
        if b:
            brands[t] = b
    for ph, key in _PHRASE_BRANDS:
        if _find_phrase(tokens, ph) >= 0 and key not in brands.values():
            for t in ph:
                if t in core:
                    brands[t] = key

    street = any(t in STREET_WORDS for t in tokens) and category is None and not brands

    conflict_words = []
    all_conflicts = {w for ws in CONFLICTING_BUSINESS_KEYWORDS.values() for w in ws}
    for kw in sorted(all_conflicts, key=lambda s: len(s.split()), reverse=True):
        ph = tuple(kw.split())
        if ph and _find_phrase(tokens, ph) >= 0:
            conflict_words.append(kw)

    if any(open_mask):
        provider_query = " ".join(t for t, om in zip(tokens, open_mask) if not om) or norm
    else:
        provider_query = " ".join((raw_text or "").split()) or norm

    # Classification explicite du type de requête (sans jamais supprimer l'accès aux autres sources pour les requêtes ambiguës).
    has_digit_tok = any(any(ch.isdigit() for ch in t) for t in tokens)
    if category == "landmark":
        query_type = "landmark"
    elif category in ("company", "shop", "bank", "pharmacy", "restaurant", "cafe", "hotel", "fuel") or brands:
        query_type = "business"
    elif category is not None:
        query_type = "poi"
    elif street:
        if any(t in NEIGHBORHOOD_WORDS for t in tokens) and not any(t in (STREET_WORDS - NEIGHBORHOOD_WORDS) for t in tokens):
            query_type = "neighborhood"
        elif has_digit_tok:
            query_type = "address"
        else:
            query_type = "street"
    elif any(t in CITY_WORDS for t in tokens) or (explicit_country and not core):
        query_type = "city"
    elif any(t in NEIGHBORHOOD_WORDS for t in tokens):
        query_type = "neighborhood"
    elif has_digit_tok and len(tokens) <= 3 and any(t[:1].isalpha() and any(c.isdigit() for c in t) for t in tokens):
        query_type = "address"
    else:
        query_type = "ambiguous"

    return QueryIntent(
        category=category,
        street=street,
        query_type=query_type,
        core_tokens=core,
        brands=brands,
        subtypes=tuple(subtypes),
        open_now=open_now,
        explicit_country=explicit_country,
        provider_query=provider_query,
        domain_conflict_words=tuple(conflict_words),
    )


def category_matches(category_key: Optional[str], cand_category: Optional[str]) -> bool:
    if not category_key or not cand_category:
        return False
    low = cand_category.lower()
    if category_key == "bank" and any(x in low for x in ("insur", "assur", "leasing", "auto", "car_repair")) and not any(
        b in low for b in ("bank", "banque", "atm")
    ):
        return False
    return any(tag in low for tag in CATEGORIES[category_key]["tags"])


def target_domains(intent: QueryIntent) -> set:
    """Domaines métiers attendus par la requête (catégorie explicite ou domaine d'une marque reconnue)."""
    domains = set()
    if intent.category:
        domains.add(intent.category)
    for b in intent.brands.values():
        dom = BRAND_DOMAINS.get(b)
        if dom:
            domains.add(dom)
    return domains


def entity_domain_conflict(intent: QueryIntent, cand_name_norm: str, cand_category: Optional[str] = None) -> bool:
    """True si le candidat appartient manifestement à une autre activité que la marque/catégorie demandée
    (ex. « BIAT Insurance » ou « Amen Service Auto » pour « BIAT » / « Amen Bank »), sauf si l'utilisateur l'a demandé."""
    doms = target_domains(intent)
    if not doms:
        return False
    req_conflicts = intent.domain_conflict_words or ()
    req_ins = any(w in _INSURANCE_GROUP for w in req_conflicts)
    cand_toks = T.tokens(cand_name_norm)
    cat_low = (cand_category or "").lower()
    for dom in doms:
        for kw in CONFLICTING_BUSINESS_KEYWORDS.get(dom, ()):
            if req_ins and kw in _INSURANCE_GROUP:
                continue
            if any(dw == kw or (len(dw) >= 5 and len(kw) >= 5 and dw[:5] == kw[:5]) for dw in req_conflicts):
                continue
            ph = tuple(kw.split())
            if _find_phrase(cand_toks, ph) >= 0:
                return True
            if " " not in kw and len(kw) >= 5 and kw in cat_low:
                return True
    return False


def candidate_kind(category: Optional[str], name_norm: str = "") -> str:
    """`poi` / `street` / `area` / `unknown` d'après la catégorie fournie par la source (sinon d'après le mot de voie du nom)."""
    low = (category or "").lower()
    if low:
        if any(k in low for k in ("street", "route", "highway", "road", "intersection")) and "station" not in low:
            return "street"
        if any(k in low for k in _NON_POI_TAGS):
            # « address » (TomTom/Google) = adresse postale, assimilée à une voie ; le reste = zone administrative
            return "street" if "address" in low else "area"
        return "poi"
    first = (T.tokens(name_norm) or [""])[0]
    if first in STREET_WORDS:
        return "street"
    return "unknown"


def brand_variants(key: str) -> tuple:
    return BRANDS.get(key, ())


def brand_short_variants(key: str) -> tuple:
    """Variantes de marque courtes (1 mot) utilisables dans les filtres Overpass / préfixes MongoDB."""
    return tuple(v for v in BRANDS.get(key, ()) if " " not in v)


_BRAND_LATIN = {
    "biat": "BIAT", "zitouna": "Banque Zitouna", "amen": "Amen Bank", "attijari": "Attijari Bank",
    "stb": "STB", "bna": "BNA", "uib": "UIB", "atb": "ATB", "ubci": "UBCI", "bh": "BH Bank",
    "qnb": "QNB", "wifak": "Wifak Bank", "albaraka": "Al Baraka Bank", "bt": "Banque de Tunisie",
    "bte": "BTE", "btk": "BTK", "btl": "BTL", "bfpme": "BFPME", "abc": "ABC Bank", "tsb": "TSB",
    "total": "TotalEnergies", "shell": "Shell", "agil": "Agil", "oilibya": "Ola Energy",
    "carrefour": "Carrefour", "monoprix": "Monoprix", "aziza": "Aziza",
}
_CATEGORY_FR_FALLBACK = {
    "bank": "banque", "pharmacy": "pharmacie", "restaurant": "restaurant", "cafe": "cafe",
    "hotel": "hotel", "fuel": "station service", "station": "station", "hospital": "hopital",
    "supermarket": "supermarche", "school": "ecole", "university": "universite",
    "mosque": "mosquee", "airport": "aeroport", "post": "poste", "police": "police",
    "company": "entreprise", "shop": "magasin", "public_service": "municipalite", "landmark": "gare",
}


def latin_brand_query(intent: QueryIntent) -> Optional[str]:
    """Requête latine équivalente pour une marque saisie en arabe (ex. « بنك بياط » → « BIAT bank », « بنك الأمان المنستير » → « Amen Bank المنستير »).
    Utilisée en repli lorsqu'une requête arabe sur une marque connue manque de résultats locaux."""
    if not intent.brands:
        return None
    parts = []
    seen_brands = set()
    for t in intent.core_tokens:
        b = intent.brands.get(t)
        if b:
            if b not in seen_brands:
                seen_brands.add(b)
                parts.append(_BRAND_LATIN.get(b, b))
        else:
            parts.append(t)
    if intent.category == "bank" and not any("bank" in p.lower() or "banque" in p.lower() for p in parts):
        parts.append("bank")
    elif intent.category == "fuel" and not any("station" in p.lower() or "total" in p.lower() or "shell" in p.lower() for p in parts):
        parts.append("station")
    return " ".join(parts) if parts else None


def complementary_queries(q) -> list:
    """Requêtes complémentaires locales (R2) pour récupérer les POIs indexés en latin/français quand la passe R1 échoue localement."""
    it = q.intent
    out = []
    seen = {q.norm, T.normalize(getattr(it, "provider_query", "") or "")}

    def _add(txt: Optional[str]):
        if not txt:
            return
        n = T.normalize(txt)
        if n and n not in seen:
            seen.add(n)
            out.append(txt.strip())

    if q.lang == "ar" and it.brands:
        _add(latin_brand_query(it))
        # Aussi la forme marque seule sans mot de catégorie redondant (ex. « Amen Bank », « Banque Zitouna »)
        for b in dict.fromkeys(it.brands.values()):
            if b in _BRAND_LATIN:
                _add(_BRAND_LATIN[b])

    non_brand_loc = " ".join(t for t in it.core_tokens if t not in it.brands)
    suffix = f" {non_brand_loc}" if non_brand_loc else ""
    if it.category == "pharmacy" and "night_duty" in getattr(it, "subtypes", ()):
        _add(f"pharmacie de garde{suffix}")
        _add(f"pharmacie{suffix}")
    elif q.lang == "ar" and it.category in _CATEGORY_FR_FALLBACK and not it.brands:
        _add(f"{_CATEGORY_FR_FALLBACK[it.category]}{suffix}")

    return out


def osm_filters(category_key: Optional[str]) -> tuple:
    return CATEGORIES[category_key]["osm"] if category_key else ()
