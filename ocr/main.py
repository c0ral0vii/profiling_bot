import asyncio
import atexit
import concurrent.futures
import logging
import multiprocessing
import os
import re
import ssl
import threading
import time
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import List
from uuid import uuid4

import aiohttp
import numpy as np
from PIL import Image, ImageEnhance

# Настройки должны быть выставлены до импорта PaddleOCR/PaddleX.

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

os.environ.setdefault(
    "PADDLE_PDX_CACHE_HOME",
    os.path.join(os.getcwd(), ".paddlex-cache"),
)

os.environ.setdefault("FLAGS_use_mkldnn", "0")


# Число параллельных процессов OCR. 0 = авто: на 4 ядрах это 3 воркера.
OCR_WORKERS = int(os.getenv("OCR_WORKERS", "0"))

if OCR_WORKERS <= 0:
    OCR_WORKERS = max(1, min(3, (os.cpu_count() or 2) - 1))

# Потоки на один процесс: делим ядра между воркерами, чтобы не перегружать CPU.
_default_threads = max(1, (os.cpu_count() or 2) // OCR_WORKERS)

OCR_CPU_THREADS = int(os.getenv("OCR_CPU_THREADS", str(_default_threads)))

# Движок OCR: "rapidocr" (по умолчанию) или "paddle" (запасной, ленивый).
OCR_ENGINE = os.getenv("OCR_ENGINE", "rapidocr").strip().lower()

if OCR_ENGINE not in {"paddle", "rapidocr"}:
    OCR_ENGINE = "rapidocr"

OCR_ROI_LEFT_RATIO = 0.45

OCR_ROI_HEIGHT_RATIO = 0.40


# Детальное логирование

logging.basicConfig(
    level=logging.DEBUG, format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger(__name__)

logger.setLevel(logging.DEBUG)

ocr_log_context: ContextVar[str | None] = ContextVar("ocr_log_context", default=None)


ssl._create_default_https_context = ssl._create_unverified_context


ctx = ssl.create_default_context()

ctx.check_hostname = False

ctx.verify_mode = ssl.CERT_NONE


# Инициализация PaddleOCR PP-OCRv6 (глобальный экземпляр)

# приводит к падению вида ConvertPirAttribute2RuntimeAttribute/oneDNN.

ocr_kwargs = {
    "text_detection_model_name": "PP-OCRv6_small_det",
    "text_recognition_model_name": "PP-OCRv6_small_rec",
    "use_doc_orientation_classify": False,
    "use_doc_unwarping": False,
    "use_textline_orientation": False,
    "text_rec_score_thresh": 0.0,
}

safe_runtime_kwargs = {
    "device": "cpu",
    "enable_hpi": False,
    "enable_mkldnn": False,
    "enable_cinn": False,
    "cpu_threads": OCR_CPU_THREADS,
}


_ocr_instance = None

_ocr_lock = threading.Lock()


def _get_ocr() -> "PaddleOCR":
    """Ленивая инициализация PaddleOCR: модель создаётся в каждом процессе-воркере."""

    global _ocr_instance

    if _ocr_instance is None:
        with _ocr_lock:
            if _ocr_instance is None:
                from paddleocr import PaddleOCR

                try:
                    _ocr_instance = PaddleOCR(**ocr_kwargs, **safe_runtime_kwargs)

                except TypeError:
                    # Совместимость со старыми версиями, где runtime-флаги отсутствуют.

                    _ocr_instance = PaddleOCR(**ocr_kwargs)

    return _ocr_instance


_ocr_pool: "concurrent.futures.ProcessPoolExecutor | None" = None


# Параметры RapidOCR подобраны близко к настройкам PaddleOCR выше.
rapidocr_kwargs = {
    "use_cls": False,
    "text_score": 0.0,
    "max_side_len": 1536,
    "det_limit_side_len": 736,
    "det_limit_type": "min",
    "det_thresh": 0.2,
    "det_box_thresh": 0.3,
    "intra_op_num_threads": OCR_CPU_THREADS,
    "inter_op_num_threads": OCR_CPU_THREADS,
}

_rapidocr_instance = None

_rapidocr_lock = threading.Lock()


def _get_rapidocr():
    """Ленивая инициализация RapidOCR (ONNX Runtime) только при выборе движка."""

    global _rapidocr_instance

    if _rapidocr_instance is None:
        with _rapidocr_lock:
            if _rapidocr_instance is None:
                from rapidocr_onnxruntime import RapidOCR

                _rapidocr_instance = RapidOCR(**rapidocr_kwargs)

    return _rapidocr_instance


class DebugCoordinateExtractor:
    def __init__(self):
        self.original_patterns = {
            False: r"([+\\-]?[1-9]\d[.,]\d{4,6})",  # Оригинальный паттерн для coord_status=False
            True: r"([+\\-]?[1-9]\d{0,2}[.,]\d{4,6})",  # Тайланд: 13.xxx и 100.xxx
        }

        # Черный список для фильтрации ложных срабатываний

        self.blacklist_patterns = [
            r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}",  # Даты
            r"\d+\\.\d+\\+-\d+\\.\d+",  # Погрешности 447.86+-3.00
            r"\d+\\.\d+[мm]",  # Метры 10.24м
            r"v?\d+\\.\d+\\.\d+",  # Версии ПО v1.2.3
            r"\d+\\.\d+%",  # Проценты
            r"\d{1,3}\\.\d{1,3}\\.\d{1,3}\\.\d{1,3}",  # IP-адреса
        ]

    def normalize_text_for_coords(self, text: str) -> str:
        """Нормализация OCR-артефактов в числах координат."""

        # OCR часто путает десятичную точку с ':' или ';' (например 55:814349).

        text = re.sub(r"(?<=\d)[:;](?=\d)", ".", text)

        # Встречаются нестандартные разделители между двумя координатами.

        text = text.replace("±", ",")

        text = re.sub(r"(?<=\d)\s*[/|]\s*(?=[+\\-]?\d)", ",", text)

        # Склейка разрыва внутри координаты: "+55 768095" -> "+55768095".

        text = re.sub(r"([+\\-]\d{1,2})\s+(\d{4,10})", r"\1\2", text)

        return text

    def extract_labeled_dms_coordinates(self, text: str) -> dict[str, str]:
        """Извлекает подписанные Lat/Long координаты в формате DMS."""

        pattern = re.compile(
            r"\b(?P<label>lat(?:itude)?|lon(?:g|gitude)?|long(?:itude)?)"
            r"\s*[:=]?\s*"
            r"(?P<sign>[+\\-])?\s*"
            r"(?P<degrees>\d{1,3})\s*[°º]\s*"
            r"(?P<minutes>\d{1,2})\s*['’′]\s*"
            r"(?P<seconds>\d{1,2}(?:[.,]\d+)?)\s*"
            r"""(?:["”″]|'{2})?\s*"""
            r"(?P<hemisphere>[NSEW])?",
            re.IGNORECASE,
        )

        coordinates = {}

        for match in pattern.finditer(text):
            label = match.group("label").lower()

            coordinate_type = "lat" if label.startswith("lat") else "long"

            degrees = int(match.group("degrees"))

            minutes = int(match.group("minutes"))

            seconds = float(match.group("seconds").replace(",", "."))

            hemisphere = (match.group("hemisphere") or "").upper()

            max_degrees = 90 if coordinate_type == "lat" else 180

            if degrees > max_degrees or minutes >= 60 or seconds >= 60:
                continue

            if degrees == max_degrees and (minutes or seconds):
                continue

            if hemisphere and hemisphere not in (
                ("N", "S") if coordinate_type == "lat" else ("E", "W")
            ):
                continue

            decimal = degrees + minutes / 60 + seconds / 3600

            if match.group("sign") == "-" or hemisphere in {"S", "W"}:
                decimal = -decimal

            coordinates[coordinate_type] = f"{decimal:.6f}"

        logger.debug(f"DMS-МЕТОД: текст='{text}', найдено={coordinates}")

        return coordinates

    def _repair_compact_coordinate_token(
        self, token: str, coord_status: bool = False
    ) -> str | None:
        """

        Восстанавливает координату из слитного числового токена без точки:

        37242142 -> 37.242142, 551769182 -> 55.1769182.

        """

        sign = "-" if token.startswith("-") else ""

        digits = re.sub(r"\D", "", token)

        if len(digits) < 7:
            return None

        preferred_degree_len = 1 if coord_status else 2

        for degree_len in (preferred_degree_len, 2, 3):
            if len(digits) - degree_len < 4:
                continue

            int_part = digits[:degree_len]

            frac_part = digits[degree_len:]

            if len(frac_part) > 8:
                frac_part = frac_part[:8]

            if len(frac_part) < 4:
                continue

            candidate = f"{int_part}.{frac_part}"

            try:
                value = float(candidate)

            except ValueError:
                continue

            if 0 < value <= 180:
                return f"{sign}{candidate}"

        return None

    def enhance_image_quality(self, img: Image.Image) -> np.ndarray:
        """Улучшение качества изображения для лучшего распознавания"""

        try:
            # Увеличение резкости

            enhancer = ImageEnhance.Sharpness(img)

            img = enhancer.enhance(2.0)

            # Увеличение контраста

            enhancer = ImageEnhance.Contrast(img)

            img = enhancer.enhance(1.5)

            # Конвертация в RGB (PaddleOCR требует 3 канала)

            img = img.convert("RGB")

            img_array = np.array(img)

            return img_array

        except Exception as e:
            logger.warning(f"Ошибка улучшения изображения: {e}")

            return np.array(img.convert("RGB"))

    def extract_coordinates_original(
        self, text: str, coord_status: bool = False
    ) -> List[str]:
        """Оригинальный метод извлечения координат"""

        pattern = self.original_patterns[coord_status]

        normalized_text = self.normalize_text_for_coords(text)

        validation_text = f"{text} {normalized_text}"

        coords = [
            coord
            for coord in re.findall(pattern, normalized_text)
            if not self.is_false_positive(validation_text, coord.replace(",", "."))
        ]

        logger.debug(
            f"ОРИГИНАЛЬНЫЙ МЕТОД: текст='{text}', normalized='{normalized_text}', паттерн='{pattern}', найдено={coords}"
        )

        return coords

    def extract_coordinates_improved(
        self, text: str, coord_status: bool = False
    ) -> List[str]:
        """Улучшенный метод извлечения координат"""

        normalized_text = self.normalize_text_for_coords(text)

        validation_text = f"{text} {normalized_text}"

        if coord_status:
            patterns = [
                r"(?<!\d)[+\\-]?[1-9]\d{0,2}[.,]\d{4,8}(?!\d)",  # Тайланд: 13.xxx и 100.xxx
            ]

        else:
            patterns = [
                r"(?<!\d)[+\\-]?[1-9]\d[.,]\d{4,8}(?!\d)",  # Оригинальный + расширенный
            ]

        ordered_candidates = []

        for pattern in patterns:
            matches = re.finditer(pattern, normalized_text)

            for match in matches:
                coord = match.group()

                coord = coord.replace(",", ".").lstrip("+")

                # Пропускаем явные ложные срабатывания

                if self.is_false_positive(validation_text, coord):
                    logger.debug(f"Ложное срабатывание: '{coord}' в тексте '{text}'")

                    continue

                ordered_candidates.append((match.start(), coord))

        # Фолбэк для случаев, где OCR "съел" десятичную точку в одной из координат.

        compact_matches = re.finditer(r"[+\\-]?\d{7,10}", normalized_text)

        for match in compact_matches:
            token = match.group()

            repaired = self._repair_compact_coordinate_token(token, coord_status)

            if not repaired:
                continue

            if self.is_false_positive(validation_text, repaired):
                continue

            ordered_candidates.append((match.start(), repaired))

        # Сохраняем естественный порядок координат в исходной строке.

        ordered_candidates.sort(key=lambda item: item[0])

        all_coords = []

        seen = set()

        for _, coord in ordered_candidates:
            if coord in seen:
                continue

            seen.add(coord)

            all_coords.append(coord)

        # На некоторых OCR-шумах из одного фрагмента может получиться >2 кандидатов.

        # Берем первые по позиции в исходной строке.

        if len(all_coords) > 2:
            all_coords = all_coords[:2]

        logger.debug(
            f"УЛУЧШЕННЫЙ МЕТОД: текст='{text}', normalized='{normalized_text}', найдено={all_coords}"
        )

        return all_coords

    def is_false_positive(self, text: str, coord: str) -> bool:
        """Проверка на ложное срабатывание"""

        text_lower = text.lower()

        normalized_coord = coord.lower().replace(",", ".").lstrip("+")

        # Отбрасываем координату, только если она сама входит в

        # черносписочный фрагмент. Дата в соседней части OCR-блока

        # не должна скрывать валидные координаты из того же блока.

        for pattern in self.blacklist_patterns:
            for match in re.finditer(pattern, text_lower):
                blacklisted_fragment = match.group().replace(",", ".")

                compact_coord = re.sub(r"\D", "", normalized_coord)

                compact_fragment = re.sub(r"\D", "", blacklisted_fragment)

                if (
                    normalized_coord in blacklisted_fragment
                    or compact_coord in compact_fragment
                ):
                    return True

        # Специфичные проверки для координат

        if re.match(r"^\d{1,2}\\.\d{1,2}$", coord):  # 10.24 - вероятно не координата
            return True

        return False

    # Глобальный экземпляр экстрактора


debug_extractor = DebugCoordinateExtractor()


def _extract_ocr_results(raw_result) -> List[tuple]:
    """Нормализация результатов OCR для PaddleOCR 2.x/3.x."""

    normalized = []

    def first_not_none(*values):
        for value in values:
            if value is not None:
                return value

        return []

    if raw_result is None:
        return normalized

    for res in raw_result:
        rec_texts = None

        rec_scores = None

        rec_boxes = None

        # PaddleOCR 3.x (BaseResult, наследник dict)

        if isinstance(res, dict):
            rec_texts = first_not_none(res.get("rec_texts"), [])

            rec_scores = first_not_none(res.get("rec_scores"), [])

            rec_boxes = first_not_none(res.get("rec_boxes"), res.get("rec_polys"), [])

        # Объектный формат (на случай отличий между версиями)

        elif hasattr(res, "rec_texts"):
            rec_texts = first_not_none(getattr(res, "rec_texts", None), [])

            rec_scores = first_not_none(getattr(res, "rec_scores", None), [])

            rec_boxes = first_not_none(getattr(res, "rec_boxes", None), [])

        # Legacy-формат PaddleOCR 2.x: [[box, (text, score)], ...]

        elif isinstance(res, list):
            for item in res:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue

                bbox = item[0]

                value = item[1]

                if isinstance(value, (list, tuple)) and len(value) >= 2:
                    text = str(value[0])

                    score = float(value[1])

                else:
                    text = str(value)

                    score = 0.0

                normalized.append((bbox, text, score))

            continue

        else:
            continue

        for i, text in enumerate(rec_texts):
            score = float(rec_scores[i]) if i < len(rec_scores) else 0.0

            bbox = rec_boxes[i] if i < len(rec_boxes) else None

            normalized.append((bbox, str(text), score))

    return normalized


def _describe_ocr_raw_result(raw_result) -> str:
    """Короткая диагностика формата сырых OCR результатов."""

    if raw_result is None:
        return "raw_result=None"

    try:
        total = len(raw_result)

    except TypeError:
        return f"raw_result_type={type(raw_result).__name__}"

    if total == 0:
        return "raw_result=[]"

    first = raw_result[0]

    if isinstance(first, dict):
        keys = list(first.keys())

        rec_count = len(first.get("rec_texts") or [])

        return f"items={total}, first_type=dict, keys={keys}, rec_texts={rec_count}"

    return f"items={total}, first_type={type(first).__name__}"


def _predict_ocr(image: np.ndarray, side_len: int = 1536):
    """Запускает OCR с едиными параметрами детектора."""

    return _get_ocr().predict(
        image,
        text_det_limit_side_len=side_len,
        text_det_limit_type="max",
        text_det_thresh=0.2,
        text_det_box_thresh=0.3,
        text_rec_score_thresh=0.0,
    )


def _predict_rapidocr(image: np.ndarray, side_len: int = 1536) -> List[tuple]:
    """Запускает RapidOCR и приводит результат к формату (bbox, text, score)."""

    engine = _get_rapidocr()

    # RapidOCR не принимает side_len на вызов: выставляем его как предельный размер.
    engine.max_side_len = side_len

    result, _ = engine(image, use_det=True, use_cls=False, use_rec=True)

    normalized = []

    for item in result or []:
        if not item or len(item) < 2:
            continue

        box = item[0]

        text = item[1]

        score = float(item[2]) if len(item) > 2 and item[2] is not None else 0.0

        normalized.append((box, str(text), score))

    return normalized


def _run_ocr_sync(
    image: np.ndarray, side_len: int = 1536, engine: str = "paddle"
) -> List[tuple]:
    """Синхронно прогоняет OCR выбранным движком и нормализует результат."""

    if engine == "rapidocr":
        return _predict_rapidocr(image, side_len)

    return _extract_ocr_results(_predict_ocr(image, side_len))


def _ocr_worker(
    image: np.ndarray, side_len: int = 1536, engine: str = "paddle"
) -> List[tuple]:
    """Процесс-воркер: прогоняет OCR и возвращает уже нормализованные результаты."""

    return _run_ocr_sync(image, side_len, engine)


def _get_ocr_pool() -> "concurrent.futures.ProcessPoolExecutor":
    """Лениво создаёт пул процессов OCR (модель грузится в каждом воркере)."""

    global _ocr_pool

    if _ocr_pool is None:
        _ocr_pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=OCR_WORKERS,
            mp_context=multiprocessing.get_context("spawn"),
        )

    return _ocr_pool


