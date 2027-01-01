# Copyright 2027 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Indian State/UT and LGD district resolution for India NHM HMIS imports."""

from collections import Counter
import csv
import difflib
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

# Canonical mapping from HMIS State/UT labels (normalized lowercase) to ISO 3166-2 codes.
INDIA_STATE_ISO_CODES: Dict[str, str] = {
    'all india': 'IN',
    'all-india': 'IN',
    'andhra pradesh': 'IN-AP',
    'andhra pradesh old': 'IN-AP',
    'arunachal pradesh': 'IN-AR',
    'assam': 'IN-AS',
    'bihar': 'IN-BR',
    'chattisgarh': 'IN-CT',
    'chhattisgarh': 'IN-CT',
    'goa': 'IN-GA',
    'gujarat': 'IN-GJ',
    'haryana': 'IN-HR',
    'himachal pradesh': 'IN-HP',
    'jharkhand': 'IN-JH',
    'jharkhand#': 'IN-JH',
    'karnataka': 'IN-KA',
    'kerala': 'IN-KL',
    'madhya pradesh': 'IN-MP',
    'madhya pradesh#': 'IN-MP',
    'maharashtra': 'IN-MH',
    'manipur': 'IN-MN',
    'meghalaya': 'IN-ML',
    'mizoram': 'IN-MZ',
    'nagaland': 'IN-NL',
    'nagaland#': 'IN-NL',
    'odisha': 'IN-OR',
    'orissa': 'IN-OR',
    'punjab': 'IN-PB',
    'rajasthan': 'IN-RJ',
    'sikkim': 'IN-SK',
    'tamil nadu': 'IN-TN',
    'tamilnadu': 'IN-TN',
    'telengana': 'IN-TG',
    'telangana': 'IN-TG',
    'tripura': 'IN-TR',
    'uttarakhand': 'IN-UT',
    'uttaranchal': 'IN-UT',
    'uttar pradesh': 'IN-UP',
    'west bengal': 'IN-WB',
    'andaman and nicobar islands': 'IN-AN',
    'andaman & nicobar islands': 'IN-AN',
    'andaman & n. island': 'IN-AN',
    'andaman & n island': 'IN-AN',
    'a & n islands': 'IN-AN',
    'chandigarh': 'IN-CH',
    'dadra and nagar haveli': 'IN-DN',
    'dadra & nagar haveli': 'IN-DN',
    'dadar nagar haveli': 'IN-DN',
    'daman and diu': 'IN-DD',
    'daman & diu': 'IN-DD',
    'dadra and nagar haveli and daman and diu': 'IN-DN_DD',
    'the dadra and nagar haveli and daman and diu': 'IN-DN_DD',
    'dnh & dd': 'IN-DN_DD',
    'delhi': 'IN-DL',
    'nct of delhi': 'IN-DL',
    'jammu and kashmir': 'IN-JK',
    'jammu & kashmir': 'IN-JK',
    'ladakh': 'IN-LA',
    'lakshadweep': 'IN-LD',
    'lakshwadeep': 'IN-LD',
    'pondicherry': 'IN-PY',
    'puducherry': 'IN-PY',
    'puduchery': 'IN-PY',
}

