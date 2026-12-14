"""Send the daily birthday / anniversary / MSC reminder digests.

Run once a day from cron or systemd, for example:
    10 7 * * *  cd /srv/cbelite && .venv/bin/python manage.py send_daily_reminders

The command is idempotent for a given local date: an address that already
received a digest for that date is skipped unless ``--force`` is used.
"""
from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from accounts.emails import send_message
from agents.models import AgentProfile, ReminderDispatch
from agents.reminders import today_events_for_admin, today_events_for_agent


class Command(BaseCommand):
    help = 'Email daily birthday, home-anniversary, work-anniversary and MSC reminders.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--date', help='Local date to send (YYYY-MM-DD). Defaults to today.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Show who would receive a digest without sending anything.',
        )
        parser.add_argument(
            '--force', action='store_true',
            help='Send even if a digest was already recorded for that address and date.',
        )

    def handle(self, *args, **options):
        try:
            send_on = date.fromisoformat(options['date']) if options.get('date') \
                else timezone.localdate()
        except ValueError as error:
            raise CommandError('Use --date YYYY-MM-DD.') from error

        dry_run = options['dry_run']
        force = options['force']
        sent = 0
        skipped = 0
        failed = 0

        agents = AgentProfile.objects.select_related('user').filter(
            status='active', user__is_active=True, email_reminders=True,
        ).order_by('last_name', 'first_name', 'pk')

        for agent in agents:
            if not agent.user.email_verified:
                continue
            events = today_events_for_agent(agent, send_on)
            if not events:
                continue
            email = agent.user.email
            already = ReminderDispatch.objects.filter(
                sent_on=send_on, scope='agent',
            ).filter(Q(user=agent.user) | Q(email=email)).exists()
            if already and not force:
                skipped += 1
                self.stdout.write(f'Skipped (already sent): {email}')
                continue
            if dry_run:
                self.stdout.write(
                    f'[dry-run] {email}: {len(events)} reminder(s)',
                )
                continue
            try:
                send_message(
                    subject=f'CB Elite reminders for {send_on:%B %d, %Y}',
                    template_base='daily_reminders',
                    to=email,
                    context={
                        'recipient_name': agent.full_name,
                        'today': send_on,
                        'events': events,
                        'scope': 'agent',
                    },
                )
            except Exception as error:
                failed += 1
                self.stderr.write(f'Failed for {email}: {error}')
                continue
            ReminderDispatch.objects.update_or_create(
                email=email,
                sent_on=send_on,
                scope='agent',
                defaults={
                    'user': agent.user,
                    'kinds': ','.join(sorted({event['kind'] for event in events})),
                },
            )
            sent += 1
            self.stdout.write(f'Sent {len(events)} reminder(s) to {email}')

        admin_email = settings.REMINDER_ADMIN_EMAIL.strip()
        if admin_email:
            events = today_events_for_admin(send_on)
            if events:
                already = ReminderDispatch.objects.filter(
                    email=admin_email, sent_on=send_on, scope='admin',
                ).exists()
                if already and not force:
                    skipped += 1
                    self.stdout.write(f'Skipped (already sent): {admin_email}')
                elif dry_run:
                    self.stdout.write(
                        f'[dry-run] {admin_email}: {len(events)} reminder(s)',
                    )
                else:
                    try:
                        send_message(
                            subject=f'CB Elite brokerage reminders for {send_on:%B %d, %Y}',
                            template_base='daily_reminders',
                            to=admin_email,
                            context={
                                'recipient_name': 'Brokerage administrator',
                                'today': send_on,
                                'events': events,
                                'scope': 'admin',
                            },
                        )
                    except Exception as error:
                        failed += 1
                        self.stderr.write(f'Failed for {admin_email}: {error}')
                    else:
                        ReminderDispatch.objects.update_or_create(
                            email=admin_email,
                            sent_on=send_on,
                            scope='admin',
                            defaults={
                                'kinds': ','.join(sorted({event['kind'] for event in events})),
                            },
                        )
                        sent += 1
                        self.stdout.write(
                            f'Sent {len(events)} reminder(s) to {admin_email}',
                        )
            else:
                self.stdout.write('No brokerage-wide reminders for this date.')

        self.stdout.write(self.style.SUCCESS(
            f'Done: {sent} sent, {skipped} skipped, {failed} failed.',
        ))
