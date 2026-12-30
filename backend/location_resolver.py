# -*- coding: utf-8 -*-
"""
MahaRainRisk: Unified Location Resolver (Single Source of Truth)
Anchored strictly to data/geo/lgd_maharashtra_master.csv (194 talukas, 36 districts).

Separates TALUKA_ALIASES and DISTRICT_ALIASES to prevent cross-entity collisions
(e.g. 'Aurangabad' taluka vs 'Chhatrapati Sambhajinagar' district,
      'Osmanabad' taluka vs 'Dharashiv' district,
      'Nagar' taluka vs 'Ahmednagar' / 'Ahilyanagar' district).
"""

import difflib
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

# Strict allowlist regex for taluka/district queries:
# ASCII letters/digits, spaces, hyphen, underscore, dot, comma, parentheses, Devanagari block.
TALUKA_QUERY_PATTERN = re.compile(r"^[a-zA-Z0-9\s\-_\.,\(\)\u0900-\u097F]+$")

MAX_QUERY_LENGTH = 50
MAX_LGD_DIGITS = 10
MIN_NON_NUMERIC_LENGTH = 2


class InvalidLocationQueryError(ValueError):
    """Raised when a location query violates input hygiene or format rules."""

    error_code = "INVALID_ARGUMENT"


class LocationNotFoundError(ValueError):
    """Raised when a location query cannot be resolved to a known taluka or district."""

    error_code = "NOT_FOUND"

    def __init__(self, message: str, suggestions: Optional[List[Dict[str, Any]]] = None):
        super().__init__(message)
        self.suggestions: List[Dict[str, Any]] = list(suggestions) if suggestions else []


