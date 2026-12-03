"""Short-lived media capabilities, issued only to the resource's current reader.

Signed URLs expire after 15 minutes and every read rechecks the record.
SA05 audition recordings also require the original buyer's current Bearer login.
"""
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.conf import settings
from django.core import signing
from django.db import DatabaseError, InterfaceError
from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.static import serve
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.tokens import account_for_claims
from console.permissions import get_account_permissions, is_console_account
from stores.context import current_store
from stores.media import media_root, store_slug, with_store_query

SALT = 'xa.private-media.v1'
MAX_AGE = 15 * 60
PRIVATE_FIELDS = {
    'users.voicerecording': ('audio',),
    'users.providerregistration': ('id_front', 'id_back', 'deposit_proof'),
    'wallet.providerreport': ('proof_image', 'entry_image', 'completion_image'),
    'wallet.providerreportimage': ('image',),
    'orders.orderparticipationsegment': ('entry_image', 'completion_image'),
    'orders.ordersegmentreportimage': ('image',),
    'orders.ordersegmentreportsubmission': ('entry_image', 'completion_image'),
    'orders.ordersegmentsubmissionimage': ('image',),
    'wallet.rechargerecord': ('proof_image',),
    'wallet.cashdeposittopup': ('proof_image',),
    'wallet.storecardcashproof': ('proof_image',),
    'wallet.storecardbankentry': ('proof_image',),
    'users.escortprofile': ('cheat_proof',),
    'chat.chatmessage': ('image',),
    'orders.orderroommessageimage': ('image',),
}
PUBLIC_PREFIXES = (
    'accounts/avatars/', 'customers/avatars/', 'escorts/avatars/',
    'escorts/videos/', 'escorts/voice_cards/', 'game_categories/', 'banners/', 'club-catalog/',
    'stores/logos/', 'platform/logos/',
)


def public_media_path(url):
    """Fail closed for unknown media folders, including encoded traversal."""
    path = unquote(urlsplit(str(url)).path)
    if path.startswith(settings.MEDIA_URL):
        path = path[len(settings.MEDIA_URL):]
    if '\\' in path or any(part in ('.', '..', '') for part in path.split('/')):
        return False
    return path.startswith(PUBLIC_PREFIXES)


def _may_read_application_voice(account, recording, proof):
    if any(type(proof.get(key)) is not int or proof[key] <= 0 for key in ('id', 'application_id', 'order_id')):
        return False
    voice = recording.submissions.filter(pk=proof['id'], application_id=proof['application_id'],
        application__order_id=proof['order_id'], owner_id=recording.owner_id).select_related(
        'application__order', 'owner__escort_profile__user').first()
    if voice is None:
        return False
    application, owner = voice.application, voice.owner
    if owner.pk == application.applicant_id:
        cycle = application.applicant_business_cycle
    elif owner.pk == application.partner_id:
        cycle = application.partner_business_cycle
    else:
        return False
    if account.account_type == ClubAccount.AccountType.PROVIDER:
        return account.pk == owner.pk
    if account.account_type == ClubAccount.AccountType.BOSS:
        if application.order.customer_account_id != account.pk:
            return False
    elif not is_console_account(account) or 'order:view' not in get_account_permissions(account):
        return False
    if application.status == 'SELECTED':
        return True
    if (application.status != 'PENDING' or owner.business_cycle != cycle
            or owner.account_type != ClubAccount.AccountType.PROVIDER or not owner.is_active
            or not owner.can_login or not owner.license_membership_active):
        return False
    profile = getattr(owner, 'escort_profile', None)
    if (not profile or not profile.user.is_active or not profile.is_verified
            or (settings.PROVIDER_WECHAT_GATE_ENABLED and profile.wechat_acceptance_error())):
        return False
    from orders.applications import ApplicationError, check_application_intake
    try:
        check_application_intake(application.order)
    except ApplicationError:
        return False
    from users.recruitment_eligibility import recruitment_acceptance_error
    return not recruitment_acceptance_error(owner)


