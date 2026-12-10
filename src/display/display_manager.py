import fnmatch
import logging
import os
import threading

from display.mock_display import MockDisplay
from utils.image_utils import resize_image, change_orientation, apply_image_enhancement
from utils.thread_timeout import CallTimeout, call_with_timeout

logger = logging.getLogger(__name__)
PROBE_TIMEOUT_SECONDS = 30
PAINT_TIMEOUT_SECONDS = 180


class DisplayManager:
    """Drive the configured panel and keep a browser preview on a headless Pi."""

    def __init__(self, device_config):
        self.device_config = device_config
        self.display_type = device_config.get_config("display_type", default="inky")
        self.display = None
        self.mode = "detecting"
        self._retrying_write = False
        self._lock = threading.RLock()

    @property
    def preview_only(self):
        return self.mode == "preview"

    def _use_preview(self, error):
        logger.warning("Display %s unavailable. Using browser previews: %s", self.display_type, error)
        self.display = None
        self.mode = "preview"

    def _open_panel(self):
        # Import only the selected driver. Some GPIO modules touch hardware on import.
        if self.display_type == "inky":
            from display.inky_display import InkyDisplay
            return InkyDisplay(self.device_config)
        if fnmatch.fnmatch(self.display_type, "epd*in*"):
            from display.waveshare_display import WaveshareDisplay
            return WaveshareDisplay(self.device_config)
        raise ValueError(f"Unsupported display type: {self.display_type}")

    def initialize(self):
        """Detect the display once, from the refresh worker after web app setup."""
        with self._lock:
            if self.mode != "detecting":
                return
            if self.display_type == "mock":
                self.display = MockDisplay(self.device_config)
                self.mode = "mock"
                return
            try:
                self.display = call_with_timeout(self._open_panel, PROBE_TIMEOUT_SECONDS, "panel detection")
            except (Exception, SystemExit) as error:
                # Some vendor modules exit the interpreter when their GPIO backend is absent.
                self._use_preview(error)
            else:
                self.mode = "online"

    def display_image(self, image, image_settings=()):
        with self._lock:
            self.initialize()
            if self.display is not None:
                frame = change_orientation(image, self.device_config.get_config("orientation"))
                frame = resize_image(frame, self.device_config.get_resolution(), image_settings)
                if self.device_config.get_config("inverted_image"):
                    frame = frame.rotate(180)
                frame = apply_image_enhancement(frame, self.device_config.get_config("image_settings"))
                if self.mode == "mock":
                    self.display.display_image(frame, image_settings)
                else:
                    panel = self.display
                    try:
                        call_with_timeout(lambda: panel.display_image(frame, image_settings),
                                          PAINT_TIMEOUT_SECONDS, "panel refresh")
                    except (CallTimeout, SystemExit) as error:
                        # A timed-out worker may still own the pins. Leave the hardware
                        # alone for this process's lifetime and keep rendering previews.
                        self._use_preview(error)
                    except Exception as error:
                        if not self._retrying_write:
                            # A transient SPI error can clear when the driver reopens.
                            # Preserve the last confirmed frame until the next attempt.
                            self._retrying_write = True
                            self.display = None
                            self.mode = "detecting"
                            raise
                        # Some SPI panels pass detection even when unplugged.
                        self._use_preview(error)
                    else:
                        self._retrying_write = False

            target = self.device_config.current_image_file
            logger.info("Saving image to %s", target)
            directory = os.path.dirname(target)
            os.makedirs(directory, exist_ok=True)
            tmp_path = os.path.join(directory, ".current_image.tmp.png")
            image.save(tmp_path, "PNG")
            os.replace(tmp_path, target)
