"""Restricted principal for one ordinary service order."""
from django.core.exceptions import ValidationError
from django.core import signing
from django.db import models
from django.db.models import Count, F, Q, Sum
from rest_framework.exceptions import ValidationError as RequestValidationError

from club_accounts.models import ClubAccount
from stores.context import current_database, current_store
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.store_card_bank import OriginalEvidenceQuerySet, StoreCardBankEntry, require_no_bank_reversal_on_card
from wallet.store_card_funding import StoreCardCredit, require_locked_card_opening_credit
from wallet.store_card_models import BossCard, StoreCardReceipt


_PRICE_SALT = 'wallet.store_card_order_price'


class StoreCardOrderConflict(RequestValidationError):
    status_code = 409
    default_detail = '店存卡付款条件已变化，请重新核对'


class StoreCardOrderPayment(models.Model):
    """Immutable original debit and the source a later refund must follow."""

    objects = models.Manager.from_queryset(OriginalEvidenceQuerySet)()
    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT, related_name='store_card_payment')
    card = models.ForeignKey(BossCard, on_delete=models.PROTECT, related_name='order_payments')
    opening_credit = models.ForeignKey('wallet.StoreCardCredit', on_delete=models.PROTECT, related_name='+')
    request = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='+')
    principal_before_hundredths = models.PositiveBigIntegerField()
    debited_hundredths = models.PositiveBigIntegerField()
    principal_after_hundredths = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(debited_hundredths__gt=0,
                                   principal_before_hundredths=models.F('principal_after_hundredths')
                                   + models.F('debited_hundredths')),
                name='store_card_order_debit_balanced',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('店存卡订单原扣款不可修改')
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡订单原扣款不可删除')


class StoreCardOrderReturn(models.Model):
    """The single principal return to this original card debit."""

    objects = models.Manager.from_queryset(OriginalEvidenceQuerySet)()
    payment = models.OneToOneField(StoreCardOrderPayment, on_delete=models.PROTECT, related_name='principal_return')
    refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT, related_name='store_card_return')
    principal_before_hundredths = models.PositiveBigIntegerField()
    returned_hundredths = models.PositiveBigIntegerField()
    principal_after_hundredths = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(returned_hundredths__gt=0,
                    principal_after_hundredths=models.F('principal_before_hundredths') + models.F('returned_hundredths')),
                name='store_card_order_return_balanced',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('店存卡订单原返款不可修改')
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡订单原返款不可删除')


def is_card_principal_order(order):
    confirmation = order.funding_confirmation
    return ((isinstance(confirmation, dict) and confirmation.get('source') == 'CARD_PRINCIPAL')
            or hasattr(order, 'store_card_payment'))


def _card_order_amount(original, rate):
    from orders.discount_options import _rounded_price

    if rate == 100:
        return original
    if rate is None:
        raise ValueError('本卡无法按开卡条款支付该服务')
    payable = _rounded_price(original, rate)
    if not 0 < payable <= original:
        raise ValueError('本卡卡价无法按当前订单单位付款')
    return payable