def may_read(account, obj, *, application_voice=None):
    if not account or not account.is_active or not account.can_login:
        return False
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER):
        if not account.license_membership_active:
            return False
    label = obj._meta.label_lower
    if label == 'orders.orderroommessageimage':
        from orders.rooms import message_role
        role = message_role(obj.message.room.order, account)
        return role in ('BOSS', 'PROVIDER', 'STAFF') or (role == 'FORMER_PROVIDER' and obj.message.author_id == account.pk)
    if label == 'users.voicerecording':
        if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER) and not account.can_view:
            return False
        if application_voice is not None:
            return _may_read_application_voice(account, obj, application_voice)
        return account.account_type == ClubAccount.AccountType.PROVIDER and obj.owner_id == account.pk
    if label in ('orders.ordersegmentreportimage', 'orders.ordersegmentreportsubmission', 'orders.ordersegmentsubmissionimage'):
        if label == 'orders.ordersegmentreportimage':
            report = obj.report
            return account.account_type == ClubAccount.AccountType.PROVIDER and report.segment.provider_account_id == account.pk
        submission = obj.submission if label == 'orders.ordersegmentsubmissionimage' else obj
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            return submission.report.segment.provider_account_id == account.pk
        return is_console_account(account) and 'report:view' in get_account_permissions(account)
    if label == 'wallet.providerreportimage':
        obj = obj.report
        label = obj._meta.label_lower
    if label == 'orders.orderparticipationsegment':
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            return obj.provider_account_id == account.pk
        return is_console_account(account) and 'report:view' in get_account_permissions(account)
    if label == 'wallet.providerreport':
        if account.account_type == ClubAccount.AccountType.PROVIDER:
            if obj.provider_account_id == account.pk:
                return True
            if obj.provider_account_id is None:
                from club_accounts.models import LegacyAccountMap
                if LegacyAccountMap.objects.filter(account=account, legacy_user_id=obj.provider_id).exists():
                    return True
        # The console report list intentionally excludes drafts.
        if obj.status == 'DRAFT':
            return False
        permission = 'report:view'
    elif label == 'wallet.rechargerecord':
        permission = 'recharge:view'
    elif label == 'wallet.cashdeposittopup':
        permission = 'escort:deposit_topup'
    elif label == 'wallet.storecardcashproof':
        from wallet.store_card_cash_proof import may_read_cash_proof
        return may_read_cash_proof(account, obj)
    elif label == 'wallet.storecardbankentry':
        from wallet.store_card_bank import may_read_bank_entry
        return may_read_bank_entry(account, obj)
    elif label == 'users.escortprofile':
        if account.account_type == ClubAccount.AccountType.PROVIDER and obj.account_id == account.pk:
            return True
        permission = 'escort:view'
    elif label == 'users.providerregistration':
        permission = 'registration:view'
    elif label == 'chat.chatmessage':
        from chat.authorization import can_read_session
        return can_read_session(account, obj.session)
    else:
        return False
    return is_console_account(account) and permission in get_account_permissions(account)


def _fingerprint(field):
    return hashlib.sha256(field.name.encode('utf-8')).hexdigest()


def _ticket_matches_account(grant, account):
    """A link belongs to the identity and membership that received it."""
    if not account or grant.get('account') != account.pk or grant.get('account_type') != account.account_type:
        return False
    if account.account_type in (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER):
        return (account.license_membership_active and type(grant.get('business_cycle')) is int
                and grant['business_cycle'] == account.business_cycle)
    return True


def _may_read_grant(account, obj, grant):
    if 'application_voice' in grant:
        proof = grant['application_voice']
        if ('audition_candidate' in grant or obj._meta.label_lower != 'users.voicerecording'
                or not isinstance(proof, dict)):
            return False
        return may_read(account, obj, application_voice=proof)
    if 'audition_candidate' not in grant:
        return may_read(account, obj)
    if (obj._meta.label_lower != 'users.voicerecording' or not account or not account.is_active
            or not account.can_login or not account.license_membership_active):
        return False
    from orders.staff_auditions import can_listen
    return can_listen(account, obj, grant['audition_candidate'])


