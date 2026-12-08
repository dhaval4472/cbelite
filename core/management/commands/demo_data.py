"""Repeatable, clearly fictional demo data. Never runs at startup."""
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import User
from agents.models import AgentProfile
from agents.services import ensure_initial_history
from billing.models import BillingSide
from contacts.models import Contact, FileContact
from core.money import to_cents
from transactions.models import TransactionFile
from transactions.services import allocate_file_number


class Command(BaseCommand):
    help = 'Load fictional CB Elite demo data. Pass --confirm to apply; never used in production startup.'

    def add_arguments(self, parser):
        parser.add_argument('--confirm', action='store_true')
        parser.add_argument(
            '--password', default='1234',
            help='Demo sign-in digits for all demo accounts (fictional; default 1234).',
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if not options['confirm']:
            raise CommandError('This command writes demo data. Re-run with --confirm.')

        password = options['password']
        if not password.isdigit() or not 4 <= len(password) <= 12:
            raise CommandError('Demo password must be 4-12 digits.')

        admin, _ = User.objects.get_or_create(
            email='admin@cbelite.ca',
            defaults={'role': 'admin', 'is_staff': True},
        )
        admin.set_password(password)
        admin.save()

        agent_specs = [
            ('jordan.lee@cbelite.ca', 'Jordan', 'Lee', 'MB-2481901', 'active', 'split', Decimal('13.500'), '10000', '250', '4050'),
            ('marcus.chen@cbelite.ca', 'Marcus', 'Chen', 'MB-2510774', 'active', 'fixed', None, '0', '0', '0'),
            ('priya.sharma@cbelite.ca', 'Priya', 'Sharma', 'MB-2633440', 'on_hold', 'split', Decimal('13.500'), '10000', '250', '9000'),
            ('daniel.okoro@cbelite.ca', 'Daniel', 'Okoro', 'MB-2709882', 'moved', 'fixed', None, '0', '0', '0'),
        ]
        agents = []
        for email, first, last, mls, status, plan, pct, cap, after, accumulated in agent_specs:
            user, _ = User.objects.get_or_create(email=email, defaults={'role': 'agent'})
            user.set_password(password)
            user.is_active = status != 'moved'
            user.save()
            agent, _ = AgentProfile.objects.get_or_create(
                user=user,
                defaults={
                    'mls_id': mls, 'first_name': first, 'last_name': last,
                    'status': status, 'plan': plan, 'cell_phone': '(204) 555-0148',
                    'address': '44 River Avenue', 'city': 'Winnipeg',
                    'gst_no': '812345678RT0001', 'date_joined_cb': date(2019, 6, 3),
                    'msc_renewal_month': 6, 'msc_renewal_day': 30,
                    'split_percentage': pct or Decimal('13.500'),
                    'annual_cap_cents': to_cents(cap),
                    'fee_after_cap_cents': to_cents(after),
                    'fixed_fee_cents': to_cents('1500') if plan == 'fixed' else 0,
                    'cap_accumulated_cents': to_cents(accumulated),
                },
            )
            ensure_initial_history(agent)
            agents.append(agent)

        contact_specs = [
            ('Margaret', 'Halloway', 'Halloway Legal', 'margaret@example.test', 'Winnipeg'),
            ('Trevor', 'Barnes', 'Barnes & Co Realty', 'trevor@example.test', 'Winnipeg'),
            ('Elaine', 'Dubois', '', 'elaine@example.test', 'St. Boniface'),
            ('Samuel', 'Okoye', '', 'samuel@example.test', 'Winnipeg'),
            ('Cynthia', 'Reyes', 'Northstar Law', 'cynthia@example.test', 'Winnipeg'),
        ]
        contacts = []
        for first, last, company, email, city in contact_specs:
            contact, _ = Contact.objects.get_or_create(
                email=email,
                defaults={
                    'first_name': first, 'last_name': last, 'company': company,
                    'address': '100 Main Street', 'city': city, 'country': 'Canada',
                    'province': 'MB', 'postal_code': 'R3C 1A1',
                    'phone': '(204) 555-0170', 'mobile': '(204) 555-0171',
                },
            )
            contacts.append(contact)

        file_specs = [
            (agents[0], '118 Waverley St', 'Winnipeg', 'R3M 3K2', 'active', 'residential', 'buyer', '2026-11-12', '485000', '499000', '10000'),
            (agents[1], '72 Ridgewood Ave', 'Winnipeg', 'R2G 0L4', 'pending', 'condo', 'seller', '2026-10-28', '329000', '339000', '5000'),
            (agents[0], '455 Portage Ave', 'Winnipeg', 'R3C 0E8', 'sold', 'commercial', 'dual', '2026-09-15', '1250000', '1295000', '0'),
            (agents[2], '19 Ashgrove Cres', 'Winnipeg', 'R3P 0X1', 'active', 'residential', 'seller', '2026-11-02', '612000', '629000', '15000'),
            (agents[3], '306-55 Carlton St', 'Winnipeg', 'R3C 4T2', 'void', 'condo', 'buyer', '2026-08-19', '278000', '289000', '0'),
            (agents[0], '88 Kingsway', 'Winnipeg', 'R3M 1X8', 'active', 'residential', 'dual', '2026-11-18', '549000', '565000', '7500'),
        ]
        files = []
        for (agent, address, city, postal, status, ftype, rep, mls_date, sale, listing, trust) in file_specs:
            file = TransactionFile.objects.create(
                file_number=allocate_file_number(), agent=agent, address=address,
                city=city, postal_code=postal, status=status, type=ftype,
                representation=rep, mls_no=f'ML{mls_date.replace("-", "")}',
                sale_price_cents=to_cents(sale), list_price_cents=to_cents(listing),
                trust_balance_cents=to_cents(trust),
                comments='Fictional demo file for interface testing.',
                offer_date=date.fromisoformat(mls_date),
            )
            files.append(file)

        roles = ['buyer', 'lawyer_buyer', 'seller', 'lawyer_seller', 'opposite_brokerage']
        for file_index, file in enumerate(files):
            for index, contact in enumerate(contacts[:3]):
                link = FileContact(file=file, contact=contact, role=roles[index])
                link.apply_snapshot()
                link.save()

        BillingSide.objects.create(
            file=files[0], side='buyer', brokerage_contact=contacts[1],
            commission_mode='$', entered_value=Decimal('25000.000'),
            commission_amount_cents=to_cents('25000'), gst_cents=to_cents('1250'),
            total_cents=to_cents('26250'), calculation_state='draft',
            incomplete_reason='',
        )

        self.stdout.write(self.style.SUCCESS(
            'Demo data ready. Demo admin: admin@cbelite.ca — sign in at /admin-login/.'
        ))
        self.stdout.write(self.style.WARNING(
            'Demo passwords are fictional and set to the value passed with --password. '
            'Never load demo data on a public deployment.'
        ))
