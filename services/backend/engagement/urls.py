from django.urls import path
from .views import (MemberView, HomeFeedView, ContentView, PointsView, RewardsView,
    RedeemView, ClaimsView, LotteryView, OpenLotteryCampaignsView)
from .kook_views import KookBindingView
from .h5_public import PublicH5PageView
from .provider_feed_api import (
    ProviderFeedDraftCreateView, ProviderFeedDraftDetailView,
    ProviderFeedEvaluationView, ProviderFeedFavoritesView, ProviderFeedFavoriteView,
    ProviderFeedPublicationView, ProviderFeedReviewRequestCreateView, ProviderFeedReviewRequestDetailView,
)
from .provider_feed_gift import ProviderFeedGiftReceiptView, ProviderFeedGiftView
from .invite_codes import BossInviteCodeView
from .store_follow import BossStoreFollowView

urlpatterns = [
    path('invite-code/', BossInviteCodeView.as_view()),
    path('store-follow/', BossStoreFollowView.as_view()),
    path('h5-pages/<uuid:token>/', PublicH5PageView.as_view()),
    path('me/', MemberView.as_view()),
    path('feed/', HomeFeedView.as_view()),
    path('provider-feed/drafts/', ProviderFeedDraftCreateView.as_view()),
    path('provider-feed/drafts/<int:draft_id>/', ProviderFeedDraftDetailView.as_view()),
    path('provider-feed/drafts/<int:draft_id>/review-requests/', ProviderFeedReviewRequestCreateView.as_view()),
    path('provider-feed/drafts/<int:draft_id>/review-requests/<int:review_id>/',
         ProviderFeedReviewRequestDetailView.as_view()),
    path('provider-feed/publications/', ProviderFeedPublicationView.as_view()),
    path('provider-feed/publications/<int:publication_id>/', ProviderFeedPublicationView.as_view()),
    path('provider-feed/publications/<int:publication_id>/evaluations/', ProviderFeedEvaluationView.as_view()),
    path('provider-feed/publications/<int:publication_id>/gifts/', ProviderFeedGiftView.as_view()),
    path('provider-feed/publications/<int:publication_id>/gifts/receipt/', ProviderFeedGiftReceiptView.as_view()),
    path('provider-feed/favorites/', ProviderFeedFavoritesView.as_view()),
    path('provider-feed/favorites/<int:publication_id>/', ProviderFeedFavoriteView.as_view()),
    path('content/', ContentView.as_view()),
    path('content/<int:pk>/', ContentView.as_view()),
    path('points/', PointsView.as_view()),
    path('kook-binding/', KookBindingView.as_view()),
    path('rewards/', RewardsView.as_view()),
    path('redeem/', RedeemView.as_view()),
    path('claims/', ClaimsView.as_view()),
    path('claims/<int:pk>/', ClaimsView.as_view()),
    path('lottery/', LotteryView.as_view()),
    path('lottery/campaigns/', OpenLotteryCampaignsView.as_view()),
]