def _signed_url(request, grant):
    ticket = signing.dumps(grant, salt=SALT, compress=True)
    url = with_store_query(f'/api/media/private/{ticket}/')
    return request.build_absolute_uri(url) if hasattr(request, 'build_absolute_uri') else url


def _recheck_application_voice(request, obj, grant):
    """Recheck the original reader and verified recording after file I/O."""
    try:
        if isinstance(getattr(request, 'successful_authenticator', None), ClubAccountAuthentication):
            account = account_for_claims(request.auth)
        else:
            account = ClubAccount.objects.filter(pk=grant['account']).first()
        if not _ticket_matches_account(grant, account):
            return False
        current = type(obj).objects.filter(pk=obj.pk, owner_id=obj.owner_id, audio=obj.audio.name,
            request_fingerprint=obj.request_fingerprint, title=obj.title, size=obj.size,
            content_type=obj.content_type).first()
        return current is not None and _may_read_grant(account, current, grant)
    except TokenError:
        return False
    except (DatabaseError, InterfaceError) as exc:
        raise ClubAccountAuthenticationUnavailable() from exc


def private_media_url(request, field, *, audition_candidate=None, application_voice=None):
    if current_store() is None:
        return ''
    account = getattr(request, 'account', None)
    obj = field.instance
    label = obj._meta.label_lower
    if not account or not obj.pk or not field or field.field.name not in PRIVATE_FIELDS.get(label, ()):
        return ''
    grant = {
        'account': account.pk, 'account_type': account.account_type,
        'business_cycle': account.business_cycle if account.account_type in
            (ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER) else None,
        'model': label, 'pk': obj.pk,
        'field': field.field.name, 'file': _fingerprint(field),
        'store_slug': store_slug(),
        **({'audition_candidate': audition_candidate} if audition_candidate is not None else {}),
    }
    if application_voice is not None:
        grant['application_voice'] = {
            'id': application_voice.pk, 'application_id': application_voice.application_id,
            'order_id': application_voice.application.order_id,
        }
    if not _may_read_grant(account, obj, grant):
        return ''
    if application_voice is not None:
        from users.voice_availability import recording_available
        if not recording_available(obj, verify_content=True) or not _recheck_application_voice(request, obj, grant):
            return ''
    return _signed_url(request, grant)


class RenewPrivateMediaView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def post(self, request):
        """Reissue a capability after rechecking the current reader and file."""
        ticket = request.data.get('ticket', '')
        try:
            if not isinstance(ticket, str) or len(ticket) > 2048:
                raise Http404
            if current_store() is None:
                raise Http404
            # An expired signature identifies the file only; current API login,
            # account identity, ownership and permissions are required anew.
            grant = signing.loads(ticket, salt=SALT)
            if grant.get('store_slug') != store_slug():
                raise Http404
            if not _ticket_matches_account(grant, request.account):
                raise Http404
            if grant['field'] not in PRIVATE_FIELDS.get(grant['model'], ()):
                raise Http404
            obj = apps.get_model(grant['model']).objects.filter(pk=grant['pk']).first()
            if obj is None or not _may_read_grant(request.account, obj, grant):
                raise Http404
            field = getattr(obj, grant['field'])
            if not field or _fingerprint(field) != grant['file']:
                raise Http404
            if grant['model'] == 'users.voicerecording':
                from users.voice_availability import recording_available
                if not recording_available(obj, verify_content=True):
                    raise Http404
                if 'application_voice' in grant and not _recheck_application_voice(request, obj, grant):
                    raise Http404
            url = (private_media_url(request, field, audition_candidate=grant['audition_candidate'])
                   if 'audition_candidate' in grant else _signed_url(request, grant))
            return Response({'code': 0, 'data': {'url': url}})
        except (signing.BadSignature, KeyError, TypeError, ValueError, Http404):
            return Response({'code': 404, 'msg': '图片已变更或无查看权限，请刷新列表'}, status=404)


