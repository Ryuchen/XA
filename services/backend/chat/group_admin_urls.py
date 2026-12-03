from django.urls import path

from .group_admin_views import (GroupCampaignView, GroupCreateView, GroupMemberAddView,
                                GroupMemberRemoveView, PlatformGroupAccessView, StaffGroupGrantView)

urlpatterns = [
    path('platform/store-management/<int:pk>/user-groups', PlatformGroupAccessView.as_view()),
    path('user-groups/staff-grants/<int:account_id>/', StaffGroupGrantView.as_view()),
    path('user-groups/', GroupCreateView.as_view()),
    path('user-groups/<int:group_id>/members/', GroupMemberAddView.as_view()),
    path('user-groups/<int:group_id>/members/<int:member_id>/remove/', GroupMemberRemoveView.as_view()),
    path('user-groups/<int:group_id>/campaigns/', GroupCampaignView.as_view()),
]
