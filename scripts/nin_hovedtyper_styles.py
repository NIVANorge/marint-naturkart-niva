"""Write QGIS (.qml) and ArcGIS Pro (.lyrx) styles for nkm-nin-hovedtyper_norge_2026_25833.

Usage: pixi run nin-hovedtyper-styles

One categorized style per attribute in stylesheets/nin-hovedtyper/{qml,lyrx}/,
named nkm-nin-hovedtyper_<field>, plus nkm-nin-hovedtyper_nin_kode_fkid_sa-fa, which
splits the hard-bottom types by nkm_sa-fa (alger). The hovedtype colors come from
stylesheets/mnk_vector.qml; the lyrx files are converted from the qml files with
scripts/qml_to_lyrx.py. A category with an empty value styles NULL (the ArcGIS
"all other values" symbol).
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

from qml_to_lyrx import lyrx_vector

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "stylesheets" / "nin-hovedtyper"
PRODUCT = "nkm-nin-hovedtyper"
DATASET = "nkm-nin-hovedtyper_norge_2026_25833"
NA_GREY = (200, 200, 200)
NA_HOVEDTYPE = "NA (ukjent hovedtype, mulig brakkvannspoll/vann)"

ALGAE_BROWN = (153, 102, 51)
# toward white for "alger ikke kartlagt", strong enough to stay apart from NA_GREY
IKKE_KARTLAGT_TINT = 0.7
SA_FA_TYPES = ["NA-MA01", "NA-MA02", "NA-MC01", "NA-MC02"]
SA_FA_EXPRESSION = (
    f"CASE WHEN \"nin_kode_fkid\" IN ({', '.join(repr(t) for t in SA_FA_TYPES)}) "
    "THEN \"nin_kode_fkid\" || ' ' || coalesce(\"nkm_sa-fa\", 'NA') ELSE \"nin_kode_fkid\" END"
)
ARC_NULL = "<Null>"

USIKKERHET = [
    ("3", "høy (3)", (215, 48, 39)),
    ("2", "medium (2)", (254, 224, 139)),
    ("1", "lav (1)", (26, 152, 80)),
    ("", "udefinert (NA)", NA_GREY),
]


def hovedtyper() -> list[tuple[str, str, tuple[int, ...]]]:
    """``(value, label, rgb)`` per hovedtype from mnk_vector.qml."""
    renderer = ET.parse(REPO / "stylesheets" / "mnk_vector.qml").getroot().find(".//renderer-v2")
    colors = {
        s.attrib["name"]: tuple(int(v) for v in s.find(".//Option[@name='color']").attrib["value"].split(",")[:3])
        for s in renderer.findall("./symbols/symbol")
    }
    out = []
    for c in renderer.findall("./categories/category"):
        value = c.attrib["value"]
        label = re.sub(r"\s*\(fallback-farge\)", "", c.attrib["label"])
        if not value:
            label = NA_HOVEDTYPE
        out.append((value, label, colors[c.attrib["symbol"]]))
    return out


def mix(a: tuple[int, ...], b: tuple[int, ...], t: float) -> tuple[int, ...]:
    return tuple(round(x * (1 - t) + y * t) for x, y in zip(a, b))


def med_alger(rgb: tuple[int, ...]) -> tuple[int, ...]:
    return mix(rgb, ALGAE_BROWN, 0.5)


def ikke_kartlagt(rgb: tuple[int, ...]) -> tuple[int, ...]:
    return mix(rgb, (255, 255, 255), IKKE_KARTLAGT_TINT)


def hovedtyper_sa_fa() -> list[tuple[str, str, tuple[int, ...]]]:
    """The hovedtyper, with SA_FA_TYPES split into med alger (ABC), uten alger (0B) and
    alger ikke kartlagt (NA, type from the utbredelsesmodell); values as SA_FA_EXPRESSION."""
    out = []
    for value, label, rgb in hovedtyper():
        if value not in SA_FA_TYPES:
            out.append((value, label, rgb))
            continue
        out += [
            (f"{value} ABC", f"{label}, med alger (ABC)", med_alger(rgb)),
            (f"{value} 0B", f"{label}, uten alger (0B)", rgb),
            (f"{value} NA", f"{label}, alger ikke kartlagt (NA)", ikke_kartlagt(rgb)),
        ]
    return out


# The attribute styles reuse the hovedtype colors: fast bunn grey (NA-MA02), sediment by zone
# (NA-MA04 fjære, NA-MA05 eufotisk, NA-MA06 afotisk), salt NA-MA05, brakk NA-MC01, and the
# NA-MA02 alger variants from nin_kode_fkid_sa-fa.
HT = {value: rgb for value, _, rgb in hovedtyper()}
FAST, SEDIMENT = HT["NA-MA02"], HT["NA-MA05"]
SALT, BRAKK = HT["NA-MA05"], HT["NA-MC01"]


def sa_fa_field_values() -> dict[str, list[list[str]]]:
    """ArcGIS unique values on (nin_kode_fkid, nkm_sa-fa) for the hovedtyper_sa_fa categories."""
    out = {}
    for value, _, _ in hovedtyper_sa_fa():
        code, _, sa_fa = value.partition(" ")
        if sa_fa:
            out[value] = [[code, ARC_NULL if sa_fa == "NA" else sa_fa]]
        elif code:
            out[value] = [[code, v] for v in ("ABC", "0B", ARC_NULL)]
    return out


STYLES: dict[str, dict] = {
    "nin_kode_fkid": {
        "about": "NiN hovedtype. Colors from stylesheets/mnk_vector.qml (k_hovedtype.hex, fallback "
                 "colors where the datamodel has none).",
        "categories": hovedtyper(),
    },
    "nin_kode_fkid_sa-fa": {
        "about": f"NiN hovedtype, with {', '.join(SA_FA_TYPES)} split by nkm_sa-fa: med alger (ABC, "
                 "tinted toward the SeaBee ALGAE brown), uten alger (0B, the hovedtype color) and alger "
                 "ikke kartlagt (NA, tinted toward white). Categorized on an expression; the lyrx uses the two fields.",
        "attr": SA_FA_EXPRESSION,
        "categories": hovedtyper_sa_fa(),
        "lyrx_fields": ["nin_kode_fkid", "nkm_sa-fa"],
        "lyrx_values": sa_fa_field_values(),
    },
    "nkm_prosess": {
        "about": "Hovedtypegruppe (NKM_PROSESS in mnk/attributes.py).",
        "categories": [
            ("A", "A (NA-MA01–06)", SALT),
            ("B", "B (NA-MB02, NA-MB03)", HT["NA-MB02"]),
            ("C", "C (NA-MC01–04, NA-MC08)", BRAKK),
            ("F", "F (NA-MF01)", HT["NA-MF01"]),
            ("J", "J (NA-MJ01)", HT["NA-MJ01"]),
            ("", NA_HOVEDTYPE, NA_GREY),
        ],
    },
    "nkm_lys": {
        "about": "Light axis, k_nkm_lys codes.",
        "categories": [
            ("0abcde", "Eufotisk (0abcde)", HT["NA-MA05"]),
            ("y", "Afotisk (y)", HT["NA-MA06"]),
            ("", "uklassifisert (NA)", NA_GREY),
        ],
    },
    "nkm_lm-sa": {
        "about": "Salinity axis, k_nkm_lm-sa codes; NA in possible brackish pools.",
        "categories": [
            ("fgh", "Salt (fgh)", SALT),
            ("abcde", "Brakk (abcde)", BRAKK),
            ("", "ukjent salinitet (NA)", NA_GREY),
        ],
    },
    "nkm_lm-dk": {
        "about": "Substrate axis, k_nkm_lm-dk codes.",
        "categories": [
            ("EFGY", "Fastbunn (EFGY)", FAST),
            ("0ABCD", "Løsbunn (0ABCD)", SEDIMENT),
            ("", "uklassifisert (NA)", NA_GREY),
        ],
    },
    "nkm_lm-tv": {
        "about": "Tørrfall axis, k_nkm_lm-tv codes.",
        "categories": [
            ("LM-TV_abcdefgh", "Innenfor tørrfall (LM-TV_abcdefgh)", HT["NA-MA04"]),
            ("LM-TV_0", "Utenfor tørrfall (LM-TV_0)", HT["NA-MA05"]),
            ("", "uklassifisert (NA)", NA_GREY),
        ],
    },
    "nkm_sa-fa": {
        "about": "Fastsittende alger, set from the SeaBee class (ALGAE ⇒ ABC, ROCK ⇒ 0B); "
                 "colors as NA-MA02 in nin_kode_fkid_sa-fa.",
        "categories": [
            ("ABC", "Alger (ABC)", med_alger(FAST)),
            ("0B", "Stein uten alger (0B)", FAST),
            ("", "ikke satt (NA)", ikke_kartlagt(FAST)),
        ],
    },
    "nkm_seabee_klasse": {
        "about": "SeaBee remote sensing class; NA where the type comes from the utbredelsesmodell. "
                 "ANTHRO (burnt-in flytebrygge) is recorded only; the type there is the utbredelsesmodell's. "
                 "Colors from the SeaBee regelC habitat product style "
                 "(marint_naturkart_habitat_substrat_vegetasjon_regelc_polygoner_uten_rutenett_norge_2024-2025_25833.qml).",
        "categories": [
            ("ALGAE", "ALGAE (alger)", (153, 102, 51)),
            ("ROCK", "ROCK (fast bunn)", (178, 178, 178)),
            ("SEDIMENT", "SEDIMENT (sediment)", (172, 245, 213)),
            ("ANGIO", "ANGIO (ålegras)", (167, 253, 103)),
            ("ANTHRO", "ANTHRO (flytebrygge, type fra utbredelsesmodellen)", (3, 122, 201)),
            ("", "ikke SeaBee (NA)", (230, 230, 230)),
        ],
    },
    "nkm_usikkerhetsklasse": {
        "about": "Combined usikkerhet (worst axis), usikkerhet_klasse codes.",
        "categories": USIKKERHET,
        "type": "Int64",
    },
    "nkm_usikkerhet_substrat": {
        "about": "Substrate usikkerhet, usikkerhet_klasse codes.",
        "categories": USIKKERHET,
        "type": "Int64",
    },
    "nkm_usikkerhet_lys": {
        "about": "Light usikkerhet, usikkerhet_klasse codes.",
        "categories": USIKKERHET,
        "type": "Int64",
    },
    "nkm_usikkerhet_salinitet": {
        "about": "Salinity usikkerhet, usikkerhet_klasse codes; NA where salinity is not modelled.",
        "categories": USIKKERHET,
        "type": "Int64",
    },
}


def symbol(name: int, rgb: tuple[int, ...]) -> str:
    r, g, b = rgb
    return f"""      <symbol name="{name}" type="fill" alpha="1" frame_rate="10" is_animated="0" clip_to_extent="1" force_rhr="0">
        <layer class="SimpleFill" enabled="1" locked="0" pass="0">
          <Option type="Map">
            <Option name="color" type="QString" value="{r},{g},{b},255"/>
            <Option name="outline_color" type="QString" value="35,35,35,0"/>
            <Option name="outline_style" type="QString" value="no"/>
            <Option name="outline_width" type="QString" value="0.26"/>
            <Option name="outline_width_unit" type="QString" value="MM"/>
            <Option name="style" type="QString" value="solid"/>
          </Option>
        </layer>
      </symbol>"""


def qml(field: str, spec: dict) -> str:
    kind = spec.get("type", "string")
    attr = spec.get("attr", field)
    cats = spec["categories"]
    categories = "\n".join(
        f'      <category value={quoteattr(v)} symbol="{i}" label={quoteattr(label)} type="{kind}" render="true"/>'
        for i, (v, label, _) in enumerate(cats)
    )
    symbols = "\n".join(symbol(i, rgb) for i, (_, _, rgb) in enumerate(cats))
    return f"""<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<!--
  QGIS style for {DATASET}, categorized on {field}.
  {spec["about"]}
  Generated by scripts/nin_hovedtyper_styles.py.
