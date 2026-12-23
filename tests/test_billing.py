from datetime import date
from decimal import Decimal

from django.test import TestCase

from agents.models import AgentCommissionRecord, CapContribution, FileCapPosting
from billing.models import BillingSide
from billing.services import (
    billing_sides_summary, calculate_side_values, cap_preview,
    ensure_billing_sides, fixed_commission_result, office_breakdown_summary,
    office_breakdowns, post_cap_contribution,
)
from contacts.models import Contact
from core.money import apply_percentage, from_cents, round_money, to_cents
from core.models import AuditLog, BusinessConfig
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file,
    file_form_payload, make_policies,
)
from transactions.models import TransactionFile


class MoneyAndCalculationTests(TestCase):
    def test_fixed_commission_and_five_percent_gst(self):
        result = fixed_commission_result(Decimal('25000'))
        self.assertEqual(result['commission'], Decimal('25000.00'))
        self.assertEqual(result['gst'], Decimal('1250.00'))
        self.assertEqual(result['total'], Decimal('26250.00'))
        self.assertEqual(result['commission_cents'], 2_500_000)
        self.assertEqual(result['gst_cents'], 125_000)
        self.assertEqual(result['total_cents'], 2_625_000)

    def test_exact_decimal_and_cent_rounding(self):
        self.assertEqual(to_cents('0.005'), 1)
        self.assertEqual(to_cents('1.005'), 101)
        self.assertEqual(from_cents(101), Decimal('1.01'))
        self.assertEqual(round_money('2.345'), Decimal('2.35'))
        result = fixed_commission_result(Decimal('0.10'))
        self.assertEqual(result['gst'], Decimal('0.01'))
        self.assertEqual(result['total'], Decimal('0.11'))

    def test_ten_thousand_times_13_5_percent_is_1350(self):
        agent = create_agent('math@cbelite.ca', annual_cap_cents=to_cents('10000'))
        self.assertEqual(
            apply_percentage(Decimal('10000'), Decimal('13.5')), Decimal('1350.00')
        )
        result = cap_preview(agent, Decimal('10000'))
        self.assertEqual(result['charge'], Decimal('1350.00'))
        self.assertEqual(result['contribution'], Decimal('1350.00'))
        self.assertEqual(result['status'], 'before_cap')

    def test_nine_thousand_plus_270_leaves_730(self):
        agent = create_agent(
            'capmath@cbelite.ca',
            annual_cap_cents=to_cents('10000'),
            cap_accumulated_cents=to_cents('9000'),
        )
        result = cap_preview(agent, Decimal('2000'))
        self.assertEqual(result['charge'], Decimal('270.00'))
        self.assertEqual(result['contribution'], Decimal('270.00'))
        self.assertEqual(result['projected_accumulated'], Decimal('9270.00'))
        self.assertEqual(result['remaining'], Decimal('730.00'))
        self.assertEqual(result['status'], 'before_cap')

    def test_cap_preview_before_at_after_and_crossing(self):
        base = dict(annual_cap_cents=to_cents('1000'), fee_after_cap_cents=to_cents('250'))
        before = cap_preview(create_agent('before@cbelite.ca', **base), Decimal('1000'))
        self.assertEqual(before['status'], 'before_cap')
        self.assertEqual(before['charge'], Decimal('135.00'))
        self.assertEqual(before['remaining'], Decimal('865.00'))
        self.assertEqual(before['fee_after_cap'], Decimal('0.00'))

        at = cap_preview(
            create_agent('at@cbelite.ca', cap_accumulated_cents=to_cents('865'), **base),
            Decimal('1000'),
        )
        self.assertEqual(at['status'], 'at_cap')
        self.assertEqual(at['contribution'], Decimal('135.00'))
        self.assertEqual(at['remaining'], Decimal('0.00'))
        self.assertEqual(at['fee_after_cap'], Decimal('0.00'))

        crossing = cap_preview(
            create_agent('cross@cbelite.ca', cap_accumulated_cents=to_cents('950'), **base),
            Decimal('1000'),
        )
        self.assertEqual(crossing['status'], 'crossing')
        self.assertEqual(crossing['contribution'], Decimal('50.00'))
        self.assertEqual(crossing['fee_after_cap'], Decimal('250.00'))

        after = cap_preview(
            create_agent('after@cbelite.ca', cap_accumulated_cents=to_cents('1100'), **base),
            Decimal('1000'),
        )
        self.assertEqual(after['status'], 'after_cap')
        self.assertEqual(after['contribution'], Decimal('0.00'))
        self.assertEqual(after['fee_after_cap'], Decimal('250.00'))

    def test_preview_never_claims_posting_is_allowed(self):
        agent = create_agent('preview@cbelite.ca')
        result = cap_preview(agent, Decimal('1000'))
        self.assertFalse(result['posting_allowed'])
        self.assertIn('Crossing and reset rules are not configured', result['note'])


class BrokerDefaultPolicyTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('gate@cbelite.ca')
        self.client.force_login(self.admin)
        self.file = create_file(self.agent, '500 Policy Way', representation='seller')

    def test_broker_defaults_are_ready_without_a_separate_policies_page(self):
        config = BusinessConfig.get_singleton()
        self.assertTrue(config.policies_configured)
        self.assertTrue(config.finalisation_available)
        self.assertEqual(config.percentage_base_mode, 'sale_price')
        self.assertEqual(config.agent_split_meaning, 'deduction')
        self.assertEqual(config.cap_crossing_policy, 'prorated')

        contribution = post_cap_contribution(self.agent, self.file, Decimal('50'), 'gate-1')
        self.assertEqual(contribution.amount_cents, 5_000)

    def test_business_policies_page_and_nav_link_are_removed(self):
        self.assertEqual(self.client.get('/business-policies/').status_code, 404)
        self.assertNotContains(self.client.get('/overview/'), 'Business Policies')

    def test_opposite_side_percentage_calculates_from_sale_price(self):
        file = create_file(
            self.agent, '501 Sale Price Way', representation='seller', sale_price_cents=to_cents('200000')
        )
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'seller-commission_mode': '$',
            'seller-entered_value': '',
            'buyer-commission_mode': '%',
            'buyer-entered_value': '2.5',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=billing')

        side = BillingSide.objects.get(file=file, side='buyer')
        self.assertEqual(side.calculation_state, 'draft')
        self.assertEqual(side.commission_amount_cents, 500_000)
        self.assertEqual(side.gst_cents, 25_000)
        self.assertEqual(side.total_cents, 525_000)

        page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(page, '$5,000.00 CAD')
        self.assertContains(page, '$250.00 CAD')
        self.assertContains(page, '$5,250.00 CAD')

    def test_percentage_entry_without_sale_price_is_incomplete(self):
        side = BillingSide(
            file=self.file, side='buyer', commission_mode='%', entered_value=Decimal('13.5')
        )
        values = calculate_side_values(side, self.file)
        self.assertEqual(values['state'], 'incomplete')
        self.assertTrue(values['needs_sale_price'])
        self.assertIn('Enter the sale price', values['reason'])

    def test_missing_price_prompt_and_return_to_billing(self):
        self.agent.plan = 'fixed'
        self.agent.fixed_fee_cents = 149999
        self.agent.save()
        file = create_file(self.agent, '41 Missing Price Road', sale_price_cents=None)
        side = BillingSide.objects.create(file=file, side='buyer', commission_mode='%',
                                          entered_value=Decimal('2.000'))
        url = f'/files/{file.pk}/?tab=billing'
        page = self.client.get(url)
        self.assertContains(page, 'Enter the sale price first')
        self.assertNotContains(page, '-$1,499.99')
        self.assertNotContains(page, 'Office Split (inc GST)')
        edit = self.client.get(f'/files/{file.pk}/?tab=details&file_edit=1&from=billing')
        self.assertContains(edit, 'data-dialog-autofocus="true"')
        self.assertContains(edit, f'name="next" value="{url}"')
        payload = file_form_payload(self.agent, address=file.address, sale_price='400000', next=url)
        saved = self.client.post(f'/files/{file.pk}/edit/?from=detail', payload)
        self.assertRedirects(saved, url)
        side.refresh_from_db()
        self.assertEqual(side.total_cents, 840000)
        page = self.client.get(url)
        self.assertNotContains(page, 'Enter the sale price first')
        self.assertContains(page, '$6,900.01 CAD')
        self.assertFalse(FileCapPosting.objects.filter(file=file).exists())

    def test_missing_price_prompt_excludes_fixed_amount_and_manual_base(self):
        side = BillingSide.objects.create(file=self.file, side='seller', commission_mode='$',
                                          entered_value=Decimal('2000'))
        url = f'/files/{self.file.pk}/?tab=billing'
        self.assertNotContains(self.client.get(url), 'Enter the sale price first')
        side.commission_mode = '%'
        side.save()
        config = BusinessConfig.get_singleton()
        config.percentage_base_mode = 'manual'
        config.save()
        self.assertNotContains(self.client.get(url), 'Enter the sale price first')

    def test_opposite_side_only_billing_draft_does_not_touch_cap(self):
        # This file is Seller-represented; filling only the opposite (buyer)
        # side records that side's display values but not a cap charge.
        before = self.agent.cap_accumulated_cents
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'seller-commission_mode': '$',
            'seller-entered_value': '',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
            'buyer-commission_mode': '$',
            'buyer-entered_value': '25000',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')
        side = BillingSide.objects.get(file=self.file, side='buyer')
        self.assertEqual(side.commission_amount_cents, 2_500_000)
        self.assertEqual(side.calculation_state, 'draft')
        self.agent.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, before)
        self.assertFalse(self.file.cap_posting_done)
        self.assertFalse(CapContribution.objects.exists())

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, '$25,000.00 CAD')
        self.assertContains(page, '$26,250.00 CAD')
        self.assertContains(page, 'Enter Seller commission.')


class PostingLedgerTests(TestCase):
    def test_repeated_posting_is_idempotent_and_cannot_overshoot_cap(self):
        make_policies()
        agent = create_agent(
            'ledger@cbelite.ca',
            annual_cap_cents=to_cents('100'),
            cap_accumulated_cents=0,
        )
        file = create_file(agent, '600 Ledger Lane')
        first = post_cap_contribution(agent, file, Decimal('50'), 'ledger-key')
        second = post_cap_contribution(agent, file, Decimal('50'), 'ledger-key')
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(CapContribution.objects.count(), 1)
        agent.refresh_from_db()
        self.assertEqual(agent.cap_accumulated_cents, 5_000)

        with self.assertRaises(ValueError):
            post_cap_contribution(agent, file, Decimal('60'), 'overshoot-key')
        agent.refresh_from_db()
        self.assertEqual(agent.cap_accumulated_cents, 5_000)
        self.assertEqual(CapContribution.objects.count(), 1)

    def test_plan_change_preserves_historical_calculations(self):
        make_policies()
        agent = create_agent('historycalc@cbelite.ca', annual_cap_cents=to_cents('10000'))
        file = create_file(agent, '700 History Road', sale_price_cents=to_cents('10000'))
        side = BillingSide.objects.create(
            file=file, side='buyer', commission_mode='%', entered_value=Decimal('13.5')
        )
        values = calculate_side_values(side, file)
        side.commission_amount_cents = values['commission_cents']
        side.gst_cents = values['gst_cents']
        side.total_cents = values['total_cents']
        side.calculation_state = values['state']
        side.save()
        self.assertEqual(side.commission_amount_cents, 135_000)

        old_history = [(h.plan, h.split_percentage) for h in agent.plan_history.all()]
        admin = create_admin()
        self.client.force_login(admin)
        response = self.client.post(f'/agents/{agent.pk}/edit/', {
            'mls_id': agent.mls_id,
            'first_name': agent.first_name,
            'last_name': agent.last_name,
            'status': 'active',
            'plan': 'fixed',
            'fixed_fee': '1500.00',
            'split_percentage': '13.500',
            'annual_cap': '10000.00',
            'fee_after_cap': '250.00',
        })
        self.assertEqual(response.status_code, 302)
        agent.refresh_from_db()
        side.refresh_from_db()
        self.assertEqual(agent.plan, 'fixed')
        self.assertEqual(side.commission_amount_cents, 135_000)
        self.assertEqual(side.entered_value, Decimal('13.5'))
        new_history = [(h.plan, h.split_percentage) for h in agent.plan_history.all()]
        self.assertEqual(new_history[0][0], 'fixed')
        self.assertIn(('split', Decimal('13.500')), new_history)
        self.assertTrue(set(old_history).issubset(set(new_history)))


class BillingSideAssignmentTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('side.assign@cbelite.ca', 'Side', 'Agent')
        self.client.force_login(self.admin)

    def _create_file(self, address, representation):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address=address, representation=representation,
        ))
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(address=address)

    def _add_opposite_contact(self, file, company):
        response = self.client.post(
            f'/files/{file.pk}/contacts/add/',
            contact_form_payload(company=company, role='opposite_brokerage'),
        )
        self.assertEqual(response.status_code, 302)

    def test_representation_assigns_agent_to_the_matching_billing_side(self):
        for representation, represented_side, other_side in (
            ('buyer', 'buyer', 'seller'),
            ('seller', 'seller', 'buyer'),
            ('dual', 'buyer', None),
        ):
            with self.subTest(representation=representation):
                file = self._create_file(f'10 Side {representation} Road', representation)
                own = BillingSide.objects.get(file=file, side=represented_side)
                self.assertEqual(own.agent, self.agent)
                if other_side:
                    opposite = BillingSide.objects.get(file=file, side=other_side)
                    self.assertIsNone(opposite.agent)
                    self.assertTrue(billing_sides_summary(file)[other_side]['is_unknown'])
                if representation == 'dual':
                    self.assertEqual(
                        BillingSide.objects.get(file=file, side='seller').agent, self.agent
                    )

    def test_file_detail_billing_tab_shows_agent_and_unknown(self):
        file = self._create_file('11 Assignment Lane', 'seller')
        page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(page, 'Represented Agent')
        self.assertContains(page, self.agent.full_name)
        self.assertContains(page, 'Opposite Brokerage')
        self.assertContains(page, 'Unknown')

    def test_latest_opposite_brokerage_contact_fills_the_other_side(self):
        file = self._create_file('12 Opposite Street', 'seller')
        self._add_opposite_contact(file, 'First Realty')
        self._add_opposite_contact(file, 'Latest Realty')

        buyer = BillingSide.objects.get(file=file, side='buyer')
        self.assertEqual(buyer.brokerage_contact.company, 'Latest Realty')
        self.assertFalse(buyer.brokerage_contact_manual)
        page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(page, 'Latest Realty')
        self.assertNotContains(page, 'First Realty')

    def test_manual_opposite_selection_is_not_overwritten_by_new_contacts(self):
        file = self._create_file('13 Manual Lane', 'seller')
        self._add_opposite_contact(file, 'First Realty')
        self._add_opposite_contact(file, 'Chosen Realty')
        chosen = Contact.objects.get(company='First Realty')
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'buyer-brokerage_contact': chosen.pk,
            'buyer-commission_mode': '$',
            'buyer-entered_value': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=billing')
        self._add_opposite_contact(file, 'Newest Realty')

        buyer = BillingSide.objects.get(file=file, side='buyer')
        self.assertTrue(buyer.brokerage_contact_manual)
        self.assertEqual(buyer.brokerage_contact.company, 'First Realty')

    def test_billing_form_only_offers_opposite_brokerage_contacts(self):
        file = self._create_file('14 Form Road', 'seller')
        self.client.post(
            f'/files/{file.pk}/contacts/add/',
            contact_form_payload(first_name='Regular', last_name='Person', role='buyer'),
        )
        self._add_opposite_contact(file, 'Opposite Realty')
        page = self.client.get(f'/files/{file.pk}/billing/edit/')
        self.assertContains(page, '>Unknown</option>')
        self.assertContains(page, 'Opposite Realty')
        self.assertNotContains(page, 'Regular Person')
        self.assertNotContains(page, 'Agent Brokerage')

    def test_representation_change_updates_assignment_without_erasing_money(self):
        file = self._create_file('15 Change Lane', 'seller')
        side = BillingSide.objects.get(file=file, side='seller')
        side.entered_value = Decimal('1000')
        side.commission_amount_cents = 100_000
        side.save()

        response = self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent, address='15 Change Lane', representation='buyer',
        ))
        self.assertRedirects(response, f'/files/{file.pk}/')
        self.assertEqual(
            BillingSide.objects.get(file=file, side='buyer').agent, self.agent
        )
        self.assertIsNone(BillingSide.objects.get(file=file, side='seller').agent)
        side.refresh_from_db()
        self.assertEqual(side.commission_amount_cents, 100_000)


class BillingPresentationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('billing.present@cbelite.ca', 'Billing', 'Agent')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.agent, '80 Presentation Lane', representation='seller',
            sale_price_cents=to_cents('100000'), trust_balance_cents=to_cents('2000'),
        )

    def _save_drafts(self, buyer, seller, file=None):
        file = file or self.file
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': buyer,
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': seller,
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=billing')
        return self.client.get(f'/files/{file.pk}/?tab=billing')

    def test_brokerage_and_agent_rows_show_both_sides(self):
        self.client.post(
            f'/files/{self.file.pk}/contacts/add/',
            contact_form_payload(
                first_name='Olivia', last_name='Opposite', company='Opposite Realty',
                role='opposite_brokerage',
            ),
        )
        for url in (
            f'/files/{self.file.pk}/?tab=billing',
            f'/files/{self.file.pk}/billing/edit/',
        ):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, 'Brokerage')
                self.assertContains(page, 'CB Elite')
                self.assertContains(page, self.agent.full_name)
                self.assertContains(page, 'Opposite Realty')
                self.assertContains(page, 'Olivia Opposite')
                self.assertContains(page, 'Sale Price: <span class="num font-semibold text-ink">$100,000.00 CAD</span>')
                self.assertContains(page, 'Combined totals')
                self.assertNotContains(page, 'Combined draft totals')

    def test_combined_totals_subtract_deposit_and_allow_negative_net(self):
        page = self._save_drafts('1000', '500')
        totals = page.context['billing_totals']
        self.assertEqual(totals['commission_cents'], 150_000)
        self.assertEqual(totals['total_cents'], 157_500)
        self.assertEqual(totals['deposit_cents'], 200_000)
        self.assertEqual(totals['net_cents'], -42_500)
        self.assertTrue(totals['complete'])
        self.assertContains(page, 'Total Commission (before GST)')
        self.assertContains(page, '$1,500.00 CAD')
        self.assertContains(page, '$1,575.00 CAD')
        self.assertContains(page, '$2,000.00 CAD')
        self.assertContains(page, '-$425.00 CAD')
        self.assertNotContains(page, '$-425.00 CAD')

    def test_combined_totals_flag_incomplete_sides(self):
        page = self._save_drafts('1000', '')
        totals = page.context['billing_totals']
        self.assertEqual(totals['commission_cents'], 100_000)
        self.assertEqual(totals['total_cents'], 105_000)
        self.assertFalse(totals['complete'])
        self.assertEqual(totals['incomplete_sides'], ['seller'])
        self.assertContains(page, 'Incomplete or empty: seller')

    def test_net_balance_can_be_positive(self):
        self.file.trust_balance_cents = to_cents('100')
        self.file.save(update_fields=['trust_balance_cents'])
        page = self._save_drafts('1000', '500')
        self.assertEqual(page.context['billing_totals']['net_cents'], 147_500)
        self.assertContains(page, '$1,475.00 CAD')

    def test_buyer_file_ignores_trust_deposit_and_hides_balance_rows(self):
        buyer_file = create_file(
            self.agent, '81 Buyer Lane', representation='buyer',
            sale_price_cents=to_cents('100000'), trust_balance_cents=to_cents('2000'),
        )
        page = self._save_drafts('1000', '500', file=buyer_file)
        totals = page.context['billing_totals']
        self.assertFalse(totals['deposit_applies'])
        self.assertEqual(totals['deposit_cents'], 0)
        self.assertEqual(totals['net_cents'], totals['total_cents'])
        self.assertNotContains(page, 'Minus Deposit')
        self.assertNotContains(page, 'Net Balance')

    def test_monthly_brokerage_fee_does_not_affect_draft_billing(self):
        page = self._save_drafts('1000', '500')
        totals_before = page.context['billing_totals']
        breakdown_before = page.context['office_breakdown']

        self.agent.monthly_fee_cents = to_cents('500')
        self.agent.save(update_fields=['monthly_fee_cents'])

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertEqual(page.context['billing_totals'], totals_before)
        self.assertEqual(
            page.context['office_breakdown']['office_split_cents'],
            breakdown_before['office_split_cents'],
        )
        self.assertEqual(
            page.context['office_breakdown']['final_pay_cents'],
            breakdown_before['final_pay_cents'],
        )

    def test_dollar_entered_value_is_normalized_and_shown_as_currency(self):
        page = self._save_drafts('1000', '4999.999')
        side = BillingSide.objects.get(file=self.file, side='seller')
        self.assertEqual(side.entered_value, Decimal('5000.00'))
        self.assertEqual(side.commission_amount_cents, 500_000)
        self.assertContains(page, '$5,000.00 CAD')
        self.assertNotContains(page, '4999.999')

    def test_entered_value_renders_as_plain_text_input(self):
        page = self.client.get(f'/files/{self.file.pk}/billing/edit/')
        html = page.content.decode()
        marker = 'name="seller-entered_value"'
        start = html.index(marker)
        tag = html[html.rfind('<input', 0, start):html.index('>', start)]
        self.assertIn('type="text"', tag)
        self.assertIn('inputmode="decimal"', tag)
        self.assertNotIn('type="number"', tag)

    def test_plain_text_entry_still_rejects_non_numeric_values(self):
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '1000',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': 'abc',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a number')

    def test_percentage_entered_value_keeps_three_decimals(self):
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '1000',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '%',
            'seller-entered_value': '13.555',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')
        side = BillingSide.objects.get(file=self.file, side='seller')
        self.assertEqual(side.entered_value, Decimal('13.555'))
        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, '13.555%')


class OfficeBreakdownTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('breakdown@cbelite.ca', 'Break', 'Agent')
        self.client.force_login(self.admin)

    def _draft_payload(self, buyer='', seller=''):
        return {
            'buyer-commission_mode': '$',
            'buyer-entered_value': buyer,
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': seller,
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        }

    def _save_drafts(self, file, buyer='', seller=''):
        response = self.client.post(
            f'/files/{file.pk}/billing/edit/', self._draft_payload(buyer, seller)
        )
        self.assertRedirects(response, f'/files/{file.pk}/?tab=billing')
        return self.client.get(f'/files/{file.pk}/?tab=billing')

    def test_breakdown_uses_only_represented_side_and_splits_including_gst(self):
        file = create_file(self.agent, '10 Breakdown Lane', representation='buyer')
        page = self._save_drafts(file, buyer='1000', seller='5000')
        breakdown = page.context['office_breakdown']
        self.assertEqual(breakdown['commission_cents'], 105_000)
        self.assertEqual(breakdown['office_split_cents'], 14_175)
        self.assertEqual(breakdown['final_pay_cents'], 90_825)
        self.assertEqual(breakdown['sides_used'], ['buyer'])
        self.assertEqual(breakdown['sides_label'], 'Buyer side')
        self.assertTrue(breakdown['complete'])
        self.assertContains(page, 'Office Breakdown')
        self.assertContains(page, 'Total Commission (inc GST)')
        self.assertContains(page, '$1,050.00 CAD')
        self.assertContains(page, '$141.75 CAD')
        self.assertContains(page, '$908.25 CAD')
        self.assertNotContains(page, 'Pending policy')

    def test_dual_file_merges_both_represented_sides(self):
        file = create_file(self.agent, '11 Dual Lane', representation='dual')
        page = self._save_drafts(file, buyer='1000', seller='500')
        breakdown = page.context['office_breakdown']
        self.assertEqual(breakdown['commission_cents'], 157_500)
        self.assertEqual(breakdown['office_split_cents'], 21_263)
        self.assertEqual(breakdown['final_pay_cents'], 136_237)
        self.assertEqual(breakdown['sides_used'], ['buyer', 'seller'])
        self.assertEqual(breakdown['sides_label'], 'both Buyer and Seller sides')
        self.assertContains(page, 'both Buyer and Seller sides')

    def test_cap_crossing_prorates_percentage_and_adds_after_cap_fee(self):
        self.agent.cap_accumulated_cents = to_cents('9950')
        self.agent.save(update_fields=['cap_accumulated_cents'])
        file = create_file(self.agent, '12 Crossing Lane', representation='buyer')

        preview = self.client.post(
            f'/files/{file.pk}/billing/preview/', self._draft_payload(buyer='1000')
        )
        breakdown = preview.context['office_breakdown']
        self.assertEqual(breakdown['cap_status'], 'crossing')
        self.assertEqual(breakdown['cap_after_cents'], 1_000_000)
        self.assertEqual(breakdown['office_split_cents'], 30_000)
        self.assertContains(preview, '$300.00 CAD')

        page = self._save_drafts(file, buyer='1000')
        self.assertContains(page, 'Cap posted')
        self.agent.refresh_from_db()
        file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, to_cents('10000'))
        self.assertTrue(file.cap_posting_done)
        self.assertEqual(CapContribution.objects.get().amount_cents, 5_000)

    def test_after_cap_charges_flat_fee_per_file(self):
        self.agent.cap_accumulated_cents = to_cents('10000')
        self.agent.save(update_fields=['cap_accumulated_cents'])
        file = create_file(self.agent, '13 After Cap Lane', representation='buyer')
        breakdown = self._save_drafts(file, buyer='1000').context['office_breakdown']
        self.assertEqual(breakdown['cap_status'], 'after_cap')
        self.assertEqual(breakdown['office_split_cents'], 25_000)
        self.assertEqual(breakdown['cap_after_cents'], 1_000_000)

    def test_fixed_plan_charges_fixed_fee_once_per_file(self):
        agent = create_agent('fixed.breakdown@cbelite.ca', 'Fixed', 'Agent', plan='fixed')
        file = create_file(agent, '14 Fixed Lane', representation='dual')
        self._save_drafts(file, buyer='1000', seller='500')
        breakdown = office_breakdown_summary(file)
        self.assertEqual(breakdown['plan_label'], 'Fixed plan')
        self.assertEqual(breakdown['commission_cents'], 157_500)
        self.assertEqual(breakdown['office_split_cents'], 150_000)
        self.assertEqual(breakdown['final_pay_cents'], 7_500)

    def test_draft_save_updates_agent_figures_without_double_counting(self):
        first = create_file(self.agent, '15 Saved Lane', representation='buyer')
        second = create_file(self.agent, '16 Saved Lane', representation='seller')
        self._save_drafts(first, buyer='1000')
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Commission earnings — draft')
        self.assertContains(page, '$1,050.00 CAD')
        self.assertContains(page, '$141.75 CAD')
        self.assertContains(page, '$908.25 CAD')
        self.assertContains(page, 'Based on 1 file(s)')

        self._save_drafts(second, seller='500')
        self._save_drafts(first, buyer='2000')
        self.assertEqual(AgentCommissionRecord.objects.filter(agent=self.agent).count(), 2)
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Based on 2 file(s)')
        self.assertContains(page, '$2,625.00 CAD')
        self.assertContains(page, '$354.38 CAD')
        self.assertContains(page, '$2,270.62 CAD')
        self.assertContains(page, 'View saved file breakdown')
        self.assertContains(page, first.file_number)
        self.assertContains(page, second.file_number)
        self.assertEqual(
            {record['sides_label'] for record in page.context['earnings']['records']},
            {'Buyer', 'Seller'},
        )

    def test_incomplete_breakdown_removes_stale_agent_figures(self):
        file = create_file(self.agent, '17 Stale Lane', representation='buyer')
        self._save_drafts(file, buyer='1000')
        self.assertEqual(AgentCommissionRecord.objects.count(), 1)
        self._save_drafts(file, buyer='')
        self.assertFalse(AgentCommissionRecord.objects.exists())
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Based on 0 file(s)')

    def test_agent_profile_never_shows_saved_earnings(self):
        file = create_file(self.agent, '18 Private Lane', representation='buyer')
        self._save_drafts(file, buyer='1000')
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-profile/')
        self.assertNotContains(page, 'Commission earnings')
        self.assertNotContains(page, 'Office earned from agent')
        self.assertEqual(self.client.get(f'/agents/{self.agent.pk}/edit/').status_code, 302)


