"""Optional Places (New) fallback for an unbilled Google Maps demo project."""
import json
import re
import uuid
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing

from core.addresses import street_key


def _ticket(user, **fields):
    return signing.dumps(fields, salt=f'maps-demo:{user.pk}')


def offer_lookup(user, query, data):
    """Issue a short-lived lookup only for a local miss or an incomplete result."""
    if not settings.GOOGLE_MAPS_DEMO_KEY:
        return
    if not data['results'] and len(query) >= 6 and re.search(r'\d', query) and '@' not in query:
        data['lookup'] = _ticket(user, query=query)
    for row in data['results']:
        if not row['postal_code'] and row['city'] and row['country'].casefold() in ('', 'canada', 'ca'):
            row['lookup'] = _ticket(user, address=row['address'], city=row['city'],
                                    province=row['province'])


def _request(path, fields, body=None):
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
            or not re.fullmatch(r'[A-Z]\d[A-Z]\d[A-Z]\d', postal)):
        return None
    unit = value('subpremise')
    return {
        'address': f'{unit + "-" if unit else ""}{number} {street}',
        'city': city, 'province': province, 'country': 'Canada',
        'postal_code': f'{postal[:3]} {postal[3:]}',
    }


def lookup(user, ticket):
    """No provider response is cached. Resolve details only on explicit selection."""
    if not settings.GOOGLE_MAPS_DEMO_KEY or not ticket or len(ticket) > 4096:
        return {}
    try:
        data = signing.loads(ticket, salt=f'maps-demo:{user.pk}', max_age=300)
        if 'place' in data:
            params = urlencode({'sessionToken': data['session'], 'languageCode': 'en'})
            place = _request('/' + data['place'] + '?' + params, 'addressComponents,attributions')
            row = _address(place)
            if not row or place.get('attributions'):
                return {}
            if 'address' in data:
                # Never copy a postal code from a different property or unit.
                if any(data[k] and street_key(data[k]) != street_key(row[k])
                       for k in ('address', 'city', 'province')):
                    return {}
            return {'result': row}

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
        choices = []
        for suggestion in response.get('suggestions', [])[:5]:
            prediction = suggestion.get('placePrediction', {})
            label = prediction.get('text', {}).get('text')
            place_id = prediction.get('placeId', '')
            if label and re.fullmatch(r'[A-Za-z0-9_-]{1,512}', place_id):
                choices.append({'label': label, 'ticket': _ticket(user, **data, session=session,
                                                                  place=place_id)})
        return {'results': choices} if choices else {}
    except (signing.BadSignature, OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return {}
