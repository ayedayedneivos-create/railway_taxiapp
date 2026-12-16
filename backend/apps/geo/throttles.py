from rest_framework.throttling import SimpleRateThrottle


class GeoUserRateThrottle(SimpleRateThrottle):
    scope = "geo"

    def get_cache_key(self, request, view):
        uid = getattr(getattr(request, "user", None), "id", None)
        return self.cache_format % {"scope": self.scope, "ident": uid or self.get_ident(request)}
