from datetime import date

from celery import shared_task

from .services import (
    execute_recurring_payment,
    process_due_recurring_payments,
    send_upcoming_recurring_payment_notifications,
)


@shared_task(name='core.tasks.execute_single_recurring_payment_task')
def execute_single_recurring_payment_task(recurring_payment_id, as_of_date_iso=None):
    """Celery task to execute one recurring demo payment safely and idempotently."""
    as_of_date = date.fromisoformat(as_of_date_iso) if as_of_date_iso else None
    return execute_recurring_payment(
        recurring_payment_id=recurring_payment_id,
        as_of_date=as_of_date,
    )


@shared_task(name='core.tasks.process_due_recurring_payments_task')
def process_due_recurring_payments_task(as_of_date_iso=None, notify_upcoming_days=3, group_id=None):
    """Celery Beat task to process due recurring demo payments and notify users."""
    from .models import Group

    as_of_date = date.fromisoformat(as_of_date_iso) if as_of_date_iso else None
    target_group = Group.objects.filter(pk=group_id).first() if group_id else None
    return process_due_recurring_payments(
        as_of_date=as_of_date,
        group=target_group,
        notify_upcoming_days=notify_upcoming_days,
    )


@shared_task(name='core.tasks.notify_upcoming_recurring_payments_task')
def notify_upcoming_recurring_payments_task(days_ahead=3, as_of_date_iso=None):
    """Celery Beat task to notify stakeholders of upcoming recurring demo payments."""
    as_of_date = date.fromisoformat(as_of_date_iso) if as_of_date_iso else None
    return send_upcoming_recurring_payment_notifications(
        days_ahead=days_ahead,
        as_of_date=as_of_date,
    )
