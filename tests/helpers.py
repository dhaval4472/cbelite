"""Small ORM-based fixtures shared by the test modules."""
from datetime import date
from decimal import Decimal

from django.utils import timezone

from accounts.models import User
from accounts.username_utils import derive_username
from agents.models import AgentProfile
from agents.services import ensure_initial_history
from core.models import BusinessConfig
from core.money import to_cents
from transactions.models import TransactionFile
from transactions.services import allocate_file_number


def create_admin(email='admin@cbelite.ca', password='1234', first='', last='', **extra):
    return User.objects.create_user(
        email=email, password=password, role='admin',
        first_name=first, last_name=last, **extra
    )


def create_agent(email, first='Test', last='Agent', password='1234', plan='split',
                 username=None, email_verified=True, **extra):
    if username is None:
        base = derive_username(email, None, set())
        username = base
        suffix = 2
        while User.objects.filter(username__iexact=username).exists():
            tail = f'-{suffix}'
            username = f'{base[:30 - len(tail)]}{tail}'
            suffix += 1
    user = User.objects.create_user(
        username=username, email=email, password=password, role='agent',
        email_verified_at=timezone.now() if email and email_verified else None,
    )
    defaults = {
        'user': user,
        'first_name': first,
        'last_name': last,
        'mls_id': f'MB-{abs(hash(email)) % 9000000 + 1000000}',
        'status': 'active',
        'plan': plan,
        'cell_phone': '(204) 555-0100',
        'address': '1 Test Street',
        'city': 'Winnipeg',
    }
    if plan == 'split':
        defaults.update({
            'split_percentage': Decimal('13.500'),
            'annual_cap_cents': to_cents('10000'),
            'fee_after_cap_cents': to_cents('250'),
        })
    else:
        defaults.update({'fixed_fee_cents': to_cents('1500')})
    defaults.update(extra)
    agent = AgentProfile.objects.create(**defaults)
    ensure_initial_history(agent)
    return agent


def create_file(agent, address='100 Test Road', **extra):
    defaults = {
        'file_number': allocate_file_number(),
        'agent': agent,
        'address': address,
        'city': 'Winnipeg',
        'status': 'active',
        'type': 'residential',
        'representation': 'buyer',
    }
    defaults.update(extra)
    return TransactionFile.objects.create(**defaults)


def make_policies(posting_enabled=True):
    config = BusinessConfig.get_singleton()
    config.percentage_base_mode = 'sale_price'
    config.agent_split_meaning = 'retained'
    config.gst_in_payable = 'included'
    config.side_applicability = 'both'
    config.cap_reset_policy = 'calendar_year'
    config.cap_crossing_policy = 'prorated'
    config.dual_transaction_count = 'one'
    config.posting_enabled = posting_enabled
    config.save()
    return config


def agent_form_payload(email, first='New', last='Agent', plan='split', **extra):
    """Valid POST data for the admin add-agent form."""
    payload = {
        'username': extra.pop('username', derive_username(email, None, set())),
        'email': email,
        'password1': extra.pop('password1', '1234'),
        'password2': extra.pop('password2', '1234'),
        'first_name': first,
        'last_name': last,
        'mls_id': 'MB-1234567',
        'status': 'active',
        'profile_visible_to_agent': 'on',
        'plan': plan,
        'cell_phone': '(204) 555-0199',
        'address': '2 New Street',
        'city': 'Winnipeg',
        'postal_code': '',
        'gender': '',
        'dob': '',
        'emergency_number': '',
        'gst_no': '',
        'date_joined_cb': '',
        'msc_renewal_month': '',
        'msc_renewal_day': '',
        'split_percentage': '13.500',
        'annual_cap': '10000.00',
        'fee_after_cap': '250.00',
        'fixed_fee': '1500.00',
        'monthly_fee': '',
    }
    payload.update(extra)
    return payload


def file_form_payload(agent, address='200 Form Street', representation='buyer', **extra):
    payload = {
        'agent': agent.pk,
        'dual_agent_mode': 'same',
        'buyer_agent': '',
        'seller_agent': '',
        'status': 'active',
        'type': 'residential',
        'mls_no': 'ML123',
        'address': address,
        'city': 'Winnipeg',
        'postal_code': 'R3C 1A1',
        'sale_price': '500000.00',
        'representation': representation,
        'multiple_offers': 'no',
        'conditions_status': 'no',
        'offer_date': date(2026, 11, 1).isoformat(),
        'condition_removal_date': '',
        'possession_date': date(2027, 1, 15).isoformat(),
        'list_date': '',
        'date_cheque_received': '',
        'cheque_amount': '',
        'date_cheque_deposited': '',
        'buyer_commission_mode': '%',
        'buyer_commission_value': '2.5',
        'seller_commission_mode': '%',
        'seller_commission_value': '2.5',
        'buyer_name': 'Test Buyer',
        'buyer_address': '1 Buyer Street',
        'buyer_contact': 'buyer@example.test',
        'buyer_lawyer': '',
        'buyer_lawyer_contact': '',
        'seller_name': 'Test Seller',
        'seller_address': '2 Seller Street',
        'seller_contact': 'seller@example.test',
        'seller_lawyer': '',
        'seller_lawyer_contact': '',
        'opposite_brokerage_name': '',
    }
    payload.update(extra)
    return payload


def file_form_payload_for_side(agent, address='200 Form Street', representation='buyer', **extra):
    """A creation POST shaped like the browser: hidden opposite-side keys are omitted."""
    payload = file_form_payload(agent, address=address, representation=representation)
    if representation in {'buyer', 'seller'}:
        unused_prefix = 'seller_' if representation == 'buyer' else 'buyer_'
        for key in list(payload):
            if key.startswith(unused_prefix):
                payload.pop(key)
        for key in (
            'buyer_agent', 'seller_agent', 'dual_agent_mode', 'list_date',
            'date_cheque_received', 'date_cheque_deposited', 'cheque_amount',
        ):
            payload.pop(key, None)
    payload.update(extra)
    return payload


def contact_form_payload(**extra):
    payload = {
        'first_name': '',
        'last_name': '',
        'company': '',
        'address': '',
        'city': '',
        'country': '',
        'province': '',
        'postal_code': '',
        'phone': '',
        'mobile': '',
        'email': '',
    }
    payload.update(extra)
    return payload


def ensure_broker_payout_approval(file, actor=None):
    """Test fixture helper: a Broker approves the file's current payout figures."""
    from company.permissions import is_broker
    from transactions.deal_sheet import (
        payout_approval_state, set_payout_broker_approval,
    )
    if payout_approval_state(file)['approved']:
        return True
    broker = actor if is_broker(actor) else User.objects.filter(
        role='admin', designation='broker', is_active=True,
    ).order_by('pk').first()
    if broker is None:
        broker = create_admin(
            'broker.payout.fixture@cbelite.ca', first='Fixture', last='Broker',
            designation='broker',
        )
    set_payout_broker_approval(file, broker, True)
    return True


def push_file_payout_with_preview(file, *, actor, payout_date, **kwargs):
    """Test helper: obtain a valid current preview before posting a payout."""
    from transactions.operations import payout_push_preview, push_file_payout
    preview = payout_push_preview(file, actor=actor)
    ensure_broker_payout_approval(file, actor=actor)
    kwargs.setdefault('confirmed', True)
    kwargs.setdefault('preview_token', preview['preview_token'])
    return push_file_payout(file, actor=actor, payout_date=payout_date, **kwargs)
