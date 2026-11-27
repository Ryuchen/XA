from django.urls import path
from .views import (MemberView, HomeFeedView, ContentView, PointsView, RewardsView,
    RedeemView, ClaimsView, LotteryView, OpenLotteryCampaignsView)
from .kook_views import KookBindingView
from .h5_public import PublicH5PageView
from .store_follow import BossStoreFollowView

urlpatterns = [
    path('store-follow/', BossStoreFollowView.as_view()),
    path('h5-pages/<uuid:token>/', PublicH5PageView.as_view()),
    path('me/', MemberView.as_view()),
    path('feed/', HomeFeedView.as_view()),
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
