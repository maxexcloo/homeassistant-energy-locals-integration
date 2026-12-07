"""Button platform for the Energy Locals integration."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import EnergyLocalsConfigEntry
from .entity import EnergyLocalsEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyLocalsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Energy Locals button entities."""
    async_add_entities([EnergyLocalsRebuildButton(entry.runtime_data, "force_rebuild")])


class EnergyLocalsRebuildButton(EnergyLocalsEntity, ButtonEntity):
    """Rebuild statistics from the import start date."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "rebuild_statistics"

    async def async_press(self) -> None:
        """Rebuild statistics and report a failed rebuild."""
        await self.coordinator.async_force_sync()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="rebuild_failed"
            )