class BillingPreviewTests(TestCase):
    """HTMX preview recalculates from posted values without saving anything."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('preview.endpoint@cbelite.ca', 'Preview', 'Agent')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.agent, '90 Preview Lane', representation='buyer',
            sale_price_cents=to_cents('100000'), trust_balance_cents=to_cents('2000'),
        )
        self.buyer_side = BillingSide.objects.create(
            file=self.file, side='buyer', entered_value=Decimal('999'),
            commission_amount_cents=999_999, calculation_state='draft',
        )
        self.seller_side = BillingSide.objects.create(
            file=self.file, side='seller', entered_value=Decimal('888'),
            commission_amount_cents=888_888, calculation_state='draft',
        )
        self.payload = {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '1000',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': '500',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        }

    def _assert_no_writes(self):
        self.buyer_side.refresh_from_db()
        self.seller_side.refresh_from_db()
        self.assertEqual(self.buyer_side.entered_value, Decimal('999'))
        self.assertEqual(self.buyer_side.commission_amount_cents, 999_999)
        self.assertEqual(self.seller_side.entered_value, Decimal('888'))
        self.assertEqual(self.seller_side.commission_amount_cents, 888_888)
        self.assertFalse(AgentCommissionRecord.objects.exists())
        self.assertFalse(CapContribution.objects.exists())
        self.assertEqual(AuditLog.objects.count(), 0)
        self.assertEqual(BusinessConfig.objects.count(), 1)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 0)

    def test_preview_uses_posted_values_and_renders_draft_totals(self):
        response = self.client.post(
            f'/files/{self.file.pk}/billing/preview/', self.payload
        )
        self.assertEqual(response.status_code, 200)
        totals = response.context['billing_totals']
        breakdown = response.context['office_breakdown']
        self.assertEqual(totals['commission_cents'], 150_000)
        self.assertEqual(totals['gst_cents'], 7_500)
        self.assertEqual(totals['total_cents'], 157_500)
        self.assertFalse(totals['deposit_applies'])
        self.assertEqual(totals['deposit_cents'], 0)
        self.assertEqual(totals['net_cents'], 157_500)
        self.assertTrue(totals['complete'])
        self.assertEqual(breakdown['commission_cents'], 105_000)
        self.assertEqual(breakdown['office_split_cents'], 14_175)
        self.assertEqual(breakdown['sides_label'], 'Buyer side')
        self.assertContains(response, '$1,575.00 CAD')
        self.assertContains(response, '$141.75 CAD')
        self.assertNotContains(response, 'Minus Deposit')
        self.assertNotContains(response, 'Net Balance')
        self._assert_no_writes()

    def test_preview_normalizes_dollar_entered_value_to_cents(self):
        payload = dict(self.payload, **{'seller-entered_value': '4999.999'})
        response = self.client.post(
            f'/files/{self.file.pk}/billing/preview/', payload
        )
        self.assertEqual(response.status_code, 200)
        side = response.context['preview_sides']['seller']['side']
        self.assertEqual(side.entered_value, Decimal('5000.00'))
        self._assert_no_writes()

    def test_preview_updates_side_outputs_out_of_band(self):
        response = self.client.post(
            f'/files/{self.file.pk}/billing/preview/', self.payload
        )
        body = response.content.decode()
        self.assertEqual(body.count('hx-swap-oob="true"'), 2)
        self.assertContains(response, 'id="side-output-buyer"')
        self.assertContains(response, 'id="side-output-seller"')

    def test_invalid_entered_value_is_flagged_without_breaking_other_side(self):
        payload = dict(self.payload, **{'buyer-entered_value': 'abc'})
        response = self.client.post(f'/files/{self.file.pk}/billing/preview/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['billing_totals']['incomplete_sides'], ['buyer'])
        self.assertEqual(response.context['billing_totals']['commission_cents'], 50_000)
        self.assertEqual(response.context['office_breakdown']['incomplete_sides'], ['buyer'])
        self.assertContains(response, 'Enter a valid number for this side.')
        self._assert_no_writes()

    def test_agent_cannot_use_preview_endpoint(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(
            f'/files/{self.file.pk}/billing/preview/', self.payload
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/admin-login/')
        self._assert_no_writes()

    def test_preview_is_post_only(self):
        response = self.client.get(f'/files/{self.file.pk}/billing/preview/')
        self.assertEqual(response.status_code, 405)
        self._assert_no_writes()


class FinalizationAndCapPostingTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('finalize.cap@cbelite.ca')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.agent, '20 Finalize Road', status='pending', representation='seller',
            sale_price_cents=to_cents('100000'),
        )

    def _finalize(self):
        return self.client.post(f'/files/{self.file.pk}/finalize/')

    def _save_drafts(self, buyer, seller, file=None):
        file = file or self.file
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': buyer,
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': seller,
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=billing')
        return response

    def _save_complete_drafts(self, file=None):
        return self._save_drafts('500', '1000', file)

    def test_billing_stays_locked_until_admin_finalizes(self):
        page = self.client.get(f'/files/{self.file.pk}/')
        self.assertNotContains(page, '>Billing</a>')
        self.assertContains(page, 'Billing locked')
        self.assertContains(page, 'Pending')
        self.assertRedirects(
            self.client.get(f'/files/{self.file.pk}/billing/edit/'),
            f'/files/{self.file.pk}/?tab=details',
        )
        self.assertRedirects(
            self.client.post(f'/files/{self.file.pk}/billing/preview/', {}),
            f'/files/{self.file.pk}/?tab=details',
        )

        self.assertRedirects(self._finalize(), f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')

        page = self.client.get(f'/files/{self.file.pk}/')
        self.assertContains(page, '>Billing</a>')
        self.assertContains(page, 'Finalized')
        self.assertNotContains(page, 'Billing locked')
        self.assertTrue(AuditLog.objects.filter(action='File finalized for billing').exists())

    def test_finalization_is_post_only_admin_only(self):
        self.assertEqual(self.client.get(f'/files/{self.file.pk}/finalize/').status_code, 405)

        self.client.force_login(self.agent.user)
        response = self._finalize()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/admin-login/')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'pending')

        self.client.force_login(self.admin)
        self.assertRedirects(self._finalize(), f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')

    def test_cap_posting_waits_only_for_the_represented_side(self):
        self._finalize()

        # Seller is represented here. Filling only the opposite buyer side must
        # not post anything to the agent's cap.
        self._save_drafts('500', '')

        self.agent.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 0)
        self.assertFalse(self.file.cap_posting_done)
        self.assertFalse(CapContribution.objects.exists())

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, 'Enter Seller commission.')

        # The represented seller side alone is enough; the empty opposite side
        # is still shown in combined totals but does not block the cap.
        self._save_drafts('', '1000')
        self.agent.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 14_175)
        self.assertTrue(self.file.cap_posting_done)
        self.assertEqual(CapContribution.objects.get().amount_cents, 14_175)

    def test_dual_file_waits_for_both_represented_sides(self):
        dual = create_file(
            self.agent, '21 Dual Cap Road', status='pending', representation='dual',
        )
        self.client.post(f'/files/{dual.pk}/finalize/')

        self._save_drafts('500', '', dual)
        dual.refresh_from_db()
        self.assertFalse(dual.cap_posting_done)
        self.assertFalse(CapContribution.objects.exists())

        self._save_drafts('500', '1000', dual)
        dual.refresh_from_db()
        self.agent.refresh_from_db()
        self.assertTrue(dual.cap_posting_done)
        self.assertEqual(CapContribution.objects.get().amount_cents, 21_263)

    def test_complete_split_draft_posts_the_capped_charge_once(self):
        self._finalize()
        self._save_complete_drafts()

        contribution = CapContribution.objects.get()
        self.assertEqual(contribution.agent, self.agent)
        self.assertEqual(contribution.transaction, self.file)
        self.assertEqual(contribution.amount_cents, 14_175)
        self.assertEqual(
            contribution.idempotency_key,
            f'file-cap-{self.file.pk}-{self.agent.pk}',
        )

        self.agent.refresh_from_db()
        self.file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 14_175)
        self.assertTrue(self.file.cap_posting_done)

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, 'Cap posted')

        self._save_complete_drafts()
        self.assertEqual(CapContribution.objects.count(), 1)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 14_175)

    def test_fixed_plan_saving_draft_does_not_affect_the_cap(self):
        agent = create_agent('fixed.cap.post@cbelite.ca', plan='fixed')
        file = create_file(agent, '21 Fixed Road', representation='seller')
        self._save_complete_drafts(file)

        file.refresh_from_db()
        agent.refresh_from_db()
        self.assertTrue(file.cap_posting_done)
        self.assertEqual(agent.cap_accumulated_cents, 0)
        self.assertFalse(CapContribution.objects.exists())

    def test_separate_cap_posting_endpoint_is_removed(self):
        self._finalize()
        self._save_complete_drafts()
        response = self.client.post(f'/files/{self.file.pk}/billing/post/')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(CapContribution.objects.count(), 1)


class FinalizationCommissionTests(TestCase):
    """Finalizing a file records the agent's commission and cap impact."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('finalize.commission@cbelite.ca', 'Final', 'Commission')
        self.client.force_login(self.admin)

    def _complete_sides(self, file, seller='5000', buyer='1000'):
        BillingSide.objects.create(
            file=file, side='seller', agent=file.agent, commission_mode='$',
            entered_value=Decimal(seller), commission_amount_cents=to_cents(seller),
            gst_cents=to_cents(Decimal(seller) * Decimal('0.05')),
            total_cents=to_cents(Decimal(seller) * Decimal('1.05')),
            calculation_state='draft',
        )
        BillingSide.objects.create(
            file=file, side='buyer', commission_mode='$',
            entered_value=Decimal(buyer), commission_amount_cents=to_cents(buyer),
            gst_cents=to_cents(Decimal(buyer) * Decimal('0.05')),
            total_cents=to_cents(Decimal(buyer) * Decimal('1.05')),
            calculation_state='draft',
        )

    def _pending_file(self, address, representation='seller', **extra):
        return create_file(
            self.agent, address, status='pending', representation=representation, **extra
        )

    def test_finalize_records_commission_and_posts_cap_when_billing_complete(self):
        file = self._pending_file('30 Commission Road')
        self._complete_sides(file)

        response = self.client.post(f'/files/{file.pk}/finalize/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')

        file.refresh_from_db()
        self.agent.refresh_from_db()
        record = AgentCommissionRecord.objects.get(transaction=file)
        self.assertEqual(record.commission_cents, 525_000)
        self.assertEqual(record.office_split_cents, 70_875)
        self.assertEqual(record.final_pay_cents, 454_125)
        self.assertEqual(self.agent.cap_accumulated_cents, 70_875)
        self.assertTrue(file.cap_posting_done)
        self.assertEqual(CapContribution.objects.get().amount_cents, 70_875)

        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Commission earnings — draft')
        self.assertContains(page, '$5,250.00 CAD')
        self.assertContains(page, '$708.75 CAD')
        self.assertContains(page, '$4,541.25 CAD')
        self.assertContains(page, file.file_number)

    def test_finalize_posts_cap_without_opposite_side_values(self):
        file = self._pending_file('35 Represented Only Road')
        BillingSide.objects.create(
            file=file, side='seller', agent=file.agent, commission_mode='$',
            entered_value=Decimal('1000'), commission_amount_cents=to_cents('1000'),
            gst_cents=to_cents('50'), total_cents=to_cents('1050'),
            calculation_state='draft',
        )

        self.client.post(f'/files/{file.pk}/finalize/')

        file.refresh_from_db()
        self.assertTrue(file.cap_posting_done)
        self.assertEqual(CapContribution.objects.get().amount_cents, 14_175)

    def test_finalize_without_billing_lists_the_file_as_awaiting_figures(self):
        file = self._pending_file('31 Awaiting Road')

        self.client.post(f'/files/{file.pk}/finalize/')

        self.assertFalse(AgentCommissionRecord.objects.exists())
        self.assertFalse(CapContribution.objects.exists())
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, '1 finalized file awaiting billing figures')
        self.assertContains(page, file.file_number)
        self.assertContains(page, 'Enter the represented buyer/seller commission')

    def test_finalizing_twice_does_not_double_count(self):
        file = self._pending_file('32 Repeat Road')
        self._complete_sides(file)

        self.client.post(f'/files/{file.pk}/finalize/')
        self.client.post(f'/files/{file.pk}/finalize/')

        self.assertEqual(AgentCommissionRecord.objects.count(), 1)
        self.assertEqual(CapContribution.objects.count(), 1)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 70_875)

    def test_fixed_plan_finalize_records_earnings_without_touching_cap(self):
        agent = create_agent('finalize.fixed@cbelite.ca', 'Fixed', 'Final', plan='fixed')
        file = create_file(
            agent, '33 Fixed Road', status='pending', representation='seller'
        )
        self._complete_sides(file)

        self.client.post(f'/files/{file.pk}/finalize/')

        record = AgentCommissionRecord.objects.get(transaction=file)
        self.assertEqual(record.office_split_cents, 150_000)
        self.assertEqual(record.final_pay_cents, 375_000)
        agent.refresh_from_db()
        self.assertEqual(agent.cap_accumulated_cents, 0)
        self.assertFalse(CapContribution.objects.exists())

    def test_agent_page_backfills_finalized_files_with_complete_billing(self):
        file = create_file(
            self.agent, '34 Backfill Road', status='active', representation='seller'
        )
        self._complete_sides(file)

        self.assertFalse(AgentCommissionRecord.objects.exists())
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')

        self.assertTrue(AgentCommissionRecord.objects.filter(transaction=file).exists())
        self.assertContains(page, 'Finalized files not yet posted')
        self.assertContains(page, '$708.75 CAD')