def _discounted_price_facts(order, payment, *, original_result=None):
    from orders.settlement import compute_split

    terms = payment.card.opening_terms()
    rate = terms.rate_for_service(store_slug=current_store().slug, service_id=order.service_id,
                                  is_companion_service=True)
    account_id, commission_type, commission_rate = order.provider_account_id, order.commission_type, order.commission_rate
    income, shop_income = order.provider_income, order.shop_income
    if original_result is not None:
        provider = original_result.get('provider')
        if (not isinstance(provider, dict)
                or any(type(provider.get(key)) is not int or provider[key] <= 0 for key in ('id', 'account_id'))
                or type(original_result.get('expected_income')) is not int
                or type(original_result.get('commission_fixed')) is not int or original_result['commission_fixed'] != 0
                or original_result.get('commission_override') is not order.commission_override
                or not isinstance(original_result.get('commission_source'), str)
                or not original_result['commission_source']
                or original_result.get('inviter_commission', 0)):
            raise ValueError('店存卡原付款分账回执待核对')
        account_id = provider.get('account_id')
        commission_type = original_result.get('commission_type')
        commission_rate = original_result.get('commission_rate')
        income = original_result.get('expected_income')
        shop_income = order.amount - income
    if (rate is None or rate >= 100 or not account_id or commission_type != 'PERCENT'
            or type(commission_rate) is not int or not 0 <= commission_rate <= 100
            or order.original_amount * commission_rate % 100
            or order.amount != _card_order_amount(order.original_amount, rate)
            or order.source_order_id or order.is_gift_snapshot or order.promotion_id
            or any((order.boss_discount, order.promo_discount, order.coupon_discount, order.inviter_commission))):
        raise ValueError('店存卡原价、适用范围或抽成规则待核对')
    original_split = compute_split(order.original_amount, commission_rate)
    if (order.amount < original_split.provider_income or income != original_split.provider_income
            or shop_income != order.amount - income):
        raise ValueError('店存卡原价陪玩份额和实扣分账待核对')
    return {
        'store': terms.store_slug, 'order_no': order.order_no, 'service_id': order.service_id,
        'card_id': payment.card_id, 'opening_credit_id': payment.opening_credit_id,
        'opening_version': terms.tier_version, 'rate': rate, 'original_amount': order.original_amount,
        'amount': order.amount, 'units': LEGACY_COIN_UNITS, 'provider_account_id': account_id,
        'commission_rate': commission_rate, 'provider_income': income, 'shop_income': shop_income,
    }


def seal_discounted_order_price(order, payment):
    if order.amount == order.original_amount:
        return
    try:
        facts = _discounted_price_facts(order, payment)
    except ValueError as exc:
        raise StoreCardOrderConflict(str(exc)) from exc
    order.funding_confirmation['price_signature'] = signing.dumps(facts, salt=_PRICE_SALT)
    order.save(update_fields=['funding_confirmation'])


def verified_original_card_payment(order):
    store = current_store()
    if not store or order._state.db != current_database():
        raise ValueError('店存卡原扣款须从原门店核对')
    payment = StoreCardOrderPayment.objects.select_related('request', 'card', 'opening_credit__receipt',
                                                           'opening_credit__cash_proof').filter(order=order).first()
    if not payment:
        raise ValueError('店存卡原扣款待核对')
    confirmation = order.funding_confirmation
    receipt = payment.request
    opening = payment.opening_credit
    proof = opening.cash_proof
    result = receipt.response.get('data') if isinstance(receipt.response, dict) and receipt.response.get('code') == 0 else None
    expected = {'source': 'CARD_PRINCIPAL', 'card_id': payment.card_id,
                'amount': payment.debited_hundredths, 'coin_units_per_coin': COIN_HUNDREDTHS, 'receipt_id': payment.pk}
    expected_source = {'source': 'CARD_PRINCIPAL', 'card_id': payment.card_id}
    if isinstance(result, dict) and 'card_benefits' in result:
        terms = result['card_benefits']
        if (not isinstance(terms, dict) or set(terms) != {'vip_enabled', 'points_enabled'}
                or type(terms['vip_enabled']) is not bool or terms['points_enabled'] is not False):
            raise ValueError('店存卡原付款权益凭证待核对')
        expected_source['benefits'] = terms
    if order.amount != order.original_amount:
        signature = confirmation.get('price_signature') if isinstance(confirmation, dict) else None
        try:
            # A pre-start replacement changes the live payee, never the signed purchase.
            if (not isinstance(result, dict) or type(receipt.response['code']) is not int
                    or not isinstance(result.get('payment'), dict)
                    or any(type(result['payment'].get(key)) is not int for key in expected if key != 'source')
                    or any(type(result.get(key)) is not int for key in ('id', 'amount', 'original_amount'))
                    or (result['amount'], result['original_amount']) != (order.amount, order.original_amount)):
                raise ValueError('店存卡原付款分账回执待核对')
            facts = _discounted_price_facts(order, payment, original_result=result)
            signed_facts = signing.loads(signature, salt=_PRICE_SALT) if isinstance(signature, str) else None
            if (signed_facts != facts or any(type(signed_facts[key]) is not type(value)
                                             for key, value in facts.items())):
                raise ValueError('店存卡原价签证与原分账不一致')
            handoffs = list(order.prestart_handoffs.all()[:2])
            if len(handoffs) > 1:
                raise ValueError('店存卡服务前改派原付款来源待核对')
            if handoffs:
                from orders.store_card_handoff import verify_discounted_handoff_origin

                verify_discounted_handoff_origin(order, payment, handoffs[0], result)
            elif (result['provider']['id'] != order.provider_id or facts != _discounted_price_facts(order, payment)
                  or result['commission_source'] != order.commission_source):
                raise ValueError('店存卡原付款分账回执与原席不一致')
            if order.commission_override and (facts['commission_rate'], result['commission_source'], 0) != (
                    order.commission_rate, order.commission_source, order.commission_fixed):
                raise ValueError('店存卡原单抽成覆盖与原分账不一致')
        except (signing.BadSignature, ValueError) as exc:
            raise ValueError('店存卡原价签证或原分账待核对') from exc
        expected_source['price_signature'] = signature
    if (not isinstance(result, dict) or result.get('payment') != expected
            or (result.get('id'), result.get('order_no')) != (order.pk, order.order_no)
            or not receipt.request_id or not receipt.request_fingerprint or receipt.scope != 'order.create'
            or (receipt.account_id, payment.card.boss_id, proof.boss_id) != (order.customer_account_id,) * 3
            or (proof.store_slug, proof.boss_cycle) != (store.slug, order.business_cycle)
            or opening.receipt.card_id != payment.card_id or opening.receipt.kind != StoreCardReceipt.Kind.OPENING
            or not proof.bank_entry_id or not proof.purchase_order_id
            or not 0 < order.amount <= order.original_amount or order.required_provider_count != 1
            or payment.debited_hundredths != convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or payment.principal_before_hundredths != payment.principal_after_hundredths + payment.debited_hundredths
            or confirmation != expected_source
            or order.transactions.filter(tx_type='PAY').exists()):
        raise ValueError('店存卡原单、原卡和实扣凭证不一致，请先核对')
    return payment


