from pathlib import Path
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

BASE_DIR = Path(__file__).resolve().parent.parent


from pathlib import Path
from django.contrib import admin
from django.http import FileResponse, Http404, HttpResponse
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

BASE_DIR = Path(__file__).resolve().parent.parent


def serve_main_webm(request):
    video_path = BASE_DIR / "main.webm"
    if not video_path.exists():
        raise Http404("main.webm not found")
    return FileResponse(open(video_path, "rb"), content_type="video/webm")


def frontend_view(request):
    html_path = BASE_DIR / "frontend.html"
    if not html_path.exists():
        return HttpResponse("frontend.html не найден.", status=404)
    return HttpResponse(html_path.read_text(encoding="utf-8"))


urlpatterns = [
    path("", frontend_view, name="frontend"),
    path("main.webm", serve_main_webm, name="main_webm"),
    path("admin/", admin.site.urls),
    path("api/", include("accounts.urls")),
    path("api/", include("tickets.urls")),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/schema/swagger-ui/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "api/schema/redoc/",
        SpectacularRedocView.as_view(url_name="schema"),
        name="redoc",
    ),
]