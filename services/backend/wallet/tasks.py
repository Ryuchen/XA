from celery import shared_task

from .income import release_due_income


@shared_task
def release_due_provider_income():
    return release_due_income()


@shared_task
def recover_withdrawal_notice_messages():
    from .withdraw_notice_recovery import recover_withdrawal_messages
    return recover_withdrawal_messages()


@shared_task
def recover_closure_return_audits():
    from django.conf import settings
    from stores.context import current_store
    from .closure_return_audit import recover_pending_audits

    if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        return 0
    return recover_pending_audits(current_store())