async def _ocr_extract(
    image: np.ndarray, side_len: int = 1536, engine: str | None = None
) -> List[tuple]:
    """Гоняет OCR в пуле воркеров (или в текущем процессе, если воркер один)."""

    engine = engine or OCR_ENGINE

    if OCR_WORKERS <= 1:
        return _run_ocr_sync(image, side_len, engine)

    loop = asyncio.get_running_loop()

    return await loop.run_in_executor(
        _get_ocr_pool(), _ocr_worker, image, side_len, engine
    )


def _shutdown_ocr_pool():
    global _ocr_pool

    if _ocr_pool is not None:
        _ocr_pool.shutdown(wait=False, cancel_futures=True)

        _ocr_pool = None


atexit.register(_shutdown_ocr_pool)


def _crop_coordinate_region(img: Image.Image) -> Image.Image:
    """Вырезает область, где приложение размещает координаты."""

    width, height = img.size

    left = int(width * OCR_ROI_LEFT_RATIO)

    bottom = max(1, int(height * OCR_ROI_HEIGHT_RATIO))

    return img.crop((left, 0, width, bottom))


def _crop_bottom_left_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop the lower-left overlay used by the stacked-coordinate report layout."""
    width, height = img.size
    left = 0
    top = int(height * 0.78)
    right = max(1, int(width * 0.40))
    return img.crop((left, top, right, height))


def _crop_top_left_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop a compact upper-left overlay region."""
    width, height = img.size
    right = max(1, int(width * 0.40))
    bottom = max(1, int(height * 0.40))
    return img.crop((0, 0, right, bottom))


