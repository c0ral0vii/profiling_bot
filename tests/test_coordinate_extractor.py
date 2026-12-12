import asyncio
import importlib
import sys
from types import ModuleType

from PIL import Image


class PaddleOCRStub:
    def __init__(self, **kwargs):
        pass


paddleocr_stub = ModuleType("paddleocr")
paddleocr_stub.PaddleOCR = PaddleOCRStub
sys.modules["paddleocr"] = paddleocr_stub

ocr_main = importlib.import_module("ocr.main")


def test_extracts_coordinates_with_explicit_plus_signs():
    text = "+56.827298,+35.927153"

    assert ocr_main.debug_extractor.extract_coordinates_improved(text) == [
        "56.827298",
        "35.927153",
    ]


def test_date_in_same_ocr_block_does_not_hide_coordinates():
    text = "03/12/2026 +56.827298,+35.927153 address"

    assert ocr_main.debug_extractor.extract_coordinates_original(text) == [
        "+56.827298",
        "+35.927153",
    ]
    assert ocr_main.debug_extractor.extract_coordinates_improved(text) == [
        "56.827298",
        "35.927153",
    ]


def test_keeps_previous_coordinate_formats():
    extractor = ocr_main.debug_extractor

    assert extractor.extract_coordinates_improved("55.814349,37.242142") == [
        "55.814349",
        "37.242142",
    ]
    assert extractor.extract_coordinates_improved("55:814349|37:242142") == [
        "55.814349",
        "37.242142",
    ]
    assert extractor.extract_coordinates_improved("-55.814349,-37.242142") == [
        "-55.814349",
        "-37.242142",
    ]


def test_blacklisted_value_is_still_rejected():
    extractor = ocr_main.debug_extractor

    assert extractor.is_false_positive("height 55.814349m", "55.814349")
    assert extractor.is_false_positive("accuracy 55.814349%", "55.814349")


def test_check_img_writes_separate_diagnostic_log(monkeypatch, tmp_path):
    async def check_img_stub(img_urls, coord_status, ocr_engine=None):
        ocr_main.logger.info("OCR test entry")
        return [{"photo.jpg": ["56.827298", "35.927153"]}, "1/1"]

    monkeypatch.setattr(ocr_main, "_check_img", check_img_stub)
    log_path = tmp_path / "ocr.log"

    result = asyncio.run(
        ocr_main.check_img(["photo.jpg"], diagnostic_log_path=log_path)
    )

    assert result[-1] == "1/1"
    log_text = log_path.read_text(encoding="utf-8")
    assert "Начата OCR-задача" in log_text
    assert "OCR test entry" in log_text
    assert "Завершена OCR-задача" in log_text


def test_parallel_tasks_do_not_mix_diagnostic_logs(monkeypatch, tmp_path):
    async def check_img_stub(img_urls, coord_status, ocr_engine=None):
        logger_message = f"processing {img_urls[0]}"
        ocr_main.logger.info(logger_message)
        await asyncio.sleep(0)
        return [{}, "0/1"]

    async def run_parallel_checks():
        await asyncio.gather(
            ocr_main.check_img(
                ["first.jpg"],
                diagnostic_log_path=tmp_path / "first.log",
            ),
            ocr_main.check_img(
                ["second.jpg"],
                diagnostic_log_path=tmp_path / "second.log",
            ),
        )

    monkeypatch.setattr(ocr_main, "_check_img", check_img_stub)
    asyncio.run(run_parallel_checks())

    first_log = (tmp_path / "first.log").read_text(encoding="utf-8")
    second_log = (tmp_path / "second.log").read_text(encoding="utf-8")
    assert "first.jpg" in first_log
    assert "second.jpg" not in first_log
    assert "second.jpg" in second_log
    assert "first.jpg" not in second_log


def test_coordinate_roi_uses_upper_right_image_region():
    image = Image.new("RGB", (100, 50))

    roi = ocr_main._crop_coordinate_region(image)

    assert roi.size == (55, 20)


