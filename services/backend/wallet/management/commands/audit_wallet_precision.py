"""Project a bounded page of existing wallet records into coin hundredths."""

import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Q, Sum
from django.db.models.functions import Abs

from club_accounts.models import ClubAccount
from engagement.models import PointFundingLot
from stores.context import StoreNotFound, StoreUnavailable, resolve_store, store_context
from wallet.models import Transaction, Wallet
from wallet.money import legacy_coin_units_to_hundredths


WALLET_AMOUNTS = ('balance', 'frozen_amount', 'total_recharge', 'total_gift')


def page_info(rows, has_more):
    return {
        'scanned': len(rows),
        'has_more': has_more,
        'next_after_id': rows[-1]['id'] if rows else None,
    }


class Command(BaseCommand):
    help = '按门店分批只读核对钱包余额、资金批次与流水并折算为店币百分位。'

    def add_arguments(self, parser):
        parser.add_argument('--store', required=True, help='单个门店的 slug')
        parser.add_argument('--limit', type=int, default=500, help='每批每张表最多检查行数（1–5000）')
        parser.add_argument('--wallet-after-id', type=int, default=0)
        parser.add_argument('--transaction-after-id', type=int, default=0)
        parser.add_argument('--include-review-ids', action='store_true', help='在受控环境输出待复核记录 ID')

    def handle(self, *args, **options):
        limit = options['limit']
        wallet_after_id = options['wallet_after_id']
        transaction_after_id = options['transaction_after_id']
        if not 1 <= limit <= 5000 or min(wallet_after_id, transaction_after_id) < 0:
            raise CommandError('limit 须为 1–5000，游标须不小于 0')
        try:
            store = resolve_store(options['store'], require_active=False, publish_snapshot=False)
        except (StoreNotFound, StoreUnavailable) as exc:
            raise CommandError(str(exc)) from exc

        reasons = Counter()
        review = []

        def flag(kind, row, reason):
            reasons[reason] += 1
            if options['include_review_ids']:
                review.append({'kind': kind, 'id': row['id'], 'reason': reason})

        with store_context(store):
            wallet_page = list(Wallet.objects.filter(pk__gt=wallet_after_id).order_by('pk').values(
                'id', 'account_id', 'account__account_type', *WALLET_AMOUNTS)[:limit + 1])
            wallet_rows = wallet_page[:limit]
            customer_rows = [row for row in wallet_rows
                             if row['account__account_type'] == ClubAccount.AccountType.BOSS]
            batch_totals = PointFundingLot.objects.filter(
                account_id__in=[row['account_id'] for row in customer_rows],
            ).order_by().values('account_id').annotate(
                balance=Sum('remaining'),
                known_gift=Sum('gift_remaining', default=0),
                unknown_gift=Count('pk', filter=Q(kind=PointFundingLot.Kind.RECHARGE,
                                                  remaining__gt=0, gift_remaining__isnull=True)),
            )
            by_account = {row['account_id']: row for row in batch_totals}
            for row in customer_rows:
                batch = by_account.get(row['account_id'])
                if batch is None and row['balance']:
                    flag('WALLET', row, 'MISSING_FUNDING_LOTS')
                if batch is not None and row['balance'] != batch['balance']:
                    flag('WALLET', row, 'FUNDING_LOT_BALANCE')

            transaction_page = list(Transaction.objects.filter(pk__gt=transaction_after_id).order_by('pk').values(
                'id', 'wallet_id', 'status', 'amount', 'balance_before', 'balance_after',
                'reversal_of_id', 'reversal_of__wallet_id', 'reversal_of__status', 'reversal_of__amount',
            )[:limit + 1])
            transaction_rows = transaction_page[:limit]
            reversal_sources = {row['reversal_of_id'] for row in transaction_rows
                                if row['status'] == Transaction.Status.SUCCESS and row['reversal_of_id'] is not None}
            reversal_totals = dict(Transaction.objects.filter(
                status=Transaction.Status.SUCCESS, reversal_of_id__in=reversal_sources,
            ).order_by().values('reversal_of_id').annotate(total=Sum(Abs('amount'))).values_list('reversal_of_id', 'total'))

        wallet_report = page_info(wallet_rows, len(wallet_page) > limit)
        wallet_report.update({f'{field}_coin_hundredths': legacy_coin_units_to_hundredths(
            sum(row[field] for row in wallet_rows)) for field in WALLET_AMOUNTS})
        wallet_report.update({
            'customer_wallets_with_funding_lots': len(by_account),
            'unlinked_wallets': sum(row['account_id'] is None for row in wallet_rows),
            'known_mixed_gift_coin_hundredths': legacy_coin_units_to_hundredths(
                sum(row['known_gift'] for row in by_account.values())),
            'unknown_mixed_gift_lots': sum(row['unknown_gift'] for row in by_account.values()),
        })

        inflow = outflow = success = 0
        for row in transaction_rows:
            if row['status'] != Transaction.Status.SUCCESS:
                continue
            amount = row['amount']
            success += 1
            inflow += max(amount, 0)
            outflow -= min(amount, 0)
            if row['balance_before'] + amount != row['balance_after']:
                flag('TRANSACTION', row, 'BALANCE_DELTA')
            source_id = row['reversal_of_id']
            if source_id is None:
                continue
            if (
                row['wallet_id'] != row['reversal_of__wallet_id']
                or row['reversal_of__status'] != Transaction.Status.SUCCESS
                or amount * row['reversal_of__amount'] >= 0
                or abs(amount) > abs(row['reversal_of__amount'])
            ):
                flag('TRANSACTION', row, 'REVERSAL_SOURCE')
            total_reversed = reversal_totals.get(source_id)
            if total_reversed is None:
                flag('TRANSACTION', row, 'REVERSAL_TOTAL_UNAVAILABLE')
            elif total_reversed > abs(row['reversal_of__amount']):
                flag('TRANSACTION', row, 'REVERSAL_TOTAL')

        transaction_report = page_info(transaction_rows, len(transaction_page) > limit)
        transaction_report.update({
            'success_count': success,
            'success_inflow_coin_hundredths': legacy_coin_units_to_hundredths(inflow),
            'success_outflow_coin_hundredths': legacy_coin_units_to_hundredths(outflow),
            'success_net_coin_hundredths': legacy_coin_units_to_hundredths(inflow - outflow),
        })
        result = {
            'notice': '两组游标独立，逐批只读，不具备一致性快照。待复核原因可能重叠。',
            'store': store.slug,
            'source_unit': 'COIN_TENTHS',
            'wallets': wallet_report,
            'transactions': transaction_report,
            'review_reasons': dict(reasons),
        }
        if options['include_review_ids']:
            result['review'] = review
        self.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True))
