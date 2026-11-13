from __future__ import annotations

import os

from sqlalchemy.orm import Session, sessionmaker

from research.db import session_factory


def make_session_factory() -> sessionmaker[Session]:
    return session_factory(os.environ["REFERENCE_DATABASE_URL"])
