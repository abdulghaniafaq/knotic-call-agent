"""Production entry point: gunicorn -w 1 --threads 8 -b 0.0.0.0:8080 wsgi:app"""
import logging
import sys

from callagent.config import Config, load_dotenv
from callagent.server import create_app

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
cfg = Config.from_env()
problems = cfg.problems("server")
if problems:
    sys.exit("Fix these settings first:\n  - " + "\n  - ".join(problems))
app = create_app(cfg)
