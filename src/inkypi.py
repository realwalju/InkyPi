#!/usr/bin/env python3

# set up logging
import os, logging.config

from pi_heif import register_heif_opener

logging.config.fileConfig(os.path.join(os.path.dirname(__file__), 'config', 'logging.conf'))

# suppress warning from inky library https://github.com/pimoroni/inky/issues/205
import warnings
warnings.filterwarnings("ignore", message=".*Busy Wait: Held high.*")

import os
import random
import time
import sys
import json
import logging
import threading
import argparse
from utils.app_utils import generate_startup_image
from utils.watchdog import start_heartbeat
from utils.web_security import register_cross_site_guard
from flask import Flask, request, send_from_directory
from werkzeug.serving import is_running_from_reloader
from config import Config
from display.display_manager import DisplayManager
from refresh_task import RefreshTask
from blueprints.main import main_bp
from blueprints.settings import settings_bp
from blueprints.plugin import plugin_bp
from blueprints.playlist import playlist_bp
from blueprints.apikeys import apikeys_bp
from jinja2 import ChoiceLoader, FileSystemLoader
from plugins.plugin_registry import load_plugins, register_plugin_blueprints
from waitress import serve


logger = logging.getLogger(__name__)

# Parse command line arguments
parser = argparse.ArgumentParser(description='InkyPi Display Server')
parser.add_argument('--dev', action='store_true', help='Run in development mode')
args = parser.parse_args()

# Set development mode settings
if args.dev:
    Config.config_file = os.path.join(Config.BASE_DIR, "config", "device_dev.json")
    DEV_MODE = True
    PORT = 8080
    logger.info("Starting InkyPi in DEVELOPMENT mode on port 8080")
else:
    DEV_MODE = False
    PORT = 80
    logger.info("Starting InkyPi in PRODUCTION mode on port 80")
logging.getLogger('waitress.queue').setLevel(logging.ERROR)
app = Flask(__name__)
template_dirs = [
   os.path.join(os.path.dirname(__file__), "templates"),    # Default template folder
   os.path.join(os.path.dirname(__file__), "plugins"),      # Plugin templates
]
app.jinja_loader = ChoiceLoader([FileSystemLoader(directory) for directory in template_dirs])

device_config = Config()
display_manager = DisplayManager(device_config)
refresh_task = RefreshTask(device_config, display_manager)

load_plugins(device_config.get_plugins())

# Store dependencies
app.config['DEVICE_CONFIG'] = device_config
app.config['DISPLAY_MANAGER'] = display_manager
app.config['REFRESH_TASK'] = refresh_task

# Set additional parameters
app.config['MAX_FORM_PARTS'] = 10_000

# Register Blueprints
app.register_blueprint(main_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(plugin_bp)
app.register_blueprint(playlist_bp)
app.register_blueprint(apikeys_bp)

# Register blueprints exposed by plugins (such as Plugin Manager)
register_plugin_blueprints(app)

# The web UI has no login, so refuse state-changing requests that a browser sends
# from another site (for example a page that silently POSTs to /shutdown).
# Same-origin requests and clients that send no Origin, such as phone shortcuts
# and curl, are unaffected.
register_cross_site_guard(app)

# Register opener for HEIF/HEIC images
register_heif_opener()

def initialize_display():
    display_manager.initialize()
    if device_config.get_config("startup") is True:
        logger.info("Startup flag is set, displaying startup image")
        try:
            img = generate_startup_image(device_config.get_resolution())
            display_manager.display_image(img)
            if not display_manager.preview_only:
                device_config.update_value("startup", False, write=True)
        except Exception:
            # Keep the web UI available even if the panel is not ready yet.
            logger.exception("Could not show the startup image")


if __name__ == '__main__':
    # A disconnected panel can hold its busy pin indefinitely. Let Waitress
    # bind immediately while the refresh worker probes and draws the boot frame.
    refresh_task.start(before_first_check=initialize_display)
    start_heartbeat(refresh_task.is_healthy)

    try:
        # Run the Flask app
        app.secret_key = str(random.randint(100000,999999))

        # Get local IP address for display (only in dev mode when running on non-Pi)
        if DEV_MODE:
            import socket
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                s.close()
                logger.info(f"Serving on http://{local_ip}:{PORT}")
            except:
                pass  # Ignore if we can't get the IP

        # A few threads keep the status page and note posting responsive while a
        # Display request waits for a slow render.
        serve(app, host="0.0.0.0", port=PORT, threads=4)
    finally:
        refresh_task.stop()
