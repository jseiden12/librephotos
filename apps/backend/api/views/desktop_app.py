import uuid

from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from api.accounts.authentication import PasswordCheckedJWTAuthentication
from api.accounts.this_computer import IsFromThisComputer, from_this_computer
from api.accounts.throttling import ShowInFolderRateThrottle
from api.drf.exceptions import Conflict
from api.drf.params import parse_body
from api.drf.request_user import request_user
from api.models import Photo
from api.photos import show_in_folder
from api.photos.show_in_folder import Outcome
from api.runtime import desktop_app
from api.serializers.desktop_app import (
    DesktopAppInfo,
    DesktopAppSerializer,
    QuitDesktopAppRequest,
    ShownInFolderSerializer,
)
from api.updates.install import running_job
from api.views.missing_file import DRIVE_NOT_CONNECTED, missing_file

NOT_SUPPORTED = "This LibrePhotos is not the desktop program."
NOT_IN_LIBRARY = "The photo's file is not in a folder of your library."


def _info(app: desktop_app.DesktopApp | None) -> DesktopAppInfo:
    if app is None:
        return DesktopAppInfo(available=False, platform=None, opens_with=None)
    return DesktopAppInfo(
        available=True, platform=app.platform, opens_with=app.opens_with()
    )


def _app_here(request: Request) -> desktop_app.DesktopApp | None:
    if settings.DEMO_SITE or not from_this_computer(request):
        return None
    return desktop_app.current()


class DesktopAppView(APIView):
    permission_classes = (IsAuthenticated,)

    @extend_schema(
        description="Whether LibrePhotos runs as the desktop program on the"
        " computer this request comes from, where its user opens it again, and"
        " which file manager shows the files. Never available through a proxy or"
        " from another device.",
        responses=DesktopAppSerializer,
    )
    def get(self, request: Request, format: str | None = None) -> Response:
        return Response(DesktopAppSerializer(_info(_app_here(request))).data)


class QuitDesktopAppView(APIView):
    authentication_classes = (PasswordCheckedJWTAuthentication,)
    permission_classes = (IsAdminUser, IsFromThisComputer)

    @extend_schema(
        description="**Quit LibrePhotos** in the account menu of the desktop"
        " program. Only for an admin, only with a bearer token, and only from a"
        " browser on the same computer (403 otherwise). 409 job_running while a"
        " job runs, unless force; 409 not_supported outside the desktop program.",
        request=QuitDesktopAppRequest,
        responses={status.HTTP_202_ACCEPTED: DesktopAppSerializer},
    )
    def post(self, request: Request, format: str | None = None) -> Response:
        force = parse_body(request, QuitDesktopAppRequest)["force"]
        app = desktop_app.current()
        if app is None:
            raise Conflict(NOT_SUPPORTED, code="not_supported")
        if not force and running_job() is not None:
            raise Conflict("LibrePhotos is reading photos.", code="job_running")
        answer = Response(
            DesktopAppSerializer(_info(app)).data, status=status.HTTP_202_ACCEPTED
        )
        app.quit()
        return answer


class ShowInFolderView(APIView):
    authentication_classes = (PasswordCheckedJWTAuthentication,)
    permission_classes = (IsAuthenticated, IsFromThisComputer)
    throttle_classes = (ShowInFolderRateThrottle,)

    @extend_schema(
        description="**Show in Finder** and **Show in File Explorer** of the desktop"
        " program: opens the folder of the photo's original file with the file"
        " selected, together with the photo's other files in that folder. Only for"
        " the photo's owner, with a bearer token, and from a browser on the same"
        " computer (403 otherwise). 202 while the drive has not answered. 404"
        " drive_not_connected or file_missing; 409 not_in_library, not_opened, or"
        " not_supported outside the desktop program.",
        request=None,
        responses={
            status.HTTP_200_OK: ShownInFolderSerializer,
            status.HTTP_202_ACCEPTED: ShownInFolderSerializer,
        },
    )
    def post(self, request: Request, photo_id: uuid.UUID) -> Response:
        photos = Photo.objects.owned_by(request_user(request)).filter(removed=False)
        photo = get_object_or_404(
            photos.select_related("main_file", "owner"), pk=photo_id
        )
        app = _app_here(request)
        if app is None:
            raise Conflict(NOT_SUPPORTED, code="not_supported")
        try:
            paths = show_in_folder.files_to_show(photo)
        except show_in_folder.NotInLibraryError as error:
            raise Conflict(NOT_IN_LIBRARY, code="not_in_library") from error
        outcome = show_in_folder.show(paths, app.show_files)
        if outcome is Outcome.NO_ANSWER:
            raise NotFound(DRIVE_NOT_CONNECTED, code="drive_not_connected")
        if outcome is Outcome.FILE_MISSING:
            raise missing_file(photo)
        if outcome is Outcome.FAILED:
            raise Conflict("The folder could not be opened.", code="not_opened")
        shown = outcome is Outcome.SHOWN
        return Response(
            ShownInFolderSerializer({"shown": shown}).data,
            status=status.HTTP_200_OK if shown else status.HTTP_202_ACCEPTED,
        )
