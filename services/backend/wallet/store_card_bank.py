"""Independent bank entries and original purchase orders for shop cards (PC01)."""
import hashlib
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import models, transaction as directory_transaction
from django.db.models import Sum
from django.utils import timezone

from club_accounts.models import ClubAccount
from console.models import AdminMembership, AdminRole
from console.store_roles import CARD_BANK_REGISTRAR, CARD_BANK_VERIFIER
from stores.closure import assert_new_activity_allowed
from stores.context import current_database, current_store, store_context
from stores.db import transaction
from stores.models import Store
from wallet.recharge_receipts import receipt_key
from wallet.store_card_cash_proof import (
    MAX_PAID_FEN, StoreCardCashFacts, StoreCardCashProof, _check_original_image, _original_number,
    _permitted, _reject_wallet_reference, _same_facts, _source_ref,
)
from wallet.store_card_models import BossCard, PrepaidCardProduct, StoreCardReceipt, _audit, _locked_tier


class OriginalEvidenceQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('店存卡原凭证不可覆盖')

    def delete(self):
        raise ValidationError('店存卡原凭证不可删除')


class StoreCardBankEntry(models.Model):
    """One original bank credit or a separately documented reversal of that credit."""

    class Settlement(models.TextChoices):
        RECEIVED = 'RECEIVED', '银行到账'
        REVERSED = 'REVERSED', '银行冲正'

    objects = models.Manager.from_queryset(OriginalEvidenceQuerySet)()
    store_slug = models.CharField(max_length=63)
    trade_no = models.CharField(max_length=64)
    receipt_key = models.CharField(max_length=64, unique=True, editable=False)
    settlement = models.CharField(max_length=8, choices=Settlement.choices)
    reverses = models.ForeignKey('self', on_delete=models.PROTECT, related_name='reversals', null=True, blank=True)
    recipient_ref = models.CharField(max_length=128)
    purchase_reference = models.CharField(max_length=64, blank=True)
    currency = models.CharField(max_length=3, default='CNY')
    paid_fen = models.PositiveBigIntegerField()
    settled_at = models.DateTimeField()
    proof_image = models.ImageField(upload_to='store_card_bank_evidence/', max_length=160)
    content_sha256 = models.CharField(max_length=64, editable=False)
    recorded_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+')
    recorded_cycle = models.PositiveIntegerField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    version = models.PositiveSmallIntegerField(default=1)
    checked_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+', null=True)
    checked_cycle = models.PositiveIntegerField(null=True)
    checked_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(currency='CNY', paid_fen__gt=0, paid_fen__lte=MAX_PAID_FEN, recorded_cycle__gt=0)
                & (models.Q(settlement='RECEIVED', reverses__isnull=True, version=1)
                   | models.Q(settlement='REVERSED', reverses__isnull=False, purchase_reference='')),
                name='card_bank_entry_original_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(version=1, checked_by__isnull=True, checked_cycle__isnull=True, checked_at__isnull=True)
                           | (models.Q(version=2, checked_by__isnull=False, checked_cycle__isnull=False,
                                       checked_cycle__gt=0, checked_at__isnull=False)
                              & ~models.Q(recorded_by=models.F('checked_by')))),
                name='card_bank_entry_check_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding and set(kwargs.get('update_fields') or ()) != _CHECK_FIELDS:
            raise ValidationError('店存卡银行原流水不可覆盖')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡银行原流水不可删除')

    @property
    def source_ref(self):
        return f'bank-entry:{self.pk}'


_CHECK_FIELDS = {'version', 'checked_by', 'checked_cycle', 'checked_at'}


class StoreCardPurchaseOrder(models.Model):
    """Original declared use of a payment, kept separately from bank evidence."""

    objects = models.Manager.from_queryset(OriginalEvidenceQuerySet)()
    store_slug = models.CharField(max_length=63)
    order_no = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=8, choices=StoreCardReceipt.Kind.choices)
    boss = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+')
    boss_cycle = models.PositiveIntegerField()
    product = models.ForeignKey(PrepaidCardProduct, on_delete=models.PROTECT, related_name='+')
    product_version = models.PositiveIntegerField()
    card = models.ForeignKey(BossCard, on_delete=models.PROTECT, related_name='+', null=True)
    expected_fen = models.PositiveBigIntegerField()
    created_by = models.ForeignKey(ClubAccount, on_delete=models.PROTECT, related_name='+')
    created_cycle = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=models.Q(expected_fen__gt=0, expected_fen__lte=MAX_PAID_FEN, boss_cycle__gt=0,
                               product_version__gt=0, created_cycle__gt=0)
            & (models.Q(kind='OPENING', card__isnull=True) | models.Q(kind='RENEWAL', card__isnull=False)),
            name='card_purchase_order_terms_valid',
        )]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('店存卡原开卡或续充单不可覆盖')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡原开卡或续充单不可删除')


