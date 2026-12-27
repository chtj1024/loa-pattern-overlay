"""Windows 내장 OCR(Windows.Media.Ocr) 래퍼 + 로스트아크 보스 UI 전용 파싱."""
import asyncio
import re
from collections import Counter
from difflib import SequenceMatcher

import numpy as np
from PIL import Image, ImageOps

from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter


def _make_engine(tag):
    lang = Language(tag)
    if not OcrEngine.is_language_supported(lang):
        return None
    return OcrEngine.try_create_from_language(lang)


def normalize(text: str) -> str:
    """비교용: 한글/영문/숫자만 남김."""
    return re.sub(r"[^0-9A-Za-z가-힣]", "", text)


def _to_bw(img: Image.Image, mode: str) -> np.ndarray:
    """글자는 검게, 배경은 희게 바꾼 흑백 배열 (원본 크기)."""
    a = np.asarray(img.convert("RGB")).astype(np.int16)
    if mode == "white":      # 흰 글씨 (줄 수)
        return np.where(a.min(axis=2) > 140, 0, 255).astype(np.uint8)
    if mode == "red":        # 붉은 글씨 (보스 이름)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        return np.where((r > 100) & (r - g > 30) & (r - b > 30), 0, 255).astype(np.uint8)
    return (255 - a.max(axis=2)).astype(np.uint8)  # 가장 밝은 채널 반전 (색 무관)


def _enlarge(bw: np.ndarray, scale: int) -> Image.Image:
    h, w = bw.shape
    pil = Image.fromarray(bw).resize((w * scale, h * scale), Image.LANCZOS)
    return ImageOps.expand(pil, border=30, fill=255)


_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "D": "0", "I": "1", "l": "1", "|": "1",
                            "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2"})


def parse_bars(text: str):
    t = text.translate(_DIGIT_FIX)
    m = re.search(r"[Xx×]\s*(\d{1,4})", t) or re.search(r"(\d{1,4})", t)
    return int(m.group(1)) if m else None


class Ocr:
    def __init__(self):
        self.ko = _make_engine("ko")
        if self.ko is None:
            raise RuntimeError(
                "Windows 한국어 OCR이 없습니다.\n설정 > 시간 및 언어 > 언어 및 지역 > 한국어 > "
                "언어 옵션에서 '광학 문자 인식'을 설치하세요."
            )
        self.en = _make_engine("en-US") or self.ko
        self._loop = asyncio.new_event_loop()
        self._cache = {}  # (엔진, 방식, 배율, 크기) → (직전 흑백 이미지, 읽은 글자)

    def recognize(self, engine, img: Image.Image) -> str:
        img = img.convert("RGBA")
        writer = DataWriter()
        writer.write_bytes(img.tobytes())
        bmp = SoftwareBitmap.create_copy_with_alpha_from_buffer(
            writer.detach_buffer(), BitmapPixelFormat.RGBA8, img.width, img.height,
            BitmapAlphaMode.PREMULTIPLIED,
        )

        async def run():
            return await engine.recognize_async(bmp)

        result = self._loop.run_until_complete(run())
        return " ".join(line.text for line in result.lines)

    def _read(self, lang, img: Image.Image, mode, scale) -> str:
        """전처리 후 OCR. 전처리 결과가 직전과 완전히 같으면 OCR 없이 직전 글자를 반환."""
        bw = _to_bw(img, mode)
        key, pixels = (lang, mode, scale, bw.shape), bw.tobytes()
        cached = self._cache.get(key)
        if cached is not None and cached[0] == pixels:
            return cached[1]
        text = self.recognize(self.en if lang == "en" else self.ko, _enlarge(bw, scale))
        self._cache[key] = (pixels, text)
        return text

    def read_name(self, img: Image.Image, candidates, modes=("gray", "red"), known=None,
                  known_score=0.6):
        """글자를 읽어 candidates 중 가장 비슷한 것을 반환. (이름|None, 점수, 원문)
        known(지금 표시 중인 이름)이 known_score 이상으로, 다른 후보와 뚜렷한 차이로 다시
        읽히면 나머지 방식은 생략."""
        best = (None, 0.0, "")
        for mode in modes:
            raw = self._read("ko", img, mode, 3)
            got = normalize(raw)
            if not got:
                continue
            scores = {c: SequenceMatcher(None, got, normalize(c)).ratio() for c in candidates}
            for cand, score in scores.items():
                if score > best[1]:
                    best = (cand, score, raw)
            if best[1] >= 0.85:
                break
            if known in scores and scores[known] >= known_score:
                others = max((s for c, s in scores.items() if c != known), default=0.0)
                if scores[known] - others >= 0.2:
                    break
            if best[0] is None:
                best = (None, 0.0, raw)
        return best

    def read_title(self, img: Image.Image, candidates, known=None, known_score=0.6):
        """왼쪽 위 콘텐츠 제목 (예: 종막 : 최후의 날)."""
        return self.read_name(img, candidates, modes=("white", "gray"), known=known,
                              known_score=known_score)

    @staticmethod
    def read_gate(img: Image.Image):
        """관문 진행 표시에서 초록 체크(V) 개수를 세어 현재 관문 번호를 반환.
        관문 표시가 접혀 있어 판단할 수 없으면 None."""
        a = np.asarray(img.convert("RGB")).astype(np.int16)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        green = (g > 150) & (g - r > 50) & (g - b > 60)
        blue = (b > 200) & (b - r > 100)
        if green.sum() < 20 and blue.sum() < 200:
            return None
        # 초록 픽셀이 있는 열을 가로로 묶어 체크 표시 개수 세기
        cols = np.nonzero(green.sum(axis=0) >= 1)[0]
        checks, run_start, prev = 0, None, None
        for c in cols:
            if prev is None or c - prev > 8:
                if run_start is not None and prev - run_start >= 6:
                    checks += 1
                run_start = c
            prev = c
        if run_start is not None and prev - run_start >= 6:
            checks += 1
        return checks + 1

    @staticmethod
    def is_hidden_hp_bar(img: Image.Image) -> bool:
        """피통이 ??? 상태(체력 비공개)인지. 이때 막대는 색 없이 고른 회색이다.
        (일반 피통은 빨강/주황/초록 등 색이 진하고, 게임 화면은 밝기가 고르지 않음)"""
        a = np.asarray(img.convert("RGB")).astype(np.int16)
        if a.size == 0:
            return False
        saturation = float((a.max(axis=2) - a.min(axis=2)).mean())
        lum = a.mean(axis=2)
        chunks = np.array_split(lum.mean(axis=0), 10)  # 가로 10구간 평균 밝기
        evenness = float(np.std([c.mean() for c in chunks]))
        return saturation < 12 and evenness < 10 and 35 < float(lum.mean()) < 160

    def read_bars(self, img: Image.Image):
        """줄 수 영역을 여러 방식으로 읽고 다수결. (줄수|None, 원문들)
        앞의 두 방식이 같은 값을 읽으면 이미 다수이므로 가장 느린 세 번째는 생략."""
        votes, raws = [], []
        for lang, scale in (("en", 2), ("ko", 2), ("ko", 4)):
            raw = self._read(lang, img, "white", scale)
            raws.append(raw)
            v = parse_bars(raw)
            if v is not None:
                votes.append(v)
                if votes.count(v) == 2:
                    break
        if not votes:
            return None, raws
        value, count = Counter(votes).most_common(1)[0]
        if count == 1 and len(votes) > 1:
            return None, raws  # 의견이 모두 다르면 신뢰 안 함
        return value, raws
