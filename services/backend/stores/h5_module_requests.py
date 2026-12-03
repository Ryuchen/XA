"""Serialize the two store writes that share H5 request numbers."""

from contextlib import ExitStack, contextmanager

from django.db import DatabaseError, InterfaceError, transaction

from . import h5_contracts


@contextmanager
def lock_store(store, *, unavailable_error=None):
    # Acquire the control row before either operation starts its store transaction.
    with ExitStack() as stack:
        try:
            stack.enter_context(transaction.atomic(using='default'))
            locked = h5_contracts.platform_store(store.slug, lock=True)
        except (DatabaseError, InterfaceError) as exc:
            if unavailable_error is not None:
                raise unavailable_error() from exc
            raise
        if (locked.pk, locked.database_alias) != (store.pk, store.database_alias):
            raise h5_contracts.H5ContractError('请求与当前门店不一致', 403, 'H5_BRAND_STORE_MISMATCH')
        yield locked


def request_id_conflict():
    return h5_contracts.H5ContractError('请求编号已用于其他内容', 409, 'REQUEST_ID_CONFLICT')
