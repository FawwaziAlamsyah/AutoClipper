"""Facecam Detector Service — AI-based Smart Face-Centered Scanner for Gaming Streams.

Mendeteksi posisi & ukuran wajah streamer di seluruh tepi frame menggunakan
zona overlap (termasuk tengah-kiri dan tengah-kanan agar wajah di garis y=50%
tidak terbelah):
- bottom_left, mid_left, top_left
- bottom_right, mid_right, top_right
- top_center, bottom_center (fallback bila tidak ditemukan di sisi kiri/kanan)
- none (tidak ada webcam / gameplay murni)

Hasil pemindaian menyertakan koordinat pusat wajah (`center`), ukuran wajah
(`face_bbox`), dan rasio frame (`frame_aspect`) sehingga crop panel atas
`1080x800` langsung terpusat ke wajah player tanpa kepotong atau gepeng.
"""

import logging
import math
from pathlib import Path
from statistics import median
from typing import Literal

import cv2
import mediapipe as mp
from mediapipe.tasks.python import BaseOptions
from mediapipe.tasks.python.vision import FaceLandmarker, FaceLandmarkerOptions

from app.ai_modules.cv_models import ensure_model

logger = logging.getLogger(__name__)

FacecamPosition = Literal[
    "bottom_left",
    "mid_left",
    "top_left",
    "bottom_right",
    "mid_right",
    "top_right",
    "top_center",
    "bottom_center",
    "none",
]

# Panel atas stacked_split target: 1080 x 800 (rasio 1.35)
_TOP_PANEL_ASPECT = 1080.0 / 800.0

# Cache in-memory per file video: {video_path: {...}}
_FACECAM_CACHE: dict[str, dict] = {}


def _classify_zone(cx: float, cy: float) -> FacecamPosition:
    """Klasifikasikan koordinat wajah ternormalisasi (0..1) ke label zona."""
    if cx < 0.38:
        side = "left"
    elif cx > 0.62:
        side = "right"
    else:
        return "top_center" if cy < 0.5 else "bottom_center"

    if cy < 0.34:
        return f"top_{side}"  # type: ignore[return-value]
    if cy > 0.66:
        return f"bottom_{side}"  # type: ignore[return-value]
    return f"mid_{side}"  # type: ignore[return-value]


