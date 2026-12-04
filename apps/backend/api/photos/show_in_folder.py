import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from enum import Enum
from queue import Empty, SimpleQueue

from api.models import File, Photo
from api.photos.files import on_disk
from api.photos.paths import library_of

logger = logging.getLogger(__name__)

ANSWER_SECONDS = 6.0
LATEST_SECONDS = 30.0
AT_ONCE = 3

ShowFiles = Callable[[Sequence[str]], None]


class Outcome(Enum):
    SHOWN = "shown"
    WAITING = "waiting"
    NO_ANSWER = "no_answer"
    FILE_MISSING = "file_missing"
    FAILED = "failed"


class NotInLibraryError(Exception):
    pass


_free_places = threading.BoundedSemaphore(AT_ONCE)


def _folder(path: str) -> str:
    return os.path.normcase(os.path.dirname(os.path.normpath(path)))


def files_to_show(photo: Photo) -> list[str]:
    main = photo.main_file
    if main is None or not main.path:
        return []
    library = library_of(photo.owner)
    if not library.contains(main.path):
        raise NotInLibraryError
    others = (
        photo.files.exclude(pk=main.pk)
        .exclude(type=File.METADATA_FILE)
        .exclude(missing=True)
        .order_by("path")
        .values_list("path", flat=True)
    )
    folder = _folder(main.path)
    return [main.path, *(path for path in others if _folder(path) == folder)]


def _problem_with(path: str) -> Outcome | None:
    found = on_disk(path)
    if found:
        return None
    return Outcome.NO_ANSWER if found is None else Outcome.FILE_MISSING


def _show(paths: Sequence[str], show_files: ShowFiles, asked: float) -> Outcome:
    main, *others = paths
    problem = _problem_with(main)
    if problem is not None:
        return problem
    found = [main, *(path for path in others if on_disk(path))]
    if time.monotonic() - asked > LATEST_SECONDS:
        return Outcome.WAITING
    show_files(found)
    return Outcome.SHOWN


def show(paths: Sequence[str], show_files: ShowFiles) -> Outcome:
    if not paths:
        return Outcome.FILE_MISSING
    if not _free_places.acquire(blocking=False):
        return Outcome.WAITING
    asked = time.monotonic()
    answer: SimpleQueue[Outcome] = SimpleQueue()

    def work() -> None:
        outcome = Outcome.FAILED
        try:
            outcome = _show(paths, show_files, asked)
        except Exception:
            logger.exception("The file manager could not show a file")
        finally:
            _free_places.release()
            answer.put(outcome)

    threading.Thread(target=work, daemon=True, name="show-in-folder").start()
    try:
        return answer.get(timeout=ANSWER_SECONDS)
    except Empty:
        return Outcome.WAITING