def _require_role(account, role, *, lock=False):
    if not _permitted(account, role=role, lock=lock):
        raise PermissionDenied('需要本店店存卡银行登记或核证授权')


@contextmanager
def lock_store_card_directory():
    """Keep the original store's directory lock through the tenant commit."""
    store = current_store()
    if store is None:
        raise ValueError('请从所属门店操作店存卡')
    with directory_transaction.atomic(using='default'):
        locked = Store.objects.select_for_update().filter(pk=store.pk, slug=store.slug,
                                                         database_alias=store.database_alias).first()
        if locked is None:
            raise ValueError('门店已变化，请重新核对')
        yield locked


def lock_bank_staff(*account_ids):
    # Use the same account → membership → role order as payroll before checking either grant.
    list(ClubAccount.objects.select_for_update().filter(pk__in=account_ids).order_by('pk').values_list('pk', flat=True))
    member_ids = list(AdminMembership.objects.select_for_update().filter(account_id__in=account_ids)
                      .order_by('account_id').values_list('pk', flat=True))
    role_ids = list(AdminRole.objects.filter(members__pk__in=member_ids).values_list('pk', flat=True))
    list(AdminRole.objects.select_for_update().filter(pk__in=role_ids).order_by('pk').values_list('pk', flat=True))


@contextmanager
def _bank_action(account, role, *, trade_no=None):
    _require_role(account, role)
    with lock_store_card_directory() as locked, store_context(locked), transaction.atomic():
        if trade_no is not None:
            entry = _bank_entry(trade_no)
            lock_bank_staff(account.pk, entry.recorded_by_id)
        _require_role(account, role, lock=True)
        yield locked


def _local(row, model):
    return isinstance(row, model) and not row._state.adding and row._state.db == current_database()


def _bank_entry(trade_no, *, lock=False):
    rows = StoreCardBankEntry.objects.filter(store_slug=current_store().slug,
                                             receipt_key=receipt_key(_original_number(trade_no)))
    entry = (rows.select_for_update() if lock else rows).first()
    if entry is None:
        raise ValueError('未找到本店银行原流水')
    return entry


def may_read_bank_entry(account, entry):
    return (current_store() is not None and _local(entry, StoreCardBankEntry)
            and entry.store_slug == current_store().slug
            and (_permitted(account, role=CARD_BANK_REGISTRAR) or _permitted(account, role=CARD_BANK_VERIFIER)))


def read_store_card_bank_entry(account, trade_no):
    if not (_permitted(account, role=CARD_BANK_REGISTRAR) or _permitted(account, role=CARD_BANK_VERIFIER)):
        raise PermissionDenied('需要本店店存卡银行登记或核证授权')
    return _bank_entry(trade_no)


def _check_buyer(boss_id, cycle):
    if not ClubAccount.objects.select_for_update().filter(
        pk=boss_id, business_cycle=cycle, account_type=ClubAccount.AccountType.BOSS,
        is_active=True, can_login=True, license_membership_active=True,
    ).exists():
        raise ValueError('老板在店周期已变化')


def require_no_bank_reversal_on_card(card_id):
    """Check all posted credits under the store lock also taken by reversal registration."""
    slug = current_store().slug
    if StoreCardBankEntry.objects.filter(
        store_slug=slug, settlement=StoreCardBankEntry.Settlement.REVERSED,
        reverses__store_slug=slug, reverses__cash_proof__credit__receipt__card_id=card_id,
    ).exists():
        raise ValueError('本卡有银行冲正待财务核对，暂不能续充')


