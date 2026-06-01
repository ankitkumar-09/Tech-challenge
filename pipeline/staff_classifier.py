"""
Staff vs. customer classification for the Store Intelligence pipeline.

Primary method: HSV colour-histogram analysis of person crops combined
with positional heuristics (e.g. behind billing counter for an extended
duration).  CLIP is used as an optional enhancement when available.

This design avoids heavy model downloads during Docker build.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Number of histogram bins for H, S, V channels
_H_BINS = 30
_S_BINS = 32
_V_BINS = 32

# Minimum crop size (pixels) to attempt classification
_MIN_CROP_SIDE = 20

# Thresholds
_POSITION_STAFF_SECONDS = 120  # seconds behind billing counter → staff
_HISTOGRAM_SIMILARITY_THRESHOLD = 0.70  # correlation score for uniform match
_STAFF_CONFIDENCE_BOOST = 0.15  # added when position heuristic agrees


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _compute_hsv_histogram(crop: np.ndarray) -> Optional[np.ndarray]:
    """Compute a normalised 3-channel HSV histogram from an image crop."""
    if crop is None or crop.size == 0:
        return None
    h, w = crop.shape[:2]
    if h < _MIN_CROP_SIDE or w < _MIN_CROP_SIDE:
        return None

    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)

    # Focus on upper-body (top 60%) which typically shows uniform
    upper = hsv[: int(h * 0.6), :]

    hist = cv2.calcHist(
        [upper],
        [0, 1, 2],
        None,
        [_H_BINS, _S_BINS, _V_BINS],
        [0, 180, 0, 256, 0, 256],
    )
    cv2.normalize(hist, hist, 0, 1, cv2.NORM_MINMAX)
    return hist


def _histogram_correlation(h1: np.ndarray, h2: np.ndarray) -> float:
    """Return the correlation between two histograms (range -1..1)."""
    return float(cv2.compareHist(h1, h2, cv2.HISTCMP_CORREL))


def _dominant_hue_saturation(crop: np.ndarray) -> Tuple[float, float]:
    """Return (dominant_hue_deg, mean_saturation) for a crop.

    Useful for checking if clothing is a uniform colour.
    """
    if crop is None or crop.size == 0:
        return (0.0, 0.0)

    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    h, w = hsv.shape[:2]
    upper = hsv[: int(h * 0.6), :]

    # Hue histogram (1D)
    h_hist = cv2.calcHist([upper], [0], None, [180], [0, 180])
    dominant_hue = float(np.argmax(h_hist))
    mean_sat = float(np.mean(upper[:, :, 1]))
    return dominant_hue, mean_sat


# ---------------------------------------------------------------------------
# StaffClassifier
# ---------------------------------------------------------------------------

class StaffClassifier:
    """Classifies tracked persons as staff or customer.

    Strategy (layered):
    1. **HSV histogram** – build a staff-uniform template from the first
       few billing-zone detections.  New crops are compared against it.
    2. **Position heuristic** – anyone present in the BILLING zone for
       >``_POSITION_STAFF_SECONDS`` seconds is presumed staff.
    3. **CLIP** *(optional)* – if ``transformers`` is installed, use CLIP
       zero-shot ``["store employee in uniform", "customer shopping"]``
       to refine confidence.

    Once a track is classified as staff the label is *sticky*.
    """

    def __init__(self) -> None:
        # track_id -> (is_staff, confidence)
        self._cache: Dict[int, Tuple[bool, float]] = {}

        # Staff uniform template histogram (learned online)
        self._uniform_templates: List[np.ndarray] = []
        self._uniform_hues: List[float] = []
        self._max_templates = 5

        # Position tracking: track_id -> total seconds in billing zone
        self._billing_time: Dict[int, float] = defaultdict(float)

        # CLIP model (lazy loaded)
        self._clip_model = None
        self._clip_processor = None
        self._clip_available: Optional[bool] = None

    # ---- CLIP (optional) -------------------------------------------------

    def _try_load_clip(self) -> bool:
        """Attempt to load CLIP.  Returns True on success."""
        if self._clip_available is not None:
            return self._clip_available
        try:
            from transformers import CLIPModel, CLIPProcessor

            self._clip_processor = CLIPProcessor.from_pretrained(
                "openai/clip-vit-base-patch32"
            )
            self._clip_model = CLIPModel.from_pretrained(
                "openai/clip-vit-base-patch32"
            )
            self._clip_available = True
            logger.info("CLIP model loaded for staff classification enhancement")
        except Exception as exc:
            self._clip_available = False
            logger.info("CLIP not available (%s) – using histogram + heuristics only", exc)
        return self._clip_available  # type: ignore[return-value]

    def _clip_classify(self, crop: np.ndarray) -> Tuple[bool, float]:
        """Use CLIP zero-shot to classify staff vs customer."""
        try:
            from PIL import Image

            img = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            texts = ["a store employee wearing a uniform", "a customer shopping in a store"]
            inputs = self._clip_processor(text=texts, images=img, return_tensors="pt", padding=True)  # type: ignore[misc]
            outputs = self._clip_model(**inputs)  # type: ignore[misc]
            logits = outputs.logits_per_image.softmax(dim=1)
            # Get probability for "store employee wearing a uniform"
            staff_prob = logits[0][0].item()
            return (staff_prob > 0.55, staff_prob)
        except Exception:
            return (False, 0.5)

    # ---- uniform template learning ---------------------------------------

    def learn_uniform(self, crop: np.ndarray) -> None:
        """Feed a known staff crop to build the uniform template."""
        hist = _compute_hsv_histogram(crop)
        if hist is None:
            return
        hue, _ = _dominant_hue_saturation(crop)
        if len(self._uniform_templates) < self._max_templates:
            self._uniform_templates.append(hist)
            self._uniform_hues.append(hue)
            logger.debug(
                "Learned uniform template %d (hue=%.0f)",
                len(self._uniform_templates),
                hue,
            )

    def _match_uniform(self, crop: np.ndarray) -> Tuple[bool, float]:
        """Compare crop against stored uniform templates."""
        if not self._uniform_templates:
            return (False, 0.5)
        hist = _compute_hsv_histogram(crop)
        if hist is None:
            return (False, 0.5)

        best_score = max(
            _histogram_correlation(hist, t) for t in self._uniform_templates
        )
        is_match = best_score >= _HISTOGRAM_SIMILARITY_THRESHOLD
        confidence = min(1.0, max(0.0, 0.5 + (best_score - 0.5)))
        return (is_match, confidence)

    # ---- position heuristic ----------------------------------------------

    def update_billing_time(self, track_id: int, delta_seconds: float) -> None:
        """Accumulate time a track has spent in the billing zone."""
        self._billing_time[track_id] += delta_seconds

    def _position_is_staff(self, track_id: int) -> Tuple[bool, float]:
        """Check if the track has been in billing zone long enough to be staff."""
        total = self._billing_time.get(track_id, 0.0)
        if total >= _POSITION_STAFF_SECONDS:
            conf = min(1.0, 0.75 + (total - _POSITION_STAFF_SECONDS) / 600)
            return (True, conf)
        return (False, 0.5)

    # ---- main classify ---------------------------------------------------

    def classify(
        self,
        track_id: int,
        crop: Optional[np.ndarray] = None,
    ) -> Tuple[bool, float]:
        """Return ``(is_staff, confidence)`` for a given track.

        The result is *sticky*: once a track is classified as staff, it
        remains staff for the rest of the session.

        Parameters
        ----------
        track_id : int
            Ultralytics tracker ID.
        crop : np.ndarray | None
            BGR image crop of the person bounding box.
        """
        # Sticky staff
        if track_id in self._cache and self._cache[track_id][0]:
            return self._cache[track_id]

        is_staff = False
        confidence = 0.5

        # Layer 1: position heuristic
        pos_staff, pos_conf = self._position_is_staff(track_id)
        if pos_staff:
            is_staff = True
            confidence = pos_conf

        # Layer 2: histogram uniform match
        if crop is not None:
            hist_staff, hist_conf = self._match_uniform(crop)
            if hist_staff:
                is_staff = True
                confidence = max(confidence, hist_conf)
                if pos_staff:
                    confidence = min(1.0, confidence + _STAFF_CONFIDENCE_BOOST)

        # Layer 3: CLIP enhancement (only if still uncertain)
        if crop is not None and not is_staff and confidence < 0.65:
            if self._try_load_clip():
                clip_staff, clip_conf = self._clip_classify(crop)
                if clip_staff and clip_conf > 0.6:
                    is_staff = True
                    confidence = clip_conf

        # If classified as staff via position, also learn uniform
        if is_staff and crop is not None and pos_staff:
            self.learn_uniform(crop)

        result = (is_staff, round(confidence, 2))
        self._cache[track_id] = result
        return result

    def get_cached(self, track_id: int) -> Tuple[bool, float]:
        """Return cached classification, defaulting to (False, 0.5)."""
        return self._cache.get(track_id, (False, 0.5))

    def remove_track(self, track_id: int) -> None:
        """Clean up when a track is lost."""
        # Don't remove from cache – we keep classification for re-ID
        self._billing_time.pop(track_id, None)
