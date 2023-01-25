from tenant_tutorial.views import HomeView
from django.urls import path


urlpatterns = [
    path('', HomeView.as_view()),
]
