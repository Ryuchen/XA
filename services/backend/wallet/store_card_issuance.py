"""Authoritative sale and renewal checks for store cards (PC05)."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.db import models, transaction as directory_transaction
from django.db.models import Q
from django.utils import timezone

from club_accounts.models import ClubAccount
from stores.closure import assert_new_activity_allowed
from stores.context import current_database, current_store, store_context
from stores.db import transaction
from stores.license_benefits import LicenseDecisionUnavailable, check_new_benefits
from stores.license_policy import FEATURE_DEFAULTS
from stores.models import Store
from wallet.money import COIN_HUNDREDTHS_PER_FEN
from wallet.store_card_cash_proof import (
    MAX_PAID_FEN, StoreCardCashProof, _check_original_image, _checked_source, _read_by_number,
    _reject_wallet_reference, _require_verifier,
)
from wallet.store_card_models import (
    BossCard, PrepaidCardProduct, StoreCardReceipt, StoreReceiptClaim, _audit, _locked_tier, _platform_store,
)
from wallet.store_card_terms import StoreCardOpeningTerms


LICENSE_FEATURE = 'PREPAID_CARD'


@dataclass(frozen=True)
class StoreCardHighAmountPermit:
    issuer_name: str
    issuer_certificate_id: int
    permit_ref: str
    maximum_fen: int
    valid_from: datetime
    valid_until: datetime


class StoreCardIssuancePolicy(models.Model):
    store_slug = models.SlugField(max_length=48, unique=True)
    version = models.PositiveIntegerField(default=1)
    high_amount_threshold_fen = models.PositiveBigIntegerField()
    issuer_name = models.CharField(max_length=128, blank=True)
    issuer_certificate_id = models.PositiveBigIntegerField(null=True, blank=True)
    permit_ref = models.CharField(max_length=128, blank=True)
    permit_maximum_fen = models.PositiveBigIntegerField(null=True, blank=True)
    permit_valid_from = models.DateTimeField(null=True, blank=True)
    permit_valid_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(version__gt=0, high_amount_threshold_fen__lte=MAX_PAID_FEN),
                name='store_card_issuance_threshold_valid',
            ),
            models.CheckConstraint(
                condition=(Q(issuer_name='', issuer_certificate_id__isnull=True, permit_ref='',
                             permit_maximum_fen__isnull=True, permit_valid_from__isnull=True, permit_valid_until__isnull=True)
                           | (Q(issuer_certificate_id__isnull=False, issuer_certificate_id__gt=0,
                                permit_maximum_fen__isnull=False, permit_maximum_fen__gt=0,
                                permit_maximum_fen__lte=MAX_PAID_FEN, permit_valid_from__isnull=False,
                                permit_valid_until__isnull=False, permit_valid_until__gt=models.F('permit_valid_from'))
                              & ~Q(issuer_name='') & ~Q(permit_ref=''))),
                name='store_card_issuance_permit_valid',
            ),
        ]

    def permit(self):
        if self.issuer_certificate_id is None:
            return None
        return StoreCardHighAmountPermit(
            self.issuer_name, self.issuer_certificate_id, self.permit_ref, self.permit_maximum_fen,
            self.permit_valid_from, self.permit_valid_until,
        )


@dataclass(frozen=True)
class StoreCardOpeningAuthorization:
    terms: StoreCardOpeningTerms
    license_id: str
    policy_version: int
    high_amount_threshold_fen: int
    permit: StoreCardHighAmountPermit | None
    cash_proof_id: int
    cash_proof_version: int
    paid_fen: int


def _policy_snapshot(policy):
    return {
        'version': policy.version, 'high_amount_threshold_fen': policy.high_amount_threshold_fen,
        'issuer_name': policy.issuer_name, 'issuer_certificate_id': policy.issuer_certificate_id,
        'permit_ref': policy.permit_ref, 'permit_maximum_fen': policy.permit_maximum_fen,
        'permit_valid_from': policy.permit_valid_from.isoformat() if policy.permit_valid_from else None,
        'permit_valid_until': policy.permit_valid_until.isoformat() if policy.permit_valid_until else None,
    }


def _require_issuer_certificate(store, permit, now):
    from stores.business_certificates import certificate_evidence

    certificate = certificate_evidence(store, now)
    if (certificate.get('id') != permit.issuer_certificate_id or certificate['status'] != 'VALID'):
        raise ValueError('高额许可须对应本店当前有效发卡主体证照')


def _permit_fields(store, permit):
    if permit is None:
        return dict(issuer_name='', issuer_certificate_id=None, permit_ref='', permit_maximum_fen=None,
                    permit_valid_from=None, permit_valid_until=None)
    if (not isinstance(permit, StoreCardHighAmountPermit)
            or any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 128
                   for value in (permit.issuer_name, permit.permit_ref))
            or type(permit.issuer_certificate_id) is not int or permit.issuer_certificate_id <= 0
            or type(permit.maximum_fen) is not int or not 0 < permit.maximum_fen <= MAX_PAID_FEN
            or any(not isinstance(value, datetime) or timezone.is_naive(value)
                   for value in (permit.valid_from, permit.valid_until))
            or permit.valid_from >= permit.valid_until):
        raise ValueError('发卡主体、许可编号、限额或有效期无效')
    now = timezone.now()
    if permit.valid_until <= now:
        raise ValueError('高额发卡许可已失效')
    _require_issuer_certificate(store, permit, now)
    return dict(issuer_name=permit.issuer_name.strip(), issuer_certificate_id=permit.issuer_certificate_id,
                permit_ref=permit.permit_ref.strip(), permit_maximum_fen=permit.maximum_fen,
                permit_valid_from=permit.valid_from, permit_valid_until=permit.valid_until)


def configure_store_card_issuance(token, *, store_slug, expected_version, high_amount_threshold_fen, permit, reason):
    """Record the platform review of a store's threshold and optional high-amount permit."""
    if (type(expected_version) is not int or expected_version < 0
            or type(high_amount_threshold_fen) is not int or not 0 <= high_amount_threshold_fen <= MAX_PAID_FEN
            or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 200):
        raise ValueError('请填写本店高额发卡门槛、配置版本和核验依据')
    with _platform_store(token, store_slug) as actor:
        store = current_store()
        policy = StoreCardIssuancePolicy.objects.select_for_update().filter(store_slug=store.slug).first()
        if (policy.version if policy else 0) != expected_version:
            raise ValueError('本店发卡许可配置版本已变化')
        fields = {'high_amount_threshold_fen': high_amount_threshold_fen, **_permit_fields(store, permit)}
        if policy is not None and all(getattr(policy, field) == value for field, value in fields.items()):
            return policy
        before = None if policy is None else _policy_snapshot(policy)
        if policy is None:
            policy = StoreCardIssuancePolicy.objects.create(store_slug=store.slug, **fields)
        else:
            for field, value in fields.items():
                setattr(policy, field, value)
            policy.version += 1
            policy.save(update_fields=[*fields, 'version'])
        _audit(actor, 'store-card-issuance-policy', policy.pk, action='configure', before=before,
               after=_policy_snapshot(policy), reason=reason.strip())
        return policy


