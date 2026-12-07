from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="groceries_index"),
    path("state/", views.state, name="groceries_state"),
    path("control/", views.control, name="groceries_control"),
]