def _crop_bottom_right_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop a compact lower-right overlay region."""
    width, height = img.size
    left = int(width * 0.60)
    top = int(height * 0.76)
    return img.crop((left, top, width, height))


def _crop_top_center_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop the upper-center overlay region."""
    width, height = img.size
    left = int(width * 0.30)
    right = int(width * 0.70)
    bottom = max(1, int(height * 0.40))
    return img.crop((left, 0, right, bottom))


def _crop_bottom_center_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop the lower-center overlay region."""
    width, height = img.size
    left = int(width * 0.30)
    right = int(width * 0.70)
    top = int(height * 0.76)
    return img.crop((left, top, right, height))


def _crop_left_center_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop the left-center overlay region."""
    width, height = img.size
    right = max(1, int(width * 0.40))
    top = int(height * 0.32)
    bottom = int(height * 0.80)
    return img.crop((0, top, right, bottom))


def _crop_right_center_coordinate_region(img: Image.Image) -> Image.Image:
    """Crop the right-center overlay region."""
    width, height = img.size
    left = int(width * 0.60)
    top = int(height * 0.32)
    bottom = int(height * 0.80)
    return img.crop((left, top, width, bottom))


_ROI_CROPPERS = (
    ("upper-right", _crop_coordinate_region),
    ("lower-left", _crop_bottom_left_coordinate_region),
    ("upper-left", _crop_top_left_coordinate_region),
    ("lower-right", _crop_bottom_right_coordinate_region),
    ("upper-center", _crop_top_center_coordinate_region),
    ("lower-center", _crop_bottom_center_coordinate_region),
    ("left-center", _crop_left_center_coordinate_region),
    ("right-center", _crop_right_center_coordinate_region),
)