def _purchase_license():
    outcome, evidence = check_new_benefits(LICENSE_FEATURE)
    if outcome == 'UNKNOWN' or evidence.get('license_source') == 'CACHE':
        raise LicenseDecisionUnavailable()
    current = evidence.get('current')
    if (outcome != 'ALLOW' or evidence.get('license_source') != 'ONLINE' or evidence.get('feature_mode') != 'FULL'
            or not current or not current.get('id')):
        raise ValueError('本店 License 暂不支持发卡')
    return current['id']


def _require_high_amount_permit(store, policy, principal_hundredths):
    if principal_hundredths <= policy.high_amount_threshold_fen * COIN_HUNDREDTHS_PER_FEN:
        return None
    permit = policy.permit()
    now = timezone.now()
    if (permit is None or not permit.valid_from <= now < permit.valid_until
            or principal_hundredths > permit.maximum_fen * COIN_HUNDREDTHS_PER_FEN):
        raise ValueError('本店高额发卡缺少有效许可或超过许可限额')
    _require_issuer_certificate(store, permit, now)
    return permit


def _require_unposted_receipt(proof):
    if (StoreReceiptClaim.objects.filter(receipt_key=proof.receipt_key).exists()
            or StoreCardReceipt.objects.filter(Q(receipt_key=proof.receipt_key)
                                               | Q(trade_no__iexact=proof.trade_no)).exists()):
        raise ValueError('原收款流水已登记，请核对原回执')


def _verify_receipt_source(proof, read_source):
    _checked_source(proof, read_source)
    _check_original_image(proof)


