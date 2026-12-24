"""Redis backed Celery tasks for durable dispatch delivery."""
import json
import logging
import time

from celery import Celery
from app.config import settings

log = logging.getLogger('tomato.dispatch')

celery_app = Celery('tomato', broker=settings.redis_url)
celery_app.conf.update(
    task_default_queue='tomato-dispatch',
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    broker_transport_options={'visibility_timeout': 3600},
    task_serializer='json', accept_content=['json'],
    worker_send_task_events=False,
)


@celery_app.task(name='tomato.dispatch_order', bind=True, max_retries=5)
def dispatch_order(self, order_id):
    from app.db import SessionLocal
    from app.dispatch import make_offer
    started = time.perf_counter()
    context = {'order_id': order_id, 'dispatch_job_id': self.request.id}
    try:
        with SessionLocal() as db:
            offer_id = make_offer(db, order_id)
        log.info(json.dumps({'event': 'dispatch_completed', **context, 'offer_id': offer_id,
                             'duration_ms': round((time.perf_counter() - started) * 1000, 2)}))
    except Exception:
        log.warning(json.dumps({'event': 'dispatch_retry', **context,
                                'attempt': self.request.retries}))
        raise self.retry(exc=RuntimeError('Dispatch attempt failed'),
                         countdown=min(2 ** self.request.retries, 60)) from None
