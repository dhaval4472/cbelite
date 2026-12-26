"""Optional Places (New) fallback for an unbilled Google Maps demo project."""
import json
import re
import uuid
from datetime import datetime, time, timedelta
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.db import DatabaseError, transaction
from django.db.models import F, Max, Q, Sum
from django.utils import timezone

from core.addresses import street_key
from integrations.models import PlacesUsage

PACIFIC = ZoneInfo('America/Los_Angeles')
DAILY_LIMIT = 90  # Combined for the demo's 100 Places requests per day.
MONTHLY_LIMIT = 9_000  # Per method, below the 10,000 Essentials allowance.


def _has_room(now, *, autocomplete):
    day = now.date()
    today = Q(day=day)
    totals = PlacesUsage.objects.filter(day__range=(day.replace(day=1), day)).aggregate(
        daily=Sum(F('autocomplete') + F('details'), filter=today, default=0),
        paused_until=Max('paused_until', filter=today),
        autocomplete=Sum('autocomplete', default=0),
        details=Sum('details', default=0),
    )
    if totals['paused_until'] and now < totals['paused_until']:
        return False
    # Don't start a search without room to finish its selected address.
    return (totals['daily'] + (2 if autocomplete else 1) <= DAILY_LIMIT
            and totals['details'] < MONTHLY_LIMIT
            and (not autocomplete or totals['autocomplete'] < MONTHLY_LIMIT))


@transaction.atomic
def _reserve_request(*, autocomplete):
    # SQLite IMMEDIATE serializes the check and increment across workers.
    # Commit before contacting Google. Failed attempts still count.
    now = timezone.localtime(timezone=PACIFIC)
    if not _has_room(now, autocomplete=autocomplete):
        return None
    field = 'autocomplete' if autocomplete else 'details'
    usage, _ = PlacesUsage.objects.get_or_create(day=now.date())
    PlacesUsage.objects.filter(pk=usage.pk).update(**{field: F(field) + 1})
    return usage.day


def _ticket(user, **fields):
    return signing.dumps(fields, salt=f'maps-demo:{user.pk}')


def offer_lookup(user, query, data):
    """Issue a short-lived lookup only for a local miss or an incomplete result."""
    if not settings.GOOGLE_MAPS_DEMO_KEY:
        return
    miss = not data['results'] and len(query) >= 6 and re.search(r'\d', query) and '@' not in query
    incomplete = [row for row in data['results'] if not row['postal_code'] and row['city']
                  and row['province'] and row['country'].casefold() in ('', 'canada', 'ca')]
    if not miss and not incomplete:
        return
    try:
        if not _has_room(timezone.localtime(timezone=PACIFIC), autocomplete=True):
            return
    except DatabaseError:
        return  # Local suggestions must work even when quota tracking is unavailable.
    if miss:
        data['lookup'] = _ticket(user, query=query)
    for row in incomplete:
        row['lookup'] = _ticket(user, address=row['address'], city=row['city'],
                                province=row['province'])


def _request(path, fields, body=None):
    day = _reserve_request(autocomplete=body is not None)
    if day is None:
        return {}
    # Keep the key out of URLs, logs and client responses. No redirects or retries.
    connection = HTTPSConnection('places.googleapis.com', timeout=3)
    try:
        connection.request('POST' if body else 'GET', '/v1/places' + path,
                           body=json.dumps(body) if body else None, headers={
                               'Content-Type': 'application/json',
                               'X-Goog-Api-Key': settings.GOOGLE_MAPS_DEMO_KEY,
                               'X-Goog-FieldMask': fields,
                           })
        response = connection.getresponse()
        if response.status == 429:
            # Other users of the same key may have consumed the provider quota.
            until = datetime.combine(day + timedelta(days=1), time.min, tzinfo=PACIFIC)
            retry = response.getheader('Retry-After')
            if isinstance(retry, str) and re.fullmatch(r'[0-9]{1,6}', retry) and int(retry):
                until = min(until, timezone.now() + timedelta(seconds=int(retry)))
            PlacesUsage.objects.filter(day=day).filter(
                Q(paused_until__isnull=True) | Q(paused_until__lt=until)
            ).update(paused_until=until)
        return json.loads(response.read(65536)) if response.status == 200 else {}
    finally:
        connection.close()


def _address(place):
    parts = {kind: part for part in place.get('addressComponents', []) for kind in part['types']}

    def value(kind, field='longText'):
        return parts.get(kind, {}).get(field, '').strip()

    number, street = value('street_number'), value('route')
    city = value('locality') or value('postal_town') or value('sublocality_level_1')
    province = value('administrative_area_level_1', 'shortText')
    postal = value('postal_code').upper().replace(' ', '')
    if (value('country', 'shortText') != 'CA' or not all((number, street, city, province))
            or not re.fullmatch(r'[ABCEGHJ-NPRSTVXY][0-9](?:[ABCEGHJ-NPRSTVWXYZ][0-9]){2}', postal)
            or (province == 'MB' and not postal.startswith('R'))):
        return None
    unit = value('subpremise')
    return {
        'address': f'{unit + "-" if unit else ""}{number} {street}',
        'city': city, 'province': province, 'country': 'Canada',
        'postal_code': f'{postal[:3]} {postal[3:]}',
    }


def _details(place_id, session, selected):
    params = urlencode({'sessionToken': session, 'languageCode': 'en'})
    place = _request('/' + place_id + '?' + params, 'addressComponents,attributions')
    row = _address(place)
    if not row or place.get('attributions'):
        return {}
    if 'address' in selected:
        # Only supplement the chosen property. Keep the portal's original spelling.
        if any(not selected[k] or street_key(selected[k]) != street_key(row[k])
               for k in ('address', 'city', 'province')):
            return {}
        return {'postal_code': row['postal_code']}
    return {'result': row}


def lookup(user, ticket):
    """No provider response is cached. Resolve details only on explicit selection."""
    if not settings.GOOGLE_MAPS_DEMO_KEY or not ticket or len(ticket) > 4096:
        return {}
    try:
        data = signing.loads(ticket, salt=f'maps-demo:{user.pk}', max_age=300)
        if 'place' in data:
            return _details(data['place'], data['session'], data)

        session = str(uuid.uuid4())
        query = data.get('query') or ', '.join(filter(None, (
            data['address'], data['city'], data['province'], 'Canada',
        )))
        response = _request(':autocomplete',
                            'suggestions.placePrediction.placeId,suggestions.placePrediction.text.text', {
            'input': query, 'includedRegionCodes': ['ca'], 'languageCode': 'en',
            'includedPrimaryTypes': ['street_address', 'premise', 'subpremise'],
            'sessionToken': session,
        })
        predictions = {}
        for suggestion in response.get('suggestions', [])[:5]:
            prediction = suggestion.get('placePrediction', {})
            label = prediction.get('text', {}).get('text')
            place_id = prediction.get('placeId', '')
            if label and re.fullmatch(r'[A-Za-z0-9_-]{1,512}', place_id):
                predictions[place_id] = label
        if 'address' in data:
            # The user already selected a local address. Never guess between properties.
            if len(predictions) != 1:
                return {}
            return _details(next(iter(predictions)), session, data)
        choices = [
            {'label': label, 'ticket': _ticket(user, session=session, place=place_id)}
            for place_id, label in predictions.items()
        ]
        return {'results': choices} if choices else {}
    except (signing.BadSignature, DatabaseError, OSError, HTTPException, ValueError, KeyError,
            TypeError, AttributeError):
        return {}
