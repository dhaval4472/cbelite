"""Build optional Winnipeg suggestions from the register and reviewed public address evidence."""
import csv
import gzip
import json
import re
import sys
from bisect import bisect_left, bisect_right
from collections import defaultdict

from core.addresses import POSSIBLE, POSTAL_CODE, REGISTER


def street_suggestions(homes):
    """Use only unanimous building codes or matching same-parity neighbours on this street."""
    buildings = defaultdict(set)
    gaps = []
    for number, entries in homes.items():
        civic = re.fullmatch(r'([0-9]+)(?:[A-Z]| 1/2)?', number)
        if not civic:
            continue
        base = int(civic[1])
        for unit, code in entries:
            if code:
                buildings[base].add(code)
            else:
                gaps.append((base, number, unit))

    sides = [sorted(n for n in buildings if n % 2 == parity) for parity in (0, 1)]
    for base, number, unit in gaps:
        codes = buildings.get(base, set())
        if len(codes) > 1 or (unit and not codes):
            continue
        side = sides[base % 2]
        left, right = bisect_left(side, base) - 1, bisect_right(side, base)
        if left >= 0 and right < len(side) and side[right] - side[left] <= 80:
            adjacent = buildings[side[left]] | buildings[side[right]]
            if len(adjacent) == 1:
                codes = codes | adjacent
        if len(codes) == 1:
            yield number, unit, next(iter(codes))


def build(exclusions=None, additions=None):
    skip = set()
    if exclusions:
        with open(exclusions, encoding='utf-8-sig', newline='') as source:
            skip = {row['Address'] for row in csv.DictReader(source)}
    reviewed = defaultdict(set)
    if additions:
        with open(additions, encoding='utf-8-sig', newline='') as source:
            for row in csv.DictReader(source):
                code = row['Possible postal code'].upper().replace(' ', '')
                if POSTAL_CODE.fullmatch(code):
                    reviewed[row['Address']].add(code)

    with gzip.open(REGISTER, 'rt', encoding='utf-8') as register, gzip.GzipFile(POSSIBLE, 'wb', mtime=0) as out:
        for line in register:
            street, city, homes = line.split('\t')
            if city != 'Winnipeg':
                continue
            homes = json.loads(homes)
            # Never use a reviewed estimate as evidence for another property or unit.
            nearby = {(number, unit): code for number, unit, code in street_suggestions(homes)}
            for number, entries in homes.items():
                known = {code for _, code in entries if code}
                for unit, postal in entries:
                    if postal:
                        continue
                    address = f'{unit + "-" if unit else ""}{number} {street}'
                    if address in skip:
                        continue
                    options = set(reviewed.get(address, ()))
                    if candidate := nearby.get((number, unit)):
                        options.add(candidate)
                    if len(options) == 1 and not known - options:
                        out.write(f'{address}\t{options.pop()}\n'.encode())


if __name__ == '__main__':
    build(*sys.argv[1:])
