"""Resolve QQWry country labels to the English names used in profiles."""

from babel import Locale


_ENGLISH_NAMES = {
    code: name for code, name in Locale.parse("en").territories.items()
    if len(code) == 2 and code != "ZZ"
}
_PROFILE_CODES = _ENGLISH_NAMES.keys() - {"EU", "EZ", "QO", "UN", "XA", "XB"}
_CODES_BY_LABEL = {
    name: code
    for locale in ("en", "zh_Hans", "zh_Hant")
    for code, name in Locale.parse(locale).territories.items()
    if code in _ENGLISH_NAMES
}

# Alternate labels found in qqwry.dat that differ from the CLDR names.
_QQWRY_ALIASES = {
    "孟加拉": "BD",
    "阿联酋": "AE",
    "巴勒斯坦": "PS",
    "瓜德罗普岛": "GP",
    "刚果民主共和国": "CD",
    "刚果共和国": "CG",
    "美国小离岛": "UM",
    "蒙塞拉特": "MS",
    "格陵兰岛": "GL",
    "百慕大群岛": "BM",
    "博奈尔": "BQ",
    "圣马丁": "MF",
    "美国俄亥俄州": "US",
    "圣皮埃尔和密克隆": "PM",
    "斯瓦巴和扬马延": "SJ",
    "科科斯群岛": "CC",
    "奥兰": "AX",
    "赫德岛和麦克唐纳岛": "HM",
}
_CODES_BY_LABEL.update(_QQWRY_ALIASES)
_CODES_BY_NAME = {label.casefold(): code for label, code in _CODES_BY_LABEL.items()}


def _country_code(label: str) -> str:
    label = label.strip()
    return _CODES_BY_NAME.get(label.casefold(), label.upper())


def english_country_name(label: str) -> str:
    """Return an empty string when the IP record has no recognized country."""
    return _ENGLISH_NAMES.get(_country_code(label), "")


def profile_country_code(label: str) -> str:
    code = _country_code(label)
    return code if code in _PROFILE_CODES else ""


def profile_country_choices(locale_code: str) -> list[dict[str, str]]:
    names = Locale.parse(locale_code).territories
    choices = [
        {"code": code, "name": _ENGLISH_NAMES[code], "label": names.get(code, _ENGLISH_NAMES[code])}
        for code in _PROFILE_CODES
    ]
    return sorted(choices, key=lambda choice: (choice["label"].casefold(), choice["code"]))


def country_filter_labels(label: str) -> tuple[str, ...]:
    """Return the names and two-letter code used for the same country in stored profiles."""
    code = _country_code(label)
    if code not in _ENGLISH_NAMES:
        return (label,)
    labels = {name for name, name_code in _CODES_BY_LABEL.items() if name_code == code}
    labels.update((code, label))
    return tuple(sorted(labels))