def prepare_store_card_purchase(account, *, order_no, boss, product, product_version, expected_fen, card=None):
    """Record the original payable order without recording the cash or accepting a sale."""
    order_no = _original_number(order_no)
    if (not _local(boss, ClubAccount) or not _local(product, PrepaidCardProduct)
            or card is not None and not _local(card, BossCard)):
        raise ValueError('老板、卡档或原卡不属于本店')
    if (type(product_version) is not int or product_version <= 0
            or type(expected_fen) is not int or not 0 < expected_fen <= MAX_PAID_FEN):
        raise ValueError('原单卡档版本或金额无效')
    with _bank_action(account, CARD_BANK_VERIFIER) as store:
        if store.status != Store.Status.ACTIVE or getattr(settings, 'PREPAID_CARD_ENABLED', False) is not True:
            raise ValueError('店存卡发卡尚未开放')
        _check_buyer(boss.pk, boss.business_cycle)
        tier = _locked_tier(product.pk, product_version)
        if not tier.enabled or tier.review != PrepaidCardProduct.Review.APPROVED:
            raise ValueError('原单须使用已审核启用的卡档')
        if card is None and expected_fen != tier.opening_fen:
            raise ValueError('开卡原单金额与当前卡档不符')
        if card is not None and not BossCard.objects.select_for_update().filter(
            pk=card.pk, boss_id=boss.pk, product_id=tier.pk, status=BossCard.Status.ACTIVE,
        ).exists():
            raise ValueError('续充原卡不属于本店老板或原档')
        facts = dict(store_slug=store.slug, kind='OPENING' if card is None else 'RENEWAL',
                     boss_id=boss.pk, boss_cycle=boss.business_cycle, product_id=tier.pk, product_version=tier.version,
                     card_id=card.pk if card is not None else None, expected_fen=expected_fen,
                     created_by_id=account.pk, created_cycle=account.business_cycle)
        order = StoreCardPurchaseOrder.objects.filter(order_no=order_no).first()
        if order is not None:
            if order.order_no != order_no or any(getattr(order, key) != value for key, value in facts.items()):
                raise ValueError('原开卡或续充单已存在，内容不符')
            return order
        assert_new_activity_allowed(store)
        if card is not None:
            require_no_bank_reversal_on_card(card.pk)
        return StoreCardPurchaseOrder.objects.create(order_no=order_no, **facts)


def _upload_digest(upload):
    from users.provider_registration import validate_picture

    if not isinstance(upload, UploadedFile):
        raise ValueError('须上传本店银行原凭证')
    upload.seek(0)
    upload = validate_picture(upload)
    digest = hashlib.file_digest(upload, 'sha256').hexdigest()
    upload.seek(0)
    return upload, digest


def register_store_card_bank_entry(account, *, trade_no, recipient_ref, paid_fen, settled_at, proof_image,
                                   purchase_reference='', reverses_trade_no=None, currency='CNY'):
    """Record the original bank document. A reversal has its own channel number and document."""
    _require_role(account, CARD_BANK_REGISTRAR)
    trade_no = _original_number(trade_no)
    key = receipt_key(trade_no)
    if purchase_reference != '':
        purchase_reference = _original_number(purchase_reference)
        if reverses_trade_no is not None:
            raise ValueError('银行冲正须关联原到账流水')
    if currency != 'CNY' or not _source_ref(recipient_ref) or type(paid_fen) is not int or not 0 < paid_fen <= MAX_PAID_FEN:
        raise ValueError('银行收款方或实际人民币分无效')
    if not isinstance(settled_at, datetime) or timezone.is_naive(settled_at) or settled_at > timezone.now():
        raise ValueError('银行实际结算时间无效')
    upload, digest = _upload_digest(proof_image)
    with _bank_action(account, CARD_BANK_REGISTRAR) as store:
        original = None if reverses_trade_no is None else _bank_entry(reverses_trade_no, lock=True)
        if original and (original.reverses_id is not None or original.receipt_key == key
                         or original.recipient_ref != recipient_ref or original.settled_at > settled_at):
            raise ValueError('银行冲正与本店原到账不符')
        facts = dict(store_slug=store.slug, trade_no=trade_no, receipt_key=key, recipient_ref=recipient_ref,
                     purchase_reference=purchase_reference, currency=currency, paid_fen=paid_fen, settled_at=settled_at,
                     content_sha256=digest, recorded_by_id=account.pk,
                     recorded_cycle=account.business_cycle, reverses_id=original.pk if original else None,
                     settlement='REVERSED' if original else 'RECEIVED')
        prior = StoreCardBankEntry.objects.filter(receipt_key=key).first()
        if prior:
            if any(getattr(prior, field) != value for field, value in facts.items() if field != 'trade_no'):
                raise ValueError('银行原号已登记，金额、结算或凭证有变化')
            _check_original_image(prior)
            return prior
        if original:
            total = original.reversals.aggregate(total=Sum('paid_fen', default=0))['total']
            if total + paid_fen > original.paid_fen:
                raise ValueError('银行冲正累计超过原实际到账金额')
        else:
            _reject_wallet_reference(trade_no, key)
        entry = StoreCardBankEntry(**facts)
        entry.proof_image.save(upload.name, upload, save=False)
        try:
            entry.save(force_insert=True)
            _audit_bank(account, entry, 'register', before=None)
        except Exception:
            entry.proof_image.storage.delete(entry.proof_image.name)
            raise
        return entry


