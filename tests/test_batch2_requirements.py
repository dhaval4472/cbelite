"""Targeted tests for Video 1 Batch 2 requirements 10 to 14."""
from datetime import date, timedelta
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase
from django.utils import timezone

from accounts.models import User
from agents.models import AgentCommissionRecord
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from company.permissions import (
    can_manage_administrators, can_manage_deal_types, can_reactivate_file,
    is_broker, is_office_user,
)
from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.deal_types import deal_type_filter_choices
from transactions.history import file_history_events
from transactions.models import (
    AgentFileAction, DealType, FileCondition, TransactionFile, TrustDeposit,
    TrustFileProfile, TrustPayout,
)
from transactions.services import transaction_workflow


class BrokerPermissionTests(TestCase):
    def setUp(self):
        self.broker = create_admin(
            'broker@cbelite.ca', first='Jay', last='Gajjar', designation='broker',
        )
        self.admin = create_admin('office@cbelite.ca', first='Office', last='User')
        self.agent = create_agent('agent.role@cbelite.ca', first='Mark', last='Carny')
        self.broker_client = Client(); self.broker_client.force_login(self.broker)
        self.admin_client = Client(); self.admin_client.force_login(self.admin)
        self.agent_client = Client(); self.agent_client.force_login(self.agent.user)

    def test_designation_labels_profile_menus_and_helpers(self):
        self.assertTrue(is_broker(self.broker))
        self.assertTrue(is_office_user(self.admin))
        self.assertFalse(is_broker(self.admin))
        self.assertTrue(can_manage_administrators(self.broker))
        self.assertFalse(can_manage_administrators(self.admin))
        self.assertTrue(can_manage_deal_types(self.broker))
        self.assertTrue(can_manage_deal_types(self.admin))
        self.assertTrue(can_reactivate_file(self.admin))
        self.assertFalse(is_broker(self.agent.user))
        self.agent.user.designation = 'broker'; self.agent.user.save(update_fields=['designation'])
        self.assertFalse(is_broker(self.agent.user))

        broker_page = self.broker_client.get('/overview/')
        self.assertContains(broker_page, 'Broker')
        self.assertContains(broker_page, 'Manage Administrators')
        self.assertContains(broker_page, 'Settings')
        admin_page = self.admin_client.get('/overview/')
        self.assertContains(admin_page, 'Administrator')
        self.assertNotContains(admin_page, 'Manage Administrators')
        self.assertNotContains(admin_page, 'aria-label="Manage Admins"')
        self.assertContains(admin_page, 'Settings')
        agent_page = self.agent_client.get('/my-home/')
        self.assertContains(agent_page, 'Mark Carny')
        self.assertContains(agent_page, 'Agent</p>')
        self.assertNotContains(agent_page, 'Manage Administrators')
        self.assertNotContains(agent_page, '>Settings</a>')

    def test_broker_creates_and_manages_admins_ordinary_admin_cannot(self):
        form = {
            'first_name': 'New', 'last_name': 'Admin',
            'email': 'new.admin@cbelite.ca',
            'password1': 'abcd1234', 'password2': 'abcd1234',
            'designation': 'administrator',
        }
        response = self.admin_client.post('/manage-admins/add/', form)
        self.assertRedirects(response, '/overview/', fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(email='new.admin@cbelite.ca').exists())
        self.assertRedirects(
            self.admin_client.get('/manage-admins/'), '/overview/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.admin_client.post(f'/manage-admins/{self.broker.pk}/edit/', {
                'first_name': 'Hacked', 'last_name': 'User',
                'email': 'broker@cbelite.ca', 'designation': 'administrator',
            }), '/overview/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.admin_client.post(f'/manage-admins/{self.broker.pk}/toggle/', {'action': 'disable'}),
            '/overview/', fetch_redirect_response=False,
        )
        self.broker.refresh_from_db()
        self.assertTrue(self.broker.is_active)
        self.assertEqual(self.broker.designation, 'broker')
        self.assertEqual(self.broker.first_name, 'Jay')

        response = self.broker_client.post('/manage-admins/add/', form)
        self.assertRedirects(response, '/manage-admins/')
        created = User.objects.get(email='new.admin@cbelite.ca')
        self.assertEqual(created.role, 'admin')
        self.assertEqual(created.designation_label, 'Administrator')
        self.assertFalse(created.is_superuser)
        self.assertTrue(AuditLog.objects.filter(action='Admin account created').exists())

        # Agent cannot use any admin management endpoint.
        self.agent_client.post('/manage-admins/add/', {**form, 'email': 'agent.admin@cbelite.ca'})
        self.assertFalse(User.objects.filter(email='agent.admin@cbelite.ca').exists())

    def test_last_active_broker_cannot_be_demoted_or_disabled(self):
        response = self.broker_client.post(f'/manage-admins/{self.broker.pk}/edit/', {
            'first_name': 'Jay', 'last_name': 'Gajjar',
            'email': 'broker@cbelite.ca', 'designation': 'administrator',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'last active Broker cannot be demoted')
        self.broker.refresh_from_db()
        self.assertEqual(self.broker.designation, 'broker')

        response = self.broker_client.post(
            f'/manage-admins/{self.broker.pk}/toggle/', {'action': 'disable'},
        )
        self.assertEqual(response.status_code, 302)
        self.broker.refresh_from_db()
        self.assertTrue(self.broker.is_active)

        second = create_admin('second.broker@cbelite.ca', designation='broker')
        response = self.broker_client.post(f'/manage-admins/{self.broker.pk}/edit/', {
            'first_name': 'Jay', 'last_name': 'Gajjar',
            'email': 'broker@cbelite.ca', 'designation': 'administrator',
        })
        self.assertRedirects(
            response, f'/manage-admins/{self.broker.pk}/edit/', fetch_redirect_response=False,
        )
        self.broker.refresh_from_db()
        self.assertEqual(self.broker.designation, 'administrator')
        second.refresh_from_db()
        self.assertEqual(second.designation, 'broker')

    def test_initial_broker_assignment_command_is_explicit_and_idempotent(self):
        self.broker.designation = 'administrator'
        self.broker.save(update_fields=['designation'])
        output = StringIO()
        call_command('assign_initial_broker', '--email', 'office@cbelite.ca', stdout=output)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.designation, 'broker')
        self.assertFalse(self.admin.is_superuser)
        self.assertTrue(self.admin.check_password('1234'))
        audits = AuditLog.objects.filter(action='Broker designation assigned', object_id=str(self.admin.pk))
        self.assertEqual(audits.count(), 1)
        # Existing active Broker means the command refuses to assign another.
        other = create_admin('other.office@cbelite.ca')
        with self.assertRaises(CommandError):
            call_command('assign_initial_broker', '--email', 'other.office@cbelite.ca')
        other.refresh_from_db()
        self.assertEqual(other.designation, '')
        # Idempotent for the account already designated Broker.
        call_command('assign_initial_broker', '--email', 'office@cbelite.ca', stdout=StringIO())
        self.assertEqual(audits.count(), 1)
        disabled = create_admin('disabled@cbelite.ca')
        disabled.is_active = False; disabled.save(update_fields=['is_active'])
        with self.assertRaises(CommandError):
            call_command('assign_initial_broker', '--email', 'disabled@cbelite.ca')
        with self.assertRaises(CommandError):
            call_command('assign_initial_broker', '--email', 'missing@cbelite.ca')


