"""
Modul Deteksi Perubahan Scene & Analisis Gerak (100 FPS)
Menggunakan algoritma Frame Differencing berkecepatan tinggi pada ROI target,
dilengkapi Circular Rolling Buffer untuk slow-motion replay dan ekstraksi waktu tiba.
"""

from collections import deque
import cv2
import numpy as np
from PySide6.QtCore import QObject, Signal

class SceneDetector(QObject):
    # Sinyal event deteksi
    arrival_detected = Signal(dict)          # Metadata event impak/kedatangan
    motion_level_updated = Signal(float)    # Tingkat perubahan scene saat ini (0 - 100%)
    slowmo_replay_ready = Signal(list)       # Buffer frame slow-motion (pre + post event)

    def __init__(self, buffer_size: int = 150):
        super().__init__()
        self.buffer_size = buffer_size
        self.frame_buffer = deque(maxlen=buffer_size)
        
        # ROI difokuskan ke bundaran bucket penadah bola (y=0.60..0.98, bebas pantulan dinding kaca atas)
        # Format: (x_start_ratio, y_start_ratio, width_ratio, height_ratio)
        self.roi_normalized = (0.03, 0.60, 0.94, 0.38)
        
        # Ambang batas sensitivitas deteksi (persentase piksel berubah)
        self.motion_threshold = 1.4  # Default 1.4% (~168 px min blob, baseline 0% bebas flicker)
        
        # Band-Pass Filter Ukuran Target Fisik (Piksel)
        self.min_blob_area = 6.0     # Sensitif hingga bola sangat kecil dari kejauhan (~3 px diameter)
        self.max_blob_area = 2500.0  # Memfilter gangguan besar sambil menerima klaster bola + bulu
        
        # Callbacks langsung untuk backend non-Qt (FastAPI Web Server)
        self.arrival_callback = None
        self.motion_callback = None
        self.slowmo_callback = None
        
        # State machine
        self.state = "IDLE"  # IDLE, ARMED, RECORDING_POST_EVENT, COMPLETED
        self.prev_gray_roi = None
        self.ref_gray_roi = None

        
        # Tracking data event saat drop
        self.armed_timestamp = 0.0
        self.dead_time_sec = 0.350  # Physical blanking window 350 ms (jatuh vakum 1.85m ~615.1 ms)
        self.drop_target_mode = "BOTH"  # FEATHER, BALL, BOTH
        self.recorded_events = []
        self.post_event_counter = 0
        self.post_event_target_frames = 40

    def set_roi(self, x_ratio: float, y_ratio: float, w_ratio: float, h_ratio: float):
        """Memperbarui zona ROI deteksi."""
        self.roi_normalized = (
            max(0.0, min(1.0, x_ratio)),
            max(0.0, min(1.0, y_ratio)),
            max(0.05, min(1.0, w_ratio)),
            max(0.05, min(1.0, h_ratio))
        )

    def set_threshold(self, threshold_percent: float):
        """Mengatur sensitivitas perubahan scene."""
        self.motion_threshold = threshold_percent

    def arm_detection(self, target_mode: str = "BOTH", t_trigger: float = 0.0):
        """Mengaktifkan pendeteksian sebelum servo melepaskan beban."""
        self.drop_target_mode = target_mode
        self.armed_timestamp = t_trigger
        self.recorded_events.clear()
        self.post_event_counter = 0
        self.ref_gray_roi = None
        self.state = "ARMED"

    def reset(self):
        """Reset state kembali ke standby."""
        self.state = "IDLE"
        self.prev_gray_roi = None
        self.ref_gray_roi = None
        self.recorded_events.clear()

    def process_frame(self, frame: np.ndarray, timestamp: float, frame_idx: int) -> np.ndarray:
        """
        Memproses frame 100 FPS, menghitung diferensial piksel pada ROI,
        dan menggambar overlay visual status deteksi.
        """
        h, w = frame.shape[:2]
        
        # Hitung koordinat piksel ROI aktual
        rx = int(self.roi_normalized[0] * w)
        ry = int(self.roi_normalized[1] * h)
        rw = int(self.roi_normalized[2] * w)
        rh = int(self.roi_normalized[3] * h)
        
        # Pastikan batas berada dalam ukuran frame
        rx = max(0, min(w - 10, rx))
        ry = max(0, min(h - 10, ry))
        rw = min(w - rx, rw)
        rh = min(h - ry, rh)

        # Simpan frame ke dalam rolling circular buffer
        self.frame_buffer.append((frame.copy(), timestamp, frame_idx))

        # Ekstraksi Region of Interest & Konversi ke Grayscale
        roi_bgr = frame[ry:ry+rh, rx:rx+rw]
        gray_roi = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        gray_roi = cv2.GaussianBlur(gray_roi, (5, 5), 0)

        # Normalisasi reflektansi lokal (R = I / L) untuk mengeliminasi flicker lampu AC 50/60Hz & rolling-shutter banding
        illum = cv2.blur(gray_roi, (31, 31)).astype(np.float32) + 1.0
        norm_roi = np.clip((gray_roi.astype(np.float32) / illum) * 128.0, 0, 255).astype(np.uint8)

        motion_percent = 0.0
        max_blob_area = 0.0
        detected_blob_box = None
        
        if self.prev_gray_roi is not None and self.prev_gray_roi.shape == norm_roi.shape:
            # 1. Delta Differencing antar-frame pada domain reflektansi ternormalisasi
            delta_prev = cv2.absdiff(norm_roi, self.prev_gray_roi)
            _, thresh_prev = cv2.threshold(delta_prev, 18, 255, cv2.THRESH_BINARY)
            
            # Snapshot baseline background kosong HANYA saat memasuki mode ARMED
            if self.state == "ARMED" and self.ref_gray_roi is None:
                self.ref_gray_roi = norm_roi.copy()

            thresh_combined = thresh_prev
            if self.state == "ARMED" and self.ref_gray_roi is not None and self.ref_gray_roi.shape == norm_roi.shape:
                delta_ref = cv2.absdiff(norm_roi, self.ref_gray_roi)
                _, thresh_ref = cv2.threshold(delta_ref, 22, 255, cv2.THRESH_BINARY)
                thresh_combined = cv2.bitwise_or(thresh_prev, thresh_ref)

            # Filter noise dengan morfologi (kernel 3x3)
            kernel = np.ones((3, 3), np.uint8)
            thresh_clean = cv2.morphologyEx(thresh_combined, cv2.MORPH_OPEN, kernel)
            
            non_zero_count = cv2.countNonZero(thresh_clean)
            total_pixels = rw * rh
            motion_percent = (non_zero_count / float(total_pixels)) * 100.0

            # Deteksi kontur dengan Band-Pass Size Filter (6 px <= Area <= 750 px)
            contours, _ = cv2.findContours(thresh_clean, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            valid_targets = []
            for c in contours:
                area = cv2.contourArea(c)
                if self.min_blob_area <= area <= self.max_blob_area:
                    bx, by, bw, bh = cv2.boundingRect(c)
                    valid_targets.append({
                        "area": area,
                        "box": (rx + bx, ry + by, bw, bh)
                    })

            # Jika terdeteksi target bola dalam rentang fisik yang valid
            if valid_targets:
                best_target = max(valid_targets, key=lambda x: x["area"])
                max_blob_area = best_target["area"]
                detected_blob_box = best_target["box"]

            # Evaluasi Trigger saat sistem berstatus ARMED:
            # Slider sensitivitas (0.1% - 10.0%) menskalakan area blob minimum (min 25 px; default 0.4% -> 48 px)
            # sehingga bola stainless tunggal (~150-250 px) tetap terdeteksi meski hanya ~0.15% dari total ROI
            required_blob_px = max(25.0, self.motion_threshold * 120.0)
            has_valid_target = (max_blob_area >= required_blob_px)
            is_triggered = (has_valid_target or (motion_percent >= self.motion_threshold)) and (motion_percent <= 35.0)
            elapsed_since_arm = timestamp - self.armed_timestamp

            # Evaluasi Trigger dengan Physical Dead-Time Gate (150 ms) agar getaran rilis servo tidak memicu false trigger
            if self.state == "ARMED" and elapsed_since_arm >= self.dead_time_sec and is_triggered:
                # Objek terdeteksi melintasi garis pandang kamera!
                event_data = {
                    "timestamp": timestamp,
                    "frame_idx": frame_idx,
                    "motion_level": motion_percent,
                    "blob_area": max_blob_area,
                    "target_mode": self.drop_target_mode,
                    "t_armed": self.armed_timestamp
                }
                self.recorded_events.append(event_data)
                self.state = "RECORDING_POST_EVENT"
                self.post_event_counter = 0
                    
            elif self.state == "RECORDING_POST_EVENT":
                self.post_event_counter += 1
                if self.post_event_counter >= self.post_event_target_frames:
                    # Ambil snapshot buffer untuk slow-motion replay
                    self.state = "COMPLETED"
                    buffered_frames = list(self.frame_buffer)
                    self.slowmo_replay_ready.emit(buffered_frames)
                    if self.slowmo_callback:
                        self.slowmo_callback(buffered_frames)
                    
                    if self.recorded_events:
                        self.arrival_detected.emit(self.recorded_events[0])
                        if self.arrival_callback:
                            self.arrival_callback(self.recorded_events[0])

        self.prev_gray_roi = norm_roi
        self.motion_level_updated.emit(motion_percent)
        if self.motion_callback:
            self.motion_callback(motion_percent)


        # ================= VISUAL OVERLAY PADA FRAME =================
        annotated_frame = frame.copy()
        
        # Warna ROI box: Hijau (Standby), Oranye (Armed), Merah (Impact/Detected)
        if self.state == "ARMED":
            box_color = (0, 165, 255) # Oranye
            status_text = "STATUS: ARMED - MENUNGGU BENDA JATUH"
        elif self.state in ["RECORDING_POST_EVENT", "COMPLETED"]:
            box_color = (0, 0, 255)   # Merah terang
            status_text = "STATUS: IMPACT TERDETEKSI!"
        else:
            box_color = (0, 200, 0)   # Hijau
            status_text = "STATUS: STANDBY"

        # Gambar kotak ROI dan garis bidik
        cv2.rectangle(annotated_frame, (rx, ry), (rx + rw, ry + rh), box_color, 2)
        cv2.line(annotated_frame, (rx, ry + rh // 2), (rx + rw, ry + rh // 2), box_color, 1)

        # Gambar bounding box blob target fisik yang terdeteksi (bola / bulu)
        if detected_blob_box is not None and max_blob_area >= self.min_blob_area:
            bx, by, bw, bh = detected_blob_box
            cv2.rectangle(annotated_frame, (bx, by), (bx + bw, by + bh), (0, 255, 255), 2)
            cv2.putText(annotated_frame, f"TARGET BOLA {int(max_blob_area)}px", (bx, max(15, by - 5)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)

        # Header telemetri visual
        cv2.putText(annotated_frame, f"ROI MOTION: {motion_percent:.1f}% (BLOB: {int(max_blob_area)}px | TH: {self.motion_threshold:.1f}%)", 
                    (rx + 10, max(25, ry - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, box_color, 2)
        cv2.putText(annotated_frame, status_text, (20, h - 25), 
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, box_color, 2)

        return annotated_frame