# -----------------------------------------------------------------------------
# DISTRICT ALIASES (ALL 36 DISTRICTS: EN + Marathi + Historic + Common Typos)
# Every value MUST match district_name in data/geo/lgd_maharashtra_master.csv EXACTLY.
# -----------------------------------------------------------------------------
_RAW_DISTRICT_ALIASES: Dict[str, str] = {
    # 1. Ahmednagar (district_name_mr = 'अहिल्यानगर (अहमदनगर)')
    "ahmednagar": "Ahmednagar",
    "ahmadnagar": "Ahmednagar",
    "ahilyanagar": "Ahmednagar",
    "nagar": "Ahmednagar",
    "अहमदनगर": "Ahmednagar",
    "अहिल्यानगर": "Ahmednagar",
    "अहिल्यानगर (अहमदनगर)": "Ahmednagar",
    "नगर": "Ahmednagar",
    # 2. Akola
    "akola": "Akola",
    "अकोला": "Akola",
    # 3. Amravati
    "amravati": "Amravati",
    "amraoti": "Amravati",
    "अमरावती": "Amravati",
    # 4. Beed
    "beed": "Beed",
    "bid": "Beed",
    "बीड": "Beed",
    # 5. Bhandara
    "bhandara": "Bhandara",
    "भंडारा": "Bhandara",
    # 6. Buldhana (exact CSV spelling has 'h'!)
    "buldhana": "Buldhana",
    "buldana": "Buldhana",
    "बुलढाणा": "Buldhana",
    "बुलडाणा": "Buldhana",
    # 7. Chandrapur
    "chandrapur": "Chandrapur",
    "chanda": "Chandrapur",
    "चंद्रपूर": "Chandrapur",
    # 8. Chhatrapati Sambhajinagar
    "chhatrapati sambhajinagar": "Chhatrapati Sambhajinagar",
    "sambhajinagar": "Chhatrapati Sambhajinagar",
    "c. sambhajinagar": "Chhatrapati Sambhajinagar",
    "aurangabad": "Chhatrapati Sambhajinagar",
    "छत्रपती संभाजीनगर": "Chhatrapati Sambhajinagar",
    "संभाजीनगर": "Chhatrapati Sambhajinagar",
    "औरंगाबाद": "Chhatrapati Sambhajinagar",
    # 9. Dharashiv
    "dharashiv": "Dharashiv",
    "osmanabad": "Dharashiv",
    "धाराशिव": "Dharashiv",
    "उस्मानाबाद": "Dharashiv",
    # 10. Dhule
    "dhule": "Dhule",
    "dhulia": "Dhule",
    "धुळे": "Dhule",
    # 11. Gadchiroli
    "gadchiroli": "Gadchiroli",
    "गडचिरोली": "Gadchiroli",
    # 12. Gondia
    "gondia": "Gondia",
    "gondiya": "Gondia",
    "गोंदिया": "Gondia",
    # 13. Hingoli
    "hingoli": "Hingoli",
    "हिंगोली": "Hingoli",
    # 14. Jalgaon
    "jalgaon": "Jalgaon",
    "जळगाव": "Jalgaon",
    # 15. Jalna
    "jalna": "Jalna",
    "जालना": "Jalna",
    # 16. Kolhapur
    "kolhapur": "Kolhapur",
    "कोल्हापूर": "Kolhapur",
    # 17. Latur
    "latur": "Latur",
    "लातूर": "Latur",
    # 18. Mumbai City
    "mumbai city": "Mumbai City",
    "mumbai": "Mumbai City",
    "bombay": "Mumbai City",
    "मुंबई शहर": "Mumbai City",
    "मुंबई": "Mumbai City",
    # 19. Mumbai Suburban
    "mumbai suburban": "Mumbai Suburban",
    "mumbai upnagar": "Mumbai Suburban",
    "मुंबई उपनगर": "Mumbai Suburban",
    # 20. Nagpur
    "nagpur": "Nagpur",
    "नागपूर": "Nagpur",
    # 21. Nanded
    "nanded": "Nanded",
    "नांदेड": "Nanded",
    # 22. Nandurbar
    "nandurbar": "Nandurbar",
    "नंदुरबार": "Nandurbar",
    # 23. Nashik
    "nashik": "Nashik",
    "nasik": "Nashik",
    "नाशिक": "Nashik",
    # 24. Palghar
    "palghar": "Palghar",
    "पालघर": "Palghar",
    # 25. Parbhani
    "parbhani": "Parbhani",
    "परभणी": "Parbhani",
    # 26. Pune
    "pune": "Pune",
    "poona": "Pune",
    "पुणे": "Pune",
    # 27. Raigad
    "raigad": "Raigad",
    "raigarh": "Raigad",
    "kolaba": "Raigad",
    "रायगड": "Raigad",
    # 28. Ratnagiri
    "ratnagiri": "Ratnagiri",
    "रत्नागिरी": "Ratnagiri",
    # 29. Sangli
    "sangli": "Sangli",
    "सांगली": "Sangli",
    # 30. Satara
    "satara": "Satara",
    "सातारा": "Satara",
    # 31. Sindhudurg
    "sindhudurg": "Sindhudurg",
    "सिंधुदुर्ग": "Sindhudurg",
    # 32. Solapur
    "solapur": "Solapur",
    "sholapur": "Solapur",
    "सोलापूर": "Solapur",
    # 33. Thane
    "thane": "Thane",
    "thana": "Thane",
    "ठाणे": "Thane",
    # 34. Wardha
    "wardha": "Wardha",
    "वर्धा": "Wardha",
    # 35. Washim
    "washim": "Washim",
    "vashim": "Washim",
    "वाशीम": "Washim",
    "वाशिम": "Washim",
    # 36. Yavatmal
    "yavatmal": "Yavatmal",
    "yeotmal": "Yavatmal",
    "यवतमाळ": "Yavatmal",
}


