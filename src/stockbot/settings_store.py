from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.orm import Session

from stockbot.config import RuntimeConfig
from stockbot.models import RuntimeSetting

_KEY = "runtime"


class RuntimeConflict(RuntimeError):
    """A concurrent change won; reload before editing again (never overwrite a newer /stop)."""


def load_runtime(session: Session) -> RuntimeConfig:
    row = session.get(RuntimeSetting, _KEY)
    cfg = RuntimeConfig.model_validate(row.value) if row else RuntimeConfig()
    cfg._revision = row.revision if row else -1
    from stockbot.halt_latch import active
    if active(session.get_bind()):
        cfg.mode.halted = True
        cfg.mode.halt_reason = cfg.mode.halt_reason or "긴급 정지 복구 잠금"
    return cfg


def save_runtime(session: Session, cfg: RuntimeConfig) -> None:
    row = session.get(RuntimeSetting, _KEY)
    data = cfg.model_dump(mode="json")
    if row:
        expected = cfg._revision if cfg._revision is not None else row.revision
        moved = session.execute(update(RuntimeSetting).where(
            RuntimeSetting.key == _KEY, RuntimeSetting.revision == expected
        ).values(value=data, revision=expected + 1).execution_options(synchronize_session=False))
        if moved.rowcount != 1:
            raise RuntimeConflict("설정이 다른 작업에서 변경됐습니다. 최신 상태를 읽고 다시 시도하세요.")
        session.expire(row)
        cfg._revision = expected + 1
    else:
        if cfg._revision not in (None, -1):
            raise RuntimeConflict("런타임 설정이 삭제됐습니다. 다시 읽어주세요.")
        session.add(RuntimeSetting(key=_KEY, value=data, revision=0))
        cfg._revision = 0


def get_kv(session: Session, key: str, default=None):
    row = session.get(RuntimeSetting, f"kv:{key}")
    return row.value.get("v", default) if row else default


def set_kv(session: Session, key: str, value) -> None:
    row = session.get(RuntimeSetting, f"kv:{key}")
    if row:
        row.value = {"v": value}
    else:
        session.add(RuntimeSetting(key=f"kv:{key}", value={"v": value}))