class FacecamDetectorService:
    """Service untuk memindai dan mendeteksi posisi & framing facecam pada video gaming."""

    def __init__(self) -> None:
        self._landmarker = None

    def _get_landmarker(self) -> FaceLandmarker | None:
        """Lazy load MediaPipe FaceLandmarker."""
        if self._landmarker is None:
            try:
                model_path = ensure_model("face_landmarker")
                self._landmarker = FaceLandmarker.create_from_options(
                    FaceLandmarkerOptions(
                        base_options=BaseOptions(model_asset_path=str(model_path)),
                        num_faces=1,
                        min_face_detection_confidence=0.35,
                        min_face_presence_confidence=0.35,
                    )
                )
            except Exception as e:
                logger.warning("Gagal inisialisasi FaceLandmarker untuk FacecamDetector: %s", e)
                return None
        return self._landmarker

    @staticmethod
    def _scan_zones(
        frame,
        landmarker: FaceLandmarker,
        zones: dict[str, tuple[float, float, float, float]],
    ) -> list[dict]:
        """Pindai sekumpulan zona (norm_x, norm_y, norm_w, norm_h) pada satu frame.

        Mengembalikan daftar deteksi yang sudah dideduplikasi per frame — jika
        wajah yang sama terdeteksi di dua zona overlap, pilih deteksi yang paling
        jauh dari tepi crop zona (agar tidak terpotong batas zona).
        """
        h, w = frame.shape[:2]
        raw_dets: list[dict] = []

        for zname, (nx, ny, nw, nh) in zones.items():
            x1, y1 = int(w * nx), int(h * ny)
            x2, y2 = int(w * (nx + nw)), int(h * (ny + nh))
            cimg = frame[y1:y2, x1:x2]
            if cimg.size == 0:
                continue
            try:
                mp_img = mp.Image(
                    image_format=mp.ImageFormat.SRGB,
                    data=cv2.cvtColor(cimg, cv2.COLOR_BGR2RGB),
                )
                res = landmarker.detect(mp_img)
                if not res.face_landmarks:
                    continue

                lms = res.face_landmarks[0]
                xs = [lm.x for lm in lms]
                ys = [lm.y for lm in lms]
                rel_min_x, rel_max_x = min(xs), max(xs)
                rel_min_y, rel_max_y = min(ys), max(ys)
                rel_cx = sum(xs) / len(xs)
                rel_cy = sum(ys) / len(ys)

                full_cx = nx + rel_cx * nw
                full_cy = ny + rel_cy * nh
                full_fw = max(0.01, (rel_max_x - rel_min_x) * nw)
                full_fh = max(0.01, (rel_max_y - rel_min_y) * nh)

                # Margin dari tepi dalam zona (makin besar = wajah makin utuh di zona ini)
                edge_margin = min(rel_min_x, 1.0 - rel_max_x, rel_min_y, 1.0 - rel_max_y)
                raw_dets.append(
                    {
                        "zone": zname,
                        "cx": full_cx,
                        "cy": full_cy,
                        "fw": full_fw,
                        "fh": full_fh,
                        "margin": edge_margin,
                    }
                )
            except Exception as e:
                logger.debug("Face detect zone %s error: %s", zname, e)

        # Deduplikasi deteksi wajah yang sama dari zona overlap di frame yang sama
        deduped: list[dict] = []
        for det in sorted(raw_dets, key=lambda d: d["margin"], reverse=True):
            if any(math.hypot(det["cx"] - e["cx"], det["cy"] - e["cy"]) < 0.08 for e in deduped):
                continue
            deduped.append(det)
        return deduped

    def detect_facecam_position(
        self,
        video_path: str,
        start_time: float = 0.0,
        end_time: float | None = None,
        num_samples: int = 6,
        force_rescan: bool = False,
    ) -> dict:
        """Pindai video untuk mendeteksi posisi, pusat, dan ukuran wajah webcam streamer.

        Returns:
            dict: {
                "position": FacecamPosition,
                "confidence": float,
                "center": (cx, cy) | None,
                "face_bbox": (fw, fh) | None,
                "frame_aspect": float,
                "corner_scores": dict,
            }
        """
        video_str = str(Path(video_path).resolve())
        if not force_rescan and video_str in _FACECAM_CACHE:
            cached = _FACECAM_CACHE[video_str]
            if cached.get("position") != "none":
                logger.debug(
                    "FacecamDetector: pakai hasil cache untuk %s -> %s",
                    video_str,
                    cached["position"],
                )
                return cached

        fallback = {
            "position": "bottom_right",
            "confidence": 0.0,
            "center": None,
            "face_bbox": None,
            "frame_aspect": 16.0 / 9.0,
            "corner_scores": {},
        }
        if not Path(video_path).exists():
            return fallback

        landmarker = self._get_landmarker()
        if landmarker is None:
            return fallback

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return fallback

        try:
            total_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            total_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            video_dur = total_frames / total_fps if total_frames > 0 else 60.0

            s_time = max(0.0, start_time)
            e_time = min(video_dur, end_time if end_time is not None else s_time + 60.0)
            if e_time <= s_time:
                e_time = s_time + 10.0

            step = (e_time - s_time) / (num_samples + 1)
            sample_times = [s_time + step * (i + 1) for i in range(num_samples)]

            # 6 zona tepi kiri/kanan yang overlap vertikal (termasuk tengah kiri/kanan!)
            side_zones = {
                "top_left": (0.00, 0.00, 0.38, 0.48),
                "mid_left": (0.00, 0.26, 0.38, 0.48),
                "bottom_left": (0.00, 0.52, 0.38, 0.48),
                "top_right": (0.62, 0.00, 0.38, 0.48),
                "mid_right": (0.62, 0.26, 0.38, 0.48),
                "bottom_right": (0.62, 0.52, 0.38, 0.48),
            }
            center_edge_zones = {
                "top_center": (0.30, 0.00, 0.40, 0.42),
                "bottom_center": (0.30, 0.58, 0.40, 0.42),
            }

            frames = []
            frame_aspect = 16.0 / 9.0
            for t in sample_times:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
                ok, frame = cap.read()
                if ok and frame is not None:
                    h, w = frame.shape[:2]
                    if h > 0:
                        frame_aspect = w / h
                    frames.append(frame)

            all_dets: list[dict] = []
            for frame in frames:
                all_dets.extend(self._scan_zones(frame, landmarker, side_zones))

            # Fallback scan tengah-atas / tengah-bawah hanya jika tepi kiri/kanan kosong
            if not all_dets and frames:
                for frame in frames:
                    all_dets.extend(self._scan_zones(frame, landmarker, center_edge_zones))

            corner_scores: dict[str, int] = {
                "bottom_left": 0,
                "mid_left": 0,
                "top_left": 0,
                "bottom_right": 0,
                "mid_right": 0,
                "top_right": 0,
            }
            for d in all_dets:
                z = d["zone"]
                corner_scores[z] = corner_scores.get(z, 0) + 1

            if not all_dets:
                return {
                    "position": "none",
                    "confidence": 0.0,
                    "center": None,
                    "face_bbox": None,
                    "frame_aspect": round(frame_aspect, 4),
                    "corner_scores": corner_scores,
                }

            # Klasterkan deteksi berdasarkan kedekatan koordinat (facecam streamer statis,
            # sedangkan wajah karakter/NPC game bergerak sehingga tidak membentuk klaster kuat)
            clusters: list[list[dict]] = []
            for det in all_dets:
                placed = False
                for cl in clusters:
                    ref_cx = sum(item["cx"] for item in cl) / len(cl)
                    ref_cy = sum(item["cy"] for item in cl) / len(cl)
                    if math.hypot(det["cx"] - ref_cx, det["cy"] - ref_cy) <= 0.10:
                        cl.append(det)
                        placed = True
                        break
                if not placed:
                    clusters.append([det])

            best_cluster = max(clusters, key=len)
            med_cx = float(median(item["cx"] for item in best_cluster))
            med_cy = float(median(item["cy"] for item in best_cluster))
            med_fw = float(median(item["fw"] for item in best_cluster))
            med_fh = float(median(item["fh"] for item in best_cluster))

            best_pos = _classify_zone(med_cx, med_cy)
            denom = max(1, len(frames))
            confidence = min(1.0, len(best_cluster) / denom)

            result = {
                "position": best_pos,
                "confidence": round(confidence, 2),
                "center": (round(med_cx, 4), round(med_cy, 4)),
                "face_bbox": (round(med_fw, 4), round(med_fh, 4)),
                "frame_aspect": round(frame_aspect, 4),
                "corner_scores": corner_scores,
            }
            _FACECAM_CACHE[video_str] = result
            logger.info(
                "FacecamDetector untuk %s: pos=%s, conf=%.2f, center=%s, bbox=%s",
                Path(video_path).name,
                result["position"],
                confidence,
                result["center"],
                result["face_bbox"],
            )
            return result
        finally:
            cap.release()

    @staticmethod
    def get_facecam_crop_filter(
        position: str = "bottom_right",
        zoom_scale: float = 1.0,
        face_center: tuple[float, float] | list[float] | None = None,
        face_bbox: tuple[float, float] | list[float] | None = None,
        frame_aspect: float = 16.0 / 9.0,
    ) -> str:
        """Kembalikan string filter FFmpeg untuk memotong facecam ke panel atas (1080x800).

        Perilaku:
        1. Jika `face_center` tersedia (hasil deteksi MediaPipe):
           - Crop **langsung dipusatkan ke wajah player** di posisi mana pun (pojok,
             tengah-kanan, tengah-kiri, melayang agak ke atas, dll.) dan di-clamp
             ke batas frame `[0..1]` sehingga wajah/rambut tidak pernah kepotong.
           - Jika `face_bbox` (fw, fh) juga tersedia, ukuran kotak crop otomatis
             menyesuaikan ukuran wajah + ruang kepala & bahu, dengan rasio tepat
             `1080:800` (1.35:1) agar wajah tidak gepeng/melar.
        2. Jika `face_center` tidak tersedia (fallback manual/tanpa wajah):
           - Menggunakan preset posisi (`bottom_left`, `mid_left`, `top_left`,
             `bottom_right`, `mid_right`, `top_right`, `top_center`, `bottom_center`).
        """
        pos = position.lower()
        scale = max(1.0, min(float(zoom_scale), 2.0))

        # Dimensi preset default (rasio 0.30*16 / 0.38*9 ~= 1.40, dekat 1080/800=1.35)
        w0 = 0.30
        h0 = 0.38

        # ── Mode 1: Smart Face-Centered Crop (ada koordinat wajah) ────────────
        if face_center and len(face_center) >= 2:
            cx, cy = float(face_center[0]), float(face_center[1])
            src_aspect = frame_aspect if frame_aspect and frame_aspect > 0.2 else (16.0 / 9.0)

            if face_bbox and len(face_bbox) >= 2 and float(face_bbox[1]) > 0.01:
                fh = float(face_bbox[1])
                # Framing potret: ~2.1x tinggi landmark wajah agar rambut + bahu masuk utuh
                h_base = max(0.24, min(0.42, fh * 2.15))
                w_base = h_base * _TOP_PANEL_ASPECT / src_aspect
                # Pastikan w_base tidak terlalu sempit atau melebihi separuh lebar frame
                w_base = max(0.18, min(0.45, w_base))
                h_base = w_base * src_aspect / _TOP_PANEL_ASPECT

                w_crop = min(0.95, w_base / scale)
                h_crop = min(0.95, h_base / scale)

                # Geser fokus vertikal sedikit ke bawah hidung (+12% fh) supaya rambut
                # di atas kepala dan bahu di bawah dagu seimbang di dalam panel 1080x800
                cy_target = cy + (0.12 * fh / scale)
            else:
                # Backward-compatible ketika hanya face_center yang diberikan tanpa face_bbox
                w_crop = w0 / scale
                h_crop = h0 / scale
                cy_target = cy

            x_target = max(0.0, min(1.0 - w_crop, cx - w_crop / 2.0))
            y_target = max(0.0, min(1.0 - h_crop, cy_target - h_crop / 2.0))
            return (
                f"[vface]crop=w=iw*{w_crop:.4f}:h=ih*{h_crop:.4f}:"
                f"x=iw*{x_target:.4f}:y=ih*{y_target:.4f},scale=1080:800:flags=lanczos[top];"
            )

        # ── Mode 2: Fallback Preset Zona (tanpa face_center) ──────────────────
        if pos == "bottom_left":
            x0_str, y0_str = "0", "ih-ih*0.39"
        elif pos == "mid_left":
            x0_str, y0_str = "0", "ih*0.31"
        elif pos == "top_left":
            x0_str, y0_str = "0", "0"
        elif pos == "top_right":
            x0_str, y0_str = "iw-iw*0.31", "0"
        elif pos == "mid_right":
            x0_str, y0_str = "iw-iw*0.31", "ih*0.31"
        elif pos == "top_center":
            x0_str, y0_str = "iw*0.35", "0"
        elif pos == "bottom_center":
            x0_str, y0_str = "iw*0.35", "ih-ih*0.39"
        else:  # "bottom_right" or default
            x0_str, y0_str = "iw-iw*0.31", "ih-ih*0.39"

        if scale <= 1.001:
            return (
                f"[vface]crop=w=iw*{w0:.2f}:h=ih*{h0:.2f}:"
                f"x={x0_str}:y={y0_str},scale=1080:800:flags=lanczos[top];"
            )

        w_zoom = w0 / scale
        h_zoom = h0 / scale
        delta_x = (w0 - w_zoom) / 2.0
        delta_y = (h0 - h_zoom) / 2.0

        if pos == "bottom_left":
            x_expr, y_expr = f"iw*{delta_x:.4f}", f"ih-ih*0.39+ih*{delta_y:.4f}"
        elif pos == "mid_left":
            x_expr, y_expr = f"iw*{delta_x:.4f}", f"ih*0.31+ih*{delta_y:.4f}"
        elif pos == "top_left":
            x_expr, y_expr = f"iw*{delta_x:.4f}", f"ih*{delta_y:.4f}"
        elif pos == "top_right":
            x_expr, y_expr = f"iw-iw*0.31+iw*{delta_x:.4f}", f"ih*{delta_y:.4f}"
        elif pos == "mid_right":
            x_expr, y_expr = f"iw-iw*0.31+iw*{delta_x:.4f}", f"ih*0.31+ih*{delta_y:.4f}"
        elif pos == "top_center":
            x_expr, y_expr = f"iw*0.35+iw*{delta_x:.4f}", f"ih*{delta_y:.4f}"
        elif pos == "bottom_center":
            x_expr, y_expr = f"iw*0.35+iw*{delta_x:.4f}", f"ih-ih*0.39+ih*{delta_y:.4f}"
        else:  # bottom_right
            x_expr, y_expr = f"iw-iw*0.31+iw*{delta_x:.4f}", f"ih-ih*0.39+ih*{delta_y:.4f}"

        return (
            f"[vface]crop=w=iw*{w_zoom:.4f}:h=ih*{h_zoom:.4f}:"
            f"x={x_expr}:y={y_expr},scale=1080:800:flags=lanczos[top];"
        )
