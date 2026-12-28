from datetime import date

from django.core.management.base import BaseCommand

from core.services import process_due_recurring_payments


class Command(BaseCommand):
    help = 'Process due recurring demo payments and send upcoming payment notifications.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--as-of',
            dest='as_of_date',
            help='Optional YYYY-MM-DD date override to evaluate due schedules.',
        )
        parser.add_argument(
            '--upcoming-days',
            type=int,
            default=3,
            help='Notify schedules due within N days ahead (default: 3).',
        )

    def handle(self, *args, **options):
        as_of_raw = options.get('as_of_date')
        as_of_date = date.fromisoformat(as_of_raw) if as_of_raw else None
        summary = process_due_recurring_payments(
            as_of_date=as_of_date,
            notify_upcoming_days=options['upcoming_days'],
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Processed {summary['processed']} due schedule(s): "
                f"{summary['succeeded']} succeeded, {summary['failed']} failed, "
                f"{summary['skipped']} skipped, {summary['upcoming_notified']} upcoming notified."
            )
        )
