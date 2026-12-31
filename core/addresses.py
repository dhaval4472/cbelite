"""Offline Manitoba address suggestions. No private search terms leave CB Elite."""
import csv
import gzip
import json
import re
import unicodedata
from collections import defaultdict
from functools import cache, lru_cache
from pathlib import Path

STREET_TYPES = {
    'AVE': 'Avenue', 'BLVD': 'Boulevard', 'BOUL': 'Boulevard', 'CIR': 'Circle', 'CRES': 'Crescent',
    'CRT': 'Court', 'DR': 'Drive', 'HWY': 'Highway', 'PKY': 'Parkway',
    'PL': 'Place', 'RD': 'Road', 'ST': 'Street', 'TERR': 'Terrace',
    'GDNS': 'Gardens', 'SQ': 'Square', 'PT': 'Point', 'PK': 'Park',
    'TRL': 'Trail', 'CT': 'Court', 'LN': 'Lane', 'CVE': 'Cove', 'PKWY': 'Parkway',
    'CR': 'Crescent', 'TER': 'Terrace', 'CL': 'Close',
}

REGISTER = Path(__file__).with_name('data') / 'manitoba.tsv.gz'
VERIFIED = REGISTER.with_name('winnipeg_verified.csv')
POSSIBLE = REGISTER.with_name('winnipeg_possible.tsv.gz')
UNIT = r'[\w&./-]+'
CIVIC = re.compile(
    rf'^(?:(?:#?({UNIT})\s*-\s*)|(?:(?:unit|suite|apt\.?)\s*#?|#)({UNIT}),?\s+)?'
    r'(\d+(?: ?[a-z]| 1/2[a-z]?)?),?\s+'
)
TRAILING_UNIT = re.compile(rf',?\s+(?:(?:unit|suite|apt\.?)\s*#?|#)({UNIT})(?=,|$)')
WINNIPEG = re.compile(
    r'\b(?:winnipeg|wpg)\b(?:[ ,]+(?:mb|manitoba)\b)?'
    r'(?:[ ,]+(r\d[a-z][ -]?\d[a-z]\d))?(?:[ ,]+canada)?$'
)
POSTAL_CODE = re.compile(r'R[0-9](?:[ABCEGHJ-NPRSTVWXYZ][0-9]){2}')


def _key(text):
    text = unicodedata.normalize('NFKD', text.casefold())
    return re.sub('[^a-z0-9]', '', text)


def street_key(text):
    """Compare common suffixes consistently while keeping unit and house numbers distinct."""
    text = unicodedata.normalize('NFKD', (text or '').casefold()).encode('ascii', 'ignore').decode()
    words = re.findall('[a-z0-9]+', text.replace("'", '').replace('’', ''))
    return ' '.join(STREET_TYPES.get(word.upper(), word).casefold() for word in words)


def _verified_codes(path):
    """Read office-verified matches in the local missing-address CSV format."""
    codes = defaultdict(dict)
    if not path.is_file():
        return codes
    with path.open(encoding='utf-8-sig', newline='') as source:
        for row in csv.DictReader(source):
            if row.get('City') != 'Winnipeg' or row.get('Province') != 'MB':
                continue
            code = (row.get('Postal Code') or '').upper().replace(' ', '')
            address = (row.get('Address') or '').strip().casefold()
            civic = CIVIC.match(address)
            if not civic or not POSTAL_CODE.fullmatch(code):
                continue
            street = codes[address[civic.end():]]
            key = (civic[3].upper(), civic[1] or civic[2] or '')
            street[key] = code if street.get(key, code) == code else ''
    return codes


@cache
def _streets(register=REGISTER, verified=VERIFIED):
    # Never cache a user's search or results. Fill only existing blank entries,
    # before indexing, so a postal-code search finds the same address.
    corrections = _verified_codes(verified)
    streets = []
    with gzip.open(register, 'rt', encoding='utf-8') as source:
        for line in source:
            street, city, homes = line.split('\t')
            if city == 'Winnipeg' and (codes := corrections.get(street.casefold())):
                numbers = json.loads(homes)
                for (number, unit), code in codes.items():
                    for entry in numbers.get(number, ()):
                        if not entry[1] and entry[0].casefold() == unit:
                            entry[1] = code
                homes = json.dumps(numbers, separators=(',', ':'))
            words = street.split()
            suffix = -2 if words[-1] in ('N', 'S', 'E', 'W', 'NW', 'SW', 'NE', 'SE') and len(words) > 2 else -1
            if words[suffix] in STREET_TYPES.values():
                del words[suffix]
            short = ' '.join(words)
            key = street_key(street).replace(' ', '') + _key(city)
            streets.append((key, _key(short + city), street, city, homes))
    return streets


@cache
def _street_groups():
    groups = defaultdict(list)
    for row in _streets():
        key, short = row[:2]
        for prefix in {key[:3], short[:3]}:
            groups[prefix].append(row)
    return groups


