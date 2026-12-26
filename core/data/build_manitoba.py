"""Build the offline lookup from Statistics Canada and Winnipeg's public addresses.

Run python -m core.data.build_manitoba PATH/Address_46.csv PATH/winnipeg.csv.
"""
import csv
import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path

from core.addresses import STREET_TYPES, street_key


def street_name(name, kind, direction):
    return ' '.join(filter(None, (name, STREET_TYPES.get(kind, kind.title()), direction)))


def add_winnipeg(streets, source):
    # Keep the national spelling and postal codes for existing addresses.
    names = {street_key(s): s for s, city in streets if city == 'Winnipeg'}
    with open(source, encoding='utf-8-sig', newline='') as csv_file:
        rows = csv.DictReader(csv_file)
        rows.fieldnames = [name.lower().replace(' ', '_') for name in rows.fieldnames]
        for row in rows:
            if not row['street_number'] or not row['street_name']:
                continue
            # Building designators are not apartment numbers.
            if row['unit_type'].casefold() not in ('', 'unit'):
                continue
            street = street_name(row['street_name'].title(), row['street_type'], row['street_direction'])
            street = names.setdefault(street_key(street), street)
            suffix = row['street_number_suffix']
            number = row['street_number'] + (' ' if suffix.startswith('1/2') else '') + suffix
            units = streets[street, 'Winnipeg'][number]
            unit = row['unit_number'].upper()
            if units and (not unit or any(existing.upper() == unit for existing, _ in units)):
                continue
            # Winnipeg publishes civic addresses without postal codes.
            units.add((unit, ''))


def build(source, winnipeg_source):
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

    add_winnipeg(streets, winnipeg_source)

    # One line per street and locality. Only matching streets need JSON decoding.
    target = Path(__file__).with_name('manitoba.tsv.gz')
    with gzip.GzipFile(target, 'wb', mtime=0) as output:
        for street, city in sorted(streets, key=lambda key: (key[1] != 'Winnipeg', key)):
            numbers = streets[street, city]
            homes = {n: sorted(numbers[n]) for n in sorted(numbers, key=lambda n: (len(n), n))}
            data = json.dumps(homes, separators=(',', ':'))
            output.write(f'{street}\t{city}\t{data}\n'.encode())


if __name__ == '__main__':
    build(sys.argv[1], sys.argv[2])
