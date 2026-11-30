import logging
from celery import shared_task
from django_tenants.utils import schema_context, get_public_schema_name
from apps.tenants.models import Organization
from shared.tenancy import tenant_context

logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def send_training_reminders():
    from .reminders import send_organization_reminders
    for organization in Organization.objects.filter(is_active=True).exclude(schema_name=get_public_schema_name()).iterator():
        try:
            with schema_context(organization.schema_name), tenant_context(organization.pk):
                send_organization_reminders()
        except Exception:
            logger.exception('Training reminder job failed for organization=%s', organization.pk)