class ReactivationAndHistoryTests(TestCase):
    def setUp(self):
        self.admin = create_admin('office@cbelite.ca', first='Office', last='User')
        self.agent = create_agent('react.agent@cbelite.ca', first='File', last='Agent')
        self.client.force_login(self.admin)

    def _make_file(self, address='45 Reactivate Road', **extra):
        file = create_file(
            self.agent, address, status='active', review_status='approved',
            created_by=self.agent.user, representation='seller', **extra,
        )
        contact = Contact.objects.create(first_name='Buyer', last_name='Person')
        FileContact.objects.create(file=file, contact=contact, role='buyer')
        TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('5000'),
            date_received=date(2026, 12, 1), date_deposited=date(2026, 12, 2),
            is_opening=True,
        )
        return file

    def test_cancelled_file_reactivates_once_preserving_history_and_records(self):
        file = self._make_file()
        original_pk, number = file.pk, file.file_number
        self.client.post(f'/files/{file.pk}/cancel/', {'reason': 'Deal fell through'})
        file.refresh_from_db()
        self.assertEqual(file.status, 'cancelled')
        detail = self.client.get(f'/files/{file.pk}/?tab=details')
        self.assertContains(detail, 'Reactivate File')
        self.assertContains(detail, 'File History')
        self.assertEqual(detail.content.decode().count(f'/files/{file.pk}/reactivate/'), 1)

        history_tab = self.client.get(f'/files/{file.pk}/?tab=history')
        self.assertEqual(history_tab.status_code, 200)
        self.assertContains(history_tab, 'File History')
        self.assertContains(history_tab, 'Deal fell through')
        self.assertContains(history_tab, 'Cancelled')
        dialog = self.client.get(f'/files/{file.pk}/?tab=details&file_history=1')
        self.assertContains(dialog, 'file-history-dialog-title')
        self.assertContains(dialog, 'file-history')

        counts_before = {
            'contacts': file.file_contacts.count(),
            'deposits': TrustDeposit.objects.filter(file=file).count(),
            'payouts': TrustPayout.objects.filter(file=file).count(),
            'commissions': AgentCommissionRecord.objects.filter(transaction=file).count(),
            'submitted': AgentFileAction.objects.filter(file=file, action='submitted').count(),
        }
        response = self.client.post(f'/files/{file.pk}/reactivate/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.pk, original_pk)
        self.assertEqual(file.file_number, number)
        self.assertEqual(file.status, 'pending')
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.status_reason, '')
        self.assertEqual(file.file_contacts.count(), counts_before['contacts'])
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), counts_before['deposits'])
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), counts_before['payouts'])
        self.assertEqual(AgentCommissionRecord.objects.filter(transaction=file).count(), counts_before['commissions'])
        self.assertEqual(AgentFileAction.objects.filter(file=file, action='submitted').count(), counts_before['submitted'])
        self.assertEqual(AuditLog.objects.filter(action='File reactivated', object_id=str(file.pk)).count(), 1)
        pending_page = self.client.get('/files/?status=pending')
        self.assertContains(pending_page, '45 Reactivate Road')
        overview = self.client.get('/overview/')
        self.assertEqual(overview.context['pending_agent_count'], 0)
        detail_after = self.client.get(f'/files/{file.pk}/')
        self.assertNotContains(detail_after, 'Reactivate File')
        self.assertContains(detail_after, 'File History')
        self.assertContains(self.client.get(f'/files/{file.pk}/?tab=history'), 'Cancelled → Pending')
        # Repeat click is idempotent and creates no duplicate history entry.
        self.client.post(f'/files/{file.pk}/reactivate/')
        self.assertEqual(AuditLog.objects.filter(action='File reactivated', object_id=str(file.pk)).count(), 1)
        # Agent cannot reactivate either status nor view office history.
        self.client.post(f'/files/{file.pk}/cancel/', {'reason': 'Again'})
        self.client.force_login(self.agent.user)
        blocked = self.client.post(f'/files/{file.pk}/reactivate/')
        self.assertRedirects(blocked, '/admin-login/', fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual(file.status, 'cancelled')
        agent_history = self.client.get(f'/my-files/{file.pk}/?tab=history')
        self.assertEqual(agent_history.status_code, 200)
        self.assertNotContains(agent_history, 'file-history-dialog-title')
        self.assertNotContains(agent_history, 'Deal fell through')

    def test_void_reactivation_multiple_cycles_and_history_events(self):
        file = create_file(self.agent, '46 Cycle Road', status='pending', review_status='approved')
        self.client.post(f'/files/{file.pk}/void/', {'reason': 'Duplicate mistake'})
        file.refresh_from_db(); self.assertEqual(file.status, 'void')
        self.client.post(f'/files/{file.pk}/reactivate/')
        file.refresh_from_db(); self.assertEqual(file.status, 'pending')
        self.client.post(f'/files/{file.pk}/cancel/', {'reason': 'Client changed mind'})
        self.client.post(f'/files/{file.pk}/reactivate/')
        file.refresh_from_db(); self.assertEqual(file.status, 'pending')
        events = file_history_events(file)
        titles = [event['title'] for event in events]
        self.assertIn('Pending → Void', titles)
        self.assertIn('Void → Pending', titles)
        self.assertIn('Pending → Cancelled', titles)
        self.assertIn('Cancelled → Pending', titles)
        combined = ' '.join(event['reason'] for event in events)
        self.assertIn('Duplicate mistake', combined)
        self.assertIn('Client changed mind', combined)
        reactivated = [e for e in events if e['action'] == 'File reactivated']
        self.assertEqual(len(reactivated), 2)
        self.assertTrue(all(e['actor'] == 'Office User' and e['timestamp'] for e in reactivated))
        history = self.client.get(f'/files/{file.pk}/?tab=history')
        self.assertContains(history, 'Duplicate mistake')
        self.assertContains(history, 'Client changed mind')
        self.assertContains(history, 'Pending → Cancelled')
        self.assertContains(history, 'Void → Pending')


class DynamicDealTypeTests(TestCase):
    def setUp(self):
        self.broker = create_admin(
            'broker@cbelite.ca', first='Jay', last='Broker', designation='broker',
        )
        self.admin = create_admin('office@cbelite.ca', first='Office', last='Admin')
        self.agent = create_agent('deal.agent@cbelite.ca', first='Deal', last='Agent')
        self.broker_client = Client(); self.broker_client.force_login(self.broker)
        self.admin_client = Client(); self.admin_client.force_login(self.admin)
        self.agent_client = Client(); self.agent_client.force_login(self.agent.user)

    def test_settings_access_crud_validation_and_visibility(self):
        self.assertEqual(
            list(DealType.objects.values_list('key', 'name', 'office_only')),
            [
                ('resale', 'Resale', False), ('new_home', 'New Construction', False),
                ('shay_homes', 'Shay Homes', True),
            ],
        )
        settings = self.broker_client.get('/settings/')
        self.assertContains(settings, 'Settings')
        self.assertContains(settings, 'Deal Types')
        self.assertEqual(self.admin_client.get('/settings/deal-types/').status_code, 200)
        self.assertRedirects(
            self.agent_client.get('/settings/deal-types/'), '/my-home/', fetch_redirect_response=False,
        )
        self.agent_client.post('/settings/deal-types/add/', {'name': 'Agent Hack'})
        self.assertFalse(DealType.objects.filter(name='Agent Hack').exists())

        response = self.broker_client.post('/settings/deal-types/add/', {
            'name': '  Custom Development  ', 'office_only': '',
        })
        self.assertRedirects(response, '/settings/deal-types/')
        custom = DealType.objects.get(name='Custom Development')
        self.assertTrue(custom.is_active)
        self.assertFalse(custom.office_only)
        self.assertLessEqual(len(custom.key), 15)
        self.assertContains(self.broker_client.get('/settings/deal-types/'), 'Custom Development')
        self.assertContains(self.broker_client.get('/files/add/'), 'Custom Development')
        self.assertContains(self.agent_client.get('/my-files/add/'), 'Custom Development')
        self.assertIn(('custom' if False else custom.key, 'Custom Development'), deal_type_filter_choices())
        self.assertIn('Custom Development', self.agent_client.get('/my-files/').content.decode())

        blank = self.broker_client.post('/settings/deal-types/add/', {'name': '   '})
        self.assertEqual(blank.status_code, 200)
        self.assertFalse(DealType.objects.filter(name='').exists())
        duplicate = self.broker_client.post('/settings/deal-types/add/', {'name': 'custom development'})
        self.assertEqual(duplicate.status_code, 200)
        self.assertContains(duplicate, 'already exists')
        self.assertEqual(DealType.objects.filter(name__iexact='custom development').count(), 1)

        office_only = self.admin_client.post('/settings/deal-types/add/', {
            'name': 'Internal Program', 'office_only': 'on',
        })
        self.assertRedirects(office_only, '/settings/deal-types/')
        internal = DealType.objects.get(name='Internal Program')
        self.assertTrue(internal.office_only)
        self.assertContains(self.admin_client.get('/files/add/'), 'Internal Program')
        self.assertNotContains(self.agent_client.get('/my-files/add/'), 'Internal Program')
        payload = file_form_payload(self.agent, address='900 Hack Deal Road', deal_type=internal.key)
        payload.pop('status', None)
        rejected = self.agent_client.post('/my-files/add/', payload)
        self.assertEqual(rejected.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='900 Hack Deal Road').exists())

    def test_rename_archive_preserve_transactions_financial_keys_and_agency_rules(self):
        existing = create_file(
            self.agent, '910 Renamed Road', status='active', review_status='approved',
            representation='seller', deal_type='new_home',
        )
        trust_profile = TrustFileProfile.objects.create(
            file=existing, side='seller', deal_type='new_home',
        )
        BrokerProfile = self.broker  # noqa: N806
        response = self.broker_client.post(f'/settings/deal-types/{DealType.objects.get(key="new_home").pk}/edit/', {
            'name': 'New Build',
        })
        self.assertRedirects(response, '/settings/deal-types/')
        new_home = DealType.objects.get(key='new_home')
        self.assertEqual(new_home.name, 'New Build')
        existing.refresh_from_db(); trust_profile.refresh_from_db()
        self.assertEqual(existing.deal_type, 'new_home')
        self.assertEqual(existing.get_deal_type_display(), 'New Build')
        self.assertEqual(trust_profile.get_deal_type_display(), 'New Build')
        self.assertEqual(transaction_workflow(existing), 'seller_new_home')
        self.assertContains(self.broker_client.get('/files/add/'), 'New Build')
        self.assertNotContains(self.broker_client.get('/files/add/'), 'New Construction')

        shay = DealType.objects.get(key='shay_homes')
        self.broker_client.post(f'/settings/deal-types/{shay.pk}/edit/', {
            'name': 'Builder Program', 'office_only': 'on',
        })
        shay.refresh_from_db()
        self.assertEqual(shay.key, 'shay_homes')
        self.assertTrue(shay.office_only)
        self.assertContains(self.broker_client.get('/files/add/'), 'Builder Program')
        self.assertNotContains(self.agent_client.get('/my-files/add/'), 'Builder Program')
        shay_payload = file_form_payload(self.agent, address='911 Shay Rename Road', deal_type='shay_homes')
        shay_payload.pop('status', None)
        self.assertEqual(self.agent_client.post('/my-files/add/', shay_payload).status_code, 200)

        # Archive a referenced category: hidden from new selections, preserved on records.
        archive_response = self.broker_client.post(f'/settings/deal-types/{new_home.pk}/delete/')
        self.assertRedirects(archive_response, '/settings/deal-types/')
        new_home.refresh_from_db()
        self.assertFalse(new_home.is_active)
        self.assertContains(self.broker_client.get('/settings/deal-types/'), 'Archived')
        self.assertNotContains(self.broker_client.get('/files/add/'), 'New Build')
        self.assertNotContains(self.agent_client.get('/my-files/add/'), 'New Build')
        existing.refresh_from_db()
        self.assertEqual(existing.deal_type, 'new_home')
        self.assertEqual(existing.get_deal_type_display(), 'New Build')
        self.assertEqual(TrustFileProfile.objects.get(file=existing).deal_type, 'new_home')
        # Existing archived file remains editable without changing its category.
        edit_page = self.broker_client.get(f'/files/{existing.pk}/edit/')
        self.assertContains(edit_page, 'New Build (archived)')
        payload = file_form_payload(
            self.agent, address='910 Renamed Road', status='active',
            representation='seller', deal_type='new_home',
        )
        self.assertRedirects(
            self.broker_client.post(f'/files/{existing.pk}/edit/', payload),
            f'/files/{existing.pk}/',
        )
        existing.refresh_from_db()
        self.assertEqual(existing.deal_type, 'new_home')
        self.assertEqual(existing.get_deal_type_display(), 'New Build')

        # Archived category cannot be selected on a new file.
        forged = self.broker_client.post('/files/add/', file_form_payload(
            self.agent, address='912 Forged Archive Road', deal_type='new_home',
        ))
        self.assertEqual(forged.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='912 Forged Archive Road').exists())

        # If the default Resale is archived, new forms do not silently substitute it.
        resale = DealType.objects.get(key='resale')
        self.broker_client.post(f'/settings/deal-types/{resale.pk}/delete/')
        add_without_deal = self.broker_client.post('/files/add/', file_form_payload(
            self.agent, address='913 No Default Road', deal_type='',
        ))
        self.assertEqual(add_without_deal.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='913 No Default Road').exists())


