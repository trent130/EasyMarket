from rest_framework.throttling import SimpleRateThrottle


class MpesaWebhookThrottle(SimpleRateThrottle):
    """IP-keyed throttle base for the anonymous M-Pesa webhooks.

    SimpleRateThrottle (not AnonRateThrottle) so a caller presenting a valid
    token cannot bypass the limit on this unauthenticated callback.
    """

    def get_cache_key(self, request, view):
        return self.cache_format % {
            'scope': self.scope,
            'ident': self.get_ident(request),
        }


class MpesaStatusResultThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_status_result'


class MpesaCallbackThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_callback'


class MpesaValidationThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_validation'


class MpesaReversalCallbackThrottle(MpesaWebhookThrottle):
    scope = 'mpesa_reversal_callback'