class YearlyCapResetTests(TestCase):
    def test_calendar_year_rollover_resets_accumulated_charges(self):
        from agents.services import ensure_cap_period

        agent = create_agent('cap.reset@cbelite.ca')
        agent.cap_accumulated_cents = to_cents('5000')
        agent.cap_period_start = date(2025, 1, 1)
        agent.save(update_fields=['cap_accumulated_cents', 'cap_period_start'])

        self.assertTrue(ensure_cap_period(agent, today=date(2026, 12, 1)))
        agent.refresh_from_db()
        self.assertEqual(agent.cap_accumulated_cents, 0)
        self.assertEqual(agent.cap_period_start, date(2026, 1, 1))

    def test_joining_anniversary_rollover_uses_join_month_and_day(self):
        from agents.services import cap_snapshot, ensure_cap_period

        config = BusinessConfig.get_singleton()
        config.cap_reset_policy = 'joining_anniversary'
        config.save(update_fields=['cap_reset_policy'])
        agent = create_agent('cap.anniversary@cbelite.ca')
        agent.date_joined_cb = date(2020, 6, 3)
        agent.cap_accumulated_cents = to_cents('5000')
        agent.cap_period_start = date(2025, 6, 3)
        agent.save(update_fields=['date_joined_cb', 'cap_accumulated_cents', 'cap_period_start'])

        self.assertFalse(ensure_cap_period(agent, today=date(2026, 3, 1)))
        self.assertTrue(ensure_cap_period(agent, today=date(2026, 7, 1)))
        agent.refresh_from_db()
        self.assertEqual(agent.cap_accumulated_cents, 0)
        self.assertEqual(agent.cap_period_start, date(2026, 6, 3))
        snapshot = cap_snapshot(agent, today=date(2026, 7, 1))
        self.assertEqual(snapshot['period_end'], date(2027, 6, 2))
        self.assertEqual(snapshot['reset_policy_label'], 'Joining anniversary')


