"""Store-card cash evidence, before any card or wallet posting."""
import hashlib
import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import UploadedFile
from django.db import models
from django.http import Http404
from django.utils import timezone

from club_accounts.models import ClubAccount
from console.models import AdminMembership
from console.store_roles import CARD_BANK_ROLES, CARD_BANK_VERIFIER, CARD_BANK_VERIFY
from stores.context import current_database, current_store
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, coin_amount_limit
from wallet.store_card_models import BossCard, PrepaidCardProduct, StoreCardReceipt, StoreReceiptClaim


VERIFIER_ROLE = CARD_BANK_VERIFIER
VERIFY_PERMISSION = CARD_BANK_VERIFY
MAX_PAID_FEN = coin_amount_limit(COIN_HUNDREDTHS) // COIN_HUNDREDTHS_PER_FEN


@dataclass(frozen=True)
class StoreCardCashFacts:
    store_slug: str
    trade_no: str
    recipient_ref: str
    paid_fen: int
    received_at: datetime
    boss_id: int
    boss_cycle: int
    kind: str
    product_id: int
    product_version: int
    card_id: int | None


@dataclass(frozen=True)
class StoreCardCashSource:
    """Independent statement lookup result from a trusted server-side reader."""

    facts: StoreCardCashFacts
    currency: str
    state: str
    source_ref: str
    reversal_ref: str | None = None


class StoreCardCashProof(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', '待核对'
        VERIFIED = 'VERIFIED', '已核实'
        REVERSED = 'REVERSED', '已冲正'

    store_slug = models.CharField(max_length=63)
    trade_no = models.CharField(max_length=64)
    receipt_key = models.CharField(max_length=64, unique=True, editable=False)
    recipient_ref = models.CharField(max_length=128)
    paid_fen = models.PositiveBigIntegerField()
    received_at = models.DateTimeField()
    boss = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+')
    boss_cycle = models.PositiveIntegerField()
    kind = models.CharField(max_length=8, choices=StoreCardReceipt.Kind.choices)
    product = models.ForeignKey(PrepaidCardProduct, on_delete=models.PROTECT, related_name='+')
    product_version = models.PositiveIntegerField()
    card = models.ForeignKey(BossCard, on_delete=models.PROTECT, related_name='+', null=True, blank=True)
    proof_image = models.ImageField(upload_to='store_card_cash_proofs/', max_length=160)
    content_sha256 = models.CharField(max_length=64, editable=False)
    registered_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+')
    registered_cycle = models.PositiveIntegerField()
    registered_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.PENDING)
    version = models.PositiveSmallIntegerField(default=1)
    source_ref = models.CharField(max_length=128, unique=True, null=True, blank=True)
    verified_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+', null=True)
    verified_cycle = models.PositiveIntegerField(null=True)
    verified_at = models.DateTimeField(null=True)
    reversal_ref = models.CharField(max_length=128, unique=True, null=True, blank=True)
    reversed_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+', null=True)
    reversed_cycle = models.PositiveIntegerField(null=True)
    reversed_at = models.DateTimeField(null=True)
    bank_entry = models.OneToOneField('wallet.StoreCardBankEntry', on_delete=models.PROTECT,
                                      related_name='cash_proof', null=True, blank=True)
    purchase_order = models.OneToOneField('wallet.StoreCardPurchaseOrder', on_delete=models.PROTECT,
                                           related_name='cash_proof', null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(bank_entry__isnull=True, purchase_order__isnull=True)
                           | (models.Q(bank_entry__isnull=False, purchase_order__isnull=False,
                                       status__in=['VERIFIED', 'REVERSED'])
                              & ~models.Q(registered_by=models.F('verified_by')))),
                name='card_cash_proof_bank_match_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(paid_fen__gt=0, paid_fen__lte=MAX_PAID_FEN, boss_cycle__gt=0,
                                   product_version__gt=0, registered_cycle__gt=0)
                & (models.Q(kind='OPENING', card__isnull=True) | models.Q(kind='RENEWAL', card__isnull=False)),
                name='card_cash_proof_facts_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(status='PENDING', version=1, source_ref__isnull=True,
                                    verified_at__isnull=True, reversed_at__isnull=True)
                           | models.Q(status='VERIFIED', version=2, source_ref__isnull=False,
                                      verified_at__isnull=False, reversed_at__isnull=True)
                           | (models.Q(status='REVERSED', source_ref__isnull=False, reversed_at__isnull=False)
                              & (models.Q(version=2, verified_at__isnull=True)
                                 | models.Q(version=3, verified_at__isnull=False)))),
                name='card_cash_proof_state_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(verified_at__isnull=True, verified_by__isnull=True, verified_cycle__isnull=True)
                           | models.Q(verified_at__isnull=False, verified_by__isnull=False,
                                      verified_cycle__isnull=False, verified_cycle__gt=0))
                & (models.Q(reversed_at__isnull=True, reversed_by__isnull=True, reversed_cycle__isnull=True,
                            reversal_ref__isnull=True)
                   | models.Q(reversed_at__isnull=False, reversed_by__isnull=False, reversed_cycle__isnull=False,
                              reversed_cycle__gt=0, reversal_ref__isnull=False)),
                name='card_cash_proof_review_valid',
            ),
        ]

    def facts(self):
        return StoreCardCashFacts(
            self.store_slug, self.trade_no, self.recipient_ref, self.paid_fen, self.received_at, self.boss_id,
            self.boss_cycle, self.kind, self.product_id, self.product_version, self.card_id,
        )


