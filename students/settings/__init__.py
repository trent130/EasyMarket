"""Django settings for the EasyMarket project, split by concern.

This used to be a single ``students/settings.py``; ``DJANGO_SETTINGS_MODULE``
stays ``students.settings`` and imports this package. Each sub-module owns one
concern and every setting is re-exported here:

  env.py       environment-variable readers and primitives
  base.py      paths, DEBUG, apps, middleware, templates, database, media
  cache.py     Redis-backed or in-memory caches and channel layers
  payment.py   M-Pesa and payment settings
  security.py  secrets, JWT, REST framework, CORS/CSRF, cookies
  logs.py      logging configuration
"""

from .base import *  # noqa: F401,F403
from .cache import *  # noqa: F401,F403
from .env import *  # noqa: F401,F403
from .logs import *  # noqa: F401,F403
from .payment import *  # noqa: F401,F403
from .security import *  # noqa: F401,F403
