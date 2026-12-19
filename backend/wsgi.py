"""Expose the Flask application for Gunicorn and the Flask development CLI."""
import os

from app import create_app

app = create_app()

from app.services.osu import start_monitor

if os.environ.get("FLASK_DEBUG") != "1" or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
    start_monitor(app)