def test_fast_ocr_pass_extracts_coordinate_pair():
    ocr_results = [
        (None, "05/12/2026", 0.99),
        (None, "+56.858406,+35.881943 ±25.79m", 0.99),
        (None, "Учительская улица, 49", 0.99),
    ]

    assert ocr_main._find_coordinate_pair(ocr_results, False) == [
        "+56.858406",
        "+35.881943",
    ]


def test_ocr_pool_is_not_created_on_import():
    assert ocr_main._ocr_pool is None


def test_ocr_worker_count_is_positive_and_bounded():
    assert 1 <= ocr_main.OCR_WORKERS <= 3


def test_ocr_extract_runs_in_process_for_single_worker(monkeypatch):
    sentinel = [(None, "55.000000", 1.0)]
    monkeypatch.setattr(ocr_main, "OCR_WORKERS", 1)
    monkeypatch.setattr(
        ocr_main, "_predict_ocr", lambda image, side_len=1536: "raw-result"
    )
    monkeypatch.setattr(ocr_main, "_extract_ocr_results", lambda raw: sentinel)

    result = asyncio.run(
        ocr_main._ocr_extract(None, side_len=960, engine="paddle")
    )

    assert result == sentinel


def test_default_engine_is_rapidocr():
    assert ocr_main.OCR_ENGINE == "rapidocr"


def test_rapidocr_results_are_normalized(monkeypatch):
    calls = {}

    class FakeRapidOCR:
        def __call__(self, image, use_det=True, use_cls=True, use_rec=True):
            calls["use_cls"] = use_cls
            return (
                [
                    [[0, 0], [10, 0], [10, 5], [0, 5]],
                    "+56.858406,+35.881943",
                    0.97,
                ],
            ), [0.1]

    monkeypatch.setattr(ocr_main, "_get_rapidocr", lambda: FakeRapidOCR())

    result = ocr_main._predict_rapidocr(None)

    assert result == [
        ([[0, 0], [10, 0], [10, 5], [0, 5]], "+56.858406,+35.881943", 0.97)
    ]
    assert calls["use_cls"] is False


def test_ocr_extract_routes_to_rapidocr(monkeypatch):
    sentinel = [(None, "13.000000", 1.0)]
    monkeypatch.setattr(ocr_main, "OCR_WORKERS", 1)
    monkeypatch.setattr(
        ocr_main, "_predict_rapidocr", lambda image, side_len=1536: sentinel
    )

    result = asyncio.run(ocr_main._ocr_extract(None, engine="rapidocr"))

    assert result == sentinel


def test_predict_rapidocr_handles_empty_result(monkeypatch):
    class EmptyRapidOCR:
        def __call__(self, image, use_det=True, use_cls=True, use_rec=True):
            return None, None

    monkeypatch.setattr(ocr_main, "_get_rapidocr", lambda: EmptyRapidOCR())

    assert ocr_main._predict_rapidocr(None) == []


def test_roi_priority_uses_default_order_without_memory(monkeypatch):
    monkeypatch.setattr(ocr_main, "_preferred_roi", None)

    regions = ocr_main._roi_regions_in_priority_order(Image.new("RGB", (100, 50)))

    assert [name for name, _ in regions][:2] == ["upper-right", "lower-left"]
    assert len(regions) == 8


def test_roi_priority_starts_with_remembered_region(monkeypatch):
    monkeypatch.setattr(ocr_main, "_preferred_roi", "lower-center")

    names = [
        name
        for name, _ in ocr_main._roi_regions_in_priority_order(
            Image.new("RGB", (100, 50))
        )
    ]

    assert names[0] == "lower-center"
    assert len(names) == 8
    assert len(set(names)) == 8


def test_remember_roi_updates_preference(monkeypatch):
    monkeypatch.setattr(ocr_main, "_preferred_roi", None)

    ocr_main._remember_roi("right-center")

    assert ocr_main._preferred_roi == "right-center"