@contextmanager
def _locked_card_purchase(account, *, boss, product, product_version, policy_version, trade_no,
                          receipt_version, card=None, posting_request_id=None):
    """Lock the control store first, then the current store's purchase records."""
    store = current_store()
    if (store is None or not store.pk or not isinstance(boss, ClubAccount) or not isinstance(product, PrepaidCardProduct)
            or any(row._state.adding or row._state.db != current_database() for row in (boss, product))):
        raise ValueError('老板或档位不属于本店')
    if card is not None and (not isinstance(card, BossCard) or card._state.adding or card._state.db != current_database()):
        raise ValueError('续充卡不属于本店')
    if getattr(settings, 'PREPAID_CARD_ENABLED', False) is not True or LICENSE_FEATURE not in FEATURE_DEFAULTS:
        raise ValueError('店存卡发卡尚未开放')
    if any(type(version) is not int or version <= 0 for version in (product_version, policy_version, receipt_version)):
        raise ValueError('请选择本店卡档、许可和实收回执版本')
    _require_verifier(account)
    posting = posting_request_id is not None
    with directory_transaction.atomic(using='default', durable=posting):
        locked_store = Store.objects.select_for_update().filter(
            pk=store.pk, slug=store.slug, database_alias=store.database_alias, status=Store.Status.ACTIVE,
        ).first()
        if locked_store is None:
            raise ValueError('本店当前无法发卡')
        with store_context(locked_store), transaction.atomic(durable=posting and current_database() != 'default'):
            request_key = None
            if posting:
                from orders.financial_lock import lock_order_money
                from wallet.book_write_gate import admit_wallet_write
                from wallet.models import IdempotencyKey

                admit_wallet_write()
                # The directory lock outlives the store commit. A waiting duplicate
                # sees the committed key here and needs no locks on the original funds.
                request_key = IdempotencyKey.objects.filter(account=account, request_id=posting_request_id).first()
            if request_key is None:
                assert_new_activity_allowed(locked_store)
                if posting:
                    lock_order_money()
            lock = request_key is None
            proof = _read_by_number(trade_no, lock=False)
            if lock and proof.bank_entry_id:
                from wallet.store_card_bank import lock_bank_staff

                lock_bank_staff(account.pk, proof.registered_by_id)
            _require_verifier(account, lock=lock)
            if lock:
                proof = _read_by_number(trade_no, lock=True)
            current = proof.status == StoreCardCashProof.Status.VERIFIED and proof.version == receipt_version
            historical = (request_key is not None and proof.status == StoreCardCashProof.Status.REVERSED
                          and proof.version == receipt_version + 1)
            if not (current or historical) or not proof.source_ref:
                raise ValueError('本店实收回执未核实、已冲正或版本已变化')
            buyers = ClubAccount.objects.filter(
                pk=boss.pk, account_type=ClubAccount.AccountType.BOSS, business_cycle=boss.business_cycle,
                is_active=True, can_login=True, license_membership_active=True,
            )
            if not (buyers.select_for_update() if lock else buyers).exists():
                raise ValueError('老板在店周期已变化')
            tier = _locked_tier(product.pk, product_version, lock=lock)
            if not tier.enabled or tier.review != PrepaidCardProduct.Review.APPROVED:
                raise ValueError('店存卡档位未开放')
            kind = StoreCardReceipt.Kind.OPENING if card is None else StoreCardReceipt.Kind.RENEWAL
            card_id = card.pk if card is not None else None
            if ((proof.kind, proof.card_id, proof.boss_id, proof.boss_cycle, proof.product_id, proof.product_version)
                    != (kind, card_id, boss.pk, boss.business_cycle, tier.pk, tier.version)
                    or (card is None and proof.paid_fen != tier.opening_fen)):
                raise ValueError('实收回执的老板、用途、卡档版本或金额不符')
            policies = StoreCardIssuancePolicy.objects.filter(store_slug=locked_store.slug)
            policy = (policies.select_for_update() if lock else policies).first()
            if policy is None:
                raise ValueError('本店尚未登记高额发卡门槛')
            if policy.version != policy_version:
                raise ValueError('本店发卡许可配置版本已变化')
            _reject_wallet_reference(proof.trade_no, proof.receipt_key)
            yield locked_store, tier, policy, proof, request_key


@contextmanager
def lock_store_card_opening(account, *, boss, product, product_version, policy_version, trade_no,
                            receipt_version, read_source=None):
    """Validate a new opening while the control and tenant records are locked."""
    with _locked_card_purchase(account, boss=boss, product=product, product_version=product_version,
                               policy_version=policy_version, trade_no=trade_no,
                               receipt_version=receipt_version) as (store, tier, policy, proof, _):
        _require_unposted_receipt(proof)
        if proof.bank_entry_id:
            from wallet.store_card_bank import require_verified_bank_source

            require_verified_bank_source(proof, posting_actor=account)
        else:
            _verify_receipt_source(proof, read_source)
        license_id = _purchase_license()
        permit = _require_high_amount_permit(store, policy, proof.paid_fen * COIN_HUNDREDTHS_PER_FEN)
        yield StoreCardOpeningAuthorization(
            tier.opening_terms(module_enabled=True), license_id, policy.version,
            policy.high_amount_threshold_fen, permit, proof.pk, proof.version, proof.paid_fen,
        )
