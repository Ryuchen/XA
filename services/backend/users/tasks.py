from celery import shared_task


@shared_task(ignore_result=True)
def deliver_boss_recovery_sms(nonce):
    from .boss_password_recovery import deliver_sms

    deliver_sms(nonce)
