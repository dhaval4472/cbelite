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
}

REGISTER = Path(__file__).with_name('data') / 'manitoba.tsv.gz'
VERIFIED = REGISTER.with_name('winnipeg_verified.csv')
UNIT = r'[\w&./-]+'
CIVIC = re.compile(
    rf'^(?:(?:#?({UNIT})\s*-\s*)|(?:(?:unit|suite|apt\.?)\s*#?|#)({UNIT}),?\s+)?'
    r'(\d+(?: ?[a-z]| 1/2[a-z]?)?),?\s+'
)
TRAILING_UNIT = re.compile(rf',?\s+(?:(?:unit|suite|apt\.?)\s*#?|#)({UNIT})(?=,|$)')


def _key(text):
    text = unicodedata.normalize('NFKD', text.casefold())
    return re.sub('[^a-z0-9]', '', text)


def street_key(text):
    """Compare common suffixes consistently while keeping unit and house numbers distinct."""
    text = unicodedata.normalize('NFKD', (text or '').casefold()).encode('ascii', 'ignore').decode()
    words = re.findall('[a-z0-9]+', text.replace("'", ''))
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
            if not civic or not re.fullmatch(r'R[0-9](?:[ABCEGHJ-NPRSTVWXYZ][0-9]){2}', code):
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
            short = street.rsplit(' ', 1)[0] if street.split()[-1] in STREET_TYPES.values() else street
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


def manitoba_addresses(query, limit=10, *, winnipeg_only=False):
    """Look up an exact civic number with a partial street, unit or postal code."""
    query = query.strip().casefold()
    # A user may paste a complete address copied from the suggestion list.
    query = re.sub(r'\bwinnipeg,?\s+(?:mb|manitoba)\b(?:\s+r\d[a-z] ?\d[a-z]\d)?(?:,? canada)?$',
                   'winnipeg', query)
    postal = _key(query).upper() if re.fullmatch(r'r\d[a-z](?:\s*\d(?:[a-z]\d?)?)?', query) else ''
    unit = number = ''
    civic = CIVIC.match(query)
    if civic:
        unit = (civic[1] or civic[2] or '').upper()
        number = re.sub(r' (?=[A-Z])', '', civic[3].upper())
        query = query[civic.end():]
        trailing = TRAILING_UNIT.search(query)
        if trailing:
            if unit and unit != trailing[1].upper():
                return []
            unit = trailing[1].upper()
            query = query[:trailing.start()] + query[trailing.end():]
    query = re.sub(r' (north|east|south|west)(?=,|$)', lambda m: ' ' + m[1][0], query)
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
        elif not key.startswith(prefix) and not short.startswith(prefix):
            continue
        # A trailing W is a street direction, not the start of "Winnipeg".
        if city == 'Winnipeg' and query.endswith(' w') and key.removesuffix('winnipeg') == prefix[:-1]:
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


def address_options(query, saved):
    public = manitoba_addresses(query, winnipeg_only=True)
    if not public:
        return {'results': saved}

    # Prefer complete register matches. Preserve distinct cities, units and postal codes.
    def identity(row):
        # Keep punctuation inside a unit number when comparing saved addresses.
        address = row['address'].strip().casefold()
        civic = CIVIC.match(address)
        if civic:
            address = (civic[1] or civic[2] or '', civic[3], street_key(address[civic.end():]))
        else:
            address = street_key(address)
        return address, _key(row['city']), _key(row['postal_code'])

    # For remaining gaps, reuse one unambiguous code from
    # this user's permitted addresses for the same unit, house, street and city.
    for row in public:
        if row['postal_code']:
            continue
        address, city, _ = identity(row)
        codes = {code for street, town, code in map(identity, saved)
                 if (street, town) == (address, city) and re.fullmatch(r'r\d[a-z]\d[a-z]\d', code)}
        if len(codes) == 1:
            code = codes.pop().upper()
            row['postal_code'] = f'{code[:3]} {code[3:]}'

    seen = {identity(row) for row in public}
    # Omit an incomplete duplicate when the public address now has a code.
    seen |= {(street, city, '') for street, city, _ in seen}
    other = [row for row in saved if identity(row) not in seen]
    return {'results': (public[:7] + other + public[7:])[:10]}
