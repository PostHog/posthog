from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from posthog.utils_cors import cors_response


@csrf_exempt
def product_tours(request):
    if request.method == "OPTIONS":
        return cors_response(request, HttpResponse(""))

    return cors_response(request, JsonResponse({"product_tours": []}))
