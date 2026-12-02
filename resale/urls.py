from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LogoutView
from django.urls import path
from django.views.decorators.http import require_http_methods, require_safe

from . import views, workflow_permission_views, workflow_recording_views, workflow_views


def read(view):
    return login_required(require_safe(view))


def mutate(view):
    return login_required(view)


urlpatterns = [
    path("", read(views.dashboard), name="dashboard"),
    path("login/", views.OwnerLogin.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("items/drafts/", mutate(require_http_methods(["GET", "POST"])(views.new_item)), name="new_item"),
    path("items/<uuid:item_id>/", read(views.detail), name="detail"),
    path("items/<uuid:item_id>/photos/", mutate(views.photos), name="photos"),
    path("items/<uuid:item_id>/photos/<int:photo_id>/", mutate(views.photo_action), name="photo_action"),
    path("photos/<int:photo_id>/", read(views.photo), name="photo"),
    path("delivery/photo/<int:photo_id>/<str:token>/", require_safe(views.shared_photo), name="shared_photo"),
    path("items/<uuid:item_id>/analyze/", mutate(views.analyze), name="analyze"),
    path("items/<uuid:item_id>/confirm-details/", mutate(views.confirm_details), name="confirm_details"),
    path("items/<uuid:item_id>/comparables/research/", mutate(views.research), name="research"),
    path("items/<uuid:item_id>/comparables/", read(views.pricing_panel), name="pricing_panel"),
    path("items/<uuid:item_id>/comparables/add/", mutate(views.add_comparable), name="add_comparable"),
    path("items/<uuid:item_id>/comparables/<int:comp_id>/review/", mutate(views.review_comparable), name="review_comparable"),
    path("items/<uuid:item_id>/price/", mutate(views.price), name="price"),
    path("items/<uuid:item_id>/draft-listings/", mutate(views.generate), name="generate"),
    path("items/<uuid:item_id>/previews/<int:draft_id>/", mutate(views.edit_draft), name="edit_draft"),
    path("items/<uuid:item_id>/publish/", mutate(views.publish_selected), name="publish"),
    path("items/<uuid:item_id>/assisted/", mutate(views.assisted), name="assisted"),
    path("items/<uuid:item_id>/mark-sold/", mutate(views.sold), name="mark_sold"),
    path("items/<uuid:item_id>/relist/", mutate(views.relist), name="relist"),
    path("items/<uuid:item_id>/archive/", mutate(views.archive), name="archive"),
    path("items/<uuid:item_id>/delete/", mutate(views.delete_draft), name="delete_draft"),
    path("items/<uuid:item_id>/listings/<int:listing_id>/", mutate(views.listing_action), name="listing_action"),
    path("items/<uuid:item_id>/progress/", read(views.progress), name="progress"),
    path("items/<uuid:item_id>/activity/", read(views.activity), name="activity"),
    path("items/<uuid:item_id>/assets/<int:draft_id>/", read(views.assets), name="assets"),
    path("sales/<uuid:sale_id>/", read(views.sale_progress), name="sale_progress"),
    path("jobs/<uuid:operation_id>/", read(views.job), name="job"),
    path("connections/", read(views.connections), name="connections"),
    path("connections/openai/", mutate(views.save_openai), name="save_openai"),
    path("connections/openai/verify/", mutate(views.verify_openai), name="verify_openai"),
    path("connections/ebay/", mutate(views.save_ebay_settings), name="save_ebay_settings"),
    path("connections/oauth/<str:channel>/<str:environment>/", mutate(views.save_marketplace_oauth), name="save_marketplace_oauth"),
    path("connections/environment/<str:channel>/", mutate(views.save_marketplace_environment), name="save_marketplace_environment"),
    path("connections/<int:connection_id>/", mutate(views.connection_action), name="connection_action"),
    path("connections/reverb/", mutate(views.reverb_connect), name="reverb_connect"),
    path("oauth/<str:channel>/start/", mutate(views.oauth_start), name="oauth_start"),
    path("oauth/<str:channel>/callback/", read(views.oauth_callback), name="oauth_callback"),
    path("inbox/", read(views.inbox), name="inbox"),
    path("inbox/<int:thread_id>/", read(views.inbox), name="thread"),
    path("inbox/refresh/", mutate(views.refresh_inbox), name="refresh_inbox"),
    path("inventory.csv", read(views.export_inventory), name="export_inventory"),
    path("workflows/", read(workflow_views.workflows), name="workflows"),
    path("workflows/accounts/", read(workflow_views.browser_accounts), name="browser_accounts"),
    path("workflows/accounts/add/", mutate(workflow_views.add_browser_account), name="add_browser_account"),
    path("workflows/accounts/<int:pk>/revoke/", mutate(workflow_views.revoke_browser_account),
         name="revoke_browser_account"),
    path("workflows/accounts/<int:pk>/open/", mutate(workflow_views.open_demo_browser), name="open_demo_browser"),
    path("workflows/accounts/<int:pk>/offerup-permission/", read(workflow_permission_views.offerup_permission),
         name="offerup_permission"),
    path("workflows/accounts/<int:pk>/offerup-permission/save/", mutate(workflow_permission_views.save_offerup_permission),
         name="save_offerup_permission"),
    path("workflows/accounts/<int:pk>/record/", mutate(workflow_recording_views.start_recording), name="start_recording"),
    path("workflows/recordings/<uuid:pk>/", read(workflow_recording_views.recording_page), name="workflow_recording"),
    path("workflows/recordings/<uuid:pk>/frame/<uuid:frame>/", read(workflow_recording_views.recording_frame),
         name="recording_frame"),
    path("workflows/recordings/<uuid:pk>/step/", mutate(workflow_recording_views.recording_action),
         name="recording_action"),
    path("workflows/recordings/<uuid:pk>/save/", mutate(workflow_recording_views.save_recording), name="save_recording"),
    path("workflows/browser/<uuid:pk>/", read(workflow_views.demo_browser), name="demo_browser"),
    path("workflows/browser/<uuid:pk>/preview/", read(workflow_views.demo_browser_preview), name="demo_browser_preview"),
    path("workflows/browser/<uuid:pk>/approve/", mutate(workflow_views.approve_demo_browser), name="approve_demo_browser"),
    path("workflows/browser/<uuid:pk>/discard/", mutate(workflow_views.discard_demo_preview), name="discard_demo_preview"),
    path("workflows/runs/<uuid:pk>/publish/", mutate(workflow_views.start_demo_publish), name="start_demo_publish"),
    path("workflows/runs/<uuid:pk>/activate/", mutate(workflow_views.activate_workflow), name="activate_workflow"),
    path("workflows/demo-listings/<uuid:pk>/end/", mutate(workflow_views.start_demo_end), name="start_demo_end"),
    path("workflows/import/", mutate(workflow_views.import_workflow), name="import_workflow"),
    path("workflows/<int:pk>/", read(workflow_views.workflow), name="workflow"),
    path("workflows/<int:pk>/import/", mutate(workflow_views.import_workflow_version), name="import_workflow_version"),
    path("workflows/<int:pk>/versions/<int:version_id>/", read(workflow_views.workflow), name="workflow_version"),
    path("workflows/versions/<int:pk>/bindings/", mutate(workflow_views.save_workflow_bindings),
         name="save_workflow_bindings"),
    path("workflows/versions/<int:pk>/test/", mutate(workflow_views.start_workflow_test), name="start_workflow_test"),
    path("workflows/runs/<uuid:pk>/", read(workflow_views.workflow_run), name="workflow_run"),
]
