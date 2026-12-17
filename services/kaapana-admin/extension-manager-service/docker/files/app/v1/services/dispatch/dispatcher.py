from v1.services.logger import get_logger

from .content import Content, ContentInstaller, InstalledContent

logger = get_logger(__name__)


class Dispatcher:
    def __init__(self, installers: list[ContentInstaller]):
        self.installers = installers

    async def install_content(self, content: Content):
        content_installer = self.find_installer(content)
        return await content_installer.install(content)

    def new_location(self, content: Content) -> str:
        return self.find_installer(content).new_location()

    async def find_installed(self, content: Content) -> list[InstalledContent]:
        return await self.find_installer(content).find_installed(content)

    def validate_content(self, content: Content) -> None:
        self.find_installer(content).validate(content)

    async def update_content(self, content: Content):
        content_installer = self.find_installer(content)
        return await content_installer.update(content)

    async def uninstall_content(self, content: Content):
        content_installer = self.find_installer(content)
        if not content.location:
            logger.warning(f"Content {content.name} does not have a location for uninstallation")
            return None
        await content_installer.uninstall(content)

    def find_installer(self, content: Content) -> ContentInstaller:
        for installer in self.installers:
            if installer.can_install(content):
                return installer
        raise RuntimeError(f"No installer found for content type {content.content_type!r}")