# Область, где в прошлый раз нашлись координаты: с неё начинаем перебор.
_preferred_roi: str | None = None

_preferred_roi_lock = threading.Lock()


def _remember_roi(roi_name: str) -> None:
    """Запоминает ROI-область, где нашлись координаты."""

    global _preferred_roi

    with _preferred_roi_lock:
        if _preferred_roi != roi_name:
            logger.info("ROI-память: теперь стартуем с области '%s'", roi_name)
            _preferred_roi = roi_name


def _roi_regions_in_priority_order(
    img: Image.Image,
) -> list[tuple[str, Image.Image]]:
    """Возвращает ROI-области в порядке проверки: запомненная — первой."""

    with _preferred_roi_lock:
        preferred = _preferred_roi

    if preferred is None:
        ordered = list(_ROI_CROPPERS)
    else:
        ordered = [item for item in _ROI_CROPPERS if item[0] == preferred]
        ordered += [item for item in _ROI_CROPPERS if item[0] != preferred]

    return [(name, cropper(img)) for name, cropper in ordered]


def _bbox_to_xyxy(bbox) -> tuple[int, int, int, int] | None:
    """Convert PaddleOCR rectangle or polygon boxes to image coordinates."""
    if bbox is None:
        return None
    try:
        points = np.asarray(bbox, dtype=float).reshape(-1, 2)
        if points.size == 0:
            return None
        x_min, y_min = points.min(axis=0)
        x_max, y_max = points.max(axis=0)
        return int(x_min), int(y_min), int(x_max), int(y_max)
    except (TypeError, ValueError):
        return None


