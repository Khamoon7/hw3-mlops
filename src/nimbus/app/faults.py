"""Управляемые сбои приложения. Действуют только в изолированных namespace, основной стенд не затрагивают."""
import asyncpg

from nimbus.domain.state import MAIN_NAMESPACE

APP_FAULT_TYPES = {"stale_vector_memory", "vector_store_unavailable"}


class Faults:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    async def set(self, namespace: str, fault_type: str, count: int = 1) -> None:
        if namespace == MAIN_NAMESPACE:
            raise ValueError("сбои нельзя включать в основном namespace")
        await self.pool.execute(
            """INSERT INTO app_faults(namespace, fault_type, remaining) VALUES($1,$2,$3)
               ON CONFLICT (namespace, fault_type) DO UPDATE SET remaining=EXCLUDED.remaining""",
            namespace, fault_type, count)

    async def take(self, namespace: str, fault_type: str) -> bool:
        """Списать одно срабатывание сбоя; True, если сбой должен произойти сейчас."""
        if namespace == MAIN_NAMESPACE:
            return False
        left = await self.pool.fetchval(
            """UPDATE app_faults SET remaining=remaining-1
               WHERE namespace=$1 AND fault_type=$2 AND remaining>0 RETURNING remaining""", namespace, fault_type)
        return left is not None