def lock_existing_order_card(order):
    """Call after taking the tenant order and shared money locks."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('须在订单资金事务内核对店存卡原扣款')
    payment = verified_original_card_payment(order)
    card = BossCard.objects.select_for_update().get(pk=payment.card_id)
    bank_ids = set(StoreCardCredit.objects.filter(receipt__card=card).values_list('cash_proof__bank_entry_id', flat=True))
    if not bank_ids or None in bank_ids:
        raise ValueError('店存卡原银行款待核对')
    # Reversal registration locks this same original row before inserting its reversal.
    # On the store's READ COMMITTED connection the subsequent hold check sees the commit.
    originals = set(StoreCardBankEntry.objects.select_for_update().filter(
        pk__in=bank_ids, store_slug=current_store().slug, settlement=StoreCardBankEntry.Settlement.RECEIVED,
    ).order_by('pk').values_list('pk', flat=True))
    if originals != bank_ids:
        raise ValueError('店存卡原银行款待核对')
    try:
        require_no_bank_reversal_on_card(card.pk)
    except ValueError as exc:
        raise ValueError('本卡有银行冲正待财务核对') from exc
    opening = require_locked_card_opening_credit(card, boss_cycle=order.business_cycle)
    if opening.pk != payment.opening_credit_id:
        raise ValueError('店存卡原开卡依据待核对')
    verify_card_balance(card, order.business_cycle)
    return payment, card


def return_locked_order_principal(refund, payment, card, *, partial=False):
    returned = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    after = card.principal_hundredths + returned
    if (refund.order_id != payment.order_id or payment.card_id != card.pk
            or (not 0 < returned < payment.debited_hundredths if partial else returned != payment.debited_hundredths)
            or card.status != BossCard.Status.ACTIVE
            or after > coin_amount_limit(COIN_HUNDREDTHS)):
        raise ValueError('原卡状态、可退本金或返还金额待核对')
    receipt = StoreCardOrderReturn.objects.create(
        payment=payment, refund=refund, principal_before_hundredths=card.principal_hundredths,
        returned_hundredths=returned, principal_after_hundredths=after,
    )
    card.principal_hundredths = after
    card.save(update_fields=['principal_hundredths'])
    return receipt


def verify_order_card_return(refund, order):
    payment = verified_original_card_payment(order)
    returned = StoreCardOrderReturn.objects.filter(refund=refund, payment=payment).first()
    if (not returned or refund.customer_transaction_id or refund.recovered_amount
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED
            or refund.amount != order.amount or order.refund_records.exclude(pk=refund.pk).exists()
            or order.transactions.filter(tx_type='REFUND').exists()
            or returned.returned_hundredths != payment.debited_hundredths
            or returned.principal_before_hundredths + returned.returned_hundredths != returned.principal_after_hundredths):
        raise ValueError('原卡退款回执与逐卡返款不一致，请先核对')
    return returned


def verify_card_order_replay(account, request_id, card_id, response):
    from orders.models import Order

    if account._state.db != current_database() or type(card_id) is not int or not 0 < card_id < 2 ** 63:
        raise ValueError('原订单和店存卡扣款待核对')
    order = Order.objects.filter(
        customer_account=account, business_cycle=account.business_cycle,
        customer_account__business_cycle=account.business_cycle, customer_account__account_type=ClubAccount.AccountType.BOSS,
        customer_account__is_active=True, customer_account__can_login=True, customer_account__license_membership_active=True,
        store_card_payment__card_id=card_id, store_card_payment__request__request_id=request_id,
    ).first()
    if not order or verified_original_card_payment(order).request.response != response:
        raise ValueError('原订单和店存卡扣款待核对')


def verify_card_balance(card, boss_cycle):
    credits = StoreCardCredit.objects.filter(receipt__card=card)
    store = current_store().slug
    verified = Q(cash_proof__status='VERIFIED', cash_proof_version=F('cash_proof__version'),
                 cash_proof__boss_cycle=boss_cycle, cash_proof__boss_id=card.boss_id, cash_proof__store_slug=store,
                 cash_proof__bank_entry__store_slug=store, cash_proof__purchase_order__store_slug=store,
                 cash_proof__bank_entry__settlement='RECEIVED', cash_proof__bank_entry__paid_fen=F('receipt__paid_fen'),
                 cash_proof__paid_fen=F('receipt__paid_fen'), credited_hundredths=F('receipt__paid_fen') * COIN_HUNDREDTHS_PER_FEN,
                 request__scope='store-card.credit', request__response__credit_id=F('pk'))
    funding = credits.aggregate(total=Sum('credited_hundredths', default=0), count=Count('pk'),
                               verified=Count('pk', filter=verified))
    if funding['count'] != funding['verified']:
        raise ValueError('店存卡入账依据待核对')
    matched = Q(request__scope='order.create', request__account_id=card.boss_id, request__response__code=0,
                request__response__data__id=F('order_id'), request__response__data__payment__source='CARD_PRINCIPAL',
                request__response__data__payment__card_id=card.pk, request__response__data__payment__receipt_id=F('pk'),
                request__response__data__payment__amount=F('debited_hundredths'),
                request__response__data__payment__coin_units_per_coin=COIN_HUNDREDTHS)
    debits = card.order_payments.aggregate(
        total=Sum('debited_hundredths', default=0), count=Count('pk'), committed=Count('pk', filter=matched))
    refunds = StoreCardOrderReturn.objects.filter(payment__card=card)
    linked = Q(refund__order_id=F('payment__order_id'), refund__customer_transaction__isnull=True,
               refund__recovered_amount=0, returned_hundredths=F('refund__amount') *
               (COIN_HUNDREDTHS // LEGACY_COIN_UNITS))
    full = linked & Q(returned_hundredths=F('payment__debited_hundredths'),
                      refund__amount=F('payment__order__amount'))
    returns = refunds.aggregate(total=Sum('returned_hundredths', default=0), count=Count('pk'),
                                full=Count('pk', filter=full))
    if returns['full'] != returns['count']:
        partial = refunds.exclude(full).filter(linked, returned_hundredths__lt=F('payment__debited_hundredths'),
            refund__negotiation_execution__store_card_return_id=F('pk'),
            refund__negotiation_execution__customer_transaction__isnull=True,
            refund__negotiation_execution__proposal__refund_units=F('refund__amount'),
            refund__negotiation_execution__termination_processed_at__isnull=False,
            payment__order__payment_status='PARTIALLY_REFUNDED').count()
        if returns['full'] + partial != returns['count']:
            raise ValueError('店存卡返款与原扣款不一致，请先核对')
    if (debits['count'] != debits['committed']
            or card.principal_hundredths != funding['total'] - debits['total'] + returns['total']):
        raise ValueError('店存卡本金流水与余额不一致，请先核对')


def lock_card_for_order(account, card_id, service, amount):
    """Call inside the order transaction with the bank directory lock held."""
    from engagement.models import ClubOperationConfig
    from orders.catalog import visible_service_q
    from orders.purchase_benefits import is_experience
    from wallet.models import new_wallet_coin_units

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('须在订单资金事务内核对店存卡')
    if account._state.db != current_database():
        raise StoreCardOrderConflict('请使用本店老板身份付款')
    buyer = ClubAccount.objects.select_for_update().filter(
        pk=account.pk, business_cycle=account.business_cycle, account_type=ClubAccount.AccountType.BOSS,
        is_active=True, can_login=True, license_membership_active=True,
    ).first()
    if buyer is None:
        raise StoreCardOrderConflict('老板在店身份已变化，请重新登录')
    operation = ClubOperationConfig.objects.select_for_update().filter(pk=1).first()
    if operation is None or operation.points_enabled or new_wallet_coin_units() != LEGACY_COIN_UNITS:
        raise StoreCardOrderConflict('当前门店积分或订单记账规则尚未接通店存卡付款')
    card = BossCard.objects.select_for_update().filter(pk=card_id, boss=buyer, status=BossCard.Status.ACTIVE).first()
    if card is None:
        raise StoreCardOrderConflict('仅可使用本店本人可用的店存卡')
    try:
        require_no_bank_reversal_on_card(card.pk)
    except ValueError as exc:
        raise StoreCardOrderConflict('本卡有银行冲正待财务核对，暂不能付款') from exc
    try:
        opening = require_locked_card_opening_credit(card, boss_cycle=buyer.business_cycle)
        rate = card.opening_terms().rate_for_service(
            store_slug=current_store().slug, service_id=service.pk,
            is_companion_service=service.service_type == 'COMPANION' and service.provider_kind == 'COMPANION'
            and service.billing_provider_count == service.fulfillment_provider_count == 1 and not service.room_enabled
            and service.purchase_mode == 'DIRECT' and not service.is_addon and not is_experience(service)
            and not (service.service_category_id and service.service_category.is_gift)
            and type(service).objects.filter(visible_service_q(), pk=service.pk).exists(),
        )
        amount = _card_order_amount(amount, rate)
    except ValueError as exc:
        raise StoreCardOrderConflict(str(exc)) from exc
    try:
        verify_card_balance(card, buyer.business_cycle)
    except ValueError as exc:
        raise StoreCardOrderConflict(str(exc)) from exc
    if card.principal_hundredths < convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise StoreCardOrderConflict('所选店存卡本金不足')
    benefits = {'vip_enabled': operation.vip_enabled, 'points_enabled': operation.points_enabled}
    return amount, (card, opening, benefits)


def debit_locked_order_card(order, card, opening_credit, benefits, request_id):
    from wallet.models import IdempotencyKey
    from wallet.services import normalize_request_id

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('须在订单资金事务内记入逐卡原扣款')
    debit = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (any(row._state.db != current_database() for row in (order, card, opening_credit))
            or card.boss_id != order.customer_account_id or opening_credit.receipt.card_id != card.pk
            or order.business_cycle != opening_credit.cash_proof.boss_cycle or not 0 < debit <= card.principal_hundredths):
        raise StoreCardOrderConflict('店存卡与本单实扣待核对')
    request = IdempotencyKey.objects.get(account_id=card.boss_id, request_id=normalize_request_id(request_id),
                                         scope='order.create', response__isnull=True)
    payment = StoreCardOrderPayment.objects.create(
        order=order, card=card, opening_credit=opening_credit, request=request,
        principal_before_hundredths=card.principal_hundredths, debited_hundredths=debit,
        principal_after_hundredths=card.principal_hundredths - debit,
    )
    order.funding_confirmation = {'source': 'CARD_PRINCIPAL', 'card_id': card.pk, 'benefits': benefits}
    order.save(update_fields=['funding_confirmation'])
    card.principal_hundredths = payment.principal_after_hundredths
    card.save(update_fields=['principal_hundredths'])
    return payment