# Typing more letters often looks up the same streets. Cache index data only.
@lru_cache(maxsize=16)
def _homes(data):
    return json.loads(data)


def _search_text(text):
    """Keep the civic part of pasted Winnipeg addresses, including the suite."""
    text = ' '.join(text.casefold().split()).strip(' ,')
    text = re.sub('[‐‑–—−]', '-', text)
    text = re.sub(r'[ ,]+r\d[a-z][ -]?\d[a-z]\d(?:[ ,]+canada)?$', '', text)
    location = WINNIPEG.search(text) or re.search(r'\b(?:mb|manitoba)(?:[ ,]+canada)?$', text)
    if location:
        # Winnipeg and Manitoba are also street names (856A Winnipeg Ave).
        civic = CIVIC.match(text)
        start = civic.end() if civic else 0
        if text[start:location.start()].strip(' ,'):
            text = text[:location.start()].rstrip(' ,')
    # 89Youngstown, #89 Youngstown, Youngstown Rd 89.
    text = re.sub(r'^(\d+)(?=[a-z]{2}[^ -]*(?: |$))', r'\1 ', text)
    text = re.sub(r'^#\s*(?=\d+\s+[a-z])', '', text)
    if match := re.fullmatch(r'([a-z][^\d,]*?)[, ]+(\d+[a-z]?)', text):
        text = f'{match[2]} {match[1]}'
    # Keep compound identifiers (1-2-1361) intact.
    text = re.sub(r'^(?:unit|suite|apt\.?)\s*#?(?=\w+\s*-\s*\d)', '', text)
    text = re.sub(r'^(\d+) (\d+[a-z]?) (?=[a-z])', r'\1-\2 ', text)
    return text


def _split_civic(query):
    """Keep unit, civic number, and street separate in searches and saved matches."""
    unit = number = ''
    civic = CIVIC.match(query)
    if civic:
        unit = (civic[1] or civic[2] or '').upper()
        number = re.sub(r' (?=[A-Z])', '', civic[3].upper())
        query = query[civic.end():]
        trailing = TRAILING_UNIT.search(query)
        if trailing:
            if unit and unit != trailing[1].upper():
                return '', '', ''
            unit = trailing[1].upper()
            query = query[:trailing.start()] + query[trailing.end():]
    query = re.sub(r'^saint\b', 'st', query)
    query = re.sub(r' (north|east|south|west)(?=,|$)', lambda m: ' ' + m[1][0], query)
    return unit, number, query


def manitoba_addresses(query, limit=10, *, winnipeg_only=False):
    """Look up an exact civic number with a partial street, unit or postal code."""
    query = _search_text(query)
    postal = _key(query).upper() if re.fullmatch(r'r\d[a-z](?:[ -]?\d(?:[a-z]\d?)?)?', query) else ''
    unit, number, query = _split_civic(query)
    prefix = street_key(query).replace(' ', '')
    if not prefix or prefix.isdigit():
        return []
    results = []
    more_units = []
    streets = _streets() if postal or len(prefix) < 3 else _street_groups().get(prefix[:3], ())
    for key, short, street, city, homes in streets:
        if winnipeg_only and city != 'Winnipeg':
            # The builder groups Winnipeg first.
            break
        if postal:
            if postal not in homes:
                continue
        elif city == 'Winnipeg':
            # A trailing W is a street direction, not the start of "Winnipeg".
            if not (key.removesuffix('winnipeg').startswith(prefix)
                    or short.removesuffix('winnipeg').startswith(prefix)):
                continue
        elif not key.startswith(prefix) and not short.startswith(prefix):
            continue
        if number and f'"{number}":' not in homes:
            continue
        homes = _homes(homes)
        for house in ([number] if number else homes):
            first = True
            for suite, code in homes[house]:
                if (unit and unit != suite.upper()) or not code.startswith(postal):
                    continue
                # Large apartment buildings must not crowd out other streets.
                target = results if first else more_units
                first = False
                if len(target) == limit:
                    break
                target.append({
                    'address': f'{suite + "-" if suite else ""}{house} {street}',
                    'city': city, 'province': 'MB', 'country': 'Canada',
                    'postal_code': f'{code[:3]} {code[3:]}' if code else '',
                })
                if len(results) == limit:
                    return results
    return (results + more_units)[:limit]


def _address_key(address):
    unit, number, street = _split_civic(_search_text(address))
    return unit, number, street_key(street)


def mailing_fields(address):
    """Split a saved CRM mailing address without treating a suite as its building."""
    address = (address or '').strip()
    fields = dict(address=address, city='', province='', postal_code='', country='')
    match = re.fullmatch(
        r'(.+?),\s*([^,]+),\s*([a-z]{2}|Manitoba)(?:,?\s+([a-z]\d[a-z] ?\d[a-z]\d))?(?:,\s*Canada)?',
        address, re.I,
    )
    if match:
        code = (match[4] or '').upper().replace(' ', '')
        fields.update(address=match[1], city=match[2], country='Canada',
                      province=match[3], postal_code=f'{code[:3]} {code[3:]}' if code else '')
        if code or match[2].casefold() != 'winnipeg' or match[3].casefold() not in ('mb', 'manitoba'):
            return fields
    elif ',' in address or not address:
        return fields
    return exact_winnipeg_match(fields['address'], manitoba_addresses(
        fields['address'], winnipeg_only=True,
    )) or fields


