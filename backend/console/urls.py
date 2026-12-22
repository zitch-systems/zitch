from django.urls import path

from portal.pages import landing, prototype

from . import views

urlpatterns = [
    path("", landing),
    path("app/", prototype),
    path("portal/", views.portal),
]
