from django.db import connections
from django.db.utils import DatabaseError
from django.http import HttpResponse
from django.urls import include, path
from django.views.decorators.http import require_safe


@require_safe
def health(request):
    try:
        with connections["default"].cursor() as cursor:
            cursor.execute("SELECT 1")
    except DatabaseError:
        return HttpResponse("database unavailable", status=503)
    return HttpResponse("ok")


urlpatterns = [path("healthz/", health, name="health"), path("", include("resale.urls"))]
