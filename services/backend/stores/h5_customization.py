"""Signed H5 project terms, verified offline receipts, and version-specific delivery facts."""

import re
from datetime import date
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import h5_contracts as h5
from .models import (StoreH5Contract, StoreH5ContractRequest, StoreH5CustomizationEvent,
                     StoreH5CustomizationProject, StoreH5PaymentReceipt)
from .platform_accounts import _locked_actor


Kind = StoreH5CustomizationEvent.Kind
PROOF_FIELDS = {'evidence_ref', 'evidence_sha256'}
PROOF_KINDS = (Kind.APPROVED, Kind.ACCEPTED)
SURFACE = 'BOSS_H5_HOME_LAYOUT'


def _conflict(message, code):
    return h5.H5ContractError(message, 409, code)


def _text(value, label, maximum):
    if isinstance(value, str):
        value = value.strip()
        if 0 < len(value) <= maximum and value.isprintable() and '<' not in value and '>' not in value:
            return value
    raise h5.H5ContractError(f'请填写有效的{label}')


def _version(value, *, initial=False):
    if type(value) is not int or not (0 if initial else 1) <= value <= 2 ** 31 - 1:
        raise h5.H5ContractError('版本号无效')
    return value


def _uuid(value):
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise h5.H5ContractError('凭证编号无效') from exc


def _date(value):
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.year >= 1000:
                return parsed
    raise h5.H5ContractError('请填写有效的合同交付日期')


def _observed_at(value, *, not_before=None):
    occurred = h5._instant(value)
    if occurred > timezone.now() or (not_before is not None and occurred < not_before):
        raise h5.H5ContractError('事实发生时间与已核对的前序记录或当前时间不符')
    return occurred


def _terms(project):
    return {
        'id': str(project.pk), 'store_slug': project.store.slug, 'surface': SURFACE,
        'contract_number': project.contract_number, 'contract_version': project.contract_version,
        'scope': project.scope, 'currency': 'CNY', 'amount_due_fen': project.amount_due_fen,
        'delivery_due_on': project.delivery_due_on.isoformat(), 'quoted_by_id': str(project.quoted_by_id),
        'created_at': project.created_at.isoformat(),
    }


def _fact(event):
    result = {
        'id': str(event.pk), 'project_id': str(event.project_id), 'kind': event.kind, 'version': event.version,
        'basis_id': str(event.basis_id) if event.basis_id else None, 'actor_id': str(event.actor_id),
        'occurred_at': event.occurred_at.isoformat(), 'recorded_at': event.created_at.isoformat(),
    }
    if event.kind == Kind.PUBLISHED:
        delivery = event.basis.basis
        result.update(delivery_id=str(delivery.pk), artifact_ref=delivery.reference, artifact_sha256=delivery.sha256)
    elif event.kind == Kind.DELIVERED:
        result.update(artifact_ref=event.reference, artifact_sha256=event.sha256)
    else:
        result.update(evidence_ref=event.reference, evidence_sha256=event.sha256)
    return result


def _project(store, project_id):
    row = StoreH5CustomizationProject.objects.select_for_update().filter(store=store, pk=project_id).first()
    if row is None:
        raise h5.H5ContractError('本店定制项目不存在', 404, 'H5_CUSTOMIZATION_NOT_FOUND')
    return row


def _latest(project, kind):
    return project.events.filter(kind=kind).order_by('-version').first()


def _proof_match(reference, digest):
    return Q(reference__iexact=reference) | Q(sha256=digest)


def _payment_match(reference, digest):
    return Q(evidence_ref__iexact=reference) | Q(evidence_sha256=digest)


def _attestation(data):
    digest, ref = h5._proof(data)
    if (StoreH5CustomizationEvent.objects.filter(kind__in=PROOF_KINDS).filter(_proof_match(ref, digest)).exists()
            or StoreH5PaymentReceipt.objects.filter(_payment_match(ref, digest)).exists()):
        raise _conflict('该凭证已登记，请核对本项目应使用的原件', 'H5_CUSTOMIZATION_EVIDENCE_CONFLICT')
    return {'reference': ref, 'sha256': digest}


def _recorded_proof(event):
    try:
        h5._proof({'evidence_ref': event.reference, 'evidence_sha256': event.sha256})
    except h5.H5ContractError as exc:
        raise _conflict('无法核对原审批或验收凭证', 'H5_CUSTOMIZATION_PROOF_UNAVAILABLE') from exc
    if StoreH5PaymentReceipt.objects.filter(_payment_match(event.reference, event.sha256)).exists():
        raise _conflict('收款凭证不能用作审批或验收凭证', 'H5_CUSTOMIZATION_EVIDENCE_CONFLICT')


def _approval(project):
    approval = _latest(project, Kind.APPROVED)
    if approval is None:
        raise _conflict('请先核对本项目已签合同并登记审批', 'H5_CUSTOMIZATION_APPROVAL_REQUIRED')
    _recorded_proof(approval)
    return approval