def _audit_bank(account, entry, action, *, before, proof=None):
    _audit(account, 'store-card-bank-entry', entry.pk, action=action, before=before,
           after={'version': entry.version, 'settlement': entry.settlement, 'paid_fen': entry.paid_fen,
                  'recorded_by': entry.recorded_by_id, 'recorded_cycle': entry.recorded_cycle,
                  'reverses_id': entry.reverses_id, 'proof_id': proof.pk if proof else None,
                  'proof_version': proof.version if proof else None,
                  'purchase_order_id': proof.purchase_order_id if proof else None})


def _check_pair(entry, verifier, *, lock=True):
    if entry.recorded_by_id == verifier.pk:
        raise PermissionDenied('银行登记和核证须由两名不同经办办理')
    registrar = ClubAccount.objects.filter(pk=entry.recorded_by_id, business_cycle=entry.recorded_cycle).first()
    _require_role(registrar, CARD_BANK_REGISTRAR, lock=lock)


def _confirm_bank_evidence(entry, account, *, expected_version, content_sha256, paid_fen, recipient_ref, settled_at):
    if (type(expected_version) is not int or expected_version != 1
            or (entry.content_sha256, entry.paid_fen, entry.recipient_ref, entry.settled_at)
            != (content_sha256, paid_fen, recipient_ref, settled_at) or type(paid_fen) is not int):
        raise ValueError('银行原凭证版本、金额或结算信息不符')
    _check_pair(entry, account)
    _check_original_image(entry)


def _purchase_facts(entry, order):
    return StoreCardCashFacts(entry.store_slug, entry.trade_no, entry.recipient_ref, entry.paid_fen, entry.settled_at,
                              order.boss_id, order.boss_cycle, order.kind, order.product_id, order.product_version,
                              order.card_id)


def verify_store_card_bank_entry(account, *, trade_no, order_no, expected_version, content_sha256,
                                 paid_fen, recipient_ref, settled_at):
    """A different authorized clerk matches one original bank entry to one original card order."""
    order_no = _original_number(order_no)
    trade_no = _original_number(trade_no)
    with _bank_action(account, CARD_BANK_VERIFIER, trade_no=trade_no) as store:
        entry = _bank_entry(trade_no, lock=True)
        if entry.settlement != StoreCardBankEntry.Settlement.RECEIVED or entry.reversals.exists():
            raise ValueError('银行到账已有冲正或待核，不可用于入账')
        _confirm_bank_evidence(entry, account, expected_version=expected_version, content_sha256=content_sha256,
                               paid_fen=paid_fen, recipient_ref=recipient_ref, settled_at=settled_at)
        if entry.purchase_reference != order_no:
            raise ValueError('银行原凭证上的用途单号与本店原单不符')
        order = StoreCardPurchaseOrder.objects.select_for_update().filter(store_slug=store.slug, order_no=order_no).first()
        if order is None or order.order_no != order_no or order.expected_fen != entry.paid_fen:
            raise ValueError('未找到金额相符的本店原开卡或续充单')
        facts = _purchase_facts(entry, order)
        _reject_wallet_reference(entry.trade_no, entry.receipt_key)
        _check_buyer(order.boss_id, order.boss_cycle)
        _locked_tier(order.product_id, order.product_version)
        proof = StoreCardCashProof.objects.select_for_update().filter(receipt_key=entry.receipt_key).first()
        if proof:
            if ((proof.bank_entry_id, proof.purchase_order_id, proof.verified_by_id, proof.verified_cycle)
                    != (entry.pk, order.pk, account.pk, account.business_cycle) or not _same_facts(proof, facts)
                    or proof.status != StoreCardCashProof.Status.VERIFIED):
                raise ValueError('银行原号已关联其他用途、版本或核证人')
            return proof
        if StoreCardCashProof.objects.filter(purchase_order=order).exists():
            raise ValueError('本店原开卡或续充单已有银行原款')
        if order.card_id is not None:
            require_no_bank_reversal_on_card(order.card_id)
        proof = StoreCardCashProof.objects.create(
            **asdict(facts), bank_entry=entry, purchase_order=order, receipt_key=entry.receipt_key,
            proof_image=entry.proof_image.name, content_sha256=entry.content_sha256, source_ref=entry.source_ref,
            registered_by_id=entry.recorded_by_id, registered_cycle=entry.recorded_cycle,
            status=StoreCardCashProof.Status.VERIFIED, version=2,
            verified_by=account, verified_cycle=account.business_cycle, verified_at=timezone.now(),
        )
        _audit_bank(account, entry, 'verify', before={'status': 'PENDING'}, proof=proof)
        return proof


