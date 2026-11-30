"""Game/category -> operator profile -> provider skills -> boss selection contracts."""
from django.test import override_settings
from rest_framework.test import APITestCase
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from console.permissions import ALL_PERMISSIONS
from console.serializers import AdminCreateEscortSerializer
from orders.models import GameCategory, ServiceFavorite
from orders.tests.factories import make_console_user, make_provider, make_user, make_service, make_service_category
from users.models import EscortLevel, EscortProfile, ProviderQualification
from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class CatalogLinkTests(APITestCase):
    def setUp(self):
        self.staff = make_console_user(ALL_PERMISSIONS)
        self.provider = make_provider()
        self.boss = make_user()
        self.accounts = {}
        for user in (self.staff, self.provider, self.boss):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            self.accounts[user.pk] = account
        self.profile = self.provider.escort_profile
        self.profile.account = self.accounts[self.provider.pk]
        self.profile.deposit_mode = 'EARNINGS'
        self.profile.save()
        membership = self.staff.admin_membership
        membership.account = self.accounts[self.staff.pk]
        membership.save()
        self.game = GameCategory.objects.create(name='三角洲行动', sort_order=5)
        self.other_game = GameCategory.objects.create(name='王者荣耀', sort_order=1)
        self.category = make_service_category()
        self.service = make_service(game_category=self.game, service_category=self.category, price_unit='小时')
        self.login(self.staff)

    def login(self, user):
        token, _ = issue_account_tokens(self.accounts[user.pk])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def test_admin_skills_link_games_and_are_visible_on_both_clients(self):
        result = self.client.patch(f'/api/admin/escorts/{self.profile.pk}/', {
            'service_items': [self.service.pk], 'game_categories': [],
        }, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(result.data['data']['game_categories'], [self.game.pk])
        self.login(self.provider)
        self.assertEqual(self.client.get('/api/users/escorts/me/').data['data']['service_item_ids'], [self.service.pk])
        self.login(self.boss)
        result = self.client.get('/api/users/escorts/', {'game_category': self.game.pk, 'directory': 1})
        self.assertEqual(result.data['data'][0]['game_category_names'], [self.game.name])
        self.assertEqual(len(self.client.get('/api/users/escorts/', {'service_item': self.service.pk}).data['data']), 1)

    def test_multipart_empty_arrays_clear_existing_relations(self):
        self.profile.service_items.add(self.service)
        self.profile.game_categories.add(self.game)
        result = self.client.patch(f'/api/admin/escorts/{self.profile.pk}/', {
            'service_items': '[]', 'game_categories': '[]', 'bio': '保留其他资料',
        }, format='multipart')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertFalse(self.profile.service_items.exists())
        self.assertFalse(self.profile.game_categories.exists())

    def test_invalid_new_skills_do_not_partially_update_profile(self):
        gift = make_service(game_category=self.game, service_category=make_service_category(is_gift=True))
        addon = make_service(game_category=self.game, is_addon=True)
        for item in (gift, addon):
            result = self.client.patch(f'/api/admin/escorts/{self.profile.pk}/', {
                'display_name': '不得写入', 'service_items': [item.pk],
            }, format='json')
            self.assertEqual(result.status_code, 400)
        self.profile.refresh_from_db()
        self.assertNotEqual(self.profile.display_name, '不得写入')

    def test_create_normalizes_games_and_rejects_disabled_service(self):
        serializer = AdminCreateEscortSerializer(data={'username': 'new-provider', 'password': 'test-password',
            'phone': '13800138000', 'display_name': '新陪玩', 'service_items': [self.service.pk]})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['game_categories'], [self.game])
        self.game.is_active = False
        self.game.save()
        serializer = AdminCreateEscortSerializer(data={'username': 'new-provider', 'password': 'test-password',
            'phone': '13800138000', 'display_name': '新陪玩', 'service_items': [self.service.pk]})
        self.assertFalse(serializer.is_valid())

    def test_disabled_parent_hides_catalog_detail_and_skills_but_marks_favorites_unavailable(self):
        self.profile.service_items.add(self.service)
        ServiceFavorite.objects.create(user=self.boss, account=self.accounts[self.boss.pk], service=self.service)
        for parent in (self.game, self.category):
            path = ('game-categories' if parent == self.game else 'service-categories')
            self.login(self.staff)
            changed = self.client.patch(f'/api/admin/{path}/{parent.pk}/', {'is_active': False}, format='json')
            self.assertEqual(changed.data['code'], 0, changed.data)
            self.login(self.boss)
            self.assertEqual(self.client.get('/api/orders/services/').data['data'], [])
            self.assertEqual(self.client.get(f'/api/orders/services/{self.service.pk}/').data['code'], 404)
            favorite = self.client.get('/api/orders/favorites/').data['data']
            self.assertEqual([(row['id'], row['available']) for row in favorite], [(self.service.pk, False)])
            self.assertEqual(self.client.get('/api/users/escorts/', {'service_item': self.service.pk}).data['data'], [])
            quote = self.client.post('/api/orders/quote/', {'service_id': self.service.pk}, format='json')
            self.assertNotEqual(quote.data['code'], 0)
            self.login(self.provider)
            self.assertEqual(self.client.get('/api/users/escorts/skill-options/').data['data'], [])
            invalid = self.client.patch('/api/users/escorts/me/', {'service_items': [self.service.pk], 'bio': '不得写入'}, format='json')
            self.assertEqual(invalid.data['code'], 400)
            self.login(self.staff)
            changed = self.client.patch(f'/api/admin/{path}/{parent.pk}/', {'is_active': True}, format='json')
            self.assertEqual(changed.data['code'], 0, changed.data)

    def test_skill_metadata_and_display_order(self):
        make_service(game_category=self.other_game)
        self.login(self.provider)
        rows = self.client.get('/api/users/escorts/skill-options/').data['data']
        self.assertEqual([row['game_category_id'] for row in rows], [self.other_game.pk, self.game.pk])
        self.assertEqual(rows[1]['items'][0]['price_unit'], '小时')
        self.assertIn('required_level_name', rows[1]['items'][0])

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_provider_skill_options_use_the_current_catalog_amount_unit(self):
        self.profile.service_items.add(self.service)
        self.login(self.provider)
        url = '/api/users/escorts/skill-options/'
        legacy = self.client.get(url).data['data'][0]['items'][0]
        self.assertEqual(legacy['price'], self.service.price)
        self.assertNotIn('coin_units_per_coin', legacy)

        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        result = self.client.get(url)
        self.assertEqual(result.status_code, 200, result.data)
        item = result.data['data'][0]['items'][0]
        self.assertEqual(item, {**legacy, 'price': self.service.price * 10, 'coin_units_per_coin': 100})
        saved = self.client.patch('/api/users/escorts/me/', {'service_items': [item['id']]}, format='json')
        self.assertEqual(saved.data['data']['service_item_ids'], [self.service.pk])
        self.assertEqual(type(self.service).objects.get(pk=self.service.pk).price, legacy['price'])

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_profile_and_qualification_prices_change_units_and_save_exactly(self):
        qualification = ProviderQualification.objects.create(profile=self.profile, game_category=self.game,
            provider_kind='GUARD', platform='PC', security_level='CONFIDENTIAL', grade='LEGEND', price_per_hour=215)
        self.profile.price_per_hour = 205
        self.profile.service_items.add(self.service)
        self.profile.save(update_fields=['price_per_hour'])
        url = f'/api/admin/escorts/{self.profile.pk}/'
        before = self.client.get(url).data['data']
        self.assertEqual((before['price_per_hour'], before['qualifications'][0]['price_per_hour']), (205, 215))
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        after = self.client.get(url).data['data']
        self.assertEqual((after['price_per_hour'], after['qualifications'][0]['price_per_hour'],
                          after['coin_units_per_coin']), (2050, 2150, 100))
        listed = self.client.get('/api/admin/escorts/', {'keyword': 'no-such-escort'}).data['data']
        self.assertEqual((listed['list'], listed['coin_units_per_coin']), ([], 100))

        rows = [{**after['qualifications'][0], 'price_per_hour': 2160}]
        malformed = self.client.patch(url, [{'price_per_hour': 2060}], format='json')
        self.assertEqual(malformed.status_code, 400, malformed.data)
        for payload, expected in (
            ({'price_per_hour': 206}, 409),
            ({'coin_units_per_coin': 10, 'qualifications': []}, 409),
            ({'coin_units_per_coin': 100, 'price_per_hour': 2061}, 400),
            ({'coin_units_per_coin': 100, 'qualifications': [{**rows[0], 'price_per_hour': 2161}]}, 400),
        ):
            refused = self.client.patch(url, {**payload, 'bio': '不得写入'}, format='json')
            self.assertEqual(refused.status_code, expected, refused.data)
            qualification.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.profile.price_per_hour, qualification.price_per_hour), (205, 215))
            self.assertNotEqual(self.profile.bio, '不得写入')

        saved = self.client.patch(url, {'coin_units_per_coin': 100, 'price_per_hour': 2060,
                                      'qualifications': rows, 'bio': '同次更新档案简介'}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        audit = AdminAuditLog.objects.filter(path=url, method='PATCH', object_id=str(self.profile.pk)).first()
        self.assertEqual(audit.request_body['bio'], '同次更新档案简介')
        self.assertEqual(audit.request_body['qualifications'][0]['grade'], 'LEGEND')
        self.assertEqual(audit.request_body['qualification_prices'], [{'id': qualification.pk, 'price_per_hour': 2160}])
        qualification.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.price_per_hour, qualification.price_per_hour), (206, 216))
        self.login(self.provider)
        for result in (self.client.get('/api/users/escorts/me/'),
                       self.client.patch('/api/users/escorts/me/', {'bio': '本人的档案', 'price_per_hour': 1}, format='json')):
            self.assertEqual((result.data['data']['price_per_hour'], result.data['data']['qualifications'][0]['price_per_hour'],
                              result.data['data']['coin_units_per_coin']), (2060, 2160, 100))
        self.login(self.staff)
        cleared = self.client.patch(url, {'coin_units_per_coin': '100', 'price_per_hour': ''}, format='multipart')
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertIsNone(cleared.data['data']['price_per_hour'])
        audit = AdminAuditLog.objects.filter(path=url, method='PATCH', object_id=str(self.profile.pk)).first()
        self.assertEqual(audit.operator_account_id, self.accounts[self.staff.pk].pk)
        self.assertEqual(audit.request_body, {'coin_units_per_coin': 100, 'price_per_hour': None})
        zero = self.client.patch(url, {'coin_units_per_coin': 100, 'price_per_hour': 0,
                                      'qualification_prices': [{'id': qualification.pk, 'price_per_hour': 999}]}, format='json')
        self.assertEqual(zero.data['data']['price_per_hour'], 0)
        audit = AdminAuditLog.objects.filter(path=url, method='PATCH', object_id=str(self.profile.pk)).first()
        self.assertEqual(audit.request_body, {'coin_units_per_coin': 100, 'price_per_hour': 0})
        self.service.refresh_from_db()
        self.assertEqual(self.service.price, 10000)

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_create_escort_accepts_current_qualification_price_without_setting_profile_price(self):
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        payload = {'username': 'escort-current-rate', 'password': 'test-only-password', 'phone': '13999880001',
                   'display_name': '新陪玩', 'qualifications': [{
                       'game_category': self.game.pk, 'provider_kind': 'GUARD', 'platform': 'PC',
                       'security_level': 'CONFIDENTIAL', 'grade': 'LEGEND', 'price_per_hour': 1330,
                   }]}
        refused = self.client.post('/api/admin/escorts/', payload, format='json')
        self.assertEqual(refused.status_code, 409, refused.data)
        self.assertFalse(EscortProfile.objects.filter(account__username=payload['username']).exists())
        created = self.client.post('/api/admin/escorts/', {**payload, 'coin_units_per_coin': 100,
                                                          'price_per_hour': 999}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        profile = EscortProfile.objects.get(pk=created.data['data']['id'])
        self.assertIsNone(profile.price_per_hour)
        self.assertEqual(profile.qualifications.get().price_per_hour, 133)
        self.assertEqual(created.data['data']['qualifications'][0]['price_per_hour'], 1330)
        audit = AdminAuditLog.objects.get(path='/api/admin/escorts/', method='POST', object_id=str(profile.pk))
        self.assertEqual(audit.request_body['password'], '***')
        self.assertNotIn('price_per_hour', audit.request_body)
        self.assertEqual(audit.request_body['coin_units_per_coin'], 100)
        self.assertEqual(audit.request_body['qualification_prices'], [
            {'id': profile.qualifications.get().pk, 'price_per_hour': 1330},
        ])

    def test_reassigning_service_updates_provider_game_membership(self):
        self.profile.service_items.add(self.service)
        self.profile.game_categories.add(self.game)
        result = self.client.patch(f'/api/admin/service-items/{self.service.pk}/', {
            'game_category': self.other_game.pk,
        }, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(list(self.profile.game_categories.values_list('pk', flat=True)), [self.other_game.pk])

    def test_pending_pool_and_grab_share_skill_guard(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from django.utils import timezone
        from orders.tests.factories import make_order
        from orders.models import Order
        from users.test_voice_recordings import audio_file
        order = make_order(self.boss, service=self.service, customer_account=self.accounts[self.boss.pk],
            payment_status=Order.PaymentStatus.PAID, requires_boss_selection=True,
            pool_entered_at=timezone.now() - timedelta(hours=1))
        self.login(self.provider)
        result = self.client.get('/api/orders/orders/', {'status': 'pending'})
        self.assertNotIn(order.pk, [row['id'] for row in result.data['data']])
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
        self.assertEqual(result.data['code'], 400, result.data)
        self.assertIn('技能', result.data['msg'])
        self.profile.service_items.add(self.service)
        result = self.client.get('/api/orders/orders/', {'status': 'pending'})
        self.assertIn(order.pk, [row['id'] for row in result.data['data']])
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        recording = self.client.post('/api/users/recordings/', {'audio': audio_file(), 'title': '本人技能试音',
            'client_request_id': 'catalog-skill-audition'}, format='multipart')
        self.assertEqual(recording.data['code'], 0, recording.data)
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {
            'recording_id': recording.data['data']['id'],
        }, format='json')
        self.assertEqual(result.data['code'], 0, result.data)

    def test_category_counts_filter_and_delete_guard(self):
        self.profile.game_categories.add(self.game)
        self.other_game.is_active = False
        self.other_game.save()
        rows = self.client.get('/api/admin/game-categories/', {'is_active': 'true'}).data['data']['list']
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['service_count'], rows[0]['active_service_count'], rows[0]['escort_count']), (1, 1, 1))
        self.assertEqual(self.client.delete(f'/api/admin/game-categories/{self.game.pk}/').status_code, 400)
        rows = self.client.get('/api/admin/escorts/', {'game_category': self.other_game.pk}).data['data']['list']
        self.assertEqual(rows, [])

    def test_service_selection_obeys_level_and_skill_readiness(self):
        self.assertEqual(self.profile.order_acceptance_error(self.service), '陪玩尚未配置该服务技能')
        self.profile.service_items.add(self.service)
        self.service.required_level = EscortLevel.objects.create(name='高级', sort_order=10, commission_rate=20)
        self.service.save()
        self.login(self.boss)
        self.assertEqual(self.client.get('/api/users/escorts/', {'service_item': self.service.pk}).data['data'], [])
        for params in ({'service_item': 'wrong'}, {'game_category': '9' * 100}):
            self.assertEqual(self.client.get('/api/users/escorts/', params).status_code, 400)
