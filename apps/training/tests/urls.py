from django.urls import path
from ninja import NinjaAPI
from apps.training.api import router

api = NinjaAPI(urls_namespace='training-tests')
api.add_router('/training', router)
urlpatterns = [path('api/', api.urls)]
