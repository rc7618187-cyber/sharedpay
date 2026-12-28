import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('config')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()

app.conf.beat_schedule = {
    'process-due-recurring-payments-hourly': {
        'task': 'core.tasks.process_due_recurring_payments_task',
        'schedule': crontab(minute=0),
    },
    'notify-upcoming-recurring-payments-daily': {
        'task': 'core.tasks.notify_upcoming_recurring_payments_task',
        'schedule': crontab(hour=8, minute=0),
    },
}
