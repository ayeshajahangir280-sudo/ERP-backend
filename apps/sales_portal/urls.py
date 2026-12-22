from rest_framework.routers import DefaultRouter
from .views import AllocationViewSet, SubmissionViewSet

r = DefaultRouter()
r.register("sales-portal/allocations", AllocationViewSet, basename="invoice-allocation")
r.register("sales-portal/submissions", SubmissionViewSet, basename="invoice-submission")
urlpatterns = r.urls
