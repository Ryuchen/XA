"""Reserved platform-finance identities are not store roles or positions."""


ORDER_EXPORT_AUDIT_FINANCE = 'order_export_audit_finance'
ORDER_EXPORT_AUDIT_VIEW = 'order_export_audit:view'
CARD_BANK_REGISTRAR = 'store_card_bank_registrar'
CARD_BANK_REGISTER = 'store_card_cash:register'
CARD_BANK_VERIFIER = 'store_card_cash_verifier'
CARD_BANK_VERIFY = 'store_card_cash:verify'
CARD_BANK_ROLES = {CARD_BANK_REGISTRAR: CARD_BANK_REGISTER, CARD_BANK_VERIFIER: CARD_BANK_VERIFY}


def may_read_store_order_export_audit(account):
    from stores.context import current_database

    if (account is None or account.account_type != 'STAFF' or not account.is_active
            or not account.can_login or account._state.db != current_database()):
        return False
    membership = getattr(account, 'admin_membership', None)
    if not membership or not membership.is_active:
        return False
    return any(role.code == 'super_admin' or (
        role.code == ORDER_EXPORT_AUDIT_FINANCE and role.permissions == [ORDER_EXPORT_AUDIT_VIEW]
    ) for role in membership.roles.filter(is_active=True, code__in=['super_admin', ORDER_EXPORT_AUDIT_FINANCE]))


def is_store_finance(code, name):
    normalized = str(code or '').strip().casefold().replace('-', '_')
    label = str(name or '').strip().casefold()
    return normalized in {'finance', 'store_finance', 'storefinance'} or label in {
        '财务', '门店财务', '店内财务', '店铺财务', 'finance', 'store finance',
    }