def exact_winnipeg_match(address, rows):
    key = _address_key(address)
    matches = [r for r in rows if r['city'].casefold() == 'winnipeg'
               and not r.get('street_only') and _address_key(r['address']) == key]
    return matches[0] if len(matches) == 1 else None


def winnipeg_street_match(query):
    """Offer the city for a known street, never a postal code for an unknown house."""
    unit, number, street = _address_key(query)
    if unit or not number.isdecimal() or len(number) > 5 or len(street) < 4:
        return None
    for _, _, name, city, homes in _street_groups().get(street.replace(' ', '')[:3], ()):
        if city != 'Winnipeg' or street_key(name) != street:
            continue
        numbers = _homes(homes)
        if number in numbers:
            return None
        civic = [int(n) for n in numbers if n.isdecimal()]
        if civic and min(civic) < int(number) < max(civic):
            return dict(address=query, city=city, province='MB', country='Canada',
                        postal_code='', street_only=True)
    return None


@cache
def _possible_codes():
    # Kept out of _streets so estimates cannot become postal searches or verified matches.
    with gzip.open(POSSIBLE, 'rt', encoding='utf-8') as source:
        return {_address_key(address): code for address, code in csv.reader(source, delimiter='\t')}


def winnipeg_gap(address):
    """Only accept an exact displayed address that still lacks a public code."""
    return next((row for row in manitoba_addresses(address, winnipeg_only=True)
                 if row['address'] == address and not row['postal_code']), None)


def address_options(query, saved, *, find_saved=None, public=None):
    if public is None:
        public = manitoba_addresses(query, winnipeg_only=True)
    # Prefer complete register matches. Preserve distinct cities and units.
    def identity(row):
        return _address_key(row['address']), _key(row['city']), _key(row['postal_code'])

    def review_only(row):
        # Using a possible code on a file does not confirm it for future searches.
        address, city, code = identity(row)
        return city == 'winnipeg' and code and _possible_codes().get(address) == code.upper()

    # A substring search for "11 Nut" can also find "111 Nutley" in a file.
    # Keep the typed civic number and unit across both sources.
    unit, number, street = _address_key(query)

    def relevant(row):
        saved_unit, saved_number, _ = _address_key(row['address'])
        return (not number or number == saved_number) and (not unit or unit == saved_unit)

    saved = [row for row in saved if relevant(row) and not review_only(row)]
    if not public:
        # The register may omit a suite. Reuse an exact, visible saved unit
        # across punctuation and abbreviation differences, never its neighbour.
        if find_saved and unit and number and len(street) >= 3:
            key = (unit, number, street)
            exact = [row for row in find_saved({key})
                     if _address_key(row['address']) == key and not review_only(row)]
            codes = {_key(row['postal_code']).upper() for row in exact}
            if len(codes) > 1:
                return {'results': []}
            if codes and POSTAL_CODE.fullmatch(code := codes.pop()):
                return {'results': [dict(exact[0], province='MB', country='Canada',
                                         postal_code=f'{code[:3]} {code[3:]}')]}
        return {'results': saved}

    missing = [row for row in public if not row['postal_code']]
    # The displayed list is limited and filtered by the literal search text.
    # Look up all permitted variants before deciding that a code is unique.
    candidates = list(saved)
    if missing and find_saved:
        candidates.extend(row for row in find_saved({_address_key(row['address']) for row in missing})
                          if not review_only(row))
    codes = defaultdict(set)
    for address, city, code in map(identity, candidates):
        if POSTAL_CODE.fullmatch(code.upper()):
            codes[address, city].add(code.upper())

    # Preserve a postal code supplied with an exact pasted Winnipeg address
    # for this selection only. Never apply it to a partial match or another unit.
    text = ' '.join(query.casefold().split())
    location = WINNIPEG.search(text)
    if location and location[1]:
        code = _key(location[1]).upper()
        if POSTAL_CODE.fullmatch(code):
            address = _address_key(text[:location.start()].rstrip(', '))
            codes[address, 'winnipeg'].add(code)
    for row in missing:
        address, city, _ = identity(row)
        matches = codes[address, city]
        if len(matches) == 1:
            code = next(iter(matches))
            row['postal_code'] = f'{code[:3]} {code[3:]}'
        elif not matches and (possible := _possible_codes().get(address)):
            row['possible_code'] = f'{possible[:3]} {possible[3:]}'

    # Do not offer a second, stale postal code for the very same home.
    seen = {identity(row)[:2] for row in public}
    other = [row for row in saved if identity(row)[:2] not in seen]
    return {'results': (public[:7] + other + public[7:])[:10]}
