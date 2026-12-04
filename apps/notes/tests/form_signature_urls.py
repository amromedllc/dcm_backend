from django.urls import path
from ninja import NinjaAPI
from apps.notes.form_signatures import staff_router, portal_router
api = NinjaAPI(urls_namespace='form-signature-tests')
api.add_router('/', staff_router)
api.add_router('/portal/form-signatures', portal_router)
urlpatterns = [path('api/', api.urls)]