# -----------------------------------------------------------------------------
# TALUKA ALIASES (Marathi + Historic + Variant Spellings)
# Every value MUST match taluka_name in data/geo/lgd_maharashtra_master.csv EXACTLY.
# -----------------------------------------------------------------------------
_RAW_TALUKA_ALIASES: Dict[str, str] = {
    # Chhatrapati Sambhajinagar district -> HQ taluka_name is 'Aurangabad'
    "aurangabad": "Aurangabad",
    "chhatrapati sambhajinagar": "Aurangabad",
    "sambhajinagar": "Aurangabad",
    "औरंगाबाद": "Aurangabad",
    "छत्रपती संभाजीनगर": "Aurangabad",
    "संभाजीनगर": "Aurangabad",
    "पैठण": "Paithan",
    # Dharashiv district -> HQ taluka_name is 'Osmanabad'
    "osmanabad": "Osmanabad",
    "dharashiv": "Osmanabad",
    "उस्मानाबाद": "Osmanabad",
    "धाराशिव": "Osmanabad",
    "umarga": "Omerga",
    "omerga": "Omerga",
    # Ahmednagar / Ahilyanagar district -> HQ taluka_name is 'Nagar'
    "ahmednagar": "Nagar",
    "ahmadnagar": "Nagar",
    "ahilyanagar": "Nagar",
    "nagar": "Nagar",
    "अहमदनगर": "Nagar",
    "अहिल्यानगर": "Nagar",
    "नगर": "Nagar",
    # Pune district -> HQ taluka_name is 'Haveli'
    "pune": "Haveli",
    "poona": "Haveli",
    "पुणे": "Haveli",
    "हवेली": "Haveli",
    "बारामती": "Baramati",
    # Solapur district -> exact CSV names are 'North Solapur' & 'South Solapur'
    "solapur": "North Solapur",
    "sholapur": "North Solapur",
    "solapur north": "North Solapur",
    "solapur_north": "North Solapur",
    "north solapur": "North Solapur",
    "north_solapur": "North Solapur",
    "सोलापूर": "North Solapur",
    "उत्तर सोलापूर": "North Solapur",
    "solapur south": "South Solapur",
    "solapur_south": "South Solapur",
    "south solapur": "South Solapur",
    "south_solapur": "South Solapur",
    "दक्षिण सोलापूर": "South Solapur",
    # Nagpur district -> exact CSV name is 'Nagpur Rural'
    "nagpur": "Nagpur Rural",
    "nagpur rural": "Nagpur Rural",
    "nagpur_rural": "Nagpur Rural",
    "नागपूर": "Nagpur Rural",
    "नागपूर ग्रामीण": "Nagpur Rural",
    # Buldhana (with 'h'!) & Mehkar
    "buldana": "Buldhana",
    "buldhana": "Buldhana",
    "बुलढाणा": "Buldhana",
    "बुलडाणा": "Buldhana",
    "mehekar": "Mehkar",
    "मेहेकर": "Mehkar",
    "मेहकर": "Mehkar",
    # Kolhapur HQ taluka is 'Karvir'
    "kolhapur": "Karvir",
    "कोल्हापूर": "Karvir",
    # Mumbai HQ taluka is 'Mumbai City'
    "mumbai": "Mumbai City",
    "bombay": "Mumbai City",
    "मुंबई": "Mumbai City",
    # Nashik
    "nasik": "Nashik",
    "नाशिक": "Nashik",
    # Common spelling variants vs exact CSV taluka_name
    "ambajogai": "Ambejogai",
    "ambejogai": "Ambejogai",
    "ahmedpur": "Ahmadpur",
    "ahmadpur": "Ahmadpur",
    "vasmat": "Basmath",
    "basmath": "Basmath",
    "वसमत": "Basmath",
    "कळंब": "Kalamb",
    "वाशिम": "Washim",
    "वाशीम": "Washim",
    "यवतमाळ": "Yavatmal",
    "yeotmal": "Yavatmal",
    "जालना": "Jalna",
    "बीड": "Beed",
    "लातूर": "Latur",
    "नांदेड": "Nanded",
    "परभणी": "Parbhani",
    "हिंगोली": "Hingoli",
    "अकोला": "Akola",
    "अमरावती": "Amravati",
    "वर्धा": "Wardha",
    "भंडारा": "Bhandara",
    "गोंदिया": "Gondia",
    "चंद्रपूर": "Chandrapur",
    "गडचिरोली": "Gadchiroli",
    "karanja": "Karanja Lad",
    "karanja lad": "Karanja Lad",
}


