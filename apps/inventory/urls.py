from rest_framework.routers import DefaultRouter
from .production_log import ProductionLogViewSet
from .views import StockAdjustmentViewSet,StockTransactionViewSet,WastageDocumentViewSet
r=DefaultRouter();r.register("inventory/stock-transactions",StockTransactionViewSet,basename="stock-transaction");r.register("inventory/wastage",WastageDocumentViewSet,basename="wastage");r.register("inventory/adjustments",StockAdjustmentViewSet,basename="stock-adjustment");r.register("inventory/production-log",ProductionLogViewSet,basename="production-log");urlpatterns=r.urls
