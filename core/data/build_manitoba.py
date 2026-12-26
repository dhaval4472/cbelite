"""Build the bundled public lookup from Statistics Canada's Address_46.csv.

Run python -m core.data.build_manitoba PATH/Address_46.csv. No portal data is used.
"""
import csv
import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path

from core.addresses import STREET_TYPES


def build(source):
    streets = defaultdict(lambda: defaultdict(set))
    with open(source, encoding='utf-8-sig', newline='') as csv_file:
        for row in csv.DictReader(csv_file):
            if row['PROV_CODE'] != '46':
                raise ValueError('Expected the Manitoba address extract.')
            kind = row['OFFICIAL_STREET_TYPE']
            street = ' '.join(filter(None, (
                row['OFFICIAL_STREET_NAME'], STREET_TYPES.get(kind, kind.title()),
                row['OFFICIAL_STREET_DIR'],
            )))
            city = row['MAIL_MUN_NAME'].title() or row['CSD_ENG_NAME']
            suffix = row['CIVIC_NO_SUFFIX']
            number = row['CIVIC_NO'] + (' ' if suffix == '1/2' else '') + suffix
            if street and city and number:
                streets[street, city][number].add((row['APT_NO_LABEL'], row['MAIL_POSTAL_CODE']))

    # One line per street and locality. Only matching streets need JSON decoding.
    target = Path(__file__).with_name('manitoba.tsv.gz')
    with gzip.GzipFile(target, 'wb', mtime=0) as output:
        for street, city in sorted(streets, key=lambda key: (key[1] != 'Winnipeg', key)):
            numbers = streets[street, city]
            homes = {n: sorted(numbers[n]) for n in sorted(numbers, key=lambda n: (len(n), n))}
            data = json.dumps(homes, separators=(',', ':'))
            output.write(f'{street}\t{city}\t{data}\n'.encode())


if __name__ == '__main__':
    build(sys.argv[1])
