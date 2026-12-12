"""Catalog language, edition cues and report-safe source provenance."""

import argparse
from collections.abc import Iterable
from functools import lru_cache
import json
from pathlib import Path
import re

from project_paths import APP, scoped


_STOREFRONT_FALLBACK = {
    "au": ("en-AU", ("en-AU", "en-GB")),
    "ca": ("en-CA", ("en-CA", "fr-CA")),
    "cn": ("zh-Hans-CN", ("zh-Hans-CN", "en-GB")),
    "de": ("de-DE", ("de-DE", "en-GB")),
    "fr": ("fr-FR", ("fr-FR", "en-GB")),
    "gb": ("en-GB", ("en-GB",)),
    "hk": ("zh-Hant-HK", ("zh-Hant-HK", "en-GB", "zh-Hant-TW")),
    "jp": ("ja", ("ja", "en-US")),
    "kr": ("ko", ("ko", "en-GB")),
    "sg": ("en-GB", ("en-GB", "zh-Hans-CN")),
    "tw": ("zh-Hant-TW", ("zh-Hant-TW", "en-GB")),
    "us": ("en-US", ("en-US", "es-MX", "ar", "ru", "zh-Hans-CN", "fr-FR", "ko", "pt-BR", "vi", "zh-Hant-TW")),
}
_LANGUAGE_TAG = re.compile(
    r"(?:(?:[a-z]{2,3}(?:-[a-z]{3}){0,3}|[a-z]{4,8})(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?"
    r"(?P<variants>(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))*)"
    r"(?P<extensions>(?:-[0-9a-wy-z](?:-[a-z0-9]{2,8})+)*)"
    r"(?:-x(?:-[a-z0-9]{1,8})+)?|x(?:-[a-z0-9]{1,8})+)", re.ASCII | re.IGNORECASE)
_GRANDFATHERED = {
    "art-lojban", "cel-gaulish", "en-gb-oed", "i-ami", "i-bnn", "i-default", "i-enochian", "i-hak",
    "i-klingon", "i-lux", "i-mingo", "i-navajo", "i-pwn", "i-tao", "i-tay", "i-tsu", "no-bok",
    "no-nyn", "sgn-be-fr", "sgn-be-nl", "sgn-ch-de", "zh-guoyu", "zh-hakka", "zh-min", "zh-min-nan", "zh-xiang",
}
_EDITION_CUE = re.compile(
    r"(?:\d{4}\s+)?(?:re-?master(?:ed)?|deluxe|expanded|anniversary|edition|version|re-?mix(?:ed)?|"
    r"mono|stereo|acoustic|instrumental|a ?cappella|karaoke|demo|re-?recorded|single|ep|compilation|"
    r"(?:radio|single|extended|album|original|club|dance|dub|vocal|stereo|mono|alternate|alternative) (?:edit|mix))"
    r"(?:\s+\d{4})?|.+\s+(?:version|edition|remix|remaster(?:ed)?|anniversary)(?:\s+\d{4})?"
    r"|live(?:\s+(?:(?:at|from|in|on)\s+.+|\d{4}))?"
    r"|(?:\d{4}年?\s*)?(?:リマスター(?:版)?|デラックス|記念盤|限定盤|ライブ|ライヴ|バージョン|"
    r"重制版?|重製版?|豪华版|豪華版|纪念版|紀念版|现场版|現場版)",
    re.IGNORECASE)
_LABELS = ("title", "artist", "album", "album_artist", "edition")
_REGIONS = ("link_region", "account_region", "catalog_region", "availability_region")
_LANGUAGES = ("requested_language", "catalog_default_language", "response_content_language", "returned_language")
_LOOKUP_STAGES = {"link_catalog", "account_catalog", "manifest"}


def normalize_region(value):
    return value.lower() if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{2}", value) else None


def normalize_regions(values):
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes, dict)):
        return []
    return list(dict.fromkeys(region for value in values if (region := normalize_region(value))))


def validate_language_tag(value):
    """Return the spelling of a well-formed BCP 47 tag, if present."""
    if not isinstance(value, str) or not 1 <= len(value) <= 255:
        return None
    if value.lower() in _GRANDFATHERED:
        return value
    if match := _LANGUAGE_TAG.fullmatch(value):
        variants = (match["variants"] or "").lower().split("-")[1:]
        singletons = [part for part in (match["extensions"] or "").lower().split("-") if len(part) == 1]
        if len(set(variants)) == len(variants) and len(set(singletons)) == len(singletons):
            return value
    return None


