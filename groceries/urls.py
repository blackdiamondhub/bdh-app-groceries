from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="groceries_index"),
    path("api/state/", views.state, name="groceries_state"),
    path("api/suggest/", views.suggest, name="groceries_suggest"),
    path("api/act/", views.act, name="groceries_act"),
    path("settings/", views.settings_page, name="groceries_settings"),
    path("settings/save/", views.settings_save, name="groceries_settings_save"),
]
