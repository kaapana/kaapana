from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from v1.services import dispatch
from v1.services.database import crud
from v1.services.dispatch.content import InstalledContent
from v1.services.dispatch.exceptions import ContentAlreadyInstalledError
from v1.services.logger import get_logger

logger = get_logger(__name__)


async def reserve_location(db: AsyncSession, content_id: UUID, content: dispatch.Content) -> str:
    """Choose the location of a content and store it before the install, so that a lost answer leaves no unknown entry.

    Entries of a failed earlier install are removed first. An entry of another installed content is an error.
    """
    leftovers, foreign = await _find_installed(db, content_id, content)
    if foreign:
        locations = ", ".join(entry.location for entry in foreign)
        raise ContentAlreadyInstalledError(
            f"Content {content.name} of extension {content.extension_id} is already installed at {locations}"
        )
    await _remove(content, leftovers)

    location = dispatch.dispatcher.new_location(content)
    await crud.update_content(db, content_id=content_id, location=location)
    return location


async def uninstall_content(db: AsyncSession, content_id: UUID, content: dispatch.Content) -> None:
    """Uninstall a content, and every other entry that the consumer still has for it."""
    await dispatch.dispatcher.uninstall_content(content)
    leftovers, _ = await _find_installed(db, content_id, content)
    await _remove(content, leftovers)


async def _find_installed(
    db: AsyncSession, content_id: UUID, content: dispatch.Content
) -> tuple[list[InstalledContent], list[InstalledContent]]:
    """Return the entries that only this content can own, and the entries that another content owns."""
    installed = await dispatch.dispatcher.find_installed(content)
    foreign_locations = await crud.list_locations_of_other_contents(
        db, content_id=content_id, locations=[entry.location for entry in installed]
    )
    leftovers = [entry for entry in installed if entry.location not in foreign_locations]
    foreign = [entry for entry in installed if entry.location in foreign_locations]
    return leftovers, foreign


async def _remove(content: dispatch.Content, leftovers: list[InstalledContent]) -> None:
    for entry in leftovers:
        logger.warning("Removing %s, which an earlier install of %s left behind", entry.location, content.name)
        await dispatch.dispatcher.uninstall_content(content.model_copy(update={"location": entry.location}))