class DualAgentBillingTests(TestCase):
    """A Dual file with two agents keeps independent sides, splits and caps."""

    def setUp(self):
        self.admin = create_admin()
        self.buyer_agent = create_agent('dual.buyer@cbelite.ca', 'Bea', 'Buyer')
        self.seller_agent = create_agent('dual.seller@cbelite.ca', 'Sam', 'Seller')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.buyer_agent, '50 Dual Split Road', status='pending',
            representation='dual', dual_agent_mode='different',
            buyer_agent=self.buyer_agent, seller_agent=self.seller_agent,
        )

    def _save_drafts(self, buyer='', seller=''):
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': buyer,
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': seller,
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')

    def test_each_side_uses_its_own_agent_and_breakdown(self):
        self.client.post(f'/files/{self.file.pk}/finalize/')
        ensure_billing_sides(self.file)
        self.file.refresh_from_db()
        buyer_side = BillingSide.objects.get(file=self.file, side='buyer')
        seller_side = BillingSide.objects.get(file=self.file, side='seller')
        self.assertEqual(buyer_side.agent, self.buyer_agent)
        self.assertEqual(seller_side.agent, self.seller_agent)

        self._save_drafts('1000', '500')
        breakdowns = office_breakdowns(self.file)
        self.assertEqual(len(breakdowns), 2)
        buyer = next(item for item in breakdowns if item['agent'] == self.buyer_agent)
        seller = next(item for item in breakdowns if item['agent'] == self.seller_agent)
        self.assertEqual(buyer['commission_cents'], 105_000)
        self.assertEqual(buyer['office_split_cents'], 14_175)
        self.assertEqual(buyer['final_pay_cents'], 90_825)
        self.assertEqual(seller['commission_cents'], 52_500)
        self.assertEqual(seller['office_split_cents'], 7_088)
        self.assertEqual(seller['final_pay_cents'], 45_412)
        self.assertEqual(buyer['sides_used'], ['buyer'])
        self.assertEqual(seller['sides_used'], ['seller'])

        self.assertEqual(AgentCommissionRecord.objects.count(), 2)
        self.assertTrue(AgentCommissionRecord.objects.filter(
            agent=self.buyer_agent, transaction=self.file, represented_sides='buyer',
        ).exists())
        self.assertTrue(AgentCommissionRecord.objects.filter(
            agent=self.seller_agent, transaction=self.file, represented_sides='seller',
        ).exists())

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, 'Bea Buyer')
        self.assertContains(page, 'Sam Seller')
        self.assertContains(page, '$1,050.00 CAD')
        self.assertContains(page, '$525.00 CAD')
        self.assertContains(page, 'Combined totals')

    def test_agents_post_cap_independently_and_idempotently(self):
        self.client.post(f'/files/{self.file.pk}/finalize/')

        self._save_drafts('1000', '')
        self.file.refresh_from_db()
        self.buyer_agent.refresh_from_db()
        self.seller_agent.refresh_from_db()
        self.assertEqual(self.buyer_agent.cap_accumulated_cents, 14_175)
        self.assertEqual(self.seller_agent.cap_accumulated_cents, 0)
        self.assertFalse(self.file.cap_posting_done)
        self.assertTrue(FileCapPosting.objects.filter(
            file=self.file, agent=self.buyer_agent,
        ).exists())
        self.assertFalse(FileCapPosting.objects.filter(
            file=self.file, agent=self.seller_agent,
        ).exists())

        self._save_drafts('1000', '500')
        self.file.refresh_from_db()
        self.seller_agent.refresh_from_db()
        self.assertEqual(self.seller_agent.cap_accumulated_cents, 7_088)
        self.assertTrue(self.file.cap_posting_done)
        self.assertEqual(CapContribution.objects.count(), 2)

        self._save_drafts('1000', '500')
        self.assertEqual(CapContribution.objects.count(), 2)
        self.buyer_agent.refresh_from_db()
        self.seller_agent.refresh_from_db()
        self.assertEqual(self.buyer_agent.cap_accumulated_cents, 14_175)
        self.assertEqual(self.seller_agent.cap_accumulated_cents, 7_088)

    def test_each_agent_earnings_only_include_their_own_record(self):
        self.client.post(f'/files/{self.file.pk}/finalize/')
        self._save_drafts('1000', '500')

        buyer_page = self.client.get(f'/agents/{self.buyer_agent.pk}/edit/')
        seller_page = self.client.get(f'/agents/{self.seller_agent.pk}/edit/')
        self.assertEqual(buyer_page.context['earnings']['file_count'], 1)
        self.assertEqual(seller_page.context['earnings']['file_count'], 1)
        self.assertEqual(
            buyer_page.context['earnings']['records'][0]['sides_label'], 'Buyer',
        )
        self.assertEqual(
            seller_page.context['earnings']['records'][0]['sides_label'], 'Seller',
        )
        self.assertContains(buyer_page, '$141.75 CAD')
        self.assertContains(seller_page, '$70.88 CAD')
