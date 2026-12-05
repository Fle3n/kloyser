"""Настройки из переменных окружения (.env). Секреты живут только здесь, в код и в промпты не попадают."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Модель агента — Claude Haiku 5.5. Запасные модели подключаются автоматически, если основная
# не ответила (перегрузка, ошибка, сбой провайдера): бот не замолкает посреди продажи.
PRIMARY_MODEL = "anthropic/claude-haiku-5.5"
FALLBACK_MODELS = ["openai/gpt-6-luna", "z-ai/glm-5.3-flash"]


def _list(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


@dataclass
class Settings:
    llm_api_key: str = ""
    llm_base_url: str = "https://routerai.ru/api/v1"
    llm_models: list[str] = field(default_factory=lambda: [PRIMARY_MODEL, *FALLBACK_MODELS])
    llm_timeout: float = 45.0

    mcp_url: str = "https://mcp.yookassa.ru/hackathon"
    mcp_token: str = ""

    telegram_bot_token: str = ""
    owner_telegram_id: int | None = None

    shop_dir: Path = ROOT / "shops" / "demo"
    db_path: Path = ROOT / "data" / "closer.db"

    # Режим «Автопилот»: заказы до этой суммы агент выставляет сам, выше — после «ок» владельца.
    autopilot_limit: Decimal = Decimal("15000")
    # Дожим: как часто проверять неоплаченные заказы и когда напоминать (секунды).
    followup_interval: int = 60
    reminder_after: list[int] = field(default_factory=lambda: [600, 86400])  # 10 минут и сутки

    # Веб-кабинет продавца и веб-чат покупателя
    web_host: str = "127.0.0.1"
    web_port: int = 8090
    panel_key: str = ""  # ключ для изменений в кабинете; пусто — сгенерируется и сохранится в базе
    demo_open_edit: bool = False  # разрешить правки без ключа (только для публичного демо на тестовом магазине)

    @property
    def mock_mcp(self) -> bool:
        """Без токена работаем с локальной копией MCP ЮKassa (тесты, демо офлайн)."""
        return not self.mcp_token


def load_settings(env_file: str | os.PathLike | None = None) -> Settings:
    load_dotenv(env_file or ROOT / ".env", override=False)
    s = Settings()
    s.llm_api_key = os.getenv("LLM_API_KEY", "")
    s.llm_base_url = os.getenv("LLM_BASE_URL", s.llm_base_url)
    models = _list(os.getenv("LLM_MODELS")) or [PRIMARY_MODEL]
    # запасные модели всегда в конце цепочки, даже если в .env указана только основная
    s.llm_models = models + [m for m in FALLBACK_MODELS if m not in models]
    s.mcp_url = os.getenv("YOOKASSA_MCP_URL", s.mcp_url)
    s.mcp_token = os.getenv("YOOKASSA_MCP_TOKEN", "")
    s.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    owner = os.getenv("OWNER_TELEGRAM_ID", "").strip()
    s.owner_telegram_id = int(owner) if owner.lstrip("-").isdigit() else None
    if os.getenv("SHOP_DIR"):
        s.shop_dir = Path(os.environ["SHOP_DIR"])
    if os.getenv("DB_PATH"):
        s.db_path = Path(os.environ["DB_PATH"])
    if os.getenv("AUTOPILOT_LIMIT"):
        s.autopilot_limit = Decimal(os.environ["AUTOPILOT_LIMIT"])
    if os.getenv("FOLLOWUP_INTERVAL"):
        s.followup_interval = int(os.environ["FOLLOWUP_INTERVAL"])
    if os.getenv("REMINDER_AFTER"):
        s.reminder_after = [int(x) for x in _list(os.environ["REMINDER_AFTER"])]
    s.web_host = os.getenv("WEB_HOST", s.web_host)
    s.web_port = int(os.getenv("WEB_PORT", s.web_port))
    s.panel_key = os.getenv("PANEL_KEY", "")
    s.demo_open_edit = os.getenv("DEMO_OPEN_EDIT", "").strip().lower() in {"1", "true", "yes"}
    return s
