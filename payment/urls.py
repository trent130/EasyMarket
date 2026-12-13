from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter()
router.register(r'transactions', views.PaymentViewSet, basename='transaction')

urlpatterns = [
    # Router URLs
    path('', include(router.urls)),

    # M-Pesa Payment URLs
    path('mpesa/',
         views.PaymentViewSet.as_view({'post': 'mpesa'}),
         name='mpesa-payment'),
    path('verify/',
         views.PaymentViewSet.as_view({'post': 'verify_payment'}),
         name='verify-payment'),
    path('mpesa-callback/',
         views.mpesa_callback,
         name='mpesa-callback'),

    # Transaction Management
    path('transactions/<str:transaction_id>/refund/',
         views.PaymentViewSet.as_view({'post': 'refund'}),
         name='refund-payment'),
    path('transactions/<str:transaction_id>/receipt/',
         views.PaymentViewSet.as_view({'get': 'receipt'}),
         name='payment-receipt'),

    # Payment History
    path('history/',
         views.PaymentViewSet.as_view({'get': 'history'}),
         name='payment-history'),

    # Webhook URLs for payment service callbacks
    path('webhooks/mpesa/confirmation/',
         views.mpesa_callback,
         name='mpesa-confirmation'),
    path('webhooks/mpesa/validation/',
         views.mpesa_validation,
         name='mpesa-validation'),
    path('webhooks/mpesa/reversal/',
         views.mpesa_reversal_callback,
         name='mpesa-reversal'),
    path('webhooks/mpesa/status/',
         views.mpesa_status_result,
         name='mpesa-status-result'),
    # Aliases kept for the URLs configured in payment/mpesa.py.
    path('reversal-callback/',
         views.mpesa_reversal_callback,
         name='reversal-callback'),
    path('timeout-callback/',
         views.mpesa_reversal_callback,
         name='reversal-timeout'),

]