def expand_bbox(
    bbox,
    image_width: int,
    image_height: int,
    expand_x: float = 3.0,
    expand_y: float = 4.0,
):
    """Expand a PaddleOCR box, accepting rec_boxes and polygon formats."""
    bounds = _bbox_to_xyxy(bbox)
    if bounds is None:
        return 0, 0, image_width, image_height
    x_min, y_min, x_max, y_max = bounds
    width, height = max(x_max - x_min, 1), max(y_max - y_min, 1)
    x_min = max(0, int(x_min - width * expand_x))
    x_max = min(image_width, int(x_max + width * expand_x))
    y_min = max(0, int(y_min - height * expand_y))
    y_max = min(image_height, int(y_max + height * expand_y))
    return x_min, y_min, x_max, y_max


def _find_single_coordinate_bbox(ocr_results, coord_status: bool):
    """Return a bbox for text the existing extractors identify as one coordinate."""
    for index, (bbox, text, _) in enumerate(ocr_results):
        variants = [text]
        if index + 1 < len(ocr_results):
            next_text = str(ocr_results[index + 1][1]).strip()
            if re.fullmatch(r"[+\\-]?\d{1,2}", str(text).strip()) and re.match(
                r"\d{4,10}", next_text
            ):
                variants.append(f"{str(text).strip()}{next_text}")
        for variant in variants:
            labeled = debug_extractor.extract_labeled_dms_coordinates(variant)
            original = debug_extractor.extract_coordinates_original(
                variant, coord_status
            )
            improved = debug_extractor.extract_coordinates_improved(
                variant, coord_status
            )
            if len(labeled) == 1 or len(original) == 1 or len(improved) == 1:
                if _bbox_to_xyxy(bbox) is not None:
                    return bbox
    return None


def _translate_ocr_bboxes(ocr_results, offset_x: int, offset_y: int):
    """Translate crop-relative OCR boxes into source image coordinates."""
    translated = []
    for bbox, text, score in ocr_results:
        bounds = _bbox_to_xyxy(bbox)
        if bounds is None:
            translated.append((bbox, text, score))
            continue
        x1, y1, x2, y2 = bounds
        translated.append(
            ((x1 + offset_x, y1 + offset_y, x2 + offset_x, y2 + offset_y), text, score)
        )
    return translated


def _find_coordinate_regint(img: Image.Image) -> Image.Image: ...