def _permitted(account, *, role=VERIFIER_ROLE, lock=False):
    if (getattr(settings, 'STORE_CARD_CASH_PROOF_ENABLED', False) is not True or current_store() is None
            or not isinstance(account, ClubAccount) or account._state.adding or account._state.db != current_database()):
        return False
    grants = AdminMembership.objects.filter(
        account_id=account.pk, account__business_cycle=account.business_cycle, account__is_active=True,
        account__can_login=True, account__license_membership_active=True,
        account__account_type=ClubAccount.AccountType.STAFF, is_active=True,
        roles__is_active=True, roles__code=role, roles__permissions=[CARD_BANK_ROLES[role]],
    )
    return (grants.select_for_update() if lock else grants).exists()


def may_read_cash_proof(account, proof):
    return (current_store() is not None and proof._state.db == current_database()
            and proof.store_slug == current_store().slug and _permitted(account))


def _require_verifier(account, *, lock=False):
    if not _permitted(account, lock=lock):
        raise PermissionDenied('需要本店店存卡实收核证授权')


def _original_number(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
        raise ValueError('原收款流水号无效')
    return value.strip()


def _source_ref(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', value) is not None


def _reject_wallet_reference(trade_no, key):
    from wallet.store_card_receipts import reject_wallet_recharge_reference

    reject_wallet_recharge_reference(trade_no)
    if StoreReceiptClaim.objects.filter(receipt_key=key, purpose=StoreReceiptClaim.Purpose.WALLET).exists():
        raise ValueError('该收款流水已登记为普通钱包充值，不能用于店存卡')


def _same_facts(original, other):
    from wallet.recharge_receipts import receipt_key

    if not isinstance(other, StoreCardCashFacts) or not isinstance(other.trade_no, str):
        return False
    if (any(type(value) is not int for value in (other.paid_fen, other.boss_id, other.boss_cycle,
                                                 other.product_id, other.product_version))
            or type(other.card_id) not in (int, type(None))):
        return False
    return (receipt_key(other.trade_no) == original.receipt_key
            and replace(other, trade_no=original.trade_no) == original.facts())


def register_store_card_cash_proof(account, *, trade_no, recipient_ref, paid_fen, received_at,
                                   boss, product, product_version, kind, proof_image, card=None):
    """Record the reported cash and original artifact as pending review."""
    from users.provider_registration import validate_picture
    from wallet.recharge_receipts import receipt_key

    _require_verifier(account)
    trade_no = _original_number(trade_no)
    key = receipt_key(trade_no)
    if not _source_ref(recipient_ref) or type(paid_fen) is not int or not 0 < paid_fen <= MAX_PAID_FEN:
        raise ValueError('本店收款方或实收分无效')
    if not isinstance(received_at, datetime) or timezone.is_naive(received_at) or received_at > timezone.now():
        raise ValueError('到账时间无效')
    if (not isinstance(boss, ClubAccount) or not isinstance(product, PrepaidCardProduct)
            or any(row._state.adding or row._state.db != current_database() for row in (boss, product))
            or type(product_version) is not int or product_version <= 0):
        raise ValueError('老板或档位不属于本店')
    if (kind not in StoreCardReceipt.Kind.values or (kind == StoreCardReceipt.Kind.OPENING and card is not None)
            or (kind == StoreCardReceipt.Kind.RENEWAL and (not isinstance(card, BossCard) or card._state.adding
                or card._state.db != current_database() or (card.boss_id, card.product_id) != (boss.pk, product.pk)))):
        raise ValueError('原收款用途或指定卡不符')
    if not isinstance(proof_image, UploadedFile):
        raise ValueError('须上传本店原收款凭证')
    proof_image.seek(0)
    proof_image = validate_picture(proof_image)
    digest = hashlib.file_digest(proof_image, 'sha256').hexdigest()
    proof_image.seek(0)
    facts = StoreCardCashFacts(current_store().slug, trade_no, recipient_ref, paid_fen, received_at, boss.pk,
                               boss.business_cycle, kind, product.pk, product_version, card.pk if card else None)

    with transaction.atomic():
        _require_verifier(account, lock=True)
        proof = StoreCardCashProof.objects.select_for_update().filter(receipt_key=key).first()
        if proof:
            if (not _same_facts(proof, facts) or proof.content_sha256 != digest
                    or (proof.registered_by_id, proof.registered_cycle) != (account.pk, account.business_cycle)):
                raise ValueError('原单号已登记，金额、用途或凭证有变化')
            return proof
        if not ClubAccount.objects.select_for_update().filter(
            pk=boss.pk, account_type=ClubAccount.AccountType.BOSS, business_cycle=boss.business_cycle,
            is_active=True, license_membership_active=True,
        ).exists():
            raise ValueError('老板在店周期已变化')
        if not PrepaidCardProduct.objects.select_for_update().filter(pk=product.pk, version=product_version).exists():
            raise ValueError('卡档版本已变化')
        if card is not None and not BossCard.objects.select_for_update().filter(
            pk=card.pk, boss_id=boss.pk, product_id=product.pk,
        ).exists():
            raise ValueError('本店原卡归属已变化')
        _reject_wallet_reference(trade_no, key)
        proof = StoreCardCashProof.objects.create(
            receipt_key=key, content_sha256=digest, registered_by=account, registered_cycle=account.business_cycle,
            **asdict(facts),
        )
        proof.proof_image.save(proof_image.name, proof_image, save=False)
        try:
            proof.save(update_fields=['proof_image'])
        except Exception:
            proof.proof_image.storage.delete(proof.proof_image.name)
            raise
        return proof


def _read_by_number(trade_no, *, lock=False):
    from wallet.recharge_receipts import receipt_key

    proofs = StoreCardCashProof.objects.filter(store_slug=current_store().slug,
                                               receipt_key=receipt_key(_original_number(trade_no)))
    proof = (proofs.select_for_update() if lock else proofs).first()
    if proof is None:
        raise ValueError('本店未登记该实收凭证')
    return proof


def read_store_card_cash_proof(account, trade_no):
    _require_verifier(account)
    return _read_by_number(trade_no)


def _checked_source(proof, read_source, *, reversing=False):
    source = read_source(proof.store_slug, proof.trade_no) if read_source is not None else None
    if (not isinstance(source, StoreCardCashSource) or source.currency != 'CNY'
            or source.state != ('REVERSED' if reversing else 'RECEIVED') or not _same_facts(proof, source.facts)
            or not _source_ref(source.source_ref) or proof.source_ref not in (None, source.source_ref)
            or (not _source_ref(source.reversal_ref) if reversing else source.reversal_ref is not None)):
        raise ValueError('独立实收或冲正凭证待核对')
    return source


def _check_original_image(proof):
    from common.private_media import _local_file
    from orders.room_image_integrity import image_matches

    try:
        with _local_file(proof.proof_image).open('rb') as image:
            if not image_matches(image, proof.content_sha256):
                raise ValueError('原收款凭证内容已变化')
    except (Http404, OSError) as exc:
        raise ValueError('原收款凭证暂不可读') from exc


def reconcile_store_card_cash_proof(account, *, trade_no, expected_version, decision, read_source=None):
    """Record an authorized check of the original statement against this receipt.

    The server supplies read_source(store_slug, trade_no). It must verify the
    recipient and original cash independently and report RECEIVED or REVERSED.
    """
    _require_verifier(account)
    status = StoreCardCashProof.Status
    if type(expected_version) is not int or expected_version <= 0 or decision not in (status.VERIFIED, status.REVERSED):
        raise ValueError('回执版本或核证动作无效')
    with transaction.atomic():
        _require_verifier(account, lock=True)
        proof = _read_by_number(trade_no, lock=True)
        if proof.bank_entry_id:
            raise ValueError('银行流水的核证与冲正须通过原流水登记核对')
        replay = proof.status == decision and proof.version == expected_version + 1
        if not replay and (proof.version != expected_version or proof.status == status.REVERSED
                           or proof.status == decision):
            raise ValueError('实收回执版本已变化，请重新核对')
        reversing = decision == status.REVERSED
        if not reversing:
            _reject_wallet_reference(proof.trade_no, proof.receipt_key)
        source = _checked_source(proof, read_source, reversing=reversing)
        if not reversing:
            _check_original_image(proof)
        if replay:
            operator = ((proof.reversed_by_id, proof.reversed_cycle) if reversing else
                        (proof.verified_by_id, proof.verified_cycle))
            if operator != (account.pk, account.business_cycle) or proof.reversal_ref != source.reversal_ref:
                raise ValueError('原核证经办或回执凭证不一致')
            return proof
        if StoreCardCashProof.objects.exclude(pk=proof.pk).filter(source_ref=source.source_ref).exists() or (
                reversing and StoreCardCashProof.objects.exclude(pk=proof.pk).filter(reversal_ref=source.reversal_ref).exists()):
            raise ValueError('核证来源已用于其他实收回执')
        proof.source_ref = source.source_ref
        proof.status = decision
        proof.version += 1
        fields = ['source_ref', 'status', 'version']
        if reversing:
            proof.reversal_ref = source.reversal_ref
            proof.reversed_by, proof.reversed_cycle, proof.reversed_at = account, account.business_cycle, timezone.now()
            fields += ['reversal_ref', 'reversed_by', 'reversed_cycle', 'reversed_at']
        else:
            proof.verified_by, proof.verified_cycle, proof.verified_at = account, account.business_cycle, timezone.now()
            fields += ['verified_by', 'verified_cycle', 'verified_at']
        proof.save(update_fields=fields)
        return proof
