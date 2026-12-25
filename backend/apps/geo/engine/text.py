"""Normalisation et similarité de noms de lieux (arabe, français, anglais, translittérations).

Principes : on ne TRANSFORME jamais le nom affiché ; la normalisation ne sert qu'à comparer et à indexer.
- minuscules, accents retirés, ponctuation → espace, chiffres arabes-indiens → ASCII ;
- arabe : diacritiques et tatwil retirés, variantes d'alif/ya/ta marbuta unifiées ;
- « squelette consonantique » : clé phonétique grossière qui rapproche « المنستير » de « Monastir » (rappel, score plus faible).
"""
import difflib
import re
import unicodedata

_AR_DIAC = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_AR_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ؤ": "و", "ة": "ه", "ک": "ك", "ی": "ي", "گ": "ك"})
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_PUNCT = re.compile(r"[^\w\s]|_", re.UNICODE)
_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
# Mots vides (articles/prépositions) : ignorés pour l'indexation si le nom a d'autres mots.
STOPWORDS = frozenset({"de", "du", "des", "la", "le", "les", "l", "d", "et", "au", "aux", "the", "of", "el", "al", "ال"})

_AR_SKEL = {
    "ا": "", "و": "", "ي": "", "ء": "", "ع": "", "ح": "", "ه": "",
    "ب": "b", "ت": "t", "ث": "t", "ج": "j", "خ": "x", "د": "d", "ذ": "d", "ر": "r", "ز": "s", "س": "s", "ش": "s", "ص": "s",
    "ض": "d", "ط": "t", "ظ": "d", "غ": "g", "ف": "f", "ق": "k", "ك": "k", "ل": "l", "م": "m", "ن": "n", "پ": "b", "چ": "j", "ڤ": "f",
}


def has_arabic(s: str) -> bool:
    return bool(_ARABIC_RE.search(s or ""))


def normalize(s: str) -> str:
    """Forme comparable d'un nom : voir l'en-tête du module."""
    s = unicodedata.normalize("NFKC", s or "").casefold().translate(_DIGITS)
    s = _AR_DIAC.sub("", s).translate(_AR_MAP)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("œ", "oe").replace("æ", "ae").replace("ß", "ss")
    return " ".join(_PUNCT.sub(" ", s).split())


def tokens(norm: str) -> list:
    return norm.split() if norm else []


def significant_tokens(norm: str) -> list:
    """Mots porteurs de sens (hors articles) ; si tout est article, on garde tout."""
    toks = tokens(norm)
    sig = [t for t in toks if t not in STOPWORDS]
    return sig or toks


def prefixes(norm: str, n: int = 3) -> list:
    """Préfixes de `n` caractères des mots significatifs (clés de récupération MongoDB tolérantes aux fautes de fin de mot).
    Pour l'arabe, on ajoute aussi le mot sans l'article « ال »."""
    out = []
    for t in significant_tokens(norm):
        out.append(t[:n])
        if t.startswith("ال") and len(t) > 3:
            out.append(t[2:][:n])
    return sorted(set(out))


def _skeleton_word(w: str) -> str:
    if has_arabic(w):
        if w.startswith("ال") and len(w) > 3:
            w = w[2:]
        out = "".join(_AR_SKEL.get(ch, "") for ch in w)
    else:
        if w in ("el", "al"):
            return ""
        for a, b in (("x", "ks"), ("dj", "j"), ("kh", "x"), ("gh", "g"), ("ch", "s"), ("sh", "s"), ("th", "t"), ("dh", "d"), ("ph", "f"),
                     ("ck", "k"), ("qu", "k"), ("ou", "")):
            w = w.replace(a, b)
        out = "".join({"c": "k", "q": "k", "z": "s", "g": "g"}.get(ch, ch) for ch in w if ch not in "aeiouyhw" and ch.isalpha())
    return re.sub(r"(.)\1+", r"\1", out)


def skeleton(norm: str) -> str:
    """Clé phonétique grossière, comparable entre alphabets arabe et latin. Vide si le nom est trop court pour être discriminant."""
    sk = "".join(_skeleton_word(w) for w in significant_tokens(norm))
    return sk if len(sk) >= 3 else ""


def _ratio(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def text_score(query_norm: str, name_norms, query_skel: str = "") -> float:
    """Pertinence textuelle (0..1) d'un résultat pour la saisie de l'utilisateur ; meilleur score parmi les noms/alias.
    Exact 1,0 · préfixe complet 0,95 · tous les mots exacts 0,93 · tous les mots en préfixe 0,85 · sous-chaîne 0,75 ·
    faute de frappe réelle ≤ 0,78 · translittération 0,70 · bruit sans lien rejeté (< 0,32)."""
    if not query_norm:
        return 0.0
    qt = tokens(query_norm)
    best = 0.0
    for name in name_norms:
        if not name:
            continue
        if name == query_norm:
            return 1.0
        s = 0.0
        nt = tokens(name)
        nt_set = set(nt)
        if name.startswith(query_norm) and (len(name) == len(query_norm) or name[len(query_norm)] == " " or len(query_norm) >= 4):
            s = 0.95
        elif qt and all(q in nt_set for q in qt):
            # Tous les mots saisis existent tels quels dans le nom (ex. « Linpack » dans « PGH • LinPack », « Esprim » dans « ... - ESPRIM »).
            s = 0.93
        elif qt and all(any((t == q if len(q) < 3 else t.startswith(q)) for t in nt) for q in qt):
            s = 0.85
        elif len(query_norm) >= 4 and query_norm in name:
            s = 0.75
        else:
            fuzzy = max(_ratio(query_norm, name), 0.9 * _ratio(query_norm, name[: len(query_norm) + 2]))
            if fuzzy >= 0.76:
                s = fuzzy * 0.78
            if qt and nt:   # fautes de frappe mot à mot (exige une vraie proximité par mot, élimine « Espace » pour « Esprim »)
                matched_toks = 0.0
                for q in qt:
                    if q in nt_set:
                        matched_toks += 1.0
                    elif len(q) >= 3 and any(t.startswith(q) for t in nt):
                        matched_toks += 0.92
                    elif len(q) >= 4:
                        best_r = max((_ratio(q, t) for t in nt if abs(len(t) - len(q)) <= max(2, len(q) // 2)), default=0.0)
                        if best_r >= 0.80:
                            matched_toks += best_r
                cover = matched_toks / len(qt)
                if cover >= 0.75:
                    s = max(s, min(0.78, cover * 0.80))
            if query_skel and query_skel == skeleton(name):
                s = max(s, 0.7)
        best = max(best, s)
    return min(best, 1.0)


def name_similarity(a: str, b: str) -> float:
    """Similarité symétrique de deux noms normalisés (déduplication) : ordre des mots indifférent, inclusion, translittération."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = significant_tokens(a), significant_tokens(b)
    sa, sb = set(ta), set(tb)
    score = _ratio(" ".join(sorted(ta)), " ".join(sorted(tb)))
    small, large = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if small and small <= large:
        score = max(score, 0.75 + 0.2 * len(small) / len(large))
    ska, skb = skeleton(a), skeleton(b)
    if ska and ska == skb:
        score = max(score, 0.85)
    return min(score, 1.0)