def _find_coordinate_pair(
    ocr_results: List[tuple], coord_status: bool
) -> List[str] | None:
    """Ищет готовую пару координат в результате быстрого OCR-прохода."""

    single_coordinates = []

    labeled_coordinates = {}

    for index, (_, text, _) in enumerate(ocr_results):
        text_variants = [text]

        if index + 1 < len(ocr_results):
            next_text = str(ocr_results[index + 1][1]).strip()

            if re.fullmatch(r"[+\\-]?\d{1,2}", str(text).strip()) and re.match(
                r"\d{4,10}", next_text
            ):
                text_variants.append(f"{str(text).strip()}{next_text}")

        original_coordinates = []

        improved_coordinates = []

        for text_variant in text_variants:
            labeled_coordinates.update(
                debug_extractor.extract_labeled_dms_coordinates(text_variant)
            )

            original_coordinates.extend(
                debug_extractor.extract_coordinates_original(text_variant, coord_status)
            )

            improved_coordinates.extend(
                debug_extractor.extract_coordinates_improved(text_variant, coord_status)
            )

        original_coordinates = list(dict.fromkeys(original_coordinates))

        improved_coordinates = list(dict.fromkeys(improved_coordinates))

        if len(original_coordinates) == 2:
            return [coordinate.replace(",", ".") for coordinate in original_coordinates]

        if len(improved_coordinates) == 2:
            return [
                coordinate.replace(",", ".").lstrip("+")
                for coordinate in improved_coordinates
            ]

        if len(original_coordinates) == 1:
            single_coordinates.append(original_coordinates[0])

        elif len(improved_coordinates) == 1:
            single_coordinates.append(improved_coordinates[0])

    if {"lat", "long"}.issubset(labeled_coordinates):
        return [labeled_coordinates["lat"], labeled_coordinates["long"]]

    if len(single_coordinates) == 2:
        return [coordinate.replace(",", ".") for coordinate in single_coordinates]

    return None