class FileActionsHoverTests(TestCase):
    def setUp(self):
        self.agent = create_agent('hover.agent@cbelite.ca', first='Hover', last='Agent')
        self.file = create_file(
            self.agent, '920 Hover Road', status='pending', review_status='approved',
            created_by=self.agent.user,
        )
        self.draft = create_file(
            self.agent, '921 Hover Draft Road', status='pending', review_status='draft',
            created_by=self.agent.user,
        )
        self.client.force_login(self.agent.user)

    def test_listings_use_circular_three_dot_actions_beside_filename(self):
        page = self.client.get('/my-files/')
        html = page.content.decode()
        self.assertNotIn('>Actions</th>', html)
        self.assertContains(page, 'file-address-cell')
        self.assertContains(page, 'file-address-actions')
        self.assertContains(page, 'data-row-actions')
        self.assertContains(page, 'row-actions-trigger')
        self.assertContains(page, 'aria-label="Actions for 920 Hover Road"')
        self.assertContains(page, 'more_horiz')
        self.assertNotContains(page, 'expand_more')
        self.assertNotContains(page, 'data-quick-status-trigger')
        self.assertNotContains(page, 'quick-status-dialog')
        self.assertContains(page, '>Contacts</a>')
        self.assertContains(page, 'Open file')
        self.assertContains(page, 'Edit draft')
        self.assertNotContains(page, f'/files/{self.file.pk}/void/')
        self.assertNotContains(page, f'/files/{self.file.pk}/cancel/')
        self.assertNotContains(page, f'/files/{self.file.pk}/reactivate/')
        self.assertNotContains(page, 'Internal notes')

        admin = create_admin(designation='broker')
        admin_client = Client(); admin_client.force_login(admin)
        admin_page = admin_client.get('/files/')
        self.assertNotContains(admin_page, '>Actions</th>')
        self.assertContains(admin_page, 'file-address-cell')
        self.assertContains(admin_page, 'file-address-actions')
        self.assertContains(admin_page, 'row-actions-trigger')
        self.assertContains(admin_page, 'more_horiz')
        self.assertNotContains(admin_page, 'expand_more')
        self.assertContains(admin_page, 'data-quick-status-trigger')
        self.assertContains(admin_page, 'quick-status-dialog')

        source_css = open('static/src/app.css').read()
        self.assertIn('.file-address-cell:hover .file-address-actions', source_css)
        self.assertIn('.file-address-cell:focus-within .file-address-actions', source_css)
        self.assertIn('.row-actions-trigger', source_css)


