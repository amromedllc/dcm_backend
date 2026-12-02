from django.urls import path
from ninja import NinjaAPI
from apps.caregiver_portal.practice_api import staff_router, portal_router
from apps.caregiver_portal.notification_api import router as notification_router

api = NinjaAPI(urls_namespace='home-practice-tests')
api.add_router('/home-practice', staff_router)
api.add_router('/portal/home-practice', portal_router)
api.add_router('/portal/notifications', notification_router)
urlpatterns = [path('api/', api.urls)]
