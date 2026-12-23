"""Read-only interfaces. Deliberately no method can send anything to GOLDPILOT."""
from abc import ABC, abstractmethod
from typing import Iterable, Optional, Union
from ..domain.models import Candle, ExitSettings, Tick

class MarketDataProvider(ABC):
    @abstractmethod
    def poll(self) -> Iterable[Union[Tick, Candle]]:
        """Return new events since the last call. Must not block."""

class ExitSettingsProvider(ABC):
    @abstractmethod
    def read(self) -> Optional[ExitSettings]:
        """Return current settings, or None if unavailable."""
