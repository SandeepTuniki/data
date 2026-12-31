# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Downloads Sweden Census Category 1 (Demographic / Population) data from SCB PxWeb API.

Dynamically discovers years, regions, age brackets, gender, and marital status
from Statistics Sweden (SCB) PxWeb REST API v1 metadata (`BefolkningR1860N` and
`BefolkningR1860NCKM` for National 1860-latest; `BefolkningNy` and
`BefolkningCKM` for Sub-National 1968-latest) and `sweden_places_resolved.csv`,
and writes all 23 wide-format CSVs into `input_files/`.
"""

import collections
from collections.abc import Mapping, Sequence
import csv
from dataclasses import dataclass
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from absl import app
from absl import flags
from absl import logging

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(1, os.path.join(_SCRIPT_DIR, "../../../util"))

import download_util  # pylint: disable=g-import-not-at-top

FLAGS = flags.FLAGS

NATIONAL_API_URL = (
    "https://api.scb.se/OV0104/v1/doris/sv/ssd/START/BE/BE0101/BE0101A/BefolkningR1860N"
)
NATIONAL_CKM_API_URL = (
    "https://api.scb.se/OV0104/v1/doris/sv/ssd/START/BE/BE0101/BE0101A/BefolkningR1860NCKM"
)
SUBNATIONAL_API_URL = (
    "https://api.scb.se/OV0104/v1/doris/sv/ssd/START/BE/BE0101/BE0101A/BefolkningNy"
)
SUBNATIONAL_CKM_API_URL = (
    "https://api.scb.se/OV0104/v1/doris/sv/ssd/START/BE/BE0101/BE0101A/BefolkningCKM"
)
REQUEST_SLEEP_SECONDS = 1.2


@dataclass(frozen=True, slots=True)
class _AgePlan:
    """Resolved SCB age codes and bracket mappings for one table query."""

    single_ages: Tuple[str, ...]
    code_to_bracket: Mapping[str, str]
    brackets: Tuple[str, ...]
    tot_age: Optional[str]
    query_ages: Tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _SubnationalRegions:
    """Validated SCB county and municipality codes with output labels."""

    county_codes: Tuple[str, ...]
    county_code_to_nuts: Mapping[str, Tuple[str, str, str]]
    muni_codes: Tuple[str, ...]
    muni_code_to_label: Mapping[str, str]


def download_and_write_national_files(
    output_dir: str,
    start_year: int = 1860,
    end_year: Optional[int] = None,
) -> List[str]:
    """Downloads National population (1860-2024 from BefolkningR1860N and 2025+ from BefolkningR1860NCKM) and writes 4 CSVs."""
    var_map = _fetch_var_map(NATIONAL_API_URL)
    hist_years = _select_years(
        var_map["Tid"]["values"],
        min_year=start_year,
        end_year=end_year,
        year_cap=2024,
    )
    sex_items, all_sexes = _extract_sex_items(var_map)
    contents_code = var_map["ContentsCode"]["values"][0]
    hist_age_plan = _build_age_plan(
        var_map["Alder"]["values"],
        max_open_age=105,
        tot_candidates=("tot",),
    )
    age_brackets = list(hist_age_plan.brackets)

    bracket_sex_year: Dict[Tuple[str, str, str],
                           int] = collections.defaultdict(int)
    total_sex_year: Dict[Tuple[str, str], int] = collections.defaultdict(int)

    _fetch_national_period(
        api_url=NATIONAL_API_URL,
        years=hist_years,
        age_plan=hist_age_plan,
        all_sexes=all_sexes,
        contents_code=contents_code,
        bracket_sex_year=bracket_sex_year,
        total_sex_year=total_sex_year,
    )

    # Discover and fetch 2025+ years from BefolkningR1860NCKM
    ckm_years: List[str] = []
    if end_year is None or end_year >= 2025:
        var_ckm = _fetch_var_map(NATIONAL_CKM_API_URL)
        ckm_years = _select_years(
            var_ckm.get("Tid", {}).get("values", []),
            min_year=max(start_year, 2025),
            end_year=end_year,
        )
        if ckm_years:
            ckm_contents = var_ckm["ContentsCode"]["values"][0]
            # In CKM tables, ages go up to 99 + '100+1' (mapped to 95-104 år)
            ckm_age_plan = _build_age_plan(
                var_ckm["Alder"]["values"],
                max_open_age=105,
                tot_candidates=("TotSA", "tot"),
            )
            age_brackets = list(
                dict.fromkeys((*age_brackets, *ckm_age_plan.brackets)))
            _fetch_national_period(
                api_url=NATIONAL_CKM_API_URL,
                years=ckm_years,
                age_plan=ckm_age_plan,
                all_sexes=all_sexes,
                contents_code=ckm_contents,
                bracket_sex_year=bracket_sex_year,
                total_sex_year=total_sex_year,
            )

    all_years = sorted(hist_years + ckm_years, key=int)
    _write_national_csvs(
        output_dir=output_dir,
        all_years=all_years,
        sex_items=sex_items,
        age_brackets=age_brackets,
        bracket_sex_year=bracket_sex_year,
        total_sex_year=total_sex_year,
    )
    return all_years


def download_and_write_subnational_files(
    output_dir: str,
    places_csv_path: str = os.path.join(_SCRIPT_DIR,
                                        "sweden_places_resolved.csv"),
    start_year: int = 1968,
    end_year: Optional[int] = None,
) -> List[str]:
    """Downloads Sub-National population (1968-2024 from BefolkningNy and 2025+ from BefolkningCKM) and writes 19 CSVs."""
    county_name_to_nuts, nuts_groups = _load_nuts_hierarchy(places_csv_path)
    var_map = _fetch_var_map(SUBNATIONAL_API_URL)
    hist_years = _select_years(
        var_map["Tid"]["values"],
        min_year=start_year,
        end_year=end_year,
        year_cap=2024,
    )
    regions = _parse_subnational_regions(var_map, county_name_to_nuts)

    marital_items = [(c, t.strip())
                     for c, t in zip(
                         var_map["Civilstand"]["values"],
                         var_map["Civilstand"].get(
                             "valueTexts", var_map["Civilstand"]["values"]),
                     )
                     if c != "SC"]
    all_marital = [c for c, _ in marital_items]
    sex_items, all_sexes = _extract_sex_items(var_map)
    contents_values = var_map["ContentsCode"]["values"]
    contents_code = ("BE0101N1"
                     if "BE0101N1" in contents_values else contents_values[0])
    hist_age_plan = _build_age_plan(
        var_map["Alder"]["values"],
        max_open_age=95,
        tot_candidates=("tot",),
    )
    age_brackets = list(hist_age_plan.brackets)

    ms_sex_year: Dict[Tuple[str, str, str, str],
                      int] = collections.defaultdict(int)
    age_ms_sex_year: Dict[Tuple[str, str, str, str, str],
                          int] = collections.defaultdict(int)

    # 1A & 2A. Fetch 21 Counties and 290 Municipalities from BefolkningNy (1968-2024)
    _fetch_subnational_counties(
        api_url=SUBNATIONAL_API_URL,
        years=hist_years,
        regions=regions,
        all_marital=all_marital,
        age_plan=hist_age_plan,
        all_sexes=all_sexes,
        contents_code=contents_code,
        ms_sex_year=ms_sex_year,
        age_ms_sex_year=age_ms_sex_year,
    )
    _fetch_subnational_municipalities(
        api_url=SUBNATIONAL_API_URL,
        years=hist_years,
        regions=regions,
        all_marital=all_marital,
        age_plan=hist_age_plan,
        all_sexes=all_sexes,
        contents_code=contents_code,
        ms_sex_year=ms_sex_year,
    )

    # 1B & 2B. Discover and fetch 2025+ years from BefolkningCKM
    ckm_years: List[str] = []
    if end_year is None or end_year >= 2025:
        var_ckm = _fetch_var_map(SUBNATIONAL_CKM_API_URL)
        ckm_years = _select_years(
            var_ckm.get("Tid", {}).get("values", []),
            min_year=max(start_year, 2025),
            end_year=end_year,
        )
        if ckm_years:
            ckm_contents_values = var_ckm["ContentsCode"]["values"]
            ckm_contents = ("000007ME" if "000007ME" in ckm_contents_values else
                            ckm_contents_values[0])
            ckm_age_plan = _build_age_plan(
                var_ckm["Alder"]["values"],
                max_open_age=95,
                tot_candidates=("TotSA", "tot"),
            )
            age_brackets = list(
                dict.fromkeys((*age_brackets, *ckm_age_plan.brackets)))
            _fetch_subnational_counties(
                api_url=SUBNATIONAL_CKM_API_URL,
                years=ckm_years,
                regions=regions,
                all_marital=all_marital,
                age_plan=ckm_age_plan,
                all_sexes=all_sexes,
                contents_code=ckm_contents,
                ms_sex_year=ms_sex_year,
                age_ms_sex_year=age_ms_sex_year,
            )
            _fetch_subnational_municipalities(
                api_url=SUBNATIONAL_CKM_API_URL,
                years=ckm_years,
                regions=regions,
                all_marital=all_marital,
                age_plan=ckm_age_plan,
                all_sexes=all_sexes,
                contents_code=ckm_contents,
                ms_sex_year=ms_sex_year,
            )

    all_years = sorted(hist_years + ckm_years, key=int)
    region_groups = {
        **nuts_groups,
        "municipality": [
            regions.muni_code_to_label[c] for c in regions.muni_codes
        ],
    }
    _write_subnational_csvs(
        output_dir=output_dir,
        all_years=all_years,
        region_groups=region_groups,
        marital_items=marital_items,
        sex_items=sex_items,
        age_brackets=age_brackets,
        ms_sex_year=ms_sex_year,
        age_ms_sex_year=age_ms_sex_year,
    )
    return all_years


def fetch_metadata(api_url: str) -> Dict[str, Any]:
    """Fetches PxWeb table metadata from the SCB API endpoint using download_util."""
    logging.info("Fetching SCB metadata from %s", api_url)
    content_bytes = download_util.request_url(
        url=api_url,
        method="GET",
        output="bytes",
        timeout=60,
        retries=5,
        retry_secs=5,
    )
    return _decode_json_response(
        content_bytes,
        f"Empty metadata response from SCB API: {api_url}",
    )


def query_scb_chunk(
    api_url: str,
    query_items: Sequence[Tuple[str, Sequence[str]]],
) -> List[Dict[str, Any]]:
    """Executes a JSON POST query against an SCB PxWeb endpoint using download_util."""
    payload = {
        "query": [{
            "code": code,
            "selection": {
                "filter": "item",
                "values": list(vals)
            }
        } for code, vals in query_items],
        "response": {
            "format": "json"
        },
    }
    time.sleep(REQUEST_SLEEP_SECONDS)
    content_bytes = download_util.request_url(
        url=api_url,
        params=payload,
        method="POST",
        output="bytes",
        timeout=180,
        retries=5,
        retry_secs=5,
    )
    return _decode_json_response(
        content_bytes,
        f"Failed to download SCB POST chunk from {api_url}",
    ).get("data", [])


def main(argv: List[str]) -> None:
    if len(argv) > 1:
        raise app.UsageError("Too many command-line arguments.")

    os.makedirs(FLAGS.output_dir, exist_ok=True)

    nat_years = download_and_write_national_files(
        output_dir=FLAGS.output_dir,
        start_year=FLAGS.start_year_national,
        end_year=FLAGS.end_year,
    )
    sub_years = download_and_write_subnational_files(
        output_dir=FLAGS.output_dir,
        places_csv_path=FLAGS.places_resolved_csv,
        start_year=FLAGS.start_year_subnational,
        end_year=FLAGS.end_year,
    )
    if os.path.exists("http_cache.sqlite"):
        try:
            os.remove("http_cache.sqlite")
        except OSError:
            pass
    logging.info(
        "Successfully generated all 23 Demographic raw input CSVs in %s "
        "(National: %s..%s, Sub-National: %s..%s).",
        FLAGS.output_dir,
        nat_years[0],
        nat_years[-1],
        sub_years[0],
        sub_years[-1],
    )


def _decode_json_response(content_bytes: Any,
                          empty_error: str) -> Dict[str, Any]:
    """Validates and decodes a JSON payload returned by download_util.request_url."""
    if not content_bytes:
        raise RuntimeError(empty_error)
    if isinstance(content_bytes, dict):
        return content_bytes
    text = (content_bytes.decode("utf-8-sig") if isinstance(
        content_bytes, bytes) else str(content_bytes))
    return json.loads(text)


def _fetch_var_map(api_url: str) -> Dict[str, Dict[str, Any]]:
    """Fetches SCB table metadata and indexes variables by their code."""
    meta = fetch_metadata(api_url)
    return {v["code"]: v for v in meta.get("variables", [])}


def _select_years(
    tid_values: Sequence[str],
    min_year: int,
    end_year: Optional[int],
    year_cap: Optional[int] = None,
) -> List[str]:
    """Filters and sorts numeric SCB year strings within [min_year, max_year]."""
    bounds = [b for b in (end_year, year_cap) if b is not None]
    max_year = min(bounds) if bounds else None
    return sorted(
        (y for y in tid_values if y.isdigit() and int(y) >= min_year and
         (max_year is None or int(y) <= max_year)),
        key=int,
    )


def _extract_sex_items(
    var_map: Mapping[str, Dict[str, Any]],
) -> Tuple[List[Tuple[str, str]], List[str]]:
    """Extracts (code, label) pairs and code list for sex codes '1' and '2'."""
    kon = var_map["Kon"]
    sex_items = [
        (c, t.strip())
        for c, t in zip(kon["values"], kon.get("valueTexts", kon["values"]))
        if c in ("1", "2")
    ]
    return sex_items, [c for c, _ in sex_items]


def _parse_int_value(raw_val: Any) -> int:
    """Parses a numeric string from SCB API, treating '..' or '-' as 0."""
    if raw_val is None:
        return 0
    val_str = str(raw_val).strip()
    if not val_str or val_str in ("..", "-", ".", "None"):
        return 0
    try:
        return int(float(val_str))
    except ValueError:
        return 0


def _age_to_bracket(age_code: str, max_open_age: int) -> Optional[str]:
    """Maps a single-year SCB age code ('0'..'110+' or '100+1') to its 10-year age bracket label."""
    code = age_code.strip()
    digits = "100" if code == "100+1" else code.removesuffix("+")
    if not digits.isdigit():
        return None
    age = int(digits)
    if age < 5:
        return "0-4 år"
    if age >= max_open_age:
        return f"{max_open_age}+ år"
    low = ((age - 5) // 10) * 10 + 5
    return f"{low}-{low + 9} år"


def _build_age_plan(
    available_ages: Sequence[str],
    max_open_age: int,
    tot_candidates: Sequence[str],
) -> _AgePlan:
    """Builds single-year age mappings, ordered brackets, and query codes for a table."""
    single_ages: List[str] = []
    code_to_bracket: Dict[str, str] = {}
    for age_code in available_ages:
        bracket = _age_to_bracket(age_code, max_open_age=max_open_age)
        if bracket is not None:
            single_ages.append(age_code)
            code_to_bracket[age_code] = bracket

    tot_age = next((c for c in tot_candidates if c in available_ages), None)
    query_ages = tuple(single_ages) + ((tot_age,) if tot_age else ())
    return _AgePlan(
        single_ages=tuple(single_ages),
        code_to_bracket=code_to_bracket,
        brackets=tuple(dict.fromkeys(code_to_bracket.values())),
        tot_age=tot_age,
        query_ages=query_ages,
    )


def _fetch_national_period(
    api_url: str,
    years: Sequence[str],
    age_plan: _AgePlan,
    all_sexes: Sequence[str],
    contents_code: str,
    bracket_sex_year: Dict[Tuple[str, str, str], int],
    total_sex_year: Dict[Tuple[str, str], int],
) -> None:
    """Fetches and accumulates national population counts in 60-year chunks."""
    for i in range(0, len(years), 60):
        data = query_scb_chunk(
            api_url,
            [
                ("Alder", age_plan.query_ages),
                ("Kon", all_sexes),
                ("ContentsCode", [contents_code]),
                ("Tid", years[i:i + 60]),
            ],
        )
        for row in data:
            age_code, sex_code, year = row["key"][:3]
            val = _parse_int_value(row["values"][0])
            if age_plan.tot_age is not None and age_code == age_plan.tot_age:
                total_sex_year[(sex_code, year)] += val
                continue
            bracket = age_plan.code_to_bracket.get(age_code)
            if bracket is None:
                continue
            bracket_sex_year[(bracket, sex_code, year)] += val
            if age_plan.tot_age is None:
                total_sex_year[(sex_code, year)] += val


def _write_national_csvs(
    output_dir: str,
    all_years: Sequence[str],
    sex_items: Sequence[Tuple[str, str]],
    age_brackets: Sequence[str],
    bracket_sex_year: Mapping[Tuple[str, str, str], int],
    total_sex_year: Mapping[Tuple[str, str], int],
) -> None:
    """Writes the 4 national demographic wide-format CSV files."""
    # 1. population_country.csv
    _write_csv(
        os.path.join(output_dir, "population_country.csv"),
        _build_sheet(
            "Folkmängd efter år",
            [],
            all_years,
            [[""] + [
                str(sum(total_sex_year[(s, y)]
                        for s, _ in sex_items))
                for y in all_years
            ]],
        ),
    )

    # 2. population_gender_country.csv
    _write_csv(
        os.path.join(output_dir, "population_gender_country.csv"),
        _build_sheet(
            "Folkmängd efter kön och år",
            ["kön"],
            all_years,
            [[sex_label] +
             [str(total_sex_year[(sex_code, y)])
              for y in all_years]
             for sex_code, sex_label in sex_items],
        ),
    )

    # 3. population_age_country.csv
    _write_csv(
        os.path.join(output_dir, "population_age_country.csv"),
        _build_sheet(
            "Folkmängd efter ålder och år",
            ["ålder"],
            all_years,
            [[b] + [
                str(sum(bracket_sex_year[(b, s, y)]
                        for s, _ in sex_items))
                for y in all_years
            ]
             for b in age_brackets],
        ),
    )

    # 4. population_age_gender_country.csv
    _write_csv(
        os.path.join(output_dir, "population_age_gender_country.csv"),
        _build_sheet(
            "Folkmängd efter ålder, kön och år",
            ["ålder", "kön"],
            all_years,
            [[b, sex_label] +
             [str(bracket_sex_year[(b, sex_code, y)])
              for y in all_years]
             for b in age_brackets
             for sex_code, sex_label in sex_items],
        ),
    )


def _load_nuts_hierarchy(
    places_csv_path: str,
) -> Tuple[Dict[str, Tuple[str, str, str]], Dict[str, List[str]]]:
    """Loads NUTS1/2/3 region lists and County-name -> (NUTS3, NUTS2, NUTS1) map from places CSV."""
    nuts_code_to_label: Dict[str, str] = {}
    nuts_groups: Dict[str, List[str]] = {"nuts1": [], "nuts2": [], "nuts3": []}

    with open(places_csv_path, "r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            place_name = row["place_name"].strip()
            dcid = row["dcid"].strip()
            if not dcid.startswith("nuts/SE"):
                continue
            nuts_code = dcid.removeprefix("nuts/")
            nuts_code_to_label[nuts_code] = place_name
            if len(nuts_code) == 3:
                nuts_groups["nuts1"].append(place_name)
            elif len(nuts_code) == 4:
                nuts_groups["nuts2"].append(place_name)
            elif len(nuts_code) == 5:
                nuts_groups["nuts3"].append(place_name)

    county_name_to_nuts: Dict[str, Tuple[str, str, str]] = {}
    for nuts3_label in nuts_groups["nuts3"]:
        nuts3_code, county_name = nuts3_label.split(" ", 1)
        nuts2_label = nuts_code_to_label[nuts3_code[:4]]
        nuts1_label = nuts_code_to_label[nuts3_code[:3]]
        county_name_to_nuts[county_name] = (nuts3_label, nuts2_label,
                                            nuts1_label)

    return county_name_to_nuts, nuts_groups


def _parse_subnational_regions(
    var_map: Mapping[str, Dict[str, Any]],
    county_name_to_nuts: Mapping[str, Tuple[str, str, str]],
) -> _SubnationalRegions:
    """Extracts and validates the 21 counties and 290 municipalities from SCB Region metadata."""
    county_codes: List[str] = []
    county_code_to_nuts: Dict[str, Tuple[str, str, str]] = {}
    muni_codes: List[str] = []
    muni_code_to_label: Dict[str, str] = {}

    for code, text in zip(var_map["Region"]["values"],
                          var_map["Region"]["valueTexts"]):
        if code == "00":
            continue
        clean_text = text.removeprefix(code).strip()
        if len(code) == 2 and clean_text in county_name_to_nuts:
            county_codes.append(code)
            county_code_to_nuts[code] = county_name_to_nuts[clean_text]
        elif len(code) == 4:
            muni_codes.append(code)
            muni_code_to_label[code] = f"{code} {clean_text}"

    if len(county_codes) != 21 or len(muni_codes) != 290:
        raise RuntimeError(
            f"Expected 21 counties and 290 municipalities in SCB metadata, "
            f"found {len(county_codes)} counties and {len(muni_codes)} municipalities."
        )

    return _SubnationalRegions(
        county_codes=tuple(county_codes),
        county_code_to_nuts=county_code_to_nuts,
        muni_codes=tuple(muni_codes),
        muni_code_to_label=muni_code_to_label,
    )


def _fetch_subnational_counties(
    api_url: str,
    years: Sequence[str],
    regions: _SubnationalRegions,
    all_marital: Sequence[str],
    age_plan: _AgePlan,
    all_sexes: Sequence[str],
    contents_code: str,
    ms_sex_year: Dict[Tuple[str, str, str, str], int],
    age_ms_sex_year: Dict[Tuple[str, str, str, str, str], int],
) -> None:
    """Fetches and accumulates county-level counts rolled up to NUTS1/2/3 in 5-year chunks."""
    for i in range(0, len(years), 5):
        data = query_scb_chunk(
            api_url,
            [
                ("Region", regions.county_codes),
                ("Civilstand", all_marital),
                ("Alder", age_plan.query_ages),
                ("Kon", all_sexes),
                ("ContentsCode", [contents_code]),
                ("Tid", years[i:i + 5]),
            ],
        )
        for row in data:
            c_code, ms_code, age_code, sex_code, year = row["key"][:5]
            val = _parse_int_value(row["values"][0])
            if age_plan.tot_age is not None and age_code == age_plan.tot_age:
                for reg_label in regions.county_code_to_nuts[c_code]:
                    ms_sex_year[(reg_label, ms_code, sex_code, year)] += val
                continue
            bracket = age_plan.code_to_bracket.get(age_code)
            if bracket is None:
                continue
            for reg_label in regions.county_code_to_nuts[c_code]:
                age_ms_sex_year[(reg_label, ms_code, bracket, sex_code,
                                 year)] += val
                if age_plan.tot_age is None:
                    ms_sex_year[(reg_label, ms_code, sex_code, year)] += val


def _fetch_subnational_municipalities(
    api_url: str,
    years: Sequence[str],
    regions: _SubnationalRegions,
    all_marital: Sequence[str],
    age_plan: _AgePlan,
    all_sexes: Sequence[str],
    contents_code: str,
    ms_sex_year: Dict[Tuple[str, str, str, str], int],
) -> None:
    """Fetches and accumulates municipality-level counts."""
    if age_plan.tot_age is not None:
        muni_ages: Sequence[str] = (age_plan.tot_age,)
        muni_year_chunk = 20
    else:
        muni_ages = age_plan.single_ages
        muni_year_chunk = 1

    for i in range(0, len(years), muni_year_chunk):
        data = query_scb_chunk(
            api_url,
            [
                ("Region", regions.muni_codes),
                ("Civilstand", all_marital),
                ("Alder", muni_ages),
                ("Kon", all_sexes),
                ("ContentsCode", [contents_code]),
                ("Tid", years[i:i + muni_year_chunk]),
            ],
        )
        for row in data:
            m_code, ms_code, _, sex_code, year = row["key"][:5]
            reg_label = regions.muni_code_to_label[m_code]
            ms_sex_year[(reg_label, ms_code, sex_code,
                         year)] += _parse_int_value(row["values"][0])


def _write_subnational_csvs(
    output_dir: str,
    all_years: Sequence[str],
    region_groups: Mapping[str, Sequence[str]],
    marital_items: Sequence[Tuple[str, str]],
    sex_items: Sequence[Tuple[str, str]],
    age_brackets: Sequence[str],
    ms_sex_year: Mapping[Tuple[str, str, str, str], int],
    age_ms_sex_year: Mapping[Tuple[str, str, str, str, str], int],
) -> None:
    """Writes the 19 sub-national demographic wide-format CSV files."""
    title = "Folkmängd efter region, civilstånd, ålder, kön och år"

    for geo, regions in region_groups.items():
        # 1. population_{geo}.csv
        _write_csv(
            os.path.join(output_dir, f"population_{geo}.csv"),
            _build_sheet(
                title,
                ["region"],
                all_years,
                [[reg] + [
                    str(
                        sum(ms_sex_year[(reg, ms_c, s_c, y)]
                            for ms_c, _ in marital_items
                            for s_c, _ in sex_items))
                    for y in all_years
                ]
                 for reg in regions],
            ),
        )

        # 2. population_gender_{geo}.csv
        _write_csv(
            os.path.join(output_dir, f"population_gender_{geo}.csv"),
            _build_sheet(
                title,
                ["region", "kön"],
                all_years,
                [[reg, sex_label] + [
                    str(
                        sum(ms_sex_year[(reg, ms_c, sex_code, y)]
                            for ms_c, _ in marital_items))
                    for y in all_years
                ]
                 for reg in regions
                 for sex_code, sex_label in sex_items],
            ),
        )

        # 3. population_maritalstatus_{geo}.csv
        _write_csv(
            os.path.join(output_dir, f"population_maritalstatus_{geo}.csv"),
            _build_sheet(
                title,
                ["region", "civilstånd"],
                all_years,
                [[reg, ms_label] + [
                    str(
                        sum(ms_sex_year[(reg, ms_code, s_c, y)]
                            for s_c, _ in sex_items))
                    for y in all_years
                ]
                 for reg in regions
                 for ms_code, ms_label in marital_items],
            ),
        )

        # 4. population_maritalstatus_gender_{geo}.csv
        _write_csv(
            os.path.join(output_dir,
                         f"population_maritalstatus_gender_{geo}.csv"),
            _build_sheet(
                title,
                ["region", "civilstånd", "kön"],
                all_years,
                [[reg, ms_label, sex_label] + [
                    str(ms_sex_year[(reg, ms_code, sex_code, y)])
                    for y in all_years
                ]
                 for reg in regions
                 for ms_code, ms_label in marital_items
                 for sex_code, sex_label in sex_items],
            ),
        )

        # 5. population_age_maritalstatus_gender_{geo}.csv (nuts1, nuts2, nuts3)
        if geo in ("nuts1", "nuts2", "nuts3"):
            _write_csv(
                os.path.join(output_dir,
                             f"population_age_maritalstatus_gender_{geo}.csv"),
                _build_sheet(
                    title,
                    ["region", "civilstånd", "ålder", "kön"],
                    all_years,
                    [[reg, ms_label, b, sex_label] + [
                        str(age_ms_sex_year[(reg, ms_code, b, sex_code, y)])
                        for y in all_years
                    ]
                     for reg in regions
                     for ms_code, ms_label in marital_items
                     for b in age_brackets
                     for sex_code, sex_label in sex_items],
                ),
            )


def _write_csv(file_path: str, rows: Sequence[Sequence[str]]) -> None:
    """Atomically writes rows to a UTF-8 CSV file."""
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    tmp_path = f"{file_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerows(rows)
    if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        raise RuntimeError(f"Generated empty CSV file: {tmp_path}")
    os.replace(tmp_path, file_path)
    logging.info("Wrote %s (%d rows)", file_path, len(rows))


def _build_sheet(
    title: str,
    dim_headers: Sequence[str],
    years: Sequence[str],
    data_rows: Sequence[Sequence[str]],
) -> List[List[str]]:
    """Constructs a 3-header-row SCB wide-format table."""
    total_cols = max(1, len(dim_headers)) + len(years)
    header_row = (list(dim_headers) if dim_headers else [""]) + list(years)
    return [
        [title] + [""] * (total_cols - 1),
        [""] * total_cols,
        header_row,
        *[list(r) for r in data_rows],
    ]


def _define_flags() -> None:
    """Defines command-line flags for this script."""
    flags.DEFINE_string(
        "output_dir",
        os.path.join(_SCRIPT_DIR, "input_files"),
        "Output directory for generated raw wide-format CSV files.",
        allow_override=True,
    )
    flags.DEFINE_string(
        "places_resolved_csv",
        os.path.join(_SCRIPT_DIR, "sweden_places_resolved.csv"),
        "Path to sweden_places_resolved.csv used to derive NUTS1/NUTS2/NUTS3 hierarchy.",
    )
    flags.DEFINE_integer(
        "start_year_national",
        1860,
        "First year to include for National BefolkningR1860N files.",
    )
    flags.DEFINE_integer(
        "start_year_subnational",
        1968,
        "First year to include for Sub-National BefolkningNy files.",
    )
    flags.DEFINE_integer(
        "end_year",
        None,
        "Optional last year to include (defaults to latest available year in SCB API).",
    )


if __name__ == "__main__":
    _define_flags()
    app.run(main)