def _local_file(field):
    """Existing local storage only. Never serve outside MEDIA_ROOT via symlinks."""
    name = field.name
    if not name or '\\' in name or PurePosixPath(name).is_absolute() or '..' in name.split('/'):
        raise Http404
    root = media_root()
    path = Path(field.path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise Http404
    return path


@never_cache
@require_safe
def private_media(request, ticket):
    try:
        if current_store() is None:
            raise Http404
        grant = signing.loads(ticket, salt=SALT, max_age=MAX_AGE)
        if grant.get('store_slug') != store_slug():
            raise Http404
        label, field_name = grant['model'], grant['field']
        if field_name not in PRIVATE_FIELDS.get(label, ()):
            raise Http404
        audition_candidate = grant.get('audition_candidate')
        if 'audition_candidate' in grant:
            if type(audition_candidate) is not int or audition_candidate <= 0:
                raise Http404
            authenticated = ClubAccountAuthentication().authenticate(request)
            account = request.account if authenticated is not None else None
        else:
            account = ClubAccount.objects.filter(pk=grant['account']).first()
        obj = apps.get_model(label).objects.filter(pk=grant['pk']).first()
        if (obj is None or not _ticket_matches_account(grant, account)
                or not _may_read_grant(account, obj, grant)):
            raise Http404
        field = getattr(obj, field_name)
        if not field or _fingerprint(field) != grant['file']:
            raise Http404
        # Infer the media type from actual image bytes, never a user filename.
        handle = _local_file(field).open('rb')
        try:
            if label in ('orders.orderroommessageimage', 'wallet.storecardcashproof', 'wallet.storecardbankentry'):
                from orders.room_image_integrity import image_matches
                if not image_matches(handle, obj.content_sha256):
                    raise Http404
                handle.seek(0)
            if label == 'users.voicerecording':
                from users.voice_availability import recording_matches
                if not recording_matches(obj, handle, verify_content=True):
                    raise Http404
                if 'application_voice' in grant and not _recheck_application_voice(request, obj, grant):
                    raise Http404
                handle.seek(0)
                from .audio_ranges import audio_response
                response = audio_response(request, handle, obj.content_type)
                response['Cache-Control'] = 'private, no-store, max-age=0'
                response['Referrer-Policy'] = 'no-referrer'
                response['X-Content-Type-Options'] = 'nosniff'
                return response
            picture = Image.open(handle)
            content_type = Image.MIME.get(picture.format)
            if content_type not in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'):
                raise Http404
            handle.seek(0)
            from .catalog_images import DISPLAY_MAX_BYTES, compress_catalog_image
            # Bank evidence must match the digest used for financial review.
            if label != 'wallet.storecardbankentry' and field.size > DISPLAY_MAX_BYTES:
                display, _ = compress_catalog_image(handle)
                handle.close()
                handle = BytesIO(display)
                content_type = 'image/jpeg'
            response = FileResponse(handle, content_type=content_type)
        except Exception:
            handle.close()
            raise
    except ClubAccountAuthenticationUnavailable:
        response = HttpResponse(status=503)
    except (signing.BadSignature, KeyError, TypeError, ValueError, OSError,
            UnidentifiedImageError, Image.DecompressionBombError, Http404, AuthenticationFailed):
        response = HttpResponse(status=404)
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Referrer-Policy'] = 'no-referrer'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_safe
def public_media(request, path):
    if not public_media_path(path):
        raise Http404
    if path.startswith('platform/logos/'):
        root = Path(settings.MEDIA_ROOT).resolve() / 'platform'
        path = path[len('platform/'):]
    else:
        root = media_root()
    if not (root / path).resolve().is_relative_to(root):
        raise Http404
    return serve(request, path, document_root=root)
