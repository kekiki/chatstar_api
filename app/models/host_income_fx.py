from sqlalchemy import CheckConstraint, Column, DateTime, Integer, JSON

from app.database import Base


class HostIncomeFxSnapshot(Base):
    """Last successful display FX refresh and each currency's own quote date."""

    __tablename__ = 'host_income_fx_snapshot'
    __table_args__ = (CheckConstraint('id = 1', name='ck_host_income_fx_singleton'),)

    id = Column(Integer, primary_key=True, autoincrement=False)
    refreshed_at = Column(DateTime, nullable=False)  # UTC, like other stored timestamps
    quotes = Column(JSON, nullable=False)