class AsyncGraphPartialTests(TestCase):
    def setUp(self):
        self.admin = create_admin('broker@cbelite.ca', designation='broker')
        self.agent = create_agent(
            'graph.agent@cbelite.ca', first='Graph', last='Agent',
            annual_cap_cents=to_cents('10000'), cap_accumulated_cents=to_cents('1000'),
        )
        sold = create_file(
            self.agent, '930 Graph Sold Road', status='sold', review_status='approved',
            close_date=timezone.localdate(), sale_price_cents=to_cents('300000'),
        )
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=sold, commission_cents=to_cents('5000'),
            office_split_cents=0, final_pay_cents=to_cents('5000'), plan='split',
        )
        self.client.force_login(self.agent.user)
        self.admin_client = Client(); self.admin_client.force_login(self.admin)

    def test_home_wraps_partial_and_partial_endpoint_is_authenticated_html_only(self):
        page = self.client.get('/my-home/')
        html = page.content.decode()
        self.assertContains(page, 'id="agent-performance"')
        self.assertContains(page, '/my-home/performance/')
        self.assertEqual(html.count('id="agent-performance"'), 1)
        self.assertContains(page, 'data-performance-control')
        self.assertNotContains(page, 'data-autosubmit-change')
        self.assertContains(page, 'data-performance-link')
        self.assertContains(page, 'data-performance-loading')
        self.assertContains(page, 'data-performance-error')
        self.assertContains(page, 'data-performance-metric="commission_earned"')

        partial = self.client.get(
            '/my-home/performance/?metric=commission_earned&range=year&compare=1',
        )
        self.assertEqual(partial.status_code, 200)
        body = partial.content.decode()
        self.assertIn('id="sales-volume"', body)
        self.assertIn('data-metric="commission_earned"', body)
        self.assertIn('data-range="year"', body)
        self.assertIn('data-compare="1"', body)
        self.assertIn('data-performance-link', body)
        self.assertNotIn('<html', body)
        self.assertNotIn('id="portal-sidebar"', body)
        self.assertNotIn('id="agent-performance"', body)
        self.assertTrue(partial.templates[0].name.endswith('accounts/partials/performance_graph.html'))
        self.assertContains(partial, 'Previous year')

        upcoming = self.client.get(
            '/my-home/performance/?metric=upcoming_commission&range=month&compare=1',
        )
        self.assertContains(upcoming, 'data-compare="0"')
        self.assertNotContains(upcoming, 'data-comparison-summary')
        self.assertIn('aria-disabled="true"', upcoming.content.decode())

        # Admin / anonymous cannot load an agent private partial.
        self.assertEqual(self.admin_client.get('/my-home/performance/').status_code, 302)
        anon = Client().get('/my-home/performance/')
        self.assertEqual(anon.status_code, 302)
        self.assertIn('/agent-login/', anon['Location'])

    def test_graph_requests_remain_read_only(self):
        before = (
            AgentCommissionRecord.objects.count(),
            TrustDeposit.objects.count(),
            TrustPayout.objects.count(),
            TransactionFile.objects.count(),
            self.agent.cap_accumulated_cents,
        )
        for qs in (
            '?metric=sales_volume&range=week',
            '?metric=commission_earned&range=year&compare=1',
            '?metric=upcoming_commission&range=month',
            '?metric=cap_contributions&range=year',
        ):
            self.assertEqual(self.client.get('/my-home/performance/' + qs).status_code, 200)
        self.agent.refresh_from_db()
        after = (
            AgentCommissionRecord.objects.count(),
            TrustDeposit.objects.count(),
            TrustPayout.objects.count(),
            TransactionFile.objects.count(),
            self.agent.cap_accumulated_cents,
        )
        self.assertEqual(before, after)
