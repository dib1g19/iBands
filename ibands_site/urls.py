from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from django.contrib.sitemaps.views import index as sitemap_index, sitemap
from store.sitemaps import ProductSitemap, CategorySitemap, StaticViewSitemap
from django.views.generic import TemplateView
from store.views import custom_server_error
from store.admin_views import legacy_catalog_model_url, undo_admin_change
from store import outgoing_admin
from store.stock_admin import outgoing, stock_history


sitemaps = {
    "products": ProductSitemap,
    "categories": CategorySitemap,
    "static": StaticViewSitemap,
}

urlpatterns = [
    path("admin/reports/outgoing/", admin.site.admin_view(outgoing), name="admin-outgoing"),
    path("admin/reports/outgoing/find-item/", admin.site.admin_view(outgoing_admin.item_search), name="outgoing-find-item"),
    path("admin/reports/outgoing/new/", admin.site.admin_view(outgoing_admin.new), name="outgoing-new"),
    path("admin/reports/outgoing/<int:pk>/", admin.site.admin_view(outgoing_admin.detail), name="outgoing-detail"),
    path("admin/reports/outgoing/<int:original_id>/return/", admin.site.admin_view(outgoing_admin.new), name="outgoing-return"),
    path("admin/reports/outgoing/<int:pk>/pack/<int:line_id>/", admin.site.admin_view(outgoing_admin.pack), name="outgoing-pack"),
    path("admin/reports/outgoing/excel-history/", admin.site.admin_view(outgoing_admin.history), name="outgoing-history"),
    path("admin/reports/outgoing/excel-history/<slug:key>/", admin.site.admin_view(outgoing_admin.group), name="outgoing-group"),
    path("admin/reports/outgoing/reconcile-by-item-no/", admin.site.admin_view(outgoing_admin.comparison), name="outgoing-comparison"),
    path("admin/reports/stock-history/", admin.site.admin_view(stock_history), name="admin-stock-history"),
    re_path(r"^admin/store/(?P<old_model>physicalitem|productitem)/.*$", legacy_catalog_model_url),
    path("admin/undo/<int:entry_id>/", admin.site.admin_view(undo_admin_change), name="admin-undo"),
    path("admin/", admin.site.urls),
    path("sitemap.xml", sitemap_index, {"sitemaps": sitemaps}, name="catalog-sitemap-index"),
    path("sitemap-<section>.xml", sitemap, {"sitemaps": sitemaps}, name="django.contrib.sitemaps.views.sitemap"),
    path("", include("store.urls")),
    path("auth/", include("userauths.urls")),
    path("customer/", include("customer.urls")),
    path("password-reset/", auth_views.PasswordResetView.as_view(template_name="userauths/password/password_reset.html"), name="password_reset"),
    path("password-reset/done/", auth_views.PasswordResetDoneView.as_view(template_name="userauths/password/password_reset_done.html"), name="password_reset_done"),
    path("password-reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(template_name="userauths/password/password_reset_confirmation.html"), name="password_reset_confirm"),
    path("password-reset-complete/", auth_views.PasswordResetCompleteView.as_view(template_name="userauths/password/password_reset_complete.html"), name="password_reset_complete"),
    path("ckeditor5/", include("django_ckeditor_5.urls")),
    path("robots.txt", TemplateView.as_view(template_name="robots.txt", content_type="text/plain")),
]

if settings.DEBUG:
    import debug_toolbar
    urlpatterns += [
        path("__debug__/", include(debug_toolbar.urls)),
    ]

urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

handler500 = custom_server_error