class CatalogParser(argparse.ArgumentParser):
    """Never echo unknown arguments (which can include credentials or URLs)."""
    def error(self, message):
        super().error(redact_message(message))

    def add_catalog_options(self):
        self.add_argument("--storefront")
        self.add_argument("--language")

    def parse_args(self, *args, **kwargs):
        options = super().parse_args(*args, **kwargs)
        if getattr(options, "storefront", None) is not None:
            options.storefront = normalize_region(options.storefront)
            if options.storefront is None:
                self.error("Storefront must be a two-letter region code")
        if getattr(options, "language", None) is not None and not validate_language_tag(options.language):
            self.error("Language must be a valid BCP 47 tag")
        return options


@lru_cache(maxsize=8)
def _storefront_table(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _STOREFRONT_FALLBACK
    except (OSError, ValueError):
        return {}
    table = {}
    entries = data.get("data") if isinstance(data, dict) else None
    for item in entries if isinstance(entries, list) else ():
        if not isinstance(item, dict) or not isinstance(attrs := item.get("attributes"), dict):
            continue
        if region := normalize_region(item.get("id")):
            tags = attrs.get("supportedLanguageTags")
            default = validate_language_tag(attrs.get("defaultLanguageTag"))
            supported = tuple(tag for tag in tags if validate_language_tag(tag)) if isinstance(tags, list) else ()
            table[region] = (default, supported)
    return table


def storefront_languages(region, *, storefronts_path=None):
    region = normalize_region(region)
    if region is None:
        return None, ()
    if storefronts_path is None:
        base = APP / "assets"
        path = scoped(base / "storefronts.json", base, root=APP.parent.parent)
    else:
        path = Path(storefronts_path)
        path = scoped(path, path.parent, root=path.parent)
    return _storefront_table(path).get(region, (None, ()))


def resolve_catalog_language(catalog_region, requested_language, *, response_content_language=None,
                             storefronts_path=None):
    requested = validate_language_tag(requested_language)
    header = validate_language_tag(response_content_language)
    default, supported = storefront_languages(catalog_region, storefronts_path=storefronts_path)
    is_supported = requested.lower() in {tag.lower() for tag in supported} if requested and supported else None
    returned, basis = header, "content_language" if header else "unknown"
    # A region-specific request can match a less specific language. Exact
    # membership is still useful, but it cannot prove a fallback occurred.
    related = requested and any(tag.lower().startswith(requested.lower() + "-")
                                or requested.lower().startswith(tag.lower() + "-") for tag in supported)
    if header is None and default and (requested_language is None or is_supported is False and not related):
        returned, basis = default, "catalog_default_inferred"
    fallback = requested.lower() != returned.lower() if requested and returned else None
    if fallback and (requested.lower().startswith(returned.lower() + "-")
                     or returned.lower().startswith(requested.lower() + "-")):
        fallback = None
    return {"requested_language": requested, "catalog_default_language": default,
            "catalog_language_supported": is_supported, "response_content_language": header,
            "returned_language": returned, "returned_language_basis": basis, "language_fallback": fallback}


def default_language_for_regions(account_regions, *, configured_language=None, link_region=None):
    if language := validate_language_tag(configured_language):
        return language
    for region in normalize_regions([link_region, *normalize_regions(account_regions)]):
        if language := storefront_languages(region)[0]:
            return language
    return None


def redact_message(value) -> str:
    message = re.sub(
        r"(?i)[a-z][a-z0-9+.-]{0,31}(?::(?:\\?/){2}|%3a%2f%2f)\S*|(?<!\w)(?://|www\.)[\w.-]+\.[a-z]{2,}\S*"
        r"|\bbearer\s+\S+|eyJ[\w=-]+\.[\w=-]+\.[\w=-]*",
        "[redacted]", str(value))
    return re.sub(r"""(?i)(?:apple[ _-]?id|(?:apple[ _-]?)?account(?:[ _-]?(?:id|name))?|dsid|"""
                  r"""password|passwd|token|authorization|credentials?|username|2fa|signature|\bsig|cookie|secret|api[_-]?key|email)"""
                  r"""['"]?\s*[:=]\s*[^\r\n]+|[\w.%+-]+@[\w.-]+\.[a-z]{2,}(?::\S+)?""",
                  "[redacted]", message)


def safe_metadata_text(value):
    if isinstance(value, str) and value.strip():
        return re.sub(r"[\x00-\x1f\x7f]", " ", redact_message(value))
    return None


def report_safe(value):
    """Last line of defense for nested legacy data, paths and diagnostics."""
    if isinstance(value, dict):
        return {redact_message(key): False if key == "signed_urls_saved" else report_safe(item)
                for key, item in value.items()
                if not re.fullmatch(r"(?i)(?:.*[_-])?(?:urls?|token|password|passwd|authorization|apple_?id|"
                                    r"dsid|account_?id|username|email|credentials?|sig|signature|cookies?|secret|api[_-]?key|"
                                    r"(?:access|refresh|mediauser|developer|bearer)token)", key)
                or key in ("input_url", "resolved_url")}
    if isinstance(value, (list, tuple)):
        return [report_safe(item) for item in value]
    return redact_message(value) if isinstance(value, str) else value


def extract_edition_markers(*, title=None, album=None, is_single=None, is_compilation=None):
    markers = []
    for label in (title, album):
        if not (label := safe_metadata_text(label)):
            continue
        groups = re.findall(r"\(([^()]*)\)|\[([^\[\]]*)\]|（([^（）]*)）|【([^【】]*)】", label)
        for group in groups:
            cue = next((value.strip() for value in group if value.strip()), "")
            if not re.search(r"\b(?:feat\.?|ft\.?|featuring|with)\s", cue, re.IGNORECASE) and _EDITION_CUE.fullmatch(cue):
                if value := safe_metadata_text(cue):
                    markers.append(value)
        if suffix := re.search(r"\s[-–—]\s+(Single|EP)\s*$", label, re.IGNORECASE):
            markers.append(suffix[1])
    for flag, label in ((is_single, "Single"), (is_compilation, "Compilation")):
        if flag is True and all(marker.casefold() != label.casefold() for marker in markers):
            markers.append(label)
    unique = {}
    for marker in markers:
        unique.setdefault(marker.casefold(), marker)
    return list(unique.values())


def format_edition(markers):
    return " / ".join(markers) if markers else None


def source_fields(data):
    """Allow only the known provenance fields, including keys inside labels and checks."""
    if not isinstance(data, dict):
        return {}
    result = {key: normalize_region(data[key]) for key in _REGIONS if key in data}
    result.update((key, validate_language_tag(data[key])) for key in _LANGUAGES if key in data)
    for key in ("cross_region", "catalog_language_supported", "language_fallback"):
        if key in data:
            result[key] = data[key] if type(data[key]) is bool else None
    if "account_regions" in data:
        result["account_regions"] = normalize_regions(data["account_regions"])
    if "returned_language_basis" in data:
        basis = data["returned_language_basis"]
        result["returned_language_basis"] = (basis if basis in ("content_language", "catalog_default_inferred")
                                             else "unknown")
    if "returned_labels" in data:
        labels = data["returned_labels"]
        result["returned_labels"] = ({key: value for key in _LABELS if (value := safe_metadata_text(labels.get(key)))}
                                     if isinstance(labels, dict) else {})
    if "lookup_stage" in data:
        stage = data["lookup_stage"]
        result["lookup_stage"] = stage if isinstance(stage, str) and stage in _LOOKUP_STAGES else None
    if "lookup_checks" in data:
        checks = data["lookup_checks"]
        result["lookup_checks"] = (
            {region: status for key, status in checks.items() if (region := normalize_region(key))
             and (type(status) is int and 100 <= status <= 599 or status in ("empty", "found", "timeout", "request_failed"))}
            if isinstance(checks, dict) else {})
    return result


def build_source_info(*, link_region=None, account_regions=None, catalog_region=None, availability_region=None,
                      requested_language=None, response_content_language=None, returned_labels=None,
                      lookup_stage=None, lookup_checks=None, catalog_returned=True, storefronts_path=None):
    link_region = normalize_region(link_region)
    catalog_region = normalize_region(catalog_region) or link_region
    account_regions = normalize_regions(account_regions)
    language = resolve_catalog_language(catalog_region, requested_language,
                                        response_content_language=response_content_language,
                                        storefronts_path=storefronts_path)
    if not catalog_returned:
        language.update(response_content_language=None, returned_language=None, returned_language_basis="unknown",
                        language_fallback=None)
    return source_fields({"link_region": link_region, "account_region": next(iter(account_regions), None),
                          "account_regions": account_regions, "catalog_region": catalog_region,
                          "availability_region": availability_region,
                          "cross_region": bool(catalog_region and account_regions and catalog_region not in account_regions),
                          **language, "returned_labels": returned_labels, "lookup_stage": lookup_stage,
                          "lookup_checks": lookup_checks})