# Canonical Data Commons DCIDs for India and all Indian States/UTs (KG-verified).
INDIA_ISO_TO_DCID: Dict[str, str] = {
    'IN': 'country/IND',
    'IN-AN': 'wikidataId/Q40888',
    'IN-AP': 'wikidataId/Q1159',
    'IN-AR': 'wikidataId/Q1162',
    'IN-AS': 'wikidataId/Q1164',
    'IN-BR': 'wikidataId/Q1165',
    'IN-CH': 'wikidataId/Q43433',
    'IN-CT': 'wikidataId/Q1168',
    'IN-DD': 'wikidataId/Q66710',
    'IN-DL': 'wikidataId/Q1353',
    'IN-DN': 'wikidataId/Q46107',
    'IN-DN_DD': 'wikidataId/Q77997266',
    'IN-GA': 'wikidataId/Q1171',
    'IN-GJ': 'wikidataId/Q1061',
    'IN-HP': 'wikidataId/Q1177',
    'IN-HR': 'wikidataId/Q1174',
    'IN-JH': 'wikidataId/Q1184',
    'IN-JK': 'wikidataId/Q66278313',
    'IN-KA': 'wikidataId/Q1185',
    'IN-KL': 'wikidataId/Q1186',
    'IN-LA': 'wikidataId/Q200667',
    'IN-LD': 'wikidataId/Q26927',
    'IN-MH': 'wikidataId/Q1191',
    'IN-ML': 'wikidataId/Q1195',
    'IN-MN': 'wikidataId/Q1193',
    'IN-MP': 'wikidataId/Q1188',
    'IN-MZ': 'wikidataId/Q1502',
    'IN-NL': 'wikidataId/Q1599',
    'IN-OR': 'wikidataId/Q22048',
    'IN-PB': 'wikidataId/Q22424',
    'IN-PY': 'wikidataId/Q66743',
    'IN-RJ': 'wikidataId/Q1437',
    'IN-SK': 'wikidataId/Q1505',
    'IN-TG': 'wikidataId/Q677037',
    'IN-TN': 'wikidataId/Q1445',
    'IN-TR': 'wikidataId/Q1363',
    'IN-UP': 'wikidataId/Q1498',
    'IN-UT': 'wikidataId/Q1499',
    'IN-WB': 'wikidataId/Q1356',
}

# Canonical mapping from ISO 3166-2 State/UT codes to uppercase StateName values
# in india_nhm_lgd_districts.csv (used to normalize explicit State columns).
INDIA_ISO_TO_LGD_STATE_NAME: Dict[str, str] = {
    'IN-AN': 'ANDAMAN AND NICOBAR ISLANDS',
    'IN-AP': 'ANDHRA PRADESH',
    'IN-AR': 'ARUNACHAL PRADESH',
    'IN-AS': 'ASSAM',
    'IN-BR': 'BIHAR',
    'IN-CH': 'CHANDIGARH',
    'IN-CT': 'CHHATTISGARH',
    'IN-DD': 'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
    'IN-DL': 'DELHI',
    'IN-DN': 'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
    'IN-DN_DD': 'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
    'IN-GA': 'GOA',
    'IN-GJ': 'GUJARAT',
    'IN-HP': 'HIMACHAL PRADESH',
    'IN-HR': 'HARYANA',
    'IN-JH': 'JHARKHAND',
    'IN-JK': 'JAMMU AND KASHMIR',
    'IN-KA': 'KARNATAKA',
    'IN-KL': 'KERALA',
    'IN-LA': 'LADAKH',
    'IN-LD': 'LAKSHADWEEP',
    'IN-MH': 'MAHARASHTRA',
    'IN-ML': 'MEGHALAYA',
    'IN-MN': 'MANIPUR',
    'IN-MP': 'MADHYA PRADESH',
    'IN-MZ': 'MIZORAM',
    'IN-NL': 'NAGALAND',
    'IN-OR': 'ODISHA',
    'IN-PB': 'PUNJAB',
    'IN-PY': 'PUDUCHERRY',
    'IN-RJ': 'RAJASTHAN',
    'IN-SK': 'SIKKIM',
    'IN-TG': 'TELANGANA',
    'IN-TN': 'TAMIL NADU',
    'IN-TR': 'TRIPURA',
    'IN-UP': 'UTTAR PRADESH',
    'IN-UT': 'UTTARAKHAND',
    'IN-WB': 'WEST BENGAL',
}