async def process_img(
    img_link: str,
    semaphore: asyncio.Semaphore,
    coord_status: bool = False,
    ocr_engine: str | None = None,
) -> dict | str | None:
    async with semaphore:
        try:
            logger.info(f"=== ОБРАБОТКА ИЗОБРАЖЕНИЯ: {img_link} ===")

            if "%IMAGE_EXT%" in img_link:
                img_link = img_link.replace("%IMAGE_EXT%", "jpg")

            async with aiohttp.ClientSession() as session:
                async with session.get(img_link, ssl=ctx) as response:
                    if response.status == 200:
                        img_data = await response.read()

                        logger.debug(
                            f"Изображение загружено успешно, размер: {len(img_data)} байт"
                        )

                    else:
                        logger.error(f"Ошибка загрузки изображения: {response.status}")

                        return f"Ошибка - {img_link}"

            img = Image.open(BytesIO(img_data))

            # Probe the eight edge and corner regions before the full-resolution frame.
            roi_started_at = time.perf_counter()
            roi_coordinates = None
            fast_roi_passes = 0
            for roi_name, roi in _roi_regions_in_priority_order(img):
                roi_processed = debug_extractor.enhance_image_quality(roi)
                roi_results = await _ocr_extract(roi_processed, engine=ocr_engine)
                fast_roi_passes += 1
                roi_coordinates = _find_coordinate_pair(roi_results, coord_status)
                logger.debug(
                    "Быстрый ROI OCR: region=%s blocks=%s found=%s",
                    roi_name,
                    len(roi_results),
                    roi_coordinates is not None,
                )
                if roi_coordinates is not None:
                    _remember_roi(roi_name)
                    logger.info(
                        "Координаты найдены в ROI: region=%s passes=%s elapsed=%.3fs",
                        roi_name,
                        fast_roi_passes,
                        time.perf_counter() - roi_started_at,
                    )
                    return {img_link: roi_coordinates}

            # OCR the full image only when no edge or corner region produced a pair.
            img_processed = debug_extractor.enhance_image_quality(img)
            ocr_results = await _ocr_extract(img_processed, engine=ocr_engine)
            roi_coordinates = _find_coordinate_pair(ocr_results, coord_status)
            roi_passes = fast_roi_passes + 1
            if roi_coordinates is None:
                candidate_bbox = _find_single_coordinate_bbox(ocr_results, coord_status)
                for _ in range(2):
                    if candidate_bbox is None:
                        break
                    left, top, right, bottom = expand_bbox(
                        candidate_bbox, img.width, img.height
                    )
                    if right <= left or bottom <= top:
                        break
                    crop = img.crop((left, top, right, bottom))
                    crop_processed = debug_extractor.enhance_image_quality(crop)
                    crop_results = await _ocr_extract(
                        crop_processed, engine=ocr_engine
                    )
                    roi_passes += 1
                    roi_coordinates = _find_coordinate_pair(crop_results, coord_status)
                    if roi_coordinates is not None:
                        break
                    translated_results = _translate_ocr_bboxes(crop_results, left, top)
                    candidate_bbox = _find_single_coordinate_bbox(
                        translated_results, coord_status
                    )
            logger.info(
                "Полный OCR и локальный поиск: passes=%s blocks=%s elapsed=%.3fs found=%s",
                roi_passes,
                len(ocr_results),
                time.perf_counter() - roi_started_at,
                roi_coordinates is not None,
            )
            if roi_coordinates is not None:
                return {img_link: roi_coordinates}

            # Keep the existing upscale and original-image passes when no pair is found.
            if _find_coordinate_pair(ocr_results, coord_status) is None:
                h, w = img_processed.shape[:2]
                upscaled = np.array(
                    Image.fromarray(img_processed).resize(
                        (w * 2, h * 2), Image.Resampling.LANCZOS
                    )
                )
                upscale_ocr_results = await _ocr_extract(
                    upscaled, side_len=2048, engine=ocr_engine
                )
                upscale_coordinates = _find_coordinate_pair(
                    upscale_ocr_results, coord_status
                )
                if upscale_coordinates is not None:
                    return {img_link: upscale_coordinates}
                if upscale_ocr_results:
                    ocr_results = upscale_ocr_results
                original_rgb = np.array(img.convert("RGB"))
                original_ocr_results = await _ocr_extract(
                    original_rgb, engine=ocr_engine
                )
                original_coordinates = _find_coordinate_pair(
                    original_ocr_results, coord_status
                )
                if original_coordinates is not None:
                    return {img_link: original_coordinates}
                if original_ocr_results:
                    ocr_results = original_ocr_results
            logger.info(f"Распознано текстовых блоков: {len(ocr_results)}")

            two_cords = []

            coordinates = {}

            labeled_coordinates = {}

            # ТЕСТ: сравниваем оба метода

            all_original_coords = []

            all_improved_coords = []

            for i, line in enumerate(ocr_results):
                bbox, text, confidence = line

                logger.info(f"Блок {i}: '{text}' (уверенность: {confidence:.2f})")

                text_variants = [text]

                if i + 1 < len(ocr_results):
                    next_text = str(ocr_results[i + 1][1]).strip()

                    if re.fullmatch(r"[+\\-]?\d{1,2}", str(text).strip()) and re.match(
                        r"\d{4,10}", next_text
                    ):
                        merged_text = f"{str(text).strip()}{next_text}"

                        text_variants.append(merged_text)

                        logger.debug(
                            f"СКЛЕЙКА БЛОКОВ: '{text}' + '{next_text}' -> '{merged_text}'"
                        )

                original_coords = []

                improved_coords = []

                for text_variant in text_variants:
                    labeled_coordinates.update(
                        debug_extractor.extract_labeled_dms_coordinates(text_variant)
                    )

                    # ОРИГИНАЛЬНЫЙ МЕТОД

                    original_variant = debug_extractor.extract_coordinates_original(
                        text_variant, coord_status
                    )

                    original_coords.extend(original_variant)

                    # УЛУЧШЕННЫЙ МЕТОД

                    improved_variant = debug_extractor.extract_coordinates_improved(
                        text_variant, coord_status
                    )

                    improved_coords.extend(improved_variant)

                original_coords = list(dict.fromkeys(original_coords))

                improved_coords = list(dict.fromkeys(improved_coords))

                all_original_coords.extend(original_coords)

                all_improved_coords.extend(improved_coords)

                # Оригинальная логика обработки

                if len(original_coords) == 2:
                    original_coords[0] = original_coords[0].replace(",", ".")

                    original_coords[1] = original_coords[1].replace(",", ".")

                    coordinates[img_link] = original_coords

                    logger.info(
                        f"ОРИГИНАЛЬНЫЙ МЕТОД НАШЕЛ 2 КООРДИНАТЫ: {original_coords}"
                    )

                    continue

                # Фолбэк: если оригинальный regex не нашел пару, используем расширенный.

                if len(improved_coords) == 2:
                    improved_coords[0] = improved_coords[0].replace(",", ".")

                    improved_coords[1] = improved_coords[1].replace(",", ".")

                    coordinates[img_link] = improved_coords

                    logger.info(
                        f"УЛУЧШЕННЫЙ МЕТОД НАШЕЛ 2 КООРДИНАТЫ: {improved_coords}"
                    )

                    continue

                if len(original_coords) == 1:
                    two_cords.append(original_coords)

                    continue

                if len(improved_coords) == 1:
                    two_cords.append(improved_coords)

                    continue

            # Сравниваем результаты

            logger.info(f"=== РЕЗУЛЬТАТЫ ДЛЯ {img_link} ===")

            logger.info(f"Оригинальный метод: {all_original_coords}")

            logger.info(f"Улучшенный метод: {all_improved_coords}")

            logger.info(f"Two_cords: {two_cords}")

            if {"lat", "long"}.issubset(labeled_coordinates):
                ready_coords = [
                    labeled_coordinates["lat"],
                    labeled_coordinates["long"],
                ]

                logger.info(f"DMS-МЕТОД НАШЕЛ ПОДПИСАННЫЕ КООРДИНАТЫ: {ready_coords}")

                return {img_link: ready_coords}

            if coordinates:
                logger.info(f"ВОЗВРАЩАЕМ КООРДИНАТЫ: {coordinates[img_link]}")

                return coordinates

            # Оригинальная логика возврата (фолбэк, если полная пара не была найдена)

            if len(two_cords) == 2:
                ready_coords = []

                for cord_pair in two_cords:
                    if cord_pair:
                        ready_coords.append(cord_pair[0].replace(",", "."))

                if len(ready_coords) == 2:
                    logger.info(f"ВОЗВРАЩАЕМ КООРДИНАТЫ ИЗ TWO_CORDS: {ready_coords}")

                    return {img_link: ready_coords}

            logger.info("КООРДИНАТЫ НЕ НАЙДЕНЫ")

            return None

        except asyncio.TimeoutError:
            logger.error(f"Таймаут при обработке {img_link}")

            return f"Таймаут - {img_link}"

        except Exception as e:
            logger.error(f"Ошибка обработки {img_link}: {str(e)}", exc_info=True)

            return f"Ошибка обработки - {img_link}: {str(e)}"


