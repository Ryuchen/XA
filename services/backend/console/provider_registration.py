from django.conf import settings
from django.db import IntegrityError
from stores.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from identifiers.serializers import EntityNumberModelSerializer, EntityNumberListSerializer
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet

from club_accounts.models import ClubAccount, LegacyAccountMap
from common.compliance import (
    PROVIDER_DISPLAY_NAME, check_content, record_content_receipt,
)
from common.media import build_media_url
from console.mixins import EnvelopeViewSetMixin
from engagement.db_conflict import api_lock_conflict
from stores.closure import closure_refusal_response
from stores.context import current_store
from users.models import CustomUser, EscortLevel, EscortProfile, ProviderRegistration, RecruitmentAdmission
from users.provider_registration import decrypt_identity, recruitment_summary
from users.recruitment_readmission import lock_staff_reentry, staff_reentry_progress
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.cash_deposits import valid_cash_topup
from wallet.models import CashDepositTopup, Transaction, get_platform_wallet
from wallet.services import get_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units

from .recruitment_admission import PERMISSIONS as ADMISSION_PERMISSIONS
from .recruitment_admission import admission_response, prepare_admission, record_admission
from .permissions import get_account_permissions


class RegistrationAdminSerializer(EntityNumberModelSerializer):
    id_number_masked = serializers.SerializerMethodField()
    id_number = serializers.SerializerMethodField()
    id_front_url = serializers.SerializerMethodField()
    id_back_url = serializers.SerializerMethodField()
    deposit_proof_url = serializers.SerializerMethodField()
    reviewer_name = serializers.SerializerMethodField()
    level_name = serializers.CharField(source='level.name', default='')
    status_display = serializers.CharField(source='get_status_display')
    recruitment = serializers.SerializerMethodField()

    class Meta:
        model = ProviderRegistration
        fields = (
            'id', 'username', 'phone', 'real_name', 'display_name', 'id_number_masked', 'id_number',
            'id_front_url', 'id_back_url', 'deposit_proof_url', 'status', 'status_display',
            'deposit_mode', 'deposit_required', 'deposit_paid', 'revision', 'level', 'level_name', 'account',
            'review_note', 'reviewer_name', 'reviewed_at', 'submitted_at', 'recruitment',
        )

    def detail(self):
        return getattr(self.context.get('view'), 'action', None) == 'retrieve'

    def get_id_number_masked(self, obj):
        return '*' * 14 + obj.id_number_last4

    def get_id_number(self, obj):
        return decrypt_identity(obj.id_number_ciphertext) if self.detail() else ''

    def image(self, obj, field):
        return build_media_url(self.context.get('request'), getattr(obj, field)) if self.detail() else ''

    def get_id_front_url(self, obj):
        return self.image(obj, 'id_front')

    def get_id_back_url(self, obj):
        return self.image(obj, 'id_back')

    def get_deposit_proof_url(self, obj):
        return self.image(obj, 'deposit_proof')

    def get_reviewer_name(self, obj):
        return (obj.reviewer.nickname or obj.reviewer.username) if obj.reviewer_id else ''

    def get_recruitment(self, obj):
        return recruitment_summary(obj)