# Explicit (STATE_UPPER, DISTRICT_UPPER) -> 3-digit LGD code overrides for historical
# district renames and twin district names across states.
EXPLICIT_DISTRICT_ALIASES: Dict[Tuple[str, str], str] = {
    ('ANDHRA PRADESH', 'NELLORE'): '515',
    ('ASSAM', 'NORTH CACHAR HILLS'): '299',
    ('CHHATTISGARH', 'KAWARDHA'): '382',
    ('DELHI', 'EAST'): '078',
    ('DELHI', 'NORTH'): '080',
    ('DELHI', 'SOUTH'): '083',
    ('DELHI', 'WEST'): '085',
    ('KARNATAKA', 'BIJAPUR'): '530',
    ('MAHARASHTRA', 'RAIGARH'): '491',
    ('SIKKIM', 'EAST'): '225',
    ('SIKKIM', 'NORTH'): '226',
    ('SIKKIM', 'SOUTH'): '227',
    ('SIKKIM', 'WEST'): '228',
    ('UTTAR PRADESH', 'ALLAHABAD'): '120',
    ('UTTAR PRADESH', 'FAIZABAD'): '140',
    ('UTTAR PRADESH', 'SANT KABIR NAGAR'): '178',
    ('UTTAR PRADESH', 'SANT RAVIDAS NAGAR'): '179',
    ('UTTARAKHAND', 'GARHWAL'): '052',
    ('WEST BENGAL', 'HAORA'): '313',
    ('WEST BENGAL', 'NORTH 24 PARGANAS'): '303',
    ('WEST BENGAL', 'NORTH TWENTY FOUR PARGANAS'): '303',
    ('WEST BENGAL', 'SOUTH 24 PARGANAS'): '304',
    ('WEST BENGAL', 'SOUTH TWENTY FOUR PARGANAS'): '304',
}

# Mizoram HMIS splits Aizawl district into two sub-district health zones
# (Aizawl East and Aizawl West) without individual LGD codes; percentages cannot be
# summed across sub-zones without denominators and emitting one zone under full-district
# LGD 261 would undercount Aizawl. Exclude these two sub-district rows explicitly.
EXCLUDED_SUBDISTRICT_HEALTH_ZONES: Set[str] = {
    'AIZAWL EAST',
    'AIZAWL WEST',
}

_SIKKIM_DISTRICTS_UPPER: Set[str] = {
    'EAST',
    'NORTH',
    'SOUTH',
    'WEST',
    'EAST DISTRICT',
    'NORTH DISTRICT',
    'SOUTH DISTRICT',
    'WEST DISTRICT',
    'EAST SIKKIM',
    'NORTH SIKKIM',
    'SOUTH SIKKIM',
    'WEST SIKKIM',
}

# Cross-state fallbacks covering administrative splits and mergers across years.
_HISTORICAL_STATE_FALLBACKS: Dict[str, str] = {
    'JAMMU AND KASHMIR':
        'LADAKH',
    'LADAKH':
        'JAMMU AND KASHMIR',
    'ANDHRA PRADESH':
        'TELANGANA',
    'TELANGANA':
        'ANDHRA PRADESH',
    'DADRA AND NAGAR HAVELI':
        'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
    'DAMAN AND DIU':
        'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
    'DADRA AND NAGAR HAVELI AND DAMAN AND DIU':
        'THE DADRA AND NAGAR HAVELI AND DAMAN AND DIU',
}

_NON_ALNUM_RE = re.compile(r'[^A-Z0-9]+')


def normalize_lgd_state_name(raw_state: str) -> str:
    """Normalizes a raw State/UT label to the canonical uppercase LGD StateName."""
    cleaned = str(raw_state).strip()
    if not cleaned:
        return ''
    iso_code = INDIA_STATE_ISO_CODES.get(cleaned.lower())
    if iso_code and iso_code in INDIA_ISO_TO_LGD_STATE_NAME:
        return INDIA_ISO_TO_LGD_STATE_NAME[iso_code]
    return cleaned.upper()


