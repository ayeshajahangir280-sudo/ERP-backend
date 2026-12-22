from rest_framework.routers import DefaultRouter
from .views import DriverSaleViewSet, ExpenseViewSet, SupermarketViewSet

r = DefaultRouter()
r.register("driver/supermarkets", SupermarketViewSet, basename="driver-supermarket")
r.register("driver/sales", DriverSaleViewSet, basename="driver-sale")
r.register("expenses", ExpenseViewSet, basename="expense")
urlpatterns = r.urls