def _delivery(project, approval, version):
    delivery = _latest(project, Kind.DELIVERED)
    if delivery is None:
        raise _conflict('请先登记本项目交付版本', 'H5_CUSTOMIZATION_DELIVERY_REQUIRED')
    if delivery.version != version or delivery.basis_id != approval.pk:
        raise _conflict('交付版本或合同审批记录已变化', 'H5_CUSTOMIZATION_VERSION_CONFLICT')
    return delivery


def record_quote(token, store_slug, data):
    key = h5._require_fields(data, {'contract_number', 'contract_version', 'scope', 'amount_due_fen', 'delivery_due_on'})
    terms = {
        'contract_number': _text(data['contract_number'], '项目合同编号', 80),
        'contract_version': _version(data['contract_version']), 'scope': _text(data['scope'], '项目合同范围', 1000),
        'amount_due_fen': h5._fen(data['amount_due_fen']), 'delivery_due_on': _date(data['delivery_due_on']),
    }
    signature = h5._fingerprint('customization.quote', {**terms, 'delivery_due_on': terms['delivery_due_on'].isoformat()})

    with transaction.atomic(using='default'):
        actor = _locked_actor(token)
        store = h5.platform_store(store_slug, lock=True)
        previous = h5._existing_request(store, key, signature)
        if previous is not None:
            return h5._request_data(store, key, previous), False
        number = terms['contract_number']
        if StoreH5Contract.objects.filter(store=store, contract_number__iexact=number).exists():
            raise _conflict('请提供独立的定制项目合同编号', 'H5_CUSTOMIZATION_SEPARATE_CONTRACT_REQUIRED')
        if StoreH5CustomizationProject.objects.filter(store=store, contract_number__iexact=number,
                                                       contract_version=terms['contract_version']).exists():
            raise _conflict('本店项目合同编号和版本已登记', 'H5_CUSTOMIZATION_ALREADY_QUOTED')
        project = StoreH5CustomizationProject.objects.create(store=store, quoted_by=actor, **terms)
        payload = _terms(project)
        h5._audit(actor, store, 'customization_quoted', project, {
            'client_request_id': key, 'amount_due_fen': project.amount_due_fen, 'delivery_due_on': payload['delivery_due_on'],
        })
        return h5._save_result(store, key, signature, actor, {'project': payload}), True


def _approve(project, actor, data):
    if _latest(project, Kind.APPROVED) is not None:
        raise _conflict('本项目合同已审批', 'H5_CUSTOMIZATION_ALREADY_APPROVED')
    return project.events.create(kind=Kind.APPROVED, version=0, actor=actor,
        occurred_at=_observed_at(data['signed_at']), **_attestation(data))


def _deliver(project, actor, data):
    approval = _approval(project)
    version = _version(data['version'])
    latest = _latest(project, Kind.DELIVERED)
    if version != (latest.version if latest else 0) + 1:
        raise _conflict('请按当前交付版本登记下一版', 'H5_CUSTOMIZATION_VERSION_CONFLICT')
    digest, ref = h5._proof({'evidence_ref': data['artifact_ref'], 'evidence_sha256': data['artifact_sha256']})
    return project.events.create(kind=Kind.DELIVERED, version=version, basis=approval, actor=actor, reference=ref,
        sha256=digest, occurred_at=_observed_at(data['delivered_at'], not_before=approval.occurred_at))


def _accept(project, actor, data):
    version = _version(data['version'])
    approval = _approval(project)
    delivery = _delivery(project, approval, version)
    digest = data['artifact_sha256']
    if _uuid(data['delivery_id']) != delivery.pk or not isinstance(digest, str) or digest.lower() != delivery.sha256:
        raise _conflict('验收证据须对应本项目当前交付原件', 'H5_CUSTOMIZATION_DELIVERY_MISMATCH')
    if project.events.filter(kind=Kind.ACCEPTED, version=version).exists():
        raise _conflict('该交付版本已验收', 'H5_CUSTOMIZATION_ALREADY_ACCEPTED')
    return project.events.create(kind=Kind.ACCEPTED, version=version, basis=delivery, actor=actor,
        occurred_at=_observed_at(data['accepted_at'], not_before=delivery.occurred_at), **_attestation(data))


def _publish(project, actor, data):
    version = _version(data['version'])
    expected = _version(data['expected_published_version'], initial=True)
    approval = _approval(project)
    delivery = _delivery(project, approval, version)
    current = _latest(project, Kind.PUBLISHED)
    if expected != (current.version if current else 0) or version <= expected:
        raise _conflict('已发布版本已变化，请刷新后核对', 'H5_CUSTOMIZATION_VERSION_CONFLICT')
    acceptance = project.events.filter(kind=Kind.ACCEPTED, version=version, basis=delivery,
                                       pk=_uuid(data['acceptance_id'])).first()
    if acceptance is None:
        raise _conflict('请先核对本项目该版本的验收凭证', 'H5_CUSTOMIZATION_ACCEPTANCE_REQUIRED')
    _recorded_proof(acceptance)
    if not project.store.is_active or h5.entitlement_for_store(project.store)['can_customize'] is not True:
        raise h5.H5ContractError('本店 H5 定制发布授权未生效', 403, 'H5_CUSTOMIZATION_NOT_ALLOWED')
    return project.events.create(kind=Kind.PUBLISHED, version=version, basis=acceptance, actor=actor,
                                 occurred_at=timezone.now())