def _nfc_key(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip().lower()


DISTRICT_ALIASES: Dict[str, str] = {_nfc_key(k): v for k, v in _RAW_DISTRICT_ALIASES.items()}
TALUKA_ALIASES: Dict[str, str] = {_nfc_key(k): v for k, v in _RAW_TALUKA_ALIASES.items()}
CANONICAL_TALUKA_ALIASES: Dict[str, str] = TALUKA_ALIASES


def _contains_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097F" for ch in text)


def validate_location_query(query: str, *, allow_numeric: bool = True) -> str:
    """
    NFC-normalizes, strips, and strictly validates a taluka or district query.
    Raises InvalidLocationQueryError on empty, overlong, malformed, or unsafe input.
    """
    if not isinstance(query, str):
        raise InvalidLocationQueryError("Location query must be a string.")

    cleaned = unicodedata.normalize("NFC", query).strip()
    if not cleaned:
        raise InvalidLocationQueryError("Location query cannot be empty.")

    if len(cleaned) > MAX_QUERY_LENGTH:
        raise InvalidLocationQueryError(
            f"Location query exceeds maximum length of {MAX_QUERY_LENGTH} characters."
        )

    if not TALUKA_QUERY_PATTERN.match(cleaned):
        raise InvalidLocationQueryError("Location query contains unsupported characters.")

    if cleaned.isdigit():
        if not allow_numeric:
            raise InvalidLocationQueryError("Numeric codes are not supported for district queries.")
        if len(cleaned) > MAX_LGD_DIGITS:
            raise InvalidLocationQueryError(
                f"Numeric LGD code exceeds maximum length of {MAX_LGD_DIGITS} digits."
            )
        return cleaned

    if len(cleaned) < MIN_NON_NUMERIC_LENGTH:
        raise InvalidLocationQueryError(
            f"Location query must be at least {MIN_NON_NUMERIC_LENGTH} characters long."
        )

    return cleaned


def normalize_taluka_query(query: str) -> str:
    """
    Validates and normalizes a taluka query (English, Marathi Devanagari, historic name, or LGD code).
    Returns the exact canonical taluka_name when matched in TALUKA_ALIASES, otherwise the cleaned query.
    """
    cleaned = validate_location_query(query, allow_numeric=True)
    if cleaned.isdigit():
        return cleaned
    lowered = cleaned.lower()
    if lowered in TALUKA_ALIASES:
        return TALUKA_ALIASES[lowered]
    return cleaned


def normalize_district_query(query: str) -> str:
    """
    Validates and normalizes a district query (English, Marathi Devanagari, or historic name).
    Returns the exact canonical district_name when matched in DISTRICT_ALIASES, otherwise the cleaned query.
    """
    cleaned = validate_location_query(query, allow_numeric=False)
    lowered = cleaned.lower()
    if lowered in DISTRICT_ALIASES:
        return DISTRICT_ALIASES[lowered]
    return cleaned


def suggest_locations(
    query: str,
    candidates: Iterable[str],
    n: int = 3,
    cutoff: float = 0.72,
) -> List[Dict[str, Any]]:
    """
    Returns up to `n` fuzzy-matched location suggestions using difflib.SequenceMatcher.
    Each item has shape {"name": <candidate>, "score": <round(score, 2)>}.
    """
    if not isinstance(query, str):
        return []
    q_norm = unicodedata.normalize("NFC", query).strip().lower()
    if len(q_norm) < MIN_NON_NUMERIC_LENGTH:
        return []

    best_by_name: Dict[str, Tuple[float, str]] = {}
    for cand in candidates:
        if not cand:
            continue
        c_display = unicodedata.normalize("NFC", str(cand)).strip()
        if not c_display:
            continue
        c_lower = c_display.lower()
        score = difflib.SequenceMatcher(None, q_norm, c_lower).ratio()
        if score >= cutoff:
            prev = best_by_name.get(c_lower)
            if prev is None or score > prev[0]:
                best_by_name[c_lower] = (score, c_display)

    ranked = sorted(best_by_name.values(), key=lambda item: (-item[0], item[1].lower()))
    return [{"name": name, "score": round(score, 2)} for score, name in ranked[:n]]


def _extract_display_name(entry: Any, fallback: str, field: str) -> str:
    if isinstance(entry, pd.Series):
        val = entry.get(field)
        if val is not None and pd.notna(val) and str(val).strip():
            return str(val).strip()
    elif isinstance(entry, pd.DataFrame) and not entry.empty and field in entry.columns:
        val = entry.iloc[0][field]
        if val is not None and pd.notna(val) and str(val).strip():
            return str(val).strip()
    return fallback


def resolve_taluka_from_index(
    query: str,
    by_code: Mapping[int, Any],
    by_name: Mapping[str, Any],
    by_name_mr: Mapping[str, Any],
    *,
    fuzzy_cutoff: float = 0.72,
    max_suggestions: int = 3,
) -> Any:
    """
    Resolves a taluka from pre-indexed lookup dictionaries in strict deterministic order:
      1. Numeric LGD code
      2. TALUKA_ALIASES canonical mapping
      3. Exact English name (case-insensitive)
      4. Exact Marathi name (NFC-normalized)
      5. Substring match EN / MR (non-numeric len >= 2)
      6. Raise LocationNotFoundError with fuzzy suggestions (cutoff=0.72, top 3)
    """
    cleaned = validate_location_query(query, allow_numeric=True)

    # 1. Numeric LGD code
    if cleaned.isdigit():
        code = int(cleaned)
        if code in by_code:
            return by_code[code]
        raise LocationNotFoundError(
            f"Taluka LGD code '{cleaned}' was not found in the 194 monitored Maharashtra talukas."
        )

    lowered = cleaned.lower()
    canonical = TALUKA_ALIASES.get(lowered)

    # 2. Alias -> exact English key
    if canonical is not None:
        canon_lower = canonical.lower()
        if canon_lower in by_name:
            return by_name[canon_lower]

    # 3. Exact English name
    if lowered in by_name:
        return by_name[lowered]

    # 4. Exact Marathi name (NFC normalized)
    if cleaned in by_name_mr:
        return by_name_mr[cleaned]
    for name_mr, entry in by_name_mr.items():
        if unicodedata.normalize("NFC", name_mr) == cleaned:
            return entry

    # 5. Substring match (len >= 2 already enforced by validate_location_query)
    if not _contains_devanagari(cleaned):
        for name_key in sorted(by_name.keys()):
            if lowered in name_key:
                return by_name[name_key]
    for name_mr in sorted(by_name_mr.keys()):
        if cleaned in unicodedata.normalize("NFC", name_mr):
            return by_name_mr[name_mr]

    # 6. Fuzzy suggestions (do NOT auto-resolve typos; return actionable suggestions)
    if _contains_devanagari(cleaned):
        candidates = [
            _extract_display_name(entry, k, "taluka_name_mr")
            for k, entry in by_name_mr.items()
        ]
    else:
        candidates = [
            _extract_display_name(entry, k.title(), "taluka_name")
            for k, entry in by_name.items()
        ]

    suggestions = suggest_locations(cleaned, candidates, n=max_suggestions, cutoff=fuzzy_cutoff)
    if not suggestions and not _contains_devanagari(cleaned):
        # Also check Marathi names as fallback only if ASCII yielded nothing
        pass
    msg = f"Taluka '{cleaned}' not found in the 194 monitored Maharashtra talukas."
    if suggestions:
        top = ", ".join(s["name"] for s in suggestions)
        msg += f" Did you mean: {top}?"
    raise LocationNotFoundError(msg, suggestions=suggestions)


def resolve_district_from_df(
    query: str,
    df: pd.DataFrame,
    *,
    fuzzy_cutoff: float = 0.72,
    max_suggestions: int = 3,
) -> pd.DataFrame:
    """
    Resolves all taluka rows for a Maharashtra district from `df` in strict order:
      1. Validate & normalize via DISTRICT_ALIASES (all 36 districts: EN/MR/historic)
      2. Exact district_name (case-insensitive)
      3. Exact district_name_mr (NFC-normalized)
      4. Substring match on district_name / district_name_mr (len >= 2)
      5. Raise LocationNotFoundError with fuzzy suggestions
    """
    cleaned = validate_location_query(query, allow_numeric=False)
    lowered = cleaned.lower()
    canonical = DISTRICT_ALIASES.get(lowered, cleaned)
    canon_lower = canonical.lower()

    if df.empty or "district_name" not in df.columns:
        raise LocationNotFoundError(f"District '{cleaned}' not found (empty dataset).")

    d_en_lower = df["district_name"].astype(str).str.strip().str.lower()

    # 1 & 2. Exact English match (alias or direct)
    matches = df[d_en_lower == canon_lower]
    if not matches.empty:
        return matches

    # 3. Exact Marathi match (NFC-normalized)
    has_mr = "district_name_mr" in df.columns
    d_mr_nfc = (
        df["district_name_mr"].fillna("").astype(str).map(lambda s: unicodedata.normalize("NFC", s).strip())
        if has_mr
        else None
    )
    if d_mr_nfc is not None:
        matches = df[d_mr_nfc == cleaned]
        if not matches.empty:
            return matches

    # 4. Substring match (len >= 2 already enforced)
    if not _contains_devanagari(cleaned):
        matches = df[d_en_lower.str.contains(canon_lower, regex=False)]
        if not matches.empty:
            return matches
    if d_mr_nfc is not None:
        matches = df[d_mr_nfc.str.contains(cleaned, regex=False)]
        if not matches.empty:
            return matches

    # 5. Fuzzy suggestions
    if _contains_devanagari(cleaned) and d_mr_nfc is not None:
        candidates: Sequence[str] = sorted(set(v for v in d_mr_nfc.unique() if v))
    else:
        candidates = sorted(set(df["district_name"].astype(str).str.strip().unique()))

    suggestions = suggest_locations(cleaned, candidates, n=max_suggestions, cutoff=fuzzy_cutoff)
    msg = f"District '{cleaned}' not found in Maharashtra's 36 districts."
    if suggestions:
        top = ", ".join(s["name"] for s in suggestions)
        msg += f" Did you mean: {top}?"
    raise LocationNotFoundError(msg, suggestions=suggestions)