task_list = set()


class TaskLogFilter(logging.Filter):
    """Пропускает в файл только логи текущей OCR-задачи."""

    def __init__(self, context_id: str):
        super().__init__()

        self.context_id = context_id

    def filter(self, record: logging.LogRecord) -> bool:
        return ocr_log_context.get() == self.context_id


def create_task_log_handler(
    log_path: str | Path, context_id: str
) -> logging.FileHandler:
    """Создаёт файловый handler для одной OCR-задачи."""

    path = Path(log_path)

    path.parent.mkdir(parents=True, exist_ok=True)

    handler = logging.FileHandler(path, mode="w", encoding="utf-8")

    handler.setLevel(logging.DEBUG)

    handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))

    handler.addFilter(TaskLogFilter(context_id))

    return handler


async def check_img(
    img_urls: list,
    coord_status: bool = False,
    diagnostic_log_path: str | Path | None = None,
    ocr_engine: str | None = None,
) -> list:
    """PaddleOCR PP-OCRv6 смотрит фотографию и ищет координаты на нём"""

    if diagnostic_log_path is None:
        return await _check_img(img_urls, coord_status, ocr_engine)

    context_id = uuid4().hex

    context_token = ocr_log_context.set(context_id)

    handler = create_task_log_handler(diagnostic_log_path, context_id)

    logger.addHandler(handler)

    try:
        logger.info(
            "Начата OCR-задача: images=%s coord_status=%s engine=%s",
            len(img_urls),
            coord_status,
            ocr_engine or OCR_ENGINE,
        )

        return await _check_img(img_urls, coord_status, ocr_engine)

    finally:
        logger.info("Завершена OCR-задача")

        logger.removeHandler(handler)

        handler.close()

        ocr_log_context.reset(context_token)


async def _check_img(
    img_urls: list, coord_status: bool = False, ocr_engine: str | None = None
) -> list:
    """Запускает OCR для списка изображений."""

    started_at = time.perf_counter()

    semaphore = asyncio.Semaphore(max(4, OCR_WORKERS * 2))

    tasks = [
        asyncio.create_task(
            process_img(img_link, semaphore, coord_status, ocr_engine)
        )
        for img_link in img_urls
    ]

    for task in tasks:
        task_list.add(task)

    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)

    finally:
        for task in tasks:
            task_list.discard(task)

    coordinates = {}

    stats = {
        "total": len(img_urls),
        "success": 0,
        "errors": 0,
        "with_coords": 0,
    }

    for result in results:
        if isinstance(result, Exception):
            logger.error(f"Ошибка: {result}")

            stats["errors"] += 1

        elif isinstance(result, dict):
            coordinates.update(result)

            stats["success"] += 1

            stats["with_coords"] += 1

            logger.info(f"Успешно обработан с координатами: {list(result.keys())[0]}")

        elif isinstance(result, str) and result.startswith("Ошибка"):
            logger.error(f"Ошибка обработки: {result}")

            stats["errors"] += 1

        else:
            stats["success"] += 1

            logger.info("Обработан без координат")

    logger.info("=== ИТОГОВАЯ СТАТИСТИКА ===")

    logger.info(f"Обработано: {stats['success']}/{stats['total']}")

    logger.info(f"С координатами: {stats['with_coords']}")

    logger.info(f"Ошибок: {stats['errors']}")

    elapsed = time.perf_counter() - started_at

    logger.info(
        "OCR завершён: elapsed=%.1fs engine=%s workers=%s",
        elapsed,
        ocr_engine or OCR_ENGINE,
        OCR_WORKERS,
    )

    return [coordinates, f"{len(coordinates)}/{len(img_urls)} ({elapsed:.0f} с)"]


async def stop() -> str:
    """Остановка обработки фотографий"""

    active_tasks = {task for task in task_list if not task.done()}

    if active_tasks:
        for task in active_tasks:
            task.cancel()

        for task in active_tasks:
            task_list.discard(task)

        _shutdown_ocr_pool()

        return "Остановлено"

    return "Никаких задач сейчас нет"