def _verify_payment(project, actor, key, data):
    _approval(project)
    amount = h5._fen(data['amount_fen'])
    received_at = _observed_at(data['received_at'])
    digest, ref = h5._proof(data)
    original = StoreH5PaymentReceipt.objects.select_for_update().filter(_payment_match(ref, digest)).first()
    if original is not None:
        if (original.project_id, original.amount_fen, original.received_at, original.evidence_ref,
                original.evidence_sha256) == (project.pk, amount, received_at, ref, digest):
            prior = StoreH5ContractRequest.objects.filter(store=project.store,
                client_request_id=original.client_request_id.lower()).first()
            if prior is not None and prior.result.get('project_id') == str(project.pk):
                return prior.result, False
        raise _conflict('该原收款凭证已登记，请核对原记录', 'H5_PAYMENT_EVIDENCE_CONFLICT')
    if StoreH5CustomizationEvent.objects.filter(kind__in=PROOF_KINDS).filter(_proof_match(ref, digest)).exists():
        raise _conflict('审批或验收凭证不能用作收款凭证', 'H5_CUSTOMIZATION_EVIDENCE_CONFLICT')
    total = sum(project.payments.select_for_update().order_by('pk').values_list('amount_fen', flat=True)) + amount
    if total > project.amount_due_fen:
        raise _conflict('累计核验实收不能超过项目合同价', 'H5_CONTRACT_AMOUNT_EXCEEDED')
    receipt = StoreH5PaymentReceipt.objects.create(project=project, client_request_id=key, amount_fen=amount,
        received_at=received_at, evidence_ref=ref, evidence_sha256=digest, verified_by=actor, verified_at=timezone.now())
    h5._audit(actor, project.store, 'customization_payment_verified', receipt, {
        'project_id': str(project.pk), 'client_request_id': key, 'amount_fen': amount,
        'amount_received_fen': total, 'evidence_sha256': digest,
    })
    return {'project_id': str(project.pk), 'receipt': h5._receipt_data(receipt), 'amount_received_fen': total}, True


ACTIONS = {
    'approve': ({'signed_at'} | PROOF_FIELDS, _approve),
    'deliver': ({'version', 'artifact_ref', 'artifact_sha256', 'delivered_at'}, _deliver),
    'accept': ({'version', 'delivery_id', 'artifact_sha256', 'accepted_at'} | PROOF_FIELDS, _accept),
    'publish': ({'version', 'expected_published_version', 'acceptance_id'}, _publish),
    'receipts': ({'amount_fen', 'received_at'} | PROOF_FIELDS, None),
}


def record_action(token, store_slug, project_id, action, data):
    if action not in ACTIONS:
        raise h5.H5ContractError('定制项目操作不存在', 404, 'H5_CUSTOMIZATION_ACTION_NOT_FOUND')
    fields, handler = ACTIONS[action]
    key = h5._require_fields(data, fields)
    signature = h5._fingerprint(f'customization.{action}', [str(project_id), {field: data[field] for field in fields}])
    with transaction.atomic(using='default'):
        actor = _locked_actor(token)
        store = h5.platform_store(store_slug, lock=True)
        project = _project(store, project_id)
        previous = h5._existing_request(store, key, signature)
        if previous is not None:
            return h5._request_data(store, key, previous), False
        if action == 'receipts':
            result, created = _verify_payment(project, actor, key, data)
        else:
            event = handler(project, actor, data)
            result, created = {'project_id': str(project.pk), 'event': _fact(event)}, True
            h5._audit(actor, store, 'customization_' + event.kind.lower(), event, {
                'project_id': str(project.pk), 'client_request_id': key, 'version': event.version,
                'basis_id': result['event']['basis_id'], 'evidence_sha256': event.sha256,
            })
        return h5._save_result(store, key, signature, actor, result), created


def read_project(store_slug, project_id):
    store = h5.platform_store(store_slug)
    with transaction.atomic(using='default'):
        project = _project(store, project_id)
        payments = list(project.payments.order_by('verified_at', 'pk'))
        totals = sum(row.amount_fen for row in payments)
        events = list(project.events.select_related('basis__basis').order_by('created_at', 'pk'))
        published = [event for event in events if event.kind == Kind.PUBLISHED]
        latest = max(published, key=lambda event: event.version) if published else None
        return {
            'project': {**_terms(project), 'amount_received_fen': totals,
                        'amount_remaining_fen': project.amount_due_fen - totals},
            'receipts': [h5._receipt_data(row) for row in payments], 'events': [_fact(event) for event in events],
            'current_publication': _fact(latest) if latest is not None else None,
        }