def verify_store_card_bank_reversal(account, *, trade_no, expected_version, content_sha256, paid_fen,
                                    recipient_ref, settled_at):
    trade_no = _original_number(trade_no)
    with _bank_action(account, CARD_BANK_VERIFIER, trade_no=trade_no):
        entry = _bank_entry(trade_no, lock=True)
        if entry.settlement != StoreCardBankEntry.Settlement.REVERSED:
            raise ValueError('请选择银行原冲正流水')
        _confirm_bank_evidence(entry, account, expected_version=expected_version, content_sha256=content_sha256,
                               paid_fen=paid_fen, recipient_ref=recipient_ref, settled_at=settled_at)
        if entry.version == 2:
            if (entry.checked_by_id, entry.checked_cycle) != (account.pk, account.business_cycle):
                raise PermissionDenied('银行冲正已由其他经办核对')
            return entry
        original = _bank_entry(entry.reverses.trade_no, lock=True)
        proof = StoreCardCashProof.objects.select_for_update().filter(bank_entry=original).first()
        entry.version, entry.checked_by, entry.checked_cycle, entry.checked_at = (
            2, account, account.business_cycle, timezone.now(),
        )
        entry.save(update_fields=_CHECK_FIELDS)
        if proof and original.reversals.filter(version=2).aggregate(total=Sum('paid_fen'))['total'] == original.paid_fen:
            proof.status, proof.version = StoreCardCashProof.Status.REVERSED, proof.version + 1
            proof.reversal_ref = entry.source_ref
            proof.reversed_by, proof.reversed_cycle, proof.reversed_at = account, account.business_cycle, entry.checked_at
            proof.save(update_fields=['status', 'version', 'reversal_ref', 'reversed_by', 'reversed_cycle', 'reversed_at'])
        _audit_bank(account, entry, 'verify_reversal', before={'version': 1}, proof=proof)
        return entry


def require_verified_bank_source(proof, *, posting_actor=None, lock=True, historical=False):
    """Check original bank evidence, including for a committed credit with a later reversal."""
    if not proof.bank_entry_id or not proof.purchase_order_id:
        raise ValueError('实收回执尚未关联独立银行到账与本店原单')
    entry = _bank_entry(proof.trade_no, lock=lock)
    order = StoreCardPurchaseOrder.objects.filter(pk=proof.purchase_order_id, store_slug=entry.store_slug).first()
    if (entry.pk != proof.bank_entry_id or entry.settlement != StoreCardBankEntry.Settlement.RECEIVED
            or entry.currency != 'CNY' or not order
            or (not historical and entry.reversals.exists())
            or (order.order_no, order.expected_fen) != (entry.purchase_reference, entry.paid_fen)
            or not _same_facts(proof, _purchase_facts(entry, order)) or proof.source_ref != entry.source_ref
            or proof.content_sha256 != entry.content_sha256 or proof.proof_image.name != entry.proof_image.name
            or proof.registered_by_id != entry.recorded_by_id or proof.registered_cycle != entry.recorded_cycle
            or proof.verified_by_id == entry.recorded_by_id):
        raise ValueError('银行原款已冲正或与本店原单及核证不符')
    if posting_actor is not None:
        if (proof.verified_by_id, proof.verified_cycle) != (posting_actor.pk, posting_actor.business_cycle):
            raise PermissionDenied('须由本笔原款的授权核证经办入账')
        _require_role(posting_actor, CARD_BANK_VERIFIER, lock=lock)
        _check_pair(entry, posting_actor, lock=lock)
    _check_original_image(entry)
    return entry