class RegistrationReviewInput(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    review_note = serializers.CharField(max_length=500, required=False, allow_blank=True, default='')


class RegistrationApproveInput(RegistrationReviewInput):
    level_id = serializers.PrimaryKeyRelatedField(queryset=EscortLevel.objects.filter(is_active=True))
    identity_confirmed = serializers.BooleanField()
    deposit_confirmed = serializers.BooleanField(default=False)
    deposit_paid = serializers.IntegerField(min_value=0, max_value=2_147_483_647, default=0)

    def validate(self, attrs):
        if not attrs['identity_confirmed']:
            raise serializers.ValidationError('请完成实名资料核对')
        return attrs


class RegistrationRejectInput(RegistrationReviewInput):
    review_note = serializers.CharField(max_length=500, allow_blank=False)


class RecruitmentAdmitInput(RegistrationApproveInput):
    level_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    assessment_result_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    client_request_id = serializers.CharField(max_length=64)


class RecruitmentReadmitInput(serializers.Serializer):
    reentry_application_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    revision = serializers.IntegerField(min_value=1, max_value=2147483647)
    assessment_result_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    client_request_id = serializers.CharField(max_length=64)


def _approval_response(request, row, admission=None):
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED and row.deposit_mode == 'CASH':
        # INITIAL receipts belong to the cycle created by this approval, even after a later re-entry.
        original_cycle = admission.business_cycle if admission else 1
        receipt = CashDepositTopup.objects.select_related('profile', 'platform_transaction__wallet__user').filter(
            source_registration=row, kind=CashDepositTopup.Kind.INITIAL,
            account_id=row.account_id, profile__account_id=row.account_id, operator_id=row.reviewer_id,
            amount=row.deposit_paid, paid_before=0, paid_tail_hundredths=0, target_snapshot=row.deposit_required,
            client_request_id=f'registration-{row.pk}', account_business_cycle=original_cycle,
        ).first()
        if (receipt is None or receipt.amount < receipt.target_snapshot
                or receipt.created_at < row.submitted_at
                or receipt.platform_transaction.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
                or not valid_cash_topup(receipt)):
            return Response({'code': 409, 'errorCode': 'REGISTRATION_DEPOSIT_REVIEW',
                             'msg': '入驻现金押金原凭证或流水待核对'}, status=409)
    request._request._business_audit_recorded = True
    if admission is not None:
        return admission_response(admission)
    return Response({'code': 0, 'data': {'id': row.pk, 'account_id': row.account_id, 'status': row.status}})


class ProviderRegistrationViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = RegistrationAdminSerializer
    default_perm = 'registration:view'
    required_perms = {
        'list': 'registration:view', 'retrieve': 'registration:view',
        'approve': ['registration:view', 'registration:audit'], 'reject': ['registration:view', 'registration:audit'],
        'admit': ADMISSION_PERMISSIONS, 'reentry': ('registration:view', 'recruitment:view'),
    }
    filterset_fields = ['status']
    search_fields = ['username', 'phone', 'real_name', 'display_name']
    ordering_fields = ['submitted_at', 'id']

    def get_queryset(self):
        queryset = ProviderRegistration.objects.select_related(
            'reviewer', 'level', 'account', 'recruitment_rule__position',
        ).order_by('-submitted_at', '-id')
        if self.action == 'list':
            status = (self.request.query_params.get('status') or '').strip()
            search = (self.request.query_params.get('search') or '').strip()
            if status:
                if status not in ProviderRegistration.Status.values:
                    raise serializers.ValidationError({'status': '无效的审核状态'})
                queryset = queryset.filter(status=status)
            if search:
                queryset = queryset.filter(Q(username__icontains=search) | Q(phone__icontains=search)
                                           | Q(real_name__icontains=search) | Q(display_name__icontains=search))
        return queryset

    def _review(self, request, input_class, *, approve, admit=False):
        serializer = input_class(data=request.data)
        if not serializer.is_valid():
            return Response({'code': 400, 'msg': '请检查审核信息', 'data': serializer.errors}, status=400)
        data = serializer.validated_data
        try:
            with transaction.atomic():
                paused = None
                if approve:
                    try:
                        admit_wallet_write()
                    except WalletBookWritePaused as exc:
                        paused = exc
                row = self.get_object()
                if paused is not None:
                    # The gate still holds its shared lock while we look up a committed approval.
                    if row.status != ProviderRegistration.Status.APPROVED:
                        raise paused
                else:
                    row = ProviderRegistration.objects.select_for_update().get(pk=row.pk)
                if approve and not admit and settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                    actor = ClubAccount.objects.filter(pk=request.account.pk, account_type=ClubAccount.AccountType.STAFF,
                        business_cycle=request.account.business_cycle).first()
                    if not set(self.required_perms['approve']).issubset(get_account_permissions(actor)):
                        raise PermissionDenied('本店审核权限已变化，请重新登录核对')
                attempt = None
                if admit:
                    attempt = prepare_admission(request, row, data)
                    if isinstance(attempt, RecruitmentAdmission):
                        return _approval_response(request, row, attempt)
                    level = EscortLevel.objects.filter(pk=data['level_id'], is_active=True).first()
                    if level is None:
                        return Response({'code': 409, 'msg': '录取档位已停用或不存在'}, status=409)
                    data['level_id'] = level
                if row.revision != data['revision']:
                    return Response({'code': 409, 'msg': '申请资料已更新，请重新打开后审核'}, status=409)
                if approve and row.recruitment_rule_id and not admit:
                    return Response({'code': 409, 'msg': '岗位申请须通过本店招聘考核和录取后开户'}, status=409)
                if row.status == 'APPROVED' and approve:
                    return _approval_response(request, row)
                if row.status != 'PENDING':
                    return Response({'code': 409, 'msg': '该申请已处理，请刷新列表'}, status=409)
                if approve:
                    if row.deposit_mode == 'CASH' and (not data['deposit_confirmed'] or data['deposit_paid'] < row.deposit_required):
                        return Response({'code': 400, 'msg': '请核实现金押金实际到账，金额不得低于应缴金额'}, status=400)
                    if row.deposit_mode == 'EARNINGS' and (data['deposit_paid'] != 0 or data['deposit_confirmed']):
                        return Response({'code': 400, 'msg': '单抵方式由后续净收益抵扣，本次不得登记现金押金'}, status=400)
                    if (ClubAccount.objects.filter(username__iexact=row.username).exists()
                            or CustomUser.objects.filter(username__iexact=row.username).exists()):
                        return Response({'code': 409, 'msg': '登录账号已被占用，请联系管理员处理账号冲突'}, status=409)
                    # Submission only checked PROVIDER_REGISTRATION_DISPLAY_NAME;
                    # approval must validate the profile name against the current rules.
                    display_name_result = check_content(PROVIDER_DISPLAY_NAME, row.display_name)
                    # The original APPROVED response above is a read-back, not a
                    # new account. Every genuinely new approval rechecks closure
                    # after the registration lock and all review validations.
                    denied = closure_refusal_response(current_store())
                    if denied is not None:
                        if denied.status_code == 409:
                            denied.data['msg'] = '本店处于闭店公示或待结清阶段，暂不能审核新建陪玩账号'
                        return denied
                    if attempt:
                        from club_accounts.license_quota import lock_category
                        lock_category(ClubAccount.AccountType.PROVIDER)
                        if ClubAccount.objects.filter(account_type=ClubAccount.AccountType.PROVIDER, phone=row.phone).exists():
                            return Response({'code': 409, 'msg': '该手机号已有本店陪玩账号，请核对开户或重入资料'}, status=409)
                    account = ClubAccount.objects.create(
                        username=row.username, password=row.password_hash, account_type='PROVIDER',
                        nickname=row.display_name, real_name=row.real_name, phone=row.phone,
                    )
                    user = CustomUser.objects.create(
                        username=row.username, password=row.password_hash, role='PROVIDER',
                        nickname=row.display_name, real_name=row.real_name, phone=row.phone,
                        boss_no=account.account_no,
                    )
                    LegacyAccountMap.objects.create(account=account, legacy_user_id=user.pk, legacy_role='PROVIDER')
                    wallet = get_wallet(user=user, account=account)
                    profile = EscortProfile.objects.create(
                        account=account, user=user, display_name=row.display_name, level=data['level_id'],
                        is_verified=True, deposit_mode=row.deposit_mode,
                        deposit_required=row.deposit_required, deposit_paid=data['deposit_paid'],
                        deposit_business_cycle=account.business_cycle if data['deposit_paid'] else None,
                        status='OFFLINE',
                    )
                    if display_name_result is not None:
                        record_content_receipt(
                            'escort_profile', profile.pk, PROVIDER_DISPLAY_NAME, display_name_result,
                            actor_account=request.account,
                        )
                    if row.deposit_mode == 'CASH':
                        # External cash goes directly to the store deposit pool;
                        # it is never a provider wallet recharge.
                        amount = data['deposit_paid']
                        platform = get_platform_wallet(for_update=True)
                        units = platform.coin_units_per_coin
                        if settings.WALLET_BOOK_WRITE_GATE_ENABLED and wallet.coin_units_per_coin != units:
                            transaction.set_rollback(True)
                            return Response({'code': 409, 'errorCode': 'REGISTRATION_DEPOSIT_REVIEW',
                                             'msg': '新钱包与门店押金钱包单位不一致，请先核对'}, status=409)
                        platform_amount = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
                        before = platform.balance
                        if before + platform_amount > coin_amount_limit(units):
                            transaction.set_rollback(True)
                            return Response({'code': 400, 'msg': '门店押金账户余额超过系统范围'}, status=400)
                        if units == COIN_HUNDREDTHS and wallet.coin_units_per_coin != units:
                            wallet.coin_units_per_coin = units
                            wallet.save(update_fields=['coin_units_per_coin'])
                        platform.balance += platform_amount
                        platform.save(update_fields=['balance'])
                        platform_tx = Transaction.objects.create(
                            wallet=platform, amount=platform_amount, coin_units_per_coin=units, tx_type='DEPOSIT_INCOME',
                            deposit_owner=account if units == COIN_HUNDREDTHS else None,
                            deposit_business_cycle=account.business_cycle if units == COIN_HUNDREDTHS else None,
                            balance_before=before, balance_after=platform.balance, operator_account=request.account,
                            remark=f'注册现金押金收款 #{row.pk}',
                        )
                        deposit_topup = CashDepositTopup.objects.create(profile=profile, account=account, operator=request.account,
                            account_business_cycle=account.business_cycle,
                            kind=CashDepositTopup.Kind.INITIAL, source_registration=row,
                            amount=amount, paid_before=0, paid_after=amount, target_snapshot=row.deposit_required,
                            reason='入驻审核核验现金押金', client_request_id=f'registration-{row.pk}',
                            platform_transaction=platform_tx)
                        from site_messages.deposit_event_notice import record_topup
                        record_topup(deposit_topup)
                    row.account = account
                    row.level = data['level_id']
                    row.deposit_paid = data['deposit_paid']
                    row.status = 'APPROVED'
                else:
                    row.status = 'REJECTED'
                row.review_note = data['review_note']
                row.reviewer = request.account
                row.reviewed_at = attempt.at if attempt else timezone.now()
                row.save()
                if attempt:
                    return record_admission(request, row, row.account, attempt)
        except IntegrityError:
            return Response({'code': 409, 'msg': '申请或账号已被其他操作处理，请刷新后重试'}, status=409)
        return Response({'code': 0, 'data': {'id': row.pk, 'account_id': row.account_id, 'status': row.status}})

    @action(detail=True, methods=['post'])
    @api_lock_conflict
    def approve(self, request, pk=None):
        return self._review(request, RegistrationApproveInput, approve=True)

    @action(detail=True, methods=['post'])
    @api_lock_conflict
    def admit(self, request, pk=None):
        if isinstance(request.data, dict) and 'reentry_application_id' in request.data:
            return self._readmit(request)
        return self._review(request, RecruitmentAdmitInput, approve=True, admit=True)

    def _readmit(self, request):
        serializer = RecruitmentReadmitInput(data=request.data)
        if set(request.data) != set(serializer.fields):
            raise serializers.ValidationError('请填写本期重入申请、资料版、考核记录和录取请求编号')
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        original_id = self.get_object().pk
        try:
            with transaction.atomic():
                application, account, actor = lock_staff_reentry(request, original_id, data['reentry_application_id'],
                                                                ADMISSION_PERMISSIONS)
                profile = EscortProfile.objects.select_for_update().filter(account=account).first()
                attempt = prepare_admission(request, application, data, actor=actor)
                if isinstance(attempt, RecruitmentAdmission):
                    return admission_response(attempt)
                denied = closure_refusal_response(current_store())
                if denied is not None:
                    return denied
                if profile is None:
                    return Response({'code': 409, 'msg': '原陪玩资料待核对'}, status=409)
                if profile.status != EscortProfile.Status.OFFLINE:
                    profile.status = EscortProfile.Status.OFFLINE
                    profile.save(update_fields=['status'])
                return record_admission(request, application, account, attempt)
        except IntegrityError:
            return Response({'code': 409, 'msg': '本期录取已变化，请查询当前进度'}, status=409)

    @action(detail=True, methods=['get'])
    def reentry(self, request, pk=None):
        return staff_reentry_progress(request, self.get_object().pk)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        return self._review(request, RegistrationRejectInput, approve=False)
