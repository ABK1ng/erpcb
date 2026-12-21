from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from PIL import Image, ImageOps

from .models import UserAvatar


@login_required
@require_http_methods(["GET", "POST"])
def profile(request):
    error = None
    if request.method == "POST":
        upload = request.FILES.get("avatar")
        if not upload or upload.size > 5 * 1024 * 1024:
            error = "Выберите изображение размером до 5 МБ."
        else:
            try:
                with Image.open(upload, formats=["JPEG", "PNG", "WEBP"]) as original:
                    if original.width * original.height > 20_000_000:
                        raise ValueError("Image dimensions exceed the limit")
                    normalized = ImageOps.exif_transpose(original)
                    normalized.thumbnail((768, 768))
                    output = BytesIO()
                    normalized.convert("RGB").save(output, format="JPEG", quality=88)
            except (OSError, ValueError, Image.DecompressionBombError):
                error = "Выберите корректное изображение JPG, PNG или WebP."
            else:
                UserAvatar.objects.update_or_create(user=request.user, defaults={"image": output.getvalue()})
                return redirect("profile")
    return render(request, "registration/profile.html", {
        "has_avatar": request.user.has_avatar,
        "avatar_error": error,
    }, status=400 if error else 200)


@login_required
@never_cache
@require_GET
def profile_avatar(request):
    return avatar_response(request.user.pk)


def avatar_response(user_id):
    image = UserAvatar.objects.filter(user_id=user_id).values_list("image", flat=True).first()
    if image is None:
        raise Http404
    return HttpResponse(bytes(image), content_type="image/jpeg")