class LgdDistrictResolver:
    """Deterministic state-aware resolver mapping HMIS district names to LGD codes and DCIDs."""

    def __init__(self, lgd_csv_path: str):
        self.state_to_entries: Dict[str, List[Tuple[str, str, str]]] = {}
        self.dname_to_states: Dict[str, Set[str]] = {}
        self.valid_codes: Set[str] = set()
        self.code_to_dcid: Dict[str, str] = {}
        self._load(lgd_csv_path)

    def infer_block_state(self, district_names: Sequence[str]) -> str:
        """Infers the Indian State/UT name for a contiguous block of districts."""
        upper_names = [d.upper().strip() for d in district_names if d.strip()]
        if upper_names and set(upper_names) <= _SIKKIM_DISTRICTS_UPPER and len(
                upper_names) <= 4:
            return 'SIKKIM'
        votes: Counter = Counter()
        all_keys = list(self.dname_to_states.keys())
        for dname in upper_names:
            states = self.dname_to_states.get(dname)
            if states is None:
                matches = difflib.get_close_matches(dname,
                                                    all_keys,
                                                    n=1,
                                                    cutoff=0.85)
                if matches:
                    states = self.dname_to_states[matches[0]]
            if states:
                votes.update(states)
        if not votes:
            return 'UNKNOWN'
        return votes.most_common(1)[0][0]

    def resolve(self, state: str, raw_district_name: str) -> Optional[str]:
        """Resolves (state, raw_district_name) to a 3-digit LGD code, or None."""
        st_upper = normalize_lgd_state_name(state)
        du = raw_district_name.upper().strip()
        if (st_upper, du) in EXPLICIT_DISTRICT_ALIASES:
            return EXPLICIT_DISTRICT_ALIASES[(st_upper, du)]

        candidate_states = [st_upper]
        fallback_state = _HISTORICAL_STATE_FALLBACKS.get(st_upper)
        if fallback_state:
            candidate_states.append(fallback_state)

        exact_map: Dict[str, str] = {}
        alnum_map: Dict[str, str] = {}
        name_map: Dict[str, str] = {}
        alt_map: Dict[str, str] = {}
        for cand in candidate_states:
            for dname, alt, code in self.state_to_entries.get(cand, []):
                exact_map.setdefault(dname, code)
                alnum_map.setdefault(_NON_ALNUM_RE.sub('', dname), code)
                name_map.setdefault(dname, code)
                if alt:
                    exact_map.setdefault(alt, code)
                    alnum_map.setdefault(_NON_ALNUM_RE.sub('', alt), code)
                    alt_map.setdefault(alt, code)

        # 1. Exact match on canonical DistrictName or AlternateLabel.
        if du in exact_map:
            return exact_map[du]

        # 2. Alphanumeric-normalized match within candidate state(s).
        du_alnum = _NON_ALNUM_RE.sub('', du)
        if du_alnum in alnum_map:
            return alnum_map[du_alnum]

        # 3. State-scoped fuzzy fallback for minor HMIS spelling variations
        #    (e.g., 'Anugul' vs 'Angul', 'Bagalkote' vs 'Bagalkot').
        close = difflib.get_close_matches(du, name_map, n=1, cutoff=0.78)
        if close:
            return name_map[close[0]]
        close_alt = difflib.get_close_matches(du, alt_map, n=1, cutoff=0.78)
        if close_alt:
            return alt_map[close_alt[0]]
        return None

    def _load(self, lgd_csv_path: str) -> None:
        with open(lgd_csv_path, mode='r', encoding='utf-8', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                state = row['StateName'].strip().upper()
                code = row['DistrictCode'].strip().zfill(3)
                dname = row['DistrictName'].strip().upper()
                alt = (row.get('AlternateLabel') or '').strip().upper()
                dcid = (row.get('dcid') or '').strip()
                if not dcid:
                    raise ValueError(
                        f'Missing DCID for LGD district code {code} ({state} / {dname}) in {lgd_csv_path}'
                    )
                if code in self.code_to_dcid and self.code_to_dcid[code] != dcid:
                    raise ValueError(
                        f'Conflicting DCIDs for LGD district code {code} in {lgd_csv_path}: '
                        f'{self.code_to_dcid[code]} vs {dcid}')
                self.valid_codes.add(code)
                self.code_to_dcid[code] = dcid
                self.state_to_entries.setdefault(state, []).append(
                    (dname, alt, code))
                self.dname_to_states.setdefault(dname, set()).add(state)
                if alt:
                    self.dname_to_states.setdefault(alt, set()).add(state)
        if not self.valid_codes:
            raise ValueError(
                f'Loaded 0 districts from LGD crosswalk: {lgd_csv_path}')
