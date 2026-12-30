"""Client requirements: A-D independence, private CRM deletion, file void, linked drafts."""
from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from core.models import AuditLog
from contacts.models import Contact, FileContact
from crm.models import ContactFileLink, CrmActivity, CrmContact, Lead
from crm.services import contact_reminder_box, delete_crm_contact
from tests.helpers import create_admin, create_agent, create_file
from transactions.models import AgentFileAction, TransactionFile, TrustDeposit


def contact_form_payload(contact, **extra):
    payload = {
        'name': contact.name,
        'email': contact.email,
        'phone': contact.phone,
        'address': contact.address,
        'birthday': contact.birthday.isoformat() if contact.birthday else '',
        'house_anniversary': (
            contact.house_anniversary.isoformat() if contact.house_anniversary else ''
        ),
        'marriage_anniversary': (
            contact.marriage_anniversary.isoformat() if contact.marriage_anniversary else ''
        ),
        'classification': contact.classification,
        'database_level': contact.database_level or '',
        'source': contact.source or 'personal',
        'referred_by': contact.referred_by_id or '',
        'last_contacted_at': (
            contact.last_contacted_at.isoformat() if contact.last_contacted_at else ''
        ),
        'next_follow_up_date': (
            contact.next_follow_up_date.isoformat() if contact.next_follow_up_date else ''
        ),
        'notes': contact.notes,
        'role_tags': contact.role_tags or [],
    }
    payload.update(extra)
    return payload


class AdLabelIndependenceTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('labels@cbelite.ca', 'Label', 'Agent')
        self.other = create_agent('other.labels@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Label Person', email='label@example.ca',
            classification='database', pipeline_status='active',
            database_level='', notes='Keep this note',
            next_follow_up_date=self.today + timedelta(days=4),
        )
        self.file = create_file(
            self.agent, '10 Label File Road', status='pending', review_status='draft',
            created_by=self.agent.user, primary_crm_contact=self.contact,
            primary_crm_contact_role='buyer',
        )

    def test_a_d_label_is_optional_independent_and_does_not_change_links_or_reminders(self):
        self.assertEqual(self.contact.get_classification_display(), 'Contact')
        self.assertEqual(self.contact.database_level, '')

        # Assign A-D label: stage/pipeline/file/reminder unchanged.
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/edit/',
            contact_form_payload(self.contact, database_level='B'),
        )
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        self.contact.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.contact.database_level, 'B')
        self.assertEqual(self.contact.classification, 'database')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.next_follow_up_date, self.today + timedelta(days=4))
        self.assertEqual(self.file.status, 'pending')
        self.assertEqual(self.file.review_status, 'draft')
        self.assertEqual(self.file.primary_crm_contact, self.contact)

        # Stage changes preserve A-D label and linked draft file.
        for stage in ('lead', 'customer', 'database'):
            response = self.client.post(
                f'/crm/contacts/{self.contact.pk}/status/', {'classification': stage},
            )
            self.assertEqual(response.status_code, 302)
            self.contact.refresh_from_db()
            self.file.refresh_from_db()
            self.assertEqual(self.contact.classification, stage)
            self.assertEqual(self.contact.database_level, 'B')
            self.assertEqual(self.file.status, 'pending')
            self.assertEqual(self.file.primary_crm_contact, self.contact)

        # Remove A-D label completely: stage/pipeline/file/reminder stay unchanged.
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/edit/',
            contact_form_payload(self.contact, database_level=''),
        )
        self.assertEqual(response.status_code, 302)
        self.contact.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.contact.database_level, '')
        self.assertEqual(self.contact.classification, 'database')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.next_follow_up_date, self.today + timedelta(days=4))
        self.assertEqual(self.file.primary_crm_contact, self.contact)
        self.assertEqual(contact_reminder_box(self.agent)['total_count'], 1)


class CrmDeleteTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('voidcrm@cbelite.ca', 'Void', 'Crm')
        self.other = create_agent('other.voidcrm@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)

    def test_delete_requires_owner_confirmation_and_only_removes_private_data(self):
        for stage in ('database', 'lead', 'customer', 'closed', 'cancelled'):
            with self.subTest(stage=stage):
                person = CrmContact.objects.create(
                    agent=self.agent, name='Private Client', classification=stage,
                )
                note = person.private_notes.create(body='Private note')
                lead = Lead.objects.create(agent=self.agent, name='Private Lead', crm_contact=person)
                activity = CrmActivity.objects.create(agent=self.agent, crm_contact=person,
                                                       subject='Call back')
                url = f'/crm/contacts/{person.pk}/delete/'
                profile = self.client.get(f'/crm/contacts/{person.pk}/')
                self.assertContains(profile, url)
                self.assertNotContains(profile, f'/crm/contacts/{person.pk}/void/')
                self.assertContains(self.client.get(url), 'permanently lost')
                self.client.post(url, {})
                self.assertTrue(CrmContact.objects.filter(pk=person.pk).exists())
                for actor in (self.other.user, self.admin):
                    outsider = Client()
                    outsider.force_login(actor)
                    self.assertIn(outsider.post(url, {'confirm': 'delete'}).status_code, (302, 404))
                    with self.assertRaises(PermissionError):
                        delete_crm_contact(person, actor)
                self.assertRedirects(self.client.post(url, {'confirm': 'delete'}), '/crm/contacts/')
                for row in (person, lead, note, activity):
                    self.assertFalse(type(row).objects.filter(pk=row.pk).exists())
                self.assertEqual(self.client.post(url, {'confirm': 'delete'}).status_code, 404)
                log = AuditLog.objects.get(action='CRM contact deleted', object_id=str(person.pk))
                self.assertNotIn('Private Client', log.summary)

    def test_block_every_open_link_and_preserve_closed_file_snapshot(self):
        shared = Contact.objects.create(first_name='File', last_name='Person')
        person = CrmContact.objects.create(
            agent=self.agent, name='Private Name', linked_contact=shared,
        )
        url = f'/crm/contacts/{person.pk}/delete/'
        file = create_file(self.agent, status='sold', primary_crm_contact=person,
                           primary_crm_contact_role='buyer')
        link = FileContact.objects.create(file=file, contact=shared, role='buyer',
                                          snapshot_first_name='Original', snapshot_email='kept@example.ca')
        hidden = create_file(self.other, 'Hidden address')
        ContactFileLink.objects.create(contact=person, file=hidden, role='buyer')
        additional = create_file(self.agent)
        Lead.objects.create(agent=self.agent, name='Legacy', crm_contact=person, file=additional)
        shared_only = create_file(self.agent)
        FileContact.objects.create(file=shared_only, contact=shared, role='seller')
        for pending in (file, additional, shared_only, hidden):
            page = self.client.get(url)
            self.assertContains(page, 'paid out and closed')
            self.assertNotContains(page, hidden.address)
            self.assertNotContains(page, 'Delete permanently')
            self.client.post(url, {'confirm': 'delete'})
            self.assertTrue(CrmContact.objects.filter(pk=person.pk).exists())
            TransactionFile.objects.filter(pk=pending.pk).update(completed_at=timezone.now())
        self.assertContains(self.client.get(url), 'Delete permanently')
        # Reopening between confirmation and POST must restore the block.
        TransactionFile.objects.filter(pk=file.pk).update(completed_at=None)
        self.client.post(url, {'confirm': 'delete'})
        self.assertTrue(CrmContact.objects.filter(pk=person.pk).exists())
        TransactionFile.objects.filter(pk=file.pk).update(completed_at=timezone.now())
        self.assertRedirects(self.client.post(url, {'confirm': 'delete'}), '/crm/contacts/')
        file.refresh_from_db()
        link.refresh_from_db()
        self.assertIsNone(file.primary_crm_contact_id)
        self.assertEqual(link.contact, shared)
        self.assertEqual(link.snapshot_first_name, 'Original')
        self.assertEqual(link.snapshot_email, 'kept@example.ca')
        self.assertContains(self.client.get(f'/my-files/{file.pk}/?tab=contacts'), 'Original')


class AgentFileVoidTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('voidfile@cbelite.ca', 'Void', 'File')
        self.other = create_agent('other.voidfile@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)

    def _draft(self, address='20 Void Draft Road', **extra):
        return create_file(
            self.agent, address, status='pending', review_status='draft',
            created_by=self.agent.user, representation='buyer', **extra,
        )

    def test_agent_can_void_own_draft_with_history_and_voided_view(self):
        file = self._draft()
        page = self.client.get(f'/my-files/{file.pk}/void/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'Void draft {file.file_number}')
        response = self.client.post(f'/my-files/{file.pk}/void/', {
            'reason': 'Entered twice',
        })
        self.assertRedirects(response, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.status, 'void')
        self.assertEqual(file.review_status, 'draft')
        self.assertEqual(file.status_reason, 'Entered twice')
        self.assertEqual(file.status_changed_by, self.agent.user)
        self.assertTrue(TransactionFile.objects.filter(pk=file.pk).exists())
        action = AgentFileAction.objects.get(file=file, action='voided')
        self.assertIn('voided by agent', action.detail.lower())
        self.assertTrue(AuditLog.objects.filter(
            action='Agent draft file voided', object_id=str(file.pk),
        ).exists())
        detail = self.client.get(f'/my-files/{file.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'This file is Void')
        self.assertNotContains(detail, 'Reply / message')
        voided_list = self.client.get('/my-files/voided/')
        self.assertEqual(voided_list.status_code, 200)
        self.assertContains(voided_list, file.file_number)
        self.assertContains(voided_list, file.address)
        self.assertNotContains(self.client.get('/my-files/'), file.address)

        # Repeated POST is idempotent and creates no duplicate void history.
        repeat = self.client.post(f'/my-files/{file.pk}/void/', {'reason': 'Again'})
        self.assertRedirects(repeat, f'/my-files/{file.pk}/')
        self.assertEqual(AgentFileAction.objects.filter(file=file, action='voided').count(), 1)
        self.assertEqual(AuditLog.objects.filter(
            action='Agent draft file voided', object_id=str(file.pk),
        ).count(), 1)
        file.refresh_from_db()
        self.assertEqual(file.status_reason, 'Entered twice')
        # Voided draft cannot be edited or deleted as an ordinary draft.
        self.assertEqual(self.client.post(f'/my-files/{file.pk}/delete/').status_code, 404)
        self.assertEqual(self.client.post(f'/my-files/{file.pk}/edit/').status_code, 404)

    def test_agent_cannot_void_another_agents_file_or_admin_created_file(self):
        other_file = create_file(
            self.other, '21 Other Void Road', status='pending', review_status='draft',
            created_by=self.other.user,
        )
        admin_file = create_file(
            self.agent, '22 Admin Draft Road', status='pending', review_status='draft',
            created_by=self.admin,
        )
        for target in (other_file, admin_file):
            self.assertEqual(
                self.client.get(f'/my-files/{target.pk}/void/').status_code, 404,
            )
            self.assertEqual(
                self.client.post(f'/my-files/{target.pk}/void/', {'reason': 'No'}).status_code,
                404,
            )
            target.refresh_from_db()
            self.assertEqual(target.status, 'pending')
        admin = Client()
        admin.force_login(self.admin)
        self.assertNotContains(admin.get('/files/agent-created/?show_voided=1'), other_file.file_number)

    def test_void_linked_draft_records_contact_or_lead_choice_and_preserves_label_history(self):
        referrer = CrmContact.objects.create(
            agent=self.agent, name='Linked Referrer', classification='database',
        )
        customer = CrmContact.objects.create(
            agent=self.agent, name='Linked Customer', classification='customer',
            pipeline_status='active', database_level='D', notes='Customer private note',
            referred_by=referrer,
        )
        activity = CrmActivity.objects.create(
            agent=self.agent, crm_contact=customer, kind='call',
            subject='Customer call', completed_on=timezone.localdate(),
        )
        file = self._draft(
            '23 Linked Draft Road', primary_crm_contact=customer,
            primary_crm_contact_role='buyer',
        )
        page = self.client.get(f'/my-files/{file.pk}/void/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Linked Customer: Linked Customer')
        self.assertContains(page, 'value="contact"')
        self.assertContains(page, 'value="lead"')

        missing_choice = self.client.post(f'/my-files/{file.pk}/void/', {
            'reason': 'No choice yet',
        })
        self.assertEqual(missing_choice.status_code, 200)
        self.assertContains(missing_choice, 'Contact or a Lead')
        file.refresh_from_db()
        customer.refresh_from_db()
        self.assertEqual(file.status, 'pending')
        self.assertEqual(customer.classification, 'customer')
        self.assertFalse(AgentFileAction.objects.filter(file=file, action='voided').exists())

        response = self.client.post(f'/my-files/{file.pk}/void/', {
            'resulting_stage': 'lead', 'reason': 'Draft mistake',
        })
        self.assertRedirects(response, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        customer.refresh_from_db()
        self.assertEqual(file.status, 'void')
        self.assertEqual(customer.classification, 'lead')
        self.assertEqual(customer.pipeline_status, 'active')
        self.assertEqual(customer.database_level, 'D')
        self.assertEqual(customer.notes, 'Customer private note')
        self.assertEqual(customer.referred_by, referrer)
        self.assertEqual(customer.primary_files.get(pk=file.pk), file)
        self.assertTrue(CrmActivity.objects.filter(pk=activity.pk, crm_contact=customer).exists())
        voided_list = self.client.get('/my-files/voided/')
        self.assertContains(voided_list, file.file_number)
        self.assertContains(voided_list, customer.name)
        self.assertContains(voided_list, 'Void reason: Draft mistake')
        action = AgentFileAction.objects.get(file=file, action='voided')
        self.assertEqual(action.snapshot['resulting_crm_stage'], 'lead')
        self.assertEqual(action.snapshot['resulting_crm_stage_label'], 'Lead')
        audit = AuditLog.objects.filter(
            action='Agent draft file voided', object_id=str(file.pk),
        ).latest('pk')
        self.assertIn('Lead', audit.summary)
        self.assertIn('no financial or trust records changed', audit.summary.lower())
        self.assertTrue(AuditLog.objects.filter(
            action='CRM contact stage changed after file void',
            object_id=str(customer.pk),
        ).exists())
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), 0)

        # Repeating the void does not rewrite history or change the contact again.
        repeat = self.client.post(f'/my-files/{file.pk}/void/', {
            'resulting_stage': 'contact',
        })
        self.assertRedirects(repeat, f'/my-files/{file.pk}/')
        customer.refresh_from_db()
        self.assertEqual(customer.classification, 'lead')
        self.assertEqual(AgentFileAction.objects.filter(file=file, action='voided').count(), 1)

        # Contact choice works too.
        customer_two = CrmContact.objects.create(
            agent=self.agent, name='Linked Customer Two', classification='customer',
            database_level='A',
        )
        file_two = self._draft(
            '24 Linked Draft Two Road', primary_crm_contact=customer_two,
            primary_crm_contact_role='buyer',
        )
        response = self.client.post(f'/my-files/{file_two.pk}/void/', {
            'resulting_stage': 'contact',
        })
        self.assertRedirects(response, f'/my-files/{file_two.pk}/')
        customer_two.refresh_from_db()
        self.assertEqual(customer_two.classification, 'database')
        self.assertEqual(customer_two.database_level, 'A')

    def test_submitted_finalized_and_posted_files_are_protected_from_agent_void(self):
        from django.utils import timezone
        from transactions.deal_sheet import set_acceptance_date
        submitted = self._draft('25 Submitted Void Road', conditions_status='no',
                                offer_date=timezone.localdate(), possession_date=timezone.localdate())
        set_acceptance_date(submitted, timezone.localdate())
        submit = self.client.post(f'/my-files/{submitted.pk}/submit/')
        self.assertEqual(submit.status_code, 302)
        blocked = self.client.post(f'/my-files/{submitted.pk}/void/', {'reason': 'Try'})
        self.assertRedirects(blocked, f'/my-files/{submitted.pk}/')
        submitted.refresh_from_db()
        self.assertEqual(submitted.status, 'pending')
        self.assertEqual(submitted.review_status, 'under_review')
        self.assertTrue(AgentFileAction.objects.filter(
            file=submitted, action='void_blocked',
        ).exists())

        finalized = create_file(
            self.agent, '26 Finalized Void Road', status='active',
            review_status='approved', created_by=self.agent.user,
        )
        blocked = self.client.post(f'/my-files/{finalized.pk}/void/', {
            'resulting_stage': 'contact',
        })
        self.assertRedirects(blocked, f'/my-files/{finalized.pk}/')
        finalized.refresh_from_db()
        self.assertEqual(finalized.status, 'active')
        self.assertTrue(AgentFileAction.objects.filter(
            file=finalized, action='void_blocked',
        ).exists())
        # Existing admin-only void route is not opened to agents.
        admin_route = self.client.post(f'/files/{finalized.pk}/void/', {'reason': 'Try'})
        self.assertRedirects(admin_route, '/admin-login/', fetch_redirect_response=False)

        # Posted trust history still blocks a draft void safely.
        posted = self._draft('27 Posted Trust Draft Road')
        TrustDeposit.objects.create(
            file=posted, amount_cents=1000,
            date_deposited=timezone.localdate(), is_opening=True,
        )
        blocked = self.client.post(f'/my-files/{posted.pk}/void/', {'reason': 'Try'})
        self.assertEqual(blocked.status_code, 200)
        self.assertContains(blocked, 'posted trust activity')
        posted.refresh_from_db()
        self.assertEqual(posted.status, 'pending')


class VoidedContactFileSelectorTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('selector.void@cbelite.ca', 'Selector', 'Agent')
        self.other = create_agent('selector.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.active = CrmContact.objects.create(
            agent=self.agent, name='Active Selector Person',
            email='active.selector@example.ca', classification='database',
            pipeline_status='active', database_level='A',
        )
        self.voided = CrmContact.objects.create(
            agent=self.agent, name='Voided Selector Person',
            email='voided.selector@example.ca', classification='database',
            pipeline_status='active', database_level='B',
        )
        CrmContact.objects.filter(pk=self.voided.pk).update(voided_at=timezone.now())

    def _payload(self, **extra):
        payload = {
            'agent': self.agent.pk, 'type': 'residential', 'deal_type': 'resale',
            'mls_no': 'ML-VOID', 'address': '90 Selector Road',
            'city': 'Winnipeg', 'postal_code': '', 'representation': 'buyer',
            'primary_crm_contact': self.active.pk,
            'primary_crm_contact_role': 'buyer',
            'offer_date': '2026-11-01', 'condition_removal_date': '',
            'mortgage_condition_date': '', 'inspection_condition_date': '',
            'lawyer_condition_date': '', 'other_condition_date': '',
            'other_condition_text': '', 'possession_date': '',
            'list_date': '', 'sale_price': '',
        }
        payload.update(extra)
        return payload

    def test_voided_contact_excluded_from_new_file_selector_and_backend_validation(self):
        page = self.client.get('/my-files/add/')
        self.assertEqual(page.status_code, 200)
        choices = page.context['form'].fields['primary_crm_contact'].queryset
        self.assertIn(self.active, choices)
        self.assertNotIn(self.voided, choices)
        self.assertContains(page, 'Active Selector Person')
        self.assertNotContains(page, 'Voided Selector Person')

        response = self.client.post('/my-files/add/', self._payload(
            primary_crm_contact=self.voided.pk,
            address='91 Blocked Void Selector Road',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(
            address='91 Blocked Void Selector Road',
        ).exists())

        prefill = self.client.get(f'/my-files/add/?crm_contact={self.voided.pk}')
        self.assertIsNone(prefill.context['prefilled_contact'])
        self.assertNotContains(prefill, 'Voided Selector Person')

    def test_existing_draft_link_to_voided_contact_is_labelled_and_preserved(self):
        draft = create_file(
            self.agent, '92 Historical Selector Road', status='pending',
            review_status='draft', created_by=self.agent.user,
            primary_crm_contact=self.active, primary_crm_contact_role='buyer',
        )
        CrmContact.objects.filter(pk=self.active.pk).update(voided_at=timezone.now())
        self.active.refresh_from_db()
        self.assertIsNotNone(self.active.voided_at)
        page = self.client.get(f'/my-files/{draft.pk}/edit/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'data-inactive="{self.active.pk}"')
        self.assertContains(page, 'This draft is linked to a voided Contact')
        response = self.client.post(f'/my-files/{draft.pk}/edit/', self._payload(
            primary_crm_contact=self.active.pk,
            address='93 Updated Historical Selector Road',
        ))
        self.assertRedirects(response, f'/my-files/{draft.pk}/')
        draft.refresh_from_db()
        self.assertEqual(draft.primary_crm_contact_id, self.active.pk)
        self.assertEqual(draft.address, '93 Updated Historical Selector Road')


class LinkedFilesAndLegacyPreservationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('linked@cbelite.ca', 'Linked', 'Agent')
        self.other = create_agent('other.linked@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)

    def test_customer_profile_shows_authorized_linked_draft_and_other_states(self):
        customer = CrmContact.objects.create(
            agent=self.agent, name='Profile Customer', classification='customer',
            pipeline_status='active',
        )
        draft = create_file(
            self.agent, '30 Profile Draft Road', status='pending', review_status='draft',
            created_by=self.agent.user,
            primary_crm_contact=customer, primary_crm_contact_role='buyer',
        )
        approved = create_file(
            self.agent, '31 Profile Approved Road', status='active',
            review_status='approved', created_by=self.agent.user,
            primary_crm_contact=customer, primary_crm_contact_role='seller',
        )
        other_file = create_file(
            self.other, '32 Other Agent Linked Road', status='pending',
            review_status='draft', created_by=self.other.user,
            primary_crm_contact=customer, primary_crm_contact_role='buyer',
        )
        page = self.client.get(f'/crm/contacts/{customer.pk}/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, draft.file_number)
        self.assertContains(page, draft.address)
        self.assertContains(page, f'/my-files/{draft.pk}/')
        self.assertContains(page, 'Draft')
        self.assertContains(page, approved.file_number)
        self.assertContains(page, 'Approved')
        self.assertNotContains(page, other_file.file_number)
        # Another agent still cannot open this private contact or its draft.
        other = Client()
        other.force_login(self.other.user)
        self.assertEqual(other.get(f'/crm/contacts/{customer.pk}/').status_code, 404)
        self.assertEqual(other.get(f'/my-files/{draft.pk}/').status_code, 404)

    def test_previously_archived_legacy_contacts_remain_read_only(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Legacy Linked Person', archived_at=timezone.now(),
            voided_at=timezone.now(),
        )
        legacy = Lead.objects.create(agent=self.agent, name='Legacy', crm_contact=contact)
        self.client.post(f'/crm/contacts/{contact.pk}/delete/', {'confirm': 'delete'})
        legacy.refresh_from_db()
        self.assertEqual(legacy.crm_contact, contact)
        self.assertContains(self.client.get(f'/crm/contacts/{contact.pk}/'), 'Read-only history')
