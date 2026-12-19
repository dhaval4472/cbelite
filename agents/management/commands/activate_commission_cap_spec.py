"""Controlled activation/rollback for the live commission cap specification.

Only ``condition_or_offer`` enables new-mode settlement. Activation is never
automatic; it requires --confirm, an explicit backup reminder in the output and
an audit log entry. Rollback switches back to legacy compatibility without
deleting posted ledger/obligation history.
"""
from django.core.management.base import BaseCommand, CommandError

from core.models import AuditLog, BusinessConfig


class Command(BaseCommand):
    help = (
        'Controlled activation of BusinessConfig.cap_trigger_mode=condition_or_offer '
        '(or rollback to legacy compatibility). Requires --confirm; never deletes history.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--enable', action='store_true', help='Activate condition_or_offer mode.')
        parser.add_argument('--disable', action='store_true', help='Return to legacy unconfirmed mode.')
        parser.add_argument('--collection-policy', choices=['on', 'off'], help='Optional suggested collection policy switch.')
        parser.add_argument('--due-days', type=int, help='Calendar-day due policy (default 30).')
        parser.add_argument('--reason', default='', help='Audited activation/rollback reason.')
        parser.add_argument('--confirm', action='store_true', help='Required explicit confirmation.')

    def handle(self, *args, **options):
        if not options['enable'] and not options['disable']:
            raise CommandError('Choose --enable or --disable.')
        if options['enable'] and options['disable']:
            raise CommandError('Choose only one of --enable or --disable.')
        if not options['confirm']:
            raise CommandError(
                'Refusing to change live financial posting mode without --confirm. '
                'Take a backup and review the read-only reconciliation first.'
            )
        if options.get('due_days') is not None and options['due_days'] < 0:
            raise CommandError('--due-days cannot be negative.')
        readiness = None
        if options['enable']:
            from agents.readiness import commission_cap_readiness_report
            readiness = commission_cap_readiness_report()
            if not readiness['ready']:
                details = '\n'.join(
                    f'  {index}. {blocker}'
                    for index, blocker in enumerate(readiness['blockers'], start=1)
                )
                raise CommandError(
                    'Refusing to activate the commission cap specification: '
                    'NOT READY FOR ACTIVATION. --confirm cannot bypass readiness '
                    'blockers. Run check_commission_cap_readiness for full details, '
                    'resolve these items, and retry:\n' + details
                )
        config = BusinessConfig.get_singleton()
        before = {
            'cap_trigger_mode': config.cap_trigger_mode,
            'cap_collection_policy_enabled': config.cap_collection_policy_enabled,
            'cap_collection_due_days': config.cap_collection_due_days,
        }
        if options['enable']:
            config.cap_trigger_mode = 'condition_or_offer'
        else:
            config.cap_trigger_mode = 'unconfirmed'
        if options.get('collection_policy') == 'on':
            config.cap_collection_policy_enabled = True
        elif options.get('collection_policy') == 'off':
            config.cap_collection_policy_enabled = False
        if options.get('due_days') is not None:
            config.cap_collection_due_days = options['due_days']
        config.save()
        action = 'Commission cap specification enabled' if options['enable'] else 'Commission cap specification rolled back to legacy'
        AuditLog.record(
            None, action, 'BusinessConfig', config.pk,
            f'cap_trigger_mode {before["cap_trigger_mode"]} -> '
            f'{config.cap_trigger_mode}; collection policy '
            f'{before["cap_collection_policy_enabled"]} -> '
            f'{config.cap_collection_policy_enabled}; due days '
            f'{before["cap_collection_due_days"]} -> {config.cap_collection_due_days}; '
            f'reason: {options.get("reason") or "not provided"}. No financial records '
            'were deleted or rewritten.',
        )
        self.stdout.write(self.style.SUCCESS(
            f'Updated: cap_trigger_mode={config.cap_trigger_mode}, '
            f'cap_collection_policy_enabled={config.cap_collection_policy_enabled}, '
            f'cap_collection_due_days={config.cap_collection_due_days}. '
            'No financial history was deleted.'
        ))
        if options['enable']:
            self.stdout.write(
                'Readiness check passed. Financial posting was not changed by this '
                'command; posting_enabled remains under its separate explicit control. '
                'Take/verify a database backup and run reconcile_commission_cap twice '
                'for the applicable years before and after activation.'
            )
        else:
            self.stdout.write(
                'Legacy compatibility restored. Existing CapLedgerEntry/CapObligation '
                'history remains immutable and visible for audit; resolve any open '
                'items before resuming legacy writes.'
            )