-->
<qgis version="3.34" styleCategories="Symbology" simplifyLocal="1" simplifyAlgorithm="0" simplifyDrawingHints="1" simplifyDrawingTol="1" simplifyMaxScale="1" readOnly="0" maxScale="0" minScale="1e+08">
  <renderer-v2 type="categorizedSymbol" forceraster="0" symbollevels="0" enableorderby="0" attr={quoteattr(attr)} referencescale="-1">
    <categories>
{categories}
    </categories>
    <symbols>
{symbols}
    </symbols>
  </renderer-v2>
  <blendMode>0</blendMode>
  <featureBlendMode>0</featureBlendMode>
  <layerGeometryType>2</layerGeometryType>
</qgis>
"""


def main() -> None:
    (OUT / "qml").mkdir(parents=True, exist_ok=True)
    (OUT / "lyrx").mkdir(parents=True, exist_ok=True)
    for field, spec in STYLES.items():
        name = f"{PRODUCT}_{field}"
        qml_path = OUT / "qml" / f"{name}.qml"
        qml_path.write_text(qml(field, spec), encoding="utf-8")
        doc = lyrx_vector(name, ET.parse(qml_path).getroot(), spec.get("lyrx_fields"), spec.get("lyrx_values"))
        lyrx_path = OUT / "lyrx" / f"{name}.lyrx"
        lyrx_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"{qml_path.relative_to(REPO)}, {lyrx_path.relative_to(REPO)}")


if __name__ == "__main__":
    main()
