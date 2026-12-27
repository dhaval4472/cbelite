"""Build the offline lookup from Statistics Canada and Winnipeg's public addresses.

Run python -m core.data.build_manitoba Address_46.csv civic.csv spring.csv snow.csv.
"""
import csv
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from core.addresses import STREET_TYPES, street_key


def street_name(name, kind, direction):
    return ' '.join(filter(None, (name, STREET_TYPES.get(kind, kind.title()), direction)))


def city_rows(source):
    with open(source, encoding='utf-8-sig', newline='') as csv_file:
        rows = csv.DictReader(csv_file)
        rows.fieldnames = [name.lower().replace(' ', '_') for name in rows.fieldnames]
        yield from rows


def _civic_key(address):
    # Public Works writes ST MARY'S where the address file uses ST MARYS.
    # Retain separators in suite identifiers (1-2, 1&2 and 12 are distinct).
    return ' '.join(address.upper().replace("'", '').replace('’', '').split())


def civic_codes(sources):
    """Keep only unambiguous property codes from Winnipeg's two street services."""
    codes = {}
    for source in sources:
        for row in city_rows(source):
            code = row['postal_code'].replace(' ', '').upper()
            if not re.fullmatch(r'R[0-9](?:[ABCEGHJ-NPRSTVWXYZ][0-9]){2}', code):
                continue
            address = _civic_key(row['address'])
            codes[address] = code if codes.get(address, code) == code else ''
    return codes


def add_winnipeg(streets, source, codes):
    # Keep the national spelling and postal codes for existing addresses.
    # Address searches ignore spacing (e.g. Briar Cliff Bay / Briarcliff Bay).
    names = {street_key(s).replace(' ', ''): s for s, city in streets if city == 'Winnipeg'}
    for row in city_rows(source):
        if not row['street_number'] or not row['street_name']:
            continue
        street = street_name(row['street_name'].title(), row['street_type'], row['street_direction'])
        street = names.setdefault(street_key(street).replace(' ', ''), street)
        suffix = row['street_number_suffix']
        number = row['street_number'] + (' ' if suffix.startswith('1/2') else '') + suffix
        units = streets[street, 'Winnipeg'][number]
        # Keep a building's civic address without treating its building ID as a suite.
        unit = row['unit_number'].upper() if row['unit_type'].casefold() == 'unit' else ''
        if any(existing.upper() == unit and postal for existing, postal in units):
            continue
        # Some Public Works rows explicitly identify a unit. Never fall back
        # to a building's postal code when looking up a suite.
        address = ' '.join(filter(None, (number, row['street_name'], row['street_type'],
                                         row['street_direction'])))
        if unit:
            address += f' UNIT {unit}'
        code = codes.get(_civic_key(address), '')
        units.discard((unit, ''))
        units.add((unit, code))


def build(source, winnipeg_source, spring_source, snow_source):
    streets = defaultdict(lambda: defaultdict(set))
    with open(source, encoding='utf-8-sig', newline='') as csv_file:
        for row in csv.DictReader(csv_file):
            if row['PROV_CODE'] != '46':
                raise ValueError('Expected the Manitoba address extract.')
            street = street_name(row['OFFICIAL_STREET_NAME'], row['OFFICIAL_STREET_TYPE'],
                                 row['OFFICIAL_STREET_DIR'])
            city = row['MAIL_MUN_NAME'].title() or row['CSD_ENG_NAME']
            suffix = row['CIVIC_NO_SUFFIX']
            number = row['CIVIC_NO'] + (' ' if suffix == '1/2' else '') + suffix
            if street and city and number:
                streets[street, city][number].add((row['APT_NO_LABEL'], row['MAIL_POSTAL_CODE']))

    add_winnipeg(streets, winnipeg_source, civic_codes((spring_source, snow_source)))

    # One line per street and locality. Only matching streets need JSON decoding.
    target = Path(__file__).with_name('manitoba.tsv.gz')
    with gzip.GzipFile(target, 'wb', mtime=0) as output:
        for street, city in sorted(streets, key=lambda key: (key[1] != 'Winnipeg', key)):
            numbers = streets[street, city]
            homes = {n: sorted(numbers[n]) for n in sorted(numbers, key=lambda n: (len(n), n))}
            data = json.dumps(homes, separators=(',', ':'))
            output.write(f'{street}\t{city}\t{data}\n'.encode())


if __name__ == '__main__':
    build(*sys.argv[1:])
